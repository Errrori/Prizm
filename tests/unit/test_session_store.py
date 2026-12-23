"""会话持久化与跨重启恢复单测。"""

from __future__ import annotations

import json
from pathlib import Path

import pandas as pd

from prizm.agent.clarify import ClarificationOption, ClarificationRequest, ClarifyGate
from prizm.agent.graph import build_sqlite_checkpointer
from prizm.agent.memory import ConversationMemory, Turn
from prizm.agent.orchestrator import Answer, Clarification, Orchestrator
from prizm.agent.planner import Planner
from prizm.datasource.csv_connector import CsvConnector
from prizm.engine.duckdb_engine import DuckDBEngine
from prizm.llm.adapter import MockLLM
from prizm.session.store import SessionRecord, SessionStore


class _Clock:
    def __init__(self, current: float = 1_000_000.0) -> None:
        self.current = current

    def __call__(self) -> float:
        return self.current

    def advance(self, seconds: float) -> None:
        self.current += seconds


def _record(session_id: str, **overrides: object) -> SessionRecord:
    data = {
        "id": session_id,
        "dataset_path": "orders.csv",
        "dataset_name": "orders.csv",
        "dataset_kind": "csv",
        "source_label": "orders.csv",
    }
    data.update(overrides)
    return SessionRecord(**data)  # type: ignore[arg-type]


def test_store_round_trips_state_and_messages(tmp_path: Path) -> None:
    clock = _Clock()
    store = SessionStore(tmp_path / "sessions.sqlite3", now=clock)
    try:
        store.create_session(_record("s1"))
        store.save_state(
            "s1",
            turn_count=2,
            memory=[{"question": "q", "sql": "SELECT 1"}],
            policies={"missing_values": "drop_missing"},
            policy_questions={"q": "trend"},
            last_question="q",
            pending={"request": {"code": "x"}},
            checkpoint_thread_id="s1:2",
            instance_id="s1",
            turn_seq=2,
        )
        store.append_message("s1", role="user", kind="text", content="问题")
        store.append_message("s1", role="assistant", kind="answer", content="答案")

        record = store.get_session("s1")
        messages = store.load_messages("s1")
    finally:
        store.close()

    assert record is not None
    assert record.turn_count == 2
    assert record.memory[0]["sql"] == "SELECT 1"
    assert record.policies == {"missing_values": "drop_missing"}
    assert record.policy_questions == {"q": "trend"}
    assert record.last_question == "q"
    assert record.pending == {"request": {"code": "x"}}
    assert record.checkpoint_thread_id == "s1:2"
    assert record.turn_seq == 2
    assert [message.content for message in messages] == ["问题", "答案"]
    assert [message.seq for message in messages] == [1, 2]


def test_store_lists_recent_and_prunes_expired(tmp_path: Path) -> None:
    clock = _Clock()
    store = SessionStore(tmp_path / "sessions.sqlite3", now=clock)
    try:
        store.create_session(_record("old"))
        clock.advance(86400 * 20)
        store.create_session(_record("new"))
        store.touch("new")

        recent = store.list_recent(limit=5, ttl_days=15)
        removed = store.prune(ttl_days=15)
        remaining = store.get_session("old")
    finally:
        store.close()

    assert [record.id for record in recent] == ["new"]
    assert removed == 1
    assert remaining is None


def test_prune_expired_returns_records_and_referenced_paths(tmp_path: Path) -> None:
    clock = _Clock()
    store = SessionStore(tmp_path / "sessions.sqlite3", now=clock)
    try:
        store.create_session(
            _record("old", dataset_path="/tmp/files/old.csv", doc_path="/tmp/files/old.md")
        )
        store.append_message("old", role="user", kind="text", content="历史消息")
        clock.advance(86400 * 20)
        store.create_session(
            _record("new", dataset_path="/tmp/files/new.csv", doc_path="/tmp/files/new.md")
        )
        store.touch("new")

        referenced = store.referenced_paths()
        expired = store.prune_expired(ttl_days=15)
        messages = store.load_messages("old")
        remaining = store.get_session("new")
    finally:
        store.close()

    assert [record.id for record in expired] == ["old"]
    assert expired[0].dataset_path == "/tmp/files/old.csv"
    assert expired[0].doc_path == "/tmp/files/old.md"
    assert set(referenced) == {
        "/tmp/files/old.csv",
        "/tmp/files/old.md",
        "/tmp/files/new.csv",
        "/tmp/files/new.md",
    }
    assert messages == ()
    assert remaining is not None


def test_memory_snapshot_restore() -> None:
    memory = ConversationMemory()
    memory.add(
        Turn(
            question="q1",
            sql="SELECT 1",
            columns=("a",),
            row_count=1,
            preview=({"a": 1},),
            chart={"type": "bar"},
        )
    )

    restored = ConversationMemory()
    restored.restore(memory.snapshot())

    assert restored.turns == memory.turns


def test_clarify_gate_snapshot_restore() -> None:
    gate = ClarifyGate()
    gate.confirm("missing_values", "drop_missing")

    restored = ClarifyGate()
    restored.restore(
        {
            "confirmed": gate.confirmed,
            "questions": {"分析一下": "trend"},
            "last_question": "分析一下",
        }
    )

    assert restored.confirmed == {"missing_values": "drop_missing"}
    assert restored.confirmed_questions == {"分析一下": "trend"}
    assert restored.last_question == "分析一下"


def _write_dirty_orders(path: Path) -> None:
    pd.DataFrame(
        {
            "order_id": [1, 1, 2, 2, 3],
            "channel": ["线上", "线上", "线下", "线下", "线上"],
            "quantity": [1, None, 2, 2, 4],
            "sales": ["1,200", "800", "800", "800", "300"],
        }
    ).to_csv(path, index=False, encoding="utf-8")


def test_orchestrator_restores_pending_clarification_across_instances(
    tmp_path: Path,
) -> None:
    path = tmp_path / "orders.csv"
    _write_dirty_orders(path)
    checkpoint_path = tmp_path / "checkpoints.sqlite3"
    sql = "SELECT 1 AS ok"
    llm = MockLLM(json.dumps({"sql": sql, "chart": None}))

    with DuckDBEngine() as engine:
        orchestrator = Orchestrator(
            CsvConnector(path),
            engine,
            Planner(llm),
            session_id="session-1",
            checkpointer=build_sqlite_checkpointer(checkpoint_path),
        )
        first = orchestrator.ask("统计销售额")
        snapshot = orchestrator.snapshot()

    assert isinstance(first, Clarification)
    assert snapshot["pending"] is not None
    assert snapshot["thread_id"]

    with DuckDBEngine() as engine:
        restored = Orchestrator(
            CsvConnector(path),
            engine,
            Planner(llm),
            session_id="session-1",
            checkpointer=build_sqlite_checkpointer(checkpoint_path),
        )
        restored.restore(snapshot)
        pending = restored.pending_clarification
        assert pending is not None

        result: object = pending
        rounds = 0
        while isinstance(result, Clarification):
            rounds += 1
            result = restored.resolve(result.request.options[0].value)

    assert rounds >= 1
    assert isinstance(result, Answer)
    assert result.sql == sql
    assert restored.pending_clarification is None
    assert len(restored.history) == 1


def test_clarification_request_dict_round_trip() -> None:
    from prizm.agent.clarify import (
        clarification_request_from_dict,
        clarification_request_to_dict,
    )

    request = ClarificationRequest(
        code="missing_values",
        reason="缺失",
        question="怎么处理？",
        options=(ClarificationOption("drop_missing", "剔除", "删除"),),
        column="sales",
    )

    restored = clarification_request_from_dict(clarification_request_to_dict(request))

    assert restored == request


def test_app_helpers_rebuild_connector_and_snapshot(tmp_path: Path) -> None:
    from prizm.session.restore import connector_from_record, snapshot_from_record

    path = tmp_path / "orders.csv"
    _write_dirty_orders(path)
    record = _record(
        "s1",
        dataset_path=str(path),
        memory=[{"question": "q", "sql": "SELECT 1"}],
        policies={"missing_values": "drop_missing"},
        policy_questions={"q": "trend"},
        last_question="q",
        pending={"question": "q", "request": {"code": "missing_values"}},
        checkpoint_thread_id="s1:1",
        instance_id="s1",
        turn_seq=1,
    )

    selection = connector_from_record(record)
    snapshot = snapshot_from_record(record)

    assert selection.kind == "csv"
    assert selection.connector.view_name == "orders_csv"
    assert snapshot["memory"] == record.memory
    assert snapshot["pending"] == record.pending
    assert snapshot["thread_id"] == "s1:1"


def test_session_store_isolates_records_by_owner(tmp_path: Path) -> None:
    clock = _Clock()
    store = SessionStore(tmp_path / "sessions.sqlite3", now=clock)
    try:
        store.create_session(_record("a1", owner_id="alice"))
        store.create_session(_record("b1", owner_id="bob"))
        store.create_session(_record("legacy"))

        assert [r.id for r in store.list_recent(owner_id="alice")] == ["a1"]
        assert [r.id for r in store.list_recent(owner_id="bob")] == ["b1"]
        assert store.get_session("b1", owner_id="alice") is None
        assert store.get_session("b1", owner_id="bob") is not None
        assert store.delete_session("b1", owner_id="alice") is False
        assert store.get_session("b1", owner_id="bob") is not None
        assert store.delete_session("b1", owner_id="bob") is True
        assert store.get_session("b1", owner_id="bob") is None
        assert store.get_session("legacy", owner_id="") is not None
    finally:
        store.close()


def test_session_store_migrates_owner_id_column(tmp_path: Path) -> None:
    import sqlite3

    path = tmp_path / "old.sqlite3"
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE sessions (
            id TEXT PRIMARY KEY,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            dataset_path TEXT NOT NULL,
            dataset_name TEXT NOT NULL,
            dataset_kind TEXT NOT NULL,
            source_label TEXT NOT NULL,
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
        """
    )
    conn.execute(
        "INSERT INTO sessions (id, created_at, updated_at, dataset_path, dataset_name, "
        "dataset_kind, source_label) VALUES ('old', 1, 1, 'a.csv', 'a.csv', 'csv', 'a.csv')"
    )
    conn.commit()
    conn.close()

    store = SessionStore(path)
    try:
        record = store.get_session("old", owner_id="")
        assert record is not None
        assert record.owner_id == ""
        store.create_session(_record("new", owner_id="alice"))
        assert [r.id for r in store.list_recent(owner_id="alice")] == ["new"]
    finally:
        store.close()


def test_restore_rejects_session_of_other_owner() -> None:
    import pytest

    from prizm.session.restore import (
        SessionOwnershipError,
        connector_from_record,
        snapshot_from_record,
    )

    record = _record("s1", owner_id="bob")
    with pytest.raises(SessionOwnershipError):
        connector_from_record(record, owner_id="alice")
    with pytest.raises(SessionOwnershipError):
        snapshot_from_record(record, owner_id="alice")
    snapshot = snapshot_from_record(record, owner_id="bob")
    assert snapshot["session_id"] == "bob:s1"
