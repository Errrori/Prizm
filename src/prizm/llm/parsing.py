"""用 LangChain JsonOutputParser 抽取 JSON，并用 Pydantic 校验模型输出。

把散落在 planner / clarify / refusal 里的「找花括号 + json.loads」样板收敛到一处：
LangChain 负责从可能带代码块或前后说明文的文本中抽出 JSON 对象，
Pydantic 负责结构与类型校验；业务层仍返回各自的 dataclass。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, TypeVar

from pydantic import BaseModel, ValidationError

ModelT = TypeVar("ModelT", bound=BaseModel)


def extract_json_object(
    text: str,
    *,
    error_type: type[ValueError],
    missing_message: str,
    invalid_message: str,
    not_object_message: str,
) -> dict[str, Any]:
    """从模型文本中抽取 JSON 对象；兼容代码块与前后说明文。"""
    from langchain_core.output_parsers import JsonOutputParser

    raw = text.strip()
    start = raw.find("{")
    end = raw.rfind("}")
    if start == -1 or end < start:
        raise error_type(missing_message)
    try:
        payload = JsonOutputParser().parse(raw[start : end + 1])
    except Exception as exc:
        raise error_type(f"{invalid_message}: {exc}") from exc
    if not isinstance(payload, Mapping):
        raise error_type(not_object_message)
    return dict(payload)


def validate_payload(
    payload: Mapping[str, Any],
    model: type[ModelT],
    *,
    error_type: type[ValueError],
) -> ModelT:
    """用 Pydantic 校验抽取出的结构；失败统一映射到模块的解析异常。"""
    try:
        return model.model_validate(dict(payload))
    except ValidationError as exc:
        raise error_type(str(exc)) from exc


__all__ = ["extract_json_object", "validate_payload"]
