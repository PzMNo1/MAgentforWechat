#!/usr/bin/env python3
"""Persistent group/user memory for the lobster group bot.

- Raw group messages, per-user @ conversation turns and daily/weekly summaries are
  stored in SQLite (0600) for 7 days; a daily cleanup deletes anything older.
- Group memory and per-user memory are kept in separate tables and rendered with
  explicit headings so the model can distinguish them.
"""
import logging
import os
import re
import sqlite3
import threading
import time
from datetime import datetime, time as dt_time, timedelta

DEFAULT_DB_PATH = os.environ.get("WEIXIN_BOT_MEMORY_DB", "/opt/wechat-agent/weixin-group-bot/memory.sqlite3")
RETENTION_DAYS = 7
HKT_OFFSET_SECONDS = 8 * 3600

logger = logging.getLogger("weixin-group-bot")


def _day_bounds(day):
    start = datetime(day.year, day.month, day.day, tzinfo=datetime.now().astimezone().tzinfo)
    end = start + timedelta(days=1)
    return int(start.timestamp()), int(end.timestamp())


class MemoryStore:
    def __init__(self, path=DEFAULT_DB_PATH):
        self.path = path
        self.lock = threading.RLock()
        self.conn = sqlite3.connect(path, check_same_thread=False, timeout=10)
        self.conn.row_factory = sqlite3.Row
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        with self.lock:
            self.conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp INTEGER NOT NULL,
                    local_id INTEGER,
                    sender TEXT,
                    sender_username TEXT,
                    content TEXT NOT NULL,
                    is_bot INTEGER NOT NULL DEFAULT 0,
                    UNIQUE(timestamp, local_id, sender_username)
                );
                CREATE INDEX IF NOT EXISTS idx_messages_ts ON messages(timestamp);
                CREATE INDEX IF NOT EXISTS idx_messages_user_ts ON messages(sender_username, timestamp);
                CREATE TABLE IF NOT EXISTS user_turns (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp INTEGER NOT NULL,
                    user_username TEXT NOT NULL,
                    user_display TEXT,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_user_turns_user_ts ON user_turns(user_username, timestamp);
                CREATE TABLE IF NOT EXISTS summaries (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    kind TEXT NOT NULL,
                    period_start INTEGER NOT NULL,
                    period_end INTEGER NOT NULL,
                    content TEXT NOT NULL,
                    created_at INTEGER NOT NULL,
                    UNIQUE(kind, period_start, period_end)
                );
                CREATE INDEX IF NOT EXISTS idx_summaries_period ON summaries(kind, period_end);
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT
                );
                """
            )
            self.conn.commit()

    # ---------------------------------------------------------------- meta
    def meta_get(self, key):
        with self.lock:
            row = self.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
            return row["value"] if row else ""

    def meta_set(self, key, value):
        with self.lock:
            self.conn.execute(
                "INSERT INTO meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, str(value)),
            )
            self.conn.commit()

    # ------------------------------------------------------------- writers
    def record_message(self, timestamp, local_id, sender, sender_username, content, is_bot=False):
        text = str(content or "").strip()[:2000]
        if not text or not timestamp:
            return False
        with self.lock:
            cur = self.conn.execute(
                """INSERT OR IGNORE INTO messages(timestamp, local_id, sender, sender_username, content, is_bot)
                   VALUES(?, ?, ?, ?, ?, ?)""",
                (int(timestamp), int(local_id or 0), str(sender or "")[:120], str(sender_username or "")[:120], text, 1 if is_bot else 0),
            )
            self.conn.commit()
            return cur.rowcount > 0

    def record_user_turn(self, user_username, user_display, role, content, timestamp=None):
        text = str(content or "").strip()[:2000]
        key = str(user_username or user_display or "").strip()
        if not text or not key or role not in ("user", "assistant"):
            return False
        ts = int(timestamp or time.time())
        with self.lock:
            self.conn.execute(
                """INSERT INTO user_turns(timestamp, user_username, user_display, role, content)
                   VALUES(?, ?, ?, ?, ?)""",
                (ts, key[:120], str(user_display or "")[:120], role, text),
            )
            self.conn.commit()
            return True

    def add_summary(self, kind, period_start, period_end, content):
        text = str(content or "").strip()
        if not text:
            return False
        with self.lock:
            self.conn.execute(
                """INSERT INTO summaries(kind, period_start, period_end, content, created_at)
                   VALUES(?, ?, ?, ?, ?)
                   ON CONFLICT(kind, period_start, period_end) DO UPDATE SET content = excluded.content, created_at = excluded.created_at""",
                (kind, int(period_start), int(period_end), text[:8000], int(time.time())),
            )
            self.conn.commit()
            return True

    # ------------------------------------------------------------- readers
    def _rows(self, sql, params=()):
        with self.lock:
            return [dict(row) for row in self.conn.execute(sql, params).fetchall()]

    def group_messages(self, limit=80, since_ts=None, before_ts=None, exclude_bot=False):
        clauses = []
        params = []
        if since_ts is not None:
            clauses.append("timestamp >= ?")
            params.append(int(since_ts))
        if before_ts is not None:
            clauses.append("timestamp < ?")
            params.append(int(before_ts))
        if exclude_bot:
            clauses.append("is_bot = 0")
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        limit = max(1, min(300, int(limit or 80)))
        rows = self._rows(
            f"SELECT timestamp, local_id, sender, sender_username, content, is_bot FROM messages {where} ORDER BY timestamp DESC, local_id DESC LIMIT ?",
            (*params, limit),
        )
        rows.reverse()
        return rows

    def messages_between(self, start_ts, end_ts, limit=1000):
        limit = max(1, min(5000, int(limit or 1000)))
        return self._rows(
            """SELECT timestamp, local_id, sender, sender_username, content, is_bot FROM messages
               WHERE timestamp >= ? AND timestamp < ? ORDER BY timestamp ASC, local_id ASC LIMIT ?""",
            (int(start_ts), int(end_ts), limit),
        )

    def user_messages(self, user_username=None, user_display=None, limit=80, since_ts=None):
        clauses = ["is_bot = 0"]
        params = []
        if user_username:
            clauses.append("sender_username = ?")
            params.append(str(user_username))
        elif user_display:
            clauses.append("sender = ?")
            params.append(str(user_display))
        else:
            return []
        if since_ts is not None:
            clauses.append("timestamp >= ?")
            params.append(int(since_ts))
        limit = max(1, min(300, int(limit or 80)))
        rows = self._rows(
            f"SELECT timestamp, local_id, sender, sender_username, content FROM messages WHERE {' AND '.join(clauses)} ORDER BY timestamp DESC, local_id DESC LIMIT ?",
            (*params, limit),
        )
        rows.reverse()
        return rows

    def user_thread(self, user_username, limit=40, since_ts=None):
        if not user_username:
            return []
        clauses = ["user_username = ?"]
        params = [str(user_username)]
        if since_ts is not None:
            clauses.append("timestamp >= ?")
            params.append(int(since_ts))
        limit = max(1, min(200, int(limit or 40)))
        rows = self._rows(
            f"SELECT timestamp, user_username, user_display, role, content FROM user_turns WHERE {' AND '.join(clauses)} ORDER BY timestamp DESC, id DESC LIMIT ?",
            (*params, limit),
        )
        rows.reverse()
        return rows

    def recent_speakers(self, since_ts):
        return self._rows(
            """SELECT sender, sender_username, MAX(timestamp) AS last_ts, COUNT(*) AS msg_count
               FROM messages WHERE is_bot = 0 AND timestamp >= ?
               GROUP BY sender, sender_username ORDER BY last_ts DESC LIMIT 200""",
            (int(since_ts),),
        )

    def latest_summaries(self, limit=6):
        rows = self._rows(
            "SELECT kind, period_start, period_end, content, created_at FROM summaries ORDER BY period_end DESC, id DESC LIMIT ?",
            (max(1, min(30, int(limit or 6))),),
        )
        return rows

    def summary_exists(self, kind, period_start, period_end):
        with self.lock:
            row = self.conn.execute(
                "SELECT 1 FROM summaries WHERE kind = ? AND period_start = ? AND period_end = ?",
                (kind, int(period_start), int(period_end)),
            ).fetchone()
            return row is not None

    def counts(self):
        with self.lock:
            result = {}
            for table in ("messages", "user_turns", "summaries"):
                result[table] = self.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            return result

    # --------------------------------------------------------------- prune
    def prune_older_than(self, cutoff_ts):
        cutoff = int(cutoff_ts)
        with self.lock:
            msg_count = self.conn.execute("DELETE FROM messages WHERE timestamp < ?", (cutoff,)).rowcount
            turn_count = self.conn.execute("DELETE FROM user_turns WHERE timestamp < ?", (cutoff,)).rowcount
            sum_count = self.conn.execute(
                "DELETE FROM summaries WHERE COALESCE(period_end, created_at) < ?", (cutoff,)
            ).rowcount
            self.conn.commit()
            return {"messages": msg_count, "user_turns": turn_count, "summaries": sum_count}


def _format_message(row):
    ts = int(row.get("timestamp") or 0)
    stamp = datetime.fromtimestamp(ts).strftime("%m-%d %H:%M")
    sender = row.get("sender") or row.get("sender_username") or "群友"
    content = re.sub(r"\s+", " ", str(row.get("content") or "")).strip()[:220]
    return f"[{stamp}] {sender}: {content}"


def _format_summary(row):
    start = int(row.get("period_start") or 0)
    end = int(row.get("period_end") or 0)
    if row.get("kind") == "weekly":
        label = f"{datetime.fromtimestamp(start).strftime('%m-%d')}~{datetime.fromtimestamp(end - 1).strftime('%m-%d')}"
    else:
        label = datetime.fromtimestamp(start).strftime("%m-%d")
    content = str(row.get("content") or "").strip()
    return f"[{row.get('kind')} {label}] {content[:1200]}"


def build_memory_context(store, text, sender_username=None, sender_display=None, now=None, max_chars=16000):
    now = now or datetime.now().astimezone()
    now_ts = int(now.timestamp())
    since_ts = now_ts - RETENTION_DAYS * 86400
    prompt_text = str(text or "")
    sections = []

    summaries = store.latest_summaries(6)
    if summaries:
        lines = ["【群记忆·日/周摘要（最近7天）】"]
        lines.extend(_format_summary(item) for item in reversed(summaries))
        sections.append("\n".join(lines))

    speakers = store.recent_speakers(since_ts)
    target = None
    for item in sorted(
        (sp for sp in speakers if sp.get("sender") and sp.get("sender") != sender_display and sp.get("sender_username") != sender_username),
        key=lambda sp: len(str(sp.get("sender") or "")),
        reverse=True,
    ):
        name = str(item.get("sender") or "")
        if len(name) >= 2 and name in prompt_text:
            target = (name, item.get("sender_username"))
            break

    if re.search(r"我和你|我和您|咱俩|你我|我们俩|我们两个", prompt_text):
        target = None

    today = now.date()
    day_start, day_end = _day_bounds(today)
    if re.search(r"日总结|今天|今日|当日|昨天", prompt_text):
        start_ts, label = (day_start - 86400 if "昨天" in prompt_text else day_start), "今日群消息"
    elif re.search(r"周总结|本周|这周|最近一周|一周|7天", prompt_text):
        start_ts, label = since_ts, "近7天群消息"
    else:
        start_ts, label = now_ts - 2 * 86400, "近两天群消息"
    group_rows = store.group_messages(limit=90, since_ts=max(start_ts, since_ts))
    if group_rows:
        lines = [f"【群记忆·{label}】"]
        lines.extend(_format_message(row) for row in group_rows)
        sections.append("\n".join(lines))

    thread_rows = store.user_thread(sender_username or sender_display, limit=24, since_ts=since_ts)
    if thread_rows:
        lines = ["【用户记忆·当前用户与你的对话（@ 对话）】"]
        for row in thread_rows:
            who = "你" if row.get("role") == "assistant" else (row.get("user_display") or "用户")
            stamp = datetime.fromtimestamp(int(row.get("timestamp") or 0)).strftime("%m-%d %H:%M")
            lines.append(f"[{stamp}] {who}: {re.sub(r'\\s+', ' ', str(row.get('content') or ''))[:400]}")
        sections.append("\n".join(lines))

    if target:
        name, username = target
        user_rows = store.user_messages(user_username=username, user_display=name, limit=70, since_ts=since_ts)
        if user_rows:
            lines = [f"【用户记忆·{name}在群里的发言】"]
            lines.extend(_format_message(row) for row in user_rows)
            sections.append("\n".join(lines))
        else:
            sections.append(f"【用户记忆·{name}在群里的发言】\n最近7天没有找到该用户的群聊记录。")

    if not target and not re.search(r"我和你|我和您|咱俩|你我|我们俩|我们两个", prompt_text) and re.search(r"(?:我|俺).{0,8}(?:说了什么|说过什么|发过什么|聊了什么|的发言|说的话)", prompt_text):
        user_rows = store.user_messages(user_username=sender_username, user_display=sender_display, limit=70, since_ts=since_ts)
        if user_rows:
            lines = ["【用户记忆·当前用户在群里的发言】"]
            lines.extend(_format_message(row) for row in user_rows)
            sections.append("\n".join(lines))

    return "\n\n".join(sections)[:max_chars]


class MemoryManager:
    def __init__(self, store, llm, group_name=""):
        self.store = store
        self.llm = llm
        self.group_name = group_name or "Your Group"
        self.started = False

    def generate_summary(self, kind, start_ts, end_ts, label):
        if self.llm is None:
            return None
        rows = self.store.messages_between(start_ts, end_ts, limit=1200)
        if not rows:
            return None
        lines = []
        total = 0
        for row in rows:
            line = _format_message(row)
            if total + len(line) > 30000:
                lines.append("…（消息过多已截断）")
                break
            lines.append(line)
            total += len(line)
        messages = [
            {
                "role": "system",
                "content": (
                    f"你是微信群“{self.group_name}”的记录员。请根据给定的群聊记录写一份简洁中文"
                    f"{label}，保留主要话题、结论、待办和值得记住的事实，不要编造，不要输出逐条复制。"
                    "控制在 400 字以内。"
                ),
            },
            {"role": "user", "content": "群聊记录：\n" + "\n".join(lines)},
        ]
        details = self.llm.chat(
            messages,
            max_tokens=900,
            temperature=0.4,
            timeout=90,
            web_tools=False,
            safety_check="high",
            return_details=True,
        )
        summary = str((details or {}).get("content") or "").strip()
        if not summary:
            raise RuntimeError("empty summary")
        self.store.add_summary(kind, start_ts, end_ts, summary)
        logger.info("[memory] %s摘要已生成：%s", label, summary[:80].replace("\n", " "))
        return summary

    def prune_if_due(self, now=None):
        now = now or datetime.now().astimezone()
        today_key = now.strftime("%Y-%m-%d")
        if self.store.meta_get("last_prune_date") == today_key:
            return
        cutoff = int(now.timestamp()) - RETENTION_DAYS * 86400
        removed = self.store.prune_older_than(cutoff)
        self.store.meta_set("last_prune_date", today_key)
        logger.info("[memory] 已清理超过%d天的记忆：%s", RETENTION_DAYS, removed)

    def ensure_daily_summary(self, now=None):
        now = now or datetime.now().astimezone()
        target_day = now.date() - timedelta(days=1)
        start_ts, end_ts = _day_bounds(target_day)
        if self.store.summary_exists("daily", start_ts, end_ts):
            return None
        if not self.store.messages_between(start_ts, end_ts, limit=1):
            return None
        try:
            return self.generate_summary("daily", start_ts, end_ts, f"{target_day.isoformat()} 日总结")
        except Exception as exc:
            logger.warning("[memory] 日总结生成失败：%s", exc)
            return None

    def ensure_weekly_summary(self, now=None):
        now = now or datetime.now().astimezone()
        today = now.date()
        monday_this_week = today - timedelta(days=today.weekday())
        prev_monday = monday_this_week - timedelta(days=7)
        start_ts = int(datetime(prev_monday.year, prev_monday.month, prev_monday.day, tzinfo=now.tzinfo).timestamp())
        end_ts = int(datetime(monday_this_week.year, monday_this_week.month, monday_this_week.day, tzinfo=now.tzinfo).timestamp())
        if self.store.summary_exists("weekly", start_ts, end_ts):
            return None
        if not self.store.messages_between(start_ts, end_ts, limit=1):
            return None
        label = f"{prev_monday.isoformat()}~{(monday_this_week - timedelta(days=1)).isoformat()} 周总结"
        try:
            return self.generate_summary("weekly", start_ts, end_ts, label)
        except Exception as exc:
            logger.warning("[memory] 周总结生成失败：%s", exc)
            return None

    def run_due_tasks(self):
        self.prune_if_due()
        self.ensure_daily_summary()
        self.ensure_weekly_summary()

    def _loop(self):
        while True:
            try:
                self.run_due_tasks()
            except Exception as exc:
                logger.warning("[memory] 定时记忆任务失败：%s", exc)
            time.sleep(30)

    def start(self):
        if self.started:
            return
        self.started = True
        thread = threading.Thread(target=self._loop, name="memory-manager", daemon=True)
        thread.start()
        logger.info("[memory] 记忆管理线程已启动（保留%d天，每日清理）", RETENTION_DAYS)
