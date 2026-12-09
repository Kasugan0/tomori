import asyncio
from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from httpx import AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from integration.conftest import auth_headers_for, ticket_operation_headers
from integration.test_api_state_machine import (
    _accept_and_complete,
    _create_manual_ticket,
    _dispatch_to_tech1,
)
from tomori.models.audit_log import AuditLog
from tomori.models.fault_ticket import FaultTicket
from tomori.models.notification_task import NotificationTask
from tomori.services.sla import run_sla_scan


async def test_concurrent_scanners_skip_locked_ticket(
    api_client: AsyncClient, async_engine: AsyncEngine
) -> None:
    inspector = await auth_headers_for(api_client, "inspector1")
    ticket_id = int((await _create_manual_ticket(api_client, inspector))["id"])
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

    locked = asyncio.Event()
    release = asyncio.Event()
    async with (
        AsyncSession(async_engine, expire_on_commit=False) as first,
        AsyncSession(async_engine, expire_on_commit=False) as second,
    ):
        cached = await second.get(FaultTicket, ticket_id)
        assert cached is not None and not cached.is_sla_overdue
        await second.commit()
        original_scalars = first.scalars

        async def pause_after_lock(statement: Any, *args: Any, **kwargs: Any) -> Any:
            result = await original_scalars(statement, *args, **kwargs)
            if not locked.is_set():
                locked.set()
                await asyncio.wait_for(release.wait(), timeout=10)
            return result

        first.scalars = pause_after_lock  # type: ignore[method-assign]

        async def scan_first() -> dict[str, int]:
            async with first.begin():
                return await run_sla_scan(first, now=now)

        task = asyncio.create_task(scan_first())
        try:
            await asyncio.wait_for(locked.wait(), timeout=10)
            async with second.begin():
                skipped = await asyncio.wait_for(
                    run_sla_scan(second, now=now), timeout=10
                )
            assert skipped["marked_overdue"] == 0
            assert skipped["notifications_created"] == 0
            release.set()
            marked = await asyncio.wait_for(task, timeout=10)
            assert marked["marked_overdue"] == 2
            async with second.begin():
                repeated = await asyncio.wait_for(
                    run_sla_scan(second, now=now), timeout=10
                )
            assert repeated["marked_overdue"] == 0
            assert repeated["notifications_created"] == 0
        finally:
            release.set()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async with AsyncSession(async_engine) as session:
        stored = await session.get(FaultTicket, ticket_id)
        assert stored is not None and stored.overdue_stage == "REPAIR"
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


async def test_repair_timeout_excludes_closed_and_pending_acceptance(
    api_client: AsyncClient, async_engine: AsyncEngine
) -> None:
    inspector = await auth_headers_for(api_client, "inspector1")
    admin = await auth_headers_for(api_client, "admin")
    technician = await auth_headers_for(api_client, "tech1")
    ids = []
    now = datetime.now(UTC)
    for fault_type in ("LAMP_OUT", "OCCLUDED"):
        ticket_id = int(
            (await _create_manual_ticket(api_client, inspector, fault_type=fault_type))[
                "id"
            ]
        )
        ids.append(ticket_id)
        async with AsyncSession(async_engine) as session, session.begin():
            await session.execute(
                update(FaultTicket)
                .where(FaultTicket.id == ticket_id)
                .values(
                    response_deadline_at=now - timedelta(hours=1),
                    repair_deadline_at=now + timedelta(hours=1),
                )
            )
            await run_sla_scan(session, now=now)
        dispatch = await _dispatch_to_tech1(api_client, admin, ticket_id)
        await _accept_and_complete(api_client, technician, int(dispatch["id"]))
    response = await api_client.post(
        f"/api/v1/tickets/{ids[0]}/acceptance",
        json={"decision": "APPROVED", "comment": "验收通过"},
        headers=await ticket_operation_headers(
            api_client, inspector, ids[0], "acceptance"
        ),
    )
    assert response.status_code == 200, response.text
    assert response.json()["ticket"]["status"] == "CLOSED"
    async with AsyncSession(async_engine) as session, session.begin():
        await session.execute(
            update(FaultTicket)
            .where(FaultTicket.id.in_(ids))
            .values(repair_deadline_at=now - timedelta(minutes=1))
        )
        await run_sla_scan(session, now=now)
    async with AsyncSession(async_engine) as session:
        tickets = list(
            (
                await session.scalars(
                    select(FaultTicket).where(FaultTicket.id.in_(ids))
                )
            ).all()
        )
        assert {item.status for item in tickets} == {"CLOSED", "PENDING_ACCEPTANCE"}
        assert all(item.overdue_stage == "RESPONSE" for item in tickets)
        repair_notifications = list(
            (
                await session.scalars(
                    select(NotificationTask).where(
                        NotificationTask.related_ticket_id.in_(ids),
                        NotificationTask.event_type == "REPAIR_SLA_TIMEOUT",
                    )
                )
            ).all()
        )
        assert repair_notifications == []
        audits = list(
            (
                await session.scalars(
                    select(AuditLog).where(
                        AuditLog.ticket_id.in_(ids),
                        AuditLog.action == "SLA_TIMEOUT_MARKED",
                    )
                )
            ).all()
        )
        assert Counter(
            cast(dict[str, Any], row.business_snapshot_json)["overdue_stage"]
            for row in audits
        ) == {"RESPONSE": 2}
