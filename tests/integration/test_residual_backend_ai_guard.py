"""AI inference must recheck authorization and location before persisting results."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from integration.conftest import (
    auth_headers_for,
    login_user,
    make_night_normal_lit_png,
    make_occluded_fault_png,
    new_idem_key,
)
from integration.test_residual_backend_role_contract import _scope
from integration.test_task147_region_race import _points
from tomori.api.v1 import tickets
from tomori.models.audit_log import AuditLog
from tomori.models.fault_evidence import FaultEvidence
from tomori.models.fault_ticket import FaultTicket
from tomori.models.lighting_point import LightingPoint
from tomori.services.authorization import guard_actor_write
from tomori.services.tickets import service as ticket_service
from tomori.services.tickets.ai import _run_vision_on_file


async def _ai(
    client: AsyncClient, headers: dict[str, str], data: dict[str, str], *, fault: bool
) -> Response:
    image = make_occluded_fault_png() if fault else make_night_normal_lit_png()
    return await client.post(
        "/api/v1/tickets/ai-candidates",
        headers={**headers, "Idempotency-Key": new_idem_key("ai-guard")},
        data={**data, "scene_lighting_hint": "night"},
        files=[("files", ("inspection.png", image, "image/png"))],
    )


async def _assert_no_results(engine: AsyncEngine, upload_dir: Path) -> None:
    async with AsyncSession(engine) as session:
        assert not (await session.scalars(select(FaultTicket))).all()
        assert not (await session.scalars(select(FaultEvidence))).all()
        assert not (
            await session.scalars(
                select(AuditLog).where(AuditLog.action == "AI_CANDIDATE_GENERATED")
            )
        ).all()
    files = await asyncio.to_thread(
        lambda: [path for path in upload_dir.rglob("*") if path.is_file()]
    )
    assert not files


@pytest.mark.parametrize(
    ("fault", "region_only"),
    [(False, False), (True, False), (False, True)],
    ids=["zero-point", "positive-point", "zero-region-only"],
)
async def test_scope_revoked_during_inference_is_rechecked(
    fault: bool,
    region_only: bool,
    api_client: AsyncClient,
    async_engine: AsyncEngine,
    isolated_upload_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    admin = await auth_headers_for(api_client, "admin")
    inspector = await auth_headers_for(api_client, "inspector1")
    point, _ = await _points(api_client, admin)
    scope_id = await _scope(async_engine, "inspector1", "INSPECT")
    entered = asyncio.Event()
    release = asyncio.Event()
    original = _run_vision_on_file

    async def paused_vision(*args: Any, **kwargs: Any) -> Any:
        result = await original(*args, **kwargs)
        entered.set()
        await asyncio.wait_for(release.wait(), 15)
        return result

    monkeypatch.setattr(ticket_service, "_run_vision_on_file", paused_vision)
    target = (
        {"region_id": str(point["region_id"])}
        if region_only
        else {"lighting_point_id": str(point["id"])}
    )
    task = asyncio.create_task(_ai(api_client, inspector, target, fault=fault))
    try:
        await asyncio.wait_for(entered.wait(), 15)
        revoked = await asyncio.wait_for(
            api_client.delete(
                f"/api/v1/scope-authorizations/{scope_id}", headers=admin
            ),
            15,
        )
        assert revoked.status_code == 200, revoked.text
        release.set()
        response = await asyncio.wait_for(task, 15)
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    assert response.status_code == 403, response.text
    assert response.json()["error"]["code"] == "FORBIDDEN_REGION_SCOPE"
    await _assert_no_results(async_engine, isolated_upload_dir)


async def test_zero_candidate_rechecks_point_region_after_inference(
    api_client: AsyncClient,
    async_engine: AsyncEngine,
    isolated_upload_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    admin = await auth_headers_for(api_client, "admin")
    inspector = await auth_headers_for(api_client, "inspector1")
    point, outside = await _points(api_client, admin)
    entered = asyncio.Event()
    release = asyncio.Event()
    original = _run_vision_on_file

    async def paused_vision(*args: Any, **kwargs: Any) -> Any:
        result = await original(*args, **kwargs)
        entered.set()
        await asyncio.wait_for(release.wait(), 15)
        return result

    monkeypatch.setattr(ticket_service, "_run_vision_on_file", paused_vision)
    task = asyncio.create_task(
        _ai(api_client, inspector, {"lighting_point_id": str(point["id"])}, fault=False)
    )
    try:
        await asyncio.wait_for(entered.wait(), 15)
        moved = await asyncio.wait_for(
            api_client.patch(
                f"/api/v1/lighting-points/{point['id']}",
                headers=admin,
                json={"region_id": outside["region_id"]},
            ),
            15,
        )
        assert moved.status_code == 200, moved.text
        release.set()
        response = await asyncio.wait_for(task, 15)
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"
    await _assert_no_results(async_engine, isolated_upload_dir)


@pytest.mark.parametrize("fault", [False, True], ids=["zero", "positive"])
async def test_actor_disabled_during_inference_is_rejected(
    fault: bool,
    api_client: AsyncClient,
    async_engine: AsyncEngine,
    isolated_upload_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    admin = await auth_headers_for(api_client, "admin")
    login = await login_user(api_client, "inspector1")
    inspector = {"Authorization": f"Bearer {login['access_token']}"}
    point, _ = await _points(api_client, admin)
    entered = asyncio.Event()
    release = asyncio.Event()
    original = _run_vision_on_file

    async def paused_vision(*args: Any, **kwargs: Any) -> Any:
        result = await original(*args, **kwargs)
        entered.set()
        await asyncio.wait_for(release.wait(), 15)
        return result

    monkeypatch.setattr(ticket_service, "_run_vision_on_file", paused_vision)
    task = asyncio.create_task(
        _ai(api_client, inspector, {"lighting_point_id": str(point["id"])}, fault=fault)
    )
    try:
        await asyncio.wait_for(entered.wait(), 15)
        disabled = await asyncio.wait_for(
            api_client.patch(
                f"/api/v1/accounts/{login['account']['id']}",
                headers=admin,
                json={"status": "DISABLED"},
            ),
            15,
        )
        assert disabled.status_code == 200, disabled.text
        release.set()
        response = await asyncio.wait_for(task, 15)
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    assert response.status_code == 401, response.text
    assert response.json()["error"]["code"] == "TOKEN_INVALID"
    await _assert_no_results(async_engine, isolated_upload_dir)


@pytest.mark.parametrize("fault", [False, True], ids=["zero", "positive"])
async def test_actor_guard_precedes_point_lock(
    fault: bool, api_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    admin = await auth_headers_for(api_client, "admin")
    inspector = await auth_headers_for(api_client, "inspector1")
    point, _ = await _points(api_client, admin)
    events: list[str] = []
    original_vision = _run_vision_on_file
    original_guard = guard_actor_write
    original_scalar = AsyncSession.scalar

    async def vision(*args: Any, **kwargs: Any) -> Any:
        result = await original_vision(*args, **kwargs)
        events.append("inference")
        return result

    async def guard(*args: Any, **kwargs: Any) -> Any:
        result = await original_guard(*args, **kwargs)
        events.append("actor")
        return result

    async def scalar(
        session: AsyncSession, statement: Any, *args: Any, **kwargs: Any
    ) -> Any:
        if getattr(statement, "_for_update_arg", None) is not None and any(
            column.get("entity") is LightingPoint
            for column in getattr(statement, "column_descriptions", ())
        ):
            events.append("point")
        return await original_scalar(session, statement, *args, **kwargs)

    monkeypatch.setattr(ticket_service, "_run_vision_on_file", vision)
    monkeypatch.setattr(tickets, "guard_actor_write", guard)
    monkeypatch.setattr(AsyncSession, "scalar", scalar)
    response = await _ai(
        api_client, inspector, {"lighting_point_id": str(point["id"])}, fault=fault
    )
    assert response.status_code == (201 if fault else 200), response.text
    assert events == ["inference", "actor", "point"]
