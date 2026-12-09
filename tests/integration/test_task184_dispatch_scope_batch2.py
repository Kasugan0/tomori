"""Dispatch writes and scope revocation serialize on the same PostgreSQL lock."""

from __future__ import annotations

from collections import Counter
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from integration.conftest import (
    auth_headers_for,
    new_idem_key,
    ticket_operation_headers,
)
from integration.test_residual_backend_reassign_scope import _prepare, _snapshot
from integration.test_task238_scope_api_concurrency import _account, _audit, _race
from tomori.models.audit_log import AuditLog
from tomori.models.scope_authorization import ScopeAuthorization
from tomori.services.state_machine import list_region_admin_ids

_SCOPE_PATH = "/api/v1/scope-authorizations"
_SUCCESS = {
    "dispatch": (201, "TICKET_DISPATCHED"),
    "reassign": (200, "TICKET_REASSIGNED"),
    "accept": (200, "DISPATCH_ACCEPTED"),
}


async def _region_scopes(
    engine: AsyncEngine, region_id: int
) -> dict[int, dict[str, object]]:
    async with AsyncSession(engine) as session:
        rows = await session.execute(
            select(ScopeAuthorization.__table__).where(
                ScopeAuthorization.region_id == region_id
            )
        )
        return {
            row["id"]: {key: value for key, value in row.items() if key != "updated_at"}
            for row in rows.mappings()
        }


async def _successful_audits(
    engine: AsyncEngine, ticket_id: int, path: str, idem_key: str
) -> list[AuditLog]:
    async with AsyncSession(engine) as session:
        return list(
            await session.scalars(
                select(AuditLog).where(
                    AuditLog.response_status.between(200, 299),
                    (AuditLog.idempotency_key == idem_key)
                    | ((AuditLog.ticket_id == ticket_id) & (AuditLog.path == path)),
                )
            )
        )


@pytest.mark.parametrize(
    ("operation", "scope_type"),
    [
        ("dispatch", "MANAGE"),
        ("dispatch", "REPAIR"),
        ("reassign", "MANAGE"),
        ("reassign", "REPAIR"),
        ("accept", "REPAIR"),
    ],
)
@pytest.mark.parametrize(
    "delete_first", [True, False], ids=["delete-first", "business-first"]
)
async def test_dispatch_scope_delete_order(
    api_client: AsyncClient,
    async_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
    scope_type: str,
    delete_first: bool,
) -> None:
    ticket_id, candidate = await _prepare(
        api_client, dispatched=operation != "dispatch"
    )
    before = await _snapshot(async_engine, ticket_id)
    (ticket,), dispatches, notifications = before
    region_id = ticket.region_id
    admin_headers = await auth_headers_for(api_client, "admin")
    admin_id = await _account(api_client, admin_headers)

    payload: dict[str, object] | None = None
    if operation == "accept":
        (initial_dispatch,) = dispatches
        actor_id = initial_dispatch.technician_account_id
        technician_id = actor_id
        repair_scope_id = initial_dispatch.scope_authorization_id
        path = f"/api/v1/dispatches/{initial_dispatch.id}/accept"
        actor_headers = await auth_headers_for(api_client, "tech1")
        assert await _account(api_client, actor_headers) == actor_id
        headers = {**actor_headers, "Idempotency-Key": new_idem_key("task184-accept")}
    else:
        actor_id = admin_id
        technician_id = candidate["account_id"]
        repair_scope_id = candidate["scope_authorization_id"]
        path = f"/api/v1/tickets/{ticket_id}/{operation}"
        headers = await ticket_operation_headers(
            api_client, admin_headers, ticket_id, operation
        )
        payload = {
            "technician_account_id": technician_id,
            "scope_authorization_id": repair_scope_id,
        }
        if operation == "reassign":
            payload.update(reason="权限撤销并发改派", escalate=True)

    scopes_before = await _region_scopes(async_engine, region_id)
    scope_account_id = admin_id if scope_type == "MANAGE" else technician_id
    (revoked_id,) = (
        scope_id
        for scope_id, scope in scopes_before.items()
        if scope["account_id"] == scope_account_id
        and scope["scope_type"] == scope_type
        and scope["is_active"] is True
    )
    if scope_type == "REPAIR":
        assert revoked_id == repair_scope_id

    business_id, delete_id = str(uuid4()), str(uuid4())
    delete_path = f"{_SCOPE_PATH}/{revoked_id}"

    async def business() -> Response:
        return await api_client.post(
            path, headers={**headers, "X-Request-Id": business_id}, json=payload
        )

    async def revoke() -> Response:
        return await api_client.delete(
            delete_path, headers={**admin_headers, "X-Request-Id": delete_id}
        )

    # _race identifies each HTTP transaction by PID and verifies the waiter is blocked
    # by the first request's matching advisory lock before releasing its commit.
    lock_name = f"tomori:scope:{scope_account_id}:{region_id}:{scope_type}"
    if delete_first:
        revoked, result = await _race(
            async_engine,
            monkeypatch,
            lock_name,
            revoke,
            business,
            ("exclusive", "shared"),
        )
    else:
        result, revoked = await _race(
            async_engine,
            monkeypatch,
            lock_name,
            business,
            revoke,
            ("shared", "exclusive"),
        )

    assert revoked.status_code == 200, revoked.text
    assert revoked.json()["id"] == revoked_id
    assert revoked.json()["is_active"] is False
    assert await _region_scopes(async_engine, region_id) == {
        **scopes_before,
        revoked_id: {**scopes_before[revoked_id], "is_active": False},
    }
    audit = await _audit(async_engine, delete_id, "SCOPE_AUTHORIZATION_REVOKED")
    assert (audit.method, audit.path, audit.response_status) == (
        "DELETE",
        delete_path,
        200,
    )
    assert (audit.resource_type, audit.resource_id, audit.actor_account_id) == (
        "SCOPE_AUTHORIZATION",
        revoked_id,
        admin_id,
    )
    assert audit.business_snapshot_json is not None
    assert audit.business_snapshot_json["account_id"] == scope_account_id
    assert audit.business_snapshot_json["region_id"] == region_id

    idem_key = headers["Idempotency-Key"]
    if operation != "accept":
        # Read the fence with a fresh operation identity to check the committed
        # generation.
        current = await ticket_operation_headers(
            api_client, admin_headers, ticket_id, operation
        )
        assert int(current["X-Operation-Generation"]) == (
            int(headers["X-Operation-Generation"]) + int(not delete_first)
        )

    if delete_first:
        scope_denial = scope_type == "MANAGE" or operation == "accept"
        expected = (
            (403, "FORBIDDEN_REGION_SCOPE")
            if scope_denial
            else (422, "DISPATCH_TECHNICIAN_NOT_ELIGIBLE")
        )
        assert result.status_code == expected[0], result.text
        assert result.json()["error"]["code"] == expected[1]
        assert await _snapshot(async_engine, ticket_id) == before
        assert await _successful_audits(async_engine, ticket_id, path, idem_key) == []
        if scope_type == "MANAGE":
            denial = await _audit(async_engine, business_id, "FORBIDDEN_ACCESS_DENIED")
            assert (
                denial.ticket_id,
                denial.actor_account_id,
                denial.response_status,
            ) == (ticket_id, actor_id, 403)
            assert denial.error_code == expected[1]
        return

    success_status, action = _SUCCESS[operation]
    assert result.status_code == success_status, result.text
    committed = await _snapshot(async_engine, ticket_id)
    (saved_ticket,), records, saved_notifications = committed
    response = result.json()
    saved_dispatch = records[-1]
    assert response["id"] == saved_dispatch.id
    assert saved_ticket.region_id == region_id
    assert saved_dispatch.technician_account_id == technician_id
    assert saved_dispatch.scope_authorization_id == repair_scope_id
    assert saved_notifications[: len(notifications)] == notifications
    added_notifications = Counter(
        (row.event_type, row.recipient_account_id, row.related_dispatch_id)
        for row in saved_notifications[len(notifications) :]
    )

    if operation == "accept":
        assert len(records) == 1
        assert saved_dispatch.id == dispatches[0].id
        assert (
            saved_dispatch.status == "ACCEPTED"
            and saved_dispatch.accepted_at is not None
        )
        assert saved_ticket.status == "IN_REPAIR"
        async with AsyncSession(async_engine) as session:
            admin_ids = await list_region_admin_ids(session, region_id)
        recipients = {*admin_ids, ticket.reporter_account_id}
        assert added_notifications == Counter(
            ("DISPATCH_ACCEPTED", recipient_id, None) for recipient_id in recipients
        )
    else:
        assert len(records) == len(dispatches) + 1
        assert (
            saved_dispatch.status == "PENDING_ACCEPT"
            and saved_dispatch.accepted_at is None
        )
        assert saved_ticket.status == "DISPATCHED"
        expected_notifications = Counter(
            {("TICKET_DISPATCHED", technician_id, saved_dispatch.id): 1}
        )
        if operation == "reassign":
            assert saved_ticket == ticket
            old_dispatch, _ = records
            assert (
                old_dispatch.id == dispatches[0].id
                and old_dispatch.status == "ESCALATED"
            )
            assert (
                old_dispatch.technician_account_id
                == dispatches[0].technician_account_id
            )
            expected_notifications[
                (
                    "DISPATCH_TIMEOUT_REASSIGNED",
                    old_dispatch.technician_account_id,
                    old_dispatch.id,
                )
            ] = 1
        assert added_notifications == expected_notifications

    replay = await api_client.post(
        path, headers={**headers, "X-Request-Id": str(uuid4())}, json=payload
    )
    assert replay.status_code == success_status, replay.text
    assert replay.headers["X-Idempotent-Replay"] == "true"
    assert replay.json() == response
    assert await _snapshot(async_engine, ticket_id) == committed
    audits = await _successful_audits(async_engine, ticket_id, path, idem_key)
    assert len(audits) == 2
    (success,) = (a for a in audits if a.idempotency_key == idem_key)
    (extra,) = (a for a in audits if a.idempotency_key is None)
    assert (extra.request_id, extra.actor_account_id, extra.path, extra.ticket_id) == (
        UUID(business_id),
        actor_id,
        path,
        ticket_id,
    )
    if operation == "reassign":
        assert (extra.resource_type, extra.resource_id, extra.action) == (
            "DISPATCH",
            dispatches[0].id,
            "DISPATCH_ESCALATED",
        )
        extra_states = ("PENDING_ACCEPT", "ESCALATED")
    else:
        assert (extra.resource_type, extra.resource_id, extra.action) == (
            "FAULT_TICKET",
            ticket_id,
            action,
        )
        extra_states = (ticket.status, saved_ticket.status)
    assert extra.business_snapshot_json is not None
    assert (
        extra.business_snapshot_json["from_status"],
        extra.business_snapshot_json["to_status"],
    ) == extra_states
    assert success.business_snapshot_json is not None
    assert (
        success.business_snapshot_json["from_status"],
        success.business_snapshot_json["to_status"],
    ) == (
        "PENDING_ACCEPT" if operation == "accept" else None,
        saved_dispatch.status,
    )
    assert success.request_id == UUID(business_id)
    assert (success.action, success.actor_account_id, success.response_status) == (
        action,
        actor_id,
        success_status,
    )
    assert (
        success.ticket_id,
        success.method,
        success.path,
        success.idempotency_key,
    ) == (ticket_id, "POST", path, idem_key)
    assert (success.resource_type, success.resource_id) == (
        "DISPATCH",
        saved_dispatch.id,
    )
    assert success.response_body_json == response
