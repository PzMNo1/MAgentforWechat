#!/usr/bin/env python3
"""WeChat group trigger bot for the logged-in Linux WeChat runtime.

Watches one group through the runtime's local MCP endpoint. Messages starting with
"生图"/"生视频" call the AISenyu image/video APIs; messages starting with "生文件"
start an isolated one-off engineering task; other messages only trigger a chat
reply when the bot is @mentioned or when the message quotes the bot's own message
(chat keeps group memory, engineering does not).
"""
import argparse
import base64
import hashlib
import html
import json
import logging
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.request
from collections import deque
from logging.handlers import RotatingFileHandler

import aisenyu_client as aisenyu
import engineering_sandbox_client as eng_sandbox_mod
import group_memory
import paomian_client as paomian

BOT_DIR = os.environ.get("WEIXIN_BOT_DIR", "/opt/wechat-agent/weixin-group-bot")
STATE_FILE = os.environ.get("WEIXIN_BOT_STATE_FILE", os.path.join(BOT_DIR, "state.json"))
LOG_FILE = os.environ.get("WEIXIN_BOT_LOG_FILE", os.path.join(BOT_DIR, "bot.log"))
ENV_FILE = os.environ.get("WEIXIN_BOT_ENV_FILE", os.path.join(BOT_DIR, "aisenyu.env"))
TOKEN_FILE = os.environ.get("WEIXIN_BOT_TOKEN_FILE", "/opt/wechat-agent/weixin-runtime/api-token")
MCP_BASE = os.environ.get("WEIXIN_BOT_MCP_BASE", "http://127.0.0.1:3000")
FILES_BOT_DIR = os.environ.get("WEIXIN_BOT_FILES_DIR", "/opt/wechat-agent/weixin-runtime/files/bot")
FILES_CONTAINER_DIR = "/config/files/bot"
GROUP_USERNAME = os.environ.get("WEIXIN_BOT_CHAT_USERNAME", "your-primary-group@chatroom")
GROUP_NAME = os.environ.get("WEIXIN_BOT_CHAT_NAME", "Your Primary Group")
# Optional extra groups; WEIXIN_BOT_GROUPS (JSON list) overrides this list.
DEFAULT_EXTRA_GROUPS = []


def _load_groups():
    groups = [{"name": GROUP_NAME, "username": GROUP_USERNAME}]
    for item in DEFAULT_EXTRA_GROUPS:
        if item.get("username") and all(g["username"] != item["username"] for g in groups):
            groups.append(dict(item))
    raw = os.environ.get("WEIXIN_BOT_GROUPS", "").strip()
    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                loaded = []
                for item in parsed:
                    if not isinstance(item, dict):
                        continue
                    username = str(item.get("username") or "").strip()
                    name = str(item.get("name") or "").strip()
                    if username and name and all(g["username"] != username for g in loaded):
                        loaded.append({"name": name, "username": username})
                if loaded:
                    groups = loaded
        except Exception:
            pass
    return groups


GROUPS = _load_groups()
GROUP_NAMES = {g["username"]: g["name"] for g in GROUPS}

# Users in this list are ignored completely: no @ replies, no image/video/engineering
# jobs, no memory recording. Tokens can be wxid, group nickname/display name, or a
# custom id; configure via WEIXIN_BOT_BLOCKED_USERS and/or blocked_users.txt.
BLOCKED_USERS_FILE = os.environ.get(
    "WEIXIN_BOT_BLOCKED_USERS_FILE", os.path.join(BOT_DIR, "blocked_users.txt")
)
_BLOCKED_USERS_CACHE = {"key": None, "tokens": set()}


def blocked_user_tokens():
    tokens = {
        part.strip().lower()
        for part in re.split(r"[,;\n]+", os.environ.get("WEIXIN_BOT_BLOCKED_USERS", ""))
        if part.strip()
    }
    try:
        stat = os.stat(BLOCKED_USERS_FILE)
        key = (stat.st_mtime_ns, stat.st_size)
        if _BLOCKED_USERS_CACHE["key"] != key:
            file_tokens = set()
            with open(BLOCKED_USERS_FILE, "r", encoding="utf-8") as fh:
                for raw in fh:
                    line = raw.split("#", 1)[0].strip()
                    for part in re.split(r"[,;\n]+", line):
                        if part.strip():
                            file_tokens.add(part.strip().lower())
            _BLOCKED_USERS_CACHE["tokens"] = file_tokens
            _BLOCKED_USERS_CACHE["key"] = key
        tokens |= _BLOCKED_USERS_CACHE["tokens"]
    except OSError:
        pass
    return tokens


def message_identity_values(msg):
    return (
        msg.get("sender"),
        msg.get("sender_username"),
        msg.get("sender_group_nickname"),
        msg.get("sender_contact_display"),
    )


def is_blocked_message(msg):
    tokens = blocked_user_tokens()
    if not tokens:
        return False
    return any(str(value or "").strip().lower() in tokens for value in message_identity_values(msg))


def is_blocked_job(job):
    tokens = blocked_user_tokens()
    if not tokens:
        return False
    return any(str(value or "").strip().lower() in tokens for value in message_identity_values(job))


SELF_DISPLAY = os.environ.get("WEIXIN_BOT_SELF_NAME", "Bot Display Name")
SELF_WXID = os.environ.get("WEIXIN_BOT_SELF_WXID", "wxid_bot")
SELF_GROUP_NICK = os.environ.get("WEIXIN_BOT_SELF_GROUP_NICK", "群助手（AI版）")
SELF_NAMES = {SELF_DISPLAY, SELF_GROUP_NICK}
ALLOW_SELF = os.environ.get("WEIXIN_BOT_ALLOW_SELF", "") == "1"
POLL_SECONDS = max(0.5, float(os.environ.get("WEIXIN_BOT_POLL_SECONDS", "1.5")))
MAX_WORKERS = max(1, int(os.environ.get("WEIXIN_BOT_WORKERS", "6")))
PROMPT_MAX_CHARS = 2000
_MENTION_ALIASES = [
    x.strip() for x in os.environ.get("WEIXIN_BOT_MENTION_NAMES", "").split(",") if x.strip()
]
_MENTION_ALIASES += [x for x in (SELF_GROUP_NICK, SELF_DISPLAY, SELF_WXID) if x]
_MENTION_ALIASES = list(dict.fromkeys(_MENTION_ALIASES))
MENTION_RE = re.compile(
    r"@\s*(?:" + "|".join(re.escape(x) for x in sorted(_MENTION_ALIASES, key=len, reverse=True)) +
    r")(?=[\s\u2005\u200b:：,，]|$)",
    re.IGNORECASE,
)
MEDIA_HINT_RE = re.compile(
    r"图|照片|截图|截屏|这张|图片|识图|看懂|识别|文字|ocr|文件|文档|pdf|word|ppt|表格|附件|刚才|上面",
    re.IGNORECASE,
)
OCR_HINT_RE = re.compile(
    r"(?i)\bocr\b|识别.{0,8}(文字|文本|字)|提取.{0,8}(文字|文本|字)|(图片|图里|图中|截图|文件|文档).{0,8}(文字|文本)"
)
_DOC_EXT_RE = re.compile(
    r"([^\s\[\]【】/\\]+\.(?:pdf|docx?|pptx?|xlsx?|csv|txt|md|json|ya?ml|html?|htm|"
    r"zip|rar|7z|tar|gz|svg|xml|sql|py|js|ts|css|java|c|cc|cpp|h|go|rs|sh|log|"
    r"mp3|wav|m4a|png|jpe?g|gif|webp))",
    re.IGNORECASE,
)
URL_RE = re.compile(r'https?://[^\s<>"\'）】》]+', re.IGNORECASE)
_FILE_MARKER_RE = re.compile(r"\[(?:文件|附件)\]\s*([^\s\[\]【】/\\]+)")
IMAGE_CROP_SCRIPT = os.environ.get("WEIXIN_BOT_IMAGE_CROP_SCRIPT", os.path.join(BOT_DIR, "image_crop.py"))
PYTHON_WITH_PIL = os.environ.get("WEIXIN_BOT_PIL_PYTHON", sys.executable)
WXMEDIA_REQ_DIR = os.environ.get("WEIXIN_BOT_WXMEDIA_REQ_DIR", os.path.join(BOT_DIR, "wxmedia_requests"))
MAX_REFERENCE_FILES = 2
MAX_REFERENCE_FILE_BYTES = 6 * 1024 * 1024
MAX_REFERENCE_FILE_TOTAL_BYTES = 8 * 1024 * 1024
ENGINEERING_CONTEXT_MAX_CHARS = 5800


_IGNORED_URL_HOSTS = ("wx.qlogo.cn", "wxapp.tc.qq.com")


def extract_urls(text, limit=5):
    found = []
    for url in URL_RE.findall(html.unescape(str(text or ""))):
        cleaned = html.unescape(url).rstrip("。，、；：！？）】》\"'")
        if not cleaned:
            continue
        if any(host in cleaned for host in _IGNORED_URL_HOSTS):
            continue
        if "support.weixin.qq.com/security/readtemplate" in cleaned:
            continue
        if cleaned not in found:
            found.append(cleaned)
        if len(found) >= limit:
            break
    return found


def extract_quoted_payload(msg):
    content = str(msg.get("content") or "")
    if msg.get("type_id") != "appmsg" or not content.startswith("[引用]"):
        return {}
    parts = re.split(r"\n\s*↳", content, maxsplit=1)
    body = re.sub(r"^\[引用\]\s*", "", parts[0]).strip()
    quoted = parts[1] if len(parts) > 1 else content
    media_kind = ""
    if re.search(r"<img\b", quoted, re.IGNORECASE):
        media_kind = "image"
    elif re.search(r"<video\b", quoted, re.IGNORECASE):
        media_kind = "video"
    elif re.search(r"\[(?:文件|附件)\]", quoted) and (
        _FILE_MARKER_RE.search(quoted) or _DOC_EXT_RE.search(quoted)
    ):
        media_kind = "file"
    quoted_sender = ""
    sender_match = re.match(r"\s*([^:\n]+):", quoted)
    if sender_match:
        quoted_sender = sender_match.group(1).strip()
    return {
        "text": body,
        "quoted": quoted,
        "quoted_sender": quoted_sender,
        "media_kind": media_kind,
        "urls": extract_urls(content, 5),
    }


def extract_message_text(msg):
    content = str(msg.get("content") or "").strip()
    if msg.get("type_code") == 1 and msg.get("type_id") == "text":
        return content
    if msg.get("type_id") == "appmsg":
        if content.startswith("[引用]"):
            return extract_quoted_payload(msg).get("text") or ""
        if re.search(r"https?://", content) or re.match(r"^\[(?:链接|文章|分享|视频号|小程序)", content):
            return content[:2000]
    return ""

logger = logging.getLogger("weixin-group-bot")


def setup_logging():
    logger.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    stream = logging.StreamHandler(sys.stdout)
    stream.setFormatter(fmt)
    logger.addHandler(stream)
    try:
        fileh = RotatingFileHandler(LOG_FILE, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8")
        fileh.setFormatter(fmt)
        logger.addHandler(fileh)
    except Exception as exc:
        logger.warning("cannot open log file %s: %s", LOG_FILE, exc)
    client_logger = logging.getLogger("paomian_client")
    client_logger.setLevel(logging.INFO)
    client_logger.handlers = list(logger.handlers)
    client_logger.propagate = False


class McpError(RuntimeError):
    pass


class McpClient:
    def __init__(self, base=MCP_BASE, token_file=TOKEN_FILE):
        self.base = base.rstrip("/")
        self.token_file = token_file
        self._id = 0

    def _token(self):
        with open(self.token_file, "r", encoding="utf-8") as fh:
            return fh.read().strip()

    def request(self, payload, timeout=90):
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            self.base + "/mcp",
            data=data,
            headers={
                "Authorization": "Bearer " + self._token(),
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")[:600]
            raise McpError(f"HTTP {exc.code}: {body}") from None
        except Exception as exc:
            raise McpError(f"request failed: {exc}") from None
        if not raw.strip():
            return None
        if raw.lstrip().startswith("{"):
            return json.loads(raw)
        for line in raw.splitlines():
            if line.startswith("data:"):
                return json.loads(line[5:].strip())
        raise McpError(f"unexpected MCP response: {raw[:300]}")

    def call(self, tool, arguments=None, timeout=90):
        self._id += 1
        resp = self.request(
            {
                "jsonrpc": "2.0",
                "id": self._id,
                "method": "tools/call",
                "params": {"name": tool, "arguments": arguments or {}},
            },
            timeout=timeout,
        )
        if resp is None:
            raise McpError(f"{tool}: empty response")
        if "error" in resp:
            raise McpError(f"{tool}: {json.dumps(resp['error'], ensure_ascii=False)[:500]}")
        result = resp.get("result") or {}
        text = "\n".join(
            item.get("text", "")
            for item in result.get("content", [])
            if item.get("type") == "text"
        )
        if result.get("isError"):
            raise McpError(f"{tool}: {text[:800]}")
        return result, text


def mcp_json(mcp, tool, arguments=None, timeout=60):
    _, text = mcp.call(tool, arguments or {}, timeout=timeout)
    try:
        return json.loads(text)
    except Exception:
        raise McpError(f"{tool}: response is not JSON: {text[:300]}")


def tree_nodes(root):
    if isinstance(root, dict):
        yield root
        for child in root.get("children") or []:
            yield from tree_nodes(child)
    elif isinstance(root, list):
        for child in root:
            yield from tree_nodes(child)


def center(bounds):
    return [int(round(bounds["x"] + bounds["w"] / 2.0)), int(round(bounds["y"] + bounds["h"] / 2.0))]


def is_main_wechat(window):
    return (
        window.get("app_id") == "wechat"
        and window.get("title") == "微信"
        and window.get("mapped")
        and window.get("type") == "normal"
        and isinstance(window.get("rect"), list)
        and len(window["rect"]) == 4
    )


class WeChatUI:
    def __init__(self, mcp):
        self.mcp = mcp

    def desktop_windows(self):
        data = mcp_json(self.mcp, "ui_desktop", {}, timeout=30)
        return data.get("windows") or []

    def ui_tool(self, name, arguments=None, timeout=45):
        return self.mcp.call("ui_tool", {"name": name, "arguments": arguments or {}}, timeout=timeout)

    def window_tree(self, wid):
        data = mcp_json(self.mcp, "ui_window_tree", {"id": wid}, timeout=30)
        return data.get("tree") or data

    def main_window(self, launch_if_missing=True):
        wins = [w for w in self.desktop_windows() if is_main_wechat(w)]
        if not wins and launch_if_missing:
            try:
                self.ui_tool("launch", {"app": "wechat"})
            except Exception:
                pass
            time.sleep(1.5)
            wins = [w for w in self.desktop_windows() if is_main_wechat(w)]
        if not wins:
            raise McpError("WeChat main window not found")
        return max(wins, key=lambda w: (w["rect"][2] or 0) * (w["rect"][3] or 0))

    def click(self, bounds):
        x, y = center(bounds)
        self.ui_tool("click", {"at": [x, y]})

    def open_chat(self, wid, chat_name):
        self.ui_tool("look", {"window": wid})
        root = self.window_tree(wid)
        # Clicking the already-selected conversation can leave the chat pane blank
        # on this WeChat build, so only click the list item when it is not already open.
        if self._header_matches(root, chat_name):
            return root
        item = self._find_chat_item(root, chat_name)
        if item is not None:
            self.click(item["bounds"])
        else:
            # Fallback: use the search box at the top of the conversation list.
            search = next(
                (
                    n for n in tree_nodes(root)
                    if n.get("role") == "text" and (n.get("name") or "") == "搜索" and n.get("bounds")
                ),
                None,
            )
            if search is None:
                raise McpError(f"chat {chat_name!r} not visible and search field not found")
            self.click(search["bounds"])
            time.sleep(0.3)
            self.ui_tool("type", {"text": chat_name})
            time.sleep(1.2)
            root = self.window_tree(wid)
            item = self._find_chat_item(root, chat_name, contains=True)
            if item is None:
                raise McpError(f"chat {chat_name!r} not found in search results")
            self.click(item["bounds"])
        deadline = time.time() + 5
        while time.time() < deadline:
            time.sleep(0.4)
            root = self.window_tree(wid)
            if self._header_matches(root, chat_name):
                return root
        raise McpError(f"chat {chat_name!r} did not open")

    def _find_chat_item(self, root, chat_name, contains=False):
        for node in tree_nodes(root):
            if node.get("role") != "list item" or not node.get("bounds"):
                continue
            name = node.get("name") or ""
            if (chat_name in name) if contains else name.startswith(chat_name + "\n"):
                return node
        # Some themes omit the trailing newline. Match exact label as a fallback.
        for node in tree_nodes(root):
            if node.get("role") != "list item" or not node.get("bounds"):
                continue
            name = node.get("name") or ""
            if name == chat_name:
                return node
        return None

    def _header_matches(self, root, chat_name):
        for node in tree_nodes(root):
            if node.get("role") == "label" and isinstance(node.get("name"), str):
                name = node["name"]
                if name == chat_name or name.startswith(chat_name + "("):
                    return True
        return False

    def _wait_file_dialog(self, main_id, timeout=8):
        deadline = time.time() + timeout
        while time.time() < deadline:
            for w in self.desktop_windows():
                if (
                    w.get("app_id") == "wechat"
                    and w.get("id") != main_id
                    and w.get("title") == "选择文件"
                    and w.get("mapped")
                ):
                    return w
            time.sleep(0.25)
        return None

    def _dialog_still_open(self, dialog_id):
        for w in self.desktop_windows():
            if w.get("id") == dialog_id and w.get("mapped"):
                return True
        return False

    def _choose_file(self, main_id, container_path):
        self.click_button(main_id, "发送文件")
        dialog = self._wait_file_dialog(main_id)
        if dialog is None:
            raise McpError("file chooser did not open")
        dialog_id = dialog["id"]
        try:
            self.ui_tool("look", {"window": dialog_id})
            root = self.window_tree(dialog_id)
            fields = [
                n for n in tree_nodes(root)
                if n.get("role") == "text" and n.get("bounds") and n["bounds"].get("w", 0) > 200
            ]
            if fields:
                self.click(fields[0]["bounds"])
                time.sleep(0.2)
                self.ui_tool("key", {"keys": "ctrl+a"})
            self.ui_tool("type", {"text": container_path})
            time.sleep(0.3)
            self.ui_tool("key", {"keys": "Return"})
            deadline = time.time() + 6
            while time.time() < deadline:
                if not self._dialog_still_open(dialog_id):
                    return
                time.sleep(0.25)
            # Press Return / click 打开 once more in case the filename entry needed confirmation.
            root = self.window_tree(dialog_id)
            open_btn = next(
                (n for n in tree_nodes(root) if n.get("role") == "button" and (n.get("name") or "") == "打开" and n.get("bounds")),
                None,
            )
            if open_btn is not None:
                self.click(open_btn["bounds"])
                time.sleep(0.8)
                if not self._dialog_still_open(dialog_id):
                    return
            raise McpError("file chooser stayed open after selecting file")
        except Exception:
            # Best effort cleanup so a stuck dialog does not block future sends.
            try:
                if self._dialog_still_open(dialog_id):
                    wins = [w for w in self.desktop_windows() if w.get("id") == dialog_id]
                    if wins:
                        self.mcp.call("ui_window_action", {"id": dialog_id, "verb": "close"}, timeout=15)
            except Exception:
                pass
            raise

    def click_button(self, wid, label):
        root = self.window_tree(wid)
        button = next(
            (
                n for n in tree_nodes(root)
                if n.get("role") == "button" and (n.get("name") or "") == label and n.get("bounds")
            ),
            None,
        )
        if button is None:
            raise McpError(f"button {label!r} not found in WeChat window")
        self.click(button["bounds"])

    def latest_cursor(self, chat_username=None):
        last_exc = None
        data = None
        for attempt in range(3):
            try:
                data = mcp_json(
                    self.mcp,
                    "wx_history",
                    {"chat": chat_username or GROUP_USERNAME, "limit": 1},
                    timeout=45,
                )
                break
            except Exception as exc:
                last_exc = exc
                if attempt < 2:
                    time.sleep(1.0)
        if data is None:
            raise last_exc
        msgs = data.get("messages") or []
        if not msgs:
            return (0, 0)
        last = msgs[-1]
        return (int(last.get("timestamp") or 0), int(last.get("local_id") or 0))

    def _find_input_node(self, root, main_rect):
        return next(
            (
                n for n in tree_nodes(root)
                if n.get("role") == "text" and n.get("bounds")
                and n["bounds"].get("w", 0) > 300 and n["bounds"].get("h", 0) >= 30
                and n["bounds"].get("y", 0) > main_rect[1] + main_rect[3] * 0.5
            ),
            None,
        )

    def _clear_pending_input(self, main, root):
        for node in tree_nodes(root):
            if node.get("role") == "button" and (node.get("name") or "") == "删除引用消息" and node.get("bounds"):
                self.click(node["bounds"])
                time.sleep(0.15)
                break
        root = self.window_tree(main["id"])
        input_node = self._find_input_node(root, main["rect"])
        if input_node is not None:
            self.click(input_node["bounds"])
            time.sleep(0.2)
            self.ui_tool("key", {"keys": "ctrl+a"})
            self.ui_tool("key", {"keys": "BackSpace"})
            time.sleep(0.1)
        return root

    def _find_message_item(self, root, text, main_rect):
        threshold_x = main_rect[0] + main_rect[2] * 0.34
        needle = re.sub(r"\s+", "", str(text or ""))[:80]
        if not needle:
            return None
        candidates = []
        for node in tree_nodes(root):
            if node.get("role") != "list item" or not node.get("bounds"):
                continue
            bounds = node["bounds"]
            if bounds.get("x", 0) < threshold_x or bounds.get("w", 0) < 300:
                continue
            primary = (node.get("name") or "").split("\n引用", 1)[0]
            name = re.sub(r"\s+", "", primary)
            if not name or re.fullmatch(r"\d{1,2}:\d{2}", name):
                continue
            if needle[:16] in name:
                candidates.append((int(bounds.get("y", 0)), node))
        if not candidates:
            return None
        candidates.sort(key=lambda pair: pair[0])
        return candidates[-1][1]

    def _chat_scroll_point(self, main_rect):
        return [
            int(main_rect[0] + main_rect[2] * 0.70),
            int(main_rect[1] + main_rect[3] * 0.42),
        ]

    def _find_message_item_scrolling(self, main_id, root, quote_text, main_rect, scroll_up=False):
        target = self._find_message_item(root, quote_text, main_rect)
        if target is not None or not scroll_up:
            return target
        # The open chat may have been left scrolled up; new messages live at the bottom.
        root = self._scroll_chat_to_bottom(main_id, main_rect)
        target = self._find_message_item(root, quote_text, main_rect)
        if target is not None:
            return target
        point = self._chat_scroll_point(main_rect)
        for _ in range(4):
            self.ui_tool("scroll", {"direction": "up", "amount": 5, "at": point})
            time.sleep(0.45)
            root = self.window_tree(main_id)
            target = self._find_message_item(root, quote_text, main_rect)
            if target is not None:
                return target
        return None

    def _scroll_chat_to_bottom(self, main_id, main_rect):
        try:
            self.ui_tool(
                "scroll",
                {"direction": "down", "amount": 30, "at": self._chat_scroll_point(main_rect)},
            )
            time.sleep(0.4)
        except Exception:
            pass
        return self.window_tree(main_id)

    def _quote_message_via_menu(self, root, quote_text, main_rect, main_id=None):
        main_id = main_id or self.main_window()["id"]
        target = self._find_message_item_scrolling(
            main_id, root, quote_text, main_rect, scroll_up=True
        )
        if target is None:
            self._scroll_chat_to_bottom(main_id, main_rect)
            return False
        bounds = target["bounds"]
        cx = int(bounds["x"] + 80)
        cy = int(bounds["y"] + min(max(bounds["h"] // 2, 20), 55))
        self.ui_tool("click", {"at": [cx, cy], "button": "right"})
        time.sleep(0.5)
        # Context menu is not in AT-SPI; 引用 sits at a stable offset for text messages.
        self.ui_tool("click", {"at": [cx + 55, cy + 301], "button": "left"})
        time.sleep(0.5)
        root_now = self.window_tree(main_id)
        quoted = any(
            (node.get("name") or "").startswith("引用 ") and "的消息" in (node.get("name") or "")
            for node in tree_nodes(root_now)
        )
        if quoted:
            self._scroll_chat_to_bottom(main_id, main_rect)
        return quoted

    def _insert_mention(self, main_id, mention_name):
        name = str(mention_name or "").strip()
        if not name:
            return False
        # 昵称含空格时整串输入会让微信 @ 搜索弹窗提前关闭，改用一个足够独特的片段过滤。
        if re.search(r"\s", name):
            queries = sorted([p for p in re.split(r"\s+", name) if p], key=len, reverse=True)
        else:
            queries = [name]
        for query in queries:
            self.ui_tool("type", {"text": "@"})
            popup = None
            deadline = time.time() + 2.5
            while time.time() < deadline:
                for win in self.desktop_windows():
                    if win.get("app_id") != "wechat" or win.get("id") == main_id:
                        continue
                    rect = win.get("rect") or []
                    if len(rect) == 4 and rect[2] <= 420 and rect[3] <= 520 and win.get("mapped"):
                        popup = win
                        break
                if popup:
                    break
                time.sleep(0.15)
            if popup is None:
                self.ui_tool("key", {"keys": "BackSpace"})
                return False
            self.ui_tool("type", {"text": query})
            time.sleep(0.6)
            current = next(
                (win for win in self.desktop_windows() if win.get("id") == popup.get("id")),
                None,
            )
            if current is not None:
                rect = current.get("rect") or popup.get("rect") or [0, 0, 0, 0]
                # 单候选弹窗高度约 40px；多行候选时不能盲点第一行，换更独特的片段再试。
                if len(rect) == 4 and rect[3] <= 48:
                    self.ui_tool("click", {"at": [rect[0] + rect[2] // 2, rect[1] + 20]})
                    time.sleep(0.35)
                    return True
            # 清掉这次尝试的输入，换下一个片段。
            self.ui_tool("key", {"keys": "ctrl+a"})
            self.ui_tool("key", {"keys": "BackSpace"})
            time.sleep(0.2)
        self.ui_tool("key", {"keys": "ctrl+a"})
        self.ui_tool("key", {"keys": "BackSpace"})
        return False

    def send_text(self, text, chat_name=None, chat_username=None, quote_text=None, mention_name=None):
        chat_name = chat_name or GROUP_NAME
        chat_username = chat_username or GROUP_USERNAME
        text = re.sub(r"\s*\n+\s*", " ", str(text or "")).strip()
        if not text:
            raise McpError("refusing to send an empty text message")
        with UI_LOCK:
            main = self.main_window()
            try:
                before = self.latest_cursor(chat_username)
                root = self.open_chat(main["id"], chat_name)
                root = self._clear_pending_input(main, root)
                # Wait for the chat pane/input to settle before quoting.
                for _ in range(4):
                    if self._find_input_node(root, main["rect"]) is not None:
                        break
                    time.sleep(0.4)
                    root = self.window_tree(main["id"])
                quote_ok = False
                if quote_text:
                    try:
                        quote_ok = self._quote_message_via_menu(root, quote_text, main["rect"], main["id"])
                    except Exception as exc:
                        logger.warning("quote reply setup failed: %s", exc)
                        quote_ok = False
                    logger.info("quote reply setup for %r: %s", str(quote_text)[:40], quote_ok)
                    if quote_ok:
                        root = self.window_tree(main["id"])
                threshold_x = main["rect"][0] + main["rect"][2] * 0.34
                before_ui = [
                    (n.get("name") or "") for n in tree_nodes(root)
                    if n.get("role") == "list item" and n.get("bounds") and n["bounds"].get("x", 0) >= threshold_x
                ]
                input_node = None
                for _ in range(5):
                    input_node = self._find_input_node(root, main["rect"])
                    if input_node is not None:
                        break
                    time.sleep(0.4)
                    root = self.window_tree(main["id"])
                if input_node is None and quote_ok:
                    # A stuck quote bar can hide the input; drop the quote and retry plain.
                    self._clear_pending_input(main, root)
                    quote_ok = False
                    root = self.window_tree(main["id"])
                    input_node = self._find_input_node(root, main["rect"])
                if input_node is None:
                    raise McpError("chat input box not found")
                self.click(input_node["bounds"])
                time.sleep(0.25)
                if not quote_ok:
                    self.ui_tool("key", {"keys": "ctrl+a"})
                    self.ui_tool("key", {"keys": "BackSpace"})
                if mention_name:
                    try:
                        mention_ok = self._insert_mention(main["id"], mention_name)
                        logger.info("mention insertion for %r: %s", mention_name, mention_ok)
                    except Exception as exc:
                        logger.warning("mention insertion failed: %s", exc)
                self.ui_tool("type", {"text": text})
                time.sleep(0.3)
                self.ui_tool("key", {"keys": "Return"})
                deadline = time.time() + 18
                snippet = text[:40]
                while time.time() < deadline:
                    time.sleep(1.0)
                    try:
                        data = mcp_json(self.mcp, "wx_history", {"chat": chat_username, "limit": 8}, timeout=45)
                    except Exception as exc:
                        logger.warning("text send verification error: %s", exc)
                        continue
                    for msg in reversed(data.get("messages") or []):
                        cursor = (int(msg.get("timestamp") or 0), int(msg.get("local_id") or 0))
                        if cursor <= before:
                            continue
                        content = str(msg.get("content") or "")
                        if (
                            msg.get("sender") in SELF_NAMES
                            and msg.get("type_id") in ("text", "appmsg")
                            and snippet[:20] in content
                        ):
                            logger.info("text sent to group (db): local_id=%s", msg.get("local_id"))
                            return True
                    try:
                        root_now = self.window_tree(main["id"])
                        for node in tree_nodes(root_now):
                            if node.get("role") != "list item" or not node.get("bounds"):
                                continue
                            if node["bounds"].get("x", 0) < threshold_x:
                                continue
                            name = node.get("name") or ""
                            if name not in before_ui and snippet[:20] in name:
                                logger.info("text sent to group (ui): %r", name[:80])
                                return True
                    except Exception as exc:
                        logger.warning("text UI verification error: %s", exc)
            except Exception:
                try:
                    main_now = self.main_window()
                    self._clear_pending_input(main_now, self.window_tree(main_now["id"]))
                except Exception:
                    pass
                raise
            raise McpError("text send was not confirmed in wx history or UI")

    def _chat_media_items(self, root, main_rect):
        """Names of visible chat message items that look like image/video messages."""
        threshold_x = main_rect[0] + main_rect[2] * 0.34
        names = []
        for node in tree_nodes(root):
            if node.get("role") != "list item" or not node.get("bounds"):
                continue
            b = node["bounds"]
            if b.get("x", 0) < threshold_x:
                continue
            name = node.get("name") or ""
            if "图片" in name or "视频" in name:
                names.append(name)
        return names

    def _chat_message_items(self, root, main_rect):
        """Ordered visible chat message item names in the conversation pane."""
        threshold_x = main_rect[0] + main_rect[2] * 0.34
        items = []
        for node in tree_nodes(root):
            if node.get("role") != "list item" or not node.get("bounds"):
                continue
            b = node["bounds"]
            if b.get("x", 0) < threshold_x:
                continue
            name = node.get("name") or ""
            if not name or re.fullmatch(r"\d{1,2}:\d{2}", name.strip()):
                continue
            items.append((name, int(b.get("y", 0))))
        items.sort(key=lambda pair: pair[1])
        return [name for name, _ in items]

    def send_media(self, container_path, kind, chat_name=None, chat_username=None):
        chat_name = chat_name or GROUP_NAME
        chat_username = chat_username or GROUP_USERNAME
        with UI_LOCK:
            main = self.main_window()
            before = self.latest_cursor(chat_username)
            root = self.open_chat(main["id"], chat_name)
            root = self._clear_pending_input(main, root)
            media_before = self._chat_media_items(root, main["rect"])
            items_before = self._chat_message_items(root, main["rect"])
            self._choose_file(main["id"], container_path)
            wait_ready = 1.6 if kind == "image" else (3.0 if kind == "video" else 2.0)
            time.sleep(wait_ready)
            root = self.window_tree(main["id"])
            send_btn = next(
                (
                    n for n in tree_nodes(root)
                    if n.get("role") == "button" and (n.get("name") or "") == "发送" and n.get("bounds")
                ),
                None,
            )
            if send_btn is None:
                raise McpError("send button not found after selecting media")
            self.click(send_btn["bounds"])
            deadline = time.time() + 35
            while time.time() < deadline:
                time.sleep(1.2)
                # 1) Prefer authoritative evidence from the local message database.
                try:
                    data = mcp_json(
                        self.mcp,
                        "wx_history",
                        {"chat": chat_username, "limit": 8},
                        timeout=45,
                    )
                    for msg in reversed(data.get("messages") or []):
                        cursor = (int(msg.get("timestamp") or 0), int(msg.get("local_id") or 0))
                        if cursor <= before:
                            continue
                        if msg.get("sender") in SELF_NAMES and msg.get("type_id") in ("image", "video", "file", "appmsg"):
                            logger.info(
                                "media sent to group (db): type=%s local_id=%s timestamp=%s",
                                msg.get("type_id"), msg.get("local_id"), msg.get("timestamp"),
                            )
                            return True
                except Exception as exc:
                    logger.warning("history verification error: %s", exc)
                # 2) Video messages may not appear in wx_history immediately (or at all); the
                # chat bubble is enough evidence once a new media item appears in the open chat.
                try:
                    root_now = self.window_tree(main["id"])
                    media_after = [n for n in self._chat_media_items(root_now, main["rect"])]
                    items_after = self._chat_message_items(root_now, main["rect"])
                    last_media = items_after[-1] if items_after else ""
                    expected_name = os.path.basename(container_path)
                    tail_text = "\n".join(items_after[-3:])
                    before_text = "\n".join(items_before[-3:])
                    name_match = bool(expected_name) and expected_name[:20] in tail_text and expected_name[:20] not in before_text
                    tail_media = any(("图片" in item or "视频" in item) for item in items_after[-2:])
                    if (items_after != items_before and tail_media) or len(media_after) > len(media_before) or name_match:
                        logger.info(
                            "media sent to group (ui): last item %r, media items %d -> %d",
                            last_media[:80], len(media_before), len(media_after),
                        )
                        return True
                except Exception as exc:
                    logger.warning("UI verification error: %s", exc)
            raise McpError("media send was not confirmed in wx history or UI")

UI_LOCK = threading.Lock()


class StateStore:
    def __init__(self, path):
        self.path = path
        self.lock = threading.RLock()
        self.data = {"cursor": None, "cursors": {}, "jobs": {}}
        self._load()

    def _load(self):
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                data.setdefault("cursor", None)
                data.setdefault("cursors", {})
                data.setdefault("jobs", {})
                self.data = data
        except FileNotFoundError:
            pass
        except Exception as exc:
            logger.warning("failed to load state %s: %s; starting fresh", self.path, exc)

    def _save_locked(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(self.data, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self.path)

    def cursor(self, group=None):
        key = group or GROUP_USERNAME
        with self.lock:
            if key == GROUP_USERNAME:
                return tuple(self.data["cursor"]) if self.data.get("cursor") else None
            value = (self.data.get("cursors") or {}).get(key)
            return tuple(value) if value else None

    def set_cursor(self, cursor, group=None):
        key = group or GROUP_USERNAME
        with self.lock:
            entry = [int(cursor[0]), int(cursor[1])]
            if key == GROUP_USERNAME:
                self.data["cursor"] = entry
            self.data.setdefault("cursors", {})[key] = entry
            self._save_locked()

    def add_job(self, job):
        with self.lock:
            jobs = self.data.setdefault("jobs", {})
            if job["id"] in jobs:
                return False
            jobs[job["id"]] = job
            self._save_locked()
            return True

    def update_job(self, job_id, **fields):
        with self.lock:
            job = self.data.setdefault("jobs", {}).get(job_id)
            if not job:
                return
            job.update(fields)
            self._save_locked()

    def remove_job(self, job_id):
        with self.lock:
            if self.data.setdefault("jobs", {}).pop(job_id, None) is not None:
                self._save_locked()

    def pending_jobs(self):
        with self.lock:
            return [dict(job) for job in self.data.setdefault("jobs", {}).values()]


def parse_trigger(text):
    """Return (kind, prompt) when text starts with 生图/生视频/生文件, else None."""
    if not isinstance(text, str):
        return None
    value = text.strip()
    if not value:
        return None
    if value.startswith("生视频"):
        kind, rest = "video", value[len("生视频"):]
    elif value.startswith("生图"):
        kind, rest = "image", value[len("生图"):]
    elif value.startswith("生文件"):
        kind, rest = "engineering", value[len("生文件"):]
    else:
        return None
    rest = rest.lstrip(" \t\r\n:：,，、;；-—")
    rest = rest.strip()
    if not rest:
        return None
    if len(rest) > PROMPT_MAX_CHARS:
        rest = rest[:PROMPT_MAX_CHARS]
    return kind, rest


def strip_mention(text):
    """Return text with our @mention removed, or None if the bot was not mentioned."""
    if not isinstance(text, str):
        return None
    if not MENTION_RE.search(text):
        return None
    cleaned = MENTION_RE.sub(" ", text, count=1)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned.lstrip(":：,，、-— ").strip()


def classification_extra_context(job):
    """Quoted/original text that helps the safety classifier see the real topic."""
    pieces = []
    quoted = str(job.get("quoted_content") or "").strip()
    if quoted:
        pieces.append("引用内容：" + quoted[:1200])
    raw = str(job.get("raw_text") or "").strip()
    text = str(job.get("text") or job.get("prompt") or "").strip()
    if raw and raw != quoted and raw != text:
        pieces.append("消息原文：" + raw[:1200])
    return "\n\n".join(pieces)


def message_cursor(msg):
    return (int(msg.get("timestamp") or 0), int(msg.get("local_id") or 0))


def is_self_message(msg):
    if (msg.get("sender_username") or "") == SELF_WXID:
        return True
    return (msg.get("sender") or "") in SELF_NAMES


def _normalize_self_name(value):
    name = re.sub(r"[\s\u2005\u200b]+", "", str(value or "")).lower()
    return name.replace("(", "（").replace(")", "）")


def is_self_identity(value):
    """True when a quoted sender name/wxid identifies this bot."""
    name = _normalize_self_name(value)
    if not name:
        return False
    candidates = {_normalize_self_name(item) for item in (*SELF_NAMES, SELF_WXID) if item}
    return name in candidates


def is_quoted_self(quoted_info):
    """True when the message quotes one of the bot's own messages."""
    if not quoted_info:
        return False
    refer = quoted_info.get("resolved_refer") or {}
    for value in (
        quoted_info.get("quoted_sender"),
        refer.get("displayname"),
        refer.get("chatusr"),
    ):
        if is_self_identity(value):
            return True
    return False


def context_line(msg):
    sender = (
        msg.get("sender_group_nickname")
        or msg.get("sender_contact_display")
        or msg.get("sender")
        or "群友"
    )
    content = re.sub(r"\s+", " ", str(msg.get("content") or "")).strip()
    if not content:
        return None
    return f"{sender}: {content[:180]}"


def media_kind_for_path(path):
    ext = os.path.splitext(path)[1].lower()
    if ext in (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"):
        return "image"
    if ext in (".mp4", ".mov", ".webm", ".m4v", ".mkv"):
        return "video"
    return "file"


class Bot:
    def __init__(self):
        self.env = aisenyu.load_env(ENV_FILE)
        try:
            self.paomian_env = paomian.load_env()
        except Exception as exc:
            logger.warning("paomian env unavailable: %s", exc)
            self.paomian_env = {}
        self.llm = paomian.DeepSeekClient(self.paomian_env) if self.paomian_env else None
        self.eng_sandbox = eng_sandbox_mod.EngineeringSandboxClient()
        self.mcp = McpClient()
        self.state = StateStore(STATE_FILE)
        self.ui = WeChatUI(self.mcp)
        self.jobs = queue.Queue()
        self.workers = []
        self.groups = [dict(g) for g in GROUPS]
        self.group_names = {g["username"]: g["name"] for g in self.groups}
        self.contexts = {g["username"]: deque(maxlen=10) for g in self.groups}
        self.group_media = {g["username"]: deque(maxlen=20) for g in self.groups}
        self.recent_context = self.contexts.get(GROUP_USERNAME) or deque(maxlen=10)
        self.recent_media = self.group_media.get(GROUP_USERNAME) or deque(maxlen=20)
        self.memories = {}
        for group in self.groups:
            username = group["username"]
            try:
                if username == GROUP_USERNAME:
                    store = group_memory.MemoryStore()
                else:
                    safe = re.sub(r"[^A-Za-z0-9_-]+", "_", username)[:60]
                    store = group_memory.MemoryStore(
                        os.path.join(BOT_DIR, f"memory_{safe}.sqlite3")
                    )
                self.memories[username] = store
            except Exception as exc:
                logger.warning("group memory unavailable for %s: %s", username, exc)
        self.memory = self.memories.get(GROUP_USERNAME)
        self.memory_manager = None
        self.memory_managers = []

    def _group_name(self, chat_username=None):
        username = chat_username or GROUP_USERNAME
        return self.group_names.get(username) or GROUP_NAMES.get(username) or GROUP_NAME

    def _context_for(self, chat_username=None):
        username = chat_username or GROUP_USERNAME
        if username not in self.contexts:
            self.contexts[username] = deque(maxlen=10)
        return self.contexts[username]

    def _media_for(self, chat_username=None):
        username = chat_username or GROUP_USERNAME
        if username not in self.group_media:
            self.group_media[username] = deque(maxlen=20)
        return self.group_media[username]

    def _memory_for(self, chat_username=None):
        username = chat_username or GROUP_USERNAME
        return self.memories.get(username)

    def fetch_history(self, limit=50, chat_username=None):
        return mcp_json(
            self.mcp,
            "wx_history",
            {"chat": chat_username or GROUP_USERNAME, "limit": limit},
            timeout=45,
        )

    def _remember_context(self, msg, chat_username=None):
        text = extract_message_text(msg)
        if not text:
            return
        sender = (
            msg.get("sender_group_nickname")
            or msg.get("sender_contact_display")
            or msg.get("sender")
            or "群友"
        )
        line = f"{sender}: {re.sub(r'\s+', ' ', text).strip()[:180]}"
        if line:
            self._context_for(chat_username).append(line)

    def _record_memory_message(self, msg, chat_username=None):
        memory = self._memory_for(chat_username)
        if memory is None:
            return
        content = extract_message_text(msg)
        if not content:
            media_type = msg.get("type_id")
            if media_type == "image":
                content = "[图片]"
            elif media_type == "video":
                content = "[视频]"
            elif media_type == "file":
                content = str(msg.get("content") or "[文件]")[:200]
            else:
                return
        link_url = str(msg.get("url") or "").strip()
        if link_url and link_url not in content:
            content = f"{content}\n{link_url}"
        try:
            memory.record_message(
                int(msg.get("timestamp") or 0),
                int(msg.get("local_id") or 0),
                msg.get("sender") or "",
                msg.get("sender_username") or "",
                content,
                is_bot=is_self_message(msg),
            )
        except Exception as exc:
            logger.warning("record memory message failed: %s", exc)

    def _backfill_memory(self, chat_username=None):
        memory = self._memory_for(chat_username)
        if memory is None:
            return
        try:
            data = self.fetch_history(limit=500, chat_username=chat_username)
            for msg in data.get("messages") or []:
                if is_blocked_message(msg):
                    continue
                self._record_memory_message(msg, chat_username)
            counts = memory.counts()
            logger.info("[memory] 记忆库就绪（%s）：%s", self._group_name(chat_username), counts)
        except Exception as exc:
            logger.warning("[memory] 回填群历史失败（%s）：%s", self._group_name(chat_username), exc)

    def _remember_media(self, msg, chat_username=None):
        if not ALLOW_SELF and is_self_message(msg):
            return
        media = self._media_for(chat_username)
        type_id = str(msg.get("type_id") or "")
        content = str(msg.get("content") or "")
        if type_id == "image":
            kind = "image"
        elif type_id == "video":
            kind = "video"
        elif type_id == "file" or (
            type_id == "appmsg"
            and not content.startswith("[引用]")
            and (_FILE_MARKER_RE.search(content) or (
                re.search(r"\[文件\]|文件|附件", content) and _DOC_EXT_RE.search(content)
            ))
        ):
            kind = "file"
        else:
            return
        item = {
            "kind": kind,
            "local_id": int(msg.get("local_id") or 0),
            "timestamp": int(msg.get("timestamp") or 0),
            "sender": msg.get("sender") or "",
            "sender_username": msg.get("sender_username") or "",
            "type_id": type_id,
            "content": content[:240],
        }
        if any(x.get("local_id") == item["local_id"] and x.get("kind") == kind for x in media):
            return
        media.append(item)

    def _select_recent_media(self, msg, text, chat_username=None):
        now_ts = int(msg.get("timestamp") or 0)
        sender = msg.get("sender_username") or ""
        if not now_ts:
            return []
        candidates = [
            item for item in list(self._media_for(chat_username))
            if item.get("timestamp", 0) <= now_ts + 5 and now_ts - item.get("timestamp", 0) <= 300
        ]
        image = next((item for item in reversed(candidates) if item.get("kind") == "image"), None)
        document = next((item for item in reversed(candidates) if item.get("kind") == "file"), None)
        video = next((item for item in reversed(candidates) if item.get("kind") == "video"), None)
        text_value = text or ""
        wants_image = bool(re.search(r"图|照片|截图|截屏|这张|图片|识图|看懂|识别|文字|ocr", text_value, re.I))
        wants_file = bool(re.search(r"文件|文档|pdf|word|ppt|表格|附件", text_value, re.I))
        wants_video = bool(re.search(r"视频|片段|录屏|录像|这段", text_value, re.I))
        same_sender = lambda item: item is not None and item.get("sender_username") == sender
        selected = []
        if image and (wants_image or (same_sender(image) and not wants_file and not wants_video)):
            selected.append(dict(image))
        if document and (wants_file or (same_sender(document) and not wants_image and not wants_video)):
            selected.append(dict(document))
        if video and (wants_video or (same_sender(video) and not wants_image and not wants_file)):
            selected.append(dict(video))
        if not selected:
            # No explicit hint: attach the sender's most recent media item only.
            latest = max(
                (item for item in candidates if same_sender(item)),
                key=lambda item: item.get("timestamp", 0),
                default=None,
            )
            if latest:
                selected.append(dict(latest))
        return selected[:2]

    @staticmethod
    def _image_from_mcp_result(result, text):
        for item in (result or {}).get("content") or []:
            if not isinstance(item, dict):
                continue
            if item.get("type") == "image" and item.get("data"):
                try:
                    return base64.b64decode(item["data"]), item.get("mimeType") or "image/png"
                except Exception:
                    pass
        if text:
            try:
                parsed = json.loads(text)
            except Exception:
                parsed = None
            if isinstance(parsed, dict):
                for key in ("content_base64", "image_base64", "base64", "data"):
                    value = parsed.get(key)
                    if isinstance(value, str) and value:
                        try:
                            mime = parsed.get("mime_type") or parsed.get("mimeType") or "image/jpeg"
                            return base64.b64decode(value), mime
                        except Exception:
                            pass
        return None, None

    def _wx_bridge_request(self, payload, timeout=12):
        """Send one request to the root WeChat media bridge and return its JSON result."""
        request_id = f"{os.getpid()}-{int(time.time() * 1000)}-{threading.get_ident()}"
        req_path = os.path.join(WXMEDIA_REQ_DIR, f"req_{request_id}.json")
        resp_path = os.path.join(WXMEDIA_REQ_DIR, f"resp_{request_id}.json")
        tmp_path = os.path.join(WXMEDIA_REQ_DIR, f".req_{request_id}.tmp")
        try:
            os.makedirs(WXMEDIA_REQ_DIR, exist_ok=True)
            with open(tmp_path, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False)
            os.replace(tmp_path, req_path)
            deadline = time.time() + timeout
            while time.time() < deadline:
                if os.path.exists(resp_path):
                    try:
                        with open(resp_path, "r", encoding="utf-8") as fh:
                            result = json.load(fh)
                    except Exception:
                        result = {}
                    try:
                        os.remove(resp_path)
                    except OSError:
                        pass
                    return result if isinstance(result, dict) else {}
                time.sleep(0.15)
            logger.info("wx media bridge %s timed out", payload.get("kind") or "image")
            try:
                os.remove(req_path)
            except OSError:
                pass
        except Exception as exc:
            logger.info("wx media bridge %s error: %s", payload.get("kind") or "image", exc)
        finally:
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except OSError:
                pass
        return None

    def _resolve_quote_bridge(self, msg, chat_username=None):
        local_id = int(msg.get("local_id") or 0)
        create_time = int(msg.get("timestamp") or 0)
        if not local_id or not create_time:
            return None
        result = None
        for attempt in range(2):
            result = self._wx_bridge_request({
                "chat": chat_username or GROUP_USERNAME,
                "local_id": local_id,
                "type_code": 49,
                "create_time": create_time,
                "kind": "quote",
            }, timeout=12)
            if result and result.get("ok"):
                return result
            if attempt == 0:
                time.sleep(0.5)
        logger.info(
            "quote resolve failed local_id=%s: %s",
            local_id, (result or {}).get("error") or "timeout",
        )
        return None

    def _wx_media_service(self, local_id, kind, create_time, timeout=10, chat_username=None):
        """Ask the root media bridge daemon to decode/copy this WeChat media item."""
        if not local_id or not create_time:
            return None
        type_code = 3 if kind == "image" else 43
        payload = {
            "chat": chat_username or GROUP_USERNAME,
            "local_id": int(local_id),
            "type_code": type_code,
            "create_time": int(create_time),
            "kind": kind,
        }
        result = self._wx_bridge_request(payload, timeout=timeout)
        if result is None:
            return None
        if result.get("ok") and result.get("path"):
            path = result["path"]
            try:
                with open(path, "rb") as fh:
                    data = fh.read()
                if data:
                    return {
                        "data": data,
                        "mime": result.get("mime") or "image/jpeg",
                        "source": result.get("source") or ("wechat-" + kind),
                        "path": path,
                        "thumbnail": bool(result.get("thumbnail")),
                    }
            except Exception as exc:
                logger.info("wx media bridge %s local_id=%s read failed: %s", kind, local_id, exc)
        logger.info("wx media bridge %s local_id=%s failed: %s", kind, local_id, result.get("error"))
        return None

    def _load_group_image(self, item, chat_username=None, chat_name=None):
        resolved = item.get("resolved")
        if isinstance(resolved, dict) and resolved.get("path"):
            try:
                with open(resolved["path"], "rb") as fh:
                    data = fh.read()
                if data:
                    return {
                        "data": data,
                        "mime": resolved.get("mime") or "image/jpeg",
                        "source": resolved.get("source") or "quote",
                        "path": resolved["path"],
                        "thumbnail": bool(resolved.get("thumbnail")),
                    }
            except Exception as exc:
                logger.warning("resolved quote media read failed: %s", exc)
        local_id = int(item.get("local_id") or 0)
        item_kind = item.get("kind") or "image"
        bridge_kind = "image" if item_kind == "image" else "video_frame"
        bridged = self._wx_media_service(
            local_id, bridge_kind, int(item.get("timestamp") or 0), chat_username=chat_username
        )
        if bridged:
            return bridged
        try:
            attachments = (
                mcp_json(
                    self.mcp,
                    "wx_attachments",
                    {"chat": chat_username or GROUP_USERNAME, "limit": 50},
                    timeout=45,
                )
                .get("attachments")
                or []
            )
            match = next(
                (
                    attachment for attachment in attachments
                    if int(attachment.get("local_id") or 0) == local_id and attachment.get("kind") == "image"
                ),
                None,
            )
            if match and match.get("attachment_id"):
                result, text = self.mcp.call(
                    "wx_extract_attachment", {"attachment_id": match["attachment_id"]}, timeout=60
                )
                data, mime = self._image_from_mcp_result(result, text)
                if data:
                    return {"data": data, "mime": mime or "image/jpeg", "source": "attachment"}
        except Exception as exc:
            logger.info(
                "wx_extract_attachment unavailable for local_id=%s: %s; falling back to screenshot",
                local_id, exc,
            )
        if item.get("quoted_text"):
            captured = self._capture_quoted_image(
                item.get("quoted_text"),
                chat_username=chat_username,
                chat_name=chat_name or self._group_name(chat_username),
            )
            if captured:
                return captured
        try:
            with UI_LOCK:
                main = self.ui.main_window()
                self.ui.open_chat(main["id"], chat_name or self._group_name(chat_username))
                self.ui.ui_tool("look", {"window": main["id"]})
                time.sleep(0.25)
                result, text = self.mcp.call(
                    "ui_tool",
                    {"name": "screenshot", "arguments": {"window": main["id"]}},
                    timeout=60,
                )
            data, mime = self._image_from_mcp_result(result, text)
            if data:
                return {"data": data, "mime": mime or "image/png", "source": "screenshot"}
        except Exception as exc:
            logger.warning("screenshot fallback failed for image local_id=%s: %s", local_id, exc)
        return None

    def _load_received_document(self, item, job_id):
        content = str(item.get("content") or "")
        match = _DOC_EXT_RE.search(content) or _FILE_MARKER_RE.search(content)
        wanted_name = os.path.basename(match.group(1)) if match else ""
        try:
            listing = mcp_json(
                self.mcp,
                "list_files",
                {"source": "wechat_received", "limit": 30},
                timeout=45,
            )
        except Exception as exc:
            logger.warning("[job %s] list_files failed: %s", job_id, exc)
            return None
        files = listing.get("files") or []
        chosen = None
        if wanted_name:
            chosen = next(
                (entry for entry in files if os.path.basename(str(entry.get("filename") or "")) == wanted_name),
                None,
            )
        if chosen is None:
            message_ts = int(item.get("timestamp") or 0)
            near = [
                entry for entry in files
                if message_ts
                and int(entry.get("modified_unix") or 0)
                and abs(int(entry.get("modified_unix") or 0) - message_ts) <= 600
            ]
            if near:
                chosen = max(near, key=lambda entry: int(entry.get("modified_unix") or 0))
        if chosen is None:
            return None
        filename = str(chosen.get("filename") or "")
        try:
            result, text = self.mcp.call(
                "download_file",
                {"filename": filename, "source": "wechat_received", "encoding": "base64"},
                timeout=60,
            )
            payload = json.loads(text) if text else {}
            content_b64 = payload.get("content_base64") if isinstance(payload, dict) else ""
            if content_b64:
                raw = base64.b64decode(content_b64)
                mime = payload.get("mime_type") or chosen.get("mime_type") or "application/octet-stream"
                return os.path.basename(filename), raw, mime
            raw, mime = self._image_from_mcp_result(result, text)
            if raw:
                return os.path.basename(filename), raw, mime or "application/octet-stream"
        except Exception as exc:
            logger.warning("[job %s] download_file %s failed: %s", job_id, filename, exc)
        return None

    def _find_quoted_media(self, msg, quoted_info):
        if not quoted_info:
            return []
        kind = quoted_info.get("media_kind")
        if kind not in ("image", "video", "file"):
            return []
        now_ts = int(msg.get("timestamp") or 0)
        if not now_ts:
            return []
        quoted_sender = quoted_info.get("quoted_sender") or msg.get("sender") or ""
        resolved_media = quoted_info.get("resolved_media")
        if isinstance(resolved_media, dict) and resolved_media.get("ok") and resolved_media.get("path"):
            return [{
                "kind": kind,
                "local_id": int(resolved_media.get("orig_local_id") or resolved_media.get("local_id") or 0),
                "timestamp": int(resolved_media.get("orig_create_time") or 0),
                "sender": quoted_sender,
                "resolved": resolved_media,
                "quoted_text": quoted_info.get("text") or "",
                "quoted_kind": kind,
            }]
        if kind == "file":
            quoted_raw = quoted_info.get("quoted") or quoted_info.get("text") or ""
            if quoted_info.get("file_name"):
                quoted_raw = "[文件] " + str(quoted_info.get("file_name")) + " " + quoted_raw
            return [{
                "kind": "file",
                "local_id": 0,
                "sender": quoted_sender,
                "timestamp": now_ts,
                "content": quoted_raw[:240],
                "quoted_text": quoted_info.get("text") or "",
                "quoted_kind": kind,
            }]
        # 不再从 recent_media（群历史）猜测引用图/视频；交给 UI viewer 精确打开当前引用。
        return [{
            "kind": kind,
            "local_id": 0,
            "sender": quoted_sender,
            "timestamp": now_ts,
            "quoted_text": quoted_info.get("text") or "",
            "quoted_kind": kind,
        }]


    def _ffmpeg_executable(self):
        candidates = [os.environ.get("WECHAT_FFMPEG_BIN", "").strip(), shutil.which("ffmpeg") or ""]
        for base in (
            os.path.join(BOT_DIR, "vendor", "imageio_ffmpeg", "binaries"),
            "/srv/wxbot/workspace/weixin-runtime-bot/vendor/imageio_ffmpeg/binaries",
        ):
            try:
                for name in sorted(os.listdir(base)):
                    if name.startswith("ffmpeg"):
                        candidates.append(os.path.join(base, name))
            except OSError:
                pass
        for candidate in candidates:
            if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return candidate
        return ""

    @staticmethod
    def _extract_asr_text(value):
        if isinstance(value, str):
            return value.strip()
        if isinstance(value, list):
            return "\n".join(part for part in (Bot._extract_asr_text(item) for item in value) if part)
        if isinstance(value, dict):
            for key in ("text", "transcript", "transcription", "content"):
                part = value.get(key)
                if isinstance(part, str) and part.strip():
                    return part.strip()
            for key in ("result", "data", "segments", "results", "transcriptions"):
                if key in value:
                    text = Bot._extract_asr_text(value[key])
                    if text:
                        return text
        return ""

    def _video_frames_and_transcript(self, video_data, tag="video"):
        """Extract a storyboard of frames and a DeepSeek ASR transcript from an original mp4."""
        ffmpeg = self._ffmpeg_executable()
        if not ffmpeg:
            logger.info("[%s] ffmpeg not available for video analysis", tag)
            return [], "", 0.0
        tmpdir = tempfile.mkdtemp(prefix="wxvideo-")
        try:
            src = os.path.join(tmpdir, "input.mp4")
            with open(src, "wb") as fh:
                fh.write(video_data)
            probe = subprocess.run(
                [ffmpeg, "-hide_banner", "-i", src], capture_output=True, text=True, timeout=30
            )
            duration = 0.0
            match = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", probe.stderr or "")
            if match:
                duration = int(match.group(1)) * 3600 + int(match.group(2)) * 60 + float(match.group(3))
            if duration <= 0:
                duration = 30.0
            count = 6 if duration <= 20 else 8
            frames = []
            for index in range(count):
                timestamp = duration * (index + 0.5) / count
                out = os.path.join(tmpdir, f"frame_{index}.jpg")
                proc = subprocess.run(
                    [
                        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                        "-ss", f"{timestamp:.2f}", "-i", src, "-frames:v", "1",
                        "-vf", "scale='min(640,iw)':-2", "-q:v", "3", out,
                    ],
                    capture_output=True, text=True, timeout=40,
                )
                if proc.returncode == 0 and os.path.isfile(out) and os.path.getsize(out) > 0:
                    with open(out, "rb") as fh:
                        frames.append({
                            "data": fh.read(),
                            "mime": "image/jpeg",
                            "source": "video-frame",
                            "timestamp": round(timestamp, 2),
                        })
            transcript = ""
            audio_path = os.path.join(tmpdir, "audio.wav")
            ap = subprocess.run(
                [
                    ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                    "-i", src, "-vn", "-ac", "1", "-ar", "16000", "-f", "wav", audio_path,
                ],
                capture_output=True, text=True, timeout=60,
            )
            if ap.returncode == 0 and os.path.isfile(audio_path) and os.path.getsize(audio_path) > 2000 and self.llm is not None:
                try:
                    with open(audio_path, "rb") as fh:
                        audio = fh.read()
                    result = self.llm.asr(audio, "video-audio.wav", "audio/wav", timeout=120)
                    transcript = self._extract_asr_text(result).strip()
                except Exception as exc:
                    logger.info("[%s] video ASR failed: %s", tag, exc)
            return frames, transcript, duration
        except Exception as exc:
            logger.info("[%s] video storyboard failed: %s", tag, exc)
            return [], "", 0.0
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)


    def _capture_quoted_channels_frames(self, quoted_text, chat_username=None, chat_name=None, max_frames=6):
        """Best-effort storyboard of a quoted Channels (视频号) video via the WeChat viewer UI."""
        snippet = str(quoted_text or "").strip()
        frames = []
        viewer = None
        try:
            with UI_LOCK:
                main = self.ui.main_window()
                rect = main["rect"]
                self.ui.open_chat(main["id"], chat_name or self._group_name(chat_username))
                root = self.ui.window_tree(main["id"])
                target = self.ui._find_message_item_scrolling(
                    main["id"], root, snippet, rect, scroll_up=True
                )
                if target is None:
                    logger.info("channels capture: quoted message item not found for %r", snippet[:40])
                    return []
                bounds = target["bounds"]
                before_ids = {window.get("id") for window in self.ui.desktop_windows()}
                self.ui.ui_tool("click", {"at": [int(bounds["x"] + bounds["w"] * 0.34), int(bounds["y"] + bounds["h"] * 0.78)]})
                deadline = time.time() + 6
                while time.time() < deadline:
                    for window in self.ui.desktop_windows():
                        if window.get("id") in before_ids or window.get("id") == main["id"]:
                            continue
                        if window.get("app_id") == "WeChatAppEx":
                            viewer = window
                            break
                    if viewer:
                        break
                    time.sleep(0.25)
                if not viewer:
                    logger.info("channels capture: viewer window not opened for %r", snippet[:40])
                    return []
                time.sleep(6.5)
                seen = set()
                for index in range(8):
                    try:
                        result, text = self.mcp.call(
                            "ui_tool",
                            {"name": "screenshot", "arguments": {"window": viewer["id"]}},
                            timeout=60,
                        )
                        data, _ = self._image_from_mcp_result(result, text)
                    except Exception as exc:
                        logger.info("channels capture screenshot failed: %s", exc)
                        data = None
                    if data:
                        digest = hashlib.sha256(data).hexdigest()
                        if digest not in seen:
                            seen.add(digest)
                            frames.append({"data": data, "mime": "image/png", "source": "channels-viewer"})
                            if len(frames) >= max_frames:
                                break
                    time.sleep(1.2)
                logger.info("channels capture: %d frames for %r", len(frames), snippet[:40])
        except Exception as exc:
            logger.info("channels capture failed for %r: %s", snippet[:40], exc)
        finally:
            if viewer:
                try:
                    self.mcp.call("ui_window_action", {"id": viewer["id"], "verb": "close"}, timeout=15)
                except Exception:
                    pass
        return frames

    def _capture_quoted_image(self, quoted_text, chat_username=None, chat_name=None):
        """Open a quoted image/video viewer via UI and crop its toolbar for reference use."""
        snippet = re.sub(r"\s+", "", str(quoted_text or ""))[:12]
        try:
            with UI_LOCK:
                main = self.ui.main_window()
                self.ui.open_chat(main["id"], chat_name or self._group_name(chat_username))
                self.ui.ui_tool("look", {"window": main["id"]})
                time.sleep(0.3)
                root = self.ui.window_tree(main["id"])
                rows = []
                for node in tree_nodes(root):
                    if node.get("role") != "list item" or not node.get("bounds"):
                        continue
                    name = node.get("name") or ""
                    if "引用" in name and ("图片" in name or "视频" in name):
                        rows.append(node)
                target = None
                if snippet:
                    for node in rows:
                        compact = re.sub(r"\s+", "", node.get("name") or "")
                        if snippet[:8] and snippet[:8] in compact:
                            target = node
                            break
                if target is None and rows:
                    target = rows[-1]
                if target is None:
                    return None
                bounds = target["bounds"]
                click_x = int(bounds["x"] + bounds["w"] * 0.34)
                click_y = int(bounds["y"] + bounds["h"] * 0.78)
                before_ids = {window.get("id") for window in self.ui.desktop_windows()}
                self.ui.ui_tool("click", {"at": [click_x, click_y]})
                viewer = None
                deadline = time.time() + 5
                while time.time() < deadline:
                    for window in self.ui.desktop_windows():
                        if window.get("id") in before_ids or window.get("app_id") != "wechat":
                            continue
                        if window.get("title") == "图片和视频" or window.get("id") != main["id"]:
                            viewer = window
                            break
                    if viewer:
                        break
                    time.sleep(0.25)
                if not viewer:
                    return None
                data = None
                try:
                    result, text = self.mcp.call(
                        "ui_tool",
                        {"name": "screenshot", "arguments": {"window": viewer["id"]}},
                        timeout=60,
                    )
                    data, _ = self._image_from_mcp_result(result, text)
                finally:
                    try:
                        self.mcp.call("ui_window_action", {"id": viewer["id"], "verb": "close"}, timeout=15)
                    except Exception:
                        pass
            if not data:
                return None
            tmpdir = tempfile.mkdtemp(prefix="wxref-")
            try:
                src = os.path.join(tmpdir, "viewer.png")
                dst = os.path.join(tmpdir, "crop.jpg")
                with open(src, "wb") as fh:
                    fh.write(data)
                subprocess.run(
                    [PYTHON_WITH_PIL, IMAGE_CROP_SCRIPT, src, dst, "40"],
                    timeout=20,
                    check=True,
                    capture_output=True,
                )
                with open(dst, "rb") as fh:
                    cropped = fh.read()
                if cropped:
                    return {"data": cropped, "mime": "image/jpeg", "source": "quoted-viewer"}
            finally:
                shutil.rmtree(tmpdir, ignore_errors=True)
        except Exception as exc:
            logger.info("capture quoted image failed for %r: %s", snippet, exc)
        return None

    def _describe_reference_image(self, reference, purpose="参考"):
        if not reference or not reference.get("data") or self.llm is None:
            return ""
        mime = reference.get("mime") or "image/png"
        data_url = "data:" + mime + ";base64," + base64.b64encode(reference["data"]).decode("ascii")
        messages = [
            {
                "role": "system",
                "content": (
                    "你是视觉参考描述助手。请用中文详细描述参考图片的主体、动作、场景、配色、风格、构图与关键细节，"
                    "供后续生成或工程复现参考；不要编造看不到的内容，不要输出链接。"
                ),
            },
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": f"请描述这张参考图片，用途：{purpose}。"},
                    {"type": "image_url", "image_url": {"url": data_url}},
                ],
            },
        ]
        try:
            details = self.llm.chat(
                messages,
                max_tokens=600,
                temperature=0.3,
                timeout=90,
                web_tools=False,
                safety_check="high",
                return_details=True,
            )
            return str((details or {}).get("content") or "").strip()
        except Exception as exc:
            logger.warning("describe reference image failed: %s", exc)
            return ""

    def _resolve_reference_image(self, job):
        chat_username = job.get("chat_username") or GROUP_USERNAME
        chat_name = job.get("chat_name") or self._group_name(chat_username)
        items = []
        seen = set()
        for source in (job.get("quoted_media") or [], job.get("media") or []):
            for item in source:
                if item.get("kind") not in ("image", "video"):
                    continue
                key = (item.get("local_id"), item.get("kind"))
                if key in seen:
                    continue
                seen.add(key)
                items.append(item)
        best = None
        best_item = None
        for item in items:
            loaded = self._load_group_image(item, chat_username=chat_username, chat_name=chat_name)
            # A quote's resolved cache may hold WeChat's thumbnail while the full
            # local .dat has since arrived; try a fresh extraction and take the larger.
            if loaded and item.get("resolved") and item.get("local_id"):
                fresh = self._wx_media_service(
                    int(item.get("local_id") or 0),
                    "image" if item.get("kind") == "image" else "video_frame",
                    int(item.get("timestamp") or 0),
                    chat_username=chat_username,
                )
                if fresh and len(fresh.get("data") or b"") > len(loaded.get("data") or b""):
                    loaded = fresh
            if not loaded:
                continue
            if best is None or len(loaded.get("data") or b"") > len(best.get("data") or b""):
                best = loaded
                best_item = item
        if best and best.get("thumbnail") and best_item:
            # Never edit WeChat's small thumbnail. Opening the chat makes the
            # desktop client download the original visible image; then poll the
            # local cache until the full-resolution decrypted bytes are available.
            try:
                with UI_LOCK:
                    main = self.ui.main_window()
                    self.ui.open_chat(main["id"], chat_name)
                time.sleep(1.0)
            except Exception as exc:
                logger.info("open chat to trigger original image download failed: %s", exc)
            wait_seconds = max(0.0, float(os.environ.get("WEIXIN_FULL_IMAGE_WAIT_SECONDS", "30")))
            deadline = time.time() + wait_seconds
            local_id = int(best_item.get("local_id") or 0)
            timestamp = int(best_item.get("timestamp") or 0)
            if local_id and timestamp:
                while time.time() < deadline:
                    time.sleep(1.5)
                    fresh = self._wx_media_service(
                        local_id, "image", timestamp, timeout=15, chat_username=chat_username
                    )
                    if fresh and not fresh.get("thumbnail") and len(fresh.get("data") or b"") > len(best.get("data") or b""):
                        best = fresh
                        logger.info("reference image full-resolution arrived bytes=%s", len(best.get("data") or b""))
                        break
            if best.get("thumbnail"):
                logger.warning(
                    "reference image original still not downloaded after %.1fs; refusing thumbnail",
                    wait_seconds,
                )
                raise RuntimeError("参考图原图尚未下载完成，请稍等片刻再试")
        if best:
            logger.info(
                "reference image selected source=%s bytes=%s thumbnail=%s",
                best.get("source"), len(best.get("data") or b""), bool(best.get("thumbnail")),
            )
        return best

    def _resolve_reference_video(self, job):
        chat_username = job.get("chat_username") or GROUP_USERNAME
        items = list(job.get("quoted_media") or [])
        if not items:
            items = [item for item in (job.get("media") or []) if item.get("kind") == "video"]
        for item in items:
            if item.get("kind") != "video":
                continue
            local_id = int(item.get("local_id") or 0)
            if not local_id:
                continue
            video = self._wx_media_service(
                local_id, "video", int(item.get("timestamp") or 0), timeout=20, chat_username=chat_username
            )
            if video:
                return video
        return None

    def _collect_reference_urls(self, text, quoted_urls=None, use_memory=True, memory_store=None):
        urls = []

        def add(url):
            value = html.unescape(str(url or "")).strip().rstrip("。，、；：！？）】》\"'")
            if not value or value in urls or len(urls) >= 3:
                return
            urls.append(value)

        for url in extract_urls(text, 5):
            add(url)
        for url in quoted_urls or []:
            add(url)
        prompt_text = str(text or "")
        link_hint = bool(
            re.search(r"链接|文章|公众号|网页|网站|这篇|看看|总结|解析|内容|阅读|说了什么", prompt_text, re.I)
        )
        memory = memory_store if memory_store is not None else self.memory
        if use_memory and memory is not None and (link_hint or not urls):
            try:
                rows = memory.group_messages(limit=40, since_ts=int(time.time()) - 3600, exclude_bot=True)
                for row in reversed(rows):
                    for url in extract_urls(row.get("content") or "", 2):
                        add(url)
            except Exception as exc:
                logger.warning("scan recent links failed: %s", exc)
        return urls[:3]

    def _fetch_reference_context(self, urls):
        if not urls or self.llm is None:
            return ""
        parts = []
        for url in urls[:3]:
            title = ""
            body = ""
            try:
                page = self.llm.fetch(url, timeout=45)
                if isinstance(page, dict):
                    title = str(page.get("title") or "")
                    body = str(page.get("content") or "")
            except Exception as exc:
                logger.info("DeepSeek fetch failed for %s: %s", url, exc)
            if body:
                parts.append(f"【参考链接】{title or url}\n{url}\n{body[:3500]}")
            else:
                parts.append(f"【参考链接】{url}\n（暂未抓取到正文，模型可尝试用联网工具读取）")
        return "\n\n".join(parts)

    def _build_engineering_reference_context(self, job, text):
        """收集本轮工程任务的参考图/参考视频/引用/参考文件/参考链接，交给工程 worker。

        只读取本轮消息及其引用/紧邻的附件，不读取群聊记忆或历史上下文。
        """
        job_id = job.get("id") or "engineering"
        chat_username = job.get("chat_username") or GROUP_USERNAME
        chat_name = job.get("chat_name") or self._group_name(chat_username)
        parts = []
        job["reference_images"] = []
        job["reference_files"] = []
        reference_file_bytes = 0

        quoted_raw = str(job.get("quoted_content") or "").strip()
        if quoted_raw and not re.search(r"<img\b|<video\b|<msg>", quoted_raw, re.IGNORECASE):
            quoted_clean = re.sub(r"^[^\n:：]{1,40}[:：]\s*", "", quoted_raw, count=1)
            quoted_clean = re.sub(r"\s+", " ", quoted_clean).strip()
            if quoted_clean:
                parts.append("引用内容：" + quoted_clean[:1500])

        media_items = []
        seen = set()
        for item in list(job.get("quoted_media") or []) + list(job.get("media") or []):
            if not isinstance(item, dict):
                continue
            key = (
                item.get("kind"),
                int(item.get("local_id") or 0),
                str(item.get("content") or "")[:200],
                int(item.get("timestamp") or 0),
            )
            if key in seen:
                continue
            seen.add(key)
            media_items.append(item)
        if quoted_raw and not any(item.get("kind") == "file" for item in media_items):
            if re.search(r"\[(?:文件|附件)\]", quoted_raw):
                media_items.append({
                    "kind": "file",
                    "local_id": 0,
                    "timestamp": int(job.get("timestamp") or 0),
                    "sender": "",
                    "content": quoted_raw[:240],
                })

        def add_reference_image(data, mime, prefix, purpose, label):
            if len(job["reference_images"]) >= 3:
                return ""
            if not data or len(data) > 6 * 1024 * 1024:
                return ""
            mime = str(mime or "image/jpeg").lower()
            ext = "png" if "png" in mime else ("webp" if "webp" in mime else "jpg")
            name = f"{prefix}-{len(job['reference_images']) + 1}.{ext}"
            job["reference_images"].append({
                "name": name,
                "mime": mime,
                "dataBase64": base64.b64encode(data).decode("ascii"),
            })
            logger.info(
                "[job %s] engineering reference image %s source=%s bytes=%d",
                job_id, label, prefix, len(data),
            )
            return name

        for item in media_items:
            kind = item.get("kind")
            try:
                if kind == "image":
                    loaded = self._load_group_image(item, chat_username=chat_username, chat_name=chat_name)
                    if not loaded or not loaded.get("data"):
                        parts.append("有一张参考图片未能读取。")
                        continue
                    img_name = add_reference_image(
                        loaded.get("data"), loaded.get("mime"), "reference-image",
                        "创建网页/游戏/工程文件时参考", f"image:{item.get('local_id')}",
                    )
                    if img_name:
                        desc = self._describe_reference_image(loaded, "创建网页/游戏/工程文件时参考")
                        note = f"参考图片已作为 {img_name} 放入工作区"
                        if desc:
                            note += f"；图片描述：{desc}"
                        parts.append(note)
                    else:
                        parts.append("参考图片过大或参考图数量超限，未能直接传入。")
                elif kind == "video":
                    frame = self._load_group_image(item, chat_username=chat_username, chat_name=chat_name)
                    if frame and frame.get("data"):
                        img_name = add_reference_image(
                            frame.get("data"), frame.get("mime"), "reference-video-frame",
                            "视频参考画面", f"video:{item.get('local_id')}",
                        )
                        if img_name:
                            desc = self._describe_reference_image(frame, "视频参考画面")
                            note = f"参考视频（local_id={item.get('local_id')}）仅能读取一帧画面，已作为 {img_name} 放入工作区"
                            if desc:
                                note += f"；画面描述：{desc}"
                            parts.append(note)
                        else:
                            parts.append("参考视频画面过大或参考图数量超限，未能传入。")
                    else:
                        parts.append(f"参考视频（local_id={item.get('local_id')}）未能读取画面。")
                elif kind == "file":
                    doc = self._load_received_document(item, job_id)
                    if not doc:
                        parts.append(f"参考文件未能读取：{str(item.get('content') or '')[:120]}")
                        continue
                    filename, data, mime = doc
                    filename = os.path.basename(filename)
                    lower = filename.lower()
                    if lower.endswith((
                        ".txt", ".md", ".csv", ".json", ".yaml", ".yml", ".log",
                        ".xml", ".html", ".htm", ".py", ".js", ".ts", ".css", ".sql", ".svg",
                    )):
                        doc_text = data.decode("utf-8", errors="replace").strip()
                        if doc_text:
                            parts.append(f"参考文件 {filename} 内容：\n{doc_text[:4000]}")
                        logger.info(
                            "[job %s] engineering reference text file loaded: %s (%d chars)",
                            job_id, filename, len(doc_text),
                        )
                        continue
                    if (
                        len(job["reference_files"]) < MAX_REFERENCE_FILES
                        and len(data) <= MAX_REFERENCE_FILE_BYTES
                        and reference_file_bytes + len(data) <= MAX_REFERENCE_FILE_TOTAL_BYTES
                    ):
                        job["reference_files"].append({
                            "name": filename,
                            "mime": mime or "application/octet-stream",
                            "dataBase64": base64.b64encode(data).decode("ascii"),
                        })
                        reference_file_bytes += len(data)
                        parts.append(f"参考文件 {filename} 已放入工作区 reference-files/ 目录，请读取并参考其中的关键内容。")
                        logger.info(
                            "[job %s] engineering reference file queued: %s (%d bytes)",
                            job_id, filename, len(data),
                        )
                    else:
                        parts.append(f"参考文件 {filename} 过大或数量超过限制，未能传入工作区。")
            except Exception as exc:
                logger.warning("[job %s] engineering reference item failed: %s", job_id, exc)

        urls = self._collect_reference_urls(text, job.get("quoted_urls"), use_memory=False)
        if urls:
            fetched = self._fetch_reference_context(urls)
            if fetched:
                parts.append("参考链接内容：\n" + fetched)
        return "\n\n".join(p for p in parts if p).strip()[:ENGINEERING_CONTEXT_MAX_CHARS]

    def start_workers(self):
        for index in range(MAX_WORKERS):
            thread = threading.Thread(target=self._worker_loop, name=f"worker-{index + 1}", daemon=True)
            thread.start()
            self.workers.append(thread)
        for job in sorted(self.state.pending_jobs(), key=lambda j: (j.get("timestamp", 0), j.get("local_id", 0))):
            logger.info("resuming pending job %s kind=%s", job.get("id"), job.get("kind"))
            self.jobs.put(job)

    def _worker_loop(self):
        while True:
            job = self.jobs.get()
            try:
                self.process_job(job)
            except Exception:
                logger.error("job %s failed:\n%s", job.get("id"), traceback.format_exc())
                self.state.remove_job(job.get("id"))
            finally:
                self.jobs.task_done()

    def process_job(self, job):
        if is_blocked_job(job):
            logger.info(
                "[job %s] skipped: sender is blocked (%s)",
                job.get("id"), job.get("sender_username") or job.get("sender") or "?",
            )
            self.state.remove_job(job.get("id"))
            return
        kind = job.get("kind")
        if kind in ("image", "video"):
            self.process_media_job(job)
        elif kind == "engineering":
            self.process_engineering_trigger_job(job)
        elif kind == "mention":
            self.process_mention_job(job)
        else:
            raise RuntimeError(f"unknown job kind {kind!r}")

    def _send_text_retry(self, job_id, text, chat_name=None, chat_username=None, quote_text=None, mention_name=None):
        for attempt in range(1, 4):
            try:
                logger.info(
                    "[job %s] sending text to group %r (attempt %d): %r",
                    job_id, chat_name or GROUP_NAME, attempt, text[:80],
                )
                self.ui.send_text(
                    text, chat_name=chat_name, chat_username=chat_username,
                    quote_text=quote_text, mention_name=mention_name,
                )
                return True
            except Exception as exc:
                logger.warning("[job %s] text send attempt %d failed: %s", job_id, attempt, exc)
                time.sleep(2.5)
        return False

    def _send_media_retry(self, job_id, container_path, kind, chat_name=None, chat_username=None):
        for attempt in range(1, 3):
            try:
                logger.info(
                    "[job %s] sending %s (%s) to group %r (attempt %d)",
                    job_id, kind, container_path, chat_name or GROUP_NAME, attempt,
                )
                self.ui.send_media(
                    container_path, kind, chat_name=chat_name, chat_username=chat_username
                )
                return True
            except Exception as exc:
                logger.warning("[job %s] media send attempt %d failed: %s", job_id, attempt, exc)
                time.sleep(2.5)
        return False

    def _media_send_error_text(self, kind):
        if kind == "image":
            return "这次生图已经生成好了，但发送到群里失败了，请稍后再试。"
        return "这次生视频已经生成好了，但发送到群里失败了，请稍后再试。"

    def _media_error_text(self, kind, exc):
        detail = str(exc or "")
        lower = detail.lower()
        policy = any(
            key in lower
            for key in ("policy", "content polic", "content_policy", "safety", "refusal", "violat", "安全策略", "违规")
        )
        if kind == "image":
            if policy:
                return "这次生图没有成功：内容被图片服务的安全策略拦截了，换个描述再试。"
            return "这次生图生成失败了，请稍后再试。"
        if policy:
            return "这次生视频没有成功：内容被视频服务的安全策略拦截了，换个描述再试。"
        return "这次生视频生成失败了，请稍后再试。"

    def process_media_job(self, job):
        job_id = job["id"]
        kind = job["kind"]
        prompt = job["prompt"]
        chat_username = job.get("chat_username") or GROUP_USERNAME
        chat_name = job.get("chat_name") or self._group_name(chat_username)
        base = ("img_" if kind == "image" else "vid_") + job_id
        os.makedirs(FILES_BOT_DIR, exist_ok=True)
        log = lambda msg: logger.info("[job %s] %s", job_id, msg)
        logger.info(
            "[job %s] start kind=%s group=%r sender=%s prompt=%r",
            job_id, kind, chat_name, job.get("sender", ""), prompt[:120],
        )
        if job.get("topic_safety") not in ("allow", "refuse"):
            verdict = paomian.classify_media_prompt(self.llm, prompt, kind=kind)
            job["topic_safety"] = "refuse" if verdict.get("sensitive") else "allow"
            job["topic_safety_category"] = verdict.get("category", "")
            job["topic_safety_reason"] = verdict.get("reason", "")
            self.state.update_job(
                job_id,
                topic_safety=job["topic_safety"],
                topic_safety_category=job["topic_safety_category"],
                topic_safety_reason=job["topic_safety_reason"],
            )
            log(
                f"topic safety={job['topic_safety']} "
                f"category={job['topic_safety_category']} "
                f"reason={job['topic_safety_reason']}"
            )
        if job.get("topic_safety") == "refuse":
            self._send_text_retry(
                job_id, paomian.SENSITIVE_MEDIA_REFUSAL_TEXT,
                chat_name=chat_name, chat_username=chat_username,
            )
            self.state.remove_job(job_id)
            return
        try:
            if job.get("generation_safety") not in ("allow", "refuse"):
                verdict = paomian.moderate_generation_prompt(self.llm, prompt, kind=kind)
                job["generation_safety"] = verdict.get("safety", "refuse")
                job["generation_safety_category"] = verdict.get("category", "")
                job["generation_safety_reason"] = verdict.get("reason", "")
                self.state.update_job(
                    job_id,
                    generation_safety=job["generation_safety"],
                    generation_safety_category=job["generation_safety_category"],
                    generation_safety_reason=job["generation_safety_reason"],
                )
                log(
                    f"generation safety={job['generation_safety']} "
                    f"category={job['generation_safety_category']} "
                    f"reason={job['generation_safety_reason']}"
                )
            if job.get("generation_safety") == "refuse":
                if job.get("generation_safety_category") == "unavailable":
                    notice = "内容安全审核服务暂时不可用，请稍后再试。"
                else:
                    notice = (
                        "这次生视频请求没有通过内容安全审核，换个描述再试。"
                        if kind == "video"
                        else "这次生图请求没有通过内容安全审核，换个描述再试。"
                    )
                self._send_text_retry(job_id, notice, chat_name=chat_name, chat_username=chat_username)
                self.state.remove_job(job_id)
                return
            if kind == "image":
                reference = self._resolve_reference_image(job)
                if reference:
                    log(f"reference image source={reference.get('source')} bytes={len(reference.get('data') or b'')}")
                # Only the user's own text goes to the image API. No aspect/text
                # guard or reference-description prompt is appended or used as fallback.
                path, meta = aisenyu.generate_image(
                    prompt, self.env, FILES_BOT_DIR, base, log=log, reference_image=reference
                )
            else:
                reference = self._resolve_reference_image(job)
                reference_video = self._resolve_reference_video(job)
                task_id = job.get("task_id")
                if not task_id:
                    kwargs = {}
                    if reference_video:
                        kwargs["reference_videos"] = [reference_video]
                    if reference and not reference_video:
                        kwargs["reference_images"] = [reference]
                    try:
                        task_id = aisenyu.submit_video(prompt, self.env, log=log, **kwargs)
                        log(
                            f"video reference attached images={1 if (reference and not reference_video) else 0} "
                            f"videos={1 if reference_video else 0}"
                        )
                    except Exception as exc:
                        if not kwargs:
                            raise
                        # Keep the same reference payload on retry; never silently
                        # downgrade a referenced video request to text-only.
                        log(f"video submit with reference failed ({exc}); retrying with the same reference")
                        task_id = aisenyu.submit_video(prompt, self.env, log=log, **kwargs)
                    self.state.update_job(job_id, task_id=task_id)
                path, meta = aisenyu.wait_and_download_video(
                    task_id, self.env, FILES_BOT_DIR, base, log=log, max_wait=900
                )
        except Exception as exc:
            logger.error("[job %s] media generation failed: %s", job_id, exc)
            self._send_text_retry(
                job_id, self._media_error_text(kind, exc),
                chat_name=chat_name, chat_username=chat_username,
            )
            self.state.remove_job(job_id)
            return
        try:
            os.chmod(path, 0o644)
        except OSError:
            pass
        container_path = FILES_CONTAINER_DIR + "/" + os.path.basename(path)
        if self._send_media_retry(
            job_id, container_path, kind, chat_name=chat_name, chat_username=chat_username
        ):
            logger.info("[job %s] done (media delivered)", job_id)
            self._cleanup_local_media(job_id, path)
        else:
            logger.error("[job %s] giving up after send failure", job_id)
            self._send_text_retry(
                job_id, self._media_send_error_text(kind),
                chat_name=chat_name, chat_username=chat_username,
            )
        self.state.remove_job(job_id)

    def _cleanup_local_media(self, job_id, path):
        """Delete the generated media file only after it was delivered to the group."""
        try:
            resolved = os.path.abspath(path)
            if os.path.dirname(resolved) != os.path.abspath(FILES_BOT_DIR):
                logger.warning("[job %s] skip local media cleanup outside bot dir: %s", job_id, path)
                return
            os.remove(resolved)
            logger.info("[job %s] local media removed: %s", job_id, resolved)
        except FileNotFoundError:
            pass
        except OSError as exc:
            logger.warning("[job %s] failed to remove local media %s: %s", job_id, path, exc)

    def _cleanup_engineering_deliverables(self, job_id, eng_job_id, downloaded):
        """Delete downloaded engineering deliverables after they were delivered (one-off task files)."""
        base = os.path.abspath(os.path.join(FILES_BOT_DIR, eng_job_id))
        root = os.path.abspath(FILES_BOT_DIR)
        if os.path.dirname(base) != root:
            logger.warning("[job %s] skip engineering cleanup outside bot dir: %s", job_id, base)
            return
        removed = 0
        for _name, dest in downloaded or []:
            try:
                resolved = os.path.abspath(dest)
                if os.path.dirname(resolved) != base:
                    logger.warning("[job %s] skip deliverable cleanup outside job dir: %s", job_id, dest)
                    continue
                os.remove(resolved)
                removed += 1
            except FileNotFoundError:
                pass
            except OSError as exc:
                logger.warning("[job %s] failed to remove deliverable %s: %s", job_id, dest, exc)
        try:
            os.rmdir(base)
        except OSError:
            pass
        logger.info("[job %s] engineering deliverables cleaned up (%d files)", job_id, removed)

    def process_engineering_trigger_job(self, job):
        """处理以“生文件”开头的群工程任务：独立于聊天/群记忆，收集本轮参考后提交工程后端。"""
        job_id = job["id"]
        text = job.get("text") or job.get("prompt") or ""
        chat_username = job.get("chat_username") or GROUP_USERNAME
        chat_name = job.get("chat_name") or self._group_name(chat_username)
        logger.info(
            "[job %s] engineering trigger from %s (group %r): %r media=%s quoted=%s",
            job_id, job.get("sender", ""), chat_name, text[:160],
            [m.get("kind") for m in (job.get("media") or [])],
            bool(job.get("quoted_content")),
        )
        if self.llm is not None and "safety" not in job:
            verdict = paomian.classify_message(
                self.llm, text, [], extra_context=classification_extra_context(job)
            )
            job["safety"] = verdict.get("safety", "allow")
            self.state.update_job(
                job_id,
                safety=job["safety"],
                intent="artifact",
                reason=verdict.get("reason", ""),
                refusal_text=verdict.get("refusal_text", ""),
            )
            logger.info(
                "[job %s] engineering classified safety=%s reason=%s",
                job_id, job["safety"], verdict.get("reason", ""),
            )
        if job.get("safety") == "refuse":
            refusal = job.get("refusal_text") or paomian.REFUSAL_TEXT
            if self._send_text_retry(
                job_id, refusal, chat_name=chat_name, chat_username=chat_username
            ):
                logger.info("[job %s] refusal sent", job_id)
            else:
                logger.error("[job %s] refusal text could not be sent", job_id)
            self.state.remove_job(job_id)
            return
        try:
            try:
                attachment_context = self._build_engineering_reference_context(job, text)
                job["attachment_context"] = attachment_context
                update_kwargs = {"attachment_context": attachment_context}
                if job.get("reference_images"):
                    update_kwargs["reference_images"] = job["reference_images"]
                if job.get("reference_files"):
                    update_kwargs["reference_files"] = job["reference_files"]
                self.state.update_job(job_id, **update_kwargs)
                logger.info(
                    "[job %s] engineering reference context built (%d chars, direct_images=%d, files=%d)",
                    job_id, len(attachment_context),
                    len(job.get("reference_images") or []),
                    len(job.get("reference_files") or []),
                )
            except Exception as exc:
                logger.warning("[job %s] build engineering reference failed: %s", job_id, exc)
            self.process_engineering_job(job)
        except Exception:
            logger.error("[job %s] engineering job crashed:\n%s", job_id, traceback.format_exc())
            self._send_text_retry(
                job_id, paomian.DEFAULT_FAIL_TEXT, chat_name=chat_name, chat_username=chat_username
            )
            self.state.remove_job(job_id)

    def process_mention_job(self, job):
        job_id = job["id"]
        text = job.get("text") or job.get("prompt") or ""
        context = job.get("context") or []
        chat_username = job.get("chat_username") or GROUP_USERNAME
        chat_name = job.get("chat_name") or self._group_name(chat_username)
        memory = self._memory_for(chat_username)
        logger.info(
            "[job %s] %s from %s (group %r): %r",
            job_id, "quote" if job.get("quoted_bot") else "mention",
            job.get("sender", ""), chat_name, text[:160],
        )
        for command in ("生图", "生视频", "生文件"):
            if text.lstrip().startswith(command):
                hint = f"不用艾特我，直接发送以「{command}」开头的消息就行。"
                if self._send_text_retry(
                    job_id, hint, chat_name=chat_name, chat_username=chat_username,
                    quote_text=text, mention_name=job.get("sender"),
                ):
                    logger.info("[job %s] command hint sent for %s", job_id, command)
                else:
                    logger.error("[job %s] command hint could not be sent", job_id)
                self.state.remove_job(job_id)
                return
        if self.llm is None:
            logger.error("[job %s] LLM client unavailable", job_id)
            self.state.remove_job(job_id)
            return
        if "safety" not in job or "intent" not in job:
            verdict = paomian.classify_message(
                self.llm, text, context, extra_context=classification_extra_context(job)
            )
            job.update(verdict)
            self.state.update_job(
                job_id,
                safety=verdict["safety"],
                intent=verdict["intent"],
                reason=verdict.get("reason", ""),
                refusal_text=verdict.get("refusal_text", ""),
            )
            logger.info(
                "[job %s] classified safety=%s intent=%s reason=%s",
                job_id, verdict["safety"], verdict["intent"], verdict.get("reason", ""),
            )
        if job.get("safety") == "refuse":
            refusal = job.get("refusal_text") or paomian.REFUSAL_TEXT
            if self._send_text_retry(
                job_id, refusal, chat_name=chat_name, chat_username=chat_username,
                quote_text=text, mention_name=job.get("sender"),
            ):
                logger.info("[job %s] refusal sent", job_id)
                if memory is not None:
                    try:
                        memory.record_user_turn(
                            job.get("sender_username") or job.get("sender", ""),
                            job.get("sender", ""),
                            "assistant",
                            refusal,
                        )
                    except Exception as exc:
                        logger.warning("record refusal turn failed: %s", exc)
            else:
                logger.error("[job %s] refusal text could not be sent", job_id)
            self.state.remove_job(job_id)
            return
        # 被 @ 只做普通聊天：即使分类结果包含交付意图，也不触发工程任务。
        images = []
        file_refs = []
        uploaded_files = []
        ocr_text = None
        extra_context = None
        quoted_content = str(job.get("quoted_content") or "").strip()
        if quoted_content and quoted_content not in ("[图片]", "[视频]"):
            extra_context = "引用内容：" + quoted_content[:3000]
        wants_ocr = bool(OCR_HINT_RE.search(text or ""))
        try:
            for item in job.get("media") or []:
                if item.get("kind") == "image":
                    loaded = self._load_group_image(
                        item, chat_username=chat_username, chat_name=chat_name
                    )
                    if not loaded:
                        continue
                    if wants_ocr and loaded.get("source") == "attachment":
                        try:
                            ocr_result = self.llm.ocr(
                                loaded["data"],
                                f"group-image-{item.get('local_id', 0)}.png",
                                loaded["mime"],
                                purpose="text_recognition",
                            )
                            extracted = str(ocr_result.get("text") or "").strip()
                            if extracted:
                                ocr_text = extracted[:4000]
                                logger.info(
                                    "[job %s] OCR image local_id=%s source=%s chars=%d",
                                    job_id, item.get("local_id"), loaded.get("source"), len(ocr_text),
                                )
                                continue
                        except Exception as exc:
                            logger.warning("[job %s] OCR failed, using vision instead: %s", job_id, exc)
                    images.append({k: loaded[k] for k in ("data", "mime")})
                    logger.info(
                        "[job %s] attached image local_id=%s source=%s",
                        job_id, item.get("local_id"), loaded.get("source"),
                    )
                elif item.get("kind") == "video":
                    resolved = item.get("resolved") if isinstance(item.get("resolved"), dict) else {}
                    is_channels = resolved.get("source") == "weixin-finder-cover" or quoted_content.startswith("[视频号]")
                    if is_channels:
                        # 视频号卡片本地只有封面+描述；打开微信播放器抓多帧画面做剧情理解。
                        captured = self._capture_quoted_channels_frames(
                            text, chat_username=chat_username, chat_name=chat_name
                        )
                        if captured:
                            images.extend({k: frame[k] for k in ("data", "mime")} for frame in captured)
                            note = "引用的是视频号卡片（本地没有完整 mp4）。以下是从微信视频号播放器按时间抓取的多帧画面，请结合描述和画面分析。"
                            if quoted_content:
                                note += "视频号信息：" + quoted_content
                            extra_context = (extra_context + "\n\n" if extra_context else "") + note
                            logger.info(
                                "[job %s] attached %d channels frames local_id=%s",
                                job_id, len(captured), item.get("local_id"),
                            )
                            continue
                    if item.get("local_id") and item.get("timestamp"):
                        video = self._wx_media_service(
                            int(item.get("local_id")), "video", int(item.get("timestamp")),
                            timeout=25, chat_username=chat_username,
                        )
                        if video and video.get("data"):
                            frames, transcript, duration = self._video_frames_and_transcript(
                                video["data"], tag=f"job {job_id}"
                            )
                            if frames:
                                images.extend({k: frame[k] for k in ("data", "mime")} for frame in frames)
                                note = (
                                    f"参考视频（约 {duration:.1f} 秒）：以下是从原始视频按时间均匀截取的多帧画面"
                                    "（每张图对应一个时间点，注意画面变化和结尾反转）。"
                                )
                                if transcript:
                                    note += "\n视频语音转写：" + transcript[:3000]
                                extra_context = (extra_context + "\n\n" if extra_context else "") + note
                                logger.info(
                                    "[job %s] attached %d video frames transcript=%d chars duration=%.1fs local_id=%s",
                                    job_id, len(frames), len(transcript), duration, item.get("local_id"),
                                )
                                continue
                    loaded = self._load_group_image(
                        item, chat_username=chat_username, chat_name=chat_name
                    )
                    if not loaded:
                        continue
                    images.append({k: loaded[k] for k in ("data", "mime")})
                    video_note = "参考视频画面（只能读取该帧/封面，无法读取完整视频）。"
                    extra_context = (extra_context + "\n\n" if extra_context else "") + video_note
                    logger.info(
                        "[job %s] attached video frame local_id=%s source=%s",
                        job_id, item.get("local_id"), loaded.get("source"),
                    )
                elif item.get("kind") == "file":
                    doc = self._load_received_document(item, job_id)
                    if not doc:
                        continue
                    filename, data, mime = doc
                    lower = filename.lower()
                    if lower.endswith((".txt", ".md", ".csv", ".json", ".yaml", ".yml", ".log")):
                        extra_context = data.decode("utf-8", errors="replace")[:6000]
                        logger.info("[job %s] loaded text document %s (%d chars)", job_id, filename, len(extra_context))
                        continue
                    if wants_ocr:
                        try:
                            ocr_result = self.llm.ocr(data, filename, mime, purpose="text_recognition")
                            extracted = str(ocr_result.get("text") or "").strip()
                            if extracted:
                                ocr_text = extracted[:4000]
                                logger.info(
                                    "[job %s] OCR document %s chars=%d", job_id, filename, len(ocr_text)
                                )
                                continue
                        except Exception as exc:
                            logger.warning("[job %s] OCR document %s failed: %s", job_id, filename, exc)
                    purpose = "text_recognition"
                    if lower.endswith((".ppt", ".pptx")) or re.search(
                        r"图片|图表|表格|示意图|幻灯片|版式|插图|图里|图中", text or "", re.IGNORECASE
                    ):
                        purpose = "rich_layout_recognition"
                    try:
                        uploaded = self.llm.upload_file(data, filename, mime, purpose=purpose)
                        file_id = uploaded.get("id")
                        if file_id:
                            file_refs.append(file_id)
                            uploaded_files.append(file_id)
                            logger.info(
                                "[job %s] Files API uploaded %s purpose=%s id=%s",
                                job_id, filename, purpose, file_id,
                            )
                    except Exception as exc:
                        logger.warning("[job %s] Files API upload %s failed: %s", job_id, filename, exc)
            memory_context = ""
            if memory is not None:
                try:
                    memory_context = group_memory.build_memory_context(
                        memory,
                        text,
                        sender_username=job.get("sender_username") or "",
                        sender_display=job.get("sender") or "",
                    )
                except Exception as exc:
                    logger.warning("[job %s] build memory context failed: %s", job_id, exc)
            reference_urls = self._collect_reference_urls(
                text, job.get("quoted_urls"), memory_store=memory
            )
            if reference_urls:
                fetched_links = self._fetch_reference_context(reference_urls)
                if fetched_links:
                    extra_context = (extra_context + "\n\n" if extra_context else "") + fetched_links
                logger.info("[job %s] reference urls=%s", job_id, reference_urls)
            reply = paomian.generate_chat_reply(
                self.llm,
                text,
                job.get("sender", ""),
                context,
                images=images,
                file_refs=file_refs,
                ocr_text=ocr_text,
                extra_context=extra_context,
                memory_context=memory_context,
                reference_urls=reference_urls,
                group_name=chat_name,
                mention_name=job.get("sender"),
            )
            if len(reply) > 600:
                reply = reply[:600].rstrip() + "…"
            if self._send_text_retry(
                job_id, reply, chat_name=chat_name, chat_username=chat_username,
                quote_text=text, mention_name=job.get("sender"),
            ):
                logger.info("[job %s] chat reply sent", job_id)
                if memory is not None:
                    try:
                        memory.record_user_turn(
                            job.get("sender_username") or job.get("sender", ""),
                            job.get("sender", ""),
                            "assistant",
                            reply,
                        )
                    except Exception as exc:
                        logger.warning("[job %s] record assistant turn failed: %s", job_id, exc)
            else:
                logger.error("[job %s] chat reply could not be sent", job_id)
            self.state.remove_job(job_id)
        except Exception as exc:
            logger.warning("[job %s] chat reply generation failed: %s", job_id, exc)
            self.state.remove_job(job_id)
        finally:
            for file_id in uploaded_files:
                try:
                    self.llm.delete_file(file_id)
                    logger.info("[job %s] Files API deleted %s", job_id, file_id)
                except Exception as exc:
                    logger.warning("[job %s] Files API delete %s failed: %s", job_id, file_id, exc)

    def _select_engineering_deliverable_items(self, files, prompt):
        items = [
            item for item in (files or [])
            if isinstance(item, dict) and str(item.get("name") or "").strip()
        ]
        if len(items) <= 1:
            return items
        p = (prompt or "").lower()
        def ext(item):
            return os.path.splitext(str(item.get("name") or ""))[1].lower()
        desired = []
        if re.search(r"html|网页|网站", p):
            desired = [".html", ".htm"]
        elif re.search(r"ppt|幻灯片", p):
            desired = [".pptx", ".ppt"]
        elif re.search(r"word|文档|报告", p):
            desired = [".docx", ".doc"]
        elif re.search(r"excel|表格|xlsx|csv", p):
            desired = [".xlsx", ".xls", ".csv"]
        elif re.search(r"pdf", p):
            desired = [".pdf"]
        elif re.search(r"视频|mp4", p):
            desired = [".mp4", ".mov", ".webm"]
        elif re.search(r"图片|海报|image|png|jpg", p):
            desired = [".png", ".jpg", ".jpeg", ".webp"]
        elif re.search(r"glb|stl|obj|3d模型|三维模型", p):
            desired = [".glb", ".stl", ".obj"]
        elif re.search(r"zip|源码|代码|脚本", p):
            desired = [".zip", ".py", ".js", ".ts", ".sh"]
        if desired:
            chosen = [item for item in items if ext(item) in desired]
            if chosen:
                return chosen[:3]
        explicit_aux = bool(re.search(r"readme|说明|preview|预览|源码|脚本|代码|glb|模型|图片|预览图", p))
        if not explicit_aux:
            filtered = []
            for item in items:
                name = os.path.basename(str(item.get("name") or "")).lower()
                if name.startswith(("readme", "preview", "generate_")) or name == "requirements.txt" or name.endswith((".pyc", ".tmp")):
                    continue
                filtered.append(item)
            if filtered:
                return filtered[:3]
        return items[:2]

    def process_engineering_job(self, job):
        job_id = job["id"]
        if self.eng_sandbox is None:
            raise RuntimeError("Engineering sandbox client unavailable")
        prompt = job.get("text") or job.get("prompt") or ""
        chat_username = job.get("chat_username") or GROUP_USERNAME
        chat_name = job.get("chat_name") or self._group_name(chat_username)
        eng_job_id = job.get("eng_job_id")
        chat_id = job.get("eng_chat_id")
        # 群内工程任务是一次性独立任务：每次都新建工单/工作区，不携带群聊历史上下文，
        # 也不延续上一次任务的文件或会话。
        fresh_request = True
        if not chat_id:
            chat_id = f"wechat_group_{job_id}"
            job["fresh_request"] = True
        message_id = f"wechat_msg_{job_id}"
        context_msgs = []
        if not eng_job_id:
            view = self.eng_sandbox.submit_engineering(
                prompt,
                context_msgs,
                paomian.engineering_task_type(prompt),
                chat_id,
                message_id,
                attachment_context=job.get("attachment_context") or "",
                reference_images=job.get("reference_images") or [],
                reference_files=job.get("reference_files") or [],
                fresh_request=fresh_request,
            )
            eng_job_id = (view or {}).get("id")
            if not eng_job_id:
                raise RuntimeError(f"engineering submit returned no job id: {str(view)[:300]}")
            job["eng_job_id"] = eng_job_id
            job["eng_chat_id"] = chat_id
            self.state.update_job(
                job_id, eng_job_id=eng_job_id, eng_chat_id=chat_id,
                intent="artifact", safety=job.get("safety", "allow"),
            )
            logger.info(
                "[job %s] engineering job submitted: id=%s status=%s ticket=%s title=%r",
                job_id, eng_job_id, (view or {}).get("status"),
                (view or {}).get("ticketId"), (view or {}).get("ticketTitle"),
            )
        # 不设 bot 本地超时：后端任务会维护自己的终态和失效清理，bot 持续轮询到终态为止，
        # 完成后立即下载并发送，避免长时间工程任务被本地截止时间提前放弃。
        last_sig = None
        data = None
        while True:
            try:
                data = self.eng_sandbox.get_job(eng_job_id, include_result=True) or {}
            except Exception as exc:
                logger.warning("[job %s] engineering poll error: %s", job_id, exc)
                time.sleep(5)
                continue
            sig = (
                data.get("status"), data.get("phase"), data.get("progress"),
                data.get("ticketId"), data.get("ticketTitle"), data.get("decision"),
            )
            if sig != last_sig:
                logger.info(
                    "[job %s] engineering state: status=%s phase=%s progress=%s ticket=%s decision=%s",
                    job_id, sig[0], sig[1], sig[2], sig[3], sig[5],
                )
                last_sig = sig
            if data.get("status") in ("completed", "failed", "cancelled"):
                break
            time.sleep(4)
        if data.get("status") != "completed":
            logger.warning(
                "[job %s] engineering job %s ended status=%s error=%s",
                job_id, eng_job_id, data.get("status"), str(data.get("error") or "")[:200],
            )
            self._send_text_retry(
                job_id, paomian.DEFAULT_FAIL_TEXT, chat_name=chat_name, chat_username=chat_username
            )
            self.state.remove_job(job_id)
            return
        result = data.get("result") if isinstance(data.get("result"), dict) else {}
        content = paomian.clean_engineering_content(
            result.get("content") or data.get("content") or (data.get("result") if isinstance(data.get("result"), str) else "")
        )
        files = result.get("files") if isinstance(result.get("files"), list) else (data.get("files") if isinstance(data.get("files"), list) else [])
        selected_files = self._select_engineering_deliverable_items(files, prompt)
        if len(selected_files) != len([f for f in files if isinstance(f, dict)]):
            logger.info(
                "[job %s] deliverable filter selected %s (from %d files)",
                job_id, [str(f.get("name") or "") for f in selected_files], len([f for f in files if isinstance(f, dict)]),
            )
        job_dir_host = os.path.join(FILES_BOT_DIR, eng_job_id)
        downloaded = []
        for item in selected_files:
            if not isinstance(item, dict):
                continue
            api_name = str(item.get("name") or "").strip()
            name = os.path.basename(api_name)
            if not name or name in (".", ".."):
                continue
            name = re.sub(r"(?i)(?:[_-]v\d+)+(?=\.[^.]+$)", "", name) or name
            try:
                os.makedirs(job_dir_host, exist_ok=True)
                os.chmod(job_dir_host, 0o755)
                dest = os.path.join(job_dir_host, name)
                self.eng_sandbox.download_file(eng_job_id, api_name, dest)
                downloaded.append((name, dest))
                logger.info("[job %s] downloaded deliverable %s (%s bytes)", job_id, name, os.path.getsize(dest))
            except Exception as exc:
                logger.error("[job %s] failed to download deliverable %s: %s", job_id, api_name, exc)
        if not content and not downloaded:
            content = "任务完成了，但这次没有生成可下载的交付文件。"
        ok = True
        # When a requested deliverable file is present, send only the file(s) (no long summary spam).
        if content and not downloaded:
            if len(content) > 600:
                content = content[:600].rstrip() + "…"
            ok = self._send_text_retry(
                job_id, content, chat_name=chat_name, chat_username=chat_username
            ) and ok
        for name, dest in downloaded:
            kind = media_kind_for_path(name)
            container_path = f"/config/files/bot/{eng_job_id}/{name}"
            ok = self._send_media_retry(
                job_id, container_path, kind, chat_name=chat_name, chat_username=chat_username
            ) and ok
        if ok:
            logger.info("[job %s] engineering deliverables delivered (%d files)", job_id, len(downloaded))
            self._cleanup_engineering_deliverables(job_id, eng_job_id, downloaded)
        else:
            logger.error("[job %s] some engineering deliverables failed to send", job_id)
        self.state.remove_job(job_id)

    def initialize_cursor(self):
        for group in self.groups:
            self._initialize_cursor_for_group(group)

    def _initialize_cursor_for_group(self, group):
        username = group["username"]
        if self.state.cursor(username) is not None:
            try:
                data = self.fetch_history(limit=50, chat_username=username)
                for msg in data.get("messages") or []:
                    if is_blocked_message(msg):
                        continue
                    self._remember_context(msg, username)
                    self._remember_media(msg, username)
                    self._record_memory_message(msg, username)
            except Exception:
                pass
            return
        data = self.fetch_history(limit=50, chat_username=username)
        msgs = data.get("messages") or []
        cursor = message_cursor(msgs[-1]) if msgs else (0, 0)
        for msg in msgs:
            if is_blocked_message(msg):
                continue
            self._remember_context(msg, username)
            self._remember_media(msg, username)
            self._record_memory_message(msg, username)
        self.state.set_cursor(cursor, username)
        logger.info(
            "initialized cursor for %r at %s (no historical messages processed)",
            group.get("name") or username, cursor,
        )

    def run(self):
        logger.info(
            "bot starting: groups=%s, allow_self=%s, poll=%.1fs, workers=%d",
            [(g.get("name"), g.get("username")) for g in self.groups],
            ALLOW_SELF, POLL_SECONDS, MAX_WORKERS,
        )
        while True:
            try:
                self.initialize_cursor()
                break
            except Exception as exc:
                logger.warning("initialization failed, retrying: %s", exc)
                time.sleep(2)
        for group in self.groups:
            self._backfill_memory(group["username"])
        for group in self.groups:
            username = group["username"]
            memory = self._memory_for(username)
            if memory is None or self.llm is None:
                continue
            try:
                manager = group_memory.MemoryManager(
                    memory, self.llm, group_name=group.get("name") or ""
                )
                manager.run_due_tasks()
                manager.start()
                self.memory_managers.append(manager)
                if username == GROUP_USERNAME:
                    self.memory_manager = manager
            except Exception as exc:
                logger.warning(
                    "memory manager failed to start for %r: %s",
                    group.get("name") or username, exc,
                )
        self.start_workers()
        error_logged_at = {}
        while True:
            for group in self.groups:
                username = group["username"]
                name = group.get("name") or username
                try:
                    data = self.fetch_history(limit=50, chat_username=username)
                    msgs = data.get("messages") or []
                    cursor = self.state.cursor(username) or (0, 0)
                    context = list(self._context_for(username))
                    for msg in sorted(msgs, key=message_cursor):
                        key = message_cursor(msg)
                        if key <= cursor:
                            continue
                        if is_blocked_message(msg):
                            logger.info(
                                "ignored blocked user message local_id=%s sender=%s in %r",
                                msg.get("local_id"),
                                msg.get("sender_username") or msg.get("sender") or "?",
                                name,
                            )
                            cursor = key
                            self.state.set_cursor(cursor, username)
                            continue
                        self.handle_message(
                            msg, context, chat_username=username, chat_name=name
                        )
                        self._remember_context(msg, username)
                        self._record_memory_message(msg, username)
                        cursor = key
                        self.state.set_cursor(cursor, username)
                        context = list(self._context_for(username))
                    error_logged_at[username] = 0.0
                except Exception as exc:
                    now = time.time()
                    if now - error_logged_at.get(username, 0.0) > 20:
                        logger.warning("poll error (%s): %s", name, exc)
                        error_logged_at[username] = now
            time.sleep(POLL_SECONDS)

    def handle_message(self, msg, context=None, chat_username=None, chat_name=None):
        chat_username = chat_username or GROUP_USERNAME
        chat_name = chat_name or self._group_name(chat_username)
        if is_blocked_message(msg):
            logger.info(
                "ignored blocked user message local_id=%s sender=%s in %r",
                msg.get("local_id"), msg.get("sender_username") or msg.get("sender") or "?", chat_name,
            )
            return
        raw_content = str(msg.get("content") or "")
        quoted_info = {}
        if msg.get("type_code") == 1 and msg.get("type_id") == "text":
            content_text = raw_content
        elif msg.get("type_id") == "appmsg":
            quoted_info = extract_quoted_payload(msg)
            content_text = quoted_info.get("text") or ""
            if not content_text:
                self._remember_media(msg, chat_username)
                return
            quote_resolved = self._resolve_quote_bridge(msg, chat_username)
            if quote_resolved:
                full_body = str((quote_resolved.get("message") or {}).get("title") or "").strip()
                if full_body:
                    quoted_info["text"] = full_body
                    content_text = full_body
                refer = quote_resolved.get("refer") or {}
                if refer:
                    quoted_info["resolved_refer"] = refer
                    if refer.get("media_kind"):
                        quoted_info["media_kind"] = refer.get("media_kind")
                    if refer.get("text"):
                        quoted_info["quoted"] = refer.get("text")
                    if refer.get("file_name"):
                        quoted_info["file_name"] = refer.get("file_name")
                resolved_media = quote_resolved.get("media")
                if isinstance(resolved_media, dict) and resolved_media.get("ok") and resolved_media.get("path"):
                    quoted_info["resolved_media"] = resolved_media
                urls = quoted_info.get("urls") or []
                for source_text in (full_body, str(refer.get("text") or ""), str(refer.get("raw_content") or "")):
                    for url in extract_urls(source_text, 5):
                        if url not in urls and len(urls) < 5:
                            urls.append(url)
                quoted_info["urls"] = urls
        else:
            self._remember_media(msg, chat_username)
            return
        if not ALLOW_SELF and is_self_message(msg):
            return
        sender = msg.get("sender") or ""
        content = content_text
        context = context or []
        quoted_media = self._find_quoted_media(msg, quoted_info)
        quoted_urls = quoted_info.get("urls") or []
        parsed = parse_trigger(content)
        mention_text = None
        quoted_bot = False
        if not parsed:
            mention_text = strip_mention(content)
            mentioned = mention_text is not None
            # 被 @ 只能聊天：@ 后的文字即使是“生图/生视频/生文件”也不能触发命令。
            if mention_text is not None and not mention_text.strip():
                mention_text = None
            if mention_text is None and not mentioned and is_quoted_self(quoted_info):
                # 引用了机器人的消息时，即使没有 @ 也按点名消息处理，只进入聊天。
                quoted_text = content.strip()
                if quoted_text:
                    mention_text = quoted_text
                    quoted_bot = True
        room_prefix = ""
        if chat_username != GROUP_USERNAME:
            room_prefix = re.sub(r"[^A-Za-z0-9_-]+", "_", chat_username.split("@")[0]) + "-"
        job_id = f"{room_prefix}{int(msg.get('timestamp') or 0)}-{int(msg.get('local_id') or 0)}"
        base_job = {
            "id": job_id,
            "chat_username": chat_username,
            "chat_name": chat_name,
            "sender": sender,
            "sender_username": msg.get("sender_username") or "",
            "timestamp": int(msg.get("timestamp") or 0),
            "local_id": int(msg.get("local_id") or 0),
            "created_at": int(time.time()),
        }
        if parsed:
            kind, prompt = parsed
            # 工程/媒体触发只使用本条消息引用的参考；不扫描 recent_media/群历史。
            media = list(quoted_media)
            job = dict(
                base_job,
                kind=kind,
                prompt=prompt,
                text=prompt,
                raw_text=content,
                quoted_text=quoted_info.get("text") or "",
                quoted_content=quoted_info.get("quoted") or "",
                quoted_media=quoted_media,
                quoted_urls=quoted_urls,
                media=media,
            )
            if self.state.add_job(job):
                logger.info(
                    "trigger accepted: job=%s group=%r kind=%s sender=%s prompt=%r media=%s quoted_media=%s",
                    job_id, chat_name, kind, sender, prompt[:120],
                    [m.get("kind") for m in media], [m.get("kind") for m in quoted_media],
                )
                self.jobs.put(job)
            return
        if mention_text:
            media = list(quoted_media)
            for item in self._select_recent_media(msg, mention_text, chat_username):
                if any(m.get("local_id") == item.get("local_id") and m.get("kind") == item.get("kind") for m in media):
                    continue
                media.append(item)
            job = dict(
                base_job,
                kind="mention",
                quoted_bot=quoted_bot,
                prompt=mention_text,
                text=mention_text,
                raw_text=content,
                context=context[-10:],
                context_messages=[{"role": "user", "content": line} for line in context[-10:]],
                media=media,
                quoted_text=quoted_info.get("text") or "",
                quoted_content=quoted_info.get("quoted") or "",
                quoted_media=quoted_media,
                quoted_urls=quoted_urls,
            )
            if self.state.add_job(job):
                memory = self._memory_for(chat_username)
                if memory is not None:
                    try:
                        memory.record_user_turn(
                            job.get("sender_username") or sender,
                            sender,
                            "user",
                            mention_text,
                            timestamp=int(msg.get("timestamp") or time.time()),
                        )
                    except Exception as exc:
                        logger.warning("record user turn failed: %s", exc)
                logger.info(
                    "%s accepted: job=%s group=%r sender=%s text=%r media=%s quoted=%s",
                    "quote" if quoted_bot else "mention",
                    job_id, chat_name, sender, mention_text[:120], [m.get("kind") for m in media],
                    bool(quoted_info),
                )
                self.jobs.put(job)
            return

def test_send_cli(container_path, chat_name):
    mcp = McpClient()
    ui = WeChatUI(mcp)
    # Temporarily override group target for local UI verification.
    global GROUP_USERNAME, GROUP_NAME
    GROUP_NAME = chat_name
    if chat_name == "文件传输助手":
        GROUP_USERNAME = "filehelper"
    main = ui.main_window()
    with UI_LOCK:
        main = ui.main_window()
        before_meta = mcp_json(mcp, "wx_history", {"chat": GROUP_USERNAME, "limit": 1}, timeout=45)
        msgs = before_meta.get("messages") or []
        before = (
            (int(msgs[-1].get("timestamp") or 0), int(msgs[-1].get("local_id") or 0))
            if msgs else (0, 0)
        )
        ui.open_chat(main["id"], GROUP_NAME)
        ui._choose_file(main["id"], container_path)
        time.sleep(1.6)
        root = ui.window_tree(main["id"])
        send_btn = next(
            (n for n in tree_nodes(root) if n.get("role") == "button" and (n.get("name") or "") == "发送" and n.get("bounds")),
            None,
        )
        if send_btn is None:
            raise SystemExit("send button not found")
        ui.click(send_btn["bounds"])
        deadline = time.time() + 30
        while time.time() < deadline:
            time.sleep(1.2)
            data = mcp_json(mcp, "wx_history", {"chat": GROUP_USERNAME, "limit": 8}, timeout=45)
            for msg in reversed(data.get("messages") or []):
                cursor = (int(msg.get("timestamp") or 0), int(msg.get("local_id") or 0))
                if cursor > before and msg.get("sender") == SELF_DISPLAY:
                    print(json.dumps(msg, ensure_ascii=False))
                    return 0
        raise SystemExit("send not confirmed")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--test-send", nargs=2, metavar=("CONTAINER_PATH", "CHAT_NAME"))
    args = parser.parse_args()
    setup_logging()
    if args.test_send:
        container_path, chat_name = args.test_send
        return test_send_cli(container_path, chat_name)
    try:
        import news_manager
        news_manager.start_news_manager()
    except ImportError:
        logger.info("news_manager not installed; skipping optional site news automation")
    except Exception:
        logger.warning("news manager failed to start:\n%s", traceback.format_exc())
    Bot().run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
