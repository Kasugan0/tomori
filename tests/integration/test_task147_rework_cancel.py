from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from integration.conftest import (
    auth_headers_for,
    new_idem_key,
    ticket_operation_headers,
)
from integration.test_api_state_machine import _create_manual_ticket, _dispatch_to_tech1
from integration.test_regression_dispatch import (
    _backdate,
    _drive_to_rework_pending_dispatch,
)
from tomori.models.account import Account
from tomori.models.audit_log import AuditLog
from tomori.models.dispatch_record import DispatchRecord
from tomori.models.fault_ticket import FaultTicket
from tomori.models.notification_task import NotificationTask
from tomori.models.rework_order import ReworkOrder


async def _snapshot(engine: AsyncEngine, ticket_id: int) -> dict[str, Any]:
    async with AsyncSession(engine) as session:
        ticket = (
            (
                await session.execute(
                    select(FaultTicket.__table__).where(FaultTicket.id == ticket_id)
                )
            )
            .mappings()
            .one()
        )
        reworks = (
            (
                await session.execute(
                    select(ReworkOrder.__table__)
                    .where(ReworkOrder.ticket_id == ticket_id)
                    .order_by(ReworkOrder.id)
                )
            )
            .mappings()
            .all()
        )
        dispatches = (
            (
                await session.execute(
                    select(DispatchRecord.__table__)
                    .where(DispatchRecord.ticket_id == ticket_id)
                    .order_by(DispatchRecord.id)
                )
            )
            .mappings()
            .all()
        )
        audits = (
            (
                await session.execute(
                    select(AuditLog.__table__)
                    .where(
                        AuditLog.ticket_id == ticket_id, AuditLog.response_status < 400
                    )
                    .order_by(AuditLog.id)
                )
            )
            .mappings()
            .all()
        )
        notifications = (
            (
                await session.execute(
                    select(NotificationTask.__table__)
                    .where(NotificationTask.related_ticket_id == ticket_id)
                    .order_by(NotificationTask.id)
                )
            )
            .mappings()
            .all()
        )
        return {
            "notifications": [dict(row) for row in notifications],
            "ticket": dict(ticket),
            "reworks": [dict(row) for row in reworks],
            "dispatches": [dict(row) for row in dispatches],
            "audits": [dict(row) for row in audits],
        }


@pytest.mark.parametrize("recycle", ["reject", "timeout"])
async def test_cancel_recycled_rework_is_rejected_without_business_writes(
    api_client: AsyncClient, async_engine: AsyncEngine, recycle: str
) -> None:
    admin = await auth_headers_for(api_client, "admin")
    inspector = await auth_headers_for(api_client, "inspector1")
    technician = await auth_headers_for(api_client, "tech1")
    ticket_id, rework = await _drive_to_rework_pending_dispatch(
        api_client, admin_hdr=admin, insp_hdr=inspector, tech_hdr=technician
    )
    dispatch = await _dispatch_to_tech1(api_client, admin, ticket_id)
    assert dispatch["rework_order_id"] == rework["id"]

    if recycle == "reject":
        response = await api_client.post(
            f"/api/v1/dispatches/{dispatch['id']}/reject",
            json={"reject_reason": "工具未带齐"},
            headers={**technician, "Idempotency-Key": new_idem_key("task147-reject")},
        )
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "REJECTED"
        expected_dispatch_status = "REJECTED"
    else:
        await _backdate(
            async_engine,
            dispatch_id=int(dispatch["id"]),
            past=datetime.now(UTC) - timedelta(hours=1),
        )
        response = await api_client.post("/api/v1/sla/scan", headers=admin)
        assert response.status_code == 200, response.text
        assert response.json()["timeout_reassigned"] >= 1
        expected_dispatch_status = "TIMEOUT_REASSIGNED"

    before = await _snapshot(async_engine, ticket_id)
    assert before["ticket"]["status"] == "PENDING_DISPATCH"
    assert len(before["reworks"]) == 1
    assert before["reworks"][0]["id"] == rework["id"]
    assert before["reworks"][0]["status"] == "PENDING_DISPATCH"
    recycled_dispatch = next(
        row for row in before["dispatches"] if row["id"] == dispatch["id"]
    )
    assert recycled_dispatch["status"] == expected_dispatch_status
    assert recycled_dispatch["rework_order_id"] == rework["id"]

    cancel_headers = await ticket_operation_headers(
        api_client, inspector, ticket_id, "cancel"
    )
    response = await api_client.post(
        f"/api/v1/tickets/{ticket_id}/cancel",
        json={"cancel_reason": "现场核实误报撤销"},
        headers=cancel_headers,
    )
    assert response.status_code == 422, response.text
    error = response.json()["error"]
    assert error["code"] == "INVALID_STATE_TRANSITION"
    assert error["details"]["rework_order_id"] == rework["id"]
    assert await _snapshot(async_engine, ticket_id) == before

    async with AsyncSession(async_engine) as session:
        successful_cancel = await session.scalar(
            select(AuditLog.id).where(
                AuditLog.idempotency_key == cancel_headers["Idempotency-Key"],
                AuditLog.response_status < 400,
            )
        )
        assert successful_cancel is None


async def test_cancel_pending_ticket_without_rework_succeeds(
    api_client: AsyncClient, async_engine: AsyncEngine
) -> None:
    inspector = await auth_headers_for(api_client, "inspector1")
    ticket = await _create_manual_ticket(api_client, inspector)
    ticket_id = int(ticket["id"])
    before = await _snapshot(async_engine, ticket_id)
    assert before["ticket"]["status"] == "PENDING_DISPATCH"
    assert before["reworks"] == []

    cancel_headers = await ticket_operation_headers(
        api_client, inspector, ticket_id, "cancel"
    )
    cancel_started = datetime.now(UTC)
    response = await api_client.post(
        f"/api/v1/tickets/{ticket_id}/cancel",
        json={"cancel_reason": "现场核实误报撤销"},
        headers=cancel_headers,
    )
    cancel_finished = datetime.now(UTC)
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "CANCELLED"
    after = await _snapshot(async_engine, ticket_id)
    assert after["ticket"]["status"] == "CANCELLED"
    assert after["ticket"]["cancel_reason"] == "现场核实误报撤销"
    assert cancel_started <= after["ticket"]["cancelled_at"] <= cancel_finished
    async with AsyncSession(async_engine) as session:
        reporter = await session.scalar(
            select(Account).where(Account.username == "inspector1")
        )
        admin = await session.scalar(select(Account).where(Account.username == "admin"))
        assert reporter is not None and admin is not None
        assert after["ticket"]["cancelled_by_account_id"] == reporter.id
        admin_id = admin.id
    cancel_notifications = [
        row for row in after["notifications"] if row["event_type"] == "TICKET_CANCELLED"
    ]
    assert [
        (row["recipient_account_id"], row["event_type"], row["related_ticket_id"])
        for row in cancel_notifications
    ] == [(admin_id, "TICKET_CANCELLED", ticket_id)]
    assert after["reworks"] == []
    assert any(
        audit["action"] == "TICKET_CANCELLED"
        and audit["idempotency_key"] == cancel_headers["Idempotency-Key"]
        for audit in after["audits"]
    )
