"""FastAPI 组装与生命周期（lifespan）。

- 启动：加载 Runtime（数据库/工具平面/模型/子代理/MCP），挂载静态前端与全部路由；
- 关闭：取消运行中的 Agent、断开 MCP、关闭模型与数据库连接。
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles

from .api import (
    routes_admin,
    routes_agent,
    routes_attachments,
    routes_auth,
    routes_challenge,
    routes_competition,
    routes_config,
    routes_data,
    routes_kb,
    routes_models,
    routes_projects,
    routes_session_export,
    routes_stats,
    routes_steer,
    routes_writeup,
)
from .auth import COOKIE_NAME, AuthManager
from .config import AppConfig, get_config
from .constants import APP_NAME, COMPLIANCE_STATEMENT, PRODUCT_FULL, __version__
from .runtime import Runtime

logger = logging.getLogger(__name__)


def _web_dir(config: AppConfig) -> Path:
    return config.project_root / "web"


#: 未登录时也放行的路径（登录页自身与其静态资源、鉴权接口）
_AUTH_PUBLIC_EXACT = frozenset(
    {"/login", "/login.html", "/favicon.ico", "/logo.png", "/avatar-user.jpg"}
)
_AUTH_PUBLIC_PREFIXES = ("/api/auth/", "/css/", "/js/", "/vendor/", "/assets/")


def _is_public_path(path: str) -> bool:
    return path in _AUTH_PUBLIC_EXACT or path.startswith(_AUTH_PUBLIC_PREFIXES)


def _safe_next(next_path: str | None) -> str:
    """只接受站内相对路径，避免开放重定向。"""
    if not next_path or not next_path.startswith("/") or next_path.startswith("//"):
        return "/"
    if next_path.startswith("/login"):
        return "/"
    return next_path


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    config: AppConfig = app.state.config
    approver = getattr(app.state, "approver", None)
    logger.info("正在初始化 %s v%s（项目根 %s）", APP_NAME, __version__, config.project_root)
    runtime = await Runtime.create(config, approver=approver)
    app.state.runtime = runtime
    try:
        yield
    finally:
        logger.info("正在关闭 Runtime…")
        await runtime.close()
        app.state.runtime = None


def create_app(config: AppConfig | None = None, *, approver: Any = None) -> FastAPI:
    """创建 FastAPI 应用。``approver`` 非空时用其做 HITL 审批（CLI/测试）。"""
    config = config or get_config()
    app = FastAPI(
        title=PRODUCT_FULL,
        version=__version__,
        description=(
            "以 LLM 为大脑、MCP 风格工具为手脚的 CTF 自主解题智能体平台。\n\n" + COMPLIANCE_STATEMENT
        ),
        lifespan=lifespan,
    )
    app.state.config = config
    app.state.approver = approver
    # 登录鉴权：内存会话 + 失败限流；配置变化时由路由同步 update_config
    app.state.auth = AuthManager(config.auth)

    app.add_middleware(
        CORSMiddleware,
        allow_origin_regex=r"^https?://(127\.0\.0\.1|localhost)(:\d+)?$",
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.middleware("http")
    async def _no_cache_for_shell(request: Request, call_next: Any) -> Any:
        """前端壳与脚本强制协商缓存（no-cache）。

        StaticFiles 只带 ETag/Last-Modified，浏览器会启发式缓存 JS——发版后页面
        经常还在跑旧脚本（表现为"改了但没反应"）。这里对静态壳强制每次回源校验：
        未变更 304 代价极小，变更必定生效。
        """
        response = await call_next(request)
        path = request.url.path
        if path in ("/", "/login", "/login.html") or path.startswith("/js/") or path.startswith("/css/"):
            response.headers["Cache-Control"] = "no-cache"
        return response

    @app.middleware("http")
    async def _auth_gate(request: Request, call_next: Any) -> Response:
        """登录鉴权闸门（``auth.enabled=False`` 时直接放行）。

        - 已登录（有效会话 Cookie）：放行；
        - 未登录访问页面：302 到 ``/login?next=...``；
        - 未登录访问 ``/api/*``（鉴权接口除外）：401 JSON；
        - 登录页自身与静态资源始终放行，否则登录页无法加载。
        """
        manager: AuthManager = request.app.state.auth
        if not manager.enabled or request.method == "OPTIONS":
            return await call_next(request)

        path = request.url.path
        session = manager.get_session(request.cookies.get(COOKIE_NAME))
        if path in ("/login", "/login.html"):
            if session is not None:
                return RedirectResponse(_safe_next(request.query_params.get("next")), status_code=302)
            return await call_next(request)
        if session is not None or _is_public_path(path):
            return await call_next(request)

        if path.startswith("/api/") or path.startswith("/docs") or path.startswith("/redoc") or path.startswith("/openapi.json"):
            return JSONResponse({"detail": "未登录或会话已过期，请先登录"}, status_code=401)

        if request.method in ("GET", "HEAD"):
            target = path + (f"?{request.url.query}" if request.url.query else "")
            return RedirectResponse(f"/login?next={quote(target, safe='/?=&')}", status_code=302)
        return JSONResponse({"detail": "未登录或会话已过期，请先登录"}, status_code=401)

    app.include_router(routes_auth.router)
    app.include_router(routes_agent.router)
    app.include_router(routes_admin.router)
    app.include_router(routes_attachments.router)
    app.include_router(routes_challenge.router)
    app.include_router(routes_competition.router)
    app.include_router(routes_config.router)
    # 模型目录 / 会话级模型选择 / 模型通道管理（DSH ModelSelect 对应能力）
    app.include_router(routes_models.router)
    app.include_router(routes_data.router)
    app.include_router(routes_kb.router)
    app.include_router(routes_projects.router)
    # U14：数据看板统计（一次性聚合）
    app.include_router(routes_session_export.router)
    app.include_router(routes_stats.router)
    # 运行中引导（Steering）：统一消息入口 / 会话事件流 / 状态 / 取消
    app.include_router(routes_steer.router)
    # 会话 WP 下载：Markdown / Word（.docx）
    app.include_router(routes_writeup.router)

    web_dir = _web_dir(config)
    if web_dir.is_dir():
        login_file = web_dir / "login.html"
        if login_file.is_file():

            @app.get("/login", include_in_schema=False)
            async def login_page() -> FileResponse:
                """登录页（鉴权闸门会在已登录时把 /login 302 回工作台）。"""
                return FileResponse(login_file, media_type="text/html; charset=utf-8")

        # 挂在最后：API 路由优先匹配，其余落到静态前端（html=True 使 / 命中 index.html）
        app.mount("/", StaticFiles(directory=str(web_dir), html=True), name="web")
        logger.info("已挂载静态前端：%s", web_dir)
        if config.auth.enabled and not (config.auth.password or "").strip():
            logger.warning(
                "已启用登录鉴权但尚未设置管理员密码：首次打开 /login 将引导初始化（写入 %s 的 auth 段）。",
                config.config_path or (config.project_root / "config.yaml"),
            )
    else:  # pragma: no cover - 前端缺失时的提示

        @app.get("/")
        async def index_missing() -> dict[str, str]:
            return {
                "message": "未找到 web/ 静态前端目录，请检查项目结构。",
                "api": "/docs",
            }

    return app


__all__ = ["create_app", "lifespan"]
