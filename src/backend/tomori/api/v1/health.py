"""检查数据库可用性并报告视觉推理就绪状态。"""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Depends
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from tomori.db.session import get_session
from tomori.services.exceptions import SERVICE_UNAVAILABLE, AppError
from tomori.settings import MAX_FILES_PER_REQUEST, get_settings

router = APIRouter(tags=["health"])


async def _check_database(session: AsyncSession) -> None:
    try:
        result = await session.scalar(text("SELECT 1"))
        if result != 1:
            raise RuntimeError("SELECT 1 returned unexpected result")
    except Exception as exc:
        raise AppError(
            SERVICE_UNAVAILABLE,
            "数据库连接不可用",
            {"component": "postgres"},
        ) from exc


def _probe_vision() -> dict[str, Any]:
    unavailable = "视觉推理暂不可用"
    try:
        from tomori.vision.client import get_default_vision_client

        probe = get_default_vision_client().check_readiness()
        return {
            "ready": probe.ready,
            "mode": probe.mode,
            "detail": probe.detail if probe.ready else unavailable,
        }
    except Exception:
        return {"ready": False, "mode": None, "detail": unavailable}


@router.get("/health", summary="服务健康检查（DB 连通性与视觉引擎就绪态）")
async def health_check(
    session: AsyncSession = Depends(get_session),  # noqa: B008
) -> dict[str, Any]:
    await _check_database(session)
    return {
        "status": "ok",
        "database": "ok",
        "vision": await asyncio.to_thread(_probe_vision),
        "upload_limits": {
            "max_file_bytes": get_settings().max_upload_size_bytes,
            "max_files": MAX_FILES_PER_REQUEST,
            "ai_request_timeout_ms": 690_000,
        },
    }
