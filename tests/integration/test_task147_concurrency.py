"""Real PostgreSQL concurrency regressions for rule publication and ticket numbers."""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from integration.conftest import auth_headers_for, new_idem_key
from tomori.db.types import ensure_utc
from tomori.models.audit_log import AuditLog
from tomori.models.business_rule import BusinessRule
from tomori.models.fault_ticket import FaultTicket
from tomori.services.tickets import service as ticket_service


async def _wait_for_advisory_waiters(
    session: AsyncSession, holder_pid: int, expected_pids: set[int]
) -> None:
    assert len(expected_pids) == 2
    assert holder_pid not in expected_pids
    statement = text(
        """
        SELECT waiter.pid
        FROM pg_locks holder
        JOIN pg_locks waiter ON waiter.locktype = holder.locktype
          AND waiter.database IS NOT DISTINCT FROM holder.database
          AND waiter.classid IS NOT DISTINCT FROM holder.classid
          AND waiter.objid IS NOT DISTINCT FROM holder.objid
          AND waiter.objsubid IS NOT DISTINCT FROM holder.objsubid
        WHERE holder.pid = :pid AND holder.locktype = 'advisory' AND holder.granted
          AND NOT waiter.granted
          AND :pid = ANY(pg_blocking_pids(waiter.pid))
        """
    )
    async with asyncio.timeout(15):
        while True:
            waiting_pids = set(
                (await session.scalars(statement, {"pid": holder_pid})).all()
            )
            if waiting_pids == expected_pids:
                return
            await asyncio.sleep(0.02)


async def _concurrent_posts_behind_lock(
    engine: AsyncEngine,
    lock_name: str,
    posts: list[Coroutine[Any, Any, Response]],
    monkeypatch: pytest.MonkeyPatch,
) -> list[Response]:
    original_execute = AsyncSession.execute
    request_pids: dict[asyncio.Task[Any], int] = {}
    captured = asyncio.Event()
    tasks: list[asyncio.Task[Response]] = []

    async def capture_pid(
        session: AsyncSession, statement: Any, *args: Any, **kwargs: Any
    ) -> Any:
        task = asyncio.current_task()
        if (
            task in tasks
            and "pg_advisory_xact_lock" in str(statement)
            and args
            and args[0] == {"lock_name": lock_name}
        ):
            assert task is not None
            pid = await session.scalar(text("SELECT pg_backend_pid()"))
            assert isinstance(pid, int)
            request_pids[task] = pid
            if len(request_pids) == len(posts):
                captured.set()
        return await original_execute(session, statement, *args, **kwargs)

    monkeypatch.setattr(AsyncSession, "execute", capture_pid)
    async with AsyncSession(engine) as holder, AsyncSession(engine) as observer:
        await holder.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:name, 0))"),
            {"name": lock_name},
        )
        pid = await holder.scalar(text("SELECT pg_backend_pid()"))
        assert isinstance(pid, int)
        tasks = [asyncio.create_task(post) for post in posts]
        try:
            await asyncio.wait_for(captured.wait(), timeout=15)
            await _wait_for_advisory_waiters(observer, pid, set(request_pids.values()))
            assert all(not task.done() for task in tasks)
            await holder.commit()
            return list(await asyncio.wait_for(asyncio.gather(*tasks), timeout=15))
        finally:
            await holder.rollback()
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


async def test_same_rule_code_concurrent_publish(
    api_client: AsyncClient, async_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    headers = await auth_headers_for(api_client, "admin")
    code = "ai_candidate_ttl_hours"
    async with AsyncSession(async_engine) as session:
        before = list(
            (
                await session.scalars(
                    select(BusinessRule).where(BusinessRule.rule_code == code)
                )
            ).all()
        )
        previous_max = max((row.version for row in before), default=0)

    request_ids = [uuid4(), uuid4()]
    responses = await _concurrent_posts_behind_lock(
        async_engine,
        f"tomori:business-rule:{code}",
        [
            api_client.post(
                "/api/v1/business-rules",
                headers={**headers, "X-Request-Id": str(request_id)},
                json={"rule_code": code, "rule_value": {"ttl_hours": hours}},
            )
            for hours, request_id in zip((48, 72), request_ids, strict=True)
        ],
        monkeypatch,
    )
    assert [response.status_code for response in responses] == [201, 201]
    bodies = [response.json() for response in responses]
    assert {body["version"] for body in bodies} == {previous_max + 1, previous_max + 2}
    assert len({body["id"] for body in bodies}) == 2

    async with AsyncSession(async_engine) as session:
        rows = list(
            (
                await session.scalars(
                    select(BusinessRule).where(BusinessRule.rule_code == code)
                )
            ).all()
        )
        assert len(rows) == len(before) + 2
        assert len({row.version for row in rows}) == len(rows)
        active = [row for row in rows if row.is_active]
        assert len(active) == 1
        assert active[0].version == previous_max + 2
        assert {row.id for row in rows if row.version > previous_max} == {
            body["id"] for body in bodies
        }
        audits = list(
            (
                await session.scalars(
                    select(AuditLog).where(
                        AuditLog.action == "BUSINESS_RULE_CREATED",
                        AuditLog.resource_id.in_([body["id"] for body in bodies]),
                    )
                )
            ).all()
        )
        assert len(audits) == 2
        by_resource = {audit.resource_id: audit for audit in audits}
        assert set(by_resource) == {body["id"] for body in bodies}
        for body, request_id in zip(bodies, request_ids, strict=True):
            audit = by_resource[body["id"]]
            assert audit.request_id == request_id
            assert audit.resource_type == "BUSINESS_RULE"
            assert audit.response_status == 201
            assert audit.error_code is None
            assert audit.method == "POST"
            assert audit.path == "/api/v1/business-rules"
            assert audit.actor_username == "admin"
            assert audit.actor_role_code == "ADMIN"
            assert audit.business_snapshot_json == {
                "rule_code": code,
                "version": body["version"],
                "raw_request_id": str(request_id),
            }


async def test_distinct_points_concurrent_ticket_numbers(
    api_client: AsyncClient, async_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    headers = await auth_headers_for(api_client, "admin")
    region = await api_client.post(
        "/api/v1/regions",
        headers=headers,
        json={"region_code": "task147", "name": "task147"},
    )
    assert region.status_code == 201, region.text
    region_id = region.json()["id"]

    me = await api_client.get("/api/v1/auth/me", headers=headers)
    assert me.status_code == 200, me.text
    grant = await api_client.post(
        "/api/v1/scope-authorizations",
        headers=headers,
        json={
            "account_id": me.json()["account"]["id"],
            "region_id": region_id,
            "scope_type": "MANAGE",
        },
    )
    assert grant.status_code == 201, grant.text

    point_ids = []
    for index in range(2):
        point = await api_client.post(
            "/api/v1/lighting-points",
            headers=headers,
            json={
                "point_code": f"task147-{index}",
                "region_id": region_id,
                "name": f"task147-{index}",
                "road_name": "task147",
                "road_level": "BRANCH",
                "longitude": 0,
                "latitude": 0,
            },
        )
        assert point.status_code == 201, point.text
        point_ids.append(point.json()["id"])

    fixed_now = datetime(2026, 1, 31, 16, tzinfo=UTC)
    original_ensure_utc = ensure_utc

    def fixed_clock(now: datetime | None = None) -> datetime:
        return original_ensure_utc(fixed_now if now is None else now)

    monkeypatch.setattr(ticket_service, "ensure_utc", fixed_clock)
    keys = [new_idem_key(f"task147-{index}") for index in range(2)]
    request_ids = [uuid4(), uuid4()]
    day = fixed_now.astimezone(ZoneInfo("Asia/Shanghai")).strftime("%Y%m%d")
    prefix = f"FT-{day}-"
    async with AsyncSession(async_engine) as session:
        previous_numbers = list(
            (
                await session.scalars(
                    select(FaultTicket.ticket_no).where(
                        FaultTicket.ticket_no.like(f"{prefix}%")
                    )
                )
            ).all()
        )
    previous_max = max(
        (int(number.rsplit("-", 1)[-1]) for number in previous_numbers), default=0
    )
    responses = await _concurrent_posts_behind_lock(
        async_engine,
        f"tomori:ticket-number:{day}",
        [
            api_client.post(
                "/api/v1/tickets",
                headers={
                    **headers,
                    "Idempotency-Key": key,
                    "X-Request-Id": str(request_id),
                },
                json={
                    "lighting_point_id": point_id,
                    "fault_type": "LAMP_OUT",
                    "title": "task147 concurrent ticket",
                    "safety_flag": False,
                },
            )
            for point_id, key, request_id in zip(
                point_ids, keys, request_ids, strict=True
            )
        ],
        monkeypatch,
    )
    assert [response.status_code for response in responses] == [201, 201]
    bodies = [response.json() for response in responses]
    assert len({body["id"] for body in bodies}) == 2
    assert len({body["ticket_no"] for body in bodies}) == 2
    assert {body["ticket_no"] for body in bodies} == {
        f"{prefix}{previous_max + offset:04d}" for offset in (1, 2)
    }
    assert {body["lighting_point_id"] for body in bodies} == set(point_ids)
    assert all(body["status"] == "PENDING_DISPATCH" for body in bodies)

    async with AsyncSession(async_engine) as session:
        tickets = list(
            (
                await session.scalars(
                    select(FaultTicket).where(
                        FaultTicket.id.in_([b["id"] for b in bodies])
                    )
                )
            ).all()
        )
        assert {
            (ticket.id, ticket.ticket_no, ticket.lighting_point_id)
            for ticket in tickets
        } == {
            (body["id"], body["ticket_no"], body["lighting_point_id"])
            for body in bodies
        }
        audits = list(
            (
                await session.scalars(
                    select(AuditLog).where(AuditLog.idempotency_key.in_(keys))
                )
            ).all()
        )
        assert {
            (audit.idempotency_key, audit.ticket_id, audit.action) for audit in audits
        } == {
            (key, body["id"], "TICKET_CREATED")
            for key, body in zip(keys, bodies, strict=True)
        }
        assert len(audits) == 2
        by_key = {audit.idempotency_key: audit for audit in audits}
        for key, request_id, body in zip(keys, request_ids, bodies, strict=True):
            audit = by_key[key]
            assert audit.request_id == request_id
            assert audit.resource_type == "FAULT_TICKET"
            assert audit.resource_id == body["id"]
            assert audit.response_status == 201
            assert audit.error_code is None
            assert audit.method == "POST"
            assert audit.path == "/api/v1/tickets"
            assert audit.actor_username == "admin"
            assert audit.actor_role_code == "ADMIN"
            assert audit.response_body_json == body
            assert audit.business_snapshot_json == {
                "to_status": "PENDING_DISPATCH",
                "priority": "P3",
                "raw_request_id": str(request_id),
            }
        assert all(ticket.confirmed_at == fixed_now for ticket in tickets)
