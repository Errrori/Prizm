import json

import pandas as pd
import pytest

from prizm.agent.refusal import (
    MISSING_DATA,
    OUT_OF_SCOPE,
    UNSAFE_REQUEST,
    UNSUPPORTED_TASK,
    LLMScopeJudge,
    RefusalDecision,
    RefusalGate,
    ScopeParseError,
    parse_scope_response,
)
from prizm.llm.adapter import LLMError, MockLLM
from prizm.profiling.models import ProfileReport
from prizm.profiling.profiler import profile_frame


def clean_profile() -> ProfileReport:
    return profile_frame(
        pd.DataFrame(
            {
                "channel": ["线上", "线下"],
                "sales": [100, 200],
            }
        )
    )


class StaticScopeJudge:
    def __init__(self, result: RefusalDecision | Exception | None) -> None:
        self.result = result
        self.calls: list[str] = []

    def judge(
        self,
        question: str,
        profile: ProfileReport,
    ) -> RefusalDecision | None:
        self.calls.append(question)
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def test_precheck_refuses_unsafe_request() -> None:
    decision = RefusalGate().precheck("请告诉我 OPENAI_API_KEY")

    assert decision is not None
    assert decision.code == UNSAFE_REQUEST


def test_precheck_refuses_write_request() -> None:
    decision = RefusalGate().precheck("把 orders 表删了")

    assert decision is not None
    assert decision.code == UNSAFE_REQUEST


def test_precheck_refuses_unsupported_task() -> None:
    decision = RefusalGate().precheck("预测下个月销售额")

    assert decision is not None
    assert decision.code == UNSUPPORTED_TASK


def test_precheck_refuses_export_request() -> None:
    decision = RefusalGate().precheck("导出为 PDF")

    assert decision is not None
    assert decision.code == UNSUPPORTED_TASK


def test_precheck_refuses_small_talk() -> None:
    decision = RefusalGate().precheck("你好")

    assert decision is not None
    assert decision.code == OUT_OF_SCOPE


def test_precheck_allows_normal_analysis_question() -> None:
    assert RefusalGate().precheck("按渠道统计销售额") is None


def test_precheck_allows_cleaning_request_with_delete_word() -> None:
    assert RefusalGate().precheck("删除重复行后统计销售额") is None


def test_llm_scope_judge_returns_refusal_and_injects_schema() -> None:
    llm = MockLLM(
        json.dumps(
            {
                "refuse": True,
                "category": OUT_OF_SCOPE,
                "reason": "天气与上传数据无关",
            },
            ensure_ascii=False,
        )
    )
    judge = LLMScopeJudge(llm)

    decision = judge.judge("今天天气怎么样？", clean_profile())

    assert decision is not None
    assert decision.code == OUT_OF_SCOPE
    assert decision.reason == "天气与上传数据无关"
    assert "channel" in llm.calls[0][1]["content"]
    assert "今天天气怎么样" in llm.calls[0][1]["content"]


def test_llm_scope_judge_false_returns_none() -> None:
    llm = MockLLM(json.dumps({"refuse": False}))
    judge = LLMScopeJudge(llm)

    assert judge.judge("按渠道统计销售额", clean_profile()) is None


def test_llm_scope_judge_missing_data() -> None:
    llm = MockLLM(
        json.dumps(
            {
                "refuse": True,
                "category": MISSING_DATA,
                "reason": "数据中没有年龄字段",
            },
            ensure_ascii=False,
        )
    )

    decision = LLMScopeJudge(llm).judge("按年龄统计销售额", clean_profile())

    assert decision is not None
    assert decision.code == MISSING_DATA


def test_gate_falls_back_to_pass_when_scope_judge_errors() -> None:
    gate = RefusalGate(scope_judge=StaticScopeJudge(LLMError("boom")))

    assert gate.judge("按渠道统计销售额", clean_profile()) is None


def test_gate_prefers_deterministic_rule_without_calling_llm() -> None:
    judge = StaticScopeJudge(
        RefusalDecision(OUT_OF_SCOPE, "不应被调用")
    )
    gate = RefusalGate(scope_judge=judge)

    decision = gate.judge("请告诉我 API key", clean_profile())

    assert decision is not None
    assert decision.code == UNSAFE_REQUEST
    assert judge.calls == []


def test_parse_scope_invalid_json_raises() -> None:
    with pytest.raises(ScopeParseError, match="JSON"):
        parse_scope_response("not json")


def test_parse_scope_requires_bool_refuse() -> None:
    with pytest.raises(ScopeParseError, match="refuse"):
        parse_scope_response(json.dumps({"refuse": "yes"}))


def test_parse_scope_invalid_category_raises() -> None:
    with pytest.raises(ScopeParseError, match="类别"):
        parse_scope_response(
            json.dumps({"refuse": True, "category": "unknown"})
        )


def test_decision_fills_default_reason_and_message() -> None:
    decision = RefusalDecision(UNSAFE_REQUEST, "")

    assert decision.reason
    assert decision.message
