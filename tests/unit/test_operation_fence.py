from __future__ import annotations

from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest

from tomori.api import operation_fence as fence
from tomori.api.idempotency import IdempotentOutcome
from tomori.models.operation_fence import TicketOperationFence
from tomori.services.exceptions import OPERATION_FUTURE_GENERATION, AppError


def identity(base: int = 0) -> fence.OperationIdentity:
    return fence.OperationIdentity(
        epoch=UUID("00000000-0000-0000-0000-000000000001"),
        owner_account_id=1,
        ticket_id=2,
        kind="confirm",
        operation_id=UUID("00000000-0000-0000-0000-000000000002"),
        base_generation=base,
    )


def test_operation_key_vector_and_integer_bounds() -> None:
    assert identity().key == "77ff1aa3930344f69b98609ffd1b6b314e7d149e38a1ea72ccb7646ac0d7db79"
    assert fence.parse_decimal("9223372036854775806", maximum=fence.MAX_GENERATION - 1) == 2**63 - 2
    for value in ("01", "-1", "+1", "1e2", "9223372036854775807", "9" * 5000):
        with pytest.raises(AppError):
            fence.parse_decimal(value, maximum=fence.MAX_GENERATION - 1)
    with pytest.raises(AppError):
        fence.parse_uuid("00000000-0000-0000-0000-00000000000A")


@pytest.mark.asyncio
async def test_abandon_receipt_requires_successful_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = Mock(
        scalar=AsyncMock(return_value=object()),
        commit=AsyncMock(),
        rollback=AsyncMock(),
    )
    monkeypatch.setattr(fence, "lock_operation", AsyncMock())
    monkeypatch.setattr(fence, "find_success", AsyncMock(return_value=None))
    monkeypatch.setattr(fence, "check_ticket_read_access", AsyncMock())
    monkeypatch.setattr(fence, "generation", AsyncMock(return_value=0))
    advance = AsyncMock()
    monkeypatch.setattr(fence, "advance_generation", advance)
    principal = Mock()
    ctx = Mock()
    result = await fence.operation_result(session, identity(), principal, ctx, abandon=True)
    assert result == {"status": "ABANDONED_SAFE"}
    advance.assert_awaited_once()
    session.commit.assert_awaited_once()
    session.commit.side_effect = RuntimeError("commit failed")
    with pytest.raises(RuntimeError, match="commit failed"):
        await fence.operation_result(session, identity(), principal, ctx, abandon=True)
    session.rollback.assert_awaited_once()


@pytest.mark.asyncio
async def test_missing_audit_after_advance_is_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = Mock(
        scalar=AsyncMock(return_value=object()),
        commit=AsyncMock(),
        rollback=AsyncMock(),
    )
    monkeypatch.setattr(fence, "lock_operation", AsyncMock())
    monkeypatch.setattr(fence, "find_success", AsyncMock(return_value=None))
    monkeypatch.setattr(fence, "check_ticket_read_access", AsyncMock())
    monkeypatch.setattr(fence, "generation", AsyncMock(return_value=1))
    advance = AsyncMock()
    monkeypatch.setattr(fence, "advance_generation", advance)
    result = await fence.operation_result(
        session,
        identity(),
        Mock(),
        Mock(),
        abandon=True,
    )
    assert result == {"status": "FENCED_RESULT_UNKNOWN"}
    advance.assert_not_awaited()


@pytest.mark.asyncio
async def test_success_audit_and_generation_share_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = Mock(add=AsyncMock(), flush=AsyncMock(), commit=AsyncMock(), rollback=AsyncMock())
    session.add = Mock()
    monkeypatch.setattr(fence, "lock_operation", AsyncMock())
    monkeypatch.setattr(fence, "find_success", AsyncMock(return_value=None))
    monkeypatch.setattr(fence, "require_operation_role", AsyncMock())
    monkeypatch.setattr(fence, "generation", AsyncMock(return_value=0))
    advance = AsyncMock()
    monkeypatch.setattr(fence, "advance_generation", advance)
    principal = Mock(account=Mock(id=1, username="u"), role_code="INSPECTOR")
    ctx = Mock(
        request_id="00000000-0000-0000-0000-000000000003",
        client_ip=None,
        user_agent=None,
    )
    handler = AsyncMock(
        return_value=IdempotentOutcome(
            status_code=200,
            body={"id": 2},
            action="CONFIRM",
            resource_type="FAULT_TICKET",
            ticket_id=2,
        )
    )
    result = await fence.run_fenced(
        session,
        identity(),
        principal,
        ctx,
        payload_hash="a" * 64,
        allowed_roles=("INSPECTOR",),
        handler=handler,
    )
    assert result.status_code == 200
    assert session.add.call_count == 1
    advance.assert_awaited_once()
    session.flush.assert_awaited_once()
    session.commit.assert_awaited_once()
    session.rollback.assert_not_awaited()


@pytest.mark.asyncio
async def test_future_generation_does_not_run_handler(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = Mock(commit=AsyncMock(), rollback=AsyncMock())
    monkeypatch.setattr(fence, "lock_operation", AsyncMock())
    monkeypatch.setattr(fence, "find_success", AsyncMock(return_value=None))
    monkeypatch.setattr(fence, "require_operation_role", AsyncMock())
    monkeypatch.setattr(fence, "generation", AsyncMock(return_value=0))
    handler = AsyncMock()
    with pytest.raises(AppError) as exc:
        await fence.run_fenced(
            session,
            identity(base=1),
            Mock(),
            Mock(),
            payload_hash="a" * 64,
            allowed_roles=("INSPECTOR",),
            handler=handler,
        )
    assert exc.value.code == OPERATION_FUTURE_GENERATION
    assert exc.value.details is None
    handler.assert_not_awaited()
    session.commit.assert_not_awaited()
    session.rollback.assert_awaited_once()


@pytest.mark.asyncio
async def test_generation_advance_refreshes_cached_fence() -> None:
    row = Mock(generation=1)
    session = Mock(get=AsyncMock(return_value=row))
    operation = identity(base=1)
    await fence.advance_generation(session, operation)
    session.get.assert_awaited_once_with(
        TicketOperationFence,
        (operation.epoch, operation.owner_account_id, operation.ticket_id),
        populate_existing=True,
    )
    assert row.generation == 2
