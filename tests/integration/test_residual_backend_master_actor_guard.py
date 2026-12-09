"""Master-data writes revalidate actors and serialize with credential revocation."""

from __future__ import annotations

import asyncio
from typing import Any
from uuid import uuid4

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from integration.conftest import auth_headers_for
from integration.test_task184_actor_guard_concurrency import _wait_for_advisory_waiter
from tomori.api import deps
from tomori.api.v1 import master_data
from tomori.models.audit_log import AuditLog
from tomori.models.business_rule import BusinessRule
from tomori.models.facility_asset import FacilityAsset
from tomori.models.lighting_point import LightingPoint
from tomori.models.maintenance_region import MaintenanceRegion
from tomori.services.auth import get_account_role_code
from tomori.services.authorization import guard_actor_write


async def _prepare(client: AsyncClient, headers: dict[str, str]) -> dict[str, Any]:
    suffix = uuid4().hex[:12]
    region = await client.post(
        "/api/v1/regions",
        headers=headers,
        json={"region_code": f"GUARD-{suffix}", "name": "Guard", "level": 3},
    )
    assert region.status_code == 201, region.text
    region_id = region.json()["id"]
    me = await client.get("/api/v1/auth/me", headers=headers)
    assert me.status_code == 200, me.text
    scope = await client.post(
        "/api/v1/scope-authorizations",
        headers=headers,
        json={
            "account_id": me.json()["account"]["id"],
            "region_id": region_id,
            "scope_type": "MANAGE",
        },
    )
    assert scope.status_code == 201, scope.text
    point = await client.post(
        "/api/v1/lighting-points",
        headers=headers,
        json={
            "point_code": f"GUARD-{suffix}",
            "region_id": region_id,
            "name": "Guard",
            "road_name": "Guard road",
            "road_level": "MAIN",
            "longitude": 113,
            "latitude": 34,
        },
    )
    assert point.status_code == 201, point.text
    point_id = point.json()["id"]
    asset = await client.post(
        "/api/v1/facility-assets",
        headers=headers,
        json={
            "asset_code": f"GUARD-{suffix}",
            "lighting_point_id": point_id,
            "asset_type": "LUMINAIRE",
            "name": "Guard",
        },
    )
    assert asset.status_code == 201, asset.text
    rules = await client.get(
        "/api/v1/business-rules?rule_code=sla_policy&is_active=true", headers=headers
    )
    assert rules.status_code == 200, rules.text
    rule = rules.json()["items"][0]
    return {
        "suffix": suffix,
        "region": region_id,
        "point": point_id,
        "asset": asset.json()["id"],
        "rule": rule,
    }


def _request(operation: str, data: dict[str, Any]) -> tuple[str, str, dict[str, Any]]:
    suffix = data["suffix"]
    requests: dict[str, tuple[str, str, dict[str, Any]]] = {
        "region_create": (
            "POST",
            "/api/v1/regions",
            {"region_code": f"NEW-{suffix}", "name": "New", "level": 3},
        ),
        "region_patch": (
            "PATCH",
            f"/api/v1/regions/{data['region']}",
            {"parent_region_id": None, "name": "Changed"},
        ),
        "point_create": (
            "POST",
            "/api/v1/lighting-points",
            {
                "point_code": f"NEW-{suffix}",
                "region_id": data["region"],
                "name": "New",
                "road_name": "Guard road",
                "road_level": "MAIN",
                "longitude": 113,
                "latitude": 34,
            },
        ),
        "point_patch": (
            "PATCH",
            f"/api/v1/lighting-points/{data['point']}",
            {"name": "Changed"},
        ),
        "asset_create": (
            "POST",
            "/api/v1/facility-assets",
            {
                "asset_code": f"NEW-{suffix}",
                "lighting_point_id": data["point"],
                "asset_type": "LUMINAIRE",
                "name": "New",
            },
        ),
        "asset_patch": (
            "PATCH",
            f"/api/v1/facility-assets/{data['asset']}",
            {"name": "Changed"},
        ),
        "rule_create": (
            "POST",
            "/api/v1/business-rules",
            {"rule_code": "sla_policy", "rule_value": data["rule"]["rule_value"]},
        ),
        "rule_patch": (
            "PATCH",
            f"/api/v1/business-rules/{data['rule']['id']}",
            {"description": "Changed"},
        ),
    }
    return requests[operation]


async def _snapshot(engine: AsyncEngine) -> tuple[Any, ...]:
    rows: list[Any] = []
    async with AsyncSession(engine) as session:
        for model in (
            MaintenanceRegion,
            LightingPoint,
            FacilityAsset,
            BusinessRule,
            AuditLog,
        ):
            rows.append(
                tuple(
                    (
                        await session.execute(
                            select(model.__table__).order_by(model.id)
                        )
                    ).all()
                )
            )
    return tuple(rows)


@pytest.mark.parametrize(
    "operation",
    [
        "region_create",
        "region_patch",
        "point_create",
        "point_patch",
        "asset_create",
        "asset_patch",
        "rule_create",
        "rule_patch",
    ],
)
async def test_master_writes_reject_revoked_actor(
    operation: str,
    api_client: AsyncClient,
    async_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    actor = await auth_headers_for(api_client, "admin")
    data = await _prepare(api_client, actor)
    method, path, payload = _request(operation, data)
    entered, resume = asyncio.Event(), asyncio.Event()
    events: list[str] = []
    request_task: asyncio.Task[Response] | None = None

    async def pause_role(session: AsyncSession, account_id: int) -> str | None:
        role = await get_account_role_code(session, account_id)
        if asyncio.current_task() is request_task:
            entered.set()
            await asyncio.wait_for(resume.wait(), 15)
        return role

    async def tracked_guard(*args: Any, **kwargs: Any) -> Any:
        if asyncio.current_task() is request_task:
            events.append("actor")
        return await guard_actor_write(*args, **kwargs)

    monkeypatch.setattr(deps, "get_account_role_code", pause_role)
    monkeypatch.setattr(master_data, "guard_actor_write", tracked_guard)
    request_task = asyncio.create_task(
        api_client.request(method, path, headers=actor, json=payload)
    )
    try:
        await asyncio.wait_for(entered.wait(), 15)
        assert events == []
        logout = await api_client.post("/api/v1/auth/logout", headers=actor)
        assert logout.status_code == 200, logout.text
        before = await _snapshot(async_engine)
        resume.set()
        response = await asyncio.wait_for(request_task, 15)
    finally:
        resume.set()
        if not request_task.done():
            request_task.cancel()
        await asyncio.gather(request_task, return_exceptions=True)
    assert response.status_code == 401, response.text
    assert response.json()["error"]["code"] == "TOKEN_INVALID"
    assert events == ["actor"]
    assert await _snapshot(async_engine) == before


@pytest.mark.parametrize("operation", ["region_patch", "rule_create"])
@pytest.mark.parametrize("first", ["write", "logout"])
async def test_master_locks_serialize_with_logout(
    operation: str,
    first: str,
    api_client: AsyncClient,
    async_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    actor = await auth_headers_for(api_client, "admin")
    data = await _prepare(api_client, actor)
    method, path, payload = _request(operation, data)
    lock_name = (
        "tomori:region-tree"
        if operation == "region_patch"
        else "tomori:business-rule:sla_policy"
    )
    entered, release, captured = asyncio.Event(), asyncio.Event(), asyncio.Event()
    requests: list[asyncio.Task[Response]] = []
    pids: dict[asyncio.Task[Response], int] = {}
    original_execute, original_commit = AsyncSession.execute, AsyncSession.commit

    async def execute(
        session: AsyncSession, statement: Any, *args: Any, **kwargs: Any
    ) -> Any:
        current = asyncio.current_task()
        if (
            current in requests
            and current not in pids
            and "pg_advisory_xact_lock" in str(statement)
        ):
            assert current is not None
            pids[current] = (
                await original_execute(session, text("SELECT pg_backend_pid()"))
            ).scalar_one()
            if len(pids) == 2:
                captured.set()
        return await original_execute(session, statement, *args, **kwargs)

    async def commit(session: AsyncSession) -> None:
        if asyncio.current_task() is requests[0]:
            entered.set()
            await asyncio.wait_for(release.wait(), 15)
        await original_commit(session)

    async def request(kind: str) -> Response:
        if kind == "logout":
            return await api_client.post("/api/v1/auth/logout", headers=actor)
        return await api_client.request(method, path, headers=actor, json=payload)

    monkeypatch.setattr(AsyncSession, "execute", execute)
    monkeypatch.setattr(AsyncSession, "commit", commit)
    before = await _snapshot(async_engine)
    second = "logout" if first == "write" else "write"
    requests.append(asyncio.create_task(request(first)))
    try:
        await asyncio.wait_for(entered.wait(), 15)
        requests.append(asyncio.create_task(request(second)))
        await asyncio.wait_for(captured.wait(), 15)
        await _wait_for_advisory_waiter(
            async_engine, pids[requests[0]], pids[requests[1]]
        )
        if first == "write":
            async with AsyncSession(async_engine) as observer:
                available = await observer.scalar(
                    text(
                        "SELECT pg_try_advisory_xact_lock(hashtextextended(:name, 0))"
                    ),
                    {"name": lock_name},
                )
                assert available is False
        release.set()
        responses = await asyncio.wait_for(asyncio.gather(*requests), 15)
    finally:
        release.set()
        for pending in requests:
            if not pending.done():
                pending.cancel()
        await asyncio.gather(*requests, return_exceptions=True)
    assert responses[0].status_code == (
        201 if first == "write" and operation == "rule_create" else 200
    ), responses[0].text
    assert responses[1].status_code == (200 if second == "logout" else 401), responses[
        1
    ].text
    if second == "write":
        assert responses[1].json()["error"]["code"] == "TOKEN_INVALID"
    async with AsyncSession(async_engine) as observer:
        assert (
            await observer.scalar(
                text("SELECT pg_try_advisory_xact_lock(hashtextextended(:name, 0))"),
                {"name": lock_name},
            )
            is True
        )
        remaining = await observer.scalar(
            text(
                "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND pid "
                "= ANY(:pids)"
            ),
            {"pids": list(pids.values())},
        )
        assert remaining == 0
    after = await _snapshot(async_engine)
    if first == "logout":
        assert after[:4] == before[:4]
    else:
        assert after[:4] != before[:4]
