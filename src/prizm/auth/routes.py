"""登录 / 注册 / 忘记密码 / 重置密码的轻量 HTML 路由。"""

from __future__ import annotations

from collections.abc import Callable
from html import escape

from fastapi import FastAPI, Form, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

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
    RegistrationMismatchError,
    User,
)

SENSITIVE_DATA_NOTICE = "请勿上传包含敏感个人信息或商业机密的数据。"

ServiceProvider = Callable[[], AuthService]
LoginHandler = Callable[[Request, User], Response]

_RESET_SUCCESS = "如果该邮箱已注册，我们已发送重置邮件，请查收。"

_REGISTER_SCRIPT = """
<script>
(function () {
  const emailInput = document.getElementById("email");
  const passwordInput = document.getElementById("password");
  const inviteInput = document.getElementById("invite_code");
  const confirmBtn = document.getElementById("confirm-invite");
  const verificationRow = document.getElementById("verification-row");
  const sendBtn = document.getElementById("send-code");
  const messageEl = document.getElementById("register-message");
  let timer = null;

  function setMessage(text) {
    messageEl.textContent = text || "";
    messageEl.style.display = text ? "block" : "none";
  }

  function formBody() {
    return new URLSearchParams({
      email: emailInput.value,
      password: passwordInput.value,
      invite_code: inviteInput.value,
    });
  }

  async function postForm(url) {
    const response = await fetch(url, {
      method: "POST",
      headers: {"Content-Type": "application/x-www-form-urlencoded"},
      body: formBody().toString(),
    });
    let data = {};
    try { data = await response.json(); } catch (err) {}
    return {ok: response.ok && data.ok === true, data: data};
  }

  function startCountdown(seconds) {
    if (timer) clearInterval(timer);
    let remaining = seconds;
    sendBtn.disabled = true;
    sendBtn.textContent = remaining + "秒后可重试";
    timer = setInterval(function () {
      remaining -= 1;
      if (remaining <= 0) {
        clearInterval(timer);
        timer = null;
        sendBtn.disabled = false;
        sendBtn.textContent = "重新获取";
      } else {
        sendBtn.textContent = remaining + "秒后可重试";
      }
    }, 1000);
  }

  confirmBtn.addEventListener("click", async function () {
    confirmBtn.disabled = true;
    setMessage("");
    try {
      const result = await postForm("/register/confirm");
      if (!result.ok) {
        setMessage(result.data.message || "验证失败，请检查输入。");
        return;
      }
      verificationRow.style.display = "block";
      sendBtn.disabled = false;
      sendBtn.textContent = "获取验证码";
    } catch (err) {
      setMessage("网络错误，请稍后重试。");
    } finally {
      confirmBtn.disabled = false;
    }
  });

  sendBtn.addEventListener("click", async function () {
    sendBtn.disabled = true;
    setMessage("");
    try {
      const result = await postForm("/register/send-code");
      if (!result.ok) {
        setMessage(result.data.message || "验证码发送失败，请稍后重试。");
        if (result.data.retry_after_seconds) {
          startCountdown(result.data.retry_after_seconds);
        } else {
          sendBtn.disabled = false;
        }
        return;
      }
      setMessage(result.data.message || "验证码已发送，请查收邮件。");
      startCountdown(result.data.cooldown_seconds || 60);
    } catch (err) {
      setMessage("网络错误，请稍后重试。");
      sendBtn.disabled = false;
    }
  });
})();
</script>
"""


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


def _json_error(
    message: str,
    *,
    status_code: int = 400,
    retry_after_seconds: int | None = None,
) -> JSONResponse:
    payload: dict[str, object] = {"ok": False, "message": message}
    if retry_after_seconds is not None:
        payload["retry_after_seconds"] = retry_after_seconds
    return JSONResponse(payload, status_code=status_code)


def _registration_error_message(exc: Exception) -> str:
    if isinstance(exc, InviteRequiredError):
        return "请输入邀请码。"
    if isinstance(exc, InvalidInviteError):
        return "邀请码无效或已过期。"
    if isinstance(exc, InvalidEmailError):
        return "邮箱格式不正确。"
    if isinstance(exc, PasswordValidationError):
        return str(exc)
    if isinstance(exc, EmailAlreadyExistsError):
        return "该邮箱已注册，请直接登录或找回密码。"
    return str(exc) or "请求失败。"


def _login_page(message: str = "") -> HTMLResponse:
    notice = ""
    if message:
        notice = f'<p style="color:#b00020;">{escape(message)}</p>'
    body = f"""{notice}
<form method="post" action="/login">
<p><label>邮箱<br><input name="email" type="email" required style="width:100%"></label></p>
<p><label>密码<br><input name="password" type="password" required></label></p>
<p><button type="submit">登录</button></p>
</form>
<p>
<a href="/register">没有账号？去注册</a> ·
<a href="/forgot-password">忘记密码</a>
</p>
"""
    return _page("登录 Prizm", body)


def _register_page(
    *,
    error: str = "",
    email: str = "",
    invite_code: str = "",
    show_verification: bool = False,
    code_requested: bool = False,
    status_code: int = 200,
) -> HTMLResponse:
    display = "block" if show_verification else "none"
    send_label = "重新获取" if code_requested else "获取验证码"
    message_style = "" if error else "display:none;"
    body = f"""
<p id="register-message" style="color:#b00020;{message_style}">{escape(error)}</p>
<form id="register-form" method="post" action="/register">
<p><label>邮箱<br>
<input id="email" name="email" type="email"
value="{escape(email, quote=True)}" required style="width:100%"></label></p>
<p><label>密码（至少 8 位）<br>
<input id="password" name="password" type="password" minlength="8" required></label></p>
<p><label>邀请码（必填）<br>
<input id="invite_code" name="invite_code" type="text"
value="{escape(invite_code, quote=True)}">
<button type="button" id="confirm-invite">点击确认</button></label></p>
<div id="verification-row" style="display:{display};">
<p><label>验证码<br>
<input id="code" name="code" type="text" maxlength="6" inputmode="numeric"
autocomplete="one-time-code">
<button type="button" id="send-code">{send_label}</button></label></p>
<p><button type="submit">完成注册</button></p>
</div>
</form>
<p>
<a href="/login">已有账号？去登录</a> ·
<a href="/forgot-password">忘记密码</a>
</p>
{_REGISTER_SCRIPT}
"""
    response = _page("注册 Prizm", body)
    response.status_code = status_code
    return response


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
            response = _login_page("账号尚未激活，请联系管理员处理。")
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
        return _register_page()

    @app.post("/register/confirm")
    async def register_confirm(
        request: Request,
        email: str = Form(""),
        password: str = Form(""),
        invite_code: str = Form(""),
    ) -> JSONResponse:
        if not rate_limiter.allow(_client_key(request)):
            return _json_error("请求过于频繁，请稍后再试。", status_code=429)
        try:
            _get_service().validate_registration(email, password, invite_code)
        except (AuthError, ValueError) as exc:
            return _json_error(_registration_error_message(exc))
        return JSONResponse({"ok": True})

    @app.post("/register/send-code")
    async def register_send_code(
        request: Request,
        email: str = Form(""),
        password: str = Form(""),
        invite_code: str = Form(""),
    ) -> JSONResponse:
        if not rate_limiter.allow(_client_key(request)):
            return _json_error(
                "请求过于频繁，请稍后再试。",
                status_code=429,
                retry_after_seconds=60,
            )
        try:
            _get_service().send_registration_code(email, password, invite_code)
        except (MailQuotaExceededError, MailCooldownError, MailDailyLimitError) as exc:
            return _json_error(str(exc), status_code=429, retry_after_seconds=60)
        except (MailNotConfiguredError, MailConfigError):
            return _json_error("邮件服务未配置，请联系管理员。", status_code=503)
        except RuntimeError as exc:
            return _json_error(str(exc), status_code=503, retry_after_seconds=60)
        except (AuthError, ValueError) as exc:
            return _json_error(_registration_error_message(exc))
        return JSONResponse(
            {
                "ok": True,
                "message": "验证码已发送，请查收邮件。",
                "cooldown_seconds": 60,
            }
        )

    @app.post("/register", response_class=HTMLResponse)
    async def register_submit(
        request: Request,
        email: str = Form(""),
        password: str = Form(""),
        invite_code: str = Form(""),
        code: str = Form(""),
    ) -> HTMLResponse:
        if not rate_limiter.allow(_client_key(request)):
            return _register_page(
                error="请求过于频繁，请稍后再试。",
                email=email,
                invite_code=invite_code,
                show_verification=True,
                code_requested=True,
                status_code=429,
            )
        try:
            _get_service().complete_registration(email, password, invite_code, code)
        except InvalidActivationCodeError:
            return _register_page(
                error="验证码无效或已过期，请重新获取。",
                email=email,
                invite_code=invite_code,
                show_verification=True,
                code_requested=True,
                status_code=400,
            )
        except RegistrationMismatchError:
            return _register_page(
                error="注册信息已变更，请重新点击确认并获取验证码。",
                email=email,
                invite_code=invite_code,
                show_verification=True,
                code_requested=True,
                status_code=400,
            )
        except EmailAlreadyExistsError:
            return _register_page(
                error="该邮箱已注册，请直接登录或找回密码。",
                email=email,
                invite_code=invite_code,
                show_verification=True,
                code_requested=True,
                status_code=400,
            )
        except InviteRequiredError:
            return _register_page(
                error="请输入邀请码。",
                email=email,
                invite_code=invite_code,
                show_verification=True,
                code_requested=True,
                status_code=400,
            )
        except InvalidInviteError:
            return _register_page(
                error="邀请码无效或已过期。",
                email=email,
                invite_code=invite_code,
                show_verification=True,
                code_requested=True,
                status_code=400,
            )
        except InvalidEmailError:
            return _register_page(
                error="邮箱格式不正确。",
                email=email,
                invite_code=invite_code,
                show_verification=True,
                code_requested=True,
                status_code=400,
            )
        except (AuthError, ValueError) as exc:
            return _register_page(
                error=str(exc),
                email=email,
                invite_code=invite_code,
                show_verification=True,
                code_requested=True,
                status_code=400,
            )
        return _page(
            "注册成功",
            '<p>账号已创建并完成邮箱验证。</p><p><a href="/login">前往登录</a></p>',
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
    {
        "/login",
        "/register",
        "/register/confirm",
        "/register/send-code",
        "/forgot-password",
        "/reset",
    }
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
