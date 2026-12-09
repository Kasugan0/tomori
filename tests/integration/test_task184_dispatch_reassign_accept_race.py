"""同一原派工的 HTTP 改派、接单必须按实际取得工单锁的顺序提交。"""

import asyncio
from collections import Counter
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from integration.conftest import (
    auth_headers_for,
    new_idem_key,
    ticket_operation_headers,
)
from integration.test_api_state_machine import _create_manual_ticket, _dispatch_to_tech1
from tomori.api.v1 import dispatches
from tomori.models.audit_log import AuditLog
from tomori.models.dispatch_record import DispatchRecord
from tomori.models.fault_ticket import FaultTicket
from tomori.models.notification_task import NotificationTask
from tomori.services.dispatching.service import accept_dispatch, reassign_ticket


async def _wait_for_row_lock(
    observer: AsyncSession,
    waiter: int,
    blocker: int,
    table: str,
    request: asyncio.Task[Response],
) -> None:
    assert waiter != blocker
    # pg_stat_activity may truncate a wide ORM SELECT before its FROM / FOR UPDATE
    # clause.
    statement = text("""
        SELECT wait_event_type = 'Lock' AND wait_event IN ('transactionid', 'tuple')
               AND :blocker = ANY(pg_blocking_pids(pid)) AND lower(query) LIKE :prefix
        FROM pg_stat_activity WHERE pid = :waiter
    """)
    while True:
        await observer.execute(text("SELECT pg_stat_clear_snapshot()"))
        if await observer.scalar(
            statement,
            {"blocker": blocker, "waiter": waiter, "prefix": f"select {table}.%"},
        ):
            return
        if request.done():
            pytest.fail(
                f"request returned before waiting on {table}: {request.result().text}"
            )
        await asyncio.sleep(0.02)


@pytest.mark.parametrize("first", ["reassign", "accept"])
async def test_reassign_and_accept_serialize_on_same_ticket(
    first: str,
    api_client: AsyncClient,
    async_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    admin = await auth_headers_for(api_client, "admin")
    inspector = await auth_headers_for(api_client, "inspector1")
    technician = await auth_headers_for(api_client, "tech1")
    created = await _create_manual_ticket(api_client, inspector)
    ticket_id = int(created["id"])
    old = await _dispatch_to_tech1(api_client, admin, ticket_id)
    old_id = int(old["id"])
    old_tech = int(old["technician_account_id"])
    admin_id = int(old["dispatched_by_account_id"])
    candidates = await api_client.get(
        f"/api/v1/tickets/{ticket_id}/dispatch-candidates", headers=admin
    )
    assert candidates.status_code == 200, candidates.text
    target = next(
        c for c in candidates.json()["candidates"] if c["username"] == "tech2"
    )
    assert target["account_id"] != old_tech
    payload = {
        "technician_account_id": target["account_id"],
        "scope_authorization_id": target["scope_authorization_id"],
        "reason": "同一派工改派与接单并发",
    }
    paths = {
        "accept": f"/api/v1/dispatches/{old_id}/accept",
        "reassign": f"/api/v1/tickets/{ticket_id}/reassign",
    }
    headers = {
        "accept": {**technician, "Idempotency-Key": new_idem_key("accept-race")},
        "reassign": await ticket_operation_headers(
            api_client, admin, ticket_id, "reassign"
        ),
    }
    second = "accept" if first == "reassign" else "reassign"
    pids: dict[str, asyncio.Future[int]] = {}

    def capture_pid(kind: str, service: Callable[..., Awaitable[Any]]) -> None:
        pids[kind] = asyncio.get_running_loop().create_future()

        async def observed(tx: AsyncSession, **kwargs: Any) -> Any:
            pids[kind].set_result(
                (await tx.execute(text("SELECT pg_backend_pid()"))).scalar_one()
            )
            return await service(tx, **kwargs)

        monkeypatch.setattr(dispatches, service.__name__, observed)

    capture_pid("reassign", reassign_ticket)
    capture_pid("accept", accept_dispatch)

    async def post(kind: str) -> Response:
        return await api_client.post(
            paths[kind],
            headers=headers[kind],
            json=payload if kind == "reassign" else None,
        )

    async with (
        asyncio.timeout(20),
        asyncio.TaskGroup() as group,
        AsyncSession(async_engine) as gate,
        AsyncSession(async_engine) as observer,
    ):
        before_notice = await gate.scalar(
            select(func.coalesce(func.max(NotificationTask.id), 0))
        )
        before_audit = await gate.scalar(
            select(func.coalesce(func.max(AuditLog.id), 0))
        )
        repair_deadline = await gate.scalar(
            select(FaultTicket.repair_deadline_at).where(FaultTicket.id == ticket_id)
        )
        assert (
            before_notice is not None
            and before_audit is not None
            and repair_deadline is not None
        )
        assert (
            await gate.scalar(
                select(DispatchRecord.id)
                .where(DispatchRecord.id == old_id)
                .with_for_update()
            )
            == old_id
        )
        gate_pid = (await gate.execute(text("SELECT pg_backend_pid()"))).scalar_one()
        # The first request holds the ticket while it waits for the original dispatch.
        winner = group.create_task(post(first))
        winner_pid = await pids[first]
        await _wait_for_row_lock(
            observer, winner_pid, gate_pid, "dispatch_records", winner
        )
        loser = group.create_task(post(second))
        loser_pid = await pids[second]
        assert len({gate_pid, winner_pid, loser_pid}) == 3
        await _wait_for_row_lock(
            observer, loser_pid, winner_pid, "fault_tickets", loser
        )
        await gate.rollback()

    success, failure = winner.result(), loser.result()
    assert success.status_code == 200, success.text
    assert failure.status_code == 422, failure.text
    accepted = first == "accept"
    ticket_status = "IN_REPAIR" if accepted else "DISPATCHED"
    result = success.json()
    assert result["ticket_id"] == ticket_id and result["ticket_status"] == ticket_status
    assert result["status"] == ("ACCEPTED" if accepted else "PENDING_ACCEPT")
    assert result["technician_account_id"] == (
        old_tech if accepted else target["account_id"]
    )
    error = failure.json()["error"]
    assert error["code"] == "INVALID_STATE_TRANSITION"
    assert error["details"]["entity"] == (
        "fault_tickets" if accepted else "dispatch_records"
    )
    assert error["details"]["from_status"] == ("IN_REPAIR" if accepted else "CANCELLED")
    assert error["details"]["to_status"] == ("DISPATCHED" if accepted else "ACCEPTED")

    async with AsyncSession(async_engine) as check:
        ticket = await check.get(FaultTicket, ticket_id)
        assert ticket is not None and ticket.status == ticket_status
        assert ticket.repair_deadline_at == repair_deadline
        rows = (
            await check.scalars(
                select(DispatchRecord)
                .where(DispatchRecord.ticket_id == ticket_id)
                .order_by(DispatchRecord.id)
            )
        ).all()
        original = rows[0]
        assert (original.id, original.technician_account_id) == (old_id, old_tech)
        assert original.status == ("ACCEPTED" if accepted else "CANCELLED")
        assert (original.accepted_at is not None) == accepted
        assert (original.cancelled_at is None) == accepted
        expected_notices: list[tuple[str, int, int | None]]
        if accepted:
            assert [r.id for r in rows] == [old_id] and result["id"] == old_id
            expected_notices = [
                ("DISPATCH_ACCEPTED", admin_id, None),
                ("DISPATCH_ACCEPTED", ticket.reporter_account_id, None),
            ]
        else:
            assert len(rows) == 2
            new = rows[1]
            assert new.id == result["id"] and new.status == "PENDING_ACCEPT"
            assert new.accepted_at is None and new.dispatch_mode == "REASSIGN"
            assert new.technician_account_id == target["account_id"]
            assert new.scope_authorization_id == target["scope_authorization_id"]
            assert new.candidate_snapshot_json is not None
            assert new.candidate_snapshot_json["previous_dispatch_id"] == old_id
            expected_notices = [
                ("DISPATCH_TIMEOUT_REASSIGNED", old_tech, old_id),
                ("TICKET_DISPATCHED", new.technician_account_id, new.id),
            ]
        notices = (
            await check.scalars(
                select(NotificationTask).where(
                    NotificationTask.id > before_notice,
                    NotificationTask.related_ticket_id == ticket_id,
                )
            )
        ).all()
        assert Counter(
            (n.event_type, n.recipient_account_id, n.related_dispatch_id)
            for n in notices
        ) == Counter(expected_notices)
        for notice in notices:
            notice_payload = notice.payload_json
            assert (
                notice_payload is not None and notice_payload["ticket_id"] == ticket_id
            )
            if accepted:
                assert notice_payload["to_status"] == "IN_REPAIR"
            else:
                assert notice_payload["old_dispatch_id"] == old_id
                assert notice_payload["new_dispatch_id"] == result["id"]
        audits = (
            await check.scalars(
                select(AuditLog).where(
                    AuditLog.id > before_audit, AuditLog.ticket_id == ticket_id
                )
            )
        ).all()
        assert len(audits) == 2
        key = headers[first]["Idempotency-Key"]
        (audit,) = (row for row in audits if row.idempotency_key == key)
        (extra,) = (row for row in audits if row.idempotency_key is None)
        assert str(audit.request_id) == success.headers["X-Request-Id"]
        assert extra.request_id == audit.request_id and extra.path == paths[first]
        assert (extra.resource_type, extra.resource_id, extra.action) == (
            ("FAULT_TICKET", ticket_id, "DISPATCH_ACCEPTED")
            if accepted
            else ("DISPATCH", old_id, "DISPATCH_CANCELLED")
        )
        assert extra.business_snapshot_json is not None
        assert (
            extra.business_snapshot_json["from_status"],
            extra.business_snapshot_json["to_status"],
        ) == (
            ("DISPATCHED", "IN_REPAIR") if accepted else ("PENDING_ACCEPT", "CANCELLED")
        )
        assert audit.action == (
            "DISPATCH_ACCEPTED" if accepted else "TICKET_REASSIGNED"
        )
        assert (
            audit.path == paths[first]
            and audit.idempotency_key == headers[first]["Idempotency-Key"]
        )
        assert audit.actor_account_id == (old_tech if accepted else admin_id)
        assert audit.resource_type == "DISPATCH" and audit.resource_id == result["id"]
        assert audit.response_status == 200 and audit.response_body_json == result
        snapshot = audit.business_snapshot_json
        assert snapshot is not None
        assert (snapshot["from_status"], snapshot["to_status"]) == (
            ("PENDING_ACCEPT", "ACCEPTED") if accepted else (None, "PENDING_ACCEPT")
        )
        if accepted:
            assert snapshot["dispatch_id"] == old_id
        else:
            assert snapshot["old_dispatch_id"] == old_id
            assert snapshot["old_dispatch_status"] == "CANCELLED"
            assert snapshot["new_dispatch_id"] == result["id"]
        assert (
            await check.scalar(
                select(AuditLog.id).where(
                    AuditLog.idempotency_key == headers[second]["Idempotency-Key"]
                )
            )
            is None
        )

    fence = await api_client.get(
        f"/api/v1/tickets/{ticket_id}/operation-fence", headers=admin
    )
    assert fence.status_code == 200, fence.text
    base_generation = int(headers["reassign"]["X-Operation-Generation"])
    assert fence.json()["generation"] == str(base_generation + int(not accepted))
