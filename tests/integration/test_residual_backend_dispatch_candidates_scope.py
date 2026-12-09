"""Region authorization for dispatch candidate lookup."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from integration.conftest import auth_headers_for, new_idem_key
from tomori.models.account import Account
from tomori.models.dispatch_record import DispatchRecord
from tomori.models.fault_ticket import FaultTicket
from tomori.models.notification_task import NotificationTask
from tomori.models.scope_authorization import ScopeAuthorization


async def _ticket(client: AsyncClient) -> int:
    admin = await auth_headers_for(client, "admin")
    inspector = await auth_headers_for(client, "inspector1")
    points = await client.get("/api/v1/lighting-points", headers=admin)
    assert points.status_code == 200, points.text
    point = next(
        p for p in points.json()["items"] if p["point_code"] == "SL-ZZ-JS-0001"
    )
    response = await client.post(
        "/api/v1/tickets",
        json={
            "lighting_point_id": point["id"],
            "fault_type": "LAMP_OUT",
            "title": "候选人区域权限",
            "safety_flag": False,
        },
        headers={**inspector, "Idempotency-Key": new_idem_key("candidates-scope")},
    )
    assert response.status_code == 201, response.text
    return int(response.json()["id"])


async def _snapshot(engine: AsyncEngine, ticket_id: int) -> tuple[list[Any], ...]:
    async with AsyncSession(engine) as session:
        ticket = await session.execute(
            select(FaultTicket.__table__).where(FaultTicket.id == ticket_id)
        )
        dispatches = await session.execute(
            select(DispatchRecord.__table__)
            .where(DispatchRecord.ticket_id == ticket_id)
            .order_by(DispatchRecord.id)
        )
        notifications = await session.execute(
            select(NotificationTask.__table__)
            .where(NotificationTask.related_ticket_id == ticket_id)
            .order_by(NotificationTask.id)
        )
        return list(ticket), list(dispatches), list(notifications)


@pytest.mark.parametrize("scope", ["valid", "none", "other-region", "expired"])
async def test_admin_candidates_require_current_manage_in_ticket_region(
    api_client: AsyncClient, async_engine: AsyncEngine, scope: str
) -> None:
    ticket_id = await _ticket(api_client)
    admin_headers = await auth_headers_for(api_client, "admin")
    async with AsyncSession(async_engine) as session:
        admin = await session.scalar(select(Account).where(Account.username == "admin"))
        ticket = await session.get(FaultTicket, ticket_id)
        assert admin is not None and ticket is not None
        region_id = ticket.region_id
        grants = (
            await session.scalars(
                select(ScopeAuthorization).where(
                    ScopeAuthorization.account_id == admin.id,
                    ScopeAuthorization.scope_type == "MANAGE",
                    ScopeAuthorization.is_active.is_(True),
                )
            )
        ).all()
        assert any(grant.region_id == region_id for grant in grants)
        if scope == "other-region":
            assert any(grant.region_id != region_id for grant in grants)
        statement = update(ScopeAuthorization).where(
            ScopeAuthorization.account_id == admin.id,
            ScopeAuthorization.scope_type == "MANAGE",
        )
        if scope == "none":
            await session.execute(statement.values(is_active=False))
        elif scope == "other-region":
            await session.execute(
                statement.where(ScopeAuthorization.region_id == region_id).values(
                    is_active=False
                )
            )
        elif scope == "expired":
            now = datetime.now(UTC)
            await session.execute(
                statement.where(ScopeAuthorization.region_id == region_id).values(
                    valid_from=now - timedelta(days=2), valid_to=now - timedelta(days=1)
                )
            )
        await session.commit()
    before = await _snapshot(async_engine, ticket_id)
    response = await api_client.get(
        f"/api/v1/tickets/{ticket_id}/dispatch-candidates", headers=admin_headers
    )
    if scope == "valid":
        assert response.status_code == 200, response.text
        assert isinstance(response.json()["candidates"], list)
    else:
        assert response.status_code == 403, response.text
        assert response.json()["error"]["code"] == "FORBIDDEN_REGION_SCOPE"
        assert response.json()["error"]["details"]["region_id"] == region_id
        assert response.json()["error"]["details"]["required_scope"] == "MANAGE"
    assert await _snapshot(async_engine, ticket_id) == before


@pytest.mark.parametrize("username", ["inspector1", "tech1"])
async def test_non_admin_cannot_get_candidates(
    api_client: AsyncClient, async_engine: AsyncEngine, username: str
) -> None:
    ticket_id = await _ticket(api_client)
    headers = await auth_headers_for(api_client, username)
    before = await _snapshot(async_engine, ticket_id)
    response = await api_client.get(
        f"/api/v1/tickets/{ticket_id}/dispatch-candidates", headers=headers
    )
    assert response.status_code == 403, response.text
    assert await _snapshot(async_engine, ticket_id) == before
