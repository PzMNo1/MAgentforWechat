#!/usr/bin/env python3
"""Client for the local shared engineering sandbox (group `生文件` tasks).

The group bot enqueues a request for the standalone engineering-sandbox
daemon, which runs the shared DSH headless worker inside a disposable Docker
sandbox and writes state/deliverables into the job directory.  Everything here
is local filesystem IPC; no web backend or login session is required.
"""
import json
import os
import shutil
import time
import uuid
from pathlib import Path

DEFAULT_ROOT = "/opt/wechat-agent/engineering-sandbox"


class EngineeringSandboxError(RuntimeError):
    pass


class EngineeringSandboxClient:
    def __init__(self, root=None):
        self.root = Path(
            root
            or os.environ.get("WEIXIN_BOT_ENG_SANDBOX_DIR")
            or DEFAULT_ROOT
        )
        self.queue_dir = Path(
            os.environ.get("ENGINEERING_SANDBOX_QUEUE_DIR")
            or (self.root / "queue")
        )
        self.jobs_dir = Path(
            os.environ.get("ENGINEERING_SANDBOX_JOBS_DIR")
            or (self.root / "jobs")
        )
        self.heartbeat_path = self.root / "daemon.heartbeat"
        self.heartbeat_max_age = float(
            os.environ.get("ENGINEERING_SANDBOX_HEARTBEAT_MAX_AGE") or 45
        )

    def _daemon_alive(self):
        try:
            return (
                self.heartbeat_path.exists()
                and (time.time() - self.heartbeat_path.stat().st_mtime)
                <= self.heartbeat_max_age
            )
        except OSError:
            return False

    @staticmethod
    def _safe_id(value):
        value = str(value or "").strip()
        if not value or len(value) > 160:
            raise EngineeringSandboxError("invalid engineering job id")
        if not all(ch.isalnum() or ch in "._-" for ch in value):
            raise EngineeringSandboxError("invalid engineering job id")
        return value

    def submit_engineering(
        self,
        user_message,
        context_messages=None,
        task_type="auto",
        chat_id="",
        message_id="",
        attachment_context="",
        reference_images=None,
        reference_files=None,
        fresh_request=True,
    ):
        if not self._daemon_alive():
            raise EngineeringSandboxError(
                "engineering sandbox daemon is not running "
                f"(heartbeat missing or stale: {self.heartbeat_path})"
            )
        self.queue_dir.mkdir(parents=True, exist_ok=True)
        job_id = "eng_" + time.strftime("%Y%m%d-%H%M%S") + "_" + uuid.uuid4().hex[:10]
        job_id = self._safe_id(job_id)
        payload = {
            "userMessage": str(user_message or ""),
            "messages": context_messages or [],
            "taskType": str(task_type or "auto"),
            "attachmentContext": str(attachment_context or "")[:20000],
            "source": "wechat_group",
            "freshRequest": bool(fresh_request),
            "chatId": str(chat_id or ""),
            "messageId": str(message_id or ""),
        }
        if reference_images:
            payload["referenceImages"] = reference_images[:3]
        if reference_files:
            payload["referenceFiles"] = reference_files[:3]
        envelope = {
            "id": job_id,
            "submittedAt": time.time(),
            "payload": payload,
        }
        dest = self.queue_dir / f"req_{job_id}.json"
        tmp = self.queue_dir / f".req_{job_id}.{os.getpid()}.tmp"
        tmp.write_text(json.dumps(envelope, ensure_ascii=False), encoding="utf-8")
        os.chmod(tmp, 0o644)
        os.replace(tmp, dest)
        return {"id": job_id, "status": "queued"}

    def _read_json(self, path):
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)

    def get_job(self, job_id, include_result=True):
        job_id = self._safe_id(job_id)
        job_dir = self.jobs_dir / job_id
        state_path = job_dir / "state.json"
        try:
            data = self._read_json(state_path)
            if isinstance(data, dict):
                data = dict(data)
                data.setdefault("id", job_id)
                return data
        except FileNotFoundError:
            pass
        except PermissionError:
            # The worker writes state.json atomically as 0600; the daemon
            # republishes it as 0644. Treat the brief gap as still running.
            return {
                "id": job_id,
                "status": "running",
                "phase": "running",
                "progress": 0,
                "result": {"content": "", "files": []},
            }
        except Exception:
            # state.json may be mid-write; let the caller retry on the next poll.
            raise

        daemon_meta = {}
        try:
            daemon_meta = self._read_json(job_dir / "daemon.json")
        except Exception:
            pass
        if isinstance(daemon_meta, dict) and daemon_meta.get("error"):
            return {
                "id": job_id,
                "status": "failed",
                "phase": "failed",
                "progress": 0,
                "error": str(daemon_meta.get("error")),
                "result": {"content": "", "files": []},
            }
        status = "queued" if (job_dir.exists() or daemon_meta) else "queued"
        return {
            "id": job_id,
            "status": status,
            "phase": status,
            "progress": 0,
            "result": {"content": "", "files": []},
        }

    def download_file(self, job_id, name, dest_path):
        job_id = self._safe_id(job_id)
        filename = Path(str(name or "")).name
        if not filename or filename in (".", ".."):
            raise EngineeringSandboxError("invalid deliverable name")
        src = self.jobs_dir / job_id / "deliverables" / filename
        if not src.is_file():
            raise EngineeringSandboxError(f"deliverable not found: {filename}")
        os.makedirs(os.path.dirname(dest_path), exist_ok=True)
        shutil.copyfile(src, dest_path)
        try:
            os.chmod(dest_path, 0o644)
        except OSError:
            pass
        return dest_path
