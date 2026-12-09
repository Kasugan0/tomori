"""Offline checks for acceptance service authorization."""

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.engine import Dialect
from sqlalchemy.ext.asyncio import AsyncSession

from tomori.models.acceptance_record import AcceptanceRecord
from tomori.models.account import Account
from tomori.models.fault_ticket import FaultTicket
from tomori.models.repair_process import RepairProcess
from tomori.schemas.operations import AcceptanceSubmitIn
from tomori.services.acceptance import service as rework
from tomori.services.exceptions import FORBIDDEN_REGION_SCOPE, FORBIDDEN_ROLE, AppError

pytestmark = pytest.mark.asyncio
POSTGRESQL_DIALECT = cast(Callable[[], Dialect], postgresql.dialect)()


def _actor() -> Account:
    return Account(id=7, username="inspector")


def _ticket() -> FaultTicket:
    return FaultTicket(
        id=10, region_id=20, status="PENDING_ACCEPTANCE", reporter_account_id=8
    )


@pytest.mark.parametrize("role", ["ADMIN", "TECHNICIAN"])
async def test_role_denied_before_ticket_lookup(role: str) -> None:
    session = MagicMock(spec=AsyncSession)
    session.scalar = AsyncMock()
    with pytest.raises(AppError) as error:
        await rework.submit_acceptance(
            session,
            ticket_id=10,
            payload=AcceptanceSubmitIn(decision="APPROVED"),
            actor=_actor(),
            actor_role_code=role,
        )
    assert error.value.code == FORBIDDEN_ROLE
    session.scalar.assert_not_awaited()
    session.add.assert_not_called()


async def test_missing_scope_denied_after_ticket_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ticket = _ticket()
    session = MagicMock(spec=AsyncSession)
    session.scalar = AsyncMock(return_value=ticket)
    scope = AsyncMock(return_value=None)
    monkeypatch.setattr(rework, "has_valid_region_scope", scope)
    now = datetime(2026, 1, 1, tzinfo=UTC)
    with pytest.raises(AppError) as error:
        await rework.submit_acceptance(
            session,
            ticket_id=10,
            payload=AcceptanceSubmitIn(decision="APPROVED"),
            actor=_actor(),
            actor_role_code="INSPECTOR",
            now=now,
        )
    assert error.value.code == FORBIDDEN_REGION_SCOPE
    assert error.value.details == {"region_id": 20, "required_scope": "INSPECT"}
    assert session.scalar.await_count == 1
    assert session.scalar.await_args is not None
    locked_query = str(
        session.scalar.await_args.args[0].compile(dialect=POSTGRESQL_DIALECT)
    )
    assert locked_query.endswith(" FOR UPDATE"), locked_query
    scope.assert_awaited_once_with(
        session, account_id=7, region_id=20, scope_type="INSPECT", at=now
    )
    session.add.assert_not_called()
    assert ticket.status == "PENDING_ACCEPTANCE"


async def test_valid_acceptance_samples_time_after_ticket_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ticket = _ticket()
    repair = RepairProcess(
        id=30, ticket_id=10, dispatch_record_id=40, technician_account_id=9
    )
    session = MagicMock(spec=AsyncSession)
    session.scalar = AsyncMock(side_effect=[ticket, repair, None, None])

    def assign_acceptance_id() -> None:
        record = session.add.call_args.args[0]
        assert isinstance(record, AcceptanceRecord)
        record.id = 51

    session.flush = AsyncMock(side_effect=assign_acceptance_id)
    events: list[str] = []
    original_scalar = session.scalar.side_effect

    async def scalar(*args: Any, **kwargs: Any) -> Any:
        events.append("query")
        return next(original_scalar)

    session.scalar.side_effect = scalar
    timestamp = datetime(2026, 1, 1, tzinfo=UTC)

    def clock(value: datetime | None = None) -> datetime:
        assert events == ["query"]
        events.append("clock")
        return timestamp

    async def scope(*args: Any, **kwargs: Any) -> object:
        assert events == ["query", "clock"]
        assert kwargs == {
            "account_id": 7,
            "region_id": 20,
            "scope_type": "INSPECT",
            "at": timestamp,
        }
        events.append("scope")
        return object()

    monkeypatch.setattr(rework, "ensure_utc", clock)
    monkeypatch.setattr(rework, "has_valid_region_scope", scope)
    acceptance, result_ticket, active_rework, audits = await rework.submit_acceptance(
        session,
        ticket_id=10,
        payload=AcceptanceSubmitIn(decision="APPROVED"),
        actor=_actor(),
        actor_role_code="INSPECTOR",
    )
    assert events[:3] == ["query", "clock", "scope"]
    statement = session.scalar.await_args_list[0].args[0]
    locked_query = str(statement.compile(dialect=POSTGRESQL_DIALECT))
    assert locked_query.endswith(" FOR UPDATE"), locked_query
    assert acceptance.accepted_at == timestamp
    assert acceptance.inspector_account_id == 7
    assert acceptance.id == 51
    assert result_ticket is ticket and active_rework is None
    assert (ticket.status, ticket.closed_at) == ("CLOSED", timestamp)
    operation, state = audits
    assert (operation.resource_type, operation.resource_id) == ("ACCEPTANCE", 51)
    assert operation.business_snapshot_json == {
        "acceptance_id": 51,
        "repair_process_id": 30,
        "decision": "APPROVED",
    }
    assert (state.resource_type, state.resource_id) == ("FAULT_TICKET", 10)
    assert state.business_snapshot_json == {
        "from_status": "PENDING_ACCEPTANCE",
        "to_status": "CLOSED",
    }
    for row in audits:
        assert (row.action, row.ticket_id) == ("ACCEPTANCE_APPROVED", 10)
        assert (row.actor_account_id, row.actor_username, row.actor_role_code) == (
            7,
            "inspector",
            "INSPECTOR",
        )
