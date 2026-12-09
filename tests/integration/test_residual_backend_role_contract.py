from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from integration.conftest import (
    auth_headers_for,
    build_ticket_operation_headers,
    login_user,
    ticket_operation_headers,
)
from integration.test_fullfix_backend_confirm_reason import _draft
from tomori.models.account import Account
from tomori.models.audit_log import AuditLog
from tomori.models.dispatch_record import DispatchRecord
from tomori.models.fault_ticket import FaultTicket
from tomori.models.maintenance_region import MaintenanceRegion
from tomori.models.scope_authorization import ScopeAuthorization
from tomori.schemas.ticket import TicketConfirmIn
from tomori.services.exceptions import AppError
from tomori.services.tickets.lifecycle import confirm_ticket_flow


async def _snapshot(engine: AsyncEngine, ticket_id: int) -> tuple[Any, ...]:
    async with AsyncSession(engine) as session:
        ticket = await session.get(FaultTicket, ticket_id)
        assert ticket is not None
        dispatches = tuple(
            (row.id, row.status)
            for row in (
                await session.scalars(
                    select(DispatchRecord).where(DispatchRecord.ticket_id == ticket_id)
                )
            ).all()
        )
        successes = frozenset(
            row.id
            for row in (
                await session.scalars(
                    select(AuditLog).where(AuditLog.ticket_id == ticket_id)
                )
            ).all()
            if row.response_status is not None and 200 <= row.response_status < 300
        )
        return (
            ticket.status,
            ticket.priority,
            ticket.confirmed_by_inspector,
            ticket.confirmed_by_inspector_id,
            ticket.confirmed_at,
            dispatches,
            successes,
        )


async def _scope(engine: AsyncEngine, username: str, scope_type: str) -> int:
    async with AsyncSession(engine) as session:
        scope = await session.scalar(
            select(ScopeAuthorization)
            .join(Account, Account.id == ScopeAuthorization.account_id)
            .join(
                MaintenanceRegion, MaintenanceRegion.id == ScopeAuthorization.region_id
            )
            .where(
                Account.username == username,
                ScopeAuthorization.scope_type == scope_type,
                MaintenanceRegion.region_code == "ZZ-JS-01",
                ScopeAuthorization.is_active.is_(True),
            )
        )
        assert scope is not None
        return scope.id


async def test_confirm_requires_inspector_and_region(
    api_client: AsyncClient, async_engine: AsyncEngine
) -> None:
    inspector, ticket_id, payload = await _draft(api_client)
    admin_login = await login_user(api_client, "admin")
    admin = {"Authorization": f"Bearer {admin_login['access_token']}"}
    fence = await api_client.get(
        f"/api/v1/tickets/{ticket_id}/operation-fence", headers=inspector
    )
    assert fence.status_code == 200, fence.text
    snapshot = fence.json()
    before = await _snapshot(async_engine, ticket_id)
    denied = await api_client.post(
        f"/api/v1/tickets/{ticket_id}/confirm",
        json=payload,
        headers=build_ticket_operation_headers(
            admin,
            ticket_id,
            "confirm",
            epoch=snapshot["epoch"],
            owner_id=int(admin_login["account"]["id"]),
            generation=0,
        ),
    )
    assert denied.status_code == 403, denied.text
    assert denied.json()["error"]["code"] == "FORBIDDEN_ROLE"
    assert await _snapshot(async_engine, ticket_id) == before

    async with AsyncSession(async_engine) as session:
        ticket = await session.get(FaultTicket, ticket_id)
        actor = await session.scalar(select(Account).where(Account.username == "admin"))
        assert ticket is not None and actor is not None
        with pytest.raises(AppError) as error:
            await confirm_ticket_flow(
                session,
                ticket=ticket,
                payload=TicketConfirmIn.model_validate(payload),
                actor=actor,
                actor_role_code="ADMIN",
            )
        assert error.value.http_status == 403
        assert ticket.status == before[0]
        await session.commit()
    assert await _snapshot(async_engine, ticket_id) == before

    scope_id = await _scope(async_engine, "inspector1", "INSPECT")
    async with AsyncSession(async_engine) as session, session.begin():
        scope = await session.get(ScopeAuthorization, scope_id)
        other = await session.scalar(
            select(MaintenanceRegion).where(MaintenanceRegion.region_code == "ZZ-ZD-01")
        )
        assert scope is not None and other is not None
        original_region_id = scope.region_id
        inspector_id = scope.account_id
        scope.region_id = other.id
    denied = await api_client.post(
        f"/api/v1/tickets/{ticket_id}/confirm",
        json=payload,
        headers=build_ticket_operation_headers(
            inspector,
            ticket_id,
            "confirm",
            epoch=snapshot["epoch"],
            owner_id=inspector_id,
            generation=int(snapshot["generation"]),
        ),
    )
    assert denied.status_code == 403, denied.text
    assert denied.json()["error"]["code"] == "FORBIDDEN_REGION_SCOPE"
    assert denied.json()["error"]["details"]["required_scope"] == "INSPECT"
    assert await _snapshot(async_engine, ticket_id) == before
    async with AsyncSession(async_engine) as session, session.begin():
        scope = await session.get(ScopeAuthorization, scope_id)
        assert scope is not None
        scope.region_id = original_region_id

    confirmed = await api_client.post(
        f"/api/v1/tickets/{ticket_id}/confirm",
        json=payload,
        headers=await ticket_operation_headers(
            api_client, inspector, ticket_id, "confirm"
        ),
    )
    assert confirmed.status_code == 200, confirmed.text
    async with AsyncSession(async_engine) as session:
        ticket = await session.get(FaultTicket, ticket_id)
        actor = await session.scalar(
            select(Account).where(Account.username == "inspector1")
        )
        assert ticket is not None and actor is not None
        assert ticket.status == "PENDING_DISPATCH"
        assert ticket.confirmed_by_inspector is True
        assert ticket.confirmed_by_inspector_id == actor.id


async def test_dispatch_requires_manage_scope(
    api_client: AsyncClient, async_engine: AsyncEngine
) -> None:
    inspector, ticket_id, payload = await _draft(api_client)
    confirmed = await api_client.post(
        f"/api/v1/tickets/{ticket_id}/confirm",
        json=payload,
        headers=await ticket_operation_headers(
            api_client, inspector, ticket_id, "confirm"
        ),
    )
    assert confirmed.status_code == 200, confirmed.text
    admin = await auth_headers_for(api_client, "admin")
    candidates = await api_client.get(
        f"/api/v1/tickets/{ticket_id}/dispatch-candidates", headers=admin
    )
    assert candidates.status_code == 200, candidates.text
    candidate = next(
        c for c in candidates.json()["candidates"] if c["username"] == "tech1"
    )
    dispatch_payload = {
        "technician_account_id": candidate["account_id"],
        "scope_authorization_id": candidate["scope_authorization_id"],
    }
    scope_id = await _scope(async_engine, "admin", "MANAGE")
    async with AsyncSession(async_engine) as session, session.begin():
        scope = await session.get(ScopeAuthorization, scope_id)
        assert scope is not None
        scope.is_active = False
    before = await _snapshot(async_engine, ticket_id)
    denied = await api_client.post(
        f"/api/v1/tickets/{ticket_id}/dispatch",
        json=dispatch_payload,
        headers=await ticket_operation_headers(
            api_client, admin, ticket_id, "dispatch"
        ),
    )
    assert denied.status_code == 403, denied.text
    assert denied.json()["error"]["code"] == "FORBIDDEN_REGION_SCOPE"
    assert denied.json()["error"]["details"]["required_scope"] == "MANAGE"
    assert await _snapshot(async_engine, ticket_id) == before
    async with AsyncSession(async_engine) as session, session.begin():
        scope = await session.get(ScopeAuthorization, scope_id)
        assert scope is not None
        scope.is_active = True
    dispatched = await api_client.post(
        f"/api/v1/tickets/{ticket_id}/dispatch",
        json=dispatch_payload,
        headers=await ticket_operation_headers(
            api_client, admin, ticket_id, "dispatch"
        ),
    )
    assert dispatched.status_code == 201, dispatched.text
    async with AsyncSession(async_engine) as session:
        ticket = await session.get(FaultTicket, ticket_id)
        dispatch = await session.get(DispatchRecord, dispatched.json()["id"])
        assert ticket is not None and ticket.status == "DISPATCHED"
        assert dispatch is not None and dispatch.ticket_id == ticket_id
