#!/usr/bin/env python3
"""Read private WeChat messages from decrypted WCDB files."""

from __future__ import annotations

import hashlib
import re
import sqlite3
from pathlib import Path

try:
    import zstandard as zstd

    _zstd = zstd.ZstdDecompressor()
except ImportError:  # pragma: no cover
    _zstd = None


def decompress_content(content, ct) -> str:
    if content is None:
        return ""
    if ct == 4 and isinstance(content, bytes):
        if _zstd is None:
            return ""
        try:
            return _zstd.decompress(content).decode("utf-8", errors="replace")
        except Exception:
            return ""
    if isinstance(content, bytes):
        try:
            return content.decode("utf-8", errors="replace")
        except Exception:
            return ""
    return str(content)


def parse_dm_text(content: str, local_type: int) -> str:
    if not content:
        return ""
    text = content.strip()
    # Drop XML / media payloads (images, appmsg, etc.)
    if text.startswith("<msg") or text.startswith("<?xml") or "<msg>" in text[:120]:
        # group/openim style: "wxid:\n<xml...>"
        if ":\n" in text[:80]:
            _, maybe = text.split(":\n", 1)
            text = maybe.strip()
            if text.startswith("<msg") or text.startswith("<?xml") or "<msg>" in text[:80]:
                return ""
        else:
            return ""
    # Prefer plain text (local_type == 1). Allow other types only if still plain.
    if local_type not in (1, 0) and ("<" in text[:40] or text.startswith("{")):
        return ""
    # Strip rare "sender:\nbody" prefix in private/openim payloads
    m = re.match(r"^([A-Za-z0-9_\-@.]+):\n([\s\S]+)$", text)
    if m and not m.group(2).lstrip().startswith("<"):
        text = m.group(2).strip()
    return re.sub(r"\s+", " ", text).strip()


def open_ro(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)


def list_private_contacts(contact_db: Path, limit: int = 2000, q: str = "") -> list[dict]:
    if not contact_db.exists():
        return []
    con = open_ro(contact_db)
    try:
        sql = """
            SELECT username, nick_name, remark, alias, local_type
            FROM contact
            WHERE delete_flag = 0
              AND username NOT LIKE '%@chatroom'
              AND username NOT LIKE 'gh_%'
              AND username NOT LIKE '%@openim'
              AND username NOT IN ('weixin', 'fmessage', 'medianote', 'floatbottle', 'filehelper')
              AND local_type IN (1, 3)
        """
        params: list = []
        q = (q or "").strip()
        if q:
            sql += " AND (username LIKE ? OR nick_name LIKE ? OR remark LIKE ? OR alias LIKE ?)"
            like = f"%{q}%"
            params.extend([like, like, like, like])
        sql += " ORDER BY CASE WHEN remark != '' THEN remark ELSE nick_name END COLLATE NOCASE LIMIT ?"
        params.append(int(limit))
        rows = con.execute(sql, params).fetchall()
    finally:
        con.close()
    out = []
    for username, nick, remark, alias, local_type in rows:
        display = (remark or nick or alias or username or "").strip() or username
        out.append(
            {
                "username": username,
                "nick_name": nick or "",
                "remark": remark or "",
                "alias": alias or "",
                "local_type": local_type,
                "display_name": display,
            }
        )
    return out


def contact_display(contact_db: Path, username: str) -> str:
    if not contact_db.exists():
        return username
    con = open_ro(contact_db)
    try:
        row = con.execute(
            "SELECT remark, nick_name, alias FROM contact WHERE username = ? LIMIT 1",
            (username,),
        ).fetchone()
    finally:
        con.close()
    if not row:
        return username
    return (row[0] or row[1] or row[2] or username).strip() or username


def msg_table_name(username: str) -> str:
    return "Msg_" + hashlib.md5(username.encode("utf-8")).hexdigest()


def iter_message_dbs(decrypted_dir: Path) -> list[Path]:
    message_dir = decrypted_dir / "message"
    if not message_dir.exists():
        return []
    return sorted(message_dir.glob("message_*.db"))


def resolve_name2id(con: sqlite3.Connection) -> dict[str, int]:
    """Map username -> rowid used as real_sender_id."""
    mapping: dict[str, int] = {}
    try:
        exists = con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='Name2Id' LIMIT 1"
        ).fetchone()
        if not exists:
            return mapping
        cols = [r[1] for r in con.execute("PRAGMA table_info(Name2Id)").fetchall()]
    except sqlite3.Error:
        return mapping
    if not cols:
        return mapping
    # Schema variants: (user_name) with implicit rowid, or (user_name, rowid)
    name_col = "user_name" if "user_name" in cols else cols[0]
    try:
        rows = con.execute(f"SELECT rowid, {name_col} FROM Name2Id").fetchall()
    except sqlite3.Error:
        try:
            rows = con.execute(f"SELECT {name_col} FROM Name2Id").fetchall()
            rows = [(i + 1, r[0]) for i, r in enumerate(rows)]
        except sqlite3.Error:
            return mapping
    for rowid, name in rows:
        if name:
            mapping[str(name)] = int(rowid)
    return mapping


def find_table_for_user(con: sqlite3.Connection, username: str) -> str | None:
    table = msg_table_name(username)
    row = con.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name = ?",
        (table,),
    ).fetchone()
    return row[0] if row else None


def fetch_messages_for_user(
    decrypted_dir: Path,
    username: str,
    self_wxid: str,
    after_local_id: int = 0,
    limit: int = 50,
) -> list[dict]:
    """Return chronological private messages for one friend."""
    results: list[dict] = []
    for db_path in iter_message_dbs(decrypted_dir):
        try:
            con = open_ro(db_path)
        except sqlite3.Error:
            continue
        try:
            table = find_table_for_user(con, username)
            if not table:
                continue
            name_map = resolve_name2id(con)
            id_to_name = {v: k for k, v in name_map.items()}
            rows = con.execute(
                f"""
                SELECT local_id, local_type, create_time, real_sender_id,
                       message_content, WCDB_CT_message_content
                FROM {table}
                WHERE local_id > ?
                ORDER BY local_id ASC
                LIMIT ?
                """,
                (int(after_local_id), int(limit)),
            ).fetchall()
            for local_id, local_type, create_time, real_sender_id, content, ct in rows:
                raw = decompress_content(content, ct)
                text = parse_dm_text(raw, int(local_type or 0))
                sender = id_to_name.get(int(real_sender_id or 0), "")
                if sender == self_wxid:
                    is_self = True
                elif sender == username:
                    is_self = False
                elif self_wxid and sender.endswith("@openim"):
                    # enterprise / openim identities are never "self" for personal account
                    is_self = False
                elif not sender:
                    # Unknown sender id: assume inbound from the friend
                    sender = username
                    is_self = False
                else:
                    is_self = sender == self_wxid
                results.append(
                    {
                        "username": username,
                        "local_id": int(local_id),
                        "local_type": int(local_type or 0),
                        "create_time": int(create_time or 0),
                        "sender": sender,
                        "is_self": bool(is_self),
                        "text": text,
                        "db": db_path.name,
                    }
                )
        finally:
            con.close()
    results.sort(key=lambda m: (m["create_time"], m["local_id"]))
    return results[:limit]


def latest_local_id(decrypted_dir: Path, username: str) -> int:
    latest = 0
    for db_path in iter_message_dbs(decrypted_dir):
        try:
            con = open_ro(db_path)
        except sqlite3.Error:
            continue
        try:
            table = find_table_for_user(con, username)
            if not table:
                continue
            row = con.execute(f"SELECT MAX(local_id) FROM {table}").fetchone()
            if row and row[0]:
                latest = max(latest, int(row[0]))
        finally:
            con.close()
    return latest


def has_message_table(decrypted_dir: Path, username: str) -> bool:
    for db_path in iter_message_dbs(decrypted_dir):
        try:
            con = open_ro(db_path)
        except sqlite3.Error:
            continue
        try:
            if find_table_for_user(con, username):
                return True
        finally:
            con.close()
    return False
