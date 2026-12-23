"""认证服务流程单测：注册 -> 激活 -> 登录 -> 找回/重置，含防枚举与限流。"""

from __future__ import annotations

from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

from prizm.auth.ratelimit import SlidingWindowLimiter
from prizm.auth.routes import register_auth_routes
from prizm.auth.service import AuthService
from prizm.auth.store import (
    AccountPendingError,
    AuthStore,
    InvalidActivationCodeError,
    InvalidCredentialsError,
    InvalidInviteError,
)


class _FakeMailer:
    def __init__(self) -> None:
        self.activations: list[tuple[str, str]] = []
        self.resets: list[tuple[str, str]] = []

    def send_activation_code(self, email: str, code: str) -> None:
        self.activations.append((email, code))

    def send_reset_link(self, email: str, link: str) -> None:
        self.resets.append((email, link))


def _service(tmp_path: Path) -> tuple[AuthService, AuthStore, _FakeMailer]:
    store = AuthStore(tmp_path / "auth.sqlite3")
    mailer = _FakeMailer()
    return AuthService(store, mailer=mailer), store, mailer


def test_register_activate_login_and_reset_flow(tmp_path: Path) -> None:
    service, store, mailer = _service(tmp_path)
    try:
        invite, invite_code = store.create_invite()
        assert invite.is_available(0.0) is True
        user = service.register("a@example.com", "password123", invite_code)
        assert user.status == "pending"
        assert mailer.activations[0][0] == "a@example.com"
        activation_code = mailer.activations[0][1]
        with pytest.raises(AccountPendingError):
            service.login("a@example.com", "password123")
        with pytest.raises(InvalidInviteError):
            service.register("b@example.com", "password123", invite_code)

        assert service.activate("a@example.com", activation_code).status == "active"
        with pytest.raises(InvalidActivationCodeError):
            service.activate("a@example.com", activation_code)
        assert service.login("a@example.com", "password123").email == "a@example.com"
        with pytest.raises(InvalidCredentialsError):
            service.login("a@example.com", "wrong-password")

        assert service.request_password_reset("a@example.com", base_url="https://p.example") is True
        assert len(mailer.resets) == 1
        reset_link = mailer.resets[0][1]
        token = parse_qs(urlparse(reset_link).query)["token"][0]
        service.reset_password(token, "newpassword123")
        assert service.login("a@example.com", "newpassword123").email == "a@example.com"
        with pytest.raises(InvalidCredentialsError):
            service.login("a@example.com", "password123")
    finally:
        store.close()


def test_password_reset_does_not_leak_unregistered_or_pending_email(tmp_path: Path) -> None:
    service, store, mailer = _service(tmp_path)
    try:
        assert service.request_password_reset("missing@example.com") is True
        assert mailer.resets == []
        _, code = store.create_invite()
        service.register("pending@example.com", "password123", code)
        assert service.request_password_reset("pending@example.com") is True
        assert mailer.resets == []
    finally:
        store.close()


def test_register_route_activate_and_reset_pages(tmp_path: Path) -> None:
    service, store, mailer = _service(tmp_path)
    try:
        _, invite_code = store.create_invite()
        app = FastAPI()
        register_auth_routes(
            app,
            service_provider=lambda: service,
            limiter=SlidingWindowLimiter(100, 60),
        )
        client = TestClient(app)

        page = client.get("/register")
        assert page.status_code == 200
        assert "请勿上传包含敏感个人信息或商业机密的数据" in page.text

        response = client.post(
            "/register",
            data={
                "email": "a@example.com",
                "password": "password123",
                "invite_code": invite_code,
            },
        )
        assert response.status_code == 200
        assert "注册成功" in response.text
        activation_code = mailer.activations[0][1]

        response = client.post(
            "/activate",
            data={"email": "a@example.com", "code": activation_code},
        )
        assert response.status_code == 200
        assert "激活成功" in response.text

        response = client.post(
            "/register",
            data={
                "email": "b@example.com",
                "password": "password123",
                "invite_code": invite_code,
            },
        )
        assert response.status_code == 400
        assert "邀请码无效或已过期" in response.text

        response = client.post("/forgot-password", data={"email": "a@example.com"})
        assert response.status_code == 200
        assert "已发送重置邮件" in response.text
        token = parse_qs(urlparse(mailer.resets[0][1]).query)["token"][0]

        response = client.get(f"/reset?token={token}")
        assert response.status_code == 200
        response = client.post(
            "/reset",
            data={"token": token, "password": "newpassword123"},
        )
        assert response.status_code == 200
        assert "重置成功" in response.text
        assert service.login("a@example.com", "newpassword123").email == "a@example.com"
    finally:
        store.close()


def test_auth_routes_ip_rate_limit(tmp_path: Path) -> None:
    service, store, _ = _service(tmp_path)
    try:
        app = FastAPI()
        register_auth_routes(
            app,
            service_provider=lambda: service,
            limiter=SlidingWindowLimiter(2, 60),
        )
        client = TestClient(app)
        assert client.post("/forgot-password", data={"email": "a@example.com"}).status_code == 200
        assert client.post("/forgot-password", data={"email": "b@example.com"}).status_code == 200
        limited = client.post("/forgot-password", data={"email": "c@example.com"})
        assert limited.status_code == 429
        assert "请求过于频繁" in limited.text
    finally:
        store.close()


def test_sliding_window_limiter_resets_after_window() -> None:
    clock = {"now": 0.0}
    limiter = SlidingWindowLimiter(2, 10, now=lambda: clock["now"])
    assert limiter.allow("ip") is True
    assert limiter.allow("ip") is True
    assert limiter.allow("ip") is False
    clock["now"] = 11.0
    assert limiter.allow("ip") is True


def test_auth_routes_are_prioritized_over_catch_all(tmp_path: Path) -> None:
    from fastapi.responses import HTMLResponse

    service, store, _ = _service(tmp_path)
    try:
        app = FastAPI()

        @app.get("/{full_path:path}", response_class=HTMLResponse)
        async def catch_all(full_path: str) -> str:
            return "SPA_CATCH_ALL"

        register_auth_routes(
            app,
            service_provider=lambda: service,
            limiter=SlidingWindowLimiter(100, 60),
        )
        client = TestClient(app)
        response = client.get("/register")
        assert response.status_code == 200
        assert "SPA_CATCH_ALL" not in response.text
        assert "注册 Prizm" in response.text
        assert client.get("/unknown").text == "SPA_CATCH_ALL"
    finally:
        store.close()
