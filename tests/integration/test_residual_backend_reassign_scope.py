"""Region-scoped authorization for dispatch and reassignment."""

from __future__ import annotations

from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from integration.conftest import (
    auth_headers_for,
    build_ticket_operation_headers,
    login_user,
    new_idem_key,
    ticket_operation_headers,
)
from tomori.models.account import Account
from tomori.models.dispatch_record import DispatchRecord
from tomori.models.fault_ticket import FaultTicket
from tomori.models.notification_task import NotificationTask
from tomori.models.scope_authorization import ScopeAuthorization
from tomori.schemas.dispatch import TicketDispatchIn, TicketReassignIn
from tomori.services.dispatching.service import dispatch_ticket, reassign_ticket
from tomori.services.exceptions import AppError


async def _prepare(
    client: AsyncClient, *, dispatched: bool
) -> tuple[int, dict[str, Any]]:
    admin = await auth_headers_for(client, "admin")
    inspector = await auth_headers_for(client, "inspector1")
    points = (await client.get("/api/v1/lighting-points", headers=admin)).json()[
        "items"
    ]
    point = next(p for p in points if p["point_code"] == "SL-ZZ-JS-0001")
    response = await client.post(
        "/api/v1/tickets",
        json={
            "lighting_point_id": point["id"],
            "fault_type": "LAMP_OUT",
            "title": "权限改派",
            "safety_flag": False,
        },
        headers={**inspector, "Idempotency-Key": new_idem_key("scope-ticket")},
    )
    assert response.status_code == 201, response.text
    ticket_id = int(response.json()["id"])
    candidates = (
        await client.get(
            f"/api/v1/tickets/{ticket_id}/dispatch-candidates", headers=admin
        )
    ).json()["candidates"]
    first = next(c for c in candidates if c["username"] == "tech1")
    target = next(c for c in candidates if c["username"] == "tech2")
    if dispatched:
        response = await client.post(
            f"/api/v1/tickets/{ticket_id}/dispatch",
            json={
                "technician_account_id": first["account_id"],
                "scope_authorization_id": first["scope_authorization_id"],
            },
            headers=await ticket_operation_headers(
                client, admin, ticket_id, "dispatch"
            ),
        )
        assert response.status_code == 201, response.text
    return ticket_id, target


async def _snapshot(
    engine: AsyncEngine, ticket_id: int
) -> tuple[list[Any], list[Any], list[Any]]:
    async with AsyncSession(engine) as session:
        ticket = (
            await session.execute(
                select(FaultTicket.__table__).where(FaultTicket.id == ticket_id)
            )
        ).all()
        dispatches = (
            await session.execute(
                select(DispatchRecord.__table__)
                .where(DispatchRecord.ticket_id == ticket_id)
                .order_by(DispatchRecord.id)
            )
        ).all()
        notifications = (
            await session.execute(
                select(NotificationTask.__table__)
                .where(NotificationTask.related_ticket_id == ticket_id)
                .order_by(NotificationTask.id)
            )
        ).all()
        return list(ticket), list(dispatches), list(notifications)


async def _remove_manage(
    engine: AsyncEngine, ticket_id: int, *, all_regions: bool
) -> None:
    async with AsyncSession(engine) as session:
        admin = await session.scalar(select(Account).where(Account.username == "admin"))
        ticket = await session.get(FaultTicket, ticket_id)
        assert admin is not None and ticket is not None
        scopes = (
            await session.scalars(
                select(ScopeAuthorization).where(
                    ScopeAuthorization.account_id == admin.id,
                    ScopeAuthorization.scope_type == "MANAGE",
                    ScopeAuthorization.is_active.is_(True),
                )
            )
        ).all()
        assert any(scope.region_id == ticket.region_id for scope in scopes)
        if not all_regions:
            assert any(scope.region_id != ticket.region_id for scope in scopes)
        statement = update(ScopeAuthorization).where(
            ScopeAuthorization.account_id == admin.id,
            ScopeAuthorization.scope_type == "MANAGE",
        )
        if not all_regions:
            statement = statement.where(
                ScopeAuthorization.region_id == ticket.region_id
            )
        await session.execute(statement.values(is_active=False))
        await session.commit()


@pytest.mark.parametrize(
    "all_regions", [True, False], ids=["no-manage", "other-region"]
)
async def test_admin_reassign_requires_manage_in_ticket_region(
    api_client: AsyncClient, async_engine: AsyncEngine, all_regions: bool
) -> None:
    ticket_id, target = await _prepare(api_client, dispatched=True)
    login = await login_user(api_client, "admin")
    admin = {"Authorization": f"Bearer {login['access_token']}"}
    fence = await api_client.get(
        f"/api/v1/tickets/{ticket_id}/operation-fence", headers=admin
    )
    assert fence.status_code == 200, fence.text
    snapshot = fence.json()
    headers = build_ticket_operation_headers(
        admin,
        ticket_id,
        "reassign",
        epoch=snapshot["epoch"],
        owner_id=login["account"]["id"],
        generation=int(snapshot["generation"]),
    )
    await _remove_manage(async_engine, ticket_id, all_regions=all_regions)
    before = await _snapshot(async_engine, ticket_id)
    response = await api_client.post(
        f"/api/v1/tickets/{ticket_id}/reassign",
        json={
            "technician_account_id": target["account_id"],
            "scope_authorization_id": target["scope_authorization_id"],
            "reason": "改派",
            "escalate": True,
        },
        headers=headers,
    )
    assert response.status_code == 403, response.text
    assert response.json()["error"]["code"] == "FORBIDDEN_REGION_SCOPE"
    assert await _snapshot(async_engine, ticket_id) == before


async def test_admin_reassign_with_manage_succeeds(
    api_client: AsyncClient, async_engine: AsyncEngine
) -> None:
    ticket_id, target = await _prepare(api_client, dispatched=True)
    before = await _snapshot(async_engine, ticket_id)
    admin = await auth_headers_for(api_client, "admin")
    response = await api_client.post(
        f"/api/v1/tickets/{ticket_id}/reassign",
        json={
            "technician_account_id": target["account_id"],
            "scope_authorization_id": target["scope_authorization_id"],
            "reason": "改派",
            "escalate": True,
        },
        headers=await ticket_operation_headers(
            api_client, admin, ticket_id, "reassign"
        ),
    )
    assert response.status_code == 200, response.text
    async with AsyncSession(async_engine) as session:
        records = (
            await session.scalars(
                select(DispatchRecord)
                .where(DispatchRecord.ticket_id == ticket_id)
                .order_by(DispatchRecord.id)
            )
        ).all()
        assert len(records) == 2
        assert records[0].status == "ESCALATED"
        assert records[1].id == response.json()["id"]
        assert records[1].status == "PENDING_ACCEPT"
        assert records[1].technician_account_id == target["account_id"]
    after = await _snapshot(async_engine, ticket_id)
    assert after[0] == before[0]
    assert len(after[2]) == len(before[2]) + 2


@pytest.mark.parametrize("dispatched", [False, True], ids=["dispatch", "reassign"])
async def test_dispatch_services_require_manage(
    api_client: AsyncClient, async_engine: AsyncEngine, dispatched: bool
) -> None:
    ticket_id, target = await _prepare(api_client, dispatched=dispatched)
    await _remove_manage(async_engine, ticket_id, all_regions=True)
    before = await _snapshot(async_engine, ticket_id)
    async with AsyncSession(async_engine) as session:
        admin = await session.scalar(select(Account).where(Account.username == "admin"))
        assert admin is not None
        with pytest.raises(AppError) as error:
            if dispatched:
                await reassign_ticket(
                    session,
                    ticket_id=ticket_id,
                    actor=admin,
                    actor_role_code="ADMIN",
                    payload=TicketReassignIn(
                        technician_account_id=target["account_id"],
                        scope_authorization_id=target["scope_authorization_id"],
                        reason="改派",
                        escalate=True,
                    ),
                )
            else:
                await dispatch_ticket(
                    session,
                    ticket_id=ticket_id,
                    actor=admin,
                    actor_role_code="ADMIN",
                    payload=TicketDispatchIn(
                        technician_account_id=target["account_id"],
                        scope_authorization_id=target["scope_authorization_id"],
                    ),
                )
        assert error.value.code == "FORBIDDEN_REGION_SCOPE"
        await session.commit()
    assert await _snapshot(async_engine, ticket_id) == before
