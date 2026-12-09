"""工单撤销请求被重复取消时，真实事务必须完成回滚并释放锁。"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from integration.conftest import (
    auth_headers_for,
    new_idem_key,
    ticket_operation_headers,
)
from tomori.api.v1 import tickets
from tomori.models.audit_log import AuditLog
from tomori.models.fault_ticket import FaultTicket
from tomori.services.tickets.service import cancel_ticket_flow


async def _make_ticket(client: AsyncClient, headers: dict[str, str]) -> int:
    points = await client.get("/api/v1/lighting-points", headers=headers)
    assert points.status_code == 200, points.text
    point = next(
        p for p in points.json()["items"] if p["point_code"] == "SL-ZZ-JS-0001"
    )
    response = await client.post(
        "/api/v1/tickets",
        headers={**headers, "Idempotency-Key": new_idem_key("task184-create")},
        json={
            "lighting_point_id": point["id"],
            "fault_type": "LAMP_OUT",
            "title": "task184",
            "safety_flag": False,
        },
    )
    assert response.status_code == 201, response.text
    return int(response.json()["id"])


async def test_double_cancel_joins_rollback_and_releases_row_lock(
    api_client: AsyncClient, async_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    headers = await auth_headers_for(api_client, "admin")
    ticket_id = await _make_ticket(api_client, headers)
    operation_headers = await ticket_operation_headers(
        api_client, headers, ticket_id, "cancel"
    )
    key = operation_headers["Idempotency-Key"]
    path = f"/api/v1/tickets/{ticket_id}/cancel"
    handler_written = asyncio.Event()
    rollback_started = asyncio.Event()
    release_rollback = asyncio.Event()
    rollback_tasks: list[asyncio.Task[Any]] = []
    writer_pid = 0
    original_flow = cancel_ticket_flow

    async def paused_flow(tx: AsyncSession, **kwargs: Any) -> Any:
        nonlocal writer_pid
        result = await original_flow(tx, **kwargs)
        await tx.flush()
        writer_pid = int(await tx.scalar(text("SELECT pg_backend_pid()")))
        original_rollback = tx.rollback

        async def paused_rollback() -> None:
            task = asyncio.current_task()
            assert task is not None
            rollback_tasks.append(task)
            rollback_started.set()
            await release_rollback.wait()
            await original_rollback()

        monkeypatch.setattr(tx, "rollback", paused_rollback)
        handler_written.set()
        await asyncio.Event().wait()
        return result

    monkeypatch.setattr(tickets, "cancel_ticket_flow", paused_flow)
    request = asyncio.create_task(
        api_client.post(
            path,
            headers=operation_headers,
            json={"cancel_reason": "现场核实误报撤销"},
        )
    )
    contender: asyncio.Task[Any] | None = None
    try:
        async with asyncio.timeout(10):
            await handler_written.wait()
            request.cancel("first")
            await rollback_started.wait()
            assert len(rollback_tasks) == 1
            rollback_task = rollback_tasks[0]
            request.cancel("second")
            await asyncio.sleep(0)
            assert not request.done() and not rollback_task.done()

            async with (
                AsyncSession(async_engine) as waiting,
                AsyncSession(async_engine) as observer,
            ):
                waiter_pid = int(await waiting.scalar(text("SELECT pg_backend_pid()")))
                assert waiter_pid != writer_pid
                contender = asyncio.create_task(
                    waiting.execute(
                        select(FaultTicket.id)
                        .where(FaultTicket.id == ticket_id)
                        .with_for_update()
                    )
                )
                try:
                    while True:
                        blockers = await observer.scalar(
                            text("SELECT pg_blocking_pids(:pid)"), {"pid": waiter_pid}
                        )
                        if writer_pid in blockers:
                            break
                        assert not contender.done()
                        await asyncio.sleep(0.05)
                    assert not contender.done()
                    release_rollback.set()
                    with pytest.raises(asyncio.CancelledError):
                        await request
                    assert rollback_tasks == [rollback_task]
                    assert rollback_task.done() and not rollback_task.cancelled()
                    assert rollback_task.exception() is None
                    assert (await contender).scalar_one() == ticket_id
                finally:
                    release_rollback.set()
                    if not contender.done():
                        contender.cancel()
                    await asyncio.wait({contender}, timeout=5)
                    await asyncio.wait_for(waiting.rollback(), timeout=5)

        async with AsyncSession(async_engine) as check:
            ticket = await check.get(FaultTicket, ticket_id)
            assert ticket is not None and ticket.status == "PENDING_DISPATCH"
            assert ticket.cancel_reason is None
            assert (
                await check.scalar(
                    select(AuditLog.id).where(AuditLog.idempotency_key == key)
                )
                is None
            )
            assert (
                await check.scalar(
                    select(AuditLog.id).where(
                        AuditLog.path == path,
                        AuditLog.response_status.between(200, 299),
                    )
                )
                is None
            )
    finally:
        release_rollback.set()
        if not request.done():
            request.cancel()
        tasks = [request] + ([contender] if contender is not None else [])
        done, pending = await asyncio.wait(tasks, timeout=10)
        for task in done:
            if not task.cancelled():
                task.exception()
        assert not pending, "request or lock waiter did not stop"


async def test_ordinary_idempotent_cancel_success(
    api_client: AsyncClient, async_engine: AsyncEngine
) -> None:
    headers = await auth_headers_for(api_client, "admin")
    ticket_id = await _make_ticket(api_client, headers)
    operation_headers = await ticket_operation_headers(
        api_client, headers, ticket_id, "cancel"
    )
    key = operation_headers["Idempotency-Key"]
    path = f"/api/v1/tickets/{ticket_id}/cancel"
    response = await api_client.post(
        path,
        headers=operation_headers,
        json={"cancel_reason": "现场核实误报撤销"},
    )
    assert response.status_code == 200, response.text
    async with AsyncSession(async_engine) as check:
        ticket = await check.get(FaultTicket, ticket_id)
        assert ticket is not None and ticket.status == "CANCELLED"
        assert ticket.cancel_reason == "现场核实误报撤销"
        audits = (
            await check.scalars(select(AuditLog).where(AuditLog.idempotency_key == key))
        ).all()
        assert len(audits) == 1 and audits[0].response_status == 200
