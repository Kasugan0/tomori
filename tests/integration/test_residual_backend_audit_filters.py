"""HTTP regression tests for bounded audit resource filters and aware timestamps."""

from datetime import UTC, datetime, timedelta, timezone
from uuid import uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy import event

from integration.conftest import auth_headers_for, login_user
from tomori.models.audit_log import AuditLog


@pytest.mark.parametrize(
    "resource_id",
    ["not-a-number", "", "-1", "1.5", "9223372036854775808", "9" * 100],
)
async def test_audit_resource_filter_rejects_invalid_values(
    api_client: AsyncClient, resource_id: str
) -> None:
    headers = await auth_headers_for(api_client, "admin")
    response = await api_client.get(
        "/api/v1/audit-logs", headers=headers, params={"resource_id": resource_id}
    )
    assert response.status_code == 422, response.text


@pytest.mark.parametrize("resource_id", ["0", "9223372036854775807"])
async def test_audit_resource_filter_accepts_boundaries_without_matches(
    api_client: AsyncClient, resource_id: str
) -> None:
    headers = await auth_headers_for(api_client, "admin")
    response = await api_client.get(
        "/api/v1/audit-logs", headers=headers, params={"resource_id": resource_id}
    )
    assert response.status_code == 200, response.text
    assert response.json()["items"] == []
    assert response.json()["total"] == 0


async def test_audit_resource_filter_and_timezone_offsets_preserve_matches(
    api_client: AsyncClient,
) -> None:
    timestamp = datetime.now(UTC)
    action = "LOGIN_SUCCEEDED"

    def set_login_audit_time(
        _mapper: object, _connection: object, audit: AuditLog
    ) -> None:
        if audit.action == action:
            audit.created_at = timestamp

    event.listen(AuditLog, "before_insert", set_login_audit_time)
    try:
        admin = await login_user(api_client, "admin")
        technician = await login_user(api_client, "tech1")
    finally:
        event.remove(AuditLog, "before_insert", set_login_audit_time)

    headers = {"Authorization": f"Bearer {admin['access_token']}"}
    admin_resource_id = str(admin["account"]["id"])
    technician_resource_id = str(technician["account"]["id"])
    utc_time = timestamp.isoformat()
    utc_params = {"action": action, "created_from": utc_time, "created_to": utc_time}
    baseline = await api_client.get(
        "/api/v1/audit-logs", headers=headers, params=utc_params
    )
    assert baseline.status_code == 200, baseline.text
    baseline_data = baseline.json()
    assert baseline_data["total"] == 2
    items = baseline_data["items"]
    assert len(items) == 2
    assert {item["action"] for item in items} == {action}
    assert {datetime.fromisoformat(item["created_at"]) for item in items} == {timestamp}
    audit_ids = {item["resource_id"]: item["id"] for item in items}
    assert set(audit_ids) == {admin_resource_id, technician_resource_id}
    assert len(set(audit_ids.values())) == 2

    utc_response = await api_client.get(
        "/api/v1/audit-logs",
        headers=headers,
        params={**utc_params, "resource_id": admin_resource_id},
    )
    offset_time = timestamp.astimezone(timezone(timedelta(hours=8))).isoformat()
    offset_response = await api_client.get(
        "/api/v1/audit-logs",
        headers=headers,
        params={
            "action": action,
            "resource_id": admin_resource_id,
            "created_from": offset_time,
            "created_to": offset_time,
        },
    )
    assert utc_response.status_code == 200, utc_response.text
    assert offset_response.status_code == 200, offset_response.text
    utc_data = utc_response.json()
    assert utc_data == offset_response.json()
    assert [item["id"] for item in utc_data["items"]] == [audit_ids[admin_resource_id]]
    assert utc_data["total"] == 1


@pytest.mark.parametrize("opaque", [False, True])
async def test_audit_filter_matches_http_request_id(
    api_client: AsyncClient, opaque: bool
) -> None:
    admin_headers = await auth_headers_for(api_client, "admin")
    tech_headers = await auth_headers_for(api_client, "tech1")
    raw_id = ("audit-trace-" if opaque else "") + str(uuid4())
    tech_headers["X-Request-ID"] = raw_id
    denied = await api_client.get("/api/v1/audit-logs", headers=tech_headers)
    assert denied.status_code == 403, denied.text
    assert denied.headers["x-request-id"] == raw_id

    response = await api_client.get(
        "/api/v1/audit-logs", headers=admin_headers, params={"request_id": raw_id}
    )
    assert response.status_code == 200, response.text
    assert response.json()["total"] == 1
    audit = response.json()["items"][0]
    assert audit["action"] == "FORBIDDEN_ACCESS_DENIED"
    assert audit["business_snapshot_json"]["raw_request_id"] == raw_id

    missing = await api_client.get(
        "/api/v1/audit-logs",
        headers=admin_headers,
        params={"request_id": "missing-" + str(uuid4())},
    )
    assert missing.status_code == 200, missing.text
    assert missing.json()["total"] == 0
