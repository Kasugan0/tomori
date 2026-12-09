"""Region tree validation and concurrent reparenting regressions."""

from __future__ import annotations

import asyncio
from typing import cast
from uuid import uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from integration.conftest import auth_headers_for
from tomori.api.v1 import master_data
from tomori.models.audit_log import AuditLog
from tomori.models.maintenance_region import MaintenanceRegion


async def _create_region(
    client: AsyncClient, headers: dict[str, str], code: str, parent: int | None = None
) -> int:
    response = await client.post(
        "/api/v1/regions",
        headers=headers,
        json={"region_code": code, "name": code, "parent_region_id": parent},
    )
    assert response.status_code == 201, response.text
    return cast(int, response.json()["id"])


async def test_region_parent_validation_and_updates(
    api_client: AsyncClient, async_engine: AsyncEngine
) -> None:
    headers = await auth_headers_for(api_client, "admin")
    a = await _create_region(api_client, headers, "cycle-a")
    b = await _create_region(api_client, headers, "cycle-b", a)
    c = await _create_region(api_client, headers, "cycle-c", b)
    d = await _create_region(api_client, headers, "cycle-d")
    audit_count = (
        select(func.count())
        .select_from(AuditLog)
        .where(
            AuditLog.action == "REGION_UPDATED",
            AuditLog.resource_type == "REGION",
            AuditLog.resource_id == a,
            AuditLog.response_status == 200,
        )
    )
    async with AsyncSession(async_engine) as session:
        before = await session.scalar(audit_count)

    for parent in (a, b, c):
        response = await api_client.patch(
            f"/api/v1/regions/{a}",
            headers=headers,
            json={"parent_region_id": parent, "name": "must-not-persist"},
        )
        assert response.status_code == 422, response.text
        assert response.json()["error"]["code"] == "VALIDATION_ERROR"

    missing = 999999999
    created = await api_client.post(
        "/api/v1/regions",
        headers=headers,
        json={
            "region_code": "cycle-missing",
            "name": "missing",
            "parent_region_id": missing,
        },
    )
    assert created.status_code == 404, created.text
    assert created.json()["error"]["code"] == "RESOURCE_NOT_FOUND"
    updated = await api_client.patch(
        f"/api/v1/regions/{a}",
        headers=headers,
        json={"parent_region_id": missing, "name": "must-not-persist"},
    )
    assert updated.status_code == 404, updated.text
    assert updated.json()["error"]["code"] == "RESOURCE_NOT_FOUND"
    async with AsyncSession(async_engine) as session:
        assert await session.scalar(audit_count) == before

    listing = await api_client.get("/api/v1/regions", headers=headers)
    assert listing.status_code == 200
    regions = {row["id"]: row for row in listing.json()}
    assert regions[a]["parent_region_id"] is None
    assert regions[a]["name"] == "cycle-a"
    assert all(row["region_code"] != "cycle-missing" for row in regions.values())

    moved = await api_client.patch(
        f"/api/v1/regions/{b}", headers=headers, json={"parent_region_id": d}
    )
    assert moved.status_code == 200, moved.text
    assert moved.json()["parent_region_id"] == d
    async with AsyncSession(async_engine) as session:
        region = await session.get(MaintenanceRegion, b)
        assert region is not None
        assert region.parent_region_id == d
    detached = await api_client.patch(
        f"/api/v1/regions/{b}", headers=headers, json={"parent_region_id": None}
    )
    assert detached.status_code == 200, detached.text
    assert detached.json()["parent_region_id"] is None
    async with AsyncSession(async_engine) as session:
        region = await session.get(MaintenanceRegion, b)
        assert region is not None
        assert region.parent_region_id is None


async def test_concurrent_opposite_reparenting_is_acyclic(
    api_client: AsyncClient, async_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    headers = await auth_headers_for(api_client, "admin")
    a = await _create_region(api_client, headers, "race-a")
    b = await _create_region(api_client, headers, "race-b")
    request_ids = {a: uuid4(), b: uuid4()}
    request_pids: dict[int, int] = {}
    validate_parent = master_data._validate_region_parent

    async def capture_pid(
        session: AsyncSession, parent_id: int | None, *, region_id: int | None = None
    ) -> None:
        assert region_id is not None
        pid = await session.scalar(text("SELECT pg_backend_pid()"))
        assert isinstance(pid, int)
        request_pids[region_id] = pid
        await validate_parent(session, parent_id, region_id=region_id)

    monkeypatch.setattr(master_data, "_validate_region_parent", capture_pid)
    waiters = text(
        """
        SELECT count(*) FROM unnest(CAST(:request_pids AS integer[])) AS requests(pid)
        WHERE :holder_pid = ANY(pg_blocking_pids(pid))
        """
    )
    async with (
        AsyncSession(async_engine) as holder,
        AsyncSession(async_engine) as observer,
    ):
        await holder.execute(
            text(
                "SELECT "
                "pg_advisory_xact_lock(hashtextextended('tomori:region-tree', 0))"
            )
        )
        pid = await holder.scalar(text("SELECT pg_backend_pid()"))
        assert pid is not None
        tasks = [
            asyncio.create_task(
                api_client.patch(
                    f"/api/v1/regions/{child}",
                    headers={**headers, "X-Request-Id": str(request_ids[child])},
                    json={"parent_region_id": parent, "name": f"changed-{child}"},
                )
            )
            for child, parent in ((a, b), (b, a))
        ]
        try:
            async with asyncio.timeout(15):
                while True:
                    if set(request_pids) == {a, b}:
                        pids = list(request_pids.values())
                        assert len(set(pids)) == 2
                        if (
                            await observer.scalar(
                                waiters, {"request_pids": pids, "holder_pid": pid}
                            )
                            == 2
                        ):
                            break
                    await asyncio.sleep(0.02)
            await holder.commit()
            responses = await asyncio.wait_for(asyncio.gather(*tasks), timeout=15)
        finally:
            await holder.rollback()
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    assert sorted(response.status_code for response in responses) == [200, 422]
    rejected = next(response for response in responses if response.status_code == 422)
    assert rejected.json()["error"]["code"] == "VALIDATION_ERROR"
    winner = (a, b)[
        next(i for i, response in enumerate(responses) if response.status_code == 200)
    ]
    loser = b if winner == a else a
    async with AsyncSession(async_engine) as session:
        rows = (await session.scalars(select(MaintenanceRegion))).all()
        parents = {row.id: row.parent_region_id for row in rows}
        names = {row.id: row.name for row in rows}
        audits = (
            await session.scalars(
                select(AuditLog).where(
                    AuditLog.request_id.in_(list(request_ids.values())),
                    AuditLog.action == "REGION_UPDATED",
                )
            )
        ).all()
    assert len(audits) == 1
    assert audits[0].request_id == request_ids[winner]
    assert audits[0].resource_id == winner
    assert audits[0].response_status == 200
    assert parents[winner] == loser
    assert parents[loser] is None
    assert names[winner] == f"changed-{winner}"
    assert names[loser] == ("race-a" if loser == a else "race-b")
    for region_id in parents:
        seen: set[int] = set()
        current: int | None = region_id
        while current is not None:
            assert current not in seen
            seen.add(current)
            current = parents[current]
