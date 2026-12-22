#!/usr/bin/env python3
"""Root daemon: process fast local media extraction requests from the group bot."""
import json
import os
import pwd
import shutil
import sys
import time
import traceback
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import importlib.util

spec = importlib.util.spec_from_file_location("wx_media_bridge", os.path.join(os.path.dirname(os.path.abspath(__file__)), "wx-media-bridge.py"))
bridge = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bridge)

_BOT_DIR = Path(os.environ.get("WEIXIN_BOT_DIR", "/opt/wechat-agent/weixin-group-bot"))
REQ_DIR = Path(os.environ.get("WEIXIN_BOT_WXMEDIA_REQ_DIR", _BOT_DIR / "wxmedia_requests"))
CACHE_DIR = Path(os.environ.get("WEIXIN_BOT_WXMEDIA_CACHE_DIR", _BOT_DIR / "wxmedia_cache"))
LOG_PATH = Path(os.environ.get("WEIXIN_BOT_WXMEDIA_LOG", _BOT_DIR / "wxmedia_bridge.log"))
BOT_USER = os.environ.get("WEIXIN_BOT_USER", "wxbot")


def log(message):
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as fh:
            fh.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {message}\n")
    except Exception:
        pass


def chown_bot(path):
    try:
        entry = pwd.getpwnam(BOT_USER)
        os.chown(path, entry.pw_uid, entry.pw_gid)
    except Exception:
        pass


def chown_tree(path):
    try:
        entry = pwd.getpwnam(BOT_USER)
        for root, dirs, files in os.walk(path):
            os.chown(root, entry.pw_uid, entry.pw_gid)
            for name in files:
                os.chown(os.path.join(root, name), entry.pw_uid, entry.pw_gid)
    except Exception:
        pass


def process_request(path):
    request_id = path.name[4:-5]
    resp_path = REQ_DIR / f"resp_{request_id}.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        kind = payload.get("kind") or "image"
        if kind == "quote":
            result = bridge.resolve_quote(
                payload.get("chat") or "",
                int(payload.get("local_id") or 0),
                int(payload.get("create_time") or 0),
                str(CACHE_DIR),
            )
        else:
            result = bridge.extract_media(
                payload.get("chat") or "",
                int(payload.get("local_id") or 0),
                int(payload.get("type_code") or 3),
                int(payload.get("create_time") or 0),
                kind,
                str(CACHE_DIR),
            )
    except Exception as exc:
        result = {"ok": False, "error": str(exc), "trace": traceback.format_exc()[-500:]}
    try:
        if result.get("ok") and result.get("path"):
            chown_bot(result["path"])
        media_path = ((result.get("media") or {}).get("path")) if isinstance(result.get("media"), dict) else None
        if result.get("ok") and media_path and os.path.exists(media_path):
            chown_bot(media_path)
    except Exception:
        pass
    tmp = REQ_DIR / f".resp_{request_id}.tmp"
    tmp.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
    chown_bot(tmp)
    tmp.replace(resp_path)
    chown_bot(resp_path)
    try:
        path.unlink()
    except OSError:
        pass


def main():
    REQ_DIR.mkdir(parents=True, exist_ok=True)
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    chown_tree(REQ_DIR)
    chown_tree(CACHE_DIR)
    log("daemon started")
    while True:
        try:
            for path in sorted(REQ_DIR.glob("req_*.json")):
                process_request(path)
        except Exception as exc:
            log(f"loop error: {exc}")
        time.sleep(0.25)


if __name__ == "__main__":
    raise SystemExit(main())
