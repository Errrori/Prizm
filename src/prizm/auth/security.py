"""认证安全原语：密码哈希、验证码/令牌生成与摘要。"""

from __future__ import annotations

import hashlib
import secrets

import bcrypt

MIN_PASSWORD_LENGTH = 8


class PasswordValidationError(ValueError):
    """密码不满足最小长度要求。"""


def validate_password(password: str) -> None:
    if not isinstance(password, str) or len(password) < MIN_PASSWORD_LENGTH:
        raise PasswordValidationError(f"密码长度不能少于 {MIN_PASSWORD_LENGTH} 位")


def hash_password(password: str) -> str:
    validate_password(password)
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def verify_password(password: str, password_hash: str) -> bool:
    if not password or not password_hash:
        return False
    try:
        return bcrypt.checkpw(password.encode("utf-8"), password_hash.encode("utf-8"))
    except (ValueError, TypeError):
        return False


def hash_code(code: str) -> str:
    """高熵邀请码/重置令牌的不可逆摘要（用于按摘要精确查找）。"""
    return hashlib.sha256(code.encode("utf-8")).hexdigest()


def hash_verification_code(code: str) -> str:
    """短验证码使用 bcrypt，避免库泄露后被直接枚举。"""
    return bcrypt.hashpw(code.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def verify_verification_code(code: str, code_hash: str) -> bool:
    try:
        return bcrypt.checkpw(code.encode("utf-8"), code_hash.encode("utf-8"))
    except (ValueError, TypeError):
        return False


def generate_invite_code() -> str:
    return secrets.token_urlsafe(24)


def generate_activation_code() -> str:
    return f"{secrets.randbelow(1_000_000):06d}"


def generate_reset_token() -> str:
    return secrets.token_urlsafe(32)
