#!/usr/bin/env python3
"""Object registry + per-object persona/tasks/chat logs (SQLite)."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from pathlib import Path


class Store:
    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init()

    def _connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(self.db_path, timeout=30, check_same_thread=False)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA busy_timeout=5000")
        return con

    def _init(self) -> None:
        with self._lock:
            con = self._connect()
            try:
                con.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS objects (
                        username TEXT PRIMARY KEY,
                        display_name TEXT NOT NULL DEFAULT '',
                        enabled INTEGER NOT NULL DEFAULT 0,
                        persona_name TEXT NOT NULL DEFAULT '',
                        persona_prompt TEXT NOT NULL DEFAULT '',
                        safety_policy TEXT NOT NULL DEFAULT '',
                        tasks_json TEXT NOT NULL DEFAULT '[]',
                        watermark_local_id INTEGER NOT NULL DEFAULT 0,
                        created_at REAL NOT NULL,
                        updated_at REAL NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS chat_logs (
                        id TEXT PRIMARY KEY,
                        username TEXT NOT NULL,
                        role TEXT NOT NULL,
                        text TEXT NOT NULL,
                        meta_json TEXT NOT NULL DEFAULT '{}',
                        created_at REAL NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_chat_logs_user_time
                        ON chat_logs(username, created_at DESC);
                    CREATE TABLE IF NOT EXISTS kv (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL
                    );
                    """
                )
                con.commit()
            finally:
                con.close()

    def list_objects(self) -> list[dict]:
        with self._lock:
            con = self._connect()
            try:
                rows = con.execute(
                    "SELECT * FROM objects ORDER BY enabled DESC, display_name COLLATE NOCASE"
                ).fetchall()
                return [self._object_row(r) for r in rows]
            finally:
                con.close()

    def get_object(self, username: str) -> dict | None:
        with self._lock:
            con = self._connect()
            try:
                row = con.execute(
                    "SELECT * FROM objects WHERE username = ?", (username,)
                ).fetchone()
                return self._object_row(row) if row else None
            finally:
                con.close()

    def upsert_object(self, payload: dict) -> dict:
        username = str(payload.get("username") or "").strip()
        if not username or "@chatroom" in username:
            raise ValueError("无效的私聊对象 username")
        now = time.time()
        with self._lock:
            con = self._connect()
            try:
                existing = con.execute(
                    "SELECT * FROM objects WHERE username = ?", (username,)
                ).fetchone()
                display_name = str(
                    payload.get("display_name")
                    or (existing["display_name"] if existing else "")
                    or username
                ).strip()
                enabled = int(bool(payload["enabled"])) if "enabled" in payload else (
                    int(existing["enabled"]) if existing else 0
                )
                persona_name = str(
                    payload.get("persona_name")
                    if "persona_name" in payload
                    else (existing["persona_name"] if existing else "")
                )
                persona_prompt = str(
                    payload.get("persona_prompt")
                    if "persona_prompt" in payload
                    else (existing["persona_prompt"] if existing else "")
                )
                safety_policy = str(
                    payload.get("safety_policy")
                    if "safety_policy" in payload
                    else (existing["safety_policy"] if existing else "")
                )
                if "tasks" in payload:
                    tasks_json = json.dumps(payload.get("tasks") or [], ensure_ascii=False)
                elif existing:
                    tasks_json = existing["tasks_json"]
                else:
                    tasks_json = "[]"
                watermark = (
                    int(payload["watermark_local_id"])
                    if "watermark_local_id" in payload
                    else (int(existing["watermark_local_id"]) if existing else 0)
                )
                if existing:
                    con.execute(
                        """
                        UPDATE objects SET display_name=?, enabled=?, persona_name=?,
                          persona_prompt=?, safety_policy=?, tasks_json=?,
                          watermark_local_id=?, updated_at=?
                        WHERE username=?
                        """,
                        (
                            display_name,
                            enabled,
                            persona_name,
                            persona_prompt,
                            safety_policy,
                            tasks_json,
                            watermark,
                            now,
                            username,
                        ),
                    )
                else:
                    con.execute(
                        """
                        INSERT INTO objects (
                          username, display_name, enabled, persona_name, persona_prompt,
                          safety_policy, tasks_json, watermark_local_id, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            username,
                            display_name,
                            enabled,
                            persona_name,
                            persona_prompt,
                            safety_policy,
                            tasks_json,
                            watermark,
                            now,
                            now,
                        ),
                    )
                con.commit()
            finally:
                con.close()
        return self.get_object(username)  # type: ignore

    def delete_object(self, username: str) -> bool:
        with self._lock:
            con = self._connect()
            try:
                cur = con.execute("DELETE FROM objects WHERE username = ?", (username,))
                con.execute("DELETE FROM chat_logs WHERE username = ?", (username,))
                con.commit()
                return cur.rowcount > 0
            finally:
                con.close()

    def set_watermark(self, username: str, local_id: int) -> None:
        with self._lock:
            con = self._connect()
            try:
                con.execute(
                    "UPDATE objects SET watermark_local_id = ?, updated_at = ? WHERE username = ?",
                    (int(local_id), time.time(), username),
                )
                con.commit()
            finally:
                con.close()

    def add_chat_log(
        self, username: str, role: str, text: str, meta: dict | None = None
    ) -> dict:
        item = {
            "id": str(uuid.uuid4()),
            "username": username,
            "role": role,
            "text": text,
            "meta": meta or {},
            "created_at": time.time(),
        }
        with self._lock:
            con = self._connect()
            try:
                con.execute(
                    """
                    INSERT INTO chat_logs (id, username, role, text, meta_json, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        item["id"],
                        username,
                        role,
                        text,
                        json.dumps(item["meta"], ensure_ascii=False),
                        item["created_at"],
                    ),
                )
                # keep last 500 per object
                con.execute(
                    """
                    DELETE FROM chat_logs WHERE username = ? AND id NOT IN (
                      SELECT id FROM chat_logs WHERE username = ?
                      ORDER BY created_at DESC LIMIT 500
                    )
                    """,
                    (username, username),
                )
                con.commit()
            finally:
                con.close()
        return item

    def list_chat_logs(self, username: str, limit: int = 100) -> list[dict]:
        with self._lock:
            con = self._connect()
            try:
                rows = con.execute(
                    """
                    SELECT * FROM chat_logs WHERE username = ?
                    ORDER BY created_at DESC LIMIT ?
                    """,
                    (username, int(limit)),
                ).fetchall()
                items = []
                for r in reversed(rows):
                    items.append(
                        {
                            "id": r["id"],
                            "username": r["username"],
                            "role": r["role"],
                            "text": r["text"],
                            "meta": json.loads(r["meta_json"] or "{}"),
                            "created_at": r["created_at"],
                        }
                    )
                return items
            finally:
                con.close()

    def get_kv(self, key: str, default=None):
        with self._lock:
            con = self._connect()
            try:
                row = con.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
                if not row:
                    return default
                return json.loads(row["value"])
            finally:
                con.close()

    def set_kv(self, key: str, value) -> None:
        with self._lock:
            con = self._connect()
            try:
                con.execute(
                    "INSERT INTO kv(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (key, json.dumps(value, ensure_ascii=False)),
                )
                con.commit()
            finally:
                con.close()

    @staticmethod
    def _object_row(row: sqlite3.Row) -> dict:
        return {
            "username": row["username"],
            "display_name": row["display_name"],
            "enabled": bool(row["enabled"]),
            "persona_name": row["persona_name"],
            "persona_prompt": row["persona_prompt"],
            "safety_policy": row["safety_policy"],
            "tasks": json.loads(row["tasks_json"] or "[]"),
            "watermark_local_id": int(row["watermark_local_id"] or 0),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }
