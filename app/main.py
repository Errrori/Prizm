"""Chainlit 入口：上传 CSV/Excel/SQLite → 注册 DuckDB → 体检 → 澄清门禁 → 提问 → 展示结果。"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

import chainlit as cl
import duckdb
from app.streaming import run_streamed
from chainlit.auth.cookie import set_auth_cookie
from chainlit.auth.jwt import create_jwt
from chainlit.server import app as chainlit_app
from fastapi import Request, Response
from fastapi.responses import RedirectResponse

from prizm.agent.clarify import ClarifyGate, LLMAmbiguityJudge, LLMRelevanceJudge
from prizm.agent.composer import ConclusionComposer
from prizm.agent.graph import build_sqlite_checkpointer
from prizm.agent.orchestrator import (
    Answer,
    Clarification,
    Orchestrator,
    Refusal,
    format_result_table,
)
from prizm.agent.planner import Planner, build_mock_plan_response
from prizm.agent.refusal import LLMScopeJudge, RefusalGate
from prizm.agent.repair import RepairFailed
from prizm.agent.trace import Trace
from prizm.auth.mailer import DirectMailMailer, MailConfigError
from prizm.auth.routes import register_auth_routes
from prizm.auth.service import AuthService
from prizm.auth.store import AuthError, AuthStore, User
from prizm.config import Settings, get_settings
from prizm.datasource.base import BaseConnector
from prizm.datasource.csv_connector import CsvConnector
from prizm.datasource.excel_connector import ExcelConnector, list_excel_sheets
from prizm.datasource.sqlite_connector import SqliteConnector, list_sqlite_tables
from prizm.datasource.upload_path import namespaced_upload_path
from prizm.engine.duckdb_engine import DuckDBEngine, QueryTimeoutError
from prizm.llm.adapter import LLMError, build_llm
from prizm.profiling.profiler import format_profile_report
from prizm.rag.ingest import DictionaryEntry, build_data_dictionary, load_dictionary_file
from prizm.rag.retriever import DataDictionaryRetriever, DictionaryAnswer, DictionaryQA
from prizm.session.cleanup import cleanup_expired, default_upload_roots
from prizm.session.restore import (
    ConnectorSelection,
    connector_from_record,
    snapshot_from_record,
)
from prizm.session.store import SessionRecord, SessionStore, checkpoint_session_id
from prizm.utils.limits import (
    ConcurrencyLimiter,
    UploadTooLargeError,
    ensure_upload_size,
)
from prizm.utils.tokens import (
    CombinedUsageLedger,
    QuotaExceededError,
    SessionTurnCounter,
    SqliteUsageLedger,
    SqliteUserUsageLedger,
)

_RESTORE_LIMIT = 5
_NEW_SESSION = "__new_session__"
_BUSY_MESSAGE = "当前使用人数较多，请稍后再试。"
_SENSITIVE_DATA_NOTICE = "请勿上传包含敏感个人信息或商业机密的数据。"

_usage_ledger = SqliteUsageLedger(get_settings().usage_ledger_path)
_session_store: SessionStore | None = None
_auth_store: AuthStore | None = None
_auth_service: AuthService | None = None
_analysis_limiter: ConcurrencyLimiter | None = None


def _get_analysis_limiter(settings: Settings) -> ConcurrencyLimiter:
    global _analysis_limiter
    if _analysis_limiter is None:
        _analysis_limiter = ConcurrencyLimiter(settings.max_concurrent_analyses)
    return _analysis_limiter


def _get_session_store(settings: Settings) -> SessionStore:
    global _session_store
    if _session_store is None:
        _session_store = SessionStore(settings.session_db_path)
    return _session_store


def _get_auth_store(settings: Settings) -> AuthStore:
    global _auth_store
    if _auth_store is None:
        _auth_store = AuthStore(settings.auth_db_path)
    return _auth_store


def _get_auth_service(settings: Settings) -> AuthService:
    global _auth_service
    if _auth_service is None:
        store = _get_auth_store(settings)
        try:
            mailer = DirectMailMailer.from_settings(settings, quota_store=store)
        except MailConfigError:
            mailer = None
        _auth_service = AuthService(
            store,
            mailer=mailer,
            invite_required=settings.invite_required,
        )
    return _auth_service


def _to_cl_user(user: User) -> cl.User:
    return cl.User(
        identifier=user.id,
        display_name=user.email,
        metadata={"email": user.email, "owner_id": user.id},
    )


def _chainlit_login_response(request: Request, user: User) -> Response:
    token = create_jwt(_to_cl_user(user))
    response = RedirectResponse("/", status_code=303)
    set_auth_cookie(request, response, token)
    return response


@cl.password_auth_callback
async def password_auth_callback(username: str, password: str) -> cl.User | None:
    service = _get_auth_service(get_settings())
    try:
        user = service.login(username, password)
    except (AuthError, ValueError):
        return None
    return _to_cl_user(user)


def _current_owner_id() -> str | None:
    user = cl.user_session.get("user")
    if user is None:
        return None
    metadata = getattr(user, "metadata", None)
    if isinstance(metadata, dict):
        owner = metadata.get("owner_id")
        if isinstance(owner, str) and owner.strip():
            return owner.strip()
    identifier = getattr(user, "identifier", None)
    if isinstance(identifier, str) and identifier.strip():
        return identifier.strip()
    return None


def _build_usage_ledger(settings: Settings, owner_id: str):
    if not owner_id:
        return _usage_ledger
    user_ledger = SqliteUserUsageLedger(settings.usage_ledger_path, owner_id)
    return CombinedUsageLedger(
        _usage_ledger,
        user_ledger,
        user_budget=settings.user_daily_token_budget,
    )


@cl.on_chat_start
async def on_chat_start() -> None:
    settings = get_settings()
    owner_id = _current_owner_id()
    if owner_id is None:
        await cl.Message(content="请先登录后再开始分析。").send()
        return
    store = _get_session_store(settings)
    cleanup_expired(
        store=store,
        ttl_days=settings.session_ttl_days,
        upload_roots=default_upload_roots(),
        checkpoint_db_path=settings.checkpoint_db_path,
    )
    records = store.list_recent(
        limit=_RESTORE_LIMIT,
        ttl_days=settings.session_ttl_days,
        owner_id=owner_id,
    )
    if records:
        selected = await _ask_restore(records)
        if selected == _NEW_SESSION:
            pass
        elif selected is not None:
            record = store.get_session(selected, owner_id=owner_id)
            if record is not None and await _restore_session(
                settings, store, record, owner_id=owner_id
            ):
                return
            await cl.Message(content="恢复会话失败，请重新上传数据文件。").send()
    await _start_new_session(settings, store, owner_id=owner_id)


async def _start_new_session(
    settings: Settings,
    store: SessionStore,
    *,
    owner_id: str,
) -> None:
    files = await cl.AskFileMessage(
        content=(
            "请上传一个数据文件（CSV / Excel .xlsx / SQLite），"
            "可选同时上传 .md/.txt 数据说明文档。\n"
            f"{_SENSITIVE_DATA_NOTICE}"
        ),
        accept={
            "text/csv": [".csv"],
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": [".xlsx"],
            "application/octet-stream": [".sqlite", ".sqlite3", ".db"],
            "text/markdown": [".md"],
            "text/plain": [".txt"],
        },
        max_files=2,
        max_size_mb=settings.upload_max_mb,
    ).send()
    if not files:
        await cl.Message(content="未收到文件，已取消。").send()
        return

    data_files = [
        file
        for file in files
        if file.name.lower().endswith((".csv", ".xlsx", ".sqlite", ".sqlite3", ".db"))
    ]
    if len(data_files) != 1:
        await cl.Message(
            content="请上传且只上传一个数据文件（CSV / Excel .xlsx / SQLite）。"
        ).send()
        return
    uploaded = data_files[0]
    if uploaded.path is None:
        await cl.Message(content="数据文件尚未落地到本地，无法读取。").send()
        return

    doc_files = [
        file for file in files if file.name.lower().endswith((".md", ".txt"))
    ]
    if len(doc_files) > 1:
        await cl.Message(content="最多上传一个数据说明文档。").send()
        return
    doc_file = doc_files[0] if doc_files else None
    if doc_file is not None and doc_file.path is None:
        await cl.Message(content="数据说明文档尚未落地到本地，无法读取。").send()
        return

    try:
        ensure_upload_size(uploaded.path, settings.upload_max_mb)
        if doc_file is not None and doc_file.path is not None:
            ensure_upload_size(doc_file.path, settings.upload_max_mb)
    except UploadTooLargeError as exc:
        await cl.Message(content=str(exc)).send()
        return

    session_id = uuid.uuid4().hex
    try:
        data_path = namespaced_upload_path(
            uploaded.path,
            uploaded.name,
            owner_id=owner_id,
            session_id=session_id,
        )
        doc_path = (
            namespaced_upload_path(
                doc_file.path,
                doc_file.name,
                owner_id=owner_id,
                session_id=session_id,
            )
            if doc_file is not None and doc_file.path is not None
            else None
        )
    except OSError as exc:
        await cl.Message(content=f"读取数据源失败：{exc}").send()
        return

    try:
        selection = await _build_connector(uploaded, path=data_path)
    except (OSError, ValueError) as exc:
        await cl.Message(content=f"读取数据源失败：{exc}").send()
        return
    if selection is None:
        await cl.Message(content="未选择数据表，已取消。").send()
        return

    doc_entries = _load_doc_entries(doc_file, path=doc_path)
    if doc_entries is None:
        await cl.Message(content="读取数据说明文档失败，请重试。").send()
        return

    try:
        orchestrator, dictionary_count = _build_orchestrator(
            settings,
            selection.connector,
            selection.source_label,
            doc_entries,
            session_id=session_id,
            owner_id=owner_id,
        )
    except (OSError, ValueError) as exc:
        await cl.Message(content=f"读取数据源失败：{exc}").send()
        return

    record = SessionRecord(
        id=session_id,
        dataset_path=str(data_path),
        dataset_name=uploaded.name,
        dataset_kind=selection.kind,
        source_label=selection.source_label,
        owner_id=owner_id,
        sheet_name=selection.sheet_name,
        table_name=selection.table_name,
        doc_path=str(doc_path) if doc_path is not None else None,
        doc_name=doc_file.name if doc_file is not None else None,
    )
    store.create_session(record)
    turns = SessionTurnCounter(settings.session_turn_limit)
    _bind_session(orchestrator, turns, session_id, owner_id=owner_id)

    content = _profile_content(
        orchestrator,
        settings,
        session_id,
        selection.source_label,
        doc_entries,
        dictionary_count,
    )
    await cl.Message(content=content).send()
    store.append_message(session_id, role="assistant", kind="profile", content=content)
    _persist_state(store, session_id, orchestrator, turns.used)


async def _restore_session(
    settings: Settings,
    store: SessionStore,
    record: SessionRecord,
    *,
    owner_id: str,
) -> bool:
    try:
        selection = connector_from_record(record, owner_id=owner_id)
    except (OSError, ValueError, PermissionError) as exc:
        await cl.Message(content=f"恢复会话失败：{exc}").send()
        return False

    doc_entries = _load_doc_entries_from_path(record.doc_path, record.doc_name)
    if doc_entries is None:
        await cl.Message(content="恢复会话失败：数据说明文档无法读取。").send()
        return False

    try:
        orchestrator, _ = _build_orchestrator(
            settings,
            selection.connector,
            selection.source_label,
            doc_entries,
            session_id=record.id,
            owner_id=owner_id,
        )
        orchestrator.restore(snapshot_from_record(record, owner_id=owner_id))
    except (OSError, ValueError, PermissionError) as exc:
        await cl.Message(content=f"恢复会话失败：{exc}").send()
        return False

    turns = SessionTurnCounter(settings.session_turn_limit, used=record.turn_count)
    _bind_session(orchestrator, turns, record.id, owner_id=owner_id)
    await cl.Message(
        content=(
            f"已恢复会话：`{record.source_label}`"
            f"（最后活跃 {datetime.fromtimestamp(record.updated_at):%Y-%m-%d %H:%M}）。"
        )
    ).send()
    await _replay_messages(store.load_messages(record.id))
    pending = orchestrator.pending_clarification
    if pending is not None:
        await _continue_after_restore(orchestrator, pending, turns, store, record.id)
    return True


def _bind_session(
    orchestrator: Orchestrator,
    turns: SessionTurnCounter,
    session_id: str,
    *,
    owner_id: str,
) -> None:
    cl.user_session.set("orchestrator", orchestrator)
    cl.user_session.set("turns", turns)
    cl.user_session.set("session_id", session_id)
    cl.user_session.set("owner_id", owner_id)


def _build_orchestrator(
    settings: Settings,
    connector: BaseConnector,
    source_label: str,
    doc_entries: tuple[DictionaryEntry, ...],
    *,
    session_id: str,
    owner_id: str | None = None,
) -> tuple[Orchestrator, int]:
    engine = DuckDBEngine(
        memory_limit=settings.duckdb_memory_limit,
        threads=settings.duckdb_threads,
        timeout_seconds=settings.sql_timeout_seconds,
    )
    llm = build_llm(
        settings,
        response=build_mock_plan_response(connector.view_name) if settings.is_mock else None,
        ledger=_build_usage_ledger(settings, owner_id or ""),
    )
    ambiguity_judge = None if settings.is_mock else LLMAmbiguityJudge(llm)
    relevance_judge = None if settings.is_mock else LLMRelevanceJudge(llm)
    scoped_session_id = checkpoint_session_id(owner_id, session_id)
    orchestrator = Orchestrator(
        connector,
        engine,
        Planner(llm),
        clarify_gate=ClarifyGate(
            ambiguity_judge=ambiguity_judge,
            relevance_judge=relevance_judge,
        ),
        conclusion_composer=None if settings.is_mock else ConclusionComposer(llm),
        refusal_gate=RefusalGate(
            scope_judge=None if settings.is_mock else LLMScopeJudge(llm),
        ),
        session_id=scoped_session_id,
        checkpointer=build_sqlite_checkpointer(settings.checkpoint_db_path),
    )
    generated_entries = build_data_dictionary(
        orchestrator.dataframe,
        profile=orchestrator.profile,
        source=source_label,
    )
    dictionary_entries = (*generated_entries, *doc_entries)
    orchestrator.attach_dictionary(DictionaryQA(DataDictionaryRetriever(dictionary_entries)))
    return orchestrator, len(dictionary_entries)


def _profile_content(
    orchestrator: Orchestrator,
    settings: Settings,
    session_id: str,
    source_label: str,
    doc_entries: Sequence[DictionaryEntry],
    dictionary_count: int,
) -> str:
    frame = orchestrator.dataframe
    mode = "mock（未配置真实模型）" if settings.is_mock else settings.default_model
    return (
        f"已加载 `{source_label}`：{len(frame)} 行 × {len(frame.columns)} 列。\n"
        f"当前模型：{mode}。\n"
        f"数据字典：{dictionary_count} 条"
        f"（文档 {len(doc_entries)} 条）。\n"
        f"会话 ID：`{session_id[:8]}`。\n\n"
        f"{format_profile_report(orchestrator.profile)}"
    )


def _load_doc_entries(
    doc_file: Any | None,
    *,
    path: Path | None = None,
) -> tuple[DictionaryEntry, ...] | None:
    if doc_file is None:
        return ()
    target = path or doc_file.path
    if target is None:
        return None
    try:
        return load_dictionary_file(target, source=doc_file.name)
    except (OSError, ValueError):
        return None


def _load_doc_entries_from_path(
    path: str | None,
    name: str | None,
) -> tuple[DictionaryEntry, ...] | None:
    if not path:
        return ()
    try:
        return load_dictionary_file(path, source=name or Path(path).name)
    except (OSError, ValueError):
        return None


def _persist_state(
    store: SessionStore,
    session_id: str,
    orchestrator: Orchestrator,
    turn_count: int,
) -> None:
    snapshot = orchestrator.snapshot()
    pending = snapshot.get("pending")
    store.save_state(
        session_id,
        turn_count=turn_count,
        memory=snapshot.get("memory") or (),
        policies=snapshot.get("policies") or {},
        policy_questions=snapshot.get("policy_questions") or {},
        last_question=str(snapshot.get("last_question") or ""),
        pending=pending if isinstance(pending, dict) else None,
        checkpoint_thread_id=snapshot.get("thread_id"),
        instance_id=snapshot.get("instance_id"),
        turn_seq=int(snapshot.get("turn_seq") or 0),
    )


async def _ask_restore(records: Sequence[SessionRecord]) -> str | None:
    # DEBT-033 已还清: 恢复列表按 owner_id 过滤, 仅展示当前用户会话。
    actions = [
        cl.Action(
            name="restore_session",
            payload={"value": record.id},
            label=(
                f"{record.dataset_name}"
                f"｜{datetime.fromtimestamp(record.updated_at):%m-%d %H:%M}"
            ),
        )
        for record in records
    ]
    actions.append(
        cl.Action(
            name="new_session",
            payload={"value": _NEW_SESSION},
            label="新会话（重新上传）",
        )
    )
    response = await cl.AskActionMessage(
        content="检测到可恢复的会话，是否继续上一次分析？",
        actions=actions,
    ).send()
    return _selected_value(response)


async def _replay_messages(messages: Sequence[Any]) -> None:
    # DEBT-032: 历史回放只含文本/SQL/结果表, 不恢复图表 PNG 与透明面板。
    for message in messages:
        if message.role == "user":
            await cl.Message(
                content=message.content,
                author="用户",
                type="user_message",
            ).send()
        else:
            await cl.Message(content=message.content).send()


async def _continue_after_restore(
    orchestrator: Orchestrator,
    pending: Clarification,
    turns: SessionTurnCounter,
    store: SessionStore,
    session_id: str,
) -> None:
    limiter = _get_analysis_limiter(get_settings())
    if not limiter.try_acquire():
        await cl.Message(content=_BUSY_MESSAGE).send()
        return
    try:
        await _resolve_clarifications(pending, orchestrator, turns, store, session_id)
    finally:
        limiter.release()


async def _resolve_clarifications(
    initial: Clarification,
    orchestrator: Orchestrator,
    turns: SessionTurnCounter,
    store: SessionStore,
    session_id: str,
) -> None:
    result: Answer | Clarification | DictionaryAnswer | Refusal = initial
    streamed: cl.Message | None = None
    first = True
    try:
        while isinstance(result, Clarification):
            if not first:
                store.append_message(
                    session_id,
                    role="assistant",
                    kind="clarification",
                    content=(
                        f"{result.request.question}\n\n依据：{result.request.reason}"
                    ),
                )
            first = False
            selected = await _ask_clarification(result)
            if selected is None:
                await cl.Message(content="未收到有效选择，已取消本次分析。").send()
                _persist_state(store, session_id, orchestrator, turns.used)
                return
            store.append_message(
                session_id,
                role="user",
                kind="clarification_choice",
                content=f"选择：{_option_label(result, selected)}",
            )
            result, streamed = await run_streamed(orchestrator.resolve, selected)
            _persist_state(store, session_id, orchestrator, turns.used)
    except QuotaExceededError:
        await cl.Message(content="今日模型额度已用完，请明天再试。").send()
        return
    except RepairFailed as exc:
        await cl.Message(
            content=(
                f"分析失败：已尝试 {exc.attempts} 次仍无法执行。\n"
                f"最后错误：{exc.last_error}"
            )
        ).send()
        return
    except (LLMError, QueryTimeoutError, ValueError, RuntimeError, duckdb.Error) as exc:
        await cl.Message(content=f"分析失败：{exc}").send()
        return
    await _send_result(result, streamed, orchestrator, store, session_id)


async def _ask_clarification(result: Clarification) -> str | None:
    response = await cl.AskActionMessage(
        content=(f"{result.request.question}\n\n依据：{result.request.reason}"),
        actions=[
            cl.Action(
                name=option.value,
                payload={"value": option.value},
                label=option.label,
                tooltip=option.description,
            )
            for option in result.request.options
        ],
    ).send()
    return _selected_value(response)


def _option_label(result: Clarification, value: str) -> str:
    for option in result.request.options:
        if value in {option.value, option.label}:
            return option.label
    return value


async def _send_result(
    result: Answer | Clarification | DictionaryAnswer | Refusal,
    streamed: cl.Message | None,
    orchestrator: Orchestrator,
    store: SessionStore,
    session_id: str,
) -> None:
    elements: list[Any] = _trace_elements(orchestrator.last_trace)
    if isinstance(result, Refusal):
        await cl.Message(content=result.message, elements=elements).send()
        store.append_message(
            session_id, role="assistant", kind="refusal", content=result.message
        )
        return
    if isinstance(result, DictionaryAnswer):
        await cl.Message(content=result.text, elements=elements).send()
        store.append_message(
            session_id, role="assistant", kind="dictionary", content=result.text
        )
        return

    assert isinstance(result, Answer)
    if result.chart_png is not None:
        elements.append(cl.Image(content=result.chart_png, name="chart.png", display="inline"))
    conclusion_text = result.conclusion or "（本次未生成结论）"
    header = ""
    if streamed is None:
        header = f"**结论**\n{conclusion_text}\n\n"
    content = (
        f"{header}"
        "**生成的 SQL**\n"
        f"```sql\n{result.sql}\n```\n\n"
        "**结果**\n"
        f"```\n{format_result_table(result.dataframe)}\n```"
    )
    await cl.Message(content=content, elements=elements).send()
    stored_content = (
        f"**结论**\n{conclusion_text}\n\n"
        "**生成的 SQL**\n"
        f"```sql\n{result.sql}\n```\n\n"
        "**结果**\n"
        f"```\n{format_result_table(result.dataframe)}\n```"
    )
    store.append_message(
        session_id, role="assistant", kind="answer", content=stored_content
    )


async def _handle_message_result(
    message: cl.Message,
    orchestrator: Orchestrator,
    turns: SessionTurnCounter,
    store: SessionStore,
    session_id: str,
) -> None:
    result: Answer | Clarification | DictionaryAnswer | Refusal
    streamed: cl.Message | None = None
    try:
        result, streamed = await run_streamed(orchestrator.ask, message.content)
        _persist_state(store, session_id, orchestrator, turns.used)
        if isinstance(result, Clarification):
            store.append_message(
                session_id,
                role="assistant",
                kind="clarification",
                content=(
                    f"{result.request.question}\n\n依据：{result.request.reason}"
                ),
            )
            await _resolve_clarifications(result, orchestrator, turns, store, session_id)
            return
    except QuotaExceededError:
        await cl.Message(content="今日模型额度已用完，请明天再试。").send()
        return
    except RepairFailed as exc:
        await cl.Message(
            content=(
                f"分析失败：已尝试 {exc.attempts} 次仍无法执行。\n"
                f"最后错误：{exc.last_error}"
            )
        ).send()
        return
    except (LLMError, QueryTimeoutError, ValueError, RuntimeError, duckdb.Error) as exc:
        await cl.Message(content=f"分析失败：{exc}").send()
        return
    await _send_result(result, streamed, orchestrator, store, session_id)


@cl.on_message
async def on_message(message: cl.Message) -> None:
    owner_id = _current_owner_id()
    if owner_id is None:
        await cl.Message(content="请先登录后再开始分析。").send()
        return
    orchestrator: Orchestrator | None = cl.user_session.get("orchestrator")
    if orchestrator is None:
        await cl.Message(content="请先上传数据文件。").send()
        return

    settings = get_settings()
    store = _get_session_store(settings)
    session_id: str | None = cl.user_session.get("session_id")
    if session_id is None or store.get_session(session_id, owner_id=owner_id) is None:
        await cl.Message(content="会话状态丢失，请重新上传数据文件。").send()
        return

    turns: SessionTurnCounter | None = cl.user_session.get("turns")
    if turns is None:
        turns = SessionTurnCounter(settings.session_turn_limit)
        cl.user_session.set("turns", turns)
    limiter = _get_analysis_limiter(settings)
    if not limiter.try_acquire():
        await cl.Message(content=_BUSY_MESSAGE).send()
        return
    try:
        pending = orchestrator.pending_clarification
        if pending is not None:
            await cl.Message(content="请先完成上一次分析的口径确认。").send()
            await _resolve_clarifications(pending, orchestrator, turns, store, session_id)
            return
        if not turns.try_consume():
            await cl.Message(
                content=(f"本会话提问次数已达上限（{turns.limit} 次），请开启新会话后再试。")
            ).send()
            return

        store.append_message(
            session_id, role="user", kind="text", content=message.content
        )
        _persist_state(store, session_id, orchestrator, turns.used)
        await _handle_message_result(message, orchestrator, turns, store, session_id)
    finally:
        limiter.release()



async def _build_connector(
    uploaded: Any,
    *,
    path: str | Path | None = None,
) -> ConnectorSelection | None:
    """按后缀构建 connector；Excel 多 sheet / SQLite 多表时让用户选择。"""
    target = path or uploaded.path
    if target is None:
        raise ValueError("文件尚未落地到本地，无法读取")
    path = target
    name = uploaded.name
    lower = name.lower()

    if lower.endswith(".csv"):
        return ConnectorSelection(
            connector=CsvConnector(path, view_name=name),
            source_label=name,
            kind="csv",
        )

    if lower.endswith(".xlsx"):
        sheets = list_excel_sheets(path)
        if not sheets:
            raise ValueError(f"Excel 文件没有工作表: {name}")
        sheet = sheets[0]
        if len(sheets) > 1:
            chosen = await _ask_choice(
                f"`{name}` 有 {len(sheets)} 个工作表，请选择一个：",
                [(item, item) for item in sheets],
            )
            if chosen is None:
                return None
            sheet = chosen
        return ConnectorSelection(
            connector=ExcelConnector(path, view_name=name, sheet_name=sheet),
            source_label=f"{name}（工作表：{sheet}）",
            kind="xlsx",
            sheet_name=sheet,
        )

    if lower.endswith((".sqlite", ".sqlite3", ".db")):
        tables = list_sqlite_tables(path)
        if not tables:
            raise ValueError(f"SQLite 文件没有可读取的数据表: {name}")
        table = tables[0]
        if len(tables) > 1:
            chosen = await _ask_choice(
                f"`{name}` 有 {len(tables)} 张表，请选择一张：",
                [(item, item) for item in tables],
            )
            if chosen is None:
                return None
            table = chosen
        return ConnectorSelection(
            connector=SqliteConnector(path, view_name=table, table=table),
            source_label=f"{name}（数据表：{table}）",
            kind="sqlite",
            table_name=table,
        )

    if lower.endswith(".xls"):
        raise ValueError("暂不支持旧版 .xls，请另存为 .xlsx 后重试")
    raise ValueError(f"不支持的文件类型: {name}")


async def _ask_choice(title: str, options: Sequence[tuple[str, str]]) -> str | None:
    response = await cl.AskActionMessage(
        content=title,
        actions=[
            cl.Action(name=value, payload={"value": value}, label=label)
            for value, label in options
        ],
    ).send()
    return _selected_value(response)


def _trace_elements(trace: Trace | None) -> list[Any]:
    if trace is None or not trace.steps:
        return []
    return [
        cl.Text(
            name="透明面板",
            content=trace.to_panel_markdown(),
            display="side",
        )
    ]


def _selected_value(response: Any) -> str | None:
    if not isinstance(response, dict):
        return None
    direct = response.get("value")
    if isinstance(direct, str):
        return direct
    payload = response.get("payload")
    if isinstance(payload, dict):
        inner = payload.get("value")
        if isinstance(inner, str):
            return inner
    return None


register_auth_routes(
    chainlit_app,
    service_provider=lambda: _get_auth_service(get_settings()),
    login_handler=_chainlit_login_response,
)
