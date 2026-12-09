"""Lighting point region permissions and historical dispatch visibility."""

from typing import Any
from uuid import uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from integration.conftest import (
    auth_headers_for,
    new_idem_key,
    ticket_operation_headers,
)
from tomori.models.lighting_point import LightingPoint


async def _region(client: AsyncClient, admin: dict[str, str]) -> int:
    response = await client.post(
        "/api/v1/regions",
        json={
            "region_code": f"SCOPE-{uuid4().hex[:24]}",
            "name": "权限区域",
            "level": 3,
        },
        headers=admin,
    )
    assert response.status_code == 201, response.text
    return int(response.json()["id"])


async def _account(client: AsyncClient, headers: dict[str, str]) -> int:
    response = await client.get("/api/v1/auth/me", headers=headers)
    assert response.status_code == 200, response.text
    return int(response.json()["account"]["id"])


async def _grant(
    client: AsyncClient, admin: dict[str, str], account: int, region: int, scope: str
) -> int:
    response = await client.post(
        "/api/v1/scope-authorizations",
        json={"account_id": account, "region_id": region, "scope_type": scope},
        headers=admin,
    )
    assert response.status_code == 201, response.text
    return int(response.json()["id"])


def _payload(region: int, keyword: str) -> dict[str, object]:
    return {
        "point_code": f"{keyword}-{uuid4().hex}",
        "region_id": region,
        "name": f"{keyword} 中文点位",
        "road_name": "权限测试路",
        "road_level": "MAIN",
        "longitude": 113,
        "latitude": 34,
    }


async def _create(
    client: AsyncClient, admin: dict[str, str], payload: dict[str, object]
) -> Any:
    response = await client.post("/api/v1/lighting-points", json=payload, headers=admin)
    assert response.status_code == 201, response.text
    return response.json()


def _forbidden(response: Any, region: int, scope: str) -> None:
    assert response.status_code == 403, response.text
    error = response.json()["error"]
    assert error["code"] == "FORBIDDEN_REGION_SCOPE"
    assert error["details"]["region_id"] == region
    assert error["details"]["required_scope"] == scope


async def _snapshot(engine: AsyncEngine, point_id: int) -> Any:
    async with AsyncSession(engine) as session:
        return (
            await session.execute(
                select(LightingPoint.__table__).where(LightingPoint.id == point_id)
            )
        ).one()


async def test_create_requires_current_manage(api_client: AsyncClient) -> None:
    admin = await auth_headers_for(api_client, "admin")
    account = await _account(api_client, admin)
    allowed = await _region(api_client, admin)
    denied = await _region(api_client, admin)
    await _grant(api_client, admin, account, allowed, "MANAGE")
    payload = _payload(allowed, "create")
    created = await _create(api_client, admin, payload)
    assert created["region_id"] == allowed
    rejected = await api_client.post(
        "/api/v1/lighting-points", json=_payload(denied, "denied"), headers=admin
    )
    _forbidden(rejected, denied, "MANAGE")


@pytest.mark.parametrize("missing", ["source", "target"])
async def test_patch_requires_manage_in_both_regions(
    api_client: AsyncClient, async_engine: AsyncEngine, missing: str
) -> None:
    admin = await auth_headers_for(api_client, "admin")
    account = await _account(api_client, admin)
    source = await _region(api_client, admin)
    target = await _region(api_client, admin)
    source_grant = await _grant(api_client, admin, account, source, "MANAGE")
    point = await _create(api_client, admin, _payload(source, "patch"))
    if missing == "source":
        await _grant(api_client, admin, account, target, "MANAGE")
        revoked = await api_client.delete(
            f"/api/v1/scope-authorizations/{source_grant}", headers=admin
        )
        assert revoked.status_code == 200, revoked.text
    before = await _snapshot(async_engine, point["id"])
    response = await api_client.patch(
        f"/api/v1/lighting-points/{point['id']}",
        json={"region_id": target, "name": "不应修改"},
        headers=admin,
    )
    _forbidden(response, source if missing == "source" else target, "MANAGE")
    assert await _snapshot(async_engine, point["id"]) == before


@pytest.mark.parametrize(
    ("user", "scope"),
    [("admin", "MANAGE"), ("inspector1", "INSPECT"), ("tech1", "REPAIR")],
)
async def test_list_uses_role_specific_region_scope(
    api_client: AsyncClient, user: str, scope: str
) -> None:
    admin = await auth_headers_for(api_client, "admin")
    actor = await auth_headers_for(api_client, user)
    admin_id = await _account(api_client, admin)
    actor_id = await _account(api_client, actor)
    regions = [await _region(api_client, admin) for _ in range(2)]
    grants = [
        await _grant(api_client, admin, admin_id, region, "MANAGE")
        for region in regions
    ]
    if user != "admin":
        await _grant(api_client, admin, actor_id, regions[0], scope)
    keyword = f"S{uuid4().hex[:16]}"
    points = [
        await _create(api_client, admin, _payload(region, keyword))
        for region in regions
    ]
    if user == "admin":
        revoked = await api_client.delete(
            f"/api/v1/scope-authorizations/{grants[1]}", headers=admin
        )
        assert revoked.status_code == 200, revoked.text
    listed = await api_client.get(
        "/api/v1/lighting-points", params={"keyword": keyword}, headers=actor
    )
    assert listed.status_code == 200, listed.text
    assert listed.json()["total"] == 1
    assert [item["id"] for item in listed.json()["items"]] == [points[0]["id"]]
    denied = await api_client.get(
        "/api/v1/lighting-points", params={"region_id": regions[1]}, headers=actor
    )
    _forbidden(denied, regions[1], scope)


async def test_revoked_technician_can_read_historical_ticket_and_dispatch(
    api_client: AsyncClient,
) -> None:
    admin = await auth_headers_for(api_client, "admin")
    inspector = await auth_headers_for(api_client, "inspector1")
    tech = await auth_headers_for(api_client, "tech1")
    region = await _region(api_client, admin)
    await _grant(api_client, admin, await _account(api_client, admin), region, "MANAGE")
    await _grant(
        api_client, admin, await _account(api_client, inspector), region, "INSPECT"
    )
    repair = await _grant(
        api_client, admin, await _account(api_client, tech), region, "REPAIR"
    )
    point = await _create(api_client, admin, _payload(region, "history"))
    ticket = await api_client.post(
        "/api/v1/tickets",
        json={
            "lighting_point_id": point["id"],
            "fault_type": "LAMP_OUT",
            "title": "历史派工",
            "safety_flag": False,
        },
        headers={**inspector, "Idempotency-Key": new_idem_key("history-ticket")},
    )
    assert ticket.status_code == 201, ticket.text
    ticket_id = int(ticket.json()["id"])
    candidates = await api_client.get(
        f"/api/v1/tickets/{ticket_id}/dispatch-candidates", headers=admin
    )
    assert candidates.status_code == 200, candidates.text
    candidate = next(
        c for c in candidates.json()["candidates"] if c["username"] == "tech1"
    )
    dispatch = await api_client.post(
        f"/api/v1/tickets/{ticket_id}/dispatch",
        json={
            "technician_account_id": candidate["account_id"],
            "scope_authorization_id": candidate["scope_authorization_id"],
        },
        headers=await ticket_operation_headers(
            api_client, admin, ticket_id, "dispatch"
        ),
    )
    assert dispatch.status_code == 201, dispatch.text
    revoked = await api_client.delete(
        f"/api/v1/scope-authorizations/{repair}", headers=admin
    )
    assert revoked.status_code == 200 and revoked.json()["is_active"] is False
    listed = await api_client.get(
        "/api/v1/lighting-points", params={"keyword": point["point_code"]}, headers=tech
    )
    assert (
        listed.status_code == 200
        and listed.json()["items"] == []
        and listed.json()["total"] == 0
    )
    denied = await api_client.get(
        "/api/v1/lighting-points", params={"region_id": region}, headers=tech
    )
    _forbidden(denied, region, "REPAIR")
    detail = await api_client.get(f"/api/v1/tickets/{ticket_id}", headers=tech)
    assert detail.status_code == 200, detail.text
    assert detail.json()["point_code"] == point["point_code"]
    assert detail.json()["point_name"] == point["name"]
    records = await api_client.get(
        "/api/v1/dispatches", params={"ticket_id": ticket_id}, headers=tech
    )
    assert records.status_code == 200, records.text
    assert records.json()["total"] == 1
    record = records.json()["items"][0]
    assert (
        record["id"],
        record["ticket_id"],
        record["point_code"],
        record["point_name"],
    ) == (
        dispatch.json()["id"],
        ticket_id,
        point["point_code"],
        point["name"],
    )
