"""登录鉴权路由：状态 / 初始化管理员 / 登录 / 登出 / 当前用户。

- ``GET  /api/auth/status``  当前鉴权状态（是否启用、是否待初始化、是否已登录）；
- ``POST /api/auth/setup``   首次初始化管理员（仅在启用且尚未设置密码时可用）；
- ``POST /api/auth/login``   账号密码登录，成功后下发 HttpOnly 会话 Cookie；
- ``POST /api/auth/logout``  退出登录并清除 Cookie；
- ``GET  /api/auth/me``      当前会话对应的用户（未登录 401）。
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field

from ..auth import COOKIE_NAME, AuthError, AuthManager
from ..config import AuthConfig, set_config, writable_config_path
from .routes_config import _write_config_with_backup

logger = logging.getLogger(__name__)
router = APIRouter(tags=["auth"])


class LoginRequest(BaseModel):
    username: str = Field(default="", max_length=128)
    password: str = Field(default="", max_length=256)


class SetupRequest(BaseModel):
    username: str = Field(default="", max_length=64)
    password: str = Field(default="", max_length=256)


def _manager(request: Request) -> AuthManager:
    manager = getattr(request.app.state, "auth", None)
    if manager is None:  # pragma: no cover - create_app 总会装配
        raise HTTPException(status_code=503, detail="鉴权模块尚未就绪")
    return manager


def _client(request: Request) -> str:
    """限流用的来源标识：直连地址（不信任 X-Forwarded-For，避免伪造绕过限流）。"""
    return request.client.host if request.client else "unknown"


def _set_session_cookie(response: Response, manager: AuthManager, token: str) -> None:
    response.set_cookie(
        key=COOKIE_NAME,
        value=token,
        max_age=int(manager.ttl_seconds()),
        httponly=True,
        samesite="lax",
        secure=False,  # 本机 http 部署；HTTPS 反代下浏览器仍会携带该 Cookie
        path="/",
    )


def _persist_auth_config(request: Request, auth: AuthConfig) -> bool:
    """把 auth 段写回 config.yaml（先备份为 .bak），并同步内存中的配置对象。"""
    app = request.app
    runtime = getattr(app.state, "runtime", None)
    current = runtime.config if runtime is not None else app.state.config
    updated = current.model_copy(update={"auth": auth})
    target = writable_config_path(updated)
    try:
        _write_config_with_backup(updated, target, sections=["auth"])
    except OSError as exc:
        logger.warning("写回 auth 配置失败（本次运行仍生效）：%s", exc)
        persisted = False
    else:
        persisted = True
    if updated.config_path is None or Path(updated.config_path) != target:
        updated.config_path = target
    app.state.config = updated
    if runtime is not None:
        runtime.config = updated
    set_config(updated)
    return persisted


@router.get("/api/auth/status", summary="鉴权状态")
async def auth_status(request: Request) -> dict[str, Any]:
    manager = _manager(request)
    session = manager.get_session(request.cookies.get(COOKIE_NAME))
    cfg = manager.config
    enabled = manager.enabled
    return {
        "enabled": enabled,
        # 鉴权关闭时视为「无需登录」，前端据此直接进入工作台
        "authenticated": True if not enabled else session is not None,
        "bootstrap": manager.needs_bootstrap(),
        "username": session.username if session is not None else (cfg.username or "admin"),
        "sessionTtlHours": cfg.session_ttl_hours,
    }


@router.post("/api/auth/setup", summary="首次初始化管理员")
async def auth_setup(payload: SetupRequest, request: Request, response: Response) -> dict[str, Any]:
    manager = _manager(request)
    try:
        auth, session = manager.setup(payload.username, payload.password)
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    persisted = _persist_auth_config(request, auth)
    _set_session_cookie(response, manager, session.token)
    return {"ok": True, "username": session.username, "persisted": persisted}


@router.post("/api/auth/login", summary="账号密码登录")
async def auth_login(payload: LoginRequest, request: Request, response: Response) -> dict[str, Any]:
    manager = _manager(request)
    if not manager.enabled:
        return {"ok": True, "enabled": False, "username": manager.config.username}
    try:
        session = manager.login(payload.username, payload.password, client=_client(request))
    except AuthError as exc:
        headers = {"Retry-After": str(exc.retry_after)} if exc.retry_after else None
        raise HTTPException(status_code=exc.status_code, detail=exc.message, headers=headers) from exc
    _set_session_cookie(response, manager, session.token)
    return {"ok": True, "username": session.username, "expiresAt": session.expires_at}


@router.post("/api/auth/logout", summary="退出登录")
async def auth_logout(request: Request, response: Response) -> dict[str, Any]:
    manager = _manager(request)
    manager.revoke(request.cookies.get(COOKIE_NAME))
    response.delete_cookie(COOKIE_NAME, path="/")
    return {"ok": True}


@router.get("/api/auth/me", summary="当前登录用户")
async def auth_me(request: Request) -> dict[str, Any]:
    manager = _manager(request)
    if not manager.enabled:
        return {"username": manager.config.username, "enabled": False, "expiresAt": None}
    session = manager.get_session(request.cookies.get(COOKIE_NAME))
    if session is None:
        raise HTTPException(status_code=401, detail="未登录或会话已过期")
    return {"username": session.username, "enabled": True, "expiresAt": session.expires_at}


__all__ = ["router"]
