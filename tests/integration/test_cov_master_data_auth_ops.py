"""Boundary coverage for master data and authentication APIs."""

from typing import Any, cast
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from integration.conftest import auth_headers_for
from tomori.models.audit_log import AuditLog
from tomori.services.exceptions import INVALID_RULE_PAYLOAD, AppError
from tomori.services.grading import validate_rule_payload


async def test_region_create_authorization_parent_and_duplicate_rollback(
    api_client: AsyncClient,
    async_engine: AsyncEngine,
) -> None:
    admin = await auth_headers_for(api_client, "admin")
    inspector = await auth_headers_for(api_client, "inspector1")
    payload = {"region_code": "TASK91-REGION", "name": "Coverage region", "level": 3}
    request_id = uuid4()
    denied = await api_client.post(
        "/api/v1/regions",
        json=payload,
        headers={
            **inspector,
            "X-Request-Id": str(request_id),
            "User-Agent": "task184-rbac-audit",
        },
    )
    assert denied.status_code == 403
    assert denied.json()["error"]["code"] == "FORBIDDEN_ROLE"
    assert denied.json()["error"]["request_id"] == str(request_id)
    assert denied.headers["X-Request-Id"] == str(request_id)
    async with AsyncSession(async_engine) as session:
        audit = (
            await session.scalars(
                select(AuditLog).where(AuditLog.request_id == request_id)
            )
        ).one()
        assert (audit.action, audit.resource_type, audit.error_code) == (
            "FORBIDDEN_ACCESS_DENIED",
            "AUTH",
            "FORBIDDEN_ROLE",
        )
        assert (audit.method, audit.path, audit.response_status) == (
            "POST",
            "/api/v1/regions",
            403,
        )
        assert (audit.actor_username, audit.actor_role_code) == (
            "inspector1",
            "INSPECTOR",
        )
        assert audit.actor_account_id is not None
        assert audit.business_snapshot_json == {
            "reason": "role INSPECTOR not in ['ADMIN']",
            "raw_request_id": str(request_id),
        }
        assert audit.user_agent == "task184-rbac-audit"
    missing = await api_client.post(
        "/api/v1/regions", json={**payload, "parent_region_id": 999999}, headers=admin
    )
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "RESOURCE_NOT_FOUND"
    create_request_id = uuid4()
    raw_create_id = create_request_id.hex
    created = await api_client.post(
        "/api/v1/regions",
        json=payload,
        headers={**admin, "X-Request-Id": raw_create_id},
    )
    assert created.status_code == 201, created.text
    assert created.headers["X-Request-Id"] == raw_create_id
    async with AsyncSession(async_engine) as session:
        created_audit = (
            await session.scalars(
                select(AuditLog).where(AuditLog.request_id == create_request_id)
            )
        ).one()
        assert (
            created_audit.action,
            created_audit.resource_id,
            created_audit.response_status,
        ) == (
            "REGION_CREATED",
            created.json()["id"],
            201,
        )
        assert created_audit.business_snapshot_json == {
            "region_code": payload["region_code"],
            "raw_request_id": raw_create_id,
        }
    duplicate = await api_client.post("/api/v1/regions", json=payload, headers=admin)
    assert duplicate.status_code == 422
    assert duplicate.json()["error"]["code"] == "VALIDATION_ERROR"
    listing = await api_client.get("/api/v1/regions?page_size=100", headers=admin)
    assert listing.status_code == 200
    matching = [
        item for item in listing.json() if item["region_code"] == payload["region_code"]
    ]
    assert len(matching) == 1 and matching[0]["id"] == created.json()["id"]
    region_id = created.json()["id"]
    region_url = f"/api/v1/regions/{region_id}"
    self_parent = await api_client.patch(
        region_url, json={"parent_region_id": region_id}, headers=admin
    )
    assert (
        self_parent.status_code == 422
        and self_parent.json()["error"]["code"] == "VALIDATION_ERROR"
    )
    missing_parent = await api_client.patch(
        region_url, json={"parent_region_id": 999999}, headers=admin
    )
    assert missing_parent.status_code == 404
    assert missing_parent.json()["error"]["code"] == "RESOURCE_NOT_FOUND"
    absent = await api_client.patch(
        "/api/v1/regions/999999", json={"name": "Absent"}, headers=admin
    )
    assert (
        absent.status_code == 404
        and absent.json()["error"]["code"] == "RESOURCE_NOT_FOUND"
    )
    parent_id = next(item["id"] for item in listing.json() if item["id"] != region_id)
    changed = await api_client.patch(
        region_url,
        json={
            "parent_region_id": parent_id,
            "name": "Updated",
            "level": 2,
            "description": "changed",
            "is_active": False,
            "boundary_geojson": None,
        },
        headers=admin,
    )
    assert changed.status_code == 200, changed.text
    assert changed.json()["parent_region_id"] == parent_id
    assert changed.json()["name"] == "Updated" and changed.json()["is_active"] is False
    detached = await api_client.patch(
        region_url, json={"parent_region_id": None}, headers=admin
    )
    assert detached.status_code == 200 and detached.json()["parent_region_id"] is None


async def test_point_and_asset_update_boundaries_and_rollback(
    api_client: AsyncClient,
) -> None:
    admin = await auth_headers_for(api_client, "admin")
    me = await api_client.get("/api/v1/auth/me", headers=admin)
    assert me.status_code == 200, me.text
    admin_profile = me.json()
    destination = next(
        scope["region_id"]
        for scope in admin_profile["scope_authorizations"]
        if scope["scope_type"] == "MANAGE"
    )
    region_response = await api_client.post(
        "/api/v1/regions",
        json={"region_code": "TASK91-BOUNDARY", "name": "Boundary region", "level": 3},
        headers=admin,
    )
    assert region_response.status_code == 201, region_response.text
    region_id = region_response.json()["id"]
    grant = await api_client.post(
        "/api/v1/scope-authorizations",
        json={
            "account_id": admin_profile["account"]["id"],
            "region_id": region_id,
            "scope_type": "MANAGE",
        },
        headers=admin,
    )
    assert grant.status_code == 201, grant.text
    created = await api_client.post(
        "/api/v1/lighting-points",
        json={
            "point_code": "TASK91-POINT",
            "region_id": region_id,
            "name": "Original point",
            "road_name": "Original road",
            "road_level": "MAIN",
            "longitude": 113,
            "latitude": 34,
        },
        headers=admin,
    )
    assert created.status_code == 201, created.text
    point_id = created.json()["id"]
    asset = await api_client.post(
        "/api/v1/facility-assets",
        json={
            "asset_code": "TASK91-ASSET",
            "lighting_point_id": point_id,
            "asset_type": "LUMINAIRE",
            "name": "Original light",
        },
        headers=admin,
    )
    assert asset.status_code == 201, asset.text
    asset_id = asset.json()["id"]
    point_url = f"/api/v1/lighting-points/{point_id}"
    asset_url = f"/api/v1/facility-assets/{asset_id}"
    changed = await api_client.patch(
        point_url,
        json={
            "name": "Updated point",
            "road_name": "Updated road",
            "road_level": "BRANCH",
            "longitude": 114,
            "latitude": 35,
            "install_height_m": "999.99",
            "lamp_count": 2,
            "power_supply_type": "SOLAR",
            "status": "SUSPENDED",
            "description": "updated",
        },
        headers=admin,
    )
    assert changed.status_code == 200, changed.text
    assert changed.json()["name"] == "Updated point"
    assert float(changed.json()["install_height_m"]) == 999.99
    for invalid in ("0", "-0.01", "1000"):
        rejected = await api_client.patch(
            point_url, json={"install_height_m": invalid}, headers=admin
        )
        assert rejected.status_code == 422
    points = await api_client.get(
        f"/api/v1/lighting-points?region_id={region_id}&road_name=Updated&status=SUSPENDED&keyword=TASK91-POINT",
        headers=admin,
    )
    assert points.status_code == 200
    assert float(points.json()["items"][0]["install_height_m"]) == 999.99
    missing_region_id = 999999
    missing_region = await api_client.patch(
        point_url, json={"region_id": missing_region_id}, headers=admin
    )
    assert missing_region.status_code == 403, missing_region.text
    error = missing_region.json()["error"]
    assert error["code"] == "FORBIDDEN_REGION_SCOPE"
    assert error["details"] == {
        "region_id": missing_region_id,
        "required_scope": "MANAGE",
    }
    missing_point = await api_client.patch(
        "/api/v1/lighting-points/999999", json={"name": "Absent"}, headers=admin
    )
    assert missing_point.status_code == 404, missing_point.text
    assert missing_point.json()["error"]["code"] == "RESOURCE_NOT_FOUND"
    moved = await api_client.patch(
        point_url, json={"region_id": destination}, headers=admin
    )
    assert moved.status_code == 200 and moved.json()["region_id"] == destination
    cleared = await api_client.patch(
        point_url, json={"install_height_m": None}, headers=admin
    )
    assert cleared.status_code == 200 and cleared.json()["install_height_m"] is None
    updated = await api_client.patch(
        asset_url,
        json={
            "name": "Updated light",
            "asset_type": "OTHER",
            "model_spec": "v2",
            "rated_power_w": "0",
            "importance": "HIGH",
            "status": "FAULTY",
            "description": "updated",
        },
        headers=admin,
    )
    assert updated.status_code == 200, updated.text
    assert float(updated.json()["rated_power_w"]) == 0
    rejected = await api_client.patch(
        asset_url, json={"rated_power_w": "-0.01"}, headers=admin
    )
    assert rejected.status_code == 422
    assets = await api_client.get(
        f"/api/v1/facility-assets?lighting_point_id={point_id}&asset_type=OTHER&importance=HIGH",
        headers=admin,
    )
    assert assets.status_code == 200 and len(assets.json()["items"]) == 1
    assert float(assets.json()["items"][0]["rated_power_w"]) == 0
    cleared_asset = await api_client.patch(
        asset_url, json={"rated_power_w": None}, headers=admin
    )
    assert (
        cleared_asset.status_code == 200
        and cleared_asset.json()["rated_power_w"] is None
    )


async def test_account_update_authorization_and_revocation(
    api_client: AsyncClient,
) -> None:
    admin = await auth_headers_for(api_client, "admin")
    technician = await auth_headers_for(api_client, "tech1")
    me = await api_client.get("/api/v1/auth/me", headers=admin)
    assert me.status_code == 200, me.text
    admin_id = me.json()["account"]["id"]
    self_disable = await api_client.patch(
        f"/api/v1/accounts/{admin_id}", json={"status": "DISABLED"}, headers=admin
    )
    assert self_disable.status_code == 422
    assert self_disable.json()["error"]["code"] == "VALIDATION_ERROR"
    still_admin = await api_client.get("/api/v1/auth/me", headers=admin)
    assert (
        still_admin.status_code == 200
        and still_admin.json()["account"]["status"] == "ACTIVE"
    )
    absent = await api_client.patch(
        "/api/v1/accounts/999999", json={"full_name": "x"}, headers=admin
    )
    assert (
        absent.status_code == 404
        and absent.json()["error"]["code"] == "RESOURCE_NOT_FOUND"
    )
    lookup = await api_client.get("/api/v1/accounts?keyword=tech1", headers=admin)
    assert lookup.status_code == 200
    matches = [item for item in lookup.json()["items"] if item["username"] == "tech1"]
    assert len(matches) == 1
    account_id = matches[0]["id"]
    tech_me = await api_client.get("/api/v1/auth/me", headers=technician)
    assert tech_me.status_code == 200
    scopes = tech_me.json()["scope_authorizations"]
    assert scopes
    region_id = scopes[0]["region_id"]
    filtered = await api_client.get(
        f"/api/v1/accounts?role_code=TECHNICIAN&status=ACTIVE&region_id={region_id}&keyword=tech1",
        headers=admin,
    )
    assert filtered.status_code == 200
    assert [item["id"] for item in filtered.json()["items"]] == [account_id]
    forbidden = await api_client.patch(
        f"/api/v1/accounts/{account_id}",
        json={"full_name": "unauthorized"},
        headers=technician,
    )
    assert (
        forbidden.status_code == 403
        and forbidden.json()["error"]["code"] == "FORBIDDEN_ROLE"
    )
    updated = await api_client.patch(
        f"/api/v1/accounts/{account_id}",
        json={
            "full_name": "Updated technician",
            "employee_no": "TASK91-T1",
            "phone": "12345",
            "email": "task91@example.test",
            "skills": ["electrical"],
            "max_active_dispatch": 3,
            "manager_account_id": admin_id,
        },
        headers=admin,
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["full_name"] == "Updated technician"
    assert updated.json()["manager_account_id"] == admin_id
    disabled = await api_client.patch(
        f"/api/v1/accounts/{account_id}", json={"status": "DISABLED"}, headers=admin
    )
    assert disabled.status_code == 200 and disabled.json()["status"] == "DISABLED"
    revoked = await api_client.get("/api/v1/auth/me", headers=technician)
    assert revoked.status_code == 401
    enabled = await api_client.patch(
        f"/api/v1/accounts/{account_id}", json={"status": "ACTIVE"}, headers=admin
    )
    assert enabled.status_code == 200 and enabled.json()["status"] == "ACTIVE"
    still_revoked = await api_client.get("/api/v1/auth/me", headers=technician)
    assert still_revoked.status_code == 401


async def test_rule_version_activation_and_payload_immutability(
    api_client: AsyncClient,
) -> None:
    admin = await auth_headers_for(api_client, "admin")
    inspector = await auth_headers_for(api_client, "inspector1")
    path = "/api/v1/business-rules"
    current = await api_client.get(
        f"{path}?rule_code=sla_policy&is_active=true", headers=admin
    )
    assert current.status_code == 200, current.text
    rows = current.json()["items"]
    assert len(rows) == 1
    original = rows[0]
    original_id = original["id"]
    denied = await api_client.post(
        path,
        json={"rule_code": "sla_policy", "rule_value": original["rule_value"]},
        headers=inspector,
    )
    assert (
        denied.status_code == 403 and denied.json()["error"]["code"] == "FORBIDDEN_ROLE"
    )
    replacement = await api_client.post(
        path,
        json={
            "rule_code": "sla_policy",
            "rule_value": original["rule_value"],
            "description": "new version",
        },
        headers=admin,
    )
    assert replacement.status_code == 201, replacement.text
    newer = replacement.json()
    assert newer["version"] == original["version"] + 1 and newer["is_active"] is True
    assert newer["id"] != original_id
    invalid = await api_client.patch(
        f"{path}/{newer['id']}",
        json={"rule_value": original["rule_value"]},
        headers=admin,
    )
    assert invalid.status_code == 422
    assert invalid.json()["error"]["code"] == "RULE_VALUE_IMMUTABLE"
    missing = await api_client.patch(
        f"{path}/999999", json={"is_active": False}, headers=admin
    )
    assert (
        missing.status_code == 404
        and missing.json()["error"]["code"] == "RESOURCE_NOT_FOUND"
    )
    reactivated = await api_client.patch(
        f"{path}/{original_id}",
        json={"is_active": True, "description": "restored"},
        headers=admin,
    )
    assert reactivated.status_code == 200, reactivated.text
    assert (
        reactivated.json()["is_active"] is True
        and reactivated.json()["description"] == "restored"
    )
    active = await api_client.get(
        f"{path}?rule_code=sla_policy&is_active=true", headers=admin
    )
    assert active.status_code == 200
    assert [item["id"] for item in active.json()["items"]] == [original_id]
    inactive = await api_client.get(
        f"{path}?rule_code=sla_policy&is_active=false", headers=admin
    )
    assert inactive.status_code == 200
    assert newer["id"] in {item["id"] for item in inactive.json()["items"]}
    deactivated = await api_client.patch(
        f"{path}/{original_id}", json={"is_active": False}, headers=admin
    )
    assert deactivated.status_code == 200 and deactivated.json()["is_active"] is False
    none_active = await api_client.get(
        f"{path}?rule_code=sla_policy&is_active=true", headers=admin
    )
    assert none_active.status_code == 200 and none_active.json()["items"] == []


@pytest.mark.parametrize("database_result", [0, RuntimeError("offline")])
async def test_health_database_failures_report_service_unavailable(
    database_result: object,
) -> None:
    from tomori.api.v1.health import health_check

    session = AsyncMock()
    if isinstance(database_result, Exception):
        session.scalar.side_effect = database_result
    else:
        session.scalar.return_value = database_result
    with pytest.raises(AppError) as caught:
        await health_check(session=session)
    assert caught.value.code == "SERVICE_UNAVAILABLE"
    assert caught.value.http_status == 503
    assert caught.value.details == {"component": "postgres"}


async def test_health_vision_probe_exception_reports_degraded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tomori.api.v1.health import health_check
    from tomori.vision.client import VisionClient

    sensitive_path = "/synthetic/models/private-model.bin"
    sensitive_credential = "synthetic-token-12345"

    def unavailable(_self: VisionClient) -> None:
        raise RuntimeError(f"{sensitive_path} credential={sensitive_credential}")

    monkeypatch.setattr(VisionClient, "check_readiness", unavailable)
    session = AsyncMock()
    session.scalar.return_value = 1
    result = await health_check(session=session)
    assert result["status"] == "ok"
    assert result["database"] == "ok"
    assert result["vision"] == {
        "ready": False,
        "mode": None,
        "detail": "视觉推理暂不可用",
    }
    assert sensitive_path not in str(result)
    assert sensitive_credential not in str(result)
    assert "RuntimeError" not in str(result)


async def test_health_exposes_real_probe_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from tomori.api.v1 import health
    from tomori.settings import MAX_FILES_PER_REQUEST
    from tomori.vision.client import VisionClient

    monkeypatch.setattr(
        health, "get_settings", lambda: SimpleNamespace(max_upload_size_bytes=12345)
    )
    monkeypatch.setattr(
        VisionClient,
        "check_readiness",
        lambda _self: SimpleNamespace(ready=True, mode="baseline", detail="ready"),
    )
    session = AsyncMock()
    session.scalar.return_value = 1
    result = await health.health_check(session=session)
    assert result == {
        "status": "ok",
        "database": "ok",
        "vision": {"ready": True, "mode": "baseline", "detail": "ready"},
        "upload_limits": {
            "max_file_bytes": 12345,
            "max_files": MAX_FILES_PER_REQUEST,
            "ai_request_timeout_ms": 690_000,
        },
    }


@pytest.mark.parametrize("raw", [None, "", "   "])
def test_idempotency_key_requires_nonempty_value(raw: str | None) -> None:
    from tomori.api.idempotency import validate_idempotency_key

    with pytest.raises(AppError) as caught:
        validate_idempotency_key(raw)
    assert caught.value.code == "IDEMPOTENCY_KEY_REQUIRED"


@pytest.mark.parametrize("raw", ["short", "has space", "a" * 129, "unicode-密钥"])
def test_idempotency_key_rejects_invalid_values(raw: str) -> None:
    from tomori.api.idempotency import validate_idempotency_key

    with pytest.raises(AppError) as caught:
        validate_idempotency_key(raw)
    assert caught.value.code == "IDEMPOTENCY_KEY_INVALID"
    assert caught.value.details == {"pattern": "^[A-Za-z0-9_-]{8,128}$"}


def test_idempotency_hash_is_canonical_but_content_sensitive() -> None:
    from tomori.api.idempotency import (
        hash_json_payload,
        hash_multipart_payload,
        validate_idempotency_key,
    )

    assert validate_idempotency_key("  valid-key_1  ") == "valid-key_1"
    assert hash_json_payload({"b": 2, "a": 1}) == hash_json_payload({"a": 1, "b": 2})
    first = hash_multipart_payload(
        fields={"caption": "night"}, file_digests=[("x.png", "a" * 64, 5)]
    )
    changed = hash_multipart_payload(
        fields={"caption": "night"}, file_digests=[("x.png", "b" * 64, 5)]
    )
    assert first != changed


def test_idempotency_replay_rejects_changed_payload_and_preserves_response() -> None:
    import json

    from tomori.api.idempotency import _check_or_replay
    from tomori.models.audit_log import AuditLog

    original = AuditLog(
        request_payload_hash="hash-a",
        response_status=201,
        response_body_json={"id": 42},
    )
    replay = _check_or_replay(original, current_hash="hash-a", request_id="req-2")
    assert replay.status_code == 201
    assert replay.headers["x-idempotent-replay"] == "true"
    assert replay.headers["x-request-id"] == "req-2"
    assert json.loads(bytes(replay.body)) == {"id": 42}
    with pytest.raises(AppError) as caught:
        _check_or_replay(original, current_hash="hash-b", request_id="req-3")
    assert caught.value.code == "IDEMPOTENCY_PAYLOAD_MISMATCH"
    assert caught.value.details == {
        "original_payload_hash": "hash-a",
        "current_payload_hash": "hash-b",
    }


async def test_idempotency_lock_denial_rolls_back_without_running_handler(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tomori.api import idempotency
    from tomori.models.account import Account

    session = AsyncMock()
    session.scalar.return_value = False
    lookup = AsyncMock(return_value=None)
    handler = AsyncMock()
    monkeypatch.setattr(idempotency, "_find_completed_2xx_record", lookup)
    with pytest.raises(AppError) as caught:
        await idempotency.run_idempotent(
            session,
            actor=Account(id=7, username="alice"),
            actor_role_code="INSPECTOR",
            authenticated_token_version=1,
            method="post",
            path="/tickets",
            idempotency_key="valid-key-123",
            payload_hash="a",
            request_id="request-1",
            client_ip=None,
            user_agent=None,
            handler=handler,
        )
    assert caught.value.code == "IDEMPOTENCY_REQUEST_IN_PROGRESS"
    handler.assert_not_awaited()
    session.rollback.assert_awaited_once()
    session.commit.assert_not_awaited()


async def test_idempotency_failed_handler_rolls_back_without_audit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tomori.api import idempotency
    from tomori.models.account import Account

    session = AsyncMock()
    session.scalar.return_value = True
    handler = AsyncMock(side_effect=RuntimeError("write failed"))
    monkeypatch.setattr(
        idempotency, "_find_completed_2xx_record", AsyncMock(return_value=None)
    )
    with pytest.raises(RuntimeError, match="write failed"):
        await idempotency.run_idempotent(
            session,
            actor=Account(id=7, username="alice"),
            actor_role_code="INSPECTOR",
            authenticated_token_version=1,
            method="POST",
            path="/tickets",
            idempotency_key="valid-key-123",
            payload_hash="a",
            request_id="request-1",
            client_ip=None,
            user_agent=None,
            handler=handler,
        )
    session.rollback.assert_awaited_once()
    session.commit.assert_not_awaited()
    session.add.assert_not_called()


async def test_idempotency_success_commits_audits_and_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json

    from tomori.api import idempotency
    from tomori.models.account import Account
    from tomori.models.audit_log import AuditLog

    session = AsyncMock()
    session.add = Mock()
    session.scalar.return_value = True
    handler = AsyncMock(
        return_value=idempotency.IdempotentOutcome(
            status_code=201,
            body={"id": 42},
            action="CREATED",
            resource_type="TICKET",
            resource_id=42,
            location="/tickets/42",
        )
    )
    monkeypatch.setattr(
        idempotency, "_find_completed_2xx_record", AsyncMock(return_value=None)
    )
    response = await idempotency.run_idempotent(
        session,
        actor=Account(id=7, username="alice"),
        actor_role_code="INSPECTOR",
        authenticated_token_version=1,
        method="post",
        path="/tickets",
        idempotency_key="valid-key-123",
        payload_hash="hash",
        request_id="not-a-uuid",
        client_ip=None,
        user_agent=None,
        handler=handler,
    )
    assert response.status_code == 201
    assert response.headers["location"] == "/tickets/42"
    assert json.loads(bytes(response.body)) == {"id": 42}
    assert session.add.call_count == 1
    audit = session.add.call_args.args[0]
    assert isinstance(audit, AuditLog)
    assert audit.actor_account_id == 7 and audit.idempotency_key == "valid-key-123"
    assert audit.request_payload_hash == "hash" and audit.resource_id == 42
    assert audit.business_snapshot_json == {"raw_request_id": "not-a-uuid"}
    session.flush.assert_awaited_once()
    session.commit.assert_awaited_once()
    session.rollback.assert_not_awaited()


@pytest.mark.parametrize("after_lock", [False, True])
async def test_idempotency_replay_commits_without_handler(
    monkeypatch: pytest.MonkeyPatch, after_lock: bool
) -> None:
    from tomori.api import idempotency
    from tomori.models.account import Account
    from tomori.models.audit_log import AuditLog
    from tomori.models.fault_ticket import FaultTicket

    prior = AuditLog(
        ticket_id=42,
        request_payload_hash="hash",
        response_status=201,
        response_body_json={"id": 42},
    )
    lookup = AsyncMock(side_effect=[None, prior] if after_lock else [prior])
    monkeypatch.setattr(idempotency, "_find_completed_2xx_record", lookup)
    actor_guard = AsyncMock()
    monkeypatch.setattr(idempotency, "guard_actor_write", actor_guard)
    session, handler = AsyncMock(), AsyncMock()
    ticket = FaultTicket(id=42, region_id=1)
    session.scalar.side_effect = [True, ticket] if after_lock else [ticket]
    response = await idempotency.run_idempotent(
        session,
        actor=Account(id=7, username="alice"),
        actor_role_code="ADMIN",
        authenticated_token_version=1,
        method="post",
        path="/tickets",
        idempotency_key="valid-key-123",
        payload_hash="hash",
        request_id="request-2",
        client_ip=None,
        user_agent=None,
        handler=handler,
    )
    assert response.status_code == 201
    assert response.headers["x-idempotent-replay"] == "true"
    assert lookup.await_count == (2 if after_lock else 1)
    actor_guard.assert_awaited_once()
    assert actor_guard.await_args is not None
    assert actor_guard.await_args.args[1].authenticated_token_version == 1
    assert session.scalar.await_count == 1 + int(after_lock)
    handler.assert_not_awaited()
    session.commit.assert_awaited_once()
    session.rollback.assert_not_awaited()


@pytest.mark.parametrize(
    ("changes", "location"),
    [
        ({"statutory_deadline_hours": True}, ["statutory_deadline_hours"]),
        ({"statutory_deadline_hours": 0}, ["statutory_deadline_hours"]),
        ({"response_minutes": False}, ["response_minutes"]),
        ({"response_minutes": "15"}, ["response_minutes"]),
        ({"emergency_notice_hours": True}, ["emergency_notice_hours"]),
        ({"applies_to_priorities": ["P1", "P2", "P3"]}, []),
        ({"unexpected": "field"}, ["unexpected"]),
    ],
)
def test_sla_policy_rejects_invalid_boundaries(
    changes: dict[str, object], location: list[str]
) -> None:
    with pytest.raises(AppError) as caught:
        validate_rule_payload("sla_policy", {"statutory_deadline_hours": 48, **changes})
    assert caught.value.code == INVALID_RULE_PAYLOAD
    assert caught.value.details is not None
    assert [error["loc"] for error in caught.value.details["errors"]] == [location]


def test_sla_policy_default_and_dispatch_weight_sum() -> None:
    policy = validate_rule_payload("sla_policy", {"statutory_deadline_hours": 48})
    assert set(policy["applies_to_priorities"]) == {"P1", "P2", "P3", "P4"}
    weights = {"workload": 0.4, "skill": 0.4, "on_time_rate": 0.2}
    good = validate_rule_payload("dispatch_scoring_weights", {"weights": weights})
    assert good["weights"]["workload"] == 0.4
    with pytest.raises(AppError) as caught:
        validate_rule_payload(
            "dispatch_scoring_weights", {"weights": {**weights, "on_time_rate": 0.1}}
        )
    assert caught.value.code == INVALID_RULE_PAYLOAD
    assert caught.value.details is not None
    assert "权重之和" in caught.value.details["errors"][0]["msg"]


def test_grading_rules_reject_empty_conditions_and_duplicate_identifiers() -> None:
    base: dict[str, Any] = {
        "rules": [
            {"rule_id": "risk", "priority": "P1", "any": [{"safety_flag": True}]}
        ],
        "default_priority": "P4",
        "default_rule_id": "default",
    }
    valid = validate_rule_payload("grading_rules", base)
    assert valid["rules"][0]["rule_id"] == "risk"
    for changes, message in (
        (
            {"rules": [{"rule_id": "risk", "priority": "P1", "any": [{}]}]},
            "至少需包含一个",
        ),
        ({"rules": base["rules"] * 2}, "重复的 rule_id"),
        ({"default_rule_id": "risk"}, "default_rule_id"),
        ({"display_names": {"P1": "urgent"}}, "display_names 必须完整覆盖"),
        (
            {"display_names": {"P1": " ", "P2": "2", "P3": "3", "P4": "4"}},
            "文案不得为空白",
        ),
    ):
        with pytest.raises(AppError) as caught:
            validate_rule_payload("grading_rules", {**base, **changes})
        assert caught.value.code == INVALID_RULE_PAYLOAD
        assert caught.value.details is not None
        assert message in caught.value.details["errors"][0]["msg"]


async def test_region_scope_bypass_allow_and_denial_audit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from tomori.api import deps

    scope = AsyncMock(return_value=SimpleNamespace(id=77))
    audit = AsyncMock()
    monkeypatch.setattr(deps, "has_valid_region_scope", scope)
    monkeypatch.setattr(deps, "audit_forbidden_attempt", audit)
    principal = SimpleNamespace(role_code="ADMIN", account=SimpleNamespace(id=11))
    session = AsyncMock()
    ctx = cast(deps.RequestContext, SimpleNamespace())
    typed_principal = cast(deps.CurrentPrincipal, principal)
    assert (
        await deps.ensure_region_scope(
            session,
            ctx=ctx,
            principal=typed_principal,
            region_id=5,
            scope_type="INSPECT",
            allow_admin_bypass=True,
        )
        is None
    )
    scope.assert_not_awaited()
    principal.role_code = "INSPECTOR"
    assert (
        await deps.ensure_region_scope(
            session,
            ctx=ctx,
            principal=typed_principal,
            region_id=5,
            scope_type="INSPECT",
        )
        == 77
    )
    scope.return_value = None
    with pytest.raises(AppError) as caught:
        await deps.ensure_region_scope(
            session,
            ctx=ctx,
            principal=typed_principal,
            region_id=5,
            scope_type="INSPECT",
            resource_id=7,
            ticket_id=9,
        )
    assert caught.value.code == "FORBIDDEN_REGION_SCOPE"
    assert caught.value.details == {"region_id": 5, "required_scope": "INSPECT"}
    audit.assert_awaited_once()
    assert audit.await_args is not None
    assert audit.await_args.kwargs["ticket_id"] == 9
