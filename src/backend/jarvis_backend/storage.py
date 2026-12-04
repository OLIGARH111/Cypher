"""SQLite storage for conversations, messages and the operations journal."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS conversations (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS messages (
    id TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    role TEXT NOT NULL CHECK (role IN ('user', 'assistant', 'system')),
    content TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'complete',
    provider TEXT,
    model TEXT,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_conversation ON messages(conversation_id, created_at);
CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at REAL NOT NULL,
    action TEXT NOT NULL,
    details TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""

SCHEMA_VERSION = "1"


def _title_from(text: str) -> str:
    line = " ".join(text.strip().split())
    return (line[:60] + "…") if len(line) > 60 else (line or "Новый разговор")


class Storage:
    def __init__(self, db_path: Path):
        self._path = db_path
        self._lock = threading.Lock()
        self._conn = self._connect()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(SCHEMA)
        conn.execute("INSERT OR IGNORE INTO meta(key, value) VALUES ('schema_version', ?)", (SCHEMA_VERSION,))
        conn.commit()
        return conn

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # Conversations -------------------------------------------------------------------

    def create_conversation(self, title: str | None = None) -> dict[str, Any]:
        now = time.time()
        conv = {"id": uuid.uuid4().hex, "title": title or "Новый разговор", "created_at": now, "updated_at": now}
        with self._lock:
            self._conn.execute(
                "INSERT INTO conversations(id, title, created_at, updated_at) VALUES (:id, :title, :created_at, :updated_at)",
                conv,
            )
            self._conn.commit()
        return conv

    def get_conversation(self, conversation_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM conversations WHERE id = ?", (conversation_id,)).fetchone()
        return dict(row) if row else None

    def list_conversations(self, limit: int = 200) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """SELECT c.*, (SELECT COUNT(*) FROM messages m WHERE m.conversation_id = c.id) AS message_count
                   FROM conversations c ORDER BY updated_at DESC LIMIT ?""",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    def rename_conversation(self, conversation_id: str, title: str) -> bool:
        title = title.strip()[:120] or "Новый разговор"
        with self._lock:
            cur = self._conn.execute("UPDATE conversations SET title = ? WHERE id = ?", (title, conversation_id))
            self._conn.commit()
            return cur.rowcount > 0

    def delete_conversation(self, conversation_id: str) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM conversations WHERE id = ?", (conversation_id,))
            self._conn.commit()
            return cur.rowcount > 0

    # Messages ------------------------------------------------------------------------

    def add_message(
        self,
        conversation_id: str,
        role: str,
        content: str,
        status: str = "complete",
        provider: str | None = None,
        model: str | None = None,
    ) -> dict[str, Any]:
        now = time.time()
        msg = {
            "id": uuid.uuid4().hex,
            "conversation_id": conversation_id,
            "role": role,
            "content": content,
            "status": status,
            "provider": provider,
            "model": model,
            "created_at": now,
        }
        with self._lock:
            self._conn.execute(
                """INSERT INTO messages(id, conversation_id, role, content, status, provider, model, created_at)
                   VALUES (:id, :conversation_id, :role, :content, :status, :provider, :model, :created_at)""",
                msg,
            )
            first_user = role == "user" and self._conn.execute(
                "SELECT COUNT(*) FROM messages WHERE conversation_id = ? AND role = 'user'", (conversation_id,)
            ).fetchone()[0] == 1
            if first_user:
                self._conn.execute(
                    "UPDATE conversations SET title = ?, updated_at = ? WHERE id = ? AND title = 'Новый разговор'",
                    (_title_from(content), now, conversation_id),
                )
            self._conn.execute("UPDATE conversations SET updated_at = ? WHERE id = ?", (now, conversation_id))
            self._conn.commit()
        return msg

    def list_messages(self, conversation_id: str, limit: int | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if limit is None:
                rows = self._conn.execute(
                    "SELECT * FROM messages WHERE conversation_id = ? ORDER BY created_at ASC, rowid ASC",
                    (conversation_id,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """SELECT * FROM (SELECT *, rowid AS rid FROM messages WHERE conversation_id = ?
                       ORDER BY created_at DESC, rowid DESC LIMIT ?) ORDER BY created_at ASC, rid ASC""",
                    (conversation_id, limit),
                ).fetchall()
        return [{k: r[k] for k in r.keys() if k != "rid"} for r in rows]

    def search_messages(self, query: str, limit: int = 50) -> list[dict[str, Any]]:
        pattern = f"%{query.strip()}%"
        with self._lock:
            rows = self._conn.execute(
                """SELECT m.*, c.title AS conversation_title FROM messages m JOIN conversations c ON c.id = m.conversation_id
                   WHERE m.content LIKE ? ORDER BY m.created_at DESC LIMIT ?""",
                (pattern, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    # Audit log -----------------------------------------------------------------------

    def log(self, action: str, **details: Any) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO audit_log(at, action, details) VALUES (?, ?, ?)",
                (time.time(), action, json.dumps(details, ensure_ascii=False)),
            )
            self._conn.commit()

    def list_log(self, limit: int = 200) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [{**dict(r), "details": json.loads(r["details"])} for r in rows]

    # Maintenance ---------------------------------------------------------------------

    def wipe(self) -> None:
        with self._lock:
            self._conn.executescript("DELETE FROM messages; DELETE FROM conversations; DELETE FROM audit_log;")
            self._conn.commit()
            self._conn.execute("VACUUM")
