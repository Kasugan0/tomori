import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from integration.conftest import (
    auth_headers_for,
    make_static_image,
    new_idem_key,
    ticket_operation_headers,
)
from integration.test_api_state_machine import (
    SAFETY_OK,
    _accept_and_complete,
    _create_manual_ticket,
    _dispatch_to_tech1,
)
from tomori.models.account import Account
from tomori.models.audit_log import AuditLog
from tomori.models.dispatch_record import DispatchRecord
from tomori.models.fault_ticket import FaultTicket
from tomori.models.material_usage import MaterialUsage
from tomori.models.notification_task import NotificationTask
from tomori.models.repair_process import RepairProcess
from tomori.models.rework_order import ReworkOrder
from tomori.models.scope_authorization import ScopeAuthorization
from tomori.schemas.dispatch import CompleteRepairIn
from tomori.services.dispatching import service as dispatch_service
from tomori.services.sla import run_sla_scan
from tomori.workers.notifier import process_due_notifications_once


async def test_other_technician_cannot_operate_assigned_dispatch(
    api_client: AsyncClient, async_engine: AsyncEngine
) -> None:
    admin = await auth_headers_for(api_client, "admin")
    inspector = await auth_headers_for(api_client, "inspector1")
    owner = await auth_headers_for(api_client, "tech1")
    other = await auth_headers_for(api_client, "tech2")
    ticket = await _create_manual_ticket(api_client, inspector)
    ticket_id = int(ticket["id"])
    dispatch = await _dispatch_to_tech1(api_client, admin, ticket_id)
    dispatch_id = int(dispatch["id"])
    async with AsyncSession(async_engine) as session:
        before = await session.scalar(select(func.coalesce(func.max(AuditLog.id), 0)))
        assert before is not None
    for action, payload in (
        ("accept", None),
        ("reject", {"reject_reason": "无法处理"}),
    ):
        response = await api_client.post(
            f"/api/v1/dispatches/{dispatch_id}/{action}",
            json=payload,
            headers={**other, "Idempotency-Key": new_idem_key("cov-wrong-tech")},
        )
        assert response.status_code == 403, response.text
        assert response.json()["error"]["code"] == "FORBIDDEN_ROLE"
    accept_key = new_idem_key("cov-owner-accept")
    accepted = await api_client.post(
        f"/api/v1/dispatches/{dispatch_id}/accept",
        headers={**owner, "Idempotency-Key": accept_key},
    )
    assert accepted.status_code == 200, accepted.text
    denied = await api_client.post(
        f"/api/v1/dispatches/{dispatch_id}/escalate",
        json={"escalate_reason": "超出职责"},
        headers=other,
    )
    assert (
        denied.status_code == 403 and denied.json()["error"]["code"] == "FORBIDDEN_ROLE"
    )
    async with AsyncSession(async_engine) as session:
        saved_ticket = await session.get(FaultTicket, ticket_id)
        saved_dispatch = await session.get(DispatchRecord, dispatch_id)
        assert saved_ticket is not None and saved_ticket.status == "IN_REPAIR"
        assert saved_dispatch is not None and saved_dispatch.status == "ACCEPTED"
        rows = (
            await session.scalars(
                select(AuditLog).where(
                    AuditLog.ticket_id == ticket_id, AuditLog.id > before
                )
            )
        ).all()
        assert len(rows) == 2
        assert all(
            str(row.request_id) == accepted.headers["X-Request-Id"] for row in rows
        )
        assert {
            (row.resource_type, row.resource_id, row.action, row.idempotency_key)
            for row in rows
        } == {
            ("DISPATCH", dispatch_id, "DISPATCH_ACCEPTED", accept_key),
            ("FAULT_TICKET", ticket_id, "DISPATCH_ACCEPTED", None),
        }


async def test_dispatch_accept_rechecks_revoked_scope_and_allows_retry(
    api_client: AsyncClient, async_engine: AsyncEngine
) -> None:
    admin = await auth_headers_for(api_client, "admin")
    inspector = await auth_headers_for(api_client, "inspector1")
    technician = await auth_headers_for(api_client, "tech1")
    ticket = await _create_manual_ticket(api_client, inspector)
    ticket_id = int(ticket["id"])
    dispatch = await _dispatch_to_tech1(api_client, admin, ticket_id)
    dispatch_id = int(dispatch["id"])
    async with AsyncSession(async_engine) as session, session.begin():
        scope = await session.get(
            ScopeAuthorization, int(dispatch["scope_authorization_id"])
        )
        assert scope is not None
        scope.is_active = False
    key = new_idem_key("cov-revoked")
    headers = {**technician, "Idempotency-Key": key}
    denied = await api_client.post(
        f"/api/v1/dispatches/{dispatch_id}/accept", headers=headers
    )
    assert (
        denied.status_code == 403
        and denied.json()["error"]["code"] == "FORBIDDEN_REGION_SCOPE"
    )
    async with AsyncSession(async_engine) as session, session.begin():
        current_ticket = await session.get(FaultTicket, ticket_id)
        current_dispatch = await session.get(DispatchRecord, dispatch_id)
        assert current_ticket is not None and current_ticket.status == "DISPATCHED"
        assert (
            current_dispatch is not None and current_dispatch.status == "PENDING_ACCEPT"
        )
        assert (
            await session.scalar(
                select(AuditLog).where(AuditLog.idempotency_key == key)
            )
            is None
        )
        scope = await session.get(
            ScopeAuthorization, int(dispatch["scope_authorization_id"])
        )
        assert scope is not None
        scope.is_active = True
    accepted = await api_client.post(
        f"/api/v1/dispatches/{dispatch_id}/accept", headers=headers
    )
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["status"] == "ACCEPTED"


@pytest.mark.parametrize("resolution", ["SPECIAL_CLOSE", "TERMINATE_CANCEL"])
async def test_manual_review_resolves_active_rework_and_checks_evidence_ownership(
    api_client: AsyncClient, async_engine: AsyncEngine, resolution: str
) -> None:
    admin = await auth_headers_for(api_client, "admin")
    inspector = await auth_headers_for(api_client, "inspector1")
    technician = await auth_headers_for(api_client, "tech1")
    ticket = await _create_manual_ticket(api_client, inspector)
    ticket_id = int(ticket["id"])
    rework_id = 0
    for cycle in range(3):
        dispatch = await _dispatch_to_tech1(api_client, admin, ticket_id)
        await _accept_and_complete(api_client, technician, int(dispatch["id"]))
        rejected = await api_client.post(
            f"/api/v1/tickets/{ticket_id}/acceptance",
            json={"decision": "REJECTED", "comment": f"第{cycle + 1}次验收仍不合格"},
            headers=await ticket_operation_headers(
                api_client, inspector, ticket_id, "acceptance"
            ),
        )
        assert rejected.status_code == 200, rejected.text
        rework_id = int(rejected.json()["rework_order"]["id"])
    assert rejected.json()["ticket"]["status"] == "MANUAL_REVIEW"
    assert rejected.json()["rework_order"]["status"] == "IN_MANUAL_REVIEW"
    payload: dict[str, Any] = {
        "resolution": resolution,
        "reason": "现场复核后执行人工裁决处理",
    }
    headers = await ticket_operation_headers(
        api_client, admin, ticket_id, "review_resolve"
    )
    key = headers["Idempotency-Key"]
    if resolution == "SPECIAL_CLOSE":
        other_ticket = await _create_manual_ticket(
            api_client, inspector, fault_type="OCCLUDED"
        )

        async def upload(to_ticket_id: int, headers: dict[str, str]) -> int:
            response = await api_client.post(
                f"/api/v1/tickets/{to_ticket_id}/evidences",
                data={"evidence_type": "INSPECTION_PHOTO"},
                files={
                    "files": ("evidence.jpg", make_static_image("JPEG"), "image/jpeg")
                },
                headers=headers,
            )
            assert response.status_code == 201, response.text
            return int(response.json()[0]["id"])

        denied_upload = await api_client.post(
            f"/api/v1/tickets/{ticket_id}/evidences",
            data={"evidence_type": "INSPECTION_PHOTO"},
            files={"files": ("evidence.jpg", make_static_image("JPEG"), "image/jpeg")},
            headers=inspector,
        )
        assert denied_upload.status_code == 403
        assert denied_upload.json()["error"]["code"] == "FORBIDDEN_ROLE"
        assert denied_upload.json()["error"]["details"] == {
            "evidence_type": "INSPECTION_PHOTO",
            "status": "MANUAL_REVIEW",
        }
        foreign_evidence = await upload(int(other_ticket["id"]), inspector)
        payload.update(
            {
                "urged_at": datetime.now(UTC).isoformat(),
                "urged_unit": "市政维修单位",
                "urge_evidence_ids": [foreign_evidence],
            }
        )
        denied = await api_client.post(
            f"/api/v1/tickets/{ticket_id}/review-resolve",
            json=payload,
            headers=headers,
        )
        assert (
            denied.status_code == 422
            and denied.json()["error"]["code"] == "VALIDATION_ERROR"
        )
        async with AsyncSession(async_engine) as session:
            current = await session.get(ReworkOrder, rework_id)
            assert current is not None and current.status == "IN_MANUAL_REVIEW"
            assert (
                await session.scalar(
                    select(AuditLog).where(AuditLog.idempotency_key == key)
                )
                is None
            )
        payload["urge_evidence_ids"] = [await upload(ticket_id, admin)]
    resolved = await api_client.post(
        f"/api/v1/tickets/{ticket_id}/review-resolve",
        json=payload,
        headers=headers,
    )
    assert resolved.status_code == 200, resolved.text
    assert resolved.json()["status"] == (
        "CLOSED" if resolution == "SPECIAL_CLOSE" else "CANCELLED"
    )
    async with AsyncSession(async_engine) as session:
        current = await session.get(ReworkOrder, rework_id)
        assert current is not None
        assert current.status == (
            "CLOSED_BY_REVIEW" if resolution == "SPECIAL_CLOSE" else "CANCELLED"
        )


async def test_completion_failure_after_material_flush_rolls_back(
    api_client: AsyncClient, async_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    admin = await auth_headers_for(api_client, "admin")
    inspector = await auth_headers_for(api_client, "inspector1")
    technician = await auth_headers_for(api_client, "tech1")
    ticket = await _create_manual_ticket(api_client, inspector)
    ticket_id = int(ticket["id"])
    dispatch = await _dispatch_to_tech1(api_client, admin, ticket_id)
    dispatch_id = int(dispatch["id"])
    accepted = await api_client.post(
        f"/api/v1/dispatches/{dispatch_id}/accept",
        headers={**technician, "Idempotency-Key": new_idem_key("cov-start")},
    )
    assert accepted.status_code == 200, accepted.text
    async with AsyncSession(async_engine) as session:
        audit_count = await session.scalar(
            select(func.count())
            .select_from(AuditLog)
            .where(AuditLog.ticket_id == ticket_id)
        )
        notification_count = await session.scalar(
            select(func.count())
            .select_from(NotificationTask)
            .where(NotificationTask.related_ticket_id == ticket_id)
        )
    now = datetime.now(UTC)
    payload = CompleteRepairIn.model_validate(
        {
            **SAFETY_OK,
            "arrived_at": now,
            "repair_summary": "完成更换",
            "materials": [
                {
                    "material_code": "TEST-COV",
                    "material_name": "驱动器",
                    "quantity": 1,
                    "unit": "PCS",
                }
            ],
        }
    )

    async def fail_transition(*args: object, **kwargs: object) -> None:
        raise RuntimeError("injected after material flush")

    monkeypatch.setattr(dispatch_service, "transition_ticket", fail_transition)
    key = new_idem_key("cov-fail-complete")
    with pytest.raises(RuntimeError, match="injected after material flush"):
        await api_client.post(
            f"/api/v1/dispatches/{dispatch_id}/complete",
            json=payload.model_dump(mode="json"),
            headers={**technician, "Idempotency-Key": key},
        )
    async with AsyncSession(async_engine) as session:
        stored = await session.get(FaultTicket, ticket_id)
        stored_dispatch = await session.get(DispatchRecord, dispatch_id)
        assert (
            await session.scalar(
                select(AuditLog).where(AuditLog.idempotency_key == key)
            )
            is None
        )
        assert stored is not None and stored.status == "IN_REPAIR"
        assert stored_dispatch is not None and stored_dispatch.status == "ACCEPTED"
        assert (
            await session.scalar(
                select(func.count())
                .select_from(RepairProcess)
                .where(RepairProcess.ticket_id == ticket_id)
            )
            == 0
        )
        assert (
            await session.scalar(
                select(func.count())
                .select_from(MaterialUsage)
                .where(MaterialUsage.ticket_id == ticket_id)
            )
            == 0
        )
        assert (
            await session.scalar(
                select(func.count())
                .select_from(AuditLog)
                .where(AuditLog.ticket_id == ticket_id)
            )
            == audit_count
        )
        assert (
            await session.scalar(
                select(func.count())
                .select_from(NotificationTask)
                .where(NotificationTask.related_ticket_id == ticket_id)
            )
            == notification_count
        )


async def test_sla_rechecks_deadline_after_candidate_lookup(
    api_client: AsyncClient, async_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    admin = await auth_headers_for(api_client, "admin")
    inspector = await auth_headers_for(api_client, "inspector1")
    ticket = await _create_manual_ticket(api_client, inspector)
    ticket_id = int(ticket["id"])
    dispatch = await _dispatch_to_tech1(api_client, admin, ticket_id)
    dispatch_id = int(dispatch["id"])
    now = datetime.now(UTC)
    async with AsyncSession(async_engine) as session, session.begin():
        await session.execute(
            update(DispatchRecord)
            .where(DispatchRecord.id == dispatch_id)
            .values(accept_deadline_at=now - timedelta(seconds=1))
        )
    async with AsyncSession(async_engine) as scan_session:
        original = scan_session.scalars
        intercepted = False

        async def intercept(statement: Any, *args: Any, **kwargs: Any) -> Any:
            nonlocal intercepted
            result = await original(statement, *args, **kwargs)
            sql = str(statement)
            if (
                not intercepted
                and "SELECT dispatch_records.id" in sql
                and "accept_deadline_at" in sql
            ):
                intercepted = True
                async with AsyncSession(async_engine) as competing, competing.begin():
                    await competing.execute(
                        update(DispatchRecord)
                        .where(DispatchRecord.id == dispatch_id)
                        .values(accept_deadline_at=now + timedelta(hours=1))
                    )
            return result

        monkeypatch.setattr(scan_session, "scalars", intercept)
        async with scan_session.begin():
            result = await run_sla_scan(scan_session, now=now)
        assert intercepted
        assert result["timeout_reassigned"] == 0
    async with AsyncSession(async_engine) as session:
        stored = await session.get(DispatchRecord, dispatch_id)
        stored_ticket = await session.get(FaultTicket, ticket_id)
        assert stored is not None and stored.status == "PENDING_ACCEPT"
        assert stored_ticket is not None and stored_ticket.status == "DISPATCHED"


async def test_sla_rechecks_after_http_accept_holds_row_lock(
    api_client: AsyncClient, async_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tomori.services.state_machine import transition_dispatch

    admin = await auth_headers_for(api_client, "admin")
    inspector = await auth_headers_for(api_client, "inspector1")
    technician = await auth_headers_for(api_client, "tech1")
    ticket = await _create_manual_ticket(api_client, inspector)
    ticket_id = int(ticket["id"])
    dispatch = await _dispatch_to_tech1(api_client, admin, ticket_id)
    dispatch_id = int(dispatch["id"])
    retry_ticket = await _create_manual_ticket(
        api_client, inspector, fault_type="OTHER"
    )
    retry_ticket_id = int(retry_ticket["id"])
    retry_dispatch = await _dispatch_to_tech1(
        api_client, admin, retry_ticket_id, username="tech2"
    )
    retry_dispatch_id = int(retry_dispatch["id"])
    locked = asyncio.Event()
    release = asyncio.Event()

    async def pause_after_accept(*args: Any, **kwargs: Any) -> Any:
        result = await transition_dispatch(*args, **kwargs)
        if kwargs.get("action") == "DISPATCH_ACCEPTED":
            locked.set()
            await asyncio.wait_for(release.wait(), timeout=20)
        return result

    monkeypatch.setattr(dispatch_service, "transition_dispatch", pause_after_accept)

    async def scan() -> dict[str, int]:
        async with AsyncSession(async_engine) as session, session.begin():
            return await run_sla_scan(
                session, now=datetime.now(UTC) + timedelta(days=3)
            )

    async def assert_effects(
        current_ticket_id: int,
        current_dispatch_id: int,
        ticket_status: str,
        dispatch_status: str,
        timed_out: bool,
    ) -> None:
        async with AsyncSession(async_engine) as session:
            stored_dispatch = await session.get(DispatchRecord, current_dispatch_id)
            stored_ticket = await session.get(FaultTicket, current_ticket_id)
            assert (
                stored_dispatch is not None
                and stored_dispatch.status == dispatch_status
            )
            assert stored_ticket is not None and stored_ticket.status == ticket_status
            rows = (
                await session.scalars(
                    select(AuditLog).where(
                        AuditLog.ticket_id == current_ticket_id,
                        AuditLog.action == "DISPATCH_TIMEOUT_REASSIGNED",
                    )
                )
            ).all()
            if timed_out:
                assert len(rows) == 2
                assert rows[0].request_id == rows[1].request_id
                assert {
                    (r.resource_type, r.resource_id, r.idempotency_key) for r in rows
                } == {
                    ("DISPATCH", current_dispatch_id, None),
                    ("FAULT_TICKET", current_ticket_id, None),
                }
            else:
                assert not rows

    accept_task = asyncio.create_task(
        api_client.post(
            f"/api/v1/dispatches/{dispatch_id}/accept",
            headers={**technician, "Idempotency-Key": new_idem_key("cov-sla-accept")},
        )
    )
    try:
        await asyncio.wait_for(locked.wait(), timeout=10)
        async with AsyncSession(async_engine) as holder, holder.begin():
            held = await holder.scalar(
                select(FaultTicket)
                .where(FaultTicket.id == retry_ticket_id)
                .with_for_update()
            )
            assert held is not None and held.status == "DISPATCHED"
            first = await asyncio.wait_for(scan(), timeout=10)
            assert first["timeout_reassigned"] == 0
            await assert_effects(
                ticket_id, dispatch_id, "DISPATCHED", "PENDING_ACCEPT", False
            )
            await assert_effects(
                retry_ticket_id,
                retry_dispatch_id,
                "DISPATCHED",
                "PENDING_ACCEPT",
                False,
            )
            release.set()
            response = await asyncio.wait_for(accept_task, timeout=10)
            assert response.status_code == 200, response.text

        second = await asyncio.wait_for(scan(), timeout=10)
        assert second["timeout_reassigned"] == 1
        await assert_effects(ticket_id, dispatch_id, "IN_REPAIR", "ACCEPTED", False)
        await assert_effects(
            retry_ticket_id,
            retry_dispatch_id,
            "PENDING_DISPATCH",
            "TIMEOUT_REASSIGNED",
            True,
        )
    finally:
        release.set()
        if not accept_task.done():
            accept_task.cancel()
        done, pending = await asyncio.wait({accept_task}, timeout=10)
        for task in done:
            if not task.cancelled():
                task.exception()
        if pending:
            raise TimeoutError("accept task did not stop after cancellation")


async def test_repair_sla_skips_locked_manual_review_then_marks_on_rescan(
    api_client: AsyncClient, async_engine: AsyncEngine
) -> None:
    admin = await auth_headers_for(api_client, "admin")
    inspector = await auth_headers_for(api_client, "inspector1")
    technician = await auth_headers_for(api_client, "tech1")
    manual_ticket = await _create_manual_ticket(api_client, inspector)
    manual_id = int(manual_ticket["id"])
    for _ in range(3):
        dispatch = await _dispatch_to_tech1(api_client, admin, manual_id)
        rejected = await api_client.post(
            f"/api/v1/dispatches/{dispatch['id']}/reject",
            json={"reject_reason": "无法继续维修"},
            headers={**technician, "Idempotency-Key": new_idem_key("cov-sla-reject")},
        )
        assert rejected.status_code == 200, rejected.text
    manual_detail = await api_client.get(f"/api/v1/tickets/{manual_id}", headers=admin)
    assert manual_detail.status_code == 200
    assert manual_detail.json()["status"] == "MANUAL_REVIEW"

    other_ticket = await _create_manual_ticket(
        api_client, inspector, fault_type="OTHER"
    )
    other_id = int(other_ticket["id"])
    past = datetime.now(UTC) - timedelta(hours=49)
    async with AsyncSession(async_engine) as session, session.begin():
        await session.execute(
            update(FaultTicket)
            .where(FaultTicket.id.in_([manual_id, other_id]))
            .values(repair_deadline_at=past)
        )

    async def assert_effects(ticket_id: int, marked: bool) -> int:
        async with AsyncSession(async_engine) as observer:
            ticket = await observer.get(FaultTicket, ticket_id)
            assert ticket is not None
            assert ticket.status == (
                "MANUAL_REVIEW" if ticket_id == manual_id else "PENDING_DISPATCH"
            )
            assert ticket.is_sla_overdue is marked
            assert ticket.overdue_stage == ("REPAIR" if marked else None)
            assert (ticket.overdue_marked_at is not None) is marked
            audits = await observer.scalar(
                select(func.count())
                .select_from(AuditLog)
                .where(
                    AuditLog.ticket_id == ticket_id,
                    AuditLog.action == "SLA_TIMEOUT_MARKED",
                )
            )
            notifications = await observer.scalar(
                select(func.count())
                .select_from(NotificationTask)
                .where(
                    NotificationTask.related_ticket_id == ticket_id,
                    NotificationTask.event_type == "REPAIR_SLA_TIMEOUT",
                )
            )
            assert audits == int(marked)
            assert notifications is not None
            assert (notifications > 0) is marked
            return notifications

    async with AsyncSession(async_engine) as holder, holder.begin():
        locked = await holder.scalar(
            select(FaultTicket).where(FaultTicket.id == manual_id).with_for_update()
        )
        assert locked is not None and locked.status == "MANUAL_REVIEW"
        async with AsyncSession(async_engine) as contender:
            with pytest.raises(DBAPIError) as lock_error:
                await contender.scalar(
                    select(FaultTicket)
                    .where(FaultTicket.id == manual_id)
                    .with_for_update(nowait=True)
                )
            assert getattr(lock_error.value.orig, "sqlstate", None) == "55P03"
        first = await asyncio.wait_for(
            api_client.post("/api/v1/sla/scan", headers=admin), timeout=10
        )
        assert first.status_code == 200, first.text
        assert first.json()["marked_overdue"] == 1
        await assert_effects(manual_id, False)
        await assert_effects(other_id, True)

    second = await api_client.post("/api/v1/sla/scan", headers=admin)
    assert second.status_code == 200, second.text
    assert second.json()["marked_overdue"] == 1
    manual_notifications = await assert_effects(manual_id, True)
    other_notifications = await assert_effects(other_id, True)
    third = await api_client.post("/api/v1/sla/scan", headers=admin)
    assert third.status_code == 200, third.text
    assert third.json()["marked_overdue"] == 0
    assert await assert_effects(manual_id, True) == manual_notifications
    assert await assert_effects(other_id, True) == other_notifications
    print(
        "repair_sla_lock_sqlstate=55P03 "
        f"first={first.json()['marked_overdue']} "
        f"second={second.json()['marked_overdue']} "
        f"third={third.json()['marked_overdue']}"
    )


async def test_dispatch_during_claimed_notification_delivery(
    api_client: AsyncClient, async_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    admin = await auth_headers_for(api_client, "admin")
    inspector = await auth_headers_for(api_client, "inspector1")
    first_ticket = await _create_manual_ticket(api_client, inspector)
    first_id = int(first_ticket["id"])
    first_dispatch = await _dispatch_to_tech1(api_client, admin, first_id)
    tech_id = int(first_dispatch["technician_account_id"])
    second_ticket = await _create_manual_ticket(
        api_client, inspector, fault_type="OTHER"
    )
    second_id = int(second_ticket["id"])

    entered = asyncio.Event()
    release = asyncio.Event()
    dispatch_entered = asyncio.Event()
    dispatch_release = asyncio.Event()
    worker_pid: int | None = None
    dispatch_pid: int | None = None
    original_verify = dispatch_service.verify_technician_eligible

    async def pause_dispatch(session: AsyncSession, **kwargs: Any) -> Any:
        nonlocal dispatch_pid
        dispatch_pid = await session.scalar(text("SELECT pg_backend_pid()"))
        dispatch_entered.set()
        await dispatch_release.wait()
        return await original_verify(session, **kwargs)

    monkeypatch.setattr(dispatch_service, "verify_technician_eligible", pause_dispatch)

    async def dispatcher(task: NotificationTask) -> None:
        if (
            task.related_ticket_id == first_id
            and task.event_type == "TICKET_DISPATCHED"
        ):
            entered.set()
            await release.wait()

    async def worker() -> dict[str, int]:
        nonlocal worker_pid
        async with AsyncSession(async_engine) as session, session.begin():
            worker_pid = await session.scalar(text("SELECT pg_backend_pid()"))
            return await process_due_notifications_once(session, dispatcher=dispatcher)

    worker_task = asyncio.create_task(worker())
    dispatch_task: asyncio.Task[dict[str, Any]] | None = None
    try:
        await asyncio.wait_for(entered.wait(), timeout=10)
        assert worker_pid is not None
        async with AsyncSession(async_engine) as observer:
            with pytest.raises(DBAPIError) as notification_lock:
                await observer.scalar(
                    select(NotificationTask)
                    .where(
                        NotificationTask.related_ticket_id == first_id,
                        NotificationTask.event_type == "TICKET_DISPATCHED",
                    )
                    .with_for_update(nowait=True)
                )
            assert getattr(notification_lock.value.orig, "sqlstate", None) == "55P03"
        async with AsyncSession(async_engine) as observer, observer.begin():
            account = await observer.scalar(
                select(Account)
                .where(Account.id == tech_id)
                .with_for_update(nowait=True)
            )
            assert account is not None
        dispatch_task = asyncio.create_task(
            _dispatch_to_tech1(api_client, admin, second_id)
        )
        await asyncio.wait_for(dispatch_entered.wait(), timeout=10)
        assert dispatch_pid is not None and dispatch_pid != worker_pid
        async with AsyncSession(async_engine) as observer:
            with pytest.raises(DBAPIError) as same_ticket_notice_lock:
                await observer.scalar(
                    select(NotificationTask)
                    .where(
                        NotificationTask.related_ticket_id == second_id,
                        NotificationTask.event_type == "TICKET_CONFIRMED",
                    )
                    .with_for_update(nowait=True)
                )
            assert (
                getattr(same_ticket_notice_lock.value.orig, "sqlstate", None) == "55P03"
            )
        async with AsyncSession(async_engine) as observer:
            with pytest.raises(DBAPIError) as ticket_lock:
                await observer.scalar(
                    select(FaultTicket)
                    .where(FaultTicket.id == second_id)
                    .with_for_update(nowait=True)
                )
            assert getattr(ticket_lock.value.orig, "sqlstate", None) == "55P03"
        release.set()
        async with AsyncSession(async_engine) as observer:

            async def observe_worker_wait() -> tuple[str, list[int], str]:
                while True:
                    await observer.execute(text("SELECT pg_stat_clear_snapshot()"))
                    row = (
                        await observer.execute(
                            text(
                                "SELECT wait_event_type, pg_blocking_pids(pid), query "
                                "FROM pg_stat_activity WHERE pid = :pid"
                            ),
                            {"pid": worker_pid},
                        )
                    ).one()
                    if row[0] == "Lock" and dispatch_pid in row[1]:
                        return str(row[0]), list(row[1]), str(row[2])
                    await asyncio.sleep(0.02)

            wait_type, blockers, waiting_sql = await asyncio.wait_for(
                observe_worker_wait(), timeout=5
            )

        async def observe_account_blockers(
            *, no_key_update: bool, expected_blocker: int
        ) -> list[int]:
            probe_ready = asyncio.Event()
            probe_pid: int | None = None

            async def account_probe() -> None:
                nonlocal probe_pid
                async with AsyncSession(async_engine) as session, session.begin():
                    probe_pid = await session.scalar(text("SELECT pg_backend_pid()"))
                    probe_ready.set()
                    await session.scalar(
                        select(Account)
                        .where(Account.id == tech_id)
                        .with_for_update(key_share=no_key_update)
                    )

            probe_task = asyncio.create_task(account_probe())
            try:
                await asyncio.wait_for(probe_ready.wait(), timeout=5)
                assert probe_pid is not None and probe_pid not in {
                    worker_pid,
                    dispatch_pid,
                }
                async with AsyncSession(async_engine) as observer:

                    async def observe_account_wait() -> list[int]:
                        while True:
                            await observer.execute(
                                text("SELECT pg_stat_clear_snapshot()")
                            )
                            pids = await observer.scalar(
                                text("SELECT pg_blocking_pids(:pid)"),
                                {"pid": probe_pid},
                            )
                            if pids and expected_blocker in pids:
                                return list(pids)
                            await asyncio.sleep(0.02)

                    return await asyncio.wait_for(observe_account_wait(), timeout=5)
            finally:
                probe_task.cancel()
                await asyncio.gather(probe_task, return_exceptions=True)

        update_blockers = await observe_account_blockers(
            no_key_update=False, expected_blocker=worker_pid
        )
        no_key_update_blockers = await observe_account_blockers(
            no_key_update=True, expected_blocker=dispatch_pid
        )
        assert worker_pid not in no_key_update_blockers
        async with AsyncSession(async_engine) as observer:
            with pytest.raises(DBAPIError) as account_lock:
                await observer.scalar(
                    select(Account)
                    .where(Account.id == tech_id)
                    .with_for_update(nowait=True)
                )
            assert getattr(account_lock.value.orig, "sqlstate", None) == "55P03"
        async with AsyncSession(async_engine) as observer:
            with pytest.raises(DBAPIError) as capacity_lock:
                await observer.scalar(
                    select(Account)
                    .where(Account.id == tech_id)
                    .with_for_update(nowait=True, key_share=True)
                )
            assert getattr(capacity_lock.value.orig, "sqlstate", None) == "55P03"
        async with AsyncSession(async_engine) as observer, observer.begin():
            account = await observer.scalar(
                select(Account)
                .where(Account.id == tech_id)
                .with_for_update(nowait=True, read=True, key_share=True)
            )
            assert account is not None
        print(
            f"worker_pid={worker_pid} dispatch_pid={dispatch_pid} "
            f"first_ticket={first_id} second_ticket={second_id} "
            f"wait_type={wait_type} blockers={blockers} waiting_sql={waiting_sql} "
            f"account_update_blockers={update_blockers} "
            f"account_no_key_update_blockers={no_key_update_blockers} "
            "account_for_update=55P03 account_no_key_update=55P03 "
            "account_key_share=acquired"
        )
        dispatch_release.set()
        second_dispatch = await asyncio.wait_for(dispatch_task, timeout=10)
        assert second_dispatch["technician_account_id"] == tech_id
        summary = await asyncio.wait_for(asyncio.shield(worker_task), timeout=10)
    finally:
        release.set()
        dispatch_release.set()
        tasks = [worker_task, *([dispatch_task] if dispatch_task else [])]
        for task in tasks:
            if not task.done():
                task.cancel()
        done, pending = await asyncio.wait(tasks, timeout=10)
        for task in done:
            if not task.cancelled():
                task.exception()
        if pending:
            raise TimeoutError("worker tasks did not stop after cancellation")
    assert summary["sent"] > 0
    async with AsyncSession(async_engine) as session:
        notice = await session.scalar(
            select(NotificationTask).where(
                NotificationTask.related_ticket_id == first_id,
                NotificationTask.event_type == "TICKET_DISPATCHED",
            )
        )
        assert notice is not None and notice.status == "SENT"
        assert (
            await session.scalar(
                select(func.count())
                .select_from(NotificationTask)
                .where(
                    NotificationTask.related_ticket_id == first_id,
                    NotificationTask.event_type == "TICKET_DISPATCHED",
                )
            )
            == 1
        )
        new_notice = await session.scalar(
            select(NotificationTask).where(
                NotificationTask.related_ticket_id == second_id,
                NotificationTask.event_type == "TICKET_DISPATCHED",
            )
        )
        assert new_notice is not None and new_notice.recipient_account_id == tech_id


async def test_reassign_respects_technician_capacity_without_partial_changes(
    api_client: AsyncClient, async_engine: AsyncEngine
) -> None:
    admin = await auth_headers_for(api_client, "admin")
    inspector = await auth_headers_for(api_client, "inspector1")
    target = await _create_manual_ticket(api_client, inspector)
    ticket_id = int(target["id"])
    old_dispatch = await _dispatch_to_tech1(
        api_client, admin, ticket_id, username="tech2"
    )
    old_id = int(old_dispatch["id"])
    candidates = await api_client.get(
        f"/api/v1/tickets/{ticket_id}/dispatch-candidates", headers=admin
    )
    assert candidates.status_code == 200
    tech1 = next(c for c in candidates.json()["candidates"] if c["username"] == "tech1")
    tech1_id, scope_id = int(tech1["account_id"]), int(tech1["scope_authorization_id"])
    async with AsyncSession(async_engine) as session, session.begin():
        await session.execute(
            update(Account).where(Account.id == tech1_id).values(max_active_dispatch=1)
        )
    other = await _create_manual_ticket(api_client, inspector, fault_type="OTHER")
    await _dispatch_to_tech1(api_client, admin, int(other["id"]))
    headers = await ticket_operation_headers(api_client, admin, ticket_id, "reassign")
    key = headers["Idempotency-Key"]
    response = await api_client.post(
        f"/api/v1/tickets/{ticket_id}/reassign",
        json={
            "technician_account_id": tech1_id,
            "scope_authorization_id": scope_id,
            "reason": "容量边界验证",
        },
        headers=headers,
    )
    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "TECHNICIAN_OVERLOADED"
    async with AsyncSession(async_engine) as session:
        current = await session.get(DispatchRecord, old_id)
        ticket = await session.get(FaultTicket, ticket_id)
        assert current is not None and current.status == "PENDING_ACCEPT"
        assert ticket is not None and ticket.status == "DISPATCHED"
        assert (
            await session.scalar(
                select(func.count())
                .select_from(DispatchRecord)
                .where(DispatchRecord.ticket_id == ticket_id)
            )
            == 1
        )
        assert (
            await session.scalar(
                select(AuditLog.id).where(AuditLog.idempotency_key == key)
            )
            is None
        )


async def test_response_sla_is_strictly_after_deadline(
    api_client: AsyncClient, async_engine: AsyncEngine
) -> None:
    inspector = await auth_headers_for(api_client, "inspector1")
    ticket = await _create_manual_ticket(api_client, inspector)
    ticket_id = int(ticket["id"])
    deadline = datetime.now(UTC)
    async with AsyncSession(async_engine) as session, session.begin():
        await session.execute(
            update(FaultTicket)
            .where(FaultTicket.id == ticket_id)
            .values(response_deadline_at=deadline)
        )

    async with AsyncSession(async_engine) as session, session.begin():
        result = await run_sla_scan(session, now=deadline)
        assert result["marked_overdue"] == 0
    async with AsyncSession(async_engine) as session, session.begin():
        result = await run_sla_scan(session, now=deadline + timedelta(microseconds=1))
        assert result["marked_overdue"] == 1
    async with AsyncSession(async_engine) as session:
        stored = await session.get(FaultTicket, ticket_id)
        assert (
            stored is not None
            and stored.is_sla_overdue
            and stored.overdue_stage == "RESPONSE"
        )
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
        assert len(audits) == 1
