"""认证数据存储：用户、邀请码、验证码/重置令牌与邮件配额（SQLite）。"""

from __future__ import annotations

import sqlite3
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from prizm.auth.security import (
    generate_activation_code,
    generate_invite_code,
    generate_reset_token,
    hash_code,
    hash_password,
    hash_verification_code,
    validate_password,
    verify_password,
    verify_verification_code,
)

USER_STATUS_PENDING = "pending"
USER_STATUS_ACTIVE = "active"

PURPOSE_REGISTER = "register"
PURPOSE_RESET = "reset"

DEFAULT_ACTIVATION_TTL_SECONDS = 15 * 60
DEFAULT_ACTIVATION_MAX_ATTEMPTS = 5
DEFAULT_RESET_TTL_SECONDS = 30 * 60
DEFAULT_MAIL_COOLDOWN_SECONDS = 60
DEFAULT_MAIL_DAILY_LIMIT = 5

_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY,
    email TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending', 'active')),
    created_at REAL NOT NULL,
    last_login_at REAL
);

CREATE TABLE IF NOT EXISTS invite_codes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code_hash TEXT NOT NULL UNIQUE,
    note TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    expires_at REAL,
    used_by TEXT,
    used_at REAL,
    revoked_at REAL
);

CREATE TABLE IF NOT EXISTS verification_codes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    email TEXT NOT NULL,
    purpose TEXT NOT NULL CHECK (purpose IN ('register', 'reset')),
    code_hash TEXT NOT NULL,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 5,
    used_at REAL,
    invalidated_at REAL
);

CREATE INDEX IF NOT EXISTS idx_verification_email_purpose
    ON verification_codes(email, purpose, id DESC);

CREATE TABLE IF NOT EXISTS pending_registrations (
    email TEXT PRIMARY KEY,
    password_hash TEXT NOT NULL,
    invite_code_hash TEXT NOT NULL,
    code_hash TEXT NOT NULL,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 5
);

CREATE TABLE IF NOT EXISTS mail_usage (
    scope TEXT NOT NULL,
    day TEXT NOT NULL DEFAULT '',
    sent INTEGER NOT NULL DEFAULT 0,
    last_sent_at REAL,
    PRIMARY KEY (scope, day)
);
"""


class AuthError(Exception):
    """认证领域错误基类。"""


class InvalidEmailError(AuthError):
    """邮箱格式不合法。"""


class EmailAlreadyExistsError(AuthError):
    """邮箱已注册。"""


class UserNotFoundError(AuthError):
    """用户不存在。"""


class InviteRequiredError(AuthError):
    """注册必须提供邀请码。"""


class InvalidInviteError(AuthError):
    """邀请码不存在、已使用、已吊销或已过期。"""


class InvalidCredentialsError(AuthError):
    """邮箱或密码错误（不区分二者）。"""


class AccountPendingError(AuthError):
    """账号尚未完成邮箱激活。"""


class InvalidActivationCodeError(AuthError):
    """验证码无效、已过期或尝试次数用尽。"""


class RegistrationMismatchError(AuthError):
    """注册信息（密码或邀请码）与获取验证码时的快照不一致。"""


class InvalidResetTokenError(AuthError):
    """重置令牌无效、已使用或已过期。"""


class MailQuotaExceededError(AuthError):
    """邮件总额度已用完。"""


class MailCooldownError(AuthError):
    """同一邮箱发送冷却中。"""


class MailDailyLimitError(AuthError):
    """同一邮箱今日发送次数已达上限。"""


@dataclass(frozen=True, slots=True)
class User:
    id: str
    email: str
    status: str
    created_at: float
    last_login_at: float | None

    @property
    def is_active(self) -> bool:
        return self.status == USER_STATUS_ACTIVE


@dataclass(frozen=True, slots=True)
class InviteCode:
    id: int
    note: str
    created_at: float
    expires_at: float | None
    used_by: str | None
    used_at: float | None
    revoked_at: float | None

    def is_used(self) -> bool:
        return self.used_at is not None

    def is_revoked(self) -> bool:
        return self.revoked_at is not None

    def is_expired(self, now: float) -> bool:
        return self.expires_at is not None and self.expires_at <= now

    def is_available(self, now: float) -> bool:
        return not self.is_used() and not self.is_revoked() and not self.is_expired(now)


@dataclass(frozen=True, slots=True)
class MailReservation:
    total_sent: int
    total_remaining: int
    email_daily_sent: int


def normalize_email(email: str) -> str:
    value = (email or "").strip().lower()
    if not value or any(char.isspace() for char in value):
        raise InvalidEmailError("邮箱格式不正确")
    local, sep, domain = value.partition("@")
    if not sep or not local or not domain or "." not in domain or value.count("@") != 1:
        raise InvalidEmailError("邮箱格式不正确")
    return value


def _day_key(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp).date().isoformat()


def _row_to_user(row: sqlite3.Row) -> User:
    return User(
        id=str(row["id"]),
        email=str(row["email"]),
        status=str(row["status"]),
        created_at=float(row["created_at"]),
        last_login_at=(
            float(row["last_login_at"]) if row["last_login_at"] is not None else None
        ),
    )


def _row_to_invite(row: sqlite3.Row) -> InviteCode:
    return InviteCode(
        id=int(row["id"]),
        note=str(row["note"]),
        created_at=float(row["created_at"]),
        expires_at=float(row["expires_at"]) if row["expires_at"] is not None else None,
        used_by=str(row["used_by"]) if row["used_by"] is not None else None,
        used_at=float(row["used_at"]) if row["used_at"] is not None else None,
        revoked_at=float(row["revoked_at"]) if row["revoked_at"] is not None else None,
    )


class AuthStore:
    """认证数据的 SQLite 仓库；线程安全，单进程部署使用。"""

    def __init__(
        self,
        path: str | Path,
        *,
        now: Callable[[], float] | None = None,
    ) -> None:
        self._path = Path(path)
        self._now = now or time.time
        self._lock = threading.RLock()
        if str(self._path) != ":memory:":
            self._path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(
            self._path,
            timeout=30,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.executescript(_SCHEMA)
            self._conn.commit()

    @property
    def path(self) -> Path:
        return self._path

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> AuthStore:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def _now_or(self, now: float | None) -> float:
        return self._now() if now is None else float(now)

    # ---- 用户与注册 ----

    def create_invite(
        self,
        *,
        note: str = "",
        expires_at: float | None = None,
        expires_in_seconds: int | None = None,
        now: float | None = None,
    ) -> tuple[InviteCode, str]:
        timestamp = self._now_or(now)
        if expires_in_seconds is not None:
            if expires_in_seconds <= 0:
                raise ValueError("expires_in_seconds 必须大于 0")
            expires_at = timestamp + expires_in_seconds
        code = generate_invite_code()
        code_hash = hash_code(code)
        with self._lock, self._conn:
            cursor = self._conn.execute(
                """
                INSERT INTO invite_codes (code_hash, note, created_at, expires_at)
                VALUES (?, ?, ?, ?)
                """,
                (code_hash, note.strip(), timestamp, expires_at),
            )
            row = self._conn.execute(
                "SELECT * FROM invite_codes WHERE id = ?",
                (int(cursor.lastrowid or 0),),
            ).fetchone()
        assert row is not None
        return _row_to_invite(row), code

    def list_invites(self) -> tuple[InviteCode, ...]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM invite_codes ORDER BY id DESC"
            ).fetchall()
        return tuple(_row_to_invite(row) for row in rows)

    def revoke_invite(self, invite_id: int, *, now: float | None = None) -> bool:
        timestamp = self._now_or(now)
        with self._lock, self._conn:
            cursor = self._conn.execute(
                """
                UPDATE invite_codes
                SET revoked_at = ?
                WHERE id = ? AND used_at IS NULL AND revoked_at IS NULL
                """,
                (timestamp, invite_id),
            )
            return cursor.rowcount > 0

    def _available_invite(
        self,
        conn: sqlite3.Connection,
        code: str,
        now: float,
    ) -> InviteCode:
        row = conn.execute(
            "SELECT * FROM invite_codes WHERE code_hash = ?",
            (hash_code(code),),
        ).fetchone()
        if row is None:
            raise InvalidInviteError("邀请码无效或已过期")
        invite = _row_to_invite(row)
        if not invite.is_available(now):
            raise InvalidInviteError("邀请码无效或已过期")
        return invite

    def validate_invite(self, code: str, *, now: float | None = None) -> InviteCode:
        timestamp = self._now_or(now)
        with self._lock:
            return self._available_invite(self._conn, (code or "").strip(), timestamp)

    def _consume_invite(
        self,
        conn: sqlite3.Connection,
        code: str,
        *,
        user_id: str,
        now: float,
    ) -> None:
        invite = self._available_invite(conn, code, now)
        conn.execute(
            "UPDATE invite_codes SET used_by = ?, used_at = ? WHERE id = ?",
            (user_id, now, invite.id),
        )

    # ---- 分步注册: 先发验证码, 全部校验通过后创建 active 用户并消耗邀请码 ----

    def issue_registration_code(
        self,
        email: str,
        password: str,
        invite_code: str | None = None,
        *,
        invite_required: bool = True,
        expires_seconds: int = DEFAULT_ACTIVATION_TTL_SECONDS,
        max_attempts: int = DEFAULT_ACTIVATION_MAX_ATTEMPTS,
        now: float | None = None,
    ) -> str:
        normalized = normalize_email(email)
        if expires_seconds <= 0:
            raise ValueError("expires_seconds 必须大于 0")
        if max_attempts <= 0:
            raise ValueError("max_attempts 必须大于 0")
        password_hash = hash_password(password)
        invite = (invite_code or "").strip()
        if invite_required and not invite:
            raise InviteRequiredError("注册需要邀请码")
        timestamp = self._now_or(now)
        code = generate_activation_code()
        code_hash = hash_verification_code(code)
        invite_hash = hash_code(invite)
        with self._lock, self._conn:
            existing = self._conn.execute(
                "SELECT 1 FROM users WHERE email = ?",
                (normalized,),
            ).fetchone()
            if existing is not None:
                raise EmailAlreadyExistsError("该邮箱已注册")
            if invite_required:
                self._available_invite(self._conn, invite, timestamp)
            self._conn.execute(
                """
                INSERT INTO pending_registrations (
                    email, password_hash, invite_code_hash, code_hash,
                    created_at, expires_at, attempts, max_attempts
                ) VALUES (?, ?, ?, ?, ?, ?, 0, ?)
                ON CONFLICT(email) DO UPDATE SET
                    password_hash = excluded.password_hash,
                    invite_code_hash = excluded.invite_code_hash,
                    code_hash = excluded.code_hash,
                    created_at = excluded.created_at,
                    expires_at = excluded.expires_at,
                    attempts = 0,
                    max_attempts = excluded.max_attempts
                """,
                (
                    normalized,
                    password_hash,
                    invite_hash,
                    code_hash,
                    timestamp,
                    timestamp + expires_seconds,
                    max_attempts,
                ),
            )
        return code

    def complete_registration(
        self,
        email: str,
        password: str,
        invite_code: str | None,
        code: str,
        *,
        invite_required: bool = True,
        now: float | None = None,
    ) -> User:
        normalized = normalize_email(email)
        timestamp = self._now_or(now)
        invite = (invite_code or "").strip()
        if invite_required and not invite:
            raise InviteRequiredError("注册需要邀请码")
        user_id = uuid.uuid4().hex
        with self._lock, self._conn:
            pending = self._conn.execute(
                "SELECT * FROM pending_registrations WHERE email = ?",
                (normalized,),
            ).fetchone()
            if pending is None:
                raise InvalidActivationCodeError("验证码无效或已过期")
            if not verify_password(password, str(pending["password_hash"])):
                raise RegistrationMismatchError("注册信息已变更，请重新获取验证码")
            if hash_code(invite) != str(pending["invite_code_hash"]):
                raise RegistrationMismatchError("注册信息已变更，请重新获取验证码")
            expires_at = float(pending["expires_at"])
            attempts = int(pending["attempts"])
            max_attempts = int(pending["max_attempts"])
            if expires_at <= timestamp or attempts >= max_attempts:
                self._conn.execute(
                    "DELETE FROM pending_registrations WHERE email = ?",
                    (normalized,),
                )
                self._conn.commit()
                raise InvalidActivationCodeError("验证码无效或已过期")
            if not verify_verification_code((code or "").strip(), str(pending["code_hash"])):
                attempts += 1
                if attempts >= max_attempts:
                    self._conn.execute(
                        "DELETE FROM pending_registrations WHERE email = ?",
                        (normalized,),
                    )
                else:
                    self._conn.execute(
                        "UPDATE pending_registrations SET attempts = ? WHERE email = ?",
                        (attempts, normalized),
                    )
                self._conn.commit()
                raise InvalidActivationCodeError("验证码无效或已过期")
            existing = self._conn.execute(
                "SELECT 1 FROM users WHERE email = ?",
                (normalized,),
            ).fetchone()
            if existing is not None:
                self._conn.execute(
                    "DELETE FROM pending_registrations WHERE email = ?",
                    (normalized,),
                )
                self._conn.commit()
                raise EmailAlreadyExistsError("该邮箱已注册")
            if invite_required:
                self._consume_invite(
                    self._conn,
                    invite,
                    user_id=user_id,
                    now=timestamp,
                )
            self._conn.execute(
                """
                INSERT INTO users (id, email, password_hash, status, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    user_id,
                    normalized,
                    str(pending["password_hash"]),
                    USER_STATUS_ACTIVE,
                    timestamp,
                ),
            )
            self._conn.execute(
                "DELETE FROM pending_registrations WHERE email = ?",
                (normalized,),
            )
            row = self._conn.execute(
                "SELECT * FROM users WHERE id = ?",
                (user_id,),
            ).fetchone()
        assert row is not None
        return _row_to_user(row)

    def register_user(
        self,
        email: str,
        password: str,
        invite_code: str | None = None,
        *,
        invite_required: bool = True,
        now: float | None = None,
    ) -> User:
        normalized = normalize_email(email)
        validate_password(password)
        if invite_required and not (invite_code or "").strip():
            raise InviteRequiredError("注册需要邀请码")
        timestamp = self._now_or(now)
        user_id = uuid.uuid4().hex
        password_hash = hash_password(password)
        with self._lock, self._conn:
            existing = self._conn.execute(
                "SELECT 1 FROM users WHERE email = ?",
                (normalized,),
            ).fetchone()
            if existing is not None:
                raise EmailAlreadyExistsError("该邮箱已注册")
            if invite_required:
                self._consume_invite(
                    self._conn,
                    (invite_code or "").strip(),
                    user_id=user_id,
                    now=timestamp,
                )
            self._conn.execute(
                """
                INSERT INTO users (id, email, password_hash, status, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (user_id, normalized, password_hash, USER_STATUS_PENDING, timestamp),
            )
            row = self._conn.execute(
                "SELECT * FROM users WHERE id = ?",
                (user_id,),
            ).fetchone()
        assert row is not None
        return _row_to_user(row)

    def get_user(self, email: str) -> User | None:
        try:
            normalized = normalize_email(email)
        except InvalidEmailError:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM users WHERE email = ?",
                (normalized,),
            ).fetchone()
        return _row_to_user(row) if row is not None else None

    def get_user_by_id(self, user_id: str) -> User | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM users WHERE id = ?",
                (user_id,),
            ).fetchone()
        return _row_to_user(row) if row is not None else None

    def authenticate(
        self,
        email: str,
        password: str,
        *,
        now: float | None = None,
    ) -> User:
        row_user = self.get_user(email)
        if row_user is None:
            raise InvalidCredentialsError("邮箱或密码错误")
        with self._lock:
            row = self._conn.execute(
                "SELECT password_hash FROM users WHERE id = ?",
                (row_user.id,),
            ).fetchone()
        if row is None or not verify_password(password, str(row["password_hash"])):
            raise InvalidCredentialsError("邮箱或密码错误")
        if row_user.status != USER_STATUS_ACTIVE:
            raise AccountPendingError("账号尚未激活，请先完成邮箱激活")
        timestamp = self._now_or(now)
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE users SET last_login_at = ? WHERE id = ?",
                (timestamp, row_user.id),
            )
        updated = self.get_user_by_id(row_user.id)
        assert updated is not None
        return updated

    # ---- 激活码 ----

    def issue_activation_code(
        self,
        email: str,
        *,
        expires_seconds: int = DEFAULT_ACTIVATION_TTL_SECONDS,
        max_attempts: int = DEFAULT_ACTIVATION_MAX_ATTEMPTS,
        now: float | None = None,
    ) -> str:
        normalized = normalize_email(email)
        if expires_seconds <= 0:
            raise ValueError("expires_seconds 必须大于 0")
        if max_attempts <= 0:
            raise ValueError("max_attempts 必须大于 0")
        timestamp = self._now_or(now)
        code = generate_activation_code()
        code_hash = hash_verification_code(code)
        with self._lock, self._conn:
            user = self._conn.execute(
                "SELECT 1 FROM users WHERE email = ?",
                (normalized,),
            ).fetchone()
            if user is None:
                raise UserNotFoundError("用户不存在")
            self._conn.execute(
                """
                UPDATE verification_codes
                SET invalidated_at = ?
                WHERE email = ? AND purpose = ? AND used_at IS NULL AND invalidated_at IS NULL
                """,
                (timestamp, normalized, PURPOSE_REGISTER),
            )
            self._conn.execute(
                """
                INSERT INTO verification_codes (
                    email, purpose, code_hash, created_at, expires_at, max_attempts
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    normalized,
                    PURPOSE_REGISTER,
                    code_hash,
                    timestamp,
                    timestamp + expires_seconds,
                    max_attempts,
                ),
            )
        return code

    def activate_user(
        self,
        email: str,
        code: str,
        *,
        now: float | None = None,
    ) -> User:
        normalized = normalize_email(email)
        timestamp = self._now_or(now)
        with self._lock, self._conn:
            row = self._conn.execute(
                """
                SELECT * FROM verification_codes
                WHERE email = ? AND purpose = ? AND used_at IS NULL AND invalidated_at IS NULL
                ORDER BY id DESC LIMIT 1
                """,
                (normalized, PURPOSE_REGISTER),
            ).fetchone()
            if row is None:
                raise InvalidActivationCodeError("激活码无效或已过期")
            if float(row["expires_at"]) <= timestamp:
                self._conn.execute(
                    "UPDATE verification_codes SET invalidated_at = ? WHERE id = ?",
                    (timestamp, int(row["id"])),
                )
                self._conn.commit()
                raise InvalidActivationCodeError("激活码无效或已过期")
            attempts = int(row["attempts"])
            max_attempts = int(row["max_attempts"])
            if attempts >= max_attempts:
                self._conn.execute(
                    "UPDATE verification_codes SET invalidated_at = ? WHERE id = ?",
                    (timestamp, int(row["id"])),
                )
                self._conn.commit()
                raise InvalidActivationCodeError("激活码无效或已过期")
            if not verify_verification_code(code.strip(), str(row["code_hash"])):
                attempts += 1
                self._conn.execute(
                    """
                    UPDATE verification_codes
                    SET attempts = ?,
                        invalidated_at = CASE WHEN ? >= max_attempts THEN ? ELSE invalidated_at END
                    WHERE id = ?
                    """,
                    (attempts, attempts, timestamp, int(row["id"])),
                )
                self._conn.commit()
                raise InvalidActivationCodeError("激活码无效或已过期")
            user_row = self._conn.execute(
                "SELECT * FROM users WHERE email = ?",
                (normalized,),
            ).fetchone()
            if user_row is None or str(user_row["status"]) != USER_STATUS_PENDING:
                raise InvalidActivationCodeError("激活码无效或已过期")
            self._conn.execute(
                "UPDATE verification_codes SET used_at = ? WHERE id = ?",
                (timestamp, int(row["id"])),
            )
            self._conn.execute(
                "UPDATE users SET status = ? WHERE id = ?",
                (USER_STATUS_ACTIVE, str(user_row["id"])),
            )
            updated = self._conn.execute(
                "SELECT * FROM users WHERE id = ?",
                (str(user_row["id"]),),
            ).fetchone()
        assert updated is not None
        return _row_to_user(updated)

    # ---- 密码重置 ----

    def issue_reset_token(
        self,
        email: str,
        *,
        expires_seconds: int = DEFAULT_RESET_TTL_SECONDS,
        now: float | None = None,
    ) -> str:
        normalized = normalize_email(email)
        if expires_seconds <= 0:
            raise ValueError("expires_seconds 必须大于 0")
        timestamp = self._now_or(now)
        token = generate_reset_token()
        with self._lock, self._conn:
            user = self._conn.execute(
                "SELECT 1 FROM users WHERE email = ?",
                (normalized,),
            ).fetchone()
            if user is None:
                raise UserNotFoundError("用户不存在")
            self._conn.execute(
                """
                UPDATE verification_codes
                SET invalidated_at = ?
                WHERE email = ? AND purpose = ? AND used_at IS NULL AND invalidated_at IS NULL
                """,
                (timestamp, normalized, PURPOSE_RESET),
            )
            self._conn.execute(
                """
                INSERT INTO verification_codes (
                    email, purpose, code_hash, created_at, expires_at, max_attempts
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    normalized,
                    PURPOSE_RESET,
                    hash_code(token),
                    timestamp,
                    timestamp + expires_seconds,
                    DEFAULT_ACTIVATION_MAX_ATTEMPTS,
                ),
            )
        return token

    def reset_password(
        self,
        token: str,
        new_password: str,
        *,
        now: float | None = None,
    ) -> User:
        validate_password(new_password)
        timestamp = self._now_or(now)
        token_hash = hash_code(token.strip())
        new_hash = hash_password(new_password)
        with self._lock, self._conn:
            row = self._conn.execute(
                """
                SELECT * FROM verification_codes
                WHERE purpose = ? AND code_hash = ?
                  AND used_at IS NULL AND invalidated_at IS NULL
                ORDER BY id DESC LIMIT 1
                """,
                (PURPOSE_RESET, token_hash),
            ).fetchone()
            if row is None or float(row["expires_at"]) <= timestamp:
                if row is not None:
                    self._conn.execute(
                        "UPDATE verification_codes SET invalidated_at = ? WHERE id = ?",
                        (timestamp, int(row["id"])),
                    )
                    self._conn.commit()
                raise InvalidResetTokenError("重置链接无效或已过期")
            email = str(row["email"])
            user_row = self._conn.execute(
                "SELECT * FROM users WHERE email = ?",
                (email,),
            ).fetchone()
            if user_row is None or str(user_row["status"]) != USER_STATUS_ACTIVE:
                raise InvalidResetTokenError("重置链接无效或已过期")
            self._conn.execute(
                "UPDATE users SET password_hash = ? WHERE id = ?",
                (new_hash, str(user_row["id"])),
            )
            self._conn.execute(
                "UPDATE verification_codes SET used_at = ? WHERE id = ?",
                (timestamp, int(row["id"])),
            )
            self._conn.execute(
                """
                UPDATE verification_codes
                SET invalidated_at = ?
                WHERE email = ? AND purpose = ?
                  AND used_at IS NULL AND invalidated_at IS NULL
                """,
                (timestamp, email, PURPOSE_RESET),
            )
            updated = self._conn.execute(
                "SELECT * FROM users WHERE id = ?",
                (str(user_row["id"]),),
            ).fetchone()
        assert updated is not None
        return _row_to_user(updated)

    # ---- 邮件配额 ----

    def reserve_mail(
        self,
        email: str,
        *,
        total_limit: int,
        daily_limit: int = DEFAULT_MAIL_DAILY_LIMIT,
        cooldown_seconds: int = DEFAULT_MAIL_COOLDOWN_SECONDS,
        now: float | None = None,
    ) -> MailReservation:
        """发送前原子占用邮件额度；失败也计数，因此只增不减。"""
        if total_limit < 0:
            raise ValueError("total_limit 必须是非负整数")
        if daily_limit <= 0:
            raise ValueError("daily_limit 必须大于 0")
        if cooldown_seconds < 0:
            raise ValueError("cooldown_seconds 必须是非负整数")
        normalized = normalize_email(email)
        timestamp = self._now_or(now)
        day = _day_key(timestamp)
        with self._lock, self._conn:
            total_row = self._conn.execute(
                "SELECT sent FROM mail_usage WHERE scope = 'total' AND day = ''"
            ).fetchone()
            total_sent = int(total_row["sent"]) if total_row is not None else 0
            if total_sent >= total_limit:
                raise MailQuotaExceededError("邮件服务额度已用完，请联系管理员")
            last_row = self._conn.execute(
                "SELECT MAX(last_sent_at) AS last_sent FROM mail_usage WHERE scope = ?",
                (f"email:{normalized}",),
            ).fetchone()
            last_sent = (
                float(last_row["last_sent"])
                if last_row is not None and last_row["last_sent"] is not None
                else None
            )
            day_row = self._conn.execute(
                "SELECT sent FROM mail_usage WHERE scope = ? AND day = ?",
                (f"email:{normalized}", day),
            ).fetchone()
            email_daily_sent = int(day_row["sent"]) if day_row is not None else 0
            if email_daily_sent >= daily_limit:
                raise MailDailyLimitError("该邮箱今日邮件发送次数已达上限")
            if last_sent is not None and timestamp - last_sent < cooldown_seconds:
                raise MailCooldownError("邮件发送过于频繁，请稍后再试")
            self._conn.execute(
                """
                INSERT INTO mail_usage (scope, day, sent, last_sent_at)
                VALUES ('total', '', 1, NULL)
                ON CONFLICT(scope, day) DO UPDATE SET sent = sent + 1
                """
            )
            self._conn.execute(
                """
                INSERT INTO mail_usage (scope, day, sent, last_sent_at)
                VALUES (?, ?, 1, ?)
                ON CONFLICT(scope, day) DO UPDATE SET
                    sent = sent + 1,
                    last_sent_at = excluded.last_sent_at
                """,
                (f"email:{normalized}", day, timestamp),
            )
            total_sent += 1
            email_daily_sent += 1
        return MailReservation(
            total_sent=total_sent,
            total_remaining=max(0, total_limit - total_sent),
            email_daily_sent=email_daily_sent,
        )

    def mail_total_sent(self) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT sent FROM mail_usage WHERE scope = 'total' AND day = ''"
            ).fetchone()
        return int(row["sent"]) if row is not None else 0

    def mail_daily_sent(self, email: str, *, now: float | None = None) -> int:
        normalized = normalize_email(email)
        day = _day_key(self._now_or(now))
        with self._lock:
            row = self._conn.execute(
                "SELECT sent FROM mail_usage WHERE scope = ? AND day = ?",
                (f"email:{normalized}", day),
            ).fetchone()
        return int(row["sent"]) if row is not None else 0


__all__ = [
    "DEFAULT_ACTIVATION_MAX_ATTEMPTS",
    "DEFAULT_ACTIVATION_TTL_SECONDS",
    "DEFAULT_MAIL_COOLDOWN_SECONDS",
    "DEFAULT_MAIL_DAILY_LIMIT",
    "DEFAULT_RESET_TTL_SECONDS",
    "PURPOSE_REGISTER",
    "PURPOSE_RESET",
    "USER_STATUS_ACTIVE",
    "USER_STATUS_PENDING",
    "AccountPendingError",
    "AuthError",
    "AuthStore",
    "EmailAlreadyExistsError",
    "InvalidActivationCodeError",
    "InvalidCredentialsError",
    "InvalidEmailError",
    "InvalidInviteError",
    "InvalidResetTokenError",
    "InviteCode",
    "InviteRequiredError",
    "MailCooldownError",
    "MailDailyLimitError",
    "MailQuotaExceededError",
    "MailReservation",
    "RegistrationMismatchError",
    "User",
    "UserNotFoundError",
    "normalize_email",
]
