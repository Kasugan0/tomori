import asyncio
from copy import deepcopy
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import Select

from tomori.api.deps import CurrentPrincipal, RequestContext
from tomori.api.v1 import dispatches as routes
from tomori.models import Account, AuditLog, RepairProcess
from tomori.schemas.dispatch import RepairProcessPatchIn
from tomori.services.dispatch import patch_repair_process
from tomori.services.exceptions import AppError


class Session:
    def __init__(self, accepted: bool = False, active_dispatch_id: int | None = 2) -> None:
        self.repair = SimpleNamespace(
            id=3,
            ticket_id=1,
            dispatch_record_id=2,
            technician_account_id=4,
            electrical_safety_checked=False,
            safety_checklist_json={},
            safety_note="safe",
            root_cause="old cause",
            repair_summary="old summary",
            repair_started_at=None,
            repair_finished_at=None,
        )
        self.ticket = SimpleNamespace(id=1, status="IN_REPAIR")
        self.dispatch = SimpleNamespace(id=2, ticket_id=1)
        self.accepted = accepted
        self.active_dispatch_id = active_dispatch_id
        self.locks: list[str] = []
        self.added: list[object] = []
        self.flush = AsyncMock()
        self.commit = AsyncMock()
        self.refresh = AsyncMock()
        self.execute = AsyncMock(return_value=SimpleNamespace(one_or_none=lambda: (1, 2)))

    async def scalar(self, statement: Select[Any]) -> Any:
        table: str = cast(Any, statement.get_final_froms()[0]).name
        if statement._for_update_arg is not None:
            self.locks.append(table)
        if table == "repair_processes":
            return self.repair
        if table == "fault_tickets":
            return self.ticket
        if table == "dispatch_records":
            return (
                self.dispatch if statement._for_update_arg is not None else self.active_dispatch_id
            )
        if table == "acceptance_records":
            return 9 if self.accepted else None
        raise AssertionError(f"unexpected query: {statement}")

    def add(self, value: object) -> None:
        self.added.append(value)


def patch(session: Session) -> RepairProcess:
    return asyncio.run(
        patch_repair_process(
            cast(AsyncSession, session),
            repair_process_id=3,
            payload=RepairProcessPatchIn(repair_summary="new summary", root_cause="new cause"),
            actor=cast(Account, SimpleNamespace(id=4)),
            actor_role_code="TECHNICIAN",
        )
    )


def test_accepted_repair_rejected_without_mutation() -> None:
    session = Session(accepted=True)
    before = deepcopy(vars(session.repair))
    with pytest.raises(AppError):
        patch(session)
    assert vars(session.repair) == before
    assert session.execute.await_count == 1
    session.flush.assert_not_awaited()
    assert not session.added


def test_other_active_dispatch_rejects_without_mutation() -> None:
    session = Session(active_dispatch_id=8)
    before = deepcopy(vars(session.repair))
    with pytest.raises(AppError):
        patch(session)
    assert vars(session.repair) == before
    session.flush.assert_not_awaited()
    assert not session.added


def test_missing_active_dispatch_rejects_without_mutation() -> None:
    session = Session(active_dispatch_id=None)
    before = deepcopy(vars(session.repair))
    with pytest.raises(AppError):
        patch(session)
    assert vars(session.repair) == before
    session.flush.assert_not_awaited()
    assert not session.added


def test_unaccepted_repair_is_editable_and_locks_in_order() -> None:
    session = Session()
    result = patch(session)
    assert result is cast(object, session.repair)
    assert result.repair_summary == "new summary"
    assert result.root_cause == "new cause"
    assert session.locks == ["fault_tickets", "dispatch_records", "repair_processes"]


def test_route_audit_contains_before_and_after_snapshots(monkeypatch: pytest.MonkeyPatch) -> None:
    session = Session()
    principal = SimpleNamespace(
        account=SimpleNamespace(id=4, username="technician"), role_code="TECHNICIAN"
    )
    ctx = SimpleNamespace(
        request_id="invalid",
        method="PATCH",
        path="/repair-processes/3",
        client_ip=None,
        user_agent=None,
    )

    async def snapshot(_session: AsyncSession, repair: RepairProcess) -> SimpleNamespace:
        data = {"repair_summary": repair.repair_summary, "materials": [{"material_code": "M1"}]}
        return SimpleNamespace(model_dump=lambda **kwargs: deepcopy(data))

    monkeypatch.setattr(routes, "_build_repair_process_out", snapshot)
    asyncio.run(
        routes.patch_repair_process_route(
            3,
            RepairProcessPatchIn(repair_summary="new summary"),
            cast(CurrentPrincipal, principal),
            cast(AsyncSession, session),
            cast(RequestContext, ctx),
        )
    )
    (audit,) = [item for item in session.added if isinstance(item, AuditLog)]
    assert audit.business_snapshot_json is not None
    assert audit.business_snapshot_json["before"]["repair_summary"] == "old summary"
    assert audit.business_snapshot_json["after"]["repair_summary"] == "new summary"
    assert audit.business_snapshot_json["before"]["materials"] == [{"material_code": "M1"}]
    assert audit.business_snapshot_json["after"]["materials"] == [{"material_code": "M1"}]
    assert session.locks == ["fault_tickets", "dispatch_records", "repair_processes"]
    session.commit.assert_awaited_once()
