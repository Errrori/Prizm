"""DirectMail SMTP 发送与邮件额度占用；日志不输出收件人等敏感信息。"""

from __future__ import annotations

import logging
import smtplib
from collections.abc import Callable
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import formataddr
from typing import Any, Protocol

from prizm.auth.store import (
    DEFAULT_MAIL_COOLDOWN_SECONDS,
    DEFAULT_MAIL_DAILY_LIMIT,
    AuthStore,
)
from prizm.config import Settings

logger = logging.getLogger(__name__)


class MailConfigError(RuntimeError):
    """DirectMail SMTP 配置缺失。"""


class Mailer(Protocol):
    def send_activation_code(self, email: str, code: str) -> None: ...

    def send_reset_link(self, email: str, link: str) -> None: ...


@dataclass(frozen=True, slots=True)
class SmtpConfig:
    host: str
    port: int
    user: str
    password: str
    from_addr: str
    from_name: str = "Prizm"


def smtp_config_from_settings(settings: Settings) -> SmtpConfig:
    missing = [
        name
        for name, value in (
            ("PRIZM_SMTP_USER", settings.smtp_user),
            ("PRIZM_SMTP_PASSWORD", settings.smtp_password),
            ("PRIZM_SMTP_FROM_ADDR", settings.smtp_from_addr),
        )
        if not (value or "").strip()
    ]
    if missing:
        raise MailConfigError(f"邮件服务未配置，缺少：{', '.join(missing)}")
    return SmtpConfig(
        host=settings.smtp_host,
        port=settings.smtp_port,
        user=str(settings.smtp_user),
        password=str(settings.smtp_password),
        from_addr=str(settings.smtp_from_addr),
        from_name=settings.smtp_from_name,
    )


class DirectMailMailer:
    """发送前先原子占用额度；SMTP 失败也计入已占用额度。"""

    def __init__(
        self,
        config: SmtpConfig,
        *,
        quota_store: AuthStore,
        total_limit: int,
        daily_limit: int = DEFAULT_MAIL_DAILY_LIMIT,
        cooldown_seconds: int = DEFAULT_MAIL_COOLDOWN_SECONDS,
        smtp_factory: Callable[..., Any] | None = None,
        timeout: float = 30.0,
    ) -> None:
        self._config = config
        self._quota_store = quota_store
        self._total_limit = total_limit
        self._daily_limit = daily_limit
        self._cooldown_seconds = cooldown_seconds
        self._smtp_factory = smtp_factory or smtplib.SMTP_SSL
        self._timeout = timeout

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        *,
        quota_store: AuthStore,
        smtp_factory: Callable[..., Any] | None = None,
    ) -> DirectMailMailer:
        return cls(
            smtp_config_from_settings(settings),
            quota_store=quota_store,
            total_limit=settings.mail_total_limit,
            smtp_factory=smtp_factory,
        )

    def send_activation_code(self, email: str, code: str) -> None:
        body = (
            "你好，\n\n"
            f"你的 Prizm 注册邮箱验证码是：{code}\n"
            "验证码 15 分钟内有效，最多可尝试 5 次。\n\n"
            "如果这不是你本人的操作，请忽略本邮件。\n"
        )
        self._send(email, "Prizm 注册邮箱验证码", body)

    def send_reset_link(self, email: str, link: str) -> None:
        body = (
            "你好，\n\n"
            f"请点击以下链接重置 Prizm 密码：{link}\n"
            "链接 30 分钟内有效，且只能使用一次。\n\n"
            "如果这不是你本人的操作，请忽略本邮件。\n"
        )
        self._send(email, "Prizm 密码重置", body)

    def _send(self, email: str, subject: str, body: str) -> None:
        reservation = self._quota_store.reserve_mail(
            email,
            total_limit=self._total_limit,
            daily_limit=self._daily_limit,
            cooldown_seconds=self._cooldown_seconds,
        )
        if self._total_limit > 0 and reservation.total_remaining < self._total_limit * 0.1:
            logger.warning("邮件发送额度剩余不足 10%")
        message = EmailMessage()
        message["From"] = formataddr(
            (self._config.from_name, self._config.from_addr)
        )
        message["To"] = email
        message["Subject"] = subject
        message.set_content(body)
        try:
            with self._smtp_factory(
                self._config.host,
                self._config.port,
                timeout=self._timeout,
            ) as server:
                server.login(self._config.user, self._config.password)
                server.send_message(message)
        except Exception as exc:
            logger.warning("邮件发送失败：%s", type(exc).__name__)
            raise RuntimeError("邮件发送失败，请稍后重试") from exc


__all__ = [
    "DirectMailMailer",
    "MailConfigError",
    "Mailer",
    "SmtpConfig",
    "smtp_config_from_settings",
]
