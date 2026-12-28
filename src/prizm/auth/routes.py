"""注册 / 激活 / 忘记密码 / 重置密码的轻量 HTML 路由。"""

from __future__ import annotations

from collections.abc import Callable
from html import escape

from fastapi import FastAPI, Form, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse

from prizm.auth.mailer import MailConfigError
from prizm.auth.ratelimit import SlidingWindowLimiter
from prizm.auth.security import PasswordValidationError
from prizm.auth.service import AuthService, MailNotConfiguredError
from prizm.auth.store import (
    AccountPendingError,
    AuthError,
    EmailAlreadyExistsError,
    InvalidActivationCodeError,
    InvalidEmailError,
    InvalidInviteError,
    InvalidResetTokenError,
    InviteRequiredError,
    MailCooldownError,
    MailDailyLimitError,
    MailQuotaExceededError,
    User,
)

SENSITIVE_DATA_NOTICE = "请勿上传包含敏感个人信息或商业机密的数据。"

ServiceProvider = Callable[[], AuthService]
LoginHandler = Callable[[Request, User], Response]

_RESET_SUCCESS = "如果该邮箱已注册且已激活，我们已发送重置邮件，请查收。"
_REGISTER_SUCCESS = "注册成功，请查收激活邮件并前往激活页面完成激活。"
_RESEND_SUCCESS = "如果该邮箱存在待激活账号，我们已重新发送激活码，请查收。"


def _page(title: str, body: str) -> HTMLResponse:
    html = f"""<!doctype html>
<html lang="zh-CN">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{escape(title)} - Prizm</title>
<body style="font-family: sans-serif; max-width: 480px; margin: 40px auto; line-height: 1.6;">
<h1>{escape(title)}</h1>
<p style="color:#555;">{escape(SENSITIVE_DATA_NOTICE)}</p>
{body}
</body>
</html>"""
    return HTMLResponse(html)


def _error_page(
    title: str,
    message: str,
    *,
    status_code: int = 400,
    links: str = "",
) -> HTMLResponse:
    body = f'<p style="color:#b00020;">{escape(message)}</p>'
    if links:
        body += f"<p>{links}</p>"
    response = _page(title, body)
    response.status_code = status_code
    return response


def _login_page(message: str = "", *, pending: bool = False) -> HTMLResponse:
    notice = ""
    if message:
        notice = f'<p style="color:#b00020;">{escape(message)}</p>'
        if pending:
            notice += (
                '<p><a href="/activate">前往激活</a>'
                " · 未收到激活码可在激活页重新发送</p>"
            )
    body = f"""{notice}
<form method="post" action="/login">
<p><label>邮箱<br><input name="email" type="email" required style="width:100%"></label></p>
<p><label>密码<br><input name="password" type="password" required></label></p>
<p><button type="submit">登录</button></p>
</form>
<p>
<a href="/register">没有账号？去注册</a> ·
<a href="/activate">已有激活码？去激活</a> ·
<a href="/forgot-password">忘记密码</a>
</p>
"""
    return _page("登录 Prizm", body)


def _client_key(request: Request) -> str:
    if request.client is not None and request.client.host:
        return request.client.host
    return "unknown"


def register_auth_routes(
    app: FastAPI,
    *,
    service_provider: ServiceProvider,
    limiter: SlidingWindowLimiter | None = None,
    login_handler: LoginHandler | None = None,
) -> SlidingWindowLimiter:
    rate_limiter = limiter or SlidingWindowLimiter(20, 60)

    def _get_service() -> AuthService:
        return service_provider()

    def _too_many() -> HTMLResponse:
        return _error_page("请求过于频繁", "请稍后再试。", status_code=429)

    @app.get("/login", response_class=HTMLResponse)
    async def login_page() -> HTMLResponse:
        return _login_page()

    @app.post("/login", response_class=HTMLResponse)
    async def login_submit(
        request: Request,
        email: str = Form(""),
        password: str = Form(""),
    ) -> Response:
        try:
            user = _get_service().login(email, password)
        except AccountPendingError:
            response = _login_page("账号尚未激活，请先完成邮箱激活。", pending=True)
            response.status_code = 403
            return response
        except (AuthError, ValueError):
            response = _login_page("邮箱或密码错误。")
            response.status_code = 401
            return response
        if login_handler is None:
            return RedirectResponse("/", status_code=303)
        return login_handler(request, user)

    @app.get("/register", response_class=HTMLResponse)
    async def register_page() -> HTMLResponse:
        return _page(
            "注册 Prizm",
            """
<form method="post" action="/register">
<p><label>邮箱<br><input name="email" type="email" required style="width:100%"></label></p>
<p><label>密码（至少 8 位）<br>
<input name="password" type="password" minlength="8" required></label></p>
<p><label>邀请码<br><input name="invite_code" type="text"></label></p>
<p><button type="submit">注册</button></p>
</form>
<p>
<a href="/login">已有账号？去登录</a> ·
<a href="/activate">已有激活码？去激活</a> ·
<a href="/forgot-password">忘记密码</a>
</p>
""",
        )

    @app.post("/register", response_class=HTMLResponse)
    async def register_submit(
        request: Request,
        email: str = Form(""),
        password: str = Form(""),
        invite_code: str = Form(""),
    ) -> HTMLResponse:
        if not rate_limiter.allow(_client_key(request)):
            return _too_many()
        try:
            _get_service().register(email, password, invite_code)
        except InviteRequiredError:
            return _error_page("注册失败", "请输入邀请码。")
        except InvalidInviteError:
            return _error_page("注册失败", "邀请码无效或已过期。")
        except InvalidEmailError:
            return _error_page("注册失败", "邮箱格式不正确。")
        except PasswordValidationError as exc:
            return _error_page("注册失败", str(exc))
        except EmailAlreadyExistsError:
            return _error_page(
                "注册失败",
                "该邮箱已注册或待激活。若未收到激活邮件，请前往激活页重新发送激活码。",
                links='<a href="/activate">前往激活/重发激活码</a> · <a href="/login">返回登录</a>',
            )
        except (MailQuotaExceededError, MailCooldownError, MailDailyLimitError) as exc:
            return _error_page(
                "激活邮件发送失败",
                f"注册信息已保存，但激活邮件未发送：{exc}。请稍后前往激活页重新发送激活码。",
                status_code=429,
                links='<a href="/activate">前往激活/重发激活码</a>',
            )
        except AuthError as exc:
            return _error_page("注册失败", str(exc))
        except (MailNotConfiguredError, MailConfigError):
            return _error_page(
                "注册失败",
                "邮件服务未配置，请联系管理员。",
                status_code=503,
                links='<a href="/login">返回登录</a>',
            )
        except RuntimeError as exc:
            return _error_page(
                "激活邮件发送失败",
                f"注册信息已保存，但{exc}。请稍后前往激活页重新发送激活码。",
                status_code=503,
                links='<a href="/activate">前往激活/重发激活码</a>',
            )
        return _page(
            "注册成功",
            f"<p>{escape(_REGISTER_SUCCESS)}</p>"
            '<p><a href="/activate">前往激活</a> · <a href="/login">返回登录</a></p>',
        )

    @app.get("/activate", response_class=HTMLResponse)
    async def activate_page() -> HTMLResponse:
        return _page(
            "激活 Prizm 账号",
            """
<form method="post" action="/activate">
<p><label>邮箱<br><input name="email" type="email" required></label></p>
<p><label>6 位激活码<br><input name="code" type="text" maxlength="6" required></label></p>
<p><button type="submit">激活</button></p>
</form>
<p><a href="/login">返回登录</a> · <a href="/register">去注册</a></p>
<h2>没收到激活码？</h2>
<form method="post" action="/resend-activation">
<p><label>注册邮箱<br><input name="email" type="email" required></label></p>
<p><button type="submit">重新发送激活码</button></p>
</form>
""",
        )

    @app.post("/activate", response_class=HTMLResponse)
    async def activate_submit(
        email: str = Form(""),
        code: str = Form(""),
    ) -> HTMLResponse:
        try:
            _get_service().activate(email, code)
        except InvalidEmailError:
            return _error_page(
                "激活失败",
                "邮箱格式不正确。",
                links='<a href="/activate">返回激活页</a>',
            )
        except InvalidActivationCodeError:
            return _error_page(
                "激活失败",
                "激活码无效或已过期。可在激活页重新发送激活码。",
                links='<a href="/activate">返回激活页</a>',
            )
        except AuthError as exc:
            return _error_page(
                "激活失败",
                str(exc),
                links='<a href="/activate">返回激活页</a>',
            )
        return _page(
            "激活成功",
            '<p>账号已激活，可以返回聊天页登录。</p><p><a href="/login">前往登录</a></p>',
        )

    @app.post("/resend-activation", response_class=HTMLResponse)
    async def resend_activation_submit(
        request: Request,
        email: str = Form(""),
    ) -> HTMLResponse:
        if not rate_limiter.allow(_client_key(request)):
            return _too_many()
        try:
            _get_service().resend_activation(email)
        except (MailQuotaExceededError, MailCooldownError, MailDailyLimitError) as exc:
            return _error_page(
                "重新发送激活码",
                str(exc),
                status_code=429,
                links='<a href="/activate">返回激活页</a>',
            )
        except (MailNotConfiguredError, MailConfigError):
            return _error_page(
                "重新发送激活码",
                "邮件服务未配置，请联系管理员。",
                status_code=503,
                links='<a href="/activate">返回激活页</a>',
            )
        except RuntimeError as exc:
            return _error_page(
                "重新发送激活码",
                str(exc),
                status_code=503,
                links='<a href="/activate">返回激活页</a>',
            )
        return _page(
            "激活码已发送",
            f"<p>{escape(_RESEND_SUCCESS)}</p>"
            '<p><a href="/activate">返回激活</a> · <a href="/login">前往登录</a></p>',
        )

    @app.get("/forgot-password", response_class=HTMLResponse)
    async def forgot_password_page() -> HTMLResponse:
        return _page(
            "找回密码",
            """
<form method="post" action="/forgot-password">
<p><label>注册邮箱<br><input name="email" type="email" required></label></p>
<p><button type="submit">发送重置邮件</button></p>
</form>
<p><a href="/login">返回登录</a></p>
""",
        )

    @app.post("/forgot-password", response_class=HTMLResponse)
    async def forgot_password_submit(
        request: Request,
        email: str = Form(""),
    ) -> HTMLResponse:
        if not rate_limiter.allow(_client_key(request)):
            return _too_many()
        base_url = str(request.base_url).rstrip("/")
        try:
            _get_service().request_password_reset(email, base_url=base_url)
        except (MailQuotaExceededError, MailCooldownError, MailDailyLimitError) as exc:
            return _error_page("找回密码", str(exc), status_code=429)
        except (MailNotConfiguredError, MailConfigError):
            return _error_page("找回密码", "邮件服务未配置，请联系管理员。", status_code=503)
        except RuntimeError as exc:
            return _error_page("找回密码", str(exc), status_code=503)
        return _page(
            "邮件已发送",
            f'<p>{escape(_RESET_SUCCESS)}</p><p><a href="/login">返回登录</a></p>',
        )

    @app.get("/reset", response_class=HTMLResponse)
    async def reset_password_page(token: str = "") -> HTMLResponse:
        return _page(
            "重置密码",
            f"""
<form method="post" action="/reset">
<input type="hidden" name="token" value="{escape(token, quote=True)}">
<p><label>新密码（至少 8 位）<br>
<input name="password" type="password" minlength="8" required></label></p>
<p><button type="submit">重置密码</button></p>
</form>
<p><a href="/login">返回登录</a></p>
""",
        )

    @app.post("/reset", response_class=HTMLResponse)
    async def reset_password_submit(
        request: Request,
        token: str = Form(""),
        password: str = Form(""),
    ) -> HTMLResponse:
        if not rate_limiter.allow(_client_key(request)):
            return _too_many()
        try:
            _get_service().reset_password(token, password)
        except InvalidResetTokenError:
            return _error_page("重置失败", "重置链接无效或已过期。")
        except PasswordValidationError as exc:
            return _error_page("重置失败", str(exc))
        except AuthError as exc:
            return _error_page("重置失败", str(exc))
        return _page(
            "重置成功",
            '<p>密码已重置，请使用新密码登录。</p><p><a href="/login">前往登录</a></p>',
        )

    _prioritize_auth_routes(app)
    return rate_limiter


_AUTH_PAGE_PATHS = frozenset(
    {"/login", "/register", "/activate", "/resend-activation", "/forgot-password", "/reset"}
)


def _prioritize_auth_routes(app: FastAPI) -> None:
    """把认证页面路由移到 Chainlit 前端 catch-all 之前，避免被 SPA 劫持。"""
    auth_routes = [
        route
        for route in app.router.routes
        if getattr(route, "path", None) in _AUTH_PAGE_PATHS
    ]
    other_routes = [
        route
        for route in app.router.routes
        if getattr(route, "path", None) not in _AUTH_PAGE_PATHS
    ]
    app.router.routes[:] = auth_routes + other_routes


__all__ = [
    "SENSITIVE_DATA_NOTICE",
    "LoginHandler",
    "ServiceProvider",
    "register_auth_routes",
]
