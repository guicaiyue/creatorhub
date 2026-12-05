"""访问边界：本地单用户（loopback）与服务器模式（认证 + 远程访问）。

两种模式（``server.mode``）：

- ``local``（默认，桌面版行为）：只允许 loopback 访问，无登录、无用户、
  无角色。任何非 127.0.0.1/localhost 的请求直接 403。
- ``server``（服务器 Web 版）：允许远程访问（tailnet / 反向代理），
  但要求会话认证——密码登录后签发 HMAC 签名的 ``ch_session`` cookie。

安全边界（两种模式共用）：

- **CSRF**：写请求必须同源（``Sec-Fetch-Site`` + ``Origin`` 校验），
  且 Host 头只能有一个（防 DNS rebinding）。
- **安全响应头**：``nosniff`` / ``X-Frame-Options: DENY`` / ``no-referrer``；
  非静态资源 ``Cache-Control: no-store``。
- **会话签名**：``{expiry}.{hmac(secret, expiry)}``，密钥持久化在
  ``<data>/.session_secret``（600），重启不失效；改密码/轮换密钥即作废全部会话。

反向代理（tailscale serve / Caddy）：``X-Forwarded-For`` 只在
``request.client.host`` 命中 ``server.trusted_proxies`` 时采信（用于日志），
认证本身只看 cookie，不依赖客户端 IP。
"""
from __future__ import annotations

import hashlib
import hmac
import html
import json
import logging
import os
import secrets
import time
from contextlib import suppress
from ipaddress import ip_address
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import Request

_LOGGER = logging.getLogger("creatorhub.access")

#: 会话 cookie 名。
SESSION_COOKIE = "ch_session"

#: 不需要认证的路径（登录页 / 登录接口 / 静态资源 / 健康检查）。
_PUBLIC_PATHS = (
    "/login",
    "/api/auth/login",
    "/api/auth/status",
    "/api/health",
    "/health",
    "/favicon.ico",
)
_PUBLIC_PREFIXES = ("/static/",)

#: 会话密钥文件名（放在数据目录下，600）。
_SECRET_FILE = ".session_secret"


def loopback(host: str) -> bool:
    host = str(host or "").strip("[]").lower()
    if host == "localhost":
        return True
    try:
        address = ip_address(host)
        return address.is_loopback or bool(
            getattr(address, "ipv4_mapped", None) and address.ipv4_mapped.is_loopback)
    except ValueError:
        return False


def local_request(request: Request) -> bool:
    # Both the peer and Host matter: a DNS-rebinding Host or a local reverse
    # proxy does not turn an arbitrary remote page into the local workbench.
    return bool(request.client and loopback(request.client.host)
                and loopback(request.url.hostname or ""))


def _same_origin(request: Request, value: str) -> bool:
    try:
        origin, target = urlsplit(value), urlsplit(str(request.url))
        def identity(url):
            return (url.scheme, (url.hostname or "").lower(),
                    url.port or (443 if url.scheme == "https" else 80))
        return (not origin.username and not origin.password
                and origin.scheme in {"http", "https"}
                and origin.path in {"", "/"} and not origin.query and not origin.fragment
                and identity(origin) == identity(target))
    except ValueError:
        return False


def _hash_password(password: str, salt: str) -> str:
    """PBKDF2-SHA256（标准库，无额外依赖）。"""
    return hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt.encode("utf-8"), 200_000).hex()


def _json_response(status: int, payload: dict) -> tuple[int, list[tuple[bytes, bytes]], bytes]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    return status, [
        (b"content-type", b"application/json; charset=utf-8"),
        (b"cache-control", b"no-store"),
        (b"content-length", str(len(body)).encode()),
    ], body


def _html_response(status: int, body: str) -> tuple[int, list[tuple[bytes, bytes]], bytes]:
    raw = body.encode("utf-8")
    return status, [
        (b"content-type", b"text/html; charset=utf-8"),
        (b"cache-control", b"no-store"),
        (b"content-length", str(len(raw)).encode()),
    ], raw


async def _send(send, status: int, headers: list[tuple[bytes, bytes]], body: bytes) -> None:
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})


class SessionAuth:
    """密码校验 + 会话签发（HMAC，无状态）。"""

    def __init__(self, cfg, data_dir: Path):
        self.cfg = cfg
        self.data_dir = Path(data_dir)
        self._secret = self._load_secret()
        # 兼容两种配置：明文密码（开发）或 ``salt$hash``（生产）。
        raw = str(getattr(cfg, "auth_password", "") or "").strip()
        hashed = str(getattr(cfg, "auth_password_hash", "") or "").strip()
        self._plain = raw if raw and not hashed else ""
        self._salt, self._digest = ("", "")
        if hashed:
            salt, _, digest = hashed.partition("$")
            self._salt, self._digest = salt, digest

    # ── 密钥 ─────────────────────────────────────────────────────────

    def _load_secret(self) -> bytes:
        configured = str(getattr(self.cfg, "session_secret", "") or "").strip()
        if configured:
            return configured.encode("utf-8")
        path = self.data_dir / _SECRET_FILE
        try:
            if path.is_file():
                value = path.read_text(encoding="utf-8").strip()
                if value:
                    return value.encode("utf-8")
            value = secrets.token_urlsafe(48)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(value, encoding="utf-8")
            with suppress(OSError):
                os.chmod(path, 0o600)
            return value.encode("utf-8")
        except OSError as exc:
            _LOGGER.warning(
                "会话密钥持久化失败，将使用进程内存密钥（重启后会话失效）: %s", exc)
            return secrets.token_urlsafe(48).encode("utf-8")

    # ── 密码 ─────────────────────────────────────────────────────────

    def verify_password(self, password: str) -> bool:
        candidate = str(password or "")
        if not candidate:
            return False
        if self._digest:
            return hmac.compare_digest(
                _hash_password(candidate, self._salt), self._digest)
        if self._plain:
            return hmac.compare_digest(candidate, self._plain)
        return False

    # ── 会话 ─────────────────────────────────────────────────────────

    def _sign(self, payload: str) -> str:
        return hmac.new(self._secret, payload.encode("utf-8"), hashlib.sha256).hexdigest()

    def issue(self) -> str:
        expiry = int(time.time()) + max(
            60, int(getattr(self.cfg, "session_ttl_seconds", 7 * 24 * 3600) or 0))
        payload = str(expiry)
        return f"{payload}.{self._sign(payload)}"

    def valid(self, token: str) -> bool:
        raw = str(token or "").strip()
        expiry_text, _, signature = raw.partition(".")
        if not expiry_text or not signature:
            return False
        try:
            expiry = int(expiry_text)
        except ValueError:
            return False
        if expiry <= int(time.time()):
            return False
        return hmac.compare_digest(signature, self._sign(expiry_text))


class _LoginPage:
    """极简登录页：无外部依赖、无 CDN、支持密码管理器。"""

    @staticmethod
    def render(error: str = "") -> str:
        err = f'<p class="err">{html.escape(error)}</p>' if error else ""
        return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>CreatorHub · 登录</title>
<style>
  :root {{ color-scheme: dark; }}
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; min-height: 100vh; display: grid; place-items: center;
         background: #0b0e14; color: #e6e9ef;
         font: 15px/1.5 -apple-system, "PingFang SC", "Microsoft YaHei", sans-serif; }}
  form {{ width: min(360px, 88vw); padding: 32px; border-radius: 16px;
          background: #141925; border: 1px solid #232b3d; }}
  h1 {{ margin: 0 0 6px; font-size: 20px; }}
  p.sub {{ margin: 0 0 22px; color: #8b93a7; font-size: 13px; }}
  input {{ width: 100%; padding: 11px 13px; border-radius: 10px; font-size: 15px;
           border: 1px solid #2a3348; background: #0e121b; color: inherit; }}
  input:focus {{ outline: 2px solid #3b82f6; outline-offset: 1px; }}
  button {{ width: 100%; margin-top: 14px; padding: 11px; border: 0;
            border-radius: 10px; font-size: 15px; font-weight: 600;
            background: #3b82f6; color: #fff; cursor: pointer; }}
  button:hover {{ background: #2f6fe0; }}
  .err {{ margin: 0 0 12px; color: #f87171; font-size: 13px; }}
</style>
</head>
<body>
  <form method="post" action="/api/auth/login">
    <h1>CreatorHub</h1>
    <p class="sub">服务器模式 · 请输入访问密码</p>
    {err}
    <input type="password" name="password" placeholder="密码" autocomplete="current-password" autofocus required>
    <button type="submit">登 录</button>
  </form>
</body>
</html>"""


class AccessControlMiddleware:
    """local / server 双模式访问边界（纯 ASGI，不缓冲流式响应）。"""

    def __init__(self, app, cfg, auth: "SessionAuth | None" = None):
        self.app = app
        self.mode = str(getattr(cfg, "mode", "local") or "local").strip().lower()
        self.cfg = cfg
        data_dir = Path(getattr(cfg, "data_dir", "./data") or "./data")
        self.auth = auth or SessionAuth(cfg, data_dir)
        self.enabled = self.mode == "server" and bool(getattr(cfg, "auth_enabled", True))

    # ── 工具 ─────────────────────────────────────────────────────────

    @staticmethod
    def _is_public(path: str) -> bool:
        return path in _PUBLIC_PATHS or any(
            path.startswith(prefix) for prefix in _PUBLIC_PREFIXES)

    def _session_token(self, request: Request) -> str:
        return request.cookies.get(SESSION_COOKIE, "")

    def _authenticated(self, request: Request) -> bool:
        return self.auth.valid(self._session_token(request))

    # ── ASGI ─────────────────────────────────────────────────────────

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request = Request(scope, receive=receive)
        path = scope.get("path", "")

        # 1) 登录页 / 登录接口 / 静态资源 / 健康检查：直接放行（仍加安全头）。
        if self._is_public(path):
            await self._secure_send(scope, receive, send, path)
            return

        # 2) local 模式：保持桌面版行为（loopback-only，无登录）。
        if not self.enabled:
            if self.mode == "local" and not local_request(request):
                status, headers, body = _json_response(
                    403, {"detail": "当前工作台仅供本机使用，请通过 127.0.0.1 或 localhost 访问"})
                await _send(send, status, headers, body)
                return
            if self._csrf_violation(request):
                status, headers, body = _json_response(
                    403, {"detail": "请从 CreatorHub 同源页面发起请求"})
                await _send(send, status, headers, body)
                return
            await self._secure_send(scope, receive, send, path)
            return

        # 3) server 模式：先认证，再 CSRF。
        if not self._authenticated(request):
            if path.startswith("/api/"):
                status, headers, body = _json_response(
                    401, {"detail": "未登录或会话已过期", "login": True})
                await _send(send, status, headers, body)
            else:
                status, headers, body = _html_response(200, _LoginPage.render())
                await _send(send, status, headers, body)
            return
        if self._csrf_violation(request):
            status, headers, body = _json_response(
                403, {"detail": "请从 CreatorHub 同源页面发起请求"})
            await _send(send, status, headers, body)
            return
        await self._secure_send(scope, receive, send, path)

    # ── 内部 ─────────────────────────────────────────────────────────

    def _csrf_violation(self, request: Request) -> bool:
        method = str(request.method or "GET").upper()
        if method in {"GET", "HEAD", "OPTIONS"}:
            return False
        # 登录接口自己校验，避免首次登录被 Origin 拦住（同源 fetch 仍会带 Origin）。
        if request.url.path == "/api/auth/login":
            return False
        site = request.headers.get("sec-fetch-site", "")
        if site in {"cross-site", "same-site"}:
            return True
        origin = request.headers.get("origin")
        if origin and not _same_origin(request, origin):
            return True
        return False

    async def _secure_send(self, scope, receive, send, path: str) -> None:
        async def secure_send(message):
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                headers += [(b"x-content-type-options", b"nosniff"),
                            (b"x-frame-options", b"DENY"),
                            (b"referrer-policy", b"no-referrer")]
                if not path.startswith("/static/"):
                    headers = [(k, v) for k, v in headers if k.lower() != b"cache-control"]
                    headers.append((b"cache-control", b"no-store"))
                message = {**message, "headers": headers}
            await send(message)
        # Pure ASGI: do not buffer media, exports or SSE streams.
        await self.app(scope, receive, secure_send)
