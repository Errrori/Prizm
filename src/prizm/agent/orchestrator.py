"""对话式编排：数据字典路由 + LangGraph 分析链路（澄清走 interrupt/resume）。

对外 API（``ask`` / ``resolve`` / ``last_trace`` / ``pending_clarification``）保持不变，
内部把规划、执行、条件重试、图表、结论、记忆全部交给 ``agent.graph``。
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, cast

import pandas as pd
from langgraph.types import Command, StateSnapshot

from prizm.agent.clarify import (
    ClarificationOption,
    ClarificationRequest,
    ClarifyGate,
    clarification_request_from_dict,
    clarification_request_to_dict,
)
from prizm.agent.composer import ConclusionComposer
from prizm.agent.graph import (
    AnalysisDeps,
    build_analysis_graph,
    build_failed_trace,
    build_trace_from_state,
    default_checkpointer,
    initial_state,
    repair_failed_from_state,
)
from prizm.agent.memory import ConversationMemory, Turn
from prizm.agent.planner import Planner
from prizm.agent.progress import ProgressEvent, ProgressSink
from prizm.agent.refusal import OUT_OF_SCOPE, RefusalDecision, RefusalGate
from prizm.agent.repair import MAX_REPAIR_ATTEMPTS, Repairer
from prizm.agent.results import Answer, Clarification, Refusal, format_result_table
from prizm.agent.trace import Trace, TraceStep
from prizm.datasource.base import BaseConnector
from prizm.engine.duckdb_engine import DuckDBEngine
from prizm.profiling.models import ProfileReport
from prizm.profiling.profiler import ProfileOptions, profile_frame
from prizm.rag.retriever import DictionaryAnswer, DictionaryQA, is_dictionary_question


@dataclass(frozen=True, slots=True)
class _Pending:
    question: str
    request: ClarificationRequest
    remaining: int


class Orchestrator:
    """单数据集、多轮问答；上传后立即体检，分析链路由图编排。"""

    def __init__(
        self,
        connector: BaseConnector,
        engine: DuckDBEngine,
        planner: Planner,
        *,
        profile_options: ProfileOptions | None = None,
        primary_key: str | Sequence[str] | None = None,
        clarify_gate: ClarifyGate | None = None,
        repairer: Repairer | None = None,
        memory: ConversationMemory | None = None,
        dictionary_qa: DictionaryQA | None = None,
        conclusion_composer: ConclusionComposer | None = None,
        refusal_gate: RefusalGate | None = None,
        session_id: str | None = None,
        checkpointer: Any | None = None,
    ) -> None:
        self._frame = connector.load()
        self._engine = engine
        self._planner = planner
        self._memory = memory or ConversationMemory()
        self._dictionary_qa = dictionary_qa
        self._conclusion_composer = conclusion_composer
        self._refusal_gate = refusal_gate or RefusalGate()
        self._profile_options = profile_options or ProfileOptions()
        self._profile = profile_frame(
            self._frame,
            primary_key=primary_key,
            options=self._profile_options,
        )
        connector.register(engine)
        self.view_name = connector.view_name
        self._clarify_gate = clarify_gate or ClarifyGate()
        self._pending: _Pending | None = None
        self._last_trace: Trace | None = None
        self._thread_id: str | None = None
        self._turn_seq = 0
        self._session_id = (session_id or "").strip() or uuid.uuid4().hex
        self._instance_id = self._session_id

        max_attempts = repairer.max_attempts if repairer is not None else MAX_REPAIR_ATTEMPTS
        self._deps = AnalysisDeps(
            planner=planner,
            engine=engine,
            frame=self._frame,
            view_name=self.view_name,
            profile_summary=self._profile.to_prompt(
                max_chars=self._profile_options.max_prompt_chars
            ),
            composer=conclusion_composer,
            clarify_gate=self._clarify_gate,
            refusal_gate=self._refusal_gate,
            profile=self._profile,
            memory=self._memory,
            max_attempts=max_attempts,
        )
        self._checkpointer = checkpointer or default_checkpointer()
        self._graph = build_analysis_graph(self._deps, checkpointer=self._checkpointer)

    @property
    def dataframe(self) -> pd.DataFrame:
        return self._frame

    @property
    def profile(self) -> ProfileReport:
        return self._profile

    @property
    def history(self) -> tuple[Turn, ...]:
        return self._memory.turns

    @property
    def last_trace(self) -> Trace | None:
        """最近一次 ask/resolve 的透明 trace，供 UI 展示。"""
        return self._last_trace

    def attach_dictionary(self, dictionary_qa: DictionaryQA | None) -> None:
        """挂载/替换数据字典问答；None 表示关闭 RAG 路由。"""
        self._dictionary_qa = dictionary_qa

    @property
    def pending_clarification(self) -> Clarification | None:
        if self._pending is None:
            return None
        return Clarification(
            question=self._pending.question,
            request=self._pending.request,
            remaining=self._pending.remaining,
            trace=self._last_trace,
        )

    @property
    def session_id(self) -> str:
        return self._session_id

    @property
    def thread_id(self) -> str | None:
        return self._thread_id

    @property
    def turn_seq(self) -> int:
        return self._turn_seq

    def snapshot(self) -> dict[str, Any]:
        """导出跨重启恢复所需的会话状态（不含 DataFrame）。"""
        pending: dict[str, Any] | None = None
        if self._pending is not None:
            pending = {
                "question": self._pending.question,
                "request": clarification_request_to_dict(self._pending.request),
                "remaining": self._pending.remaining,
                "thread_id": self._thread_id,
            }
        return {
            "session_id": self._session_id,
            "instance_id": self._instance_id,
            "turn_seq": self._turn_seq,
            "thread_id": self._thread_id,
            "memory": self._memory.snapshot(),
            "policies": self._clarify_gate.confirmed,
            "policy_questions": self._clarify_gate.confirmed_questions,
            "last_question": self._clarify_gate.last_question,
            "pending": pending,
        }

    def restore(self, snapshot: Mapping[str, Any]) -> None:
        """从持久化快照恢复多轮记忆、口径与未完成澄清。"""
        session_id = snapshot.get("instance_id") or snapshot.get("session_id")
        if isinstance(session_id, str) and session_id.strip():
            self._session_id = session_id.strip()
            self._instance_id = self._session_id

        turn_seq = snapshot.get("turn_seq")
        if isinstance(turn_seq, int) and not isinstance(turn_seq, bool) and turn_seq >= 0:
            self._turn_seq = turn_seq

        memory = snapshot.get("memory")
        if isinstance(memory, Sequence) and not isinstance(memory, (str, bytes)):
            self._memory.restore(
                [item for item in memory if isinstance(item, Mapping)]
            )

        policies = snapshot.get("policies")
        questions = snapshot.get("policy_questions")
        last_question = snapshot.get("last_question")
        self._clarify_gate.restore(
            {
                "confirmed": policies if isinstance(policies, Mapping) else {},
                "questions": questions if isinstance(questions, Mapping) else {},
                "last_question": (
                    last_question if isinstance(last_question, str) else ""
                ),
            }
        )

        thread_id = snapshot.get("thread_id")
        self._thread_id = thread_id if isinstance(thread_id, str) else None
        pending = snapshot.get("pending")
        if pending is None:
            self._pending = None
            return
        if not isinstance(pending, Mapping):
            raise ValueError("待澄清快照格式无效")
        request_data = pending.get("request")
        if not isinstance(request_data, Mapping):
            raise ValueError("待澄清快照缺少 request")
        request = clarification_request_from_dict(request_data)
        question = pending.get("question")
        if not isinstance(question, str) or not question.strip():
            raise ValueError("待澄清快照缺少问题")
        remaining = pending.get("remaining")
        self._pending = _Pending(
            question=question.strip(),
            request=request,
            remaining=(
                remaining
                if isinstance(remaining, int) and not isinstance(remaining, bool)
                else 0
            ),
        )
        pending_thread = pending.get("thread_id")
        if isinstance(pending_thread, str) and pending_thread:
            self._thread_id = pending_thread
        elif self._thread_id is None:
            self._thread_id = f"{self._instance_id}:{self._turn_seq}"

    def ask(
        self,
        question: str,
        *,
        progress: ProgressSink | None = None,
    ) -> Answer | Clarification | DictionaryAnswer | Refusal:
        if not question.strip():
            raise ValueError("问题不能为空")
        if self._pending is not None:
            raise RuntimeError("存在未完成的澄清，请先回答澄清问题")
        text = question.strip()
        precheck = self._refusal_gate.precheck(text)
        if precheck is not None:
            return self._refusal_result(text, precheck, progress)
        if self._dictionary_qa is not None and is_dictionary_question(text):
            answer = self._dictionary_qa.answer(text)
            if not answer.citations:
                return self._refusal_result(
                    text,
                    RefusalDecision(
                        OUT_OF_SCOPE,
                        f"数据字典中未找到与“{text}”相关的条目",
                    ),
                    progress,
                )
            steps = (
                TraceStep("路由判定", "ok", "命中数据字典术语问题，走检索而非 SQL"),
                TraceStep(
                    "字典检索",
                    "ok",
                    f"返回 {len(answer.citations)} 条可溯源片段",
                    detail=answer.text,
                ),
            )
            self._last_trace = Trace(question=text, steps=steps)
            if progress is not None:
                for step in steps:
                    progress(
                        ProgressEvent(
                            kind="step",
                            name=step.name,
                            status=step.status,
                            summary=step.summary,
                            detail=step.detail,
                        )
                    )
            return answer
        return self._run(text, progress)

    def resolve(
        self,
        value: str,
        *,
        progress: ProgressSink | None = None,
    ) -> Answer | Clarification | Refusal:
        """记录用户对当前澄清项的回复；全部澄清完成后恢复图并执行。"""
        pending = self._pending
        if pending is None:
            raise RuntimeError("当前没有待澄清的问题")
        if self._thread_id is None:
            raise RuntimeError("当前没有待澄清的问题")
        option = _match_option(pending.request, value)
        config = {"configurable": {"thread_id": self._thread_id}}
        snapshot = self._invoke(Command(resume=option.value), config, progress)
        return self._handle(snapshot, pending.question)

    def _run(
        self,
        question: str,
        progress: ProgressSink | None,
    ) -> Answer | Clarification | Refusal:
        self._turn_seq += 1
        self._thread_id = f"{self._instance_id}:{self._turn_seq}"
        config = {"configurable": {"thread_id": self._thread_id}}
        snapshot = self._invoke(initial_state(question), config, progress)
        return self._handle(snapshot, question)

    def _refusal_result(
        self,
        question: str,
        decision: RefusalDecision,
        progress: ProgressSink | None,
    ) -> Refusal:
        step = TraceStep(
            "拒答判定",
            "refused",
            decision.message,
            detail=decision.reason,
        )
        trace = Trace(
            question=question,
            steps=(step,),
            execution_status="refused",
        )
        self._last_trace = trace
        if progress is not None:
            progress(
                ProgressEvent(
                    kind="step",
                    name=step.name,
                    status=step.status,
                    summary=step.summary,
                    detail=step.detail,
                )
            )
        return Refusal(
            question=question,
            code=decision.code,
            reason=decision.reason,
            message=decision.message,
            trace=trace,
        )

    def _invoke(
        self,
        payload: object,
        config: dict,
        progress: ProgressSink | None,
    ) -> StateSnapshot:
        """有进度回调时走 LangGraph custom stream，否则直接 invoke。"""
        self._deps.progress = None
        self._deps.streaming = progress is not None
        try:
            if progress is None:
                self._graph.invoke(payload, config)
            else:
                for chunk in self._graph.stream(payload, config, stream_mode="custom"):
                    if isinstance(chunk, ProgressEvent):
                        progress(chunk)
        finally:
            self._deps.streaming = False
        return cast(StateSnapshot, self._graph.get_state(config))

    def _handle(
        self,
        snapshot: StateSnapshot,
        question: str,
    ) -> Answer | Clarification | Refusal:
        state = snapshot.values
        interrupts = getattr(snapshot, "interrupts", ()) or ()
        if interrupts:
            payload = interrupts[0].value
            request = payload["request"]
            remaining = int(payload.get("remaining", 0))
            self._pending = _Pending(question, request, remaining)
            trace = build_trace_from_state(
                self._deps, state, status="not_run", question=question
            )
            self._last_trace = trace
            return Clarification(
                question=question,
                request=request,
                remaining=remaining,
                trace=trace,
            )

        self._pending = None
        if state.get("refused"):
            refusal = state.get("refusal")
            if not isinstance(refusal, Refusal):
                raise RuntimeError("拒答状态缺少结果")
            self._last_trace = refusal.trace
            return refusal
        if state.get("failed"):
            self._last_trace = build_failed_trace(self._deps, state, question=question)
            raise repair_failed_from_state(question, state)

        answer = state.get("answer")
        if not isinstance(answer, Answer):
            raise RuntimeError("编排未产出结果")
        self._last_trace = answer.trace
        return answer


def _match_option(request: ClarificationRequest, value: str) -> ClarificationOption:
    text = value.strip()
    for option in request.options:
        if text in {option.value, option.label}:
            return option
    raise ValueError(f"无效的澄清选项: {value!r}")


__all__ = [
    "Answer",
    "Clarification",
    "Orchestrator",
    "Refusal",
    "format_result_table",
]
