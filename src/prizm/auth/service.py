"""认证业务流程：注册（分步校验+验证码）、登录、密码找回/重置。"""

from __future__ import annotations

from urllib.parse import quote

from prizm.auth.mailer import Mailer
from prizm.auth.security import validate_password
from prizm.auth.store import (
    DEFAULT_ACTIVATION_MAX_ATTEMPTS,
    DEFAULT_ACTIVATION_TTL_SECONDS,
    DEFAULT_RESET_TTL_SECONDS,
    AccountPendingError,
    AuthStore,
    EmailAlreadyExistsError,
    InvalidCredentialsError,
    InvalidEmailError,
    InviteRequiredError,
    MailQuotaExceededError,
    User,
    normalize_email,
)


class MailNotConfiguredError(RuntimeError):
    """需要发送邮件但未配置邮件服务。"""


class AuthService:
    def __init__(
        self,
        store: AuthStore,
        *,
        mailer: Mailer | None = None,
        invite_required: bool = True,
        activation_ttl_seconds: int = DEFAULT_ACTIVATION_TTL_SECONDS,
        activation_max_attempts: int = DEFAULT_ACTIVATION_MAX_ATTEMPTS,
        reset_ttl_seconds: int = DEFAULT_RESET_TTL_SECONDS,
    ) -> None:
        self._store = store
        self._mailer = mailer
        self._invite_required = invite_required
        self._activation_ttl_seconds = activation_ttl_seconds
        self._activation_max_attempts = activation_max_attempts
        self._reset_ttl_seconds = reset_ttl_seconds

    @property
    def store(self) -> AuthStore:
        return self._store

    def validate_registration(
        self,
        email: str,
        password: str,
        invite_code: str | None = None,
    ) -> None:
        """校验邮箱、密码与邀请码；不创建用户、不消耗邀请码。"""
        normalized = normalize_email(email)
        validate_password(password)
        invite = (invite_code or "").strip()
        if self._invite_required and not invite:
            raise InviteRequiredError("注册需要邀请码")
        if self._store.get_user(normalized) is not None:
            raise EmailAlreadyExistsError("该邮箱已注册")
        if self._invite_required:
            self._store.validate_invite(invite)

    def send_registration_code(
        self,
        email: str,
        password: str,
        invite_code: str | None = None,
    ) -> None:
        """再次校验后写入待注册记录并发送 6 位验证码（可重发覆盖旧码）。"""
        self.validate_registration(email, password, invite_code)
        mailer = self._require_mailer()
        code = self._store.issue_registration_code(
            email,
            password,
            invite_code,
            invite_required=self._invite_required,
            expires_seconds=self._activation_ttl_seconds,
            max_attempts=self._activation_max_attempts,
        )
        mailer.send_activation_code(normalize_email(email), code)

    def complete_registration(
        self,
        email: str,
        password: str,
        invite_code: str | None,
        code: str,
    ) -> User:
        """验证码与快照全部匹配后，原子消费邀请码并创建 active 用户。"""
        return self._store.complete_registration(
            email,
            password,
            invite_code,
            code,
            invite_required=self._invite_required,
        )

    def login(self, email: str, password: str) -> User:
        return self._store.authenticate(email, password)

    def request_password_reset(
        self,
        email: str,
        *,
        base_url: str = "",
    ) -> bool:
        """只对已注册且 active 的邮箱发送；对未注册邮箱返回相同成功结果。"""
        try:
            normalized = normalize_email(email)
        except InvalidEmailError:
            return True
        user = self._store.get_user(normalized)
        if user is None or not user.is_active:
            return True
        mailer = self._require_mailer()
        token = self._store.issue_reset_token(
            normalized,
            expires_seconds=self._reset_ttl_seconds,
        )
        link = f"{base_url.rstrip('/')}/reset?token={quote(token, safe='')}"
        mailer.send_reset_link(normalized, link)
        return True

    def reset_password(self, token: str, new_password: str) -> User:
        return self._store.reset_password(token, new_password)

    def _require_mailer(self) -> Mailer:
        if self._mailer is None:
            raise MailNotConfiguredError("邮件服务未配置")
        return self._mailer


__all__ = [
    "AccountPendingError",
    "AuthService",
    "InvalidCredentialsError",
    "MailNotConfiguredError",
    "MailQuotaExceededError",
]
