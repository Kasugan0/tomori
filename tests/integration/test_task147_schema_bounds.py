from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from integration.conftest import auth_headers_for, new_idem_key
from integration.test_api_state_machine import (
    SAFETY_OK,
    _create_manual_ticket,
    _dispatch_to_tech1,
)
from tomori.models.audit_log import AuditLog
from tomori.models.dispatch_record import DispatchRecord
from tomori.models.facility_asset import FacilityAsset
from tomori.models.fault_ticket import FaultTicket
from tomori.models.lighting_point import LightingPoint
from tomori.models.material_usage import MaterialUsage
from tomori.models.notification_task import NotificationTask
from tomori.models.repair_process import RepairProcess
from tomori.models.scope_authorization import ScopeAuthorization


async def _snapshot(
    engine: AsyncEngine, *models: type[Any]
) -> tuple[tuple[Any, ...], ...]:
    async with AsyncSession(engine) as session:
        rows = []
        for model in models:
            result = await session.execute(select(model.__table__).order_by(model.id))
            rows.append(tuple(result.all()))
        return tuple(rows)


def _assert_validation(
    response: Response, field: str, *, root: bool = False, error_type: str | None = None
) -> None:
    assert response.status_code == 422, response.text
    error = response.json()["error"]
    assert error["code"] == "VALIDATION_ERROR"
    errors = error["details"]["errors"]
    if root:
        assert any(
            item["loc"] == ["body"] and field in item["msg"] for item in errors
        ), errors
    else:
        loc = (
            ["body", "materials", "0", field]
            if field in {"quantity", "unit_price"}
            else ["body", field]
        )
        assert any(
            item["loc"] == loc and (error_type is None or item["type"] == error_type)
            for item in errors
        ), errors


@pytest.mark.parametrize("valid_from", ["omitted", None])
async def test_scope_rejects_past_end_with_default_start(
    api_client: AsyncClient, async_engine: AsyncEngine, valid_from: str | None
) -> None:
    admin = await auth_headers_for(api_client, "admin")
    tech = await auth_headers_for(api_client, "tech1")
    me = (await api_client.get("/api/v1/auth/me", headers=tech)).json()
    payload = {
        "account_id": me["account"]["id"],
        "region_id": me["scope_authorizations"][0]["region_id"],
        "scope_type": "REPAIR",
        "valid_to": (datetime.now(UTC) - timedelta(days=1)).isoformat(),
    }
    if valid_from is None:
        payload["valid_from"] = None
    before = await _snapshot(async_engine, ScopeAuthorization, AuditLog)
    response = await api_client.post(
        "/api/v1/scope-authorizations", json=payload, headers=admin
    )
    _assert_validation(response, "valid_to", root=True)
    assert await _snapshot(async_engine, ScopeAuthorization, AuditLog) == before


@pytest.mark.parametrize("field", ["valid_from", "valid_to"])
async def test_scope_rejects_naive_datetime(
    api_client: AsyncClient, async_engine: AsyncEngine, field: str
) -> None:
    admin = await auth_headers_for(api_client, "admin")
    tech = await auth_headers_for(api_client, "tech1")
    me = (await api_client.get("/api/v1/auth/me", headers=tech)).json()
    now = datetime.now(UTC)
    payload = {
        "account_id": me["account"]["id"],
        "region_id": me["scope_authorizations"][0]["region_id"],
        "scope_type": "REPAIR",
        "valid_from": now.isoformat(),
        "valid_to": (now + timedelta(days=1)).isoformat(),
    }
    payload[field] = (now + timedelta(hours=1)).replace(tzinfo=None).isoformat()
    before = await _snapshot(async_engine, ScopeAuthorization, AuditLog)
    response = await api_client.post(
        "/api/v1/scope-authorizations", json=payload, headers=admin
    )
    _assert_validation(response, field)
    assert await _snapshot(async_engine, ScopeAuthorization, AuditLog) == before


async def test_scope_accepts_aware_window(
    api_client: AsyncClient, async_engine: AsyncEngine
) -> None:
    admin = await auth_headers_for(api_client, "admin")
    tech = await auth_headers_for(api_client, "tech1")
    me = (await api_client.get("/api/v1/auth/me", headers=tech)).json()
    now = datetime.now(UTC)
    response = await api_client.post(
        "/api/v1/scope-authorizations",
        json={
            "account_id": me["account"]["id"],
            "region_id": me["scope_authorizations"][0]["region_id"],
            "scope_type": "REPAIR",
            "valid_from": now.isoformat(),
            "valid_to": (now + timedelta(days=1)).isoformat(),
        },
        headers=admin,
    )
    assert response.status_code == 201, response.text
    assert datetime.fromisoformat(response.json()["valid_from"]) == now
    assert datetime.fromisoformat(response.json()["valid_to"]) == now + timedelta(
        days=1
    )
    async with AsyncSession(async_engine) as session:
        stored = await session.get(ScopeAuthorization, response.json()["id"])
        assert stored is not None
        assert stored.valid_from == now
        assert stored.valid_to == now + timedelta(days=1)


async def test_master_data_numeric_bounds(
    api_client: AsyncClient, async_engine: AsyncEngine
) -> None:
    admin = await auth_headers_for(api_client, "admin")
    region = await api_client.post(
        "/api/v1/regions",
        json={"region_code": "TASK147-REGION", "name": "Boundary", "level": 3},
        headers=admin,
    )
    assert region.status_code == 201, region.text
    region_id = region.json()["id"]
    me = await api_client.get("/api/v1/auth/me", headers=admin)
    assert me.status_code == 200, me.text
    grant = await api_client.post(
        "/api/v1/scope-authorizations",
        json={
            "account_id": me.json()["account"]["id"],
            "region_id": region_id,
            "scope_type": "MANAGE",
        },
        headers=admin,
    )
    assert grant.status_code == 201, grant.text
    point = await api_client.post(
        "/api/v1/lighting-points",
        json={
            "point_code": "TASK147-POINT",
            "region_id": region_id,
            "name": "Boundary",
            "road_name": "Road",
            "road_level": "MAIN",
            "longitude": 113,
            "latitude": 34,
        },
        headers=admin,
    )
    assert point.status_code == 201, point.text
    asset = await api_client.post(
        "/api/v1/facility-assets",
        json={
            "asset_code": "TASK147-ASSET",
            "lighting_point_id": point.json()["id"],
            "asset_type": "LUMINAIRE",
            "name": "Boundary",
        },
        headers=admin,
    )
    assert asset.status_code == 201, asset.text
    for url, payload, field, invalid, valid in (
        (
            "/api/v1/lighting-points",
            {
                "point_code": "TASK147-POINT-CREATE",
                "region_id": region_id,
                "name": "Boundary",
                "road_name": "Road",
                "road_level": "MAIN",
                "longitude": 113,
                "latitude": 34,
            },
            "lamp_count",
            32768,
            32767,
        ),
        (
            "/api/v1/facility-assets",
            {
                "asset_code": "TASK147-ASSET-CREATE",
                "lighting_point_id": point.json()["id"],
                "asset_type": "LUMINAIRE",
                "name": "Boundary",
            },
            "rated_power_w",
            "1000000",
            "999999.99",
        ),
    ):
        before = await _snapshot(async_engine, LightingPoint, FacilityAsset, AuditLog)
        rejected = await api_client.post(
            url, json={**payload, field: invalid}, headers=admin
        )
        _assert_validation(rejected, field)
        assert (
            await _snapshot(async_engine, LightingPoint, FacilityAsset, AuditLog)
            == before
        )
        accepted = await api_client.post(
            url, json={**payload, field: valid}, headers=admin
        )
        assert accepted.status_code == 201, accepted.text
        assert str(accepted.json()[field]) == str(valid)

    for url, field, invalid, valid in (
        (f"/api/v1/lighting-points/{point.json()['id']}", "lamp_count", 32768, 32767),
        (
            f"/api/v1/facility-assets/{asset.json()['id']}",
            "rated_power_w",
            "1000000",
            "999999.99",
        ),
    ):
        before = await _snapshot(async_engine, LightingPoint, FacilityAsset, AuditLog)
        rejected = await api_client.patch(url, json={field: invalid}, headers=admin)
        _assert_validation(rejected, field)
        assert (
            await _snapshot(async_engine, LightingPoint, FacilityAsset, AuditLog)
            == before
        )
        accepted = await api_client.patch(url, json={field: valid}, headers=admin)
        assert accepted.status_code == 200, accepted.text
        assert str(accepted.json()[field]) == str(valid)


async def test_material_numeric_bounds(
    api_client: AsyncClient, async_engine: AsyncEngine
) -> None:
    admin = await auth_headers_for(api_client, "admin")
    inspector = await auth_headers_for(api_client, "inspector1")
    technician = await auth_headers_for(api_client, "tech1")
    ticket = await _create_manual_ticket(api_client, inspector)
    dispatch = await _dispatch_to_tech1(api_client, admin, int(ticket["id"]))
    dispatch_id = int(dispatch["id"])
    accepted = await api_client.post(
        f"/api/v1/dispatches/{dispatch_id}/accept",
        headers={**technician, "Idempotency-Key": new_idem_key("task147-accept")},
    )
    assert accepted.status_code == 200, accepted.text
    material = {
        "material_code": "TASK147-MAT",
        "material_name": "Boundary",
        "quantity": "1",
        "unit": "PCS",
        "unit_price": "1",
    }
    payload = {
        **SAFETY_OK,
        "arrived_at": datetime.now(UTC).isoformat(),
        "repair_summary": "Completed",
        "materials": [material],
    }
    models = (
        FaultTicket,
        DispatchRecord,
        RepairProcess,
        MaterialUsage,
        AuditLog,
        NotificationTask,
    )
    for field, value, error_type in (
        ("quantity", "0.0001", "decimal_max_places"),
        ("quantity", "10000000", "decimal_whole_digits"),
        ("unit_price", "10000000000", "decimal_whole_digits"),
    ):
        before = await _snapshot(async_engine, *models)
        rejected = await api_client.post(
            f"/api/v1/dispatches/{dispatch_id}/complete",
            json={**payload, "materials": [{**material, field: value}]},
            headers={**technician, "Idempotency-Key": new_idem_key("task147-invalid")},
        )
        _assert_validation(rejected, field, error_type=error_type)
        assert await _snapshot(async_engine, *models) == before
    completed = await api_client.post(
        f"/api/v1/dispatches/{dispatch_id}/complete",
        json={
            **payload,
            "materials": [
                {**material, "quantity": "9999999.999", "unit_price": "9999999999.99"}
            ],
        },
        headers={**technician, "Idempotency-Key": new_idem_key("task147-complete")},
    )
    assert completed.status_code == 200, completed.text
    async with AsyncSession(async_engine) as session:
        materials = await session.scalars(
            select(MaterialUsage).where(MaterialUsage.ticket_id == ticket["id"])
        )
        stored = materials.one()
        assert str(stored.quantity) == "9999999.999"
        assert str(stored.unit_price) == "9999999999.99"
