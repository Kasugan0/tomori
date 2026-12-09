from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from integration.conftest import auth_headers_for
from integration.test_api_state_machine import _create_manual_ticket
from tomori.models.audit_log import AuditLog
from tomori.models.fault_ticket import FaultTicket
from tomori.models.notification_task import NotificationTask
from tomori.services.exceptions import INVALID_RULE_PAYLOAD, AppError
from tomori.services.request_identity import canonical_audit_request_id
from tomori.services.sla import compute_deadlines, run_sla_scan


async def test_repair_notice_matches_current_deadline(
    api_client: AsyncClient, async_engine: AsyncEngine
) -> None:
    inspector = await auth_headers_for(api_client, "inspector1")
    ticket_id = int((await _create_manual_ticket(api_client, inspector))["id"])
    async with AsyncSession(async_engine) as session, session.begin():
        ticket = await session.get(FaultTicket, ticket_id)
        assert ticket is not None
        ticket_no = ticket.ticket_no
        assert ticket.confirmed_at is not None
        assert ticket.repair_deadline_at == ticket.confirmed_at + timedelta(hours=48)
        deadline = ticket.repair_deadline_at
        assert deadline is not None
        await run_sla_scan(
            session, now=deadline + timedelta(seconds=1), request_id="sla-request-test"
        )

    async with AsyncSession(async_engine) as session:
        notifications = list(
            (
                await session.scalars(
                    select(NotificationTask).where(
                        NotificationTask.related_ticket_id == ticket_id,
                        NotificationTask.event_type == "REPAIR_SLA_TIMEOUT",
                    )
                )
            ).all()
        )
        assert notifications
        for notification in notifications:
            assert notification.title == f"工单 {ticket_no} 超过维修期限"
            assert notification.body == f"工单 {ticket_no} 已超过维修期限，请尽快处理。"
        audit = await session.scalar(
            select(AuditLog).where(
                AuditLog.ticket_id == ticket_id, AuditLog.action == "SLA_TIMEOUT_MARKED"
            )
        )
        assert audit is not None
        assert audit.business_snapshot_json is not None
        assert audit.request_id == canonical_audit_request_id("sla-request-test")
        assert audit.business_snapshot_json["raw_request_id"] == "sla-request-test"
        assert audit.business_snapshot_json["overdue_stage"] == "REPAIR"
        assert (
            audit.business_snapshot_json["repair_deadline_at"] == deadline.isoformat()
        )


@pytest.mark.parametrize("hours", [12, 72, 0, -1, True, False, 48.0, "48", None])
def test_compute_deadlines_rejects_nonstatutory_hours(hours: object) -> None:
    with pytest.raises(AppError) as caught:
        compute_deadlines(datetime.now(UTC), {"statutory_deadline_hours": hours})
    assert caught.value.code == INVALID_RULE_PAYLOAD
    assert caught.value.details == {
        "statutory_deadline_hours": hours,
        "expected_statutory_deadline_hours": 48,
    }
    assert "整数 48" in caught.value.message
    assert "创建并启用新的 48 小时 SLA 规则" in caught.value.message


@pytest.mark.parametrize("hours", [None, 48])
@pytest.mark.parametrize("response_minutes", [None, 30])
def test_compute_deadlines_preserves_defaults_and_response_extension(
    hours: int | None, response_minutes: int | None
) -> None:
    confirmed_at = datetime.now(UTC)
    policy = {"response_minutes": response_minutes}
    if hours is not None:
        policy["statutory_deadline_hours"] = hours
    response, repair = compute_deadlines(confirmed_at, policy)
    assert repair == confirmed_at + timedelta(hours=48)
    assert response == (
        None
        if response_minutes is None
        else confirmed_at + timedelta(minutes=response_minutes)
    )
