"""过期会话清理单测：会话、上传文件与 checkpoint。"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from prizm.session.cleanup import cleanup_expired, default_upload_roots
from prizm.session.store import SessionRecord, SessionStore


class _Clock:
    def __init__(self, current: float = 1_000_000.0) -> None:
        self.current = current

    def __call__(self) -> float:
        return self.current

    def advance(self, seconds: float) -> None:
        self.current += seconds


def _record(session_id: str, dataset_path: str, **overrides: object) -> SessionRecord:
    data = {
        "id": session_id,
        "dataset_path": dataset_path,
        "dataset_name": Path(dataset_path).name,
        "dataset_kind": "csv",
        "source_label": Path(dataset_path).name,
    }
    data.update(overrides)
    return SessionRecord(**data)  # type: ignore[arg-type]


def _checkpoint_db(path: Path, thread_ids: list[str]) -> Path:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE checkpoints (
            thread_id TEXT NOT NULL,
            checkpoint_ns TEXT NOT NULL DEFAULT '',
            checkpoint_id TEXT NOT NULL,
            PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id)
        );
        CREATE TABLE writes (
            thread_id TEXT NOT NULL,
            checkpoint_ns TEXT NOT NULL DEFAULT '',
            checkpoint_id TEXT NOT NULL,
            task_id TEXT NOT NULL,
            idx INTEGER NOT NULL,
            PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id, task_id, idx)
        );
        """
    )
    for thread_id in thread_ids:
        conn.execute(
            "INSERT INTO checkpoints (thread_id, checkpoint_id) VALUES (?, ?)",
            (thread_id, f"cp-{thread_id}"),
        )
        conn.execute(
            "INSERT INTO writes (thread_id, checkpoint_id, task_id, idx) VALUES (?, ?, ?, ?)",
            (thread_id, f"cp-{thread_id}", "task", 0),
        )
    conn.commit()
    conn.close()
    return path


def _thread_ids(path: Path, table: str) -> set[str]:
    conn = sqlite3.connect(path)
    try:
        rows = conn.execute(f"SELECT DISTINCT thread_id FROM {table}").fetchall()
    finally:
        conn.close()
    return {str(row[0]) for row in rows}


def test_cleanup_expired_removes_files_only_inside_upload_root(
    tmp_path: Path,
) -> None:
    upload_root = tmp_path / "data" / ".files"
    upload_root.mkdir(parents=True)
    expired_file = upload_root / "old.csv"
    expired_doc = upload_root / "old.md"
    active_file = upload_root / "active.csv"
    shared_file = upload_root / "shared.csv"
    outside_file = tmp_path / "outside.csv"
    for path in (expired_file, expired_doc, active_file, shared_file, outside_file):
        path.write_text("x", encoding="utf-8")

    clock = _Clock()
    store = SessionStore(tmp_path / "sessions.sqlite3", now=clock)
    try:
        store.create_session(
            _record(
                "old",
                str(expired_file),
                doc_path=str(expired_doc),
            )
        )
        store.create_session(
            _record(
                "old-outside",
                str(outside_file),
            )
        )
        clock.advance(86400 * 20)
        store.create_session(_record("active", str(active_file)))
        store.create_session(_record("active-shared", str(shared_file)))
        store.touch("active")
        store.touch("active-shared")

        result = cleanup_expired(
            store=store,
            ttl_days=15,
            upload_roots=(upload_root,),
        )
        remaining_old = store.get_session("old")
        remaining_outside = store.get_session("old-outside")
        remaining_active = store.get_session("active")
    finally:
        store.close()

    assert result.deleted_sessions == ("old", "old-outside")
    assert set(result.deleted_files) == {str(expired_file), str(expired_doc)}
    assert remaining_old is None
    assert remaining_outside is None
    assert remaining_active is not None
    assert not expired_file.exists()
    assert not expired_doc.exists()
    assert active_file.exists()
    assert shared_file.exists()
    assert outside_file.exists()


def test_cleanup_expired_keeps_file_referenced_by_surviving_session(
    tmp_path: Path,
) -> None:
    upload_root = tmp_path / ".files"
    upload_root.mkdir()
    shared = upload_root / "shared.csv"
    shared.write_text("x", encoding="utf-8")

    clock = _Clock()
    store = SessionStore(tmp_path / "sessions.sqlite3", now=clock)
    try:
        store.create_session(_record("old", str(shared)))
        clock.advance(86400 * 20)
        store.create_session(_record("active", str(shared)))

        result = cleanup_expired(store=store, ttl_days=15, upload_roots=(upload_root,))
        remaining_active = store.get_session("active")
    finally:
        store.close()

    assert result.deleted_sessions == ("old",)
    assert result.deleted_files == ()
    assert shared.exists()
    assert remaining_active is not None


def test_cleanup_expired_deletes_matching_checkpoints_without_prefix_collision(
    tmp_path: Path,
) -> None:
    upload_root = tmp_path / ".files"
    upload_root.mkdir()
    expired_file = upload_root / "old.csv"
    active_file = upload_root / "active.csv"
    expired_file.write_text("x", encoding="utf-8")
    active_file.write_text("x", encoding="utf-8")
    checkpoint_db = _checkpoint_db(
        tmp_path / "checkpoints.sqlite3",
        ["s1:0", "s1:1", "s10:0", "s2:0"],
    )

    clock = _Clock()
    store = SessionStore(tmp_path / "sessions.sqlite3", now=clock)
    try:
        store.create_session(_record("s1", str(expired_file)))
        clock.advance(86400 * 20)
        store.create_session(_record("s10", str(active_file)))
        store.create_session(_record("s2", str(active_file)))
        store.touch("s10")
        store.touch("s2")

        result = cleanup_expired(
            store=store,
            ttl_days=15,
            upload_roots=(upload_root,),
            checkpoint_db_path=checkpoint_db,
        )
        checkpoint_threads = _thread_ids(checkpoint_db, "checkpoints")
        write_threads = _thread_ids(checkpoint_db, "writes")
    finally:
        store.close()

    assert result.deleted_sessions == ("s1",)
    assert result.deleted_checkpoints == 4
    assert checkpoint_threads == {"s10:0", "s2:0"}
    assert write_threads == {"s10:0", "s2:0"}


def test_cleanup_expired_is_noop_without_expired_sessions(tmp_path: Path) -> None:
    checkpoint_db = _checkpoint_db(tmp_path / "checkpoints.sqlite3", ["s1:0"])
    store = SessionStore(tmp_path / "sessions.sqlite3", now=_Clock())
    try:
        store.create_session(_record("s1", str(tmp_path / "a.csv")))

        result = cleanup_expired(
            store=store,
            ttl_days=15,
            upload_roots=(tmp_path / ".files",),
            checkpoint_db_path=checkpoint_db,
        )
        threads = _thread_ids(checkpoint_db, "checkpoints")
    finally:
        store.close()

    assert result.deleted_sessions == ()
    assert result.deleted_files == ()
    assert result.deleted_checkpoints == 0
    assert threads == {"s1:0"}


def test_default_upload_roots_uses_chainlit_app_root(
    monkeypatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("CHAINLIT_APP_ROOT", str(tmp_path / "root"))

    assert default_upload_roots() == (tmp_path / "root" / ".files",)

def test_cleanup_deletes_only_expired_owner_scoped_checkpoints(tmp_path: Path) -> None:
    upload_root = tmp_path / ".files"
    upload_root.mkdir()
    expired_file = upload_root / "old.csv"
    active_file = upload_root / "active.csv"
    expired_file.write_text("x", encoding="utf-8")
    active_file.write_text("x", encoding="utf-8")
    checkpoint_db = _checkpoint_db(
        tmp_path / "checkpoints.sqlite3",
        ["alice:s1:0", "alice:s10:0", "bob:s2:0"],
    )
    clock = _Clock()
    store = SessionStore(tmp_path / "sessions.sqlite3", now=clock)
    try:
        store.create_session(_record("s1", str(expired_file), owner_id="alice"))
        clock.advance(86400 * 20)
        store.create_session(_record("s2", str(active_file), owner_id="bob"))
        store.create_session(_record("s10", str(active_file), owner_id="alice"))
        store.touch("s2")
        store.touch("s10")
        result = cleanup_expired(
            store=store,
            ttl_days=15,
            upload_roots=(upload_root,),
            checkpoint_db_path=checkpoint_db,
        )
        threads = _thread_ids(checkpoint_db, "checkpoints")
    finally:
        store.close()

    assert result.deleted_sessions == ("s1",)
    assert "alice:s1:0" not in threads
    assert threads == {"alice:s10:0", "bob:s2:0"}
