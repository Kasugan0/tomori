import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from tomori.api.v1 import health
from tomori.services.exceptions import AppError


@pytest.mark.asyncio
async def test_health_reports_configured_upload_limits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        health, "get_settings", lambda: SimpleNamespace(max_upload_size_bytes=3145728)
    )
    session = AsyncMock()
    session.scalar.return_value = 1

    result = await health.health_check(session=session)

    assert result["upload_limits"] == {
        "max_file_bytes": 3145728,
        "max_files": 10,
        "ai_request_timeout_ms": 690000,
    }


@pytest.mark.parametrize("ready", [True, False])
@pytest.mark.asyncio
async def test_health_hides_failure_details_but_preserves_success(
    monkeypatch: pytest.MonkeyPatch, ready: bool
) -> None:
    monkeypatch.setattr(
        health, "get_settings", lambda: SimpleNamespace(max_upload_size_bytes=3145728)
    )
    probe = SimpleNamespace(
        ready=ready, mode="baseline" if ready else None, detail="internal detail"
    )
    fake_client = ModuleType("tomori.vision.client")
    fake_client.__dict__["get_default_vision_client"] = lambda: SimpleNamespace(
        check_readiness=lambda: probe
    )
    monkeypatch.setitem(sys.modules, "tomori.vision.client", fake_client)
    session = AsyncMock()
    session.scalar.return_value = 1

    result = await health.health_check(session=session)

    assert result["vision"]["ready"] is ready
    assert result["vision"]["detail"] == (
        "internal detail" if ready else "视觉推理暂不可用"
    )


@pytest.mark.asyncio
async def test_health_does_not_return_vision_exception_details(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        health, "get_settings", lambda: SimpleNamespace(max_upload_size_bytes=3145728)
    )
    fake_client = ModuleType("tomori.vision.client")

    def fail() -> None:
        raise RuntimeError("SYNTHETIC_SECRET_AND_PATH")

    fake_client.__dict__["get_default_vision_client"] = lambda: SimpleNamespace(
        check_readiness=fail
    )
    monkeypatch.setitem(sys.modules, "tomori.vision.client", fake_client)
    session = AsyncMock()
    session.scalar.return_value = 1
    result = await health.health_check(session=session)
    assert result["vision"]["ready"] is False
    assert result["vision"]["detail"] == "视觉推理暂不可用"
    assert "SYNTHETIC_SECRET_AND_PATH" not in str(result)


@pytest.mark.asyncio
async def test_health_db_failure_does_not_expose_exception() -> None:
    session = AsyncMock()
    session.scalar.side_effect = RuntimeError("SYNTHETIC_SECRET_AND_PATH")
    with pytest.raises(AppError) as caught:
        await health.health_check(session=session)
    assert caught.value.http_status == 503
    assert "SYNTHETIC_SECRET_AND_PATH" not in caught.value.message
    assert "SYNTHETIC_SECRET_AND_PATH" not in str(caught.value.details)
