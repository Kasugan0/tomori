"""AI inference and point migration serialize before creating a candidate ticket."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from contextvars import ContextVar
from pathlib import Path
from typing import Any

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from integration.conftest import auth_headers_for, make_occluded_fault_png, new_idem_key
from integration.test_task147_region_race import _points
from tomori.models.audit_log import AuditLog
from tomori.models.fault_evidence import FaultEvidence
from tomori.models.fault_ticket import FaultTicket
from tomori.models.lighting_point import LightingPoint
from tomori.services.tickets import service as ticket_service
from tomori.services.tickets.ai import _run_vision_on_file

_hold_migration: ContextVar[bool] = ContextVar(
    "ai_region_hold_migration", default=False
)
_capture_waiter_pid: ContextVar[bool] = ContextVar(
    "ai_region_capture_waiter_pid", default=False
)
_hold_race_commit: ContextVar[bool] = ContextVar(
    "ai_region_hold_race_commit", default=False
)


async def _ai(client: AsyncClient, headers: dict[str, str], point_id: int) -> Response:
    return await client.post(
        "/api/v1/tickets/ai-candidates",
        headers={**headers, "Idempotency-Key": new_idem_key("ai-region-race")},
        data={"lighting_point_id": str(point_id), "scene_lighting_hint": "night"},
        files=[("files", ("occluded.png", make_occluded_fault_png(), "image/png"))],
    )


async def _assert_waiting(
    engine: AsyncEngine,
    holder_pid: int,
    waiter_pid: int,
    task: asyncio.Task[Response],
) -> None:
    async with AsyncSession(engine) as observer:
        async with asyncio.timeout(15):
            while True:
                await observer.execute(text("SELECT pg_stat_clear_snapshot()"))
                blocked = await observer.scalar(
                    text(
                        "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
                        "WHERE pid = :waiter_pid "
                        "AND :holder_pid = ANY(pg_blocking_pids(pid)) "
                        "AND wait_event_type = 'Lock' "
                        "AND query ILIKE '%lighting_points%')"
                    ),
                    {"holder_pid": holder_pid, "waiter_pid": waiter_pid},
                )
                if blocked:
                    return
                assert not task.done(), (
                    "request finished without waiting on the point lock"
                )
                await asyncio.sleep(0.02)


async def _race_with_bound_pids(
    first: Callable[[], Coroutine[Any, Any, Response]],
    second: Callable[[], Coroutine[Any, Any, Response]],
    engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Response, Response]:
    held = asyncio.Event()
    release = asyncio.Event()
    waiter_ready = asyncio.Event()
    holder_pid: int | None = None
    waiter_pid: int | None = None
    original_commit = AsyncSession.commit
    original_scalar = AsyncSession.scalar

    async def controlled_commit(session: AsyncSession) -> None:
        nonlocal holder_pid
        if _hold_race_commit.get():
            holder_pid = await original_scalar(session, text("SELECT pg_backend_pid()"))
            held.set()
            await asyncio.wait_for(release.wait(), timeout=60)
        await original_commit(session)

    async def controlled_scalar(
        session: AsyncSession, statement: Any, *args: Any, **kwargs: Any
    ) -> Any:
        nonlocal waiter_pid
        if (
            _capture_waiter_pid.get()
            and waiter_pid is None
            and getattr(statement, "_for_update_arg", None) is not None
            and any(
                column.get("entity") is LightingPoint
                for column in getattr(statement, "column_descriptions", ())
            )
        ):
            waiter_pid = await original_scalar(session, text("SELECT pg_backend_pid()"))
            waiter_ready.set()
        return await original_scalar(session, statement, *args, **kwargs)

    monkeypatch.setattr(AsyncSession, "commit", controlled_commit)
    monkeypatch.setattr(AsyncSession, "scalar", controlled_scalar)

    async def run_first() -> Response:
        token = _hold_race_commit.set(True)
        try:
            return await first()
        finally:
            _hold_race_commit.reset(token)

    async def run_second() -> Response:
        token = _capture_waiter_pid.set(True)
        try:
            return await second()
        finally:
            _capture_waiter_pid.reset(token)

    first_task = asyncio.create_task(run_first())
    second_task: asyncio.Task[Response] | None = None
    try:
        await asyncio.wait_for(held.wait(), timeout=15)
        assert holder_pid is not None
        second_task = asyncio.create_task(run_second())
        await asyncio.wait_for(waiter_ready.wait(), timeout=15)
        assert waiter_pid is not None
        await _assert_waiting(engine, holder_pid, waiter_pid, second_task)
        release.set()
        return await asyncio.wait_for(
            asyncio.gather(first_task, second_task), timeout=15
        )
    finally:
        release.set()
        tasks = [task for task in (first_task, second_task) if task is not None]
        for task in tasks:
            if not task.done():
                task.cancel()
        done, pending = await asyncio.wait(tasks, timeout=15)
        await asyncio.gather(*done, return_exceptions=True)
        assert not pending, "request tasks did not stop after cancellation"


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
    waiter_pid = None
    waiter_ready = asyncio.Event()
    original_vision = _run_vision_on_file
    original_commit = AsyncSession.commit
    original_scalar = AsyncSession.scalar

    async def controlled_scalar(
        session: AsyncSession, statement: Any, *args: Any, **kwargs: Any
    ) -> Any:
        nonlocal waiter_pid
        if (
            _capture_waiter_pid.get()
            and waiter_pid is None
            and getattr(statement, "_for_update_arg", None) is not None
            and any(
                column.get("entity") is LightingPoint
                for column in getattr(statement, "column_descriptions", ())
            )
        ):
            waiter_pid = await original_scalar(session, text("SELECT pg_backend_pid()"))
            waiter_ready.set()
        return await original_scalar(session, statement, *args, **kwargs)

    async def run_ai() -> Response:
        token = _capture_waiter_pid.set(True)
        try:
            return await _ai(api_client, inspector, point["id"])
        finally:
            _capture_waiter_pid.reset(token)

    async def controlled_vision(*args: Any, **kwargs: Any) -> Any:
        result = await original_vision(*args, **kwargs)
        inference_entered.set()
        await asyncio.wait_for(release_inference.wait(), timeout=60)
        return result

    async def controlled_commit(session: AsyncSession) -> None:
        nonlocal holder_pid
        if _hold_migration.get():
            holder_pid = await session.scalar(text("SELECT pg_backend_pid()"))
            migration_held.set()
            await asyncio.wait_for(release_migration.wait(), timeout=60)
        await original_commit(session)

    monkeypatch.setattr(ticket_service, "_run_vision_on_file", controlled_vision)
    monkeypatch.setattr(AsyncSession, "commit", controlled_commit)
    monkeypatch.setattr(AsyncSession, "scalar", controlled_scalar)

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

    ai_task = asyncio.create_task(run_ai())
    migration_task = None
    try:
        await asyncio.wait_for(inference_entered.wait(), 15)
        migration_task = asyncio.create_task(migrate())
        await asyncio.wait_for(migration_held.wait(), 15)
        assert holder_pid is not None
        release_inference.set()
        await asyncio.wait_for(waiter_ready.wait(), 15)
        assert waiter_pid is not None
        await _assert_waiting(async_engine, holder_pid, waiter_pid, ai_task)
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
        done, pending = await asyncio.wait(tasks, timeout=15)
        await asyncio.gather(*done, return_exceptions=True)
        assert not pending, "request tasks did not stop after cancellation"

    assert moved.status_code == 200, moved.text
    assert rejected.status_code == 422, rejected.text
    assert rejected.json()["error"]["code"] == "VALIDATION_ERROR"
    assert rejected.json()["error"]["message"] == "点位所属区域已变更，请重新提交"
    assert rejected.json()["error"]["details"] == {"region_id": point["region_id"]}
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
    created, rejected = await _race_with_bound_pids(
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
