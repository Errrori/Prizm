"""认证存储单测：邀请码、激活码、登录、重置与邮件配额。"""

from __future__ import annotations

from pathlib import Path

import pytest

from prizm.auth.security import (
    PasswordValidationError,
    hash_password,
    validate_password,
    verify_password,
)
from prizm.auth.store import (
    AccountPendingError,
    AuthStore,
    EmailAlreadyExistsError,
    InvalidActivationCodeError,
    InvalidCredentialsError,
    InvalidEmailError,
    InvalidInviteError,
    InvalidResetTokenError,
    InviteRequiredError,
    MailCooldownError,
    MailDailyLimitError,
    MailQuotaExceededError,
)


class _Clock:
    def __init__(self, current: float = 1_700_000_000.0) -> None:
        self.current = current

    def __call__(self) -> float:
        return self.current

    def advance(self, seconds: float) -> None:
        self.current += seconds


def _store(tmp_path: Path, clock: _Clock) -> AuthStore:
    return AuthStore(tmp_path / "auth.sqlite3", now=clock)


def test_password_hash_and_min_length() -> None:
    with pytest.raises(PasswordValidationError):
        validate_password("short")
    hashed = hash_password("password123")
    assert hashed != "password123"
    assert verify_password("password123", hashed) is True
    assert verify_password("wrong-password", hashed) is False


def test_invite_is_one_time_expiring_and_revocable(tmp_path: Path) -> None:
    clock = _Clock()
    store = _store(tmp_path, clock)
    try:
        invite, code = store.create_invite(note="team", expires_in_seconds=60)
        assert invite.note == "team"
        assert store.list_invites()[0].id == invite.id
        assert code not in {str(item) for item in store.list_invites()}

        clock.advance(61)
        with pytest.raises(InvalidInviteError):
            store.register_user("a@example.com", "password123", code)

        _, code2 = store.create_invite(note="team2")
        store.register_user("b@example.com", "password123", code2)
        with pytest.raises(InvalidInviteError):
            store.register_user("c@example.com", "password123", code2)

        invite3, code3 = store.create_invite(note="team3")
        assert store.revoke_invite(invite3.id) is True
        assert store.revoke_invite(invite3.id) is False
        with pytest.raises(InvalidInviteError):
            store.register_user("d@example.com", "password123", code3)
    finally:
        store.close()


def test_register_requires_invite_and_rejects_duplicate_email(tmp_path: Path) -> None:
    clock = _Clock()
    store = _store(tmp_path, clock)
    try:
        with pytest.raises(InviteRequiredError):
            store.register_user("a@example.com", "password123")
        with pytest.raises(InvalidEmailError):
            store.register_user("bad-email", "password123", "x")
        _, code = store.create_invite()
        user = store.register_user("A@Example.com", "password123", code)
        assert user.email == "a@example.com"
        assert user.status == "pending"
        _, code2 = store.create_invite()
        with pytest.raises(EmailAlreadyExistsError):
            store.register_user("a@example.com", "password123", code2)
        assert store.list_invites()[0].is_available(clock()) is True
    finally:
        store.close()


def test_activation_code_expiry_attempts_and_login_status(tmp_path: Path) -> None:
    clock = _Clock()
    store = _store(tmp_path, clock)
    try:
        _, invite_code = store.create_invite()
        user = store.register_user("a@example.com", "password123", invite_code)
        with pytest.raises(AccountPendingError):
            store.authenticate("a@example.com", "password123")
        with pytest.raises(InvalidCredentialsError):
            store.authenticate("missing@example.com", "password123")
        with pytest.raises(InvalidCredentialsError):
            store.authenticate("a@example.com", "wrong")

        code = store.issue_activation_code(user.email, expires_seconds=60, max_attempts=2)
        with pytest.raises(InvalidActivationCodeError):
            store.activate_user(user.email, "wrong-code")
        active = store.activate_user(user.email, code)
        assert active.status == "active"
        with pytest.raises(InvalidActivationCodeError):
            store.activate_user(user.email, code)

        logged_in = store.authenticate("a@example.com", "password123")
        assert logged_in.last_login_at == clock()

        _, invite2 = store.create_invite()
        user2 = store.register_user("b@example.com", "password123", invite2)
        code2 = store.issue_activation_code(user2.email, expires_seconds=60, max_attempts=2)
        with pytest.raises(InvalidActivationCodeError):
            store.activate_user(user2.email, "000000")
        with pytest.raises(InvalidActivationCodeError):
            store.activate_user(user2.email, "000000")
        with pytest.raises(InvalidActivationCodeError):
            store.activate_user(user2.email, code2)

        _, invite3 = store.create_invite()
        user3 = store.register_user("c@example.com", "password123", invite3)
        code3 = store.issue_activation_code(user3.email, expires_seconds=60)
        clock.advance(61)
        with pytest.raises(InvalidActivationCodeError):
            store.activate_user(user3.email, code3)
    finally:
        store.close()


def test_reset_token_is_one_time_and_invalidates_old_tokens(tmp_path: Path) -> None:
    clock = _Clock()
    store = _store(tmp_path, clock)
    try:
        _, invite = store.create_invite()
        user = store.register_user("a@example.com", "password123", invite)
        code = store.issue_activation_code(user.email)
        store.activate_user(user.email, code)

        t1 = store.issue_reset_token(user.email, expires_seconds=60)
        t2 = store.issue_reset_token(user.email, expires_seconds=60)
        with pytest.raises(InvalidResetTokenError):
            store.reset_password(t1, "newpassword123")
        store.reset_password(t2, "newpassword123")
        with pytest.raises(InvalidCredentialsError):
            store.authenticate("a@example.com", "password123")
        assert store.authenticate("a@example.com", "newpassword123").email == "a@example.com"
        with pytest.raises(InvalidResetTokenError):
            store.reset_password(t2, "anotherpassword")
        with pytest.raises(InvalidResetTokenError):
            store.reset_password("not-a-token", "anotherpassword")

        t3 = store.issue_reset_token(user.email, expires_seconds=30)
        clock.advance(31)
        with pytest.raises(InvalidResetTokenError):
            store.reset_password(t3, "anotherpassword")
        with pytest.raises(PasswordValidationError):
            store.reset_password("not-a-token", "short")
    finally:
        store.close()


def test_mail_quota_cooldown_daily_limit_and_persistence(tmp_path: Path) -> None:
    clock = _Clock()
    path = tmp_path / "auth.sqlite3"
    store = AuthStore(path, now=clock)
    try:
        first = store.reserve_mail("a@example.com", total_limit=2, daily_limit=5)
        assert first.total_sent == 1
        assert first.total_remaining == 1
        with pytest.raises(MailCooldownError):
            store.reserve_mail("a@example.com", total_limit=2, daily_limit=5)
        clock.advance(60)
        second = store.reserve_mail("a@example.com", total_limit=2, daily_limit=5)
        assert second.total_remaining == 0
        with pytest.raises(MailQuotaExceededError) as excinfo:
            store.reserve_mail("b@example.com", total_limit=2, daily_limit=5)
        assert str(excinfo.value) == "邮件服务额度已用完，请联系管理员"
        assert store.mail_total_sent() == 2
        assert store.mail_daily_sent("a@example.com") == 2
    finally:
        store.close()

    reopened = AuthStore(path, now=clock)
    try:
        assert reopened.mail_total_sent() == 2
        assert reopened.mail_daily_sent("a@example.com") == 2
    finally:
        reopened.close()

    daily_clock = _Clock()
    daily_store = AuthStore(tmp_path / "daily.sqlite3", now=daily_clock)
    try:
        for _ in range(5):
            daily_store.reserve_mail("a@example.com", total_limit=100, daily_limit=5)
            daily_clock.advance(60)
        with pytest.raises(MailDailyLimitError):
            daily_store.reserve_mail("a@example.com", total_limit=100, daily_limit=5)
    finally:
        daily_store.close()
