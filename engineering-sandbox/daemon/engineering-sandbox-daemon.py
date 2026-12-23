#!/usr/bin/env python3
"""Shared engineering sandbox daemon for one-off group `生文件` tasks.

It watches a local file queue written by the group bot, creates an isolated job
directory per request, and runs the shared DSH headless worker script inside the
disposable Docker sandbox (`agentworker/sandbox-run.sh`).  No separate web service, login session or HTTP API is involved.

Layout:
    <root>/queue/req_<job_id>.json    requests written by the bot (0777 dir)
    <root>/jobs/<job_id>/             job workspace / state / deliverables
    <root>/daemon.heartbeat           liveness marker for the bot client
    <root>/engineering.env            optional 0600 config (MODEL/API key/PATH)

The job directory protocol and state.json/result schema are the same as the
shared DSH engineering worker, so the bot can keep its existing polling and
deliverable-sending logic.
"""
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path

ROOT = Path(os.environ.get("ENGINEERING_SANDBOX_ROOT") or Path(__file__).resolve().parent.parent)


def _load_env_file(path):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for raw in fh:
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                key = key.strip()
                value = value.strip()
                if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
                    value = value[1:-1]
                if key:
                    os.environ.setdefault(key, value)
    except FileNotFoundError:
        pass


_load_env_file(ROOT / "engineering.env")

QUEUE_DIR = Path(os.environ.get("ENGINEERING_SANDBOX_QUEUE_DIR") or (ROOT / "queue"))
JOBS_DIR = Path(os.environ.get("ENGINEERING_SANDBOX_JOBS_DIR") or (ROOT / "jobs"))
HEARTBEAT = ROOT / "daemon.heartbeat"
WORKER = Path(os.environ.get("ENGINEERING_SANDBOX_WORKER") or (ROOT / "agentworker" / "sandbox-run.sh"))
DSH_BIN = Path(os.environ.get("ENGINEERING_DSH_BIN") or (ROOT / "agentworker" / "runtime" / "dsh" / "lib" / "node_modules" / "@deepseek-ai" / "dsh" / "lib" / "bin.js"))
DSH_HOME = Path(os.environ.get("ENGINEERING_DSH_HOME") or (ROOT / "agentworker" / "runtime" / "dsh-home"))
VENV_BIN = Path(os.environ.get("ENGINEERING_VENV_BIN") or (ROOT / "agentworker" / "runtime" / "venv" / "bin"))
PROFILE_PATCH = os.environ.get("ENGINEERING_PROFILE_PATCH", "").strip()
SANDBOX_IMAGE = os.environ.get("ENGINEERING_SANDBOX_IMAGE", "engineering-sandbox:24.04").strip()
MODEL = os.environ.get("ENGINEERING_MODEL", "deepseek-flash").strip() or "deepseek-flash"
API_KEY = (os.environ.get("DEEPSEEK_API_KEY") or os.environ.get("OPENAI_API_KEY") or "").strip()
API_BASE = (os.environ.get("DEEPSEEK_BASE_URL") or os.environ.get("OPENAI_BASE_URL") or "").strip()
CONCURRENCY = max(1, int(os.environ.get("ENGINEERING_SANDBOX_CONCURRENCY") or 1))
JOB_TIMEOUT_SECONDS = max(60, int(os.environ.get("ENGINEERING_SANDBOX_TIMEOUT_SECONDS") or 3600))
RETENTION_DAYS = max(1, int(os.environ.get("ENGINEERING_SANDBOX_RETENTION_DAYS") or 7))
MAX_JOBS = max(10, int(os.environ.get("ENGINEERING_SANDBOX_MAX_JOBS") or 100))
HEARTBEAT_SECONDS = max(1, int(os.environ.get("ENGINEERING_SANDBOX_HEARTBEAT_SECONDS") or 2))

LOGGER = logging.getLogger("engineering-sandbox")
STOP = threading.Event()
ACTIVE = {}
ACTIVE_LOCK = threading.Lock()


def _log(message):
    LOGGER.info(message)


def _safe_id(value):
    value = str(value or "").strip()
    if not value or len(value) > 160 or not re.fullmatch(r"[A-Za-z0-9._-]+", value):
        raise ValueError("invalid job id")
    return value


def _atomic_write(path, payload):
    tmp = path.with_name("." + path.name + f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def _write_daemon_meta(job_dir, **fields):
    try:
        meta = {}
        path = job_dir / "daemon.json"
        if path.exists():
            try:
                meta = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                meta = {}
        meta.update(fields)
        meta["updatedAt"] = time.time()
        _atomic_write(path, meta)
    except Exception as exc:
        _log(f"write daemon meta failed {job_dir}: {exc}")


def _ensure_dirs():
    QUEUE_DIR.mkdir(parents=True, exist_ok=True)
    JOBS_DIR.mkdir(parents=True, exist_ok=True)
    try:
        # The bot runs as a different local user and writes request files here.
        os.chmod(QUEUE_DIR, 0o777)
    except OSError:
        pass
    try:
        os.chmod(JOBS_DIR, 0o755)
    except OSError:
        pass
    for path in (QUEUE_DIR,):
        for tmp in path.glob(".req_*.tmp"):
            try:
                if time.time() - tmp.stat().st_mtime > 3600:
                    tmp.unlink()
            except OSError:
                pass


def _find_node():
    node = shutil.which("node")
    if node:
        return node
    candidates = [
        "/srv/wxbot/sa-home/runtime/tools/node-v24.22.3-linux-x64/bin/node",
        "/usr/local/bin/node",
        "/usr/bin/node",
    ]
    for candidate in candidates:
        if Path(candidate).is_file():
            return candidate
    return ""


def _worker_env(worker, node, base_env):
    base_path = base_env.get(
        "PATH",
        "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
    )
    env = {
        "PATH": (
            str(worker["venv_bin"])
            + ":"
            + str(Path(node).parent)
            + ":"
            + base_path
        ),
        "HOME": base_env.get("HOME", "/tmp"),
        "TMPDIR": "/tmp",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "TZ": "Asia/Hong_Kong",
        "NODE_ENV": "production",
        "PYTHONUNBUFFERED": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "ENGINEERING_DSH_BIN": str(worker["dsh_bin"]),
        "ENGINEERING_DSH_HOME": str(worker["dsh_home"]),
        "ENGINEERING_VENV_BIN": str(worker["venv_bin"]),
        "ENGINEERING_SANDBOX_IMAGE": SANDBOX_IMAGE,
        "ENGINEERING_MODEL": MODEL,
    }
    if PROFILE_PATCH and Path(PROFILE_PATCH).is_file():
        env["ENGINEERING_PROFILE_PATCH"] = PROFILE_PATCH
    if API_KEY:
        env["DEEPSEEK_API_KEY"] = API_KEY
    if API_BASE:
        env["DEEPSEEK_BASE_URL"] = API_BASE
    return env


_env_path = os.environ.get("PATH", "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin")


def _prepare_worker():
    node = _find_node()
    checks = {
        "worker script": WORKER,
        "DSH runtime": DSH_BIN,
        "DSH home": DSH_HOME / "profiles" / "headless",
        "venv python": VENV_BIN / "python",
    }
    missing = [name for name, path in checks.items() if not Path(path).exists()]
    if not node:
        missing.append("node (not found in PATH)")
    if missing:
        raise RuntimeError("engineering sandbox not configured; missing: " + ", ".join(missing))
    return {
        "worker": WORKER,
        "dsh_bin": DSH_BIN,
        "dsh_home": DSH_HOME,
        "venv_bin": VENV_BIN,
        "node": node,
    }


def _write_failure(job_dir, message):
    state_path = job_dir / "state.json"
    state = {}
    try:
        if state_path.exists():
            state = json.loads(state_path.read_text(encoding="utf-8"))
    except Exception:
        state = {}
    if not isinstance(state, dict):
        state = {}
    if str(state.get("status") or "") in ("completed", "failed", "cancelled"):
        return
    state.update({
        "status": "failed",
        "phase": "failed",
        "progress": int(state.get("progress") or 0),
        "error": str(message)[:4000],
        "result": state.get("result") or {"content": "", "files": []},
        "updatedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    })
    try:
        _atomic_write(state_path, state)
    except Exception as exc:
        _log(f"write failure state failed {job_dir}: {exc}")


def _kill_process(proc):
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except Exception:
        try:
            proc.terminate()
        except Exception:
            pass
    try:
        proc.wait(timeout=5)
    except Exception:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass


def _make_job_readable(job_dir):
    """Worker state files are created 0600 by the shared DSH worker; the bot
    runs as a different local user, so make only non-secret job artifacts
    readable while the worker writes them."""
    try:
        state = job_dir / "state.json"
        if state.exists():
            os.chmod(state, 0o644)
        deliverables = job_dir / "deliverables"
        if deliverables.is_dir():
            os.chmod(deliverables, 0o755)
            for item in deliverables.rglob("*"):
                try:
                    if item.is_dir():
                        os.chmod(item, 0o755)
                    elif item.is_file():
                        os.chmod(item, 0o644)
                except OSError:
                    pass
    except OSError:
        pass


def _run_job(job_id):
    job_dir = JOBS_DIR / job_id
    try:
        worker = _prepare_worker()
        node = worker["node"]
        env = _worker_env(worker, node, {**_os_env_snapshot(), "PATH": _env_path})
        log_path = job_dir / "worker.log"
        _write_daemon_meta(job_dir, status="running", startedAt=time.time())
        with open(log_path, "ab") as log_fh:
            proc = subprocess.Popen(
                [str(worker["worker"]), str(job_dir)],
                cwd=str(ROOT),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=log_fh,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            _log(f"job {job_id} started pid={proc.pid}")
            exit_code = None
            deadline = time.time() + JOB_TIMEOUT_SECONDS
            while proc.poll() is None:
                if time.time() > deadline:
                    _log(f"job {job_id} timed out after {JOB_TIMEOUT_SECONDS}s")
                    _kill_process(proc)
                    _write_failure(job_dir, f"工程任务超过 {JOB_TIMEOUT_SECONDS} 秒未完成，已终止")
                    break
                _make_job_readable(job_dir)
                time.sleep(0.5)
            _make_job_readable(job_dir)
            exit_code = proc.poll()
            if exit_code not in (None, 0):
                state_path = job_dir / "state.json"
                terminal = False
                try:
                    if state_path.exists():
                        terminal = json.loads(state_path.read_text(encoding="utf-8")).get("status") in ("completed", "failed", "cancelled")
                except Exception:
                    terminal = False
                if not terminal:
                    _write_failure(job_dir, f"沙箱 worker 退出（exit={exit_code}），详见 worker.log")
            if exit_code == 0:
                _log(f"job {job_id} finished")
        _write_daemon_meta(job_dir, status="exited", finishedAt=time.time())
    except Exception:
        detail = traceback.format_exc()
        _log(f"job {job_id} crashed: {detail[-1000:]}")
        _write_failure(job_dir, "工程沙箱执行失败，请查看服务日志")
    finally:
        with ACTIVE_LOCK:
            ACTIVE.pop(job_id, None)


def _os_env_snapshot():
    return {k: v for k, v in os.environ.items() if k in (
        "PATH", "HOME", "LANG", "LC_ALL", "TZ", "NODE_ENV",
        "PYTHONUNBUFFERED", "PYTHONDONTWRITEBYTECODE",
    )}


def _claim_request(path):
    try:
        req = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        _log(f"invalid request file {path.name}: {exc}")
        try:
            path.unlink()
        except OSError:
            pass
        return None
    try:
        payload = req.get("payload") if isinstance(req, dict) else None
        job_id = _safe_id((req or {}).get("id")) if isinstance(req, dict) else ""
        if not isinstance(payload, dict) or not str(payload.get("userMessage") or "").strip():
            raise ValueError("missing payload.userMessage")
        job_dir = JOBS_DIR / job_id
        if job_dir.exists():
            raise ValueError("job id already exists")
        job_dir.mkdir(parents=True, exist_ok=False)
        os.chmod(job_dir, 0o755)
        _atomic_write(job_dir / "payload.json", payload)
        _write_daemon_meta(job_dir, id=job_id, status="queued", queuedAt=time.time())
    except Exception as exc:
        _log(f"reject request {path.name}: {exc}")
        try:
            path.unlink()
        except OSError:
            pass
        return None
    try:
        path.unlink()
    except OSError:
        pass
    return job_id


def _prune():
    now = time.time()
    try:
        entries = sorted(
            (p for p in JOBS_DIR.iterdir() if p.is_dir()),
            key=lambda p: p.stat().st_mtime if p.exists() else 0,
            reverse=True,
        )
    except Exception:
        return
    for index, path in enumerate(entries):
        with ACTIVE_LOCK:
            if path.name in ACTIVE:
                continue
        try:
            age = now - path.stat().st_mtime
        except OSError:
            continue
        if index >= MAX_JOBS or age > RETENTION_DAYS * 86400:
            shutil.rmtree(path, ignore_errors=True)


def _heartbeat_loop():
    while not STOP.is_set():
        try:
            HEARTBEAT.write_text(f"{time.time():.3f}\n", encoding="utf-8")
            os.chmod(HEARTBEAT, 0o644)
        except Exception as exc:
            _log(f"heartbeat failed: {exc}")
        STOP.wait(HEARTBEAT_SECONDS)


def _startup_recover():
    # Any request/job left in-flight when the daemon stopped cannot be safely
    # resumed; mark it failed so the bot/client stops polling forever.
    for req in sorted(QUEUE_DIR.glob("req_*.json")):
        try:
            payload = json.loads(req.read_text(encoding="utf-8"))
            job_id = _safe_id(payload.get("id"))
            job_dir = JOBS_DIR / job_id
            if not job_dir.exists():
                job_dir.mkdir(parents=True, exist_ok=True)
                _atomic_write(job_dir / "payload.json", payload.get("payload") or {})
            _write_daemon_meta(job_dir, error="engineering sandbox daemon restarted; request was not started")
            _write_failure(job_dir, "工程沙箱服务重启，任务未开始，请重新提交")
        except Exception:
            pass
        try:
            req.unlink()
        except OSError:
            pass
    for job_dir in JOBS_DIR.iterdir() if JOBS_DIR.exists() else []:
        if not job_dir.is_dir():
            continue
        state_path = job_dir / "state.json"
        try:
            state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {}
        except Exception:
            state = {}
        if str(state.get("status") or "") in ("completed", "failed", "cancelled"):
            continue
        try:
            meta = json.loads((job_dir / "daemon.json").read_text(encoding="utf-8"))
        except Exception:
            meta = {}
        if meta.get("error"):
            continue
        # Worker may be writing state while we inspect; only mark when no active
        # process is tracked (we just started, so none are).
        if str(state.get("status") or "") in ("running", "queued") or state_path.exists() or (job_dir / "payload.json").exists():
            _write_daemon_meta(job_dir, error="engineering sandbox daemon restarted; job was interrupted")
            _write_failure(job_dir, "工程沙箱服务重启，任务被中断，请重新提交")


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [engineering-sandbox] %(message)s")
    _ensure_dirs()
    _startup_recover()
    heartbeat = threading.Thread(target=_heartbeat_loop, name="eng-sandbox-heartbeat", daemon=True)
    heartbeat.start()
    _log(
        "started root=%s worker=%s image=%s concurrency=%d"
        % (ROOT, WORKER, SANDBOX_IMAGE, CONCURRENCY)
    )
    last_prune = 0.0
    while not STOP.is_set():
        try:
            if time.time() - last_prune > 600:
                _prune()
                last_prune = time.time()
            with ACTIVE_LOCK:
                slots = CONCURRENCY - len(ACTIVE)
            if slots > 0:
                for path in sorted(QUEUE_DIR.glob("req_*.json")):
                    with ACTIVE_LOCK:
                        if len(ACTIVE) >= CONCURRENCY:
                            break
                    job_id = _claim_request(path)
                    if not job_id:
                        continue
                    with ACTIVE_LOCK:
                        ACTIVE[job_id] = True
                    threading.Thread(
                        target=_run_job, args=(job_id,), name=f"eng-{job_id}", daemon=True
                    ).start()
        except Exception:
            _log("loop error: " + traceback.format_exc()[-1000:])
        STOP.wait(0.2)


if __name__ == "__main__":
    main()
