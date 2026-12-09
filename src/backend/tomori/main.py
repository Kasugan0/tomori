"""装配 HTTP 中间件和业务路由，并管理工作协程与数据库连接池的生命周期。"""

from __future__ import annotations

import asyncio
import logging
import re
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import cast

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from starlette.exceptions import HTTPException

from tomori.api.errors import register_exception_handlers, register_openapi
from tomori.api.v1 import api_router
from tomori.db import session as db_session
from tomori.services.exceptions import IMAGE_SIZE_EXCEEDED, AppError
from tomori.services.login_limit import LoginLimiter
from tomori.settings import MAX_FILES_PER_REQUEST, get_settings
from tomori.workers.notifier import notifier_loop
from tomori.workers.sla_scanner import sla_scanner_loop

logger = logging.getLogger(__name__)


class RequestIdMiddleware:
    """纯 ASGI 中间件：注入 `request_id`（沿用上游 X-Request-Id）并回写响应头。"""

    def __init__(self, app: Callable[..., Awaitable[None]]) -> None:
        self.app = app

    async def __call__(
        self,
        scope: dict[str, object],
        receive: Callable[..., Awaitable[dict[str, object]]],
        send: Callable[..., Awaitable[None]],
    ) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        request = Request(scope, receive=receive)
        incoming = request.headers.get("x-request-id")
        request_id = (
            incoming
            if incoming
            and incoming.strip()
            and len(incoming) <= 256
            and all(32 <= ord(char) < 127 or ord(char) >= 160 for char in incoming)
            else str(uuid.uuid4())
        )
        scope.setdefault("state", {})
        state = scope["state"]
        assert isinstance(state, dict)
        state["request_id"] = request_id
        state["request_started_at"] = datetime.now(UTC)

        async def _send(message: dict[str, object]) -> None:
            if message.get("type") == "http.response.start":
                # 响应头 `X-Request-Id` 必须恰好 1 条：错误信封（api/errors.py）
                # 会自行写入同值头，此处先剥离既有条目再追加，避免同一响应出现重复头。
                raw_headers = cast(
                    Sequence[tuple[bytes, bytes]], message.get("headers") or ()
                )
                headers = [
                    (raw_name, raw_value)
                    for raw_name, raw_value in raw_headers
                    if raw_name.lower() != b"x-request-id"
                ]
                headers.append((b"x-request-id", request_id.encode("latin-1")))
                message["headers"] = headers
            await send(message)

        await self.app(scope, receive, _send)


class RequestBodyLimitError(AppError, HTTPException):
    pass


class RequestBodyLimitMiddleware:
    def __init__(self, app: Callable[..., Awaitable[None]], max_bytes: int) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(
        self,
        scope: dict[str, object],
        receive: Callable[..., Awaitable[dict[str, object]]],
        send: Callable[..., Awaitable[None]],
    ) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        request = Request(scope)
        path = request.url.path
        is_upload = (
            request.method == "POST"
            and request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            == "multipart/form-data"
            and (
                path in {"/api/v1/tickets", "/api/v1/tickets/ai-candidates"}
                or re.fullmatch(r"/api/v1/tickets/[^/]+/evidences", path) is not None
            )
        )
        max_bytes = (
            self.max_bytes
            if is_upload
            else 16 * 1024
            if path == "/api/v1/auth/login"
            else 1024 * 1024
        )
        size = 0

        async def limited_receive() -> dict[str, object]:
            nonlocal size
            message = await receive()
            if message.get("type") == "http.request":
                body = cast(bytes, message.get("body", b""))
                size += len(body)
                if size > max_bytes:
                    raise RequestBodyLimitError(
                        IMAGE_SIZE_EXCEEDED,
                        "请求体大小超过允许上限",
                        {"max_bytes": max_bytes},
                    )
            return message

        await self.app(scope, limited_receive, send)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """在对外就绪前构造工作会话工厂，并在工作协程退出后释放连接池。"""
    try:
        if get_settings().app_env == "test":
            yield
            return

        factory = db_session.get_async_sessionmaker()
        stop_event = asyncio.Event()
        async with asyncio.TaskGroup() as group:
            scanner = group.create_task(
                sla_scanner_loop(
                    stop_event, session_factory=factory, include_orphan_cleanup=True
                ),
                name="sla-scanner",
            )
            notifier = group.create_task(
                notifier_loop(stop_event, session_factory=factory), name="notifier"
            )
            logger.info("Background workers started: sla-scanner, notifier")
            try:
                yield
            finally:
                stop_event.set()
            scanner.cancel()
            notifier.cancel()
    finally:
        await db_session.dispose_engine()


def create_app() -> FastAPI:
    settings = get_settings()
    expose_docs = getattr(settings, "app_env", "development") != "production"
    app = FastAPI(
        title="公共照明故障工单系统 API",
        description="郑州市公共照明设施故障报修、派工、返修与 48h 法定时限管理后端服务",
        version="1.0.0",
        openapi_url="/openapi.json" if expose_docs else None,
        docs_url="/api/docs" if expose_docs else None,
        redoc_url="/api/redoc" if expose_docs else None,
        lifespan=lifespan,
    )
    app.state.login_limiter = LoginLimiter(
        limit=getattr(settings, "login_rate_limit_attempts", 30),
        window=getattr(settings, "login_rate_limit_window_seconds", 60),
    )

    app.add_middleware(
        RequestBodyLimitMiddleware,
        max_bytes=settings.max_upload_size_bytes * MAX_FILES_PER_REQUEST + 1024 * 1024,
    )
    app.add_middleware(RequestIdMiddleware)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origin_list,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["X-Request-Id", "X-Idempotent-Replay", "Location"],
    )
    register_exception_handlers(app)
    app.include_router(api_router, prefix="/api/v1")
    register_openapi(app)
    return app


app = create_app()
