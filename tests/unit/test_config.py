import pytest

from prizm.config import (
    MOCK_MODEL,
    PROVIDER_ANTHROPIC,
    PROVIDER_DASHSCOPE,
    PROVIDER_OPENAI,
    Settings,
    detect_provider,
)


def test_settings_default_to_mock_and_limits() -> None:
    settings = Settings(_env_file=None)

    assert settings.default_model == MOCK_MODEL
    assert settings.is_mock is True
    assert settings.duckdb_memory_limit == "1GB"
    assert settings.duckdb_threads == 2
    assert settings.sql_timeout_seconds == 30.0
    assert settings.openai_api_key is None
    assert settings.llm_api_base is None
    assert settings.max_concurrent_analyses == 2
    assert settings.upload_max_mb == 20
    assert settings.auth_db_path == ".data/auth.sqlite3"
    assert settings.mail_total_limit == 1800
    assert settings.invite_required is True
    assert settings.user_daily_token_budget == 50_000
    assert settings.smtp_host == "smtpdm.aliyun.com"
    assert settings.smtp_port == 465
    assert settings.smtp_user is None
    assert settings.smtp_password is None
    assert settings.smtp_from_addr is None


def test_settings_read_deployment_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PRIZM_MAX_CONCURRENT_ANALYSES", "3")
    monkeypatch.setenv("PRIZM_UPLOAD_MAX_MB", "50")
    monkeypatch.setenv("PRIZM_AUTH_DB_PATH", "/data/auth.sqlite3")
    monkeypatch.setenv("PRIZM_MAIL_TOTAL_LIMIT", "1200")
    monkeypatch.setenv("PRIZM_INVITE_REQUIRED", "false")
    monkeypatch.setenv("PRIZM_USER_DAILY_TOKEN_BUDGET", "30000")
    monkeypatch.setenv("PRIZM_SMTP_HOST", "smtp.example")
    monkeypatch.setenv("PRIZM_SMTP_PORT", "587")
    monkeypatch.setenv("PRIZM_SMTP_USER", "mailer")
    monkeypatch.setenv("PRIZM_SMTP_PASSWORD", "secret")
    monkeypatch.setenv("PRIZM_SMTP_FROM_ADDR", "noreply@example.com")
    monkeypatch.setenv("PRIZM_SMTP_FROM_NAME", "Prizm Mail")

    settings = Settings(_env_file=None)

    assert settings.max_concurrent_analyses == 3
    assert settings.upload_max_mb == 50
    assert settings.auth_db_path == "/data/auth.sqlite3"
    assert settings.mail_total_limit == 1200
    assert settings.invite_required is False
    assert settings.user_daily_token_budget == 30_000
    assert settings.smtp_host == "smtp.example"
    assert settings.smtp_port == 587
    assert settings.smtp_user == "mailer"
    assert settings.smtp_password == "secret"
    assert settings.smtp_from_addr == "noreply@example.com"
    assert settings.smtp_from_name == "Prizm Mail"


@pytest.mark.parametrize(
    ("env_name", "value"),
    [
        ("PRIZM_MAX_CONCURRENT_ANALYSES", "0"),
        ("PRIZM_MAX_CONCURRENT_ANALYSES", "-1"),
        ("PRIZM_UPLOAD_MAX_MB", "0"),
        ("PRIZM_UPLOAD_MAX_MB", "-5"),
        ("PRIZM_MAIL_TOTAL_LIMIT", "-1"),
        ("PRIZM_USER_DAILY_TOKEN_BUDGET", "-1"),
        ("PRIZM_SMTP_PORT", "0"),
        ("PRIZM_SMTP_PORT", "70000"),
    ],
)
def test_settings_reject_invalid_deployment_limits(
    monkeypatch: pytest.MonkeyPatch,
    env_name: str,
    value: str,
) -> None:
    monkeypatch.setenv(env_name, value)

    with pytest.raises(ValueError):
        Settings(_env_file=None)


def test_settings_read_prefixed_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PRIZM_DEFAULT_MODEL", "qwen-plus")
    monkeypatch.setenv("PRIZM_DUCKDB_THREADS", "4")
    monkeypatch.setenv("DASHSCOPE_API_KEY", "test-key")

    settings = Settings(_env_file=None)

    assert settings.default_model == "qwen-plus"
    assert settings.is_mock is False
    assert settings.duckdb_threads == 4
    assert settings.dashscope_api_key == "test-key"


def test_settings_reads_llm_api_base(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PRIZM_LLM_API_BASE", "https://proxy.example/v1")

    settings = Settings(_env_file=None)

    assert settings.llm_api_base == "https://proxy.example/v1"


@pytest.mark.parametrize(
    ("model", "provider"),
    [
        ("qwen-plus", PROVIDER_DASHSCOPE),
        ("dashscope/qwen-max", PROVIDER_DASHSCOPE),
        ("claude-3-5-sonnet-latest", PROVIDER_ANTHROPIC),
        ("anthropic/claude-3-5-sonnet", PROVIDER_ANTHROPIC),
        ("gpt-4o", PROVIDER_OPENAI),
        ("openai/gpt-4o-mini", PROVIDER_OPENAI),
    ],
)
def test_detect_provider_by_model(model: str, provider: str) -> None:
    assert detect_provider(model) == provider


def test_llm_api_key_only_uses_current_provider() -> None:
    settings = Settings(
        _env_file=None,
        default_model="qwen-plus",
        openai_api_key="openai-key",
        dashscope_api_key="dashscope-key",
        anthropic_api_key="anthropic-key",
    )

    assert settings.llm_provider == PROVIDER_DASHSCOPE
    assert settings.llm_api_key == "dashscope-key"


def test_llm_api_key_does_not_fall_back_across_providers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    settings = Settings(
        _env_file=None,
        default_model="qwen-plus",
        openai_api_key="openai-key",
    )

    assert settings.llm_provider == PROVIDER_DASHSCOPE
    assert settings.llm_api_key is None
