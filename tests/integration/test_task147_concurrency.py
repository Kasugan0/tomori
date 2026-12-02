"""Real PostgreSQL concurrency regressions for rule publication and ticket numbers."""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from httpx import AsyncClient, Response
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from integration.conftest import auth_headers_for, new_idem_key
from tomori.models.audit_log import AuditLog
from tomori.models.business_rule import BusinessRule
from tomori.models.fault_ticket import FaultTicket


async def _wait_for_advisory_waiters(session: AsyncSession, holder_pid: int) -> None:
    statement = text(
        """
        SELECT count(*)
        FROM pg_locks holder
        JOIN pg_locks waiter ON waiter.locktype = holder.locktype
          AND waiter.database IS NOT DISTINCT FROM holder.database
          AND waiter.classid IS NOT DISTINCT FROM holder.classid
          AND waiter.objid IS NOT DISTINCT FROM holder.objid
          AND waiter.objsubid IS NOT DISTINCT FROM holder.objsubid
        WHERE holder.pid = :pid AND holder.locktype = 'advisory' AND holder.granted
          AND NOT waiter.granted
        """
    )
    async with asyncio.timeout(15):
        while await session.scalar(statement, {"pid": holder_pid}) != 2:  # noqa: ASYNC110
            await asyncio.sleep(0.02)


async def _concurrent_posts_behind_lock(
    engine: AsyncEngine, lock_name: str, posts: list[Coroutine[Any, Any, Response]]
) -> list[Response]:
    async with AsyncSession(engine) as holder, AsyncSession(engine) as observer:
        await holder.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:name, 0))"),
            {"name": lock_name},
        )
        pid = await holder.scalar(text("SELECT pg_backend_pid()"))
        assert pid is not None
        tasks = [asyncio.create_task(post) for post in posts]
        try:
            await _wait_for_advisory_waiters(observer, pid)
            await holder.commit()
            return list(await asyncio.wait_for(asyncio.gather(*tasks), timeout=15))
        finally:
            await holder.rollback()
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


async def test_same_rule_code_concurrent_publish(
    api_client: AsyncClient, async_engine: AsyncEngine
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

    responses = await _concurrent_posts_behind_lock(
        async_engine,
        f"tomori:business-rule:{code}",
        [
            api_client.post(
                "/api/v1/business-rules",
                headers=headers,
                json={"rule_code": code, "rule_value": {"ttl_hours": hours}},
            )
            for hours in (48, 72)
        ],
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


async def test_distinct_points_concurrent_ticket_numbers(
    api_client: AsyncClient, async_engine: AsyncEngine
) -> None:
    headers = await auth_headers_for(api_client, "admin")
    region = await api_client.post(
        "/api/v1/regions",
        headers=headers,
        json={"region_code": "task147", "name": "task147"},
    )
    assert region.status_code == 201
    point_ids = []
    for index in range(2):
        point = await api_client.post(
            "/api/v1/lighting-points",
            headers=headers,
            json={
                "point_code": f"task147-{index}",
                "region_id": region.json()["id"],
                "name": f"task147-{index}",
                "road_name": "task147",
                "road_level": "BRANCH",
                "longitude": 0,
                "latitude": 0,
            },
        )
        assert point.status_code == 201, point.text
        point_ids.append(point.json()["id"])

    keys = [new_idem_key(f"task147-{index}") for index in range(2)]
    day = datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y%m%d")
    responses = await _concurrent_posts_behind_lock(
        async_engine,
        f"tomori:ticket-number:{day}",
        [
            api_client.post(
                "/api/v1/tickets",
                headers={**headers, "Idempotency-Key": key},
                json={
                    "lighting_point_id": point_id,
                    "fault_type": "LAMP_OUT",
                    "title": "task147 concurrent ticket",
                    "safety_flag": False,
                },
            )
            for point_id, key in zip(point_ids, keys, strict=True)
        ],
    )
    assert [response.status_code for response in responses] == [201, 201]
    bodies = [response.json() for response in responses]
    assert len({body["id"] for body in bodies}) == 2
    assert len({body["ticket_no"] for body in bodies}) == 2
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
