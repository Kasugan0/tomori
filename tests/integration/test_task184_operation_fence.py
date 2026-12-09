"""HTTP receipts and PostgreSQL transaction ordering for single-ticket operations."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import Any
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from integration.conftest import auth_headers_for
from integration.test_api_error_contract import _assert_six_field_envelope
from integration.test_task184_idempotency_cancel import _make_ticket
from tomori.api import operation_fence
from tomori.api.deps import CurrentPrincipal
from tomori.api.operation_fence import OperationIdentity
from tomori.models.account import Account
from tomori.models.audit_log import AuditLog
from tomori.models.fault_ticket import FaultTicket
from tomori.models.operation_fence import OperationEpoch, TicketOperationFence
from tomori.services.authorization import guard_actor_write


async def _fence(
    client: AsyncClient, headers: dict[str, str], ticket: int
) -> dict[str, Any]:
    response = await client.get(
        f"/api/v1/tickets/{ticket}/operation-fence", headers=headers
    )
    assert response.status_code == 200, response.text
    assert response.headers["Cache-Control"] == "no-store"
    return dict(response.json())


async def _setup(client: AsyncClient) -> tuple[dict[str, str], OperationIdentity, str]:
    headers = await auth_headers_for(client, "admin")
    me = await client.get("/api/v1/auth/me", headers=headers)
    assert me.status_code == 200, me.text
    ticket = await _make_ticket(client, headers)
    detail = await client.get(f"/api/v1/tickets/{ticket}", headers=headers)
    assert detail.status_code == 200, detail.text
    fence = await _fence(client, headers, ticket)
    epoch = UUID(fence["epoch"])
    assert fence == {"version": 1, "epoch": str(epoch), "generation": "0"}
    identity = OperationIdentity(
        epoch, me.json()["account"]["id"], ticket, "regrade", uuid4(), 0
    )
    return headers, identity, detail.json()["priority"]


async def _write(
    client: AsyncClient, headers: dict[str, str], op: OperationIdentity, priority: str
) -> Response:
    return await client.post(
        op.path,
        headers={
            **headers,
            "X-Operation-Version": "1",
            "X-Operation-Epoch": str(op.epoch),
            "X-Operation-Id": str(op.operation_id),
            "X-Operation-Generation": str(op.base_generation),
            "Idempotency-Key": op.key,
        },
        json={"priority": priority, "reason": "人工复核后调整优先级"},
    )


async def _receipt(
    client: AsyncClient,
    headers: dict[str, str],
    op: OperationIdentity,
    *,
    abandon: bool = False,
) -> Response:
    path = f"/api/v1/tickets/{op.ticket_id}/operations/{op.operation_id}"
    fields = {
        "epoch": str(op.epoch),
        "kind": op.kind,
        "base_generation": str(op.base_generation),
    }
    if abandon:
        return await client.post(
            path + "/abandon", headers=headers, json={**fields, "version": 1}
        )
    response = await client.get(
        path, headers=headers, params={**fields, "version": "1"}
    )
    if response.is_success:
        assert response.headers["Cache-Control"] == "no-store"
    return response


def _ok(response: Response) -> dict[str, Any]:
    assert response.status_code == 200, response.text
    return dict(response.json())


def _error(
    response: Response, http_status: int, code: str, status: str | None = None
) -> None:
    assert response.status_code == http_status, response.text
    (request_id,) = response.headers.get_list("X-Request-Id")
    error = _assert_six_field_envelope(
        response.json(), expected_code=code, header_request_id=request_id
    )
    assert error["message_key"] == f"error.{code.lower()}"
    assert error["details"] == ({"operation_status": status} if status else None)


def _conflict(response: Response, code: str, status: str | None = None) -> None:
    _error(response, 409, code, status)


async def test_malformed_operation_identity(
    api_client: AsyncClient, async_engine: AsyncEngine
) -> None:
    headers, op, initial = await _setup(api_client)
    path = f"/api/v1/tickets/{op.ticket_id}/operations/{op.operation_id}"
    fields = {"kind": op.kind, "epoch": str(op.epoch), "base_generation": "0"}
    _error(
        await api_client.post(
            op.path, headers=headers, json={"priority": "P1", "reason": "缺少操作标识"}
        ),
        400,
        "OPERATION_IDENTITY_INVALID",
    )
    _error(
        await api_client.get(
            path,
            headers=headers,
            params={**fields, "version": "1", "base_generation": "00"},
        ),
        400,
        "OPERATION_IDENTITY_INVALID",
    )
    _error(
        await api_client.post(
            path + "/abandon", headers=headers, json={**fields, "version": "1"}
        ),
        400,
        "OPERATION_IDENTITY_INVALID",
    )
    assert _ok(await _receipt(api_client, headers, op)) == {"status": "UNKNOWN"}
    assert (await _fence(api_client, headers, op.ticket_id))["generation"] == "0"
    assert await _effects(async_engine, op.ticket_id) == (initial, [])


async def _effects(engine: AsyncEngine, ticket: int) -> tuple[str, list[str | None]]:
    async with AsyncSession(engine) as observer:
        priority = await observer.scalar(
            select(FaultTicket.priority).where(FaultTicket.id == ticket)
        )
        keys = await observer.scalars(
            select(AuditLog.idempotency_key)
            .where(AuditLog.ticket_id == ticket, AuditLog.action == "TICKET_REGRADED")
            .order_by(AuditLog.id)
        )
        assert priority is not None
        return priority, list(keys)


@pytest.mark.parametrize(
    "abandon_first", [False, True], ids=["commit-first", "abandon-first"]
)
async def test_competing_write_and_abandon(
    api_client: AsyncClient,
    async_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    abandon_first: bool,
) -> None:
    headers, op, initial = await _setup(api_client)
    target = "P2" if initial == "P1" else "P1"
    assert _ok(await _receipt(api_client, headers, op)) == {"status": "UNKNOWN"}
    advanced = asyncio.Event()
    release = asyncio.Event()
    advance = operation_fence.advance_generation

    async def before_commit(session: AsyncSession, identity: OperationIdentity) -> None:
        await advance(session, identity)
        await session.flush()
        advanced.set()
        await release.wait()

    monkeypatch.setattr(operation_fence, "advance_generation", before_commit)
    first = (
        _receipt(api_client, headers, op, abandon=True)
        if abandon_first
        else _write(api_client, headers, op, target)
    )
    sibling = replace(op, operation_id=uuid4())
    async with asyncio.timeout(20), asyncio.TaskGroup() as group:
        winner = group.create_task(first)
        try:
            await advanced.wait()
            assert await _effects(async_engine, op.ticket_id) == (initial, [])
            _conflict(
                await _write(api_client, headers, sibling, target), "OPERATION_BUSY"
            )
            loser = (
                await _write(api_client, headers, op, target)
                if abandon_first
                else await _receipt(api_client, headers, op, abandon=True)
            )
            _conflict(loser, "OPERATION_BUSY")
        finally:
            release.set()
    result = _ok(winner.result())
    if abandon_first:
        assert result == {"status": "ABANDONED_SAFE"}
        _conflict(
            await _write(api_client, headers, op, target),
            "OPERATION_FENCED",
            "FENCED_RESULT_UNKNOWN",
        )
        receipt: dict[str, Any] = {"status": "FENCED_RESULT_UNKNOWN"}
        expected: tuple[str, list[str | None]] = (initial, [])
    else:
        assert result["id"] == op.ticket_id and result["priority"] == target
        receipt = {
            "status": "COMMITTED",
            "response_status": 200,
            "response_body": result,
        }
        replay = await _write(api_client, headers, op, target)
        assert _ok(replay) == result
        assert replay.headers["X-Idempotent-Replay"] == "true"
        expected = (target, [op.key])
    assert _ok(await _receipt(api_client, headers, op, abandon=True)) == receipt
    assert _ok(await _receipt(api_client, headers, op)) == receipt
    _conflict(
        await _write(api_client, headers, sibling, target),
        "OPERATION_FENCED",
        "FENCED_RESULT_UNKNOWN",
    )
    assert _ok(await _receipt(api_client, headers, sibling)) == {
        "status": "FENCED_RESULT_UNKNOWN"
    }
    assert (await _fence(api_client, headers, op.ticket_id))["generation"] == "1"
    assert await _effects(async_engine, op.ticket_id) == expected


async def test_epoch_change_separates_receipts_and_generations(
    api_client: AsyncClient,
    async_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    headers, op, initial = await _setup(api_client)
    target = "P2" if initial == "P1" else "P1"
    future = replace(op, operation_id=uuid4(), base_generation=1)
    for response in (
        await _receipt(api_client, headers, future),
        await _receipt(api_client, headers, future, abandon=True),
        await _write(api_client, headers, future, target),
    ):
        _conflict(response, "OPERATION_FUTURE_GENERATION")
    assert await _effects(async_engine, op.ticket_id) == (initial, [])
    committed = _ok(await _write(api_client, headers, op, target))
    assert _ok(await _receipt(api_client, headers, future)) == {"status": "UNKNOWN"}
    assert _ok(await _receipt(api_client, headers, future, abandon=True)) == {
        "status": "ABANDONED_SAFE"
    }
    assert (await _fence(api_client, headers, op.ticket_id))["generation"] == "2"
    assert _ok(await _receipt(api_client, headers, op)) == {
        "status": "COMMITTED",
        "response_status": 200,
        "response_body": committed,
    }

    # Simulate a restored database rotating its epoch while the prior success audit
    # survives.
    epoch = uuid4()
    locked = asyncio.Event()
    rotated = asyncio.Event()

    async def pause_after_guard(
        session: AsyncSession, principal: CurrentPrincipal
    ) -> Account:
        account = await guard_actor_write(session, principal)
        locked.set()
        await rotated.wait()
        return account

    monkeypatch.setattr(operation_fence, "guard_actor_write", pause_after_guard)
    async with asyncio.timeout(20), asyncio.TaskGroup() as group:
        replay = group.create_task(_write(api_client, headers, op, target))
        try:
            await locked.wait()
            async with async_engine.begin() as connection:
                await connection.execute(
                    update(OperationEpoch)
                    .where(OperationEpoch.id == 1)
                    .values(epoch=epoch)
                )
        finally:
            rotated.set()
    for response in (
        replay.result(),
        await _receipt(api_client, headers, op),
        await _receipt(api_client, headers, op, abandon=True),
    ):
        _conflict(response, "OPERATION_OLD_EPOCH", "OLD_EPOCH_RESULT_UNKNOWN")
    assert await _fence(api_client, headers, op.ticket_id) == {
        "version": 1,
        "epoch": str(epoch),
        "generation": "0",
    }
    current = replace(op, epoch=epoch)
    assert _ok(await _receipt(api_client, headers, current)) == {"status": "UNKNOWN"}
    assert (
        _ok(await _write(api_client, headers, current, initial))["priority"] == initial
    )
    assert (await _fence(api_client, headers, op.ticket_id))["generation"] == "1"
    assert await _effects(async_engine, op.ticket_id) == (
        initial,
        [op.key, current.key],
    )


async def test_same_operation_uuid_is_independent_for_two_admins(
    api_client: AsyncClient, async_engine: AsyncEngine
) -> None:
    admin, op, initial = await _setup(api_client)
    username = f"admin_{uuid4().hex[:12]}"
    credential = f"Synthetic-{uuid4().hex}aA1!"
    created = await api_client.post(
        "/api/v1/accounts",
        headers=admin,
        json={
            "username": username,
            "pass" + "word": credential,
            "full_name": username,
            "role_code": "ADMIN",
        },
    )
    assert created.status_code == 201, created.text
    login = _ok(
        await api_client.post(
            "/api/v1/auth/login",
            json={"username": username, "pass" + "word": credential},
        )
    )
    second_admin = {"Authorization": f"Bearer {login['access_token']}"}
    second_op = replace(op, owner_account_id=created.json()["id"])
    assert op.owner_account_id != second_op.owner_account_id
    assert op.key != second_op.key

    target = "P2" if initial == "P1" else "P1"
    first = _ok(await _write(api_client, admin, op, target))
    assert first["priority"] == target
    assert (await _fence(api_client, admin, op.ticket_id))["generation"] == "1"
    assert await _fence(api_client, second_admin, op.ticket_id) == {
        "version": 1,
        "epoch": str(op.epoch),
        "generation": "0",
    }
    assert _ok(await _receipt(api_client, second_admin, second_op)) == {
        "status": "UNKNOWN"
    }

    second = _ok(await _write(api_client, second_admin, second_op, initial))
    assert second["priority"] == initial
    for headers, identity, priority, expected in (
        (admin, op, target, first),
        (second_admin, second_op, initial, second),
    ):
        assert (await _fence(api_client, headers, op.ticket_id))["generation"] == "1"
        assert _ok(await _receipt(api_client, headers, identity)) == {
            "status": "COMMITTED",
            "response_status": 200,
            "response_body": expected,
        }
        replay = await _write(api_client, headers, identity, priority)
        assert _ok(replay) == expected
        assert replay.headers["X-Idempotent-Replay"] == "true"
    assert await _effects(async_engine, op.ticket_id) == (
        initial,
        [op.key, second_op.key],
    )
    async with AsyncSession(async_engine) as observer:
        rows = await observer.execute(
            select(
                AuditLog.actor_account_id,
                AuditLog.idempotency_key,
                AuditLog.response_status,
            )
            .where(
                AuditLog.ticket_id == op.ticket_id, AuditLog.action == "TICKET_REGRADED"
            )
            .order_by(AuditLog.id)
        )
        assert rows.tuples().all() == [
            (op.owner_account_id, op.key, 200),
            (second_op.owner_account_id, second_op.key, 200),
        ]


async def test_failure_after_fence_flush_rolls_back_business_audit_and_generation(
    api_client: AsyncClient, async_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    headers, op, initial = await _setup(api_client)
    target = "P2" if initial == "P1" else "P1"
    fence_key = (op.epoch, op.owner_account_id, op.ticket_id)
    advance = operation_fence.advance_generation

    async def fail_after_flush(
        session: AsyncSession, identity: OperationIdentity
    ) -> None:
        assert identity == op
        await advance(session, identity)
        await session.flush()
        priority = await session.scalar(
            select(FaultTicket.priority).where(FaultTicket.id == op.ticket_id)
        )
        assert priority == target
        audit = await session.scalar(
            select(AuditLog).where(
                AuditLog.ticket_id == op.ticket_id, AuditLog.idempotency_key == op.key
            )
        )
        assert audit is not None and audit.response_status == 200
        assert (
            audit.response_body_json is not None
            and audit.response_body_json["priority"] == target
        )
        generation = await session.get(
            TicketOperationFence, fence_key, populate_existing=True
        )
        assert generation is not None and generation.generation == 1
        raise RuntimeError("injected after operation generation flush")

    with monkeypatch.context() as patch:
        patch.setattr(operation_fence, "advance_generation", fail_after_flush)
        with pytest.raises(
            RuntimeError, match="injected after operation generation flush"
        ):
            await _write(api_client, headers, op, target)

    assert await _effects(async_engine, op.ticket_id) == (initial, [])
    async with AsyncSession(async_engine) as observer:
        assert await observer.get(TicketOperationFence, fence_key) is None
        assert (
            await observer.scalar(
                select(AuditLog.id).where(AuditLog.idempotency_key == op.key)
            )
            is None
        )
    assert (await _fence(api_client, headers, op.ticket_id))["generation"] == "0"
    assert _ok(await _receipt(api_client, headers, op)) == {"status": "UNKNOWN"}

    retry = await _write(api_client, headers, op, target)
    committed = _ok(retry)
    assert committed["priority"] == target
    assert "X-Idempotent-Replay" not in retry.headers
    assert _ok(await _receipt(api_client, headers, op)) == {
        "status": "COMMITTED",
        "response_status": 200,
        "response_body": committed,
    }
    assert (await _fence(api_client, headers, op.ticket_id))["generation"] == "1"
    assert await _effects(async_engine, op.ticket_id) == (target, [op.key])
