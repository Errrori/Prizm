"""邮件发送、额度占用与脱敏日志单测。"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import ClassVar

import pytest

from prizm.auth.mailer import (
    DirectMailMailer,
    MailConfigError,
    SmtpConfig,
    smtp_config_from_settings,
)
from prizm.auth.store import AuthStore, MailQuotaExceededError
from prizm.config import Settings


class _Clock:
    def __init__(self, current: float = 1_700_000_000.0) -> None:
        self.current = current

    def __call__(self) -> float:
        return self.current

    def advance(self, seconds: float) -> None:
        self.current += seconds


class _FakeSMTP:
    fail = False
    sent: ClassVar[list[object]] = []

    def __init__(self, host: str, port: int, timeout: float | None = None) -> None:
        self.host = host
        self.port = port
        self.timeout = timeout
        self.logged_in: tuple[str, str] | None = None

    def __enter__(self) -> _FakeSMTP:
        return self

    def __exit__(self, *exc_info: object) -> None:
        return None

    def login(self, user: str, password: str) -> None:
        self.logged_in = (user, password)

    def send_message(self, message: object) -> None:
        if self.fail:
            raise OSError("smtp down")
        type(self).sent.append(message)


def _config() -> SmtpConfig:
    return SmtpConfig(
        host="smtpdm.aliyun.com",
        port=465,
        user="mailer",
        password="secret",
        from_addr="noreply@example.com",
        from_name="Prizm",
    )


def _mailer(
    tmp_path: Path,
    clock: _Clock,
    *,
    total_limit: int = 100,
) -> tuple[DirectMailMailer, AuthStore]:
    store = AuthStore(tmp_path / "auth.sqlite3", now=clock)
    mailer = DirectMailMailer(
        _config(),
        quota_store=store,
        total_limit=total_limit,
        smtp_factory=_FakeSMTP,
    )
    return mailer, store


def test_mailer_sends_activation_and_reset_without_leaking_logs(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _FakeSMTP.fail = False
    _FakeSMTP.sent = []
    clock = _Clock()
    mailer, store = _mailer(tmp_path, clock, total_limit=2)
    try:
        with caplog.at_level(logging.WARNING, logger="prizm.auth.mailer"):
            mailer.send_activation_code("user@example.com", "123456")
        assert len(_FakeSMTP.sent) == 1
        message = _FakeSMTP.sent[0]
        assert "123456" in message.get_content()  # type: ignore[attr-defined]
        assert store.mail_total_sent() == 1
        assert "user@example.com" not in caplog.text
        assert not caplog.records

        clock.advance(60)
        mailer.send_reset_link("user@example.com", "https://example.com/reset?token=abc")
        assert store.mail_total_sent() == 2
        assert "https://example.com/reset?token=abc" in _FakeSMTP.sent[1].get_content()  # type: ignore[attr-defined]
        with pytest.raises(MailQuotaExceededError):
            mailer.send_activation_code("other@example.com", "654321")
        assert store.mail_total_sent() == 2
    finally:
        store.close()


def test_failed_smtp_send_still_consumes_quota(tmp_path: Path) -> None:
    _FakeSMTP.fail = True
    _FakeSMTP.sent = []
    clock = _Clock()
    mailer, store = _mailer(tmp_path, clock)
    try:
        with pytest.raises(RuntimeError, match="邮件发送失败"):
            mailer.send_activation_code("user@example.com", "123456")
        assert store.mail_total_sent() == 1
    finally:
        store.close()
        _FakeSMTP.fail = False


def test_low_remaining_quota_logs_warning_without_recipient(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _FakeSMTP.fail = False
    _FakeSMTP.sent = []
    clock = _Clock()
    mailer, store = _mailer(tmp_path, clock, total_limit=10)
    try:
        with caplog.at_level(logging.WARNING, logger="prizm.auth.mailer"):
            for index in range(10):
                mailer.send_activation_code(f"user{index}@example.com", "123456")
        assert any("剩余不足 10%" in record.message for record in caplog.records)
        for index in range(10):
            assert f"user{index}@example.com" not in caplog.text
    finally:
        store.close()


def test_mailer_from_settings_requires_smtp_config(tmp_path: Path) -> None:
    store = AuthStore(tmp_path / "auth.sqlite3")
    try:
        settings = Settings(_env_file=None)
        with pytest.raises(MailConfigError):
            smtp_config_from_settings(settings)
        configured = Settings(
            _env_file=None,
            smtp_user="mailer",
            smtp_password="secret",
            smtp_from_addr="noreply@example.com",
        )
        config = smtp_config_from_settings(configured)
        assert config.host == "smtpdm.aliyun.com"
        assert config.port == 465
        mailer = DirectMailMailer.from_settings(configured, quota_store=store)
        assert isinstance(mailer, DirectMailMailer)
    finally:
        store.close()
