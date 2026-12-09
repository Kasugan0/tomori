"""Operations writes must revalidate an actor revoked after authentication."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from integration.conftest import (
    auth_headers_for,
    new_idem_key,
    ticket_operation_headers,
)
from integration.test_api_state_machine import _create_manual_ticket, _dispatch_to_tech1
from integration.test_fullfix_backend_operations import _task
from integration.test_residual_backend_acceptance_role import (
    _prepare_pending_acceptance_ticket,
)
from integration.test_task184_actor_guard_concurrency import _wait_for_advisory_waiter
from tomori.api import deps, operation_fence
from tomori.api.v1 import operations
from tomori.models.acceptance_record import AcceptanceRecord
from tomori.models.audit_log import AuditLog
from tomori.models.fault_ticket import FaultTicket
from tomori.models.notification_task import NotificationTask
from tomori.models.rework_order import ReworkOrder
from tomori.services.auth import get_account_role_code
from tomori.services.authorization import guard_actor_write
from tomori.services.sla import run_sla_scan


async def _snapshot(engine: AsyncEngine) -> tuple[tuple[Any, ...], ...]:
    async with AsyncSession(engine) as session:
        tickets = (
            await session.execute(
                select(
                    FaultTicket.id,
                    FaultTicket.status,
                    FaultTicket.is_sla_overdue,
                    FaultTicket.overdue_stage,
                    FaultTicket.updated_at,
                ).order_by(FaultTicket.id)
            )
        ).all()
        notifications = (
            await session.execute(
                select(
                    NotificationTask.id,
                    NotificationTask.status,
                    NotificationTask.attempt_count,
                    NotificationTask.next_retry_at,
                    NotificationTask.is_read,
                    NotificationTask.read_at,
                    NotificationTask.acknowledged_at,
                ).order_by(NotificationTask.id)
            )
        ).all()
        counts: list[int] = []
        for model in (AcceptanceRecord, ReworkOrder, AuditLog):
            counts.append(
                int(await session.scalar(select(func.count()).select_from(model)) or 0)
            )
    return (tuple(tickets), tuple(notifications), tuple(counts))


@pytest.mark.parametrize(
    "operation", ["acceptance", "review", "read", "retry", "acknowledge", "sla"]
)
async def test_operations_reject_revoked_actor_before_writing(
    operation: str,
    api_client: AsyncClient,
    async_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    admin = await auth_headers_for(api_client, "admin")
    inspector = await auth_headers_for(api_client, "inspector1")
    tech = await auth_headers_for(api_client, "tech1")
    actor = inspector if operation == "acceptance" else admin
    payload: dict[str, str] | None = None
    if operation == "acceptance":
        data = await _prepare_pending_acceptance_ticket(
            api_client,
            creator_headers=inspector,
            admin_headers=admin,
            tech_headers=tech,
            point_code="SL-ZZ-JS-0001",
            tech_username="tech1",
        )
        path = f"/api/v1/tickets/{data['ticket_id']}/acceptance"
        headers = await ticket_operation_headers(
            api_client, actor, int(data["ticket_id"]), "acceptance"
        )
        payload = {"decision": "APPROVED", "comment": "合格"}
    elif operation == "review":
        ticket = await _create_manual_ticket(api_client, inspector)
        dispatch = await _dispatch_to_tech1(api_client, admin, int(ticket["id"]))
        dispatch_id = int(dispatch["id"])
        accepted = await api_client.post(
            f"/api/v1/dispatches/{dispatch_id}/accept",
            headers={**tech, "Idempotency-Key": new_idem_key("guard-accept")},
        )
        assert accepted.status_code == 200, accepted.text
        escalated = await api_client.post(
            f"/api/v1/dispatches/{dispatch_id}/escalate",
            headers=tech,
            json={"escalate_reason": "需要管理员裁决"},
        )
        assert escalated.status_code == 200, escalated.text
        path = f"/api/v1/tickets/{ticket['id']}/review-resolve"
        headers = await ticket_operation_headers(
            api_client, actor, int(ticket["id"]), "review_resolve"
        )
        payload = {"resolution": "APPROVE_REASSIGN", "reason": "同意改派"}
    elif operation in {"read", "retry", "acknowledge"}:
        task_id = await _task(async_engine, dead_letter=operation != "read")
        path = f"/api/v1/notifications/{task_id}/{operation}"
    else:
        ticket = await _create_manual_ticket(api_client, inspector)
        async with AsyncSession(async_engine) as session, session.begin():
            await session.execute(
                update(FaultTicket)
                .where(FaultTicket.id == int(ticket["id"]))
                .values(
                    response_deadline_at=datetime.now(UTC) - timedelta(hours=2),
                    repair_deadline_at=datetime.now(UTC) - timedelta(hours=1),
                )
            )
        path = "/api/v1/sla/scan"

    if operation not in {"acceptance", "review"}:
        headers = {**actor, "Idempotency-Key": new_idem_key("operations-guard")}

    entered, resume = asyncio.Event(), asyncio.Event()
    events: list[str] = []
    original = get_account_role_code
    original_guard = guard_actor_write
    original_scalar = AsyncSession.scalar
    original_scan = run_sla_scan
    request_task: asyncio.Task[Response] | None = None

    async def pause_after_role(session: AsyncSession, account_id: int) -> str | None:
        role = await original(session, account_id)
        if asyncio.current_task() is request_task:
            entered.set()
            await asyncio.wait_for(resume.wait(), 15)
        return role

    async def tracked_guard(*args: Any, **kwargs: Any) -> Any:
        if asyncio.current_task() is request_task:
            events.append("actor")
        return await original_guard(*args, **kwargs)

    async def tracked_scalar(
        session: AsyncSession, statement: Any, *args: Any, **kwargs: Any
    ) -> Any:
        if asyncio.current_task() is request_task and any(
            col.get("entity") in {FaultTicket, NotificationTask}
            for col in getattr(statement, "column_descriptions", ())
        ):
            events.append("business")
        return await original_scalar(session, statement, *args, **kwargs)

    async def tracked_scan(*args: Any, **kwargs: Any) -> dict[str, int]:
        if asyncio.current_task() is request_task:
            events.append("business")
        return await original_scan(*args, **kwargs)

    monkeypatch.setattr(deps, "get_account_role_code", pause_after_role)
    guard_module = (
        operation_fence if operation in {"acceptance", "review"} else operations
    )
    monkeypatch.setattr(guard_module, "guard_actor_write", tracked_guard)
    monkeypatch.setattr(AsyncSession, "scalar", tracked_scalar)
    monkeypatch.setattr(operations, "run_sla_scan", tracked_scan)
    request_task = asyncio.create_task(
        api_client.post(path, headers=headers, json=payload)
    )
    try:
        await asyncio.wait_for(entered.wait(), 15)
        assert events == []
        logout = await api_client.post("/api/v1/auth/logout", headers=actor)
        assert logout.status_code == 200, logout.text
        before = await _snapshot(async_engine)
        resume.set()
        response = await asyncio.wait_for(request_task, 15)
    finally:
        resume.set()
        if not request_task.done():
            request_task.cancel()
        await asyncio.gather(request_task, return_exceptions=True)

    assert response.status_code == 401, response.text
    assert response.json()["error"]["code"] == "TOKEN_INVALID"
    assert events == ["actor"]
    assert await _snapshot(async_engine) == before


@pytest.mark.parametrize("operation", ["acceptance", "read"])
@pytest.mark.parametrize("first", ["write", "logout"])
async def test_operations_serialize_with_logout(
    operation: str,
    first: str,
    api_client: AsyncClient,
    async_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    admin = await auth_headers_for(api_client, "admin")
    inspector = await auth_headers_for(api_client, "inspector1")
    actor = inspector if operation == "acceptance" else admin
    payload: dict[str, str] | None = None
    if operation == "acceptance":
        tech = await auth_headers_for(api_client, "tech1")
        data = await _prepare_pending_acceptance_ticket(
            api_client,
            creator_headers=inspector,
            admin_headers=admin,
            tech_headers=tech,
            point_code="SL-ZZ-JS-0001",
            tech_username="tech1",
        )
        path = f"/api/v1/tickets/{data['ticket_id']}/acceptance"
        headers = await ticket_operation_headers(
            api_client, actor, int(data["ticket_id"]), "acceptance"
        )
        payload = {"decision": "APPROVED", "comment": "合格"}
    else:
        task_id = await _task(async_engine)
        path = f"/api/v1/notifications/{task_id}/read"
        headers = {**actor, "Idempotency-Key": new_idem_key("operations-order")}

    entered, release, captured = asyncio.Event(), asyncio.Event(), asyncio.Event()
    requests: list[asyncio.Task[Response]] = []
    pids: dict[asyncio.Task[Response], int] = {}
    original_execute = AsyncSession.execute
    original_commit = AsyncSession.commit

    async def execute(
        session: AsyncSession, statement: Any, *args: Any, **kwargs: Any
    ) -> Any:
        current = asyncio.current_task()
        parameters = args[0] if args else kwargs.get("params")
        if (
            current in requests
            and current not in pids
            and isinstance(parameters, dict)
            and str(parameters.get("lock_name", "")).startswith("tomori:actor-auth:")
            and "pg_advisory_xact_lock" in str(statement)
        ):
            assert current is not None
            result = await original_execute(session, text("SELECT pg_backend_pid()"))
            pids[current] = result.scalar_one()
            if len(pids) == 2:
                captured.set()
        return await original_execute(session, statement, *args, **kwargs)

    async def commit(session: AsyncSession) -> None:
        if asyncio.current_task() is requests[0]:
            entered.set()
            await asyncio.wait_for(release.wait(), 15)
        await original_commit(session)

    async def request(kind: str) -> Response:
        if kind == "logout":
            return await api_client.post("/api/v1/auth/logout", headers=actor)
        return await api_client.post(path, headers=headers, json=payload)

    monkeypatch.setattr(AsyncSession, "execute", execute)
    monkeypatch.setattr(AsyncSession, "commit", commit)
    second = "logout" if first == "write" else "write"
    requests.append(asyncio.create_task(request(first)))
    try:
        await asyncio.wait_for(entered.wait(), 15)
        requests.append(asyncio.create_task(request(second)))
        await asyncio.wait_for(captured.wait(), 15)
        await _wait_for_advisory_waiter(
            async_engine, pids[requests[0]], pids[requests[1]]
        )
        release.set()
        responses = await asyncio.wait_for(asyncio.gather(*requests), 15)
    finally:
        release.set()
        for pending in requests:
            if not pending.done():
                pending.cancel()
        await asyncio.gather(*requests, return_exceptions=True)

    assert responses[0].status_code == 200, responses[0].text
    assert responses[1].status_code == (200 if second == "logout" else 401), responses[
        1
    ].text
    if second == "write":
        assert responses[1].json()["error"]["code"] == "TOKEN_INVALID"
    async with AsyncSession(async_engine) as session:
        if operation == "acceptance":
            count = await session.scalar(
                select(func.count())
                .select_from(AcceptanceRecord)
                .where(AcceptanceRecord.ticket_id == data["ticket_id"])
            )
            assert count == int(first == "write")
        else:
            stored = await session.get(NotificationTask, task_id)
            assert stored is not None
            assert stored.is_read == (first == "write")
