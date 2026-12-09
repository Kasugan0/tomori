"""Dispatch authorization and acceptance deadlines after a real scope lock wait."""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal

import pytest
from httpx import AsyncClient, Request, Response
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from integration.conftest import (
    auth_headers_for,
    new_idem_key,
    ticket_operation_headers,
)
from integration.test_api_state_machine import _create_manual_ticket, _dispatch_to_tech1
from integration.test_task238_scope_api_concurrency import _account, _wait_on_scope
from tomori.models.audit_log import AuditLog
from tomori.models.dispatch_record import DispatchRecord
from tomori.models.fault_ticket import FaultTicket
from tomori.models.maintenance_region import MaintenanceRegion
from tomori.models.scope_authorization import ScopeAuthorization
from tomori.services.scope_locks import ScopeKey, acquire_scope_locks

_Action = Literal["dispatch", "reassign", "accept"]


@dataclass(frozen=True)
class _Intent:
    request: Request
    ticket_id: int
    dispatch_id: int | None
    scope_id: int
    repair: ScopeKey
    manage: ScopeKey


async def _prepare(client: AsyncClient, action: _Action) -> _Intent:
    admin = await auth_headers_for(client, "admin")
    inspector = await auth_headers_for(client, "inspector1")
    ticket = await _create_manual_ticket(client, inspector)
    ticket_id, region_id = int(ticket["id"]), int(ticket["region_id"])
    candidates = await client.get(
        f"/api/v1/tickets/{ticket_id}/dispatch-candidates", headers=admin
    )
    assert candidates.status_code == 200, candidates.text
    tech = next(
        row for row in candidates.json()["candidates"] if row["username"] == "tech1"
    )
    tech_id, scope_id = int(tech["account_id"]), int(tech["scope_authorization_id"])
    dispatch_id = None
    if action != "dispatch":
        dispatch = await _dispatch_to_tech1(
            client,
            admin,
            ticket_id,
            username="tech1" if action == "accept" else "tech2",
        )
        dispatch_id = int(dispatch["id"])
    if action == "accept":
        assert scope_id == dispatch["scope_authorization_id"]
        technician = await auth_headers_for(client, "tech1")
        request = client.build_request(
            "POST",
            f"/api/v1/dispatches/{dispatch_id}/accept",
            headers={
                **technician,
                "Idempotency-Key": new_idem_key("scope-wait-accept"),
            },
        )
    else:
        payload: dict[str, int | str] = {
            "technician_account_id": tech_id,
            "scope_authorization_id": scope_id,
        }
        if action == "reassign":
            payload["reason"] = "验证等待期间授权变更"
        request = client.build_request(
            "POST",
            f"/api/v1/tickets/{ticket_id}/{action}",
            json=payload,
            headers=await ticket_operation_headers(client, admin, ticket_id, action),
        )
    return _Intent(
        request,
        ticket_id,
        dispatch_id,
        scope_id,
        (tech_id, region_id, "REPAIR"),
        (await _account(client, admin), region_id, "MANAGE"),
    )


async def _block_request(
    client: AsyncClient,
    engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    request: Request,
    key: ScopeKey,
    while_waiting: Callable[[AsyncSession, int], Awaitable[None]],
) -> Response:
    lock_name = f"tomori:scope:{key[0]}:{key[1]}:{key[2]}"
    waiter_pid = asyncio.get_running_loop().create_future()
    original = AsyncSession.execute

    async def observe(
        session: AsyncSession, statement: Any, *args: Any, **kwargs: Any
    ) -> Any:
        if "pg_advisory_xact_lock_shared" in str(statement) and (
            args[0] if args else kwargs.get("params")
        ) == {"lock_name": lock_name}:
            pid = await session.scalar(text("SELECT pg_backend_pid()"))
            assert isinstance(pid, int)
            waiter_pid.set_result(pid)
        return await original(session, statement, *args, **kwargs)

    monkeypatch.setattr(AsyncSession, "execute", observe)
    task: asyncio.Task[Response] | None = None
    try:
        async with AsyncSession(engine) as holder, holder.begin(), asyncio.timeout(15):
            await acquire_scope_locks(holder, [(key, "exclusive")])
            blocker = await holder.scalar(text("SELECT pg_backend_pid()"))
            assert isinstance(blocker, int)
            task = asyncio.create_task(client.send(request))
            await asyncio.wait([waiter_pid, task], return_when=asyncio.FIRST_COMPLETED)
            assert waiter_pid.done(), task.result().text
            pid = waiter_pid.result()
            assert pid != blocker
            await _wait_on_scope(
                engine,
                {"holder": blocker, "waiter": pid},
                ("exclusive", "shared"),
                task,
            )
            await while_waiting(holder, pid)
            assert not task.done()
        return await asyncio.wait_for(task, 15)
    finally:
        if task is not None:
            task.cancel()
            await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 15)


async def _wait_past(
    holder: AsyncSession,
    pid: int,
    lock_type: str,
    configured_at: datetime,
    cutoff: datetime,
) -> None:
    started = await holder.scalar(
        text(
            "SELECT waitstart FROM pg_locks "
            "WHERE pid = :pid AND locktype = :lock_type AND NOT granted"
        ),
        {"pid": pid, "lock_type": lock_type},
    )
    assert isinstance(started, datetime) and configured_at <= started < cutoff
    await holder.execute(
        text("SELECT pg_sleep_until(:release_at)"),
        {"release_at": cutoff + timedelta(microseconds=1)},
    )
    assert await holder.scalar(
        text("SELECT clock_timestamp() > :cutoff"), {"cutoff": cutoff}
    )


async def _assert_accepted(
    engine: AsyncEngine, intent: _Intent, response: Response
) -> None:
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "ACCEPTED"
    assert intent.dispatch_id is not None
    async with AsyncSession(engine) as session:
        dispatch = await session.get(DispatchRecord, intent.dispatch_id)
        ticket = await session.get(FaultTicket, intent.ticket_id)
        assert ticket is not None and ticket.status == "IN_REPAIR"
        assert (
            dispatch is not None
            and dispatch.status == "ACCEPTED"
            and dispatch.accepted_at
        )
        assert dispatch.scope_authorization_id == intent.scope_id


async def _assert_denial(engine: AsyncEngine, intent: _Intent, region_id: int) -> None:
    async with AsyncSession(engine) as session:
        ticket = await session.get(FaultTicket, intent.ticket_id)
        assert ticket is not None and ticket.region_id == region_id
        assert ticket.status == (
            "PENDING_DISPATCH" if intent.dispatch_id is None else "DISPATCHED"
        )
        records = await session.scalars(
            select(DispatchRecord).where(DispatchRecord.ticket_id == intent.ticket_id)
        )
        assert [(r.id, r.status, r.accepted_at) for r in records] == (
            []
            if intent.dispatch_id is None
            else [(intent.dispatch_id, "PENDING_ACCEPT", None)]
        )
        assert (
            await session.scalar(
                select(AuditLog.id).where(
                    AuditLog.idempotency_key
                    == intent.request.headers["Idempotency-Key"]
                )
            )
            is None
        )


@pytest.mark.parametrize("action", ["dispatch", "reassign", "accept"])
async def test_same_key_replacement_while_waiting(
    api_client: AsyncClient,
    async_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    action: _Action,
) -> None:
    intent = await _prepare(api_client, action)

    async def replace(holder: AsyncSession, _: int) -> None:
        original = await holder.get(ScopeAuthorization, intent.scope_id)
        assert original is not None and original.is_active
        original.is_active = False
        await holder.flush()
        replacement = ScopeAuthorization(
            account_id=original.account_id,
            region_id=original.region_id,
            scope_type="REPAIR",
            valid_from=original.valid_from,
            granted_by_account_id=original.granted_by_account_id,
        )
        holder.add(replacement)
        await holder.flush()
        assert replacement.id != intent.scope_id

    response = await _block_request(
        api_client, async_engine, monkeypatch, intent.request, intent.repair, replace
    )
    if action == "accept":
        await _assert_accepted(async_engine, intent, response)
        return
    assert response.status_code == 422, response.text
    error = response.json()["error"]
    assert error["code"] == "DISPATCH_TECHNICIAN_NOT_ELIGIBLE"
    assert error["details"]["reason"] == "SCOPE_EXPIRED"
    assert error["details"]["scope_authorization_id"] == intent.scope_id
    await _assert_denial(async_engine, intent, intent.repair[1])


@pytest.mark.parametrize(
    ("action", "boundary"),
    [("dispatch", "REPAIR"), ("reassign", "MANAGE"), ("accept", "REPAIR")],
)
async def test_clock_crosses_boundary_during_scope_wait(
    api_client: AsyncClient,
    async_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    action: _Action,
    boundary: str,
) -> None:
    intent = await _prepare(api_client, action)
    key = intent.manage if boundary == "MANAGE" else intent.repair
    async with AsyncSession(async_engine) as setup, setup.begin():
        await acquire_scope_locks(setup, [(key, "exclusive")])
        now = await setup.scalar(select(func.clock_timestamp()))
        assert isinstance(now, datetime)
        cutoff = now + timedelta(seconds=5)
        scope = (
            await setup.scalars(
                select(ScopeAuthorization).where(
                    ScopeAuthorization.account_id == key[0],
                    ScopeAuthorization.region_id == key[1],
                    ScopeAuthorization.scope_type == key[2],
                    ScopeAuthorization.is_active.is_(True),
                )
            )
        ).one()
        assert scope.valid_from <= now and (
            scope.valid_to is None or scope.valid_to > now
        )
        scope.valid_to = cutoff

    async def cross_boundary(holder: AsyncSession, pid: int) -> None:
        await _wait_past(holder, pid, "advisory", now, cutoff)

    response = await _block_request(
        api_client, async_engine, monkeypatch, intent.request, key, cross_boundary
    )
    if boundary == "REPAIR" and action != "accept":
        assert response.status_code == 422, response.text
        error = response.json()["error"]
        assert error["code"] == "DISPATCH_TECHNICIAN_NOT_ELIGIBLE"
        assert error["details"]["reason"] == "SCOPE_EXPIRED"
    else:
        assert response.status_code == 403, response.text
        error = response.json()["error"]
        assert error["code"] == "FORBIDDEN_REGION_SCOPE"
        assert error["details"]["required_scope"] == boundary
    await _assert_denial(async_engine, intent, intent.repair[1])


@pytest.mark.parametrize("action", ["dispatch", "reassign", "accept"])
async def test_ticket_region_changes_during_scope_wait(
    api_client: AsyncClient,
    async_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    action: _Action,
) -> None:
    intent = await _prepare(api_client, action)
    async with AsyncSession(async_engine) as session:
        destination = await session.scalar(
            select(MaintenanceRegion.id)
            .where(MaintenanceRegion.id != intent.repair[1])
            .order_by(MaintenanceRegion.id)
            .limit(1)
        )
        assert destination is not None

    async def move_ticket(holder: AsyncSession, _: int) -> None:
        # Active tickets prevent point relocation via HTTP. Change the ticket snapshot
        # directly
        # to exercise the comparison between the pre-lock and post-lock ticket region.
        ticket = await holder.get(FaultTicket, intent.ticket_id, with_for_update=True)
        assert ticket is not None and ticket.region_id == intent.repair[1]
        ticket.region_id = destination

    response = await _block_request(
        api_client,
        async_engine,
        monkeypatch,
        intent.request,
        intent.repair,
        move_ticket,
    )
    assert response.status_code == 422, response.text
    error = response.json()["error"]
    assert error["code"] == "INVALID_STATE_TRANSITION"
    assert error["details"] == {
        "entity": "fault_tickets",
        "ticket_id": intent.ticket_id,
    }
    await _assert_denial(async_engine, intent, destination)


async def _hold_dispatch_row_past(
    client: AsyncClient,
    engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    intent: _Intent,
    now: datetime,
    cutoff: datetime,
) -> Response:
    assert intent.dispatch_id is not None
    waiter_pid = asyncio.get_running_loop().create_future()
    original = AsyncSession.scalar

    async def observe(
        session: AsyncSession, statement: Any, *args: Any, **kwargs: Any
    ) -> Any:
        sql = " ".join(str(statement).upper().split())
        if "FROM DISPATCH_RECORDS " in sql and sql.endswith(
            ("FOR UPDATE", "FOR NO KEY UPDATE")
        ):
            pid = await original(session, text("SELECT pg_backend_pid()"))
            assert isinstance(pid, int)
            waiter_pid.set_result(pid)
        return await original(session, statement, *args, **kwargs)

    task: asyncio.Task[Response] | None = None
    try:
        async with AsyncSession(engine) as holder, holder.begin(), asyncio.timeout(15):
            record = await holder.get(
                DispatchRecord, intent.dispatch_id, with_for_update=True
            )
            assert record is not None and record.status == "PENDING_ACCEPT"
            blocker = await holder.scalar(text("SELECT pg_backend_pid()"))
            monkeypatch.setattr(AsyncSession, "scalar", observe)
            task = asyncio.create_task(client.send(intent.request))
            await asyncio.wait([waiter_pid, task], return_when=asyncio.FIRST_COMPLETED)
            assert waiter_pid.done(), task.result().text
            pid = waiter_pid.result()
            assert isinstance(blocker, int) and pid != blocker
            while True:
                await holder.execute(text("SELECT pg_stat_clear_snapshot()"))
                blocked = await holder.scalar(
                    text(
                        "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
                        "WHERE pid = :pid AND wait_event_type = 'Lock' "
                        "AND :blocker = ANY(pg_blocking_pids(pid)) "
                        "AND query ~* 'FROM[[:space:]]+dispatch_records[[:space:]]' "
                        "AND query ~* 'FOR[[:space:]]+(NO KEY )?UPDATE[[:space:]]*$')"
                    ),
                    {"pid": pid, "blocker": blocker},
                )
                if blocked:
                    break
                assert not task.done(), (
                    "request completed without waiting on the dispatch row"
                )
                await asyncio.sleep(0.02)
            await _wait_past(holder, pid, "transactionid", now, cutoff)
            assert not task.done()
        return await asyncio.wait_for(task, 15)
    finally:
        if task is not None:
            task.cancel()
            await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 15)


async def test_accept_deadline_passes_while_dispatch_row_locked(
    api_client: AsyncClient, async_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    intent = await _prepare(api_client, "accept")
    assert intent.dispatch_id is not None
    async with AsyncSession(async_engine) as setup, setup.begin():
        dispatch = await setup.get(DispatchRecord, intent.dispatch_id)
        now = await setup.scalar(select(func.clock_timestamp()))
        assert isinstance(now, datetime)
        assert (
            dispatch is not None
            and dispatch.dispatched_at <= now < dispatch.accept_deadline_at
        )
        cutoff = now + timedelta(seconds=5)
        dispatch.accept_deadline_at = cutoff

    response = await _hold_dispatch_row_past(
        api_client, async_engine, monkeypatch, intent, now, cutoff
    )
    assert response.status_code == 422, response.text
    error = response.json()["error"]
    assert error["code"] == "INVALID_STATE_TRANSITION"
    assert datetime.fromisoformat(error["details"]["accept_deadline_at"]) == cutoff
    assert datetime.fromisoformat(error["details"]["now"]) > cutoff
    await _assert_denial(async_engine, intent, intent.repair[1])


async def test_reassign_scope_expires_while_previous_dispatch_row_locked(
    api_client: AsyncClient, async_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    intent = await _prepare(api_client, "reassign")
    async with AsyncSession(async_engine) as setup, setup.begin():
        await acquire_scope_locks(setup, [(intent.repair, "exclusive")])
        scope = await setup.get(ScopeAuthorization, intent.scope_id)
        now = await setup.scalar(select(func.clock_timestamp()))
        assert isinstance(now, datetime)
        assert scope is not None and scope.is_active and scope.valid_from <= now
        assert scope.valid_to is None or scope.valid_to > now
        cutoff = now + timedelta(seconds=5)
        scope.valid_to = cutoff

    response = await _hold_dispatch_row_past(
        api_client, async_engine, monkeypatch, intent, now, cutoff
    )
    assert response.status_code == 422, response.text
    error = response.json()["error"]
    assert error["code"] == "DISPATCH_TECHNICIAN_NOT_ELIGIBLE"
    assert error["details"]["reason"] == "SCOPE_EXPIRED"
    assert error["details"]["scope_authorization_id"] == intent.scope_id
    await _assert_denial(async_engine, intent, intent.repair[1])


async def test_accept_commits_while_another_transaction_holds_dispatch_key_share(
    api_client: AsyncClient, async_engine: AsyncEngine
) -> None:
    intent = await _prepare(api_client, "accept")
    assert intent.dispatch_id is not None
    async with AsyncSession(async_engine) as holder, holder.begin():
        dispatch = await holder.scalar(
            select(DispatchRecord)
            .where(DispatchRecord.id == intent.dispatch_id)
            .with_for_update(read=True, key_share=True)
        )
        assert dispatch is not None and dispatch.status == "PENDING_ACCEPT"
        response = await asyncio.wait_for(api_client.send(intent.request), 15)
        await _assert_accepted(async_engine, intent, response)
