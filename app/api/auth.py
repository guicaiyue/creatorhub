"""服务器模式认证：登录 / 登出 / 会话状态。

- ``POST /api/auth/login``：密码登录（JSON 或 form-encoded），签发
  ``ch_session`` cookie（HttpOnly + SameSite=Lax + HTTPS 时 Secure）。
- ``POST /api/auth/logout``：清除会话。
- ``GET /api/auth/status``：公开，返回当前是否已认证（前端启动时探测用）。

``local`` 模式下这些接口仍然存在（幂等），但中间件不要求认证，
前端可以按 ``status.mode`` 决定是否显示登录/登出入口。
"""
from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from app import runtime as app_runtime
from app.local_access import SESSION_COOKIE, SessionAuth, _LoginPage

router = APIRouter()


def _session_auth(request: Request) -> SessionAuth:
    """取 main 注入的 SessionAuth（与中间件共享同一会话密钥）。"""
    auth = getattr(request.app.state, "session_auth", None)
    if auth is None:
        # 兜底：非 main 装配路径（测试/嵌入式）按配置重建；密钥从磁盘读，
        # 与中间件实例一致（同一 data 目录）。
        auth = SessionAuth(
            app_runtime.cfg.server,
            Path(app_runtime.cfg.db_path).resolve().parent,
        )
        request.app.state.session_auth = auth
    return auth


@router.post("/api/auth/login")
async def login(request: Request):
    """密码登录。JSON 请求返回 JSON；表单请求 303 回首页（登录页 form post）。"""
    wants_json = "application/json" in request.headers.get("content-type", "")
    password = ""
    try:
        if wants_json:
            payload = await request.json()
            if isinstance(payload, dict):
                password = str(payload.get("password") or "")
        else:
            form = await request.form()
            password = str(form.get("password") or "")
    except Exception:  # noqa: BLE001 - 解析失败按空密码处理
        password = ""
    auth = _session_auth(request)
    if not auth.verify_password(password):
        if wants_json:
            return JSONResponse({"detail": "密码错误"}, status_code=401)
        return HTMLResponse(
            _LoginPage.render("密码错误"), status_code=401,
            headers={"Cache-Control": "no-store"})
    token = auth.issue()
    if wants_json:
        response: object = JSONResponse({"ok": True})
    else:
        response = RedirectResponse("/", status_code=303)
    response.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=int(getattr(auth.cfg, "session_ttl_seconds", 7 * 24 * 3600) or 0),
        httponly=True,
        samesite="lax",
        secure=request.url.scheme == "https",
        path="/",
    )
    return response


@router.post("/api/auth/logout")
async def logout():
    response = JSONResponse({"ok": True})
    response.delete_cookie(SESSION_COOKIE, path="/")
    return response


@router.get("/api/auth/status")
async def status(request: Request):
    auth = _session_auth(request)
    return {
        "mode": str(app_runtime.cfg.server.mode or "local"),
        "auth_enabled": bool(app_runtime.cfg.server.auth_enabled),
        "authenticated": auth.valid(request.cookies.get(SESSION_COOKIE, "")),
    }
