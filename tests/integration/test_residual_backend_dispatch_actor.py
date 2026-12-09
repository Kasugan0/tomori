"""Dispatch writes revalidate actors within the business transaction."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from integration.conftest import (
    auth_headers_for,
    login_user,
    new_idem_key,
    ticket_operation_headers,
)
from integration.test_residual_backend_acceptance_role import _SAFETY_OK
from integration.test_residual_backend_reassign_scope import _prepare, _snapshot
from integration.test_task184_actor_guard_concurrency import _wait_for_advisory_waiter
from tomori.api import deps
from tomori.models.account import Account
from tomori.models.audit_log import AuditLog
from tomori.models.material_usage import MaterialUsage
from tomori.models.repair_process import RepairProcess
from tomori.services.auth import get_account_role_code


async def _prepare_operation(
    client: AsyncClient, engine: AsyncEngine, operation: str
) -> tuple[int, int, dict[str, str], str, str, dict[str, Any] | None]:
    admin = await auth_headers_for(client, "admin")
    tech = await auth_headers_for(client, "tech1")
    ticket_id, target = await _prepare(client, dispatched=True)
    async with AsyncSession(engine) as session:
        from tomori.models.dispatch_record import DispatchRecord

        dispatch_id = await session.scalar(
            select(DispatchRecord.id).where(DispatchRecord.ticket_id == ticket_id)
        )
    assert dispatch_id is not None
    if operation in {"complete", "escalate", "repair"}:
        response = await client.post(
            f"/api/v1/dispatches/{dispatch_id}/accept",
            headers={**tech, "Idempotency-Key": new_idem_key("actor-setup")},
        )
        assert response.status_code == 200, response.text
    if operation == "reassign":
        return (
            ticket_id,
            dispatch_id,
            admin,
            "POST",
            f"/api/v1/tickets/{ticket_id}/reassign",
            {
                "technician_account_id": target["account_id"],
                "scope_authorization_id": target["scope_authorization_id"],
                "reason": "改派",
                "escalate": True,
            },
        )
    if operation == "repair":
        async with AsyncSession(engine) as session:
            from tomori.models.dispatch_record import DispatchRecord

            dispatch = await session.get(DispatchRecord, dispatch_id)
            assert dispatch is not None
            repair = RepairProcess(
                dispatch_record_id=dispatch_id,
                ticket_id=ticket_id,
                technician_account_id=dispatch.technician_account_id,
                arrived_at=datetime.now(UTC),
                electrical_safety_checked=False,
                safety_checklist_json={
                    "power_isolated": False,
                    "voltage_verified_zero": False,
                    "insulation_intact": False,
                    "grounding_connected": False,
                    "ppe_worn": False,
                },
                safety_note="安全",
                repair_summary="维修中",
            )
            session.add(repair)
            await session.flush()
            repair_id = repair.id
            await session.commit()
        return (
            ticket_id,
            dispatch_id,
            tech,
            "PATCH",
            f"/api/v1/repair-processes/{repair_id}",
            {"repair_summary": "已更新"},
        )
    payload: dict[str, Any] | None = None
    if operation == "reject":
        payload = {"reject_reason": "无法处理"}
    elif operation == "escalate":
        payload = {"escalate_reason": "需要管理员裁决"}
    elif operation == "complete":
        now = datetime.now(UTC)
        payload = {
            **_SAFETY_OK,
            "arrived_at": (now - timedelta(minutes=20)).isoformat(),
            "repair_started_at": (now - timedelta(minutes=15)).isoformat(),
            "repair_finished_at": now.isoformat(),
            "root_cause": "电源故障",
            "repair_summary": "已修复",
            "materials": [],
        }
    return (
        ticket_id,
        dispatch_id,
        tech,
        "POST",
        f"/api/v1/dispatches/{dispatch_id}/{operation}",
        payload,
    )


async def _business_snapshot(engine: AsyncEngine, ticket_id: int) -> tuple[Any, ...]:
    base = await _snapshot(engine, ticket_id)
    async with AsyncSession(engine) as session:
        repairs = (
            await session.execute(
                select(RepairProcess.__table__).order_by(RepairProcess.id)
            )
        ).all()
        materials = (
            await session.execute(
                select(MaterialUsage.__table__).order_by(MaterialUsage.id)
            )
        ).all()
        audits = (
            await session.execute(
                select(AuditLog.__table__)
                .where(AuditLog.ticket_id == ticket_id)
                .order_by(AuditLog.id)
            )
        ).all()
    return (*base, repairs, materials, audits)


@pytest.mark.parametrize(
    "operation", ["reassign", "accept", "reject", "complete", "escalate", "repair"]
)
@pytest.mark.parametrize("revocation", ["disabled", "version"])
async def test_dispatch_rejects_actor_revoked_after_authentication(
    operation: str,
    revocation: str,
    api_client: AsyncClient,
    async_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ticket_id, _, headers, method, path, payload = await _prepare_operation(
        api_client, async_engine, operation
    )
    if operation == "reassign":
        headers = await ticket_operation_headers(
            api_client, headers, ticket_id, "reassign"
        )
    else:
        headers = {**headers, "Idempotency-Key": new_idem_key("dispatch-actor")}
    actor_name = "admin" if operation == "reassign" else "tech1"
    entered, resume = asyncio.Event(), asyncio.Event()
    request_task: asyncio.Task[Response] | None = None

    async def pause(session: AsyncSession, account_id: int) -> str | None:
        role = await get_account_role_code(session, account_id)
        if asyncio.current_task() is request_task:
            entered.set()
            await asyncio.wait_for(resume.wait(), 15)
        return role

    monkeypatch.setattr(deps, "get_account_role_code", pause)
    request_task = asyncio.create_task(
        api_client.request(method, path, headers=headers, json=payload)
    )
    try:
        await asyncio.wait_for(entered.wait(), 15)
        async with AsyncSession(async_engine) as session:
            values: dict[str, Any] = (
                {"status": "DISABLED"}
                if revocation == "disabled"
                else {"token_version": Account.token_version + 1}
            )
            await session.execute(
                update(Account).where(Account.username == actor_name).values(**values)
            )
            await session.commit()
        before = await _business_snapshot(async_engine, ticket_id)
        resume.set()
        response = await asyncio.wait_for(request_task, 15)
    finally:
        resume.set()
        if not request_task.done():
            request_task.cancel()
        await asyncio.gather(request_task, return_exceptions=True)
    assert response.status_code == 401, response.text
    assert response.json()["error"]["code"] == "TOKEN_INVALID"
    assert await _business_snapshot(async_engine, ticket_id) == before


@pytest.mark.parametrize("first", ["disable", "write"])
async def test_dispatch_actor_lock_serializes_disable(
    first: str,
    api_client: AsyncClient,
    async_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    admin = await auth_headers_for(api_client, "admin")
    actor = await login_user(api_client, "tech1")
    actor_id = int(actor["account"]["id"])
    ticket_id, _, headers, method, path, payload = await _prepare_operation(
        api_client, async_engine, "accept"
    )
    headers = {**headers, "Idempotency-Key": new_idem_key("dispatch-race")}
    entered, release, captured = asyncio.Event(), asyncio.Event(), asyncio.Event()
    tasks: list[asyncio.Task[Response]] = []
    pids: dict[asyncio.Task[Any], int] = {}
    original_execute, original_commit = AsyncSession.execute, AsyncSession.commit

    async def capture(
        session: AsyncSession, statement: Any, *args: Any, **kwargs: Any
    ) -> Any:
        task = asyncio.current_task()
        parameters = args[0] if args else kwargs.get("params")
        if (
            task in tasks
            and task not in pids
            and isinstance(parameters, dict)
            and parameters.get("lock_name") == f"tomori:actor-auth:{actor_id}"
            and "pg_advisory_xact_lock" in str(statement)
        ):
            assert task is not None
            result = await original_execute(session, text("SELECT pg_backend_pid()"))
            pids[task] = result.scalar_one()
            if len(pids) == 2:
                captured.set()
        return await original_execute(session, statement, *args, **kwargs)

    async def commit(session: AsyncSession) -> None:
        if asyncio.current_task() is tasks[0]:
            entered.set()
            await asyncio.wait_for(release.wait(), 15)
        await original_commit(session)

    monkeypatch.setattr(AsyncSession, "execute", capture)
    monkeypatch.setattr(AsyncSession, "commit", commit)

    async def request(kind: str) -> Response:
        if kind == "disable":
            return await api_client.patch(
                f"/api/v1/accounts/{actor_id}",
                headers=admin,
                json={"status": "DISABLED"},
            )
        return await api_client.request(method, path, headers=headers, json=payload)

    before = await _business_snapshot(async_engine, ticket_id)
    tasks.append(asyncio.create_task(request(first)))
    try:
        await asyncio.wait_for(entered.wait(), 15)
        tasks.append(
            asyncio.create_task(request("write" if first == "disable" else "disable"))
        )
        await asyncio.wait_for(captured.wait(), 15)
        await _wait_for_advisory_waiter(async_engine, pids[tasks[0]], pids[tasks[1]])
        release.set()
        responses = await asyncio.wait_for(asyncio.gather(*tasks), 15)
    finally:
        release.set()
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    assert responses[0].status_code == 200, responses[0].text
    assert responses[1].status_code == (401 if first == "disable" else 200), responses[
        1
    ].text
    if first == "disable":
        assert responses[1].json()["error"]["code"] == "TOKEN_INVALID"
        assert await _business_snapshot(async_engine, ticket_id) == before
    else:
        assert await _business_snapshot(async_engine, ticket_id) != before
