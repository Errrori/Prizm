"""认证业务流程单测：分步注册、验证码、登录、找回/重置与页面路由。"""

from __future__ import annotations

from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse
from starlette.testclient import TestClient

from prizm.auth.ratelimit import SlidingWindowLimiter
from prizm.auth.routes import register_auth_routes
from prizm.auth.security import PasswordValidationError
from prizm.auth.service import AuthService
from prizm.auth.store import (
    AuthStore,
    EmailAlreadyExistsError,
    InvalidActivationCodeError,
    InvalidCredentialsError,
    InvalidEmailError,
    InvalidInviteError,
    InviteRequiredError,
    MailCooldownError,
    RegistrationMismatchError,
    User,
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


def _complete_user(
    service: AuthService,
    store: AuthStore,
    mailer: _FakeMailer,
    email: str,
    password: str,
) -> User:
    _, invite_code = store.create_invite()
    service.send_registration_code(email, password, invite_code)
    code = mailer.activations[-1][1]
    return service.complete_registration(email, password, invite_code, code)


def test_register_confirm_send_code_complete_login_and_reset_flow(tmp_path: Path) -> None:
    service, store, mailer = _service(tmp_path)
    try:
        _, invite_code = store.create_invite()
        service.validate_registration("a@example.com", "password123", invite_code)
        assert store.get_user("a@example.com") is None
        assert store.list_invites()[0].used_at is None

        service.send_registration_code("a@example.com", "password123", invite_code)
        assert mailer.activations[0][0] == "a@example.com"
        activation_code = mailer.activations[0][1]
        assert store.get_user("a@example.com") is None
        assert store.list_invites()[0].used_at is None

        with pytest.raises(InvalidCredentialsError):
            service.login("a@example.com", "password123")
        with pytest.raises(InvalidActivationCodeError):
            service.complete_registration(
                "a@example.com",
                "password123",
                invite_code,
                "000000",
            )
        assert store.get_user("a@example.com") is None

        user = service.complete_registration(
            "a@example.com",
            "password123",
            invite_code,
            activation_code,
        )
        assert user.status == "active"
        assert store.get_user("a@example.com") is not None
        assert store.list_invites()[0].used_at is not None
        with pytest.raises(InvalidInviteError):
            service.validate_registration("b@example.com", "password123", invite_code)

        assert service.login("a@example.com", "password123").email == "a@example.com"
        with pytest.raises(InvalidCredentialsError):
            service.login("a@example.com", "wrong-password")

        service.request_password_reset("a@example.com", base_url="https://example.com")
        link = mailer.resets[0][1]
        token = parse_qs(urlparse(link).query)["token"][0]
        user = service.reset_password(token, "newpassword123")
        assert service.login("a@example.com", "newpassword123").email == user.email
        with pytest.raises(InvalidCredentialsError):
            service.login("a@example.com", "password123")
    finally:
        store.close()


def test_validate_registration_errors(tmp_path: Path) -> None:
    service, store, mailer = _service(tmp_path)
    try:
        _, invite_code = store.create_invite()
        with pytest.raises(InviteRequiredError):
            service.validate_registration("a@example.com", "password123", "")
        with pytest.raises(InvalidEmailError):
            service.validate_registration("not-an-email", "password123", invite_code)
        with pytest.raises(PasswordValidationError):
            service.validate_registration("a@example.com", "short", invite_code)
        with pytest.raises(InvalidInviteError):
            service.validate_registration("a@example.com", "password123", "bad-invite")

        _complete_user(service, store, mailer, "done@example.com", "password123")
        with pytest.raises(EmailAlreadyExistsError):
            service.validate_registration("done@example.com", "password123", invite_code)
    finally:
        store.close()


def test_complete_registration_mismatch_resend_invalidates_old_code(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    codes = iter(["111111", "222222"])
    monkeypatch.setattr("prizm.auth.store.generate_activation_code", lambda: next(codes))
    service, store, mailer = _service(tmp_path)
    try:
        _, invite_code = store.create_invite()
        _, invite2 = store.create_invite()
        service.send_registration_code("a@example.com", "password123", invite_code)

        with pytest.raises(RegistrationMismatchError):
            service.complete_registration(
                "a@example.com",
                "changedpassword",
                invite_code,
                "111111",
            )
        with pytest.raises(RegistrationMismatchError):
            service.complete_registration(
                "a@example.com",
                "password123",
                invite2,
                "111111",
            )
        assert store.list_invites()[1].used_at is None

        service.send_registration_code("a@example.com", "password123", invite_code)
        assert mailer.activations[-1] == ("a@example.com", "222222")
        with pytest.raises(InvalidActivationCodeError):
            service.complete_registration(
                "a@example.com",
                "password123",
                invite_code,
                "111111",
            )
        user = service.complete_registration(
            "a@example.com",
            "password123",
            invite_code,
            "222222",
        )
        assert user.status == "active"
    finally:
        store.close()


def test_password_reset_does_not_leak_unregistered_email(tmp_path: Path) -> None:
    service, store, mailer = _service(tmp_path)
    try:
        assert service.request_password_reset("missing@example.com") is True
        assert mailer.resets == []
        _complete_user(service, store, mailer, "a@example.com", "password123")
        assert service.request_password_reset("a@example.com") is True
        assert len(mailer.resets) == 1
    finally:
        store.close()


def test_register_route_flow_and_reset_pages(tmp_path: Path) -> None:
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
        assert "点击确认" in page.text
        assert "获取验证码" in page.text
        assert "完成注册" in page.text
        assert 'id="verification-row" style="display:none;"' in page.text

        confirm = client.post(
            "/register/confirm",
            data={
                "email": "a@example.com",
                "password": "password123",
                "invite_code": invite_code,
            },
        )
        assert confirm.status_code == 200
        assert confirm.json() == {"ok": True}
        assert store.get_user("a@example.com") is None
        assert store.list_invites()[0].used_at is None

        bad_confirm = client.post(
            "/register/confirm",
            data={
                "email": "a@example.com",
                "password": "password123",
                "invite_code": "bad",
            },
        )
        assert bad_confirm.status_code == 400
        assert bad_confirm.json()["ok"] is False
        assert "邀请码无效或已过期" in bad_confirm.json()["message"]

        sent = client.post(
            "/register/send-code",
            data={
                "email": "a@example.com",
                "password": "password123",
                "invite_code": invite_code,
            },
        )
        assert sent.status_code == 200
        assert sent.json()["ok"] is True
        assert sent.json()["cooldown_seconds"] == 60
        activation_code = mailer.activations[0][1]
        assert store.get_user("a@example.com") is None
        assert store.list_invites()[0].used_at is None

        wrong = client.post(
            "/register",
            data={
                "email": "a@example.com",
                "password": "password123",
                "invite_code": invite_code,
                "code": "000000",
            },
        )
        assert wrong.status_code == 400
        assert "验证码无效或已过期" in wrong.text
        assert 'value="a@example.com"' in wrong.text
        assert 'id="verification-row" style="display:block;"' in wrong.text
        assert store.get_user("a@example.com") is None
        assert store.list_invites()[0].used_at is None

        done = client.post(
            "/register",
            data={
                "email": "a@example.com",
                "password": "password123",
                "invite_code": invite_code,
                "code": activation_code,
            },
        )
        assert done.status_code == 200
        assert "注册成功" in done.text
        assert 'href="/login"' in done.text
        assert store.get_user("a@example.com") is not None
        assert store.list_invites()[0].used_at is not None

        duplicate = client.post(
            "/register/confirm",
            data={
                "email": "a@example.com",
                "password": "password123",
                "invite_code": invite_code,
            },
        )
        assert duplicate.status_code == 400
        assert "该邮箱已注册" in duplicate.json()["message"]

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


def test_register_send_code_mail_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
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
        payload = {
            "email": "a@example.com",
            "password": "password123",
            "invite_code": invite_code,
        }

        def raise_cooldown(email: str, code: str) -> None:
            raise MailCooldownError("邮件发送过于频繁，请稍后再试")

        monkeypatch.setattr(mailer, "send_activation_code", raise_cooldown)
        cooled = client.post("/register/send-code", data=payload)
        assert cooled.status_code == 429
        assert cooled.json()["retry_after_seconds"] == 60
        assert "邮件发送过于频繁" in cooled.json()["message"]

        def raise_runtime(email: str, code: str) -> None:
            raise RuntimeError("邮件发送失败，请稍后重试")

        monkeypatch.setattr(mailer, "send_activation_code", raise_runtime)
        failed = client.post("/register/send-code", data=payload)
        assert failed.status_code == 503
        assert failed.json()["retry_after_seconds"] == 60
        assert "邮件发送失败" in failed.json()["message"]
    finally:
        store.close()


def test_register_send_code_without_mailer_returns_503(tmp_path: Path) -> None:
    store = AuthStore(tmp_path / "auth-nomail.sqlite3")
    try:
        _, invite_code = store.create_invite()
        service = AuthService(store, mailer=None)
        app = FastAPI()
        register_auth_routes(
            app,
            service_provider=lambda: service,
            limiter=SlidingWindowLimiter(100, 60),
        )
        client = TestClient(app)
        response = client.post(
            "/register/send-code",
            data={
                "email": "a@example.com",
                "password": "password123",
                "invite_code": invite_code,
            },
        )
        assert response.status_code == 503
        assert "邮件服务未配置" in response.json()["message"]
        assert store.get_user("a@example.com") is None
        assert store.list_invites()[0].used_at is None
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
        login = client.get("/login")
        assert login.status_code == 200
        assert "SPA_CATCH_ALL" not in login.text
        assert "登录 Prizm" in login.text
        assert client.get("/unknown").text == "SPA_CATCH_ALL"
    finally:
        store.close()


def test_auth_page_navigation_links(tmp_path: Path) -> None:
    service, store, _ = _service(tmp_path)
    try:
        app = FastAPI()
        register_auth_routes(
            app,
            service_provider=lambda: service,
            limiter=SlidingWindowLimiter(100, 60),
        )
        client = TestClient(app)

        login = client.get("/login")
        assert login.status_code == 200
        assert "请勿上传包含敏感个人信息或商业机密的数据" in login.text
        assert 'href="/register"' in login.text
        assert 'href="/forgot-password"' in login.text
        assert "/activate" not in login.text

        register = client.get("/register")
        assert 'href="/login"' in register.text
        assert 'href="/forgot-password"' in register.text
        assert 'id="confirm-invite"' in register.text
        assert 'id="send-code"' in register.text
        assert "/activate" not in register.text

        forgot = client.get("/forgot-password")
        assert 'href="/login"' in forgot.text

        reset = client.get("/reset?token=t")
        assert 'href="/login"' in reset.text

        assert client.get("/activate").status_code == 404
        assert client.post("/resend-activation", data={"email": "a@example.com"}).status_code == 404
    finally:
        store.close()


def test_login_route_pending_prompt_and_credentials(tmp_path: Path) -> None:
    service, store, mailer = _service(tmp_path)
    logged_in: list[str] = []
    try:
        _, invite_code = store.create_invite()
        store.register_user("legacy@example.com", "password123", invite_code)
        _, invite2 = store.create_invite()

        app = FastAPI()

        def login_handler(request: Request, user: User) -> RedirectResponse:
            logged_in.append(user.email)
            return RedirectResponse("/", status_code=303)

        register_auth_routes(
            app,
            service_provider=lambda: service,
            limiter=SlidingWindowLimiter(100, 60),
            login_handler=login_handler,
        )
        client = TestClient(app)

        pending = client.post(
            "/login",
            data={"email": "legacy@example.com", "password": "password123"},
        )
        assert pending.status_code == 403
        assert "账号尚未激活" in pending.text
        assert "/activate" not in pending.text
        assert logged_in == []

        wrong = client.post(
            "/login",
            data={"email": "legacy@example.com", "password": "wrong-password"},
        )
        assert wrong.status_code == 401
        assert "邮箱或密码错误" in wrong.text
        assert "账号尚未激活" not in wrong.text

        unknown = client.post(
            "/login",
            data={"email": "nobody@example.com", "password": "password123"},
        )
        assert unknown.status_code == 401
        assert "邮箱或密码错误" in unknown.text

        service.send_registration_code("a@example.com", "password123", invite2)
        service.complete_registration(
            "a@example.com",
            "password123",
            invite2,
            mailer.activations[0][1],
        )
        ok = client.post(
            "/login",
            data={"email": "a@example.com", "password": "password123"},
            follow_redirects=False,
        )
        assert ok.status_code == 303
        assert ok.headers["location"] == "/"
        assert logged_in == ["a@example.com"]
    finally:
        store.close()
