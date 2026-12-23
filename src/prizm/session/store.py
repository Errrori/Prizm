"""会话持久化：SQLite 保存数据集信息、多轮状态与历史消息。

只保存摘要与问答文本，不保存全量 DataFrame，也不保存密钥。
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# DEBT-034: 会话库明文存储问题/SQL/结果预览, 未加密。
_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    dataset_path TEXT NOT NULL,
    dataset_name TEXT NOT NULL,
    dataset_kind TEXT NOT NULL,
    source_label TEXT NOT NULL,
    owner_id TEXT NOT NULL DEFAULT '',
    sheet_name TEXT,
    table_name TEXT,
    doc_path TEXT,
    doc_name TEXT,
    turn_count INTEGER NOT NULL DEFAULT 0,
    memory_json TEXT NOT NULL DEFAULT '[]',
    policies_json TEXT NOT NULL DEFAULT '{}',
    policy_questions_json TEXT NOT NULL DEFAULT '{}',
    last_question TEXT NOT NULL DEFAULT '',
    pending_json TEXT,
    checkpoint_thread_id TEXT,
    instance_id TEXT,
    turn_seq INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    role TEXT NOT NULL,
    kind TEXT NOT NULL,
    content TEXT NOT NULL,
    created_at REAL NOT NULL,
    FOREIGN KEY (session_id) REFERENCES sessions(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_sessions_updated ON sessions(updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_messages_session ON messages(session_id, seq);
"""


def checkpoint_session_id(owner_id: str | None, session_id: str) -> str:
    """checkpoint thread 的会话作用域：有 owner 时带 owner 前缀，避免跨用户碰撞。"""
    owner = (owner_id or "").strip()
    session = session_id.strip()
    return f"{owner}:{session}" if owner else session


@dataclass(slots=True)
class SessionRecord:
    """可恢复会话的元数据与多轮状态。"""

    id: str
    dataset_path: str
    dataset_name: str
    dataset_kind: str
    source_label: str
    owner_id: str = ''
    created_at: float = 0.0
    updated_at: float = 0.0
    sheet_name: str | None = None
    table_name: str | None = None
    doc_path: str | None = None
    doc_name: str | None = None
    turn_count: int = 0
    memory: list[dict[str, Any]] = field(default_factory=list)
    policies: dict[str, str] = field(default_factory=dict)
    policy_questions: dict[str, str] = field(default_factory=dict)
    last_question: str = ''
    pending: dict[str, Any] | None = None
    checkpoint_thread_id: str | None = None
    instance_id: str | None = None
    turn_seq: int = 0


@dataclass(frozen=True, slots=True)
class SessionMessage:
    """按顺序回放的历史消息。"""

    id: int
    session_id: str
    seq: int
    role: str
    kind: str
    content: str
    created_at: float


def _dump_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def _load_json(raw: str | None, fallback: Any) -> Any:
    if not raw:
        return fallback
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return fallback


class SessionStore:
    """会话与消息的 SQLite 仓库；线程安全，供 app 与后台编排共用。"""

    def __init__(
        self,
        path: str | Path,
        *,
        now: Callable[[], float] | None = None,
    ) -> None:
        self._path = Path(path)
        self._now = now or time.time
        self._lock = threading.RLock()
        if str(self._path) != ":memory:":
            self._path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(
            self._path,
            timeout=30,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA foreign_keys = ON")
            self._conn.executescript(_SCHEMA)
            self._migrate()
            self._conn.commit()

    def _migrate(self) -> None:
        columns = {
            str(row["name"])
            for row in self._conn.execute("PRAGMA table_info(sessions)").fetchall()
        }
        if "owner_id" not in columns:
            self._conn.execute(
                "ALTER TABLE sessions ADD COLUMN owner_id TEXT NOT NULL DEFAULT ''"
            )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_sessions_owner_updated "
            "ON sessions(owner_id, updated_at DESC)"
        )

    @property
    def path(self) -> Path:
        return self._path

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> SessionStore:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def create_session(self, record: SessionRecord) -> SessionRecord:
        timestamp = self._now()
        created_at = record.created_at or timestamp
        updated_at = record.updated_at or timestamp
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO sessions (
                    id, created_at, updated_at, dataset_path, dataset_name,
                    dataset_kind, source_label, owner_id, sheet_name, table_name,
                    doc_path, doc_name, turn_count, memory_json, policies_json,
                    policy_questions_json, last_question, pending_json,
                    checkpoint_thread_id, instance_id, turn_seq
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.id,
                    created_at,
                    updated_at,
                    record.dataset_path,
                    record.dataset_name,
                    record.dataset_kind,
                    record.source_label,
                    record.owner_id,
                    record.sheet_name,
                    record.table_name,
                    record.doc_path,
                    record.doc_name,
                    record.turn_count,
                    _dump_json(record.memory),
                    _dump_json(record.policies),
                    _dump_json(record.policy_questions),
                    record.last_question,
                    _dump_json(record.pending) if record.pending is not None else None,
                    record.checkpoint_thread_id,
                    record.instance_id,
                    record.turn_seq,
                ),
            )
            self._conn.commit()
        record.created_at = created_at
        record.updated_at = updated_at
        return record

    def get_session(
        self,
        session_id: str,
        *,
        owner_id: str | None = None,
    ) -> SessionRecord | None:
        with self._lock:
            if owner_id is None:
                row = self._conn.execute(
                    "SELECT * FROM sessions WHERE id = ?",
                    (session_id,),
                ).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT * FROM sessions WHERE id = ? AND owner_id = ?",
                    (session_id, owner_id),
                ).fetchone()
        if row is None:
            return None
        return _row_to_session(row)

    def list_recent(
        self,
        *,
        limit: int = 5,
        ttl_days: int = 15,
        owner_id: str | None = None,
    ) -> tuple[SessionRecord, ...]:
        if limit < 1:
            raise ValueError("limit 必须是 >= 1 的整数")
        if ttl_days < 0:
            raise ValueError("ttl_days 必须是非负整数")
        cutoff = self._now() - ttl_days * 86400
        with self._lock:
            if owner_id is None:
                rows = self._conn.execute(
                    "SELECT * FROM sessions WHERE updated_at >= ? "
                    "ORDER BY updated_at DESC LIMIT ?",
                    (cutoff, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM sessions WHERE updated_at >= ? AND owner_id = ? "
                    "ORDER BY updated_at DESC LIMIT ?",
                    (cutoff, owner_id, limit),
                ).fetchall()
        return tuple(_row_to_session(row) for row in rows)

    def save_state(
        self,
        session_id: str,
        *,
        turn_count: int,
        memory: Sequence[Mapping[str, Any]],
        policies: Mapping[str, str],
        policy_questions: Mapping[str, str],
        last_question: str,
        pending: Mapping[str, Any] | None,
        checkpoint_thread_id: str | None,
        instance_id: str | None,
        turn_seq: int,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                UPDATE sessions SET
                    updated_at = ?,
                    turn_count = ?,
                    memory_json = ?,
                    policies_json = ?,
                    policy_questions_json = ?,
                    last_question = ?,
                    pending_json = ?,
                    checkpoint_thread_id = ?,
                    instance_id = ?,
                    turn_seq = ?
                WHERE id = ?
                """,
                (
                    self._now(),
                    turn_count,
                    _dump_json(list(memory)),
                    _dump_json(dict(policies)),
                    _dump_json(dict(policy_questions)),
                    last_question,
                    _dump_json(dict(pending)) if pending is not None else None,
                    checkpoint_thread_id,
                    instance_id,
                    turn_seq,
                    session_id,
                ),
            )
            self._conn.commit()

    def append_message(
        self,
        session_id: str,
        *,
        role: str,
        kind: str,
        content: str,
    ) -> SessionMessage:
        if not role.strip():
            raise ValueError("role 不能为空")
        if not kind.strip():
            raise ValueError("kind 不能为空")
        timestamp = self._now()
        with self._lock:
            row = self._conn.execute(
                "SELECT COALESCE(MAX(seq), 0) + 1 FROM messages WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            seq = int(row[0])
            cursor = self._conn.execute(
                """
                INSERT INTO messages (session_id, seq, role, kind, content, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (session_id, seq, role, kind, content, timestamp),
            )
            self._conn.execute(
                "UPDATE sessions SET updated_at = ? WHERE id = ?",
                (timestamp, session_id),
            )
            self._conn.commit()
            message_id = int(cursor.lastrowid or 0)
        return SessionMessage(
            id=message_id,
            session_id=session_id,
            seq=seq,
            role=role,
            kind=kind,
            content=content,
            created_at=timestamp,
        )

    def load_messages(self, session_id: str) -> tuple[SessionMessage, ...]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM messages WHERE session_id = ? ORDER BY seq ASC",
                (session_id,),
            ).fetchall()
        return tuple(_row_to_message(row) for row in rows)

    def touch(self, session_id: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE sessions SET updated_at = ? WHERE id = ?",
                (self._now(), session_id),
            )
            self._conn.commit()

    def delete_session(
        self,
        session_id: str,
        *,
        owner_id: str | None = None,
    ) -> bool:
        with self._lock:
            if owner_id is None:
                cursor = self._conn.execute(
                    "DELETE FROM sessions WHERE id = ?",
                    (session_id,),
                )
            else:
                cursor = self._conn.execute(
                    "DELETE FROM sessions WHERE id = ? AND owner_id = ?",
                    (session_id, owner_id),
                )
            self._conn.commit()
            return cursor.rowcount > 0

    def prune(self, *, ttl_days: int = 15) -> int:
        return len(self.prune_expired(ttl_days=ttl_days))

    def prune_expired(self, *, ttl_days: int = 15) -> tuple[SessionRecord, ...]:
        """删除过期会话并返回被删记录明细（供清理上传文件与 checkpoint）。"""
        if ttl_days < 0:
            raise ValueError("ttl_days 必须是非负整数")
        cutoff = self._now() - ttl_days * 86400
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM sessions WHERE updated_at < ?",
                (cutoff,),
            ).fetchall()
            expired = tuple(_row_to_session(row) for row in rows)
            if expired:
                self._conn.execute(
                    "DELETE FROM sessions WHERE updated_at < ?",
                    (cutoff,),
                )
                self._conn.commit()
        return expired

    def referenced_paths(self) -> tuple[str, ...]:
        """存活会话引用的数据集与说明文档路径（去重）。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT dataset_path, doc_path FROM sessions"
            ).fetchall()
        paths: set[str] = set()
        for row in rows:
            for value in (row["dataset_path"], row["doc_path"]):
                if value:
                    paths.add(str(value))
        return tuple(paths)


def _row_to_session(row: sqlite3.Row) -> SessionRecord:
    pending = _load_json(row["pending_json"], None)
    return SessionRecord(
        id=str(row["id"]),
        dataset_path=str(row["dataset_path"]),
        dataset_name=str(row["dataset_name"]),
        dataset_kind=str(row["dataset_kind"]),
        source_label=str(row["source_label"]),
        owner_id=str(row["owner_id"]) if row["owner_id"] is not None else "",
        created_at=float(row["created_at"]),
        updated_at=float(row["updated_at"]),
        sheet_name=_optional_str(row["sheet_name"]),
        table_name=_optional_str(row["table_name"]),
        doc_path=_optional_str(row["doc_path"]),
        doc_name=_optional_str(row["doc_name"]),
        turn_count=int(row["turn_count"]),
        memory=list(_load_json(row["memory_json"], [])),
        policies=dict(_load_json(row["policies_json"], {})),
        policy_questions=dict(_load_json(row["policy_questions_json"], {})),
        last_question=str(row["last_question"]),
        pending=pending if isinstance(pending, dict) else None,
        checkpoint_thread_id=_optional_str(row["checkpoint_thread_id"]),
        instance_id=_optional_str(row["instance_id"]),
        turn_seq=int(row["turn_seq"]),
    )


def _row_to_message(row: sqlite3.Row) -> SessionMessage:
    return SessionMessage(
        id=int(row["id"]),
        session_id=str(row["session_id"]),
        seq=int(row["seq"]),
        role=str(row["role"]),
        kind=str(row["kind"]),
        content=str(row["content"]),
        created_at=float(row["created_at"]),
    )


def _optional_str(value: Any) -> str | None:
    return None if value is None else str(value)


__all__ = [
    "SessionMessage",
    "SessionRecord",
    "SessionStore",
    "checkpoint_session_id",
]
