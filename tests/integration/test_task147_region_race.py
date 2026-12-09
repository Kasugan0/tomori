"""Point migration and manual ticket creation serialize on the point row."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from contextvars import ContextVar
from typing import Any

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from integration.conftest import auth_headers_for, new_idem_key
from tomori.models.fault_ticket import FaultTicket
from tomori.models.lighting_point import LightingPoint

_hold_commit: ContextVar[bool] = ContextVar("task147_hold_commit", default=False)
_track_waiter: ContextVar[bool] = ContextVar("task147_track_waiter", default=False)


async def _points(
    client: AsyncClient, headers: dict[str, str]
) -> tuple[dict[str, Any], dict[str, Any]]:
    response = await client.get("/api/v1/lighting-points", headers=headers)
    assert response.status_code == 200, response.text
    points = {point["point_code"]: point for point in response.json()["items"]}
    return points["SL-ZZ-JS-0001"], points["SL-ZZ-ZD-0001"]


async def _ticket(
    client: AsyncClient, headers: dict[str, str], point_id: int
) -> Response:
    return await client.post(
        "/api/v1/tickets",
        headers={**headers, "Idempotency-Key": new_idem_key("region-race")},
        json={
            "lighting_point_id": point_id,
            "fault_type": "LAMP_OUT",
            "title": "区域竞态",
        },
    )


async def _race(
    first: Callable[[], Coroutine[Any, Any, Response]],
    second: Callable[[], Coroutine[Any, Any, Response]],
    engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Response, Response]:
    held = asyncio.Event()
    release = asyncio.Event()
    waiter_ready = asyncio.Event()
    holder_pid = None
    waiter_pid = None
    original_commit = AsyncSession.commit
    original_scalar = AsyncSession.scalar

    async def controlled_commit(session: AsyncSession) -> None:
        nonlocal holder_pid
        if _hold_commit.get():
            holder_pid = await original_scalar(session, text("SELECT pg_backend_pid()"))
            held.set()
            await asyncio.wait_for(release.wait(), timeout=35)
        await original_commit(session)

    async def tracked_scalar(
        session: AsyncSession, statement: Any, *args: Any, **kwargs: Any
    ) -> Any:
        nonlocal waiter_pid
        sql = str(statement).upper()
        if _track_waiter.get() and "LIGHTING_POINTS" in sql and "FOR UPDATE" in sql:
            waiter_pid = await original_scalar(session, text("SELECT pg_backend_pid()"))
            waiter_ready.set()
        return await original_scalar(session, statement, *args, **kwargs)

    monkeypatch.setattr(AsyncSession, "commit", controlled_commit)
    monkeypatch.setattr(AsyncSession, "scalar", tracked_scalar)

    async def run_first() -> Response:
        token = _hold_commit.set(True)
        try:
            return await first()
        finally:
            _hold_commit.reset(token)

    async def run_second() -> Response:
        token = _track_waiter.set(True)
        try:
            return await second()
        finally:
            _track_waiter.reset(token)

    first_task = asyncio.create_task(run_first())
    second_task: asyncio.Task[Response] | None = None
    try:
        await asyncio.wait_for(held.wait(), timeout=15)
        assert holder_pid is not None
        second_task = asyncio.create_task(run_second())
        await asyncio.wait_for(waiter_ready.wait(), timeout=15)
        assert waiter_pid is not None and waiter_pid != holder_pid
        async with AsyncSession(engine) as observer:
            async with asyncio.timeout(15):
                while True:
                    await observer.execute(text("SELECT pg_stat_clear_snapshot()"))
                    blocked = await observer.scalar(
                        text(
                            "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
                            "WHERE pid = :waiter_pid AND wait_event_type = 'Lock' "
                            "AND :holder_pid = ANY(pg_blocking_pids(pid)) "
                            "AND query ILIKE '%lighting_points%' "
                            "AND query ILIKE '%for update%')"
                        ),
                        {"holder_pid": holder_pid, "waiter_pid": waiter_pid},
                    )
                    if blocked:
                        break
                    assert not second_task.done(), (
                        "second request finished without waiting on the point"
                    )
                    await asyncio.sleep(0.02)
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
        for task in done:
            if not task.cancelled():
                task.exception()
        assert not pending, "race tasks did not stop after cancellation"


async def _assert_state(
    engine: AsyncEngine, point_id: int, region_id: int, ticket_id: int
) -> None:
    async with AsyncSession(engine) as session:
        point = await session.get(LightingPoint, point_id)
        tickets = (
            await session.scalars(
                select(FaultTicket).where(FaultTicket.lighting_point_id == point_id)
            )
        ).all()
        assert point is not None and point.region_id == region_id
        assert len(tickets) == 1
        assert tickets[0].id == ticket_id
        assert tickets[0].region_id == region_id


async def test_migration_locks_first_then_rechecks_inspector_scope(
    api_client: AsyncClient, async_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    admin = await auth_headers_for(api_client, "admin")
    inspector = await auth_headers_for(api_client, "inspector1")
    point, outside = await _points(api_client, admin)
    moved, denied = await _race(
        lambda: api_client.patch(
            f"/api/v1/lighting-points/{point['id']}",
            headers=admin,
            json={"region_id": outside["region_id"]},
        ),
        lambda: _ticket(api_client, inspector, point["id"]),
        async_engine,
        monkeypatch,
    )
    assert moved.status_code == 200, moved.text
    assert denied.status_code == 403, denied.text
    assert denied.json()["error"]["code"] == "FORBIDDEN_REGION_SCOPE"
    created = await _ticket(api_client, admin, point["id"])
    assert created.status_code == 201, created.text
    await _assert_state(
        async_engine, point["id"], outside["region_id"], created.json()["id"]
    )


async def test_ticket_locks_first_then_migration_rechecks_active_tickets(
    api_client: AsyncClient, async_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    admin = await auth_headers_for(api_client, "admin")
    inspector = await auth_headers_for(api_client, "inspector1")
    point, outside = await _points(api_client, admin)
    created, rejected = await _race(
        lambda: _ticket(api_client, inspector, point["id"]),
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
    await _assert_state(
        async_engine, point["id"], point["region_id"], created.json()["id"]
    )
