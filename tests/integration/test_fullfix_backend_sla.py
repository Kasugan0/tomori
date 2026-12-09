from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest
from httpx import AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from integration.conftest import auth_headers_for
from integration.test_api_state_machine import _create_manual_ticket
from tomori.models.audit_log import AuditLog
from tomori.models.fault_ticket import FaultTicket
from tomori.models.notification_task import NotificationTask
from tomori.services.sla import compute_deadlines, run_sla_scan


@pytest.mark.parametrize("same_scan", [False, True])
async def test_response_timeout_upgrades_once_to_repair(
    api_client: AsyncClient, async_engine: AsyncEngine, same_scan: bool
) -> None:
    inspector = await auth_headers_for(api_client, "inspector1")
    ticket = await _create_manual_ticket(api_client, inspector)
    ticket_id = int(ticket["id"])
    now = datetime.now(UTC)
    async with AsyncSession(async_engine) as session, session.begin():
        await session.execute(
            update(FaultTicket)
            .where(FaultTicket.id == ticket_id)
            .values(
                response_deadline_at=now - timedelta(hours=2),
                repair_deadline_at=now - timedelta(hours=1),
            )
        )

    async def scan(at: datetime) -> None:
        async with AsyncSession(async_engine) as session, session.begin():
            await run_sla_scan(session, now=at)

    if not same_scan:
        await scan(now - timedelta(minutes=90))
        async with AsyncSession(async_engine) as session:
            stored = await session.get(FaultTicket, ticket_id)
            assert stored is not None and stored.overdue_stage == "RESPONSE"
    await scan(now)
    await scan(now + timedelta(minutes=1))

    async with AsyncSession(async_engine) as session:
        stored = await session.get(FaultTicket, ticket_id)
        assert stored is not None and stored.is_sla_overdue
        assert stored.overdue_stage == "REPAIR"
        notifications = list(
            (
                await session.scalars(
                    select(NotificationTask).where(
                        NotificationTask.related_ticket_id == ticket_id,
                        NotificationTask.event_type.in_(
                            ("DISPATCH_RESPONSE_TIMEOUT", "REPAIR_SLA_TIMEOUT")
                        ),
                    )
                )
            ).all()
        )
        counts = Counter(
            (item.event_type, item.recipient_account_id) for item in notifications
        )
        assert {event for event, _ in counts} == {
            "DISPATCH_RESPONSE_TIMEOUT",
            "REPAIR_SLA_TIMEOUT",
        }
        assert all(count == 1 for count in counts.values())
        audits = list(
            (
                await session.scalars(
                    select(AuditLog).where(
                        AuditLog.ticket_id == ticket_id,
                        AuditLog.action == "SLA_TIMEOUT_MARKED",
                    )
                )
            ).all()
        )
        assert Counter(
            cast(dict[str, Any], row.business_snapshot_json)["overdue_stage"]
            for row in audits
        ) == {
            "RESPONSE": 1,
            "REPAIR": 1,
        }


def test_default_policy_has_no_response_deadline() -> None:
    now = datetime.now(UTC)
    response, repair = compute_deadlines(now)
    assert response is None
    assert repair == now + timedelta(hours=48)
