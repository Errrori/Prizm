import pytest
from pydantic import BaseModel, StrictBool

from prizm.llm.parsing import extract_json_object, validate_payload


class _ParseError(ValueError):
    pass


def _extract(text: str) -> dict[str, object]:
    return extract_json_object(
        text,
        error_type=_ParseError,
        missing_message="missing",
        invalid_message="invalid",
        not_object_message="notobj",
    )


def test_extract_strips_code_fence() -> None:
    text = '```json\n{"sql": "SELECT 1"}\n```'
    assert _extract(text) == {"sql": "SELECT 1"}


def test_extract_ignores_surrounding_prose() -> None:
    assert _extract('结果如下：{"sql": "SELECT 1"} 完毕') == {"sql": "SELECT 1"}


def test_extract_missing_json_raises() -> None:
    with pytest.raises(_ParseError, match="missing"):
        _extract("没有 JSON")


def test_extract_invalid_json_raises() -> None:
    with pytest.raises(_ParseError, match="invalid"):
        _extract("{not json}")


class _Payload(BaseModel):
    refuse: StrictBool


def test_validate_payload_returns_model() -> None:
    model = validate_payload({"refuse": True}, _Payload, error_type=_ParseError)

    assert model.refuse is True


def test_validate_payload_rejects_wrong_type() -> None:
    with pytest.raises(_ParseError, match="refuse"):
        validate_payload({"refuse": "yes"}, _Payload, error_type=_ParseError)
