"""SQLite persistence — sessions, messages (FTS5), delegation tasks, cron jobs.

Single connection (WAL) guarded by a lock: AISHA runs on one asyncio loop.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _id() -> str:
    return uuid.uuid4().hex[:16]


class Database:
    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._fts = False
        self.init()

    # ------------------------------------------------------------------
    def init(self) -> None:
        with self._lock, self._conn:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS sessions (
                    id         TEXT PRIMARY KEY,
                    bot        TEXT NOT NULL DEFAULT '',
                    channel    TEXT NOT NULL DEFAULT '',
                    title      TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_sessions_key ON sessions(bot, channel);

                CREATE TABLE IF NOT EXISTS messages (
                    id           INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id   TEXT NOT NULL,
                    role         TEXT NOT NULL,
                    content      TEXT NOT NULL DEFAULT '',
                    tool_calls   TEXT,
                    tool_call_id TEXT,
                    name         TEXT,
                    tokens_in    INTEGER NOT NULL DEFAULT 0,
                    tokens_out   INTEGER NOT NULL DEFAULT 0,
                    created_at   TEXT NOT NULL,
                    FOREIGN KEY (session_id) REFERENCES sessions(id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_messages_session ON messages(session_id, id);

                CREATE TABLE IF NOT EXISTS tasks (
                    id          TEXT PRIMARY KEY,
                    from_bot    TEXT NOT NULL,
                    to_bot      TEXT NOT NULL,
                    prompt      TEXT NOT NULL,
                    context     TEXT,
                    status      TEXT NOT NULL DEFAULT 'pending',
                    result      TEXT,
                    parent_id   TEXT,
                    thread_id   TEXT NOT NULL DEFAULT '',
                    hops        INTEGER NOT NULL DEFAULT 1,
                    created_at  TEXT NOT NULL,
                    updated_at  TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS cron_jobs (
                    id         TEXT PRIMARY KEY,
                    bot        TEXT NOT NULL,
                    schedule   TEXT NOT NULL,
                    prompt     TEXT NOT NULL,
                    deliver_to TEXT NOT NULL DEFAULT '',
                    enabled    INTEGER NOT NULL DEFAULT 1,
                    next_run   TEXT,
                    last_run   TEXT,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS bus_log (
                    id        INTEGER PRIMARY KEY AUTOINCREMENT,
                    sender    TEXT NOT NULL,
                    target    TEXT NOT NULL,
                    kind      TEXT NOT NULL,
                    thread_id TEXT NOT NULL DEFAULT '',
                    text      TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                """
            )
            try:
                self._conn.execute(
                    "CREATE VIRTUAL TABLE IF NOT EXISTS message_fts USING fts5("
                    "content, session_id UNINDEXED, message_id UNINDEXED)")
                self._fts = True
            except sqlite3.OperationalError:
                self._fts = False
            self._migrate()

    def _migrate(self) -> None:
        """Additive schema migrations for existing databases."""
        try:
            cols = {r["name"] for r in
                    self._conn.execute("PRAGMA table_info(cron_jobs)").fetchall()}
            if "model" not in cols:
                self._conn.execute(
                    "ALTER TABLE cron_jobs ADD COLUMN model TEXT NOT NULL DEFAULT ''")
            if "last_status" not in cols:
                self._conn.execute(
                    "ALTER TABLE cron_jobs ADD COLUMN last_status TEXT NOT NULL DEFAULT ''")
            if "last_result" not in cols:
                self._conn.execute(
                    "ALTER TABLE cron_jobs ADD COLUMN last_result TEXT NOT NULL DEFAULT ''")
            if "runs" not in cols:
                self._conn.execute(
                    "ALTER TABLE cron_jobs ADD COLUMN runs INTEGER NOT NULL DEFAULT 0")
            if "failures" not in cols:
                self._conn.execute(
                    "ALTER TABLE cron_jobs ADD COLUMN failures INTEGER NOT NULL DEFAULT 0")
            self._conn.commit()
        except sqlite3.OperationalError:
            pass

    # -- sessions -------------------------------------------------------
    def create_session(self, bot: str = "", channel: str = "", title: str = "") -> str:
        sid = _id()
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO sessions(id, bot, channel, title, created_at, updated_at)"
                " VALUES(?,?,?,?,?,?)", (sid, bot, channel, title, _now(), _now()))
        return sid

    def find_session(self, bot: str, channel: str) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT id FROM sessions WHERE bot=? AND channel=?"
                " ORDER BY updated_at DESC LIMIT 1", (bot, channel)).fetchone()
        return row["id"] if row else None

    def get_or_create_session(self, bot: str, channel: str) -> str:
        sid = self.find_session(bot, channel)
        return sid or self.create_session(bot=bot, channel=channel)

    def list_sessions(self, bot: str | None = None, limit: int = 50) -> list[dict]:
        q = "SELECT * FROM sessions"
        args: tuple = ()
        if bot is not None:
            q += " WHERE bot=?"
            args = (bot,)
        q += " ORDER BY updated_at DESC LIMIT ?"
        with self._lock:
            rows = self._conn.execute(q, (*args, limit)).fetchall()
        return [dict(r) for r in rows]

    def touch_session(self, session_id: str, title: str | None = None) -> None:
        with self._lock, self._conn:
            if title:
                self._conn.execute(
                    "UPDATE sessions SET updated_at=?, title=? WHERE id=?",
                    (_now(), title, session_id))
            else:
                self._conn.execute("UPDATE sessions SET updated_at=? WHERE id=?",
                                   (_now(), session_id))

    def session_exists(self, session_id: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM sessions WHERE id=?", (session_id,)).fetchone()
        return row is not None

    def delete_session(self, session_id: str) -> None:
        """Delete a session and ALL its messages (FTS rows included).

        Done explicitly (not just via ON DELETE CASCADE) so orphaned rows
        can never survive even if the FK pragma is off in an older db file.
        """
        with self._lock, self._conn:
            if self._fts:
                self._conn.execute(
                    "DELETE FROM message_fts WHERE session_id=?",
                    (session_id,))
            self._conn.execute(
                "DELETE FROM messages WHERE session_id=?", (session_id,))
            self._conn.execute(
                "DELETE FROM sessions WHERE id=?", (session_id,))

    # -- messages -------------------------------------------------------
    def add_message(self, session_id: str, role: str, content: str,
                    tool_calls: list[dict] | None = None,
                    tool_call_id: str | None = None,
                    name: str | None = None,
                    tokens_in: int = 0, tokens_out: int = 0) -> int:
        tc_json = json.dumps(tool_calls, ensure_ascii=False) if tool_calls else None
        with self._lock, self._conn:
            cur = self._conn.execute(
                "INSERT INTO messages(session_id, role, content, tool_calls,"
                " tool_call_id, name, tokens_in, tokens_out, created_at)"
                " VALUES(?,?,?,?,?,?,?,?,?)",
                (session_id, role, content, tc_json, tool_call_id, name,
                 tokens_in, tokens_out, _now()))
            mid = int(cur.lastrowid or 0)
            if self._fts and content:
                self._conn.execute(
                    "INSERT INTO message_fts(content, session_id, message_id)"
                    " VALUES(?,?,?)", (content, session_id, mid))
            self._conn.execute("UPDATE sessions SET updated_at=? WHERE id=?",
                               (_now(), session_id))
        return mid

    def history(self, session_id: str, limit: int | None = None) -> list[dict[str, Any]]:
        """Return OpenAI-format message history for a session."""
        q = ("SELECT role, content, tool_calls, tool_call_id, name FROM messages"
             " WHERE session_id=? ORDER BY id")
        args: tuple = (session_id,)
        if limit:
            q = ("SELECT * FROM (SELECT id, role, content, tool_calls, tool_call_id,"
                 " name FROM messages WHERE session_id=? ORDER BY id DESC LIMIT ?)"
                 " ORDER BY id")
            args = (session_id, limit)
        with self._lock:
            rows = self._conn.execute(q, args).fetchall()

        out: list[dict[str, Any]] = []
        for r in rows:
            msg: dict[str, Any] = {"role": r["role"], "content": r["content"] or ""}
            if r["tool_calls"]:
                try:
                    calls = json.loads(r["tool_calls"])
                except json.JSONDecodeError:
                    calls = []
                msg["tool_calls"] = [
                    {"id": c.get("id", ""), "type": "function",
                     "function": {"name": c.get("name", ""),
                                  "arguments": json.dumps(
                                      c.get("arguments", {}), ensure_ascii=False)}}
                    for c in calls
                ]
            if r["tool_call_id"]:
                msg["tool_call_id"] = r["tool_call_id"]
            if r["name"]:
                msg["name"] = r["name"]
            out.append(msg)
        return out

    def message_count(self, session_id: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM messages WHERE session_id=?",
                (session_id,)).fetchone()
        return int(row["n"]) if row else 0

    # -- search (FTS5 with LIKE fallback) -------------------------------
    def search(self, query: str, bot: str | None = None, limit: int = 20) -> list[dict]:
        with self._lock:
            if self._fts:
                try:
                    q = ("SELECT m.id, m.session_id, m.role, m.content, m.created_at"
                         " FROM message_fts f JOIN messages m ON m.id = f.message_id"
                         " WHERE message_fts MATCH ?")
                    args: list[Any] = [query]
                    if bot:
                        q += " AND m.session_id IN (SELECT id FROM sessions WHERE bot=?)"
                        args.append(bot)
                    q += " ORDER BY rank LIMIT ?"
                    args.append(limit)
                    rows = self._conn.execute(q, args).fetchall()
                    return [dict(r) for r in rows]
                except sqlite3.OperationalError:
                    pass  # fall through to LIKE
            like = f"%{query}%"
            q = "SELECT id, session_id, role, content, created_at FROM messages WHERE content LIKE ?"
            args2: list[Any] = [like]
            if bot:
                q += " AND session_id IN (SELECT id FROM sessions WHERE bot=?)"
                args2.append(bot)
            q += " ORDER BY id DESC LIMIT ?"
            args2.append(limit)
            rows = self._conn.execute(q, args2).fetchall()
        return [dict(r) for r in rows]

    # -- delegation tasks ------------------------------------------------
    def create_task(self, from_bot: str, to_bot: str, prompt: str,
                    context: dict | None = None, parent_id: str | None = None,
                    thread_id: str = "", hops: int = 1) -> str:
        tid = _id()
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO tasks(id, from_bot, to_bot, prompt, context, status,"
                " parent_id, thread_id, hops, created_at, updated_at)"
                " VALUES(?,?,?,?,?,'pending',?,?,?,?,?)",
                (tid, from_bot, to_bot, prompt,
                 json.dumps(context or {}, ensure_ascii=False), parent_id,
                 thread_id, hops, _now(), _now()))
        return tid

    def update_task(self, task_id: str, status: str, result: str | None = None) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE tasks SET status=?, result=COALESCE(?, result), updated_at=?"
                " WHERE id=?", (status, result, _now(), task_id))

    def get_task(self, task_id: str) -> dict | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM tasks WHERE id=?",
                                     (task_id,)).fetchone()
        if not row:
            return None
        d = dict(row)
        try:
            d["context"] = json.loads(d.get("context") or "{}")
        except json.JSONDecodeError:
            d["context"] = {}
        return d

    def list_tasks(self, status: str | None = None, limit: int = 50) -> list[dict]:
        q = "SELECT * FROM tasks"
        args: tuple = ()
        if status:
            q += " WHERE status=?"
            args = (status,)
        q += " ORDER BY created_at DESC LIMIT ?"
        with self._lock:
            rows = self._conn.execute(q, (*args, limit)).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            try:
                d["context"] = json.loads(d.get("context") or "{}")
            except json.JSONDecodeError:
                d["context"] = {}
            out.append(d)
        return out

    # -- cron ------------------------------------------------------------
    def add_job(self, bot: str, schedule: str, prompt: str,
                deliver_to: str = "", next_run: str | None = None,
                model: str = "") -> str:
        jid = _id()
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO cron_jobs(id, bot, schedule, prompt, deliver_to,"
                " next_run, created_at, model) VALUES(?,?,?,?,?,?,?,?)",
                (jid, bot, schedule, prompt, deliver_to, next_run, _now(),
                 model or ""))
        return jid

    def list_jobs(self, enabled_only: bool = False) -> list[dict]:
        q = "SELECT * FROM cron_jobs"
        if enabled_only:
            q += " WHERE enabled=1"
        q += " ORDER BY created_at"
        with self._lock:
            rows = self._conn.execute(q).fetchall()
        return [dict(r) for r in rows]

    def due_jobs(self, now_iso: str) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM cron_jobs WHERE enabled=1 AND next_run IS NOT NULL"
                " AND next_run<=?", (now_iso,)).fetchall()
        return [dict(r) for r in rows]

    def mark_job(self, job_id: str, next_run: str | None, last_run: str | None = None) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE cron_jobs SET next_run=?, last_run=COALESCE(?, last_run)"
                " WHERE id=?", (next_run, last_run, job_id))

    def set_job_model(self, job_id: str, model: str) -> None:
        """Bind a specific model to a cron job (empty = auto by size)."""
        with self._lock, self._conn:
            self._conn.execute("UPDATE cron_jobs SET model=? WHERE id=?",
                               (model or "", job_id))

    def mark_job_result(self, job_id: str, status: str,
                        result: str = "") -> None:
        """Record the outcome of a cron run (ok / failed) + counters."""
        ok = 1 if status == "ok" else 0
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE cron_jobs SET last_status=?, last_result=?,"
                " runs=runs+1, failures=failures+? WHERE id=?",
                (status, (result or "")[:4000], 0 if ok else 1, job_id))

    def delete_job(self, job_id: str) -> None:
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM cron_jobs WHERE id=?", (job_id,))

    # -- bus log ---------------------------------------------------------
    def log_bus(self, sender: str, target: str, kind: str, text: str,
                thread_id: str = "") -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO bus_log(sender, target, kind, thread_id, text, created_at)"
                " VALUES(?,?,?,?,?,?)", (sender, target, kind, thread_id, text, _now()))

    def bus_log(self, limit: int = 50) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM bus_log ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in reversed(rows)]

    # ------------------------------------------------------------------
    def close(self) -> None:
        with self._lock:
            self._conn.close()
