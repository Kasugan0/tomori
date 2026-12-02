"""AI inference and point migration serialize before creating a candidate ticket."""

from __future__ import annotations

import asyncio
from contextvars import ContextVar
from pathlib import Path
from typing import Any

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from integration.conftest import auth_headers_for, make_occluded_fault_png, new_idem_key
from integration.test_task147_region_race import _points, _race
from tomori.models.audit_log import AuditLog
from tomori.models.fault_evidence import FaultEvidence
from tomori.models.fault_ticket import FaultTicket
from tomori.models.lighting_point import LightingPoint
from tomori.services import ticket_service

_hold_migration: ContextVar[bool] = ContextVar(
    "ai_region_hold_migration", default=False
)


async def _ai(client: AsyncClient, headers: dict[str, str], point_id: int) -> Response:
    return await client.post(
        "/api/v1/tickets/ai-candidates",
        headers={**headers, "Idempotency-Key": new_idem_key("ai-region-race")},
        data={"lighting_point_id": str(point_id), "scene_lighting_hint": "night"},
        files=[("files", ("occluded.png", make_occluded_fault_png(), "image/png"))],
    )


async def _assert_waiting(
    engine: AsyncEngine, holder_pid: int, task: asyncio.Task[Response]
) -> None:
    async with AsyncSession(engine) as observer:
        async with asyncio.timeout(15):
            while True:
                await observer.execute(text("SELECT pg_stat_clear_snapshot()"))
                blocked = await observer.scalar(
                    text(
                        "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
                        "WHERE :pid = ANY(pg_blocking_pids(pid)) "
                        "AND query ILIKE '%lighting_points%')"
                    ),
                    {"pid": holder_pid},
                )
                if blocked:
                    return
                assert not task.done(), (
                    "request finished without waiting on the point lock"
                )
                await asyncio.sleep(0.02)


async def test_migration_commits_while_ai_is_in_inference(
    api_client: AsyncClient,
    async_engine: AsyncEngine,
    isolated_upload_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    admin = await auth_headers_for(api_client, "admin")
    inspector = await auth_headers_for(api_client, "inspector1")
    point, outside = await _points(api_client, admin)
    inference_entered = asyncio.Event()
    release_inference = asyncio.Event()
    migration_held = asyncio.Event()
    release_migration = asyncio.Event()
    holder_pid = None
    original_vision = ticket_service._run_vision_on_file
    original_commit = AsyncSession.commit

    async def controlled_vision(*args: Any, **kwargs: Any) -> Any:
        result = await original_vision(*args, **kwargs)
        inference_entered.set()
        await release_inference.wait()
        return result

    async def controlled_commit(session: AsyncSession) -> None:
        nonlocal holder_pid
        if _hold_migration.get():
            holder_pid = await session.scalar(text("SELECT pg_backend_pid()"))
            migration_held.set()
            await release_migration.wait()
        await original_commit(session)

    monkeypatch.setattr(ticket_service, "_run_vision_on_file", controlled_vision)
    monkeypatch.setattr(AsyncSession, "commit", controlled_commit)

    async def migrate() -> Response:
        token = _hold_migration.set(True)
        try:
            return await api_client.patch(
                f"/api/v1/lighting-points/{point['id']}",
                headers=admin,
                json={"region_id": outside["region_id"]},
            )
        finally:
            _hold_migration.reset(token)

    ai_task = asyncio.create_task(_ai(api_client, inspector, point["id"]))
    migration_task = None
    try:
        await asyncio.wait_for(inference_entered.wait(), 15)
        migration_task = asyncio.create_task(migrate())
        await asyncio.wait_for(migration_held.wait(), 15)
        assert holder_pid is not None
        release_inference.set()
        await _assert_waiting(async_engine, holder_pid, ai_task)
        release_migration.set()
        moved, rejected = await asyncio.wait_for(
            asyncio.gather(migration_task, ai_task), 15
        )
    finally:
        release_inference.set()
        release_migration.set()
        tasks = [task for task in (ai_task, migration_task) if task is not None]
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    assert moved.status_code == 200, moved.text
    assert rejected.status_code == 422, rejected.text
    assert rejected.json()["error"]["code"] == "VALIDATION_ERROR"
    denied = await _ai(api_client, inspector, point["id"])
    assert denied.status_code == 403, denied.text
    assert denied.json()["error"]["code"] == "FORBIDDEN_REGION_SCOPE"
    async with AsyncSession(async_engine) as session:
        current = await session.get(LightingPoint, point["id"])
        assert current is not None and current.region_id == outside["region_id"]
        assert not (await session.scalars(select(FaultTicket))).all()
        assert not (await session.scalars(select(FaultEvidence))).all()
        assert not (
            await session.scalars(
                select(AuditLog).where(AuditLog.action == "AI_CANDIDATE_GENERATED")
            )
        ).all()
    files = await asyncio.to_thread(
        lambda: [p for p in isolated_upload_dir.rglob("*") if p.is_file()]
    )
    assert not files


async def test_ai_commit_blocks_migration_and_preserves_associations(
    api_client: AsyncClient, async_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    admin = await auth_headers_for(api_client, "admin")
    inspector = await auth_headers_for(api_client, "inspector1")
    point, outside = await _points(api_client, admin)
    created, rejected = await _race(
        lambda: _ai(api_client, inspector, point["id"]),
        lambda: api_client.patch(
            f"/api/v1/lighting-points/{point['id']}",
            headers=admin,
            json={"region_id": outside["region_id"]},
        ),
        async_engine,
        monkeypatch,
    )
    assert created.status_code == 201, created.text
    assert rejected.status_code == 422, rejected.text
    assert rejected.json()["error"]["code"] == "POINT_HAS_ACTIVE_TICKET"
    ticket = created.json()["ticket"]
    evidence = created.json()["evidences"]
    assert ticket["region_id"] == point["region_id"]
    assert ticket["lighting_point_id"] == point["id"]
    assert len(evidence) == 1 and evidence[0]["ticket_id"] == ticket["id"]
    async with AsyncSession(async_engine) as session:
        current = await session.get(LightingPoint, point["id"])
        stored_ticket = await session.get(FaultTicket, ticket["id"])
        evidences = (await session.scalars(select(FaultEvidence))).all()
        audits = (
            await session.scalars(
                select(AuditLog).where(AuditLog.action == "AI_CANDIDATE_GENERATED")
            )
        ).all()
        assert current is not None and current.region_id == point["region_id"]
        assert (
            stored_ticket is not None and stored_ticket.region_id == current.region_id
        )
        assert stored_ticket.lighting_point_id == current.id
        assert len(evidences) == 1 and evidences[0].id == evidence[0]["id"]
        assert evidences[0].ticket_id == stored_ticket.id
        assert len(audits) == 1 and audits[0].ticket_id == stored_ticket.id
        assert audits[0].response_status == 201
