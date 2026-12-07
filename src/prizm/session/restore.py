"""从持久化会话记录重建 connector 与 Orchestrator 快照。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from prizm.datasource.base import BaseConnector
from prizm.datasource.csv_connector import CsvConnector
from prizm.datasource.excel_connector import ExcelConnector
from prizm.datasource.sqlite_connector import SqliteConnector
from prizm.session.store import SessionRecord


@dataclass(frozen=True, slots=True)
class ConnectorSelection:
    connector: BaseConnector
    source_label: str
    kind: str
    sheet_name: str | None = None
    table_name: str | None = None


def connector_from_record(record: SessionRecord) -> ConnectorSelection:
    """按会话记录的数据类型与表选择重建 connector。"""
    path = record.dataset_path
    name = record.dataset_name
    if record.dataset_kind == "csv":
        return ConnectorSelection(
            connector=CsvConnector(path, view_name=name),
            source_label=record.source_label,
            kind="csv",
        )
    if record.dataset_kind == "xlsx":
        return ConnectorSelection(
            connector=ExcelConnector(
                path,
                view_name=name,
                sheet_name=record.sheet_name,
            ),
            source_label=record.source_label,
            kind="xlsx",
            sheet_name=record.sheet_name,
        )
    if record.dataset_kind == "sqlite":
        table = record.table_name
        if not table:
            raise ValueError("SQLite 会话缺少数据表名")
        return ConnectorSelection(
            connector=SqliteConnector(path, view_name=table, table=table),
            source_label=record.source_label,
            kind="sqlite",
            table_name=table,
        )
    raise ValueError(f"不支持的会话数据类型: {record.dataset_kind}")


def snapshot_from_record(record: SessionRecord) -> dict[str, Any]:
    """把持久化记录转换成 Orchestrator.restore 接受的快照。"""
    return {
        "session_id": record.id,
        "instance_id": record.instance_id or record.id,
        "turn_seq": record.turn_seq,
        "thread_id": record.checkpoint_thread_id,
        "memory": record.memory,
        "policies": record.policies,
        "policy_questions": record.policy_questions,
        "last_question": record.last_question,
        "pending": record.pending,
    }


__all__ = ["ConnectorSelection", "connector_from_record", "snapshot_from_record"]
