"""Regression tests for draft audit and evidence write authorization."""

from types import SimpleNamespace
from typing import Any, TypedDict, cast
from unittest.mock import AsyncMock, MagicMock

import pytest

from tomori.api.deps import CurrentPrincipal, RequestContext
from tomori.api.v1 import tickets
from tomori.models.fault_ticket import FaultTicket
from tomori.schemas.ticket import TicketUpdateDraftIn
from tomori.services.exceptions import FORBIDDEN_ROLE, AppError
from tomori.services.request_identity import canonical_audit_request_id


class EvidenceAccessArgs(TypedDict):
    ctx: RequestContext
    principal: CurrentPrincipal
    ticket: FaultTicket
    evidence_type: str


def _context() -> RequestContext:
    return cast(
        RequestContext,
        SimpleNamespace(
            request_id="request-1",
            method="PATCH",
            path="/api/v1/tickets/7",
            client_ip="127.0.0.1",
            user_agent="test",
        ),
    )


def _principal(role: str) -> CurrentPrincipal:
    return cast(
        CurrentPrincipal,
        SimpleNamespace(
            role_code=role, account=SimpleNamespace(id=9, username="actor")
        ),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("changes", "final_type"),
    [
        ({"fault_type": "FLICKERING", "manual_note": "现场确认频闪"}, "FLICKERING"),
        ({"manual_note": "复核备注"}, "OCCLUDED"),
        ({"title": "修改后的标题", "description": None}, "OCCLUDED"),
    ],
)
async def test_draft_updates_record_submitted_fields_in_audit(
    monkeypatch: pytest.MonkeyPatch, changes: dict[str, Any], final_type: str
) -> None:
    ticket = SimpleNamespace(
        id=7, region_id=3, fault_type="OCCLUDED", status="AI_CANDIDATE_PENDING"
    )
    session = MagicMock()
    session.scalar = AsyncMock(return_value=ticket)
    session.flush = AsyncMock()
    session.commit = AsyncMock()
    session.refresh = AsyncMock()
    session.begin_nested = MagicMock()
    transaction = session.begin_nested.return_value
    transaction.__aenter__ = AsyncMock()
    transaction.__aexit__ = AsyncMock(return_value=False)
    actor_guard = AsyncMock()
    monkeypatch.setattr(tickets, "guard_actor_write", actor_guard)
    monkeypatch.setattr(tickets, "ensure_region_scope", AsyncMock())
    monkeypatch.setattr(tickets, "_enrich_ticket_out", AsyncMock(return_value=ticket))
    monkeypatch.setattr(
        "tomori.services.tickets.service._find_active_duplicate_ticket",
        AsyncMock(return_value=None),
    )
    ticket.lighting_point_id = 11
    ticket.report_source = "AI_CANDIDATE"

    principal = _principal("INSPECTOR")
    await tickets.patch_ticket_draft(
        7, TicketUpdateDraftIn(**changes), principal, session, _context()
    )

    actor_guard.assert_awaited_once_with(session, principal)
    audit = session.add.call_args.args[0]
    assert session.add.call_count == 1
    assert audit.action == "TICKET_DRAFT_UPDATED"
    assert audit.ticket_id == 7
    assert audit.actor_account_id == 9
    assert audit.request_id == canonical_audit_request_id("request-1")
    assert audit.business_snapshot_json == {
        "raw_request_id": "request-1",
        "previous_fault_type": "OCCLUDED",
        "fault_type": final_type,
        "changes": changes,
    }
    session.commit.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("role", "status", "evidence_type", "assigned", "allowed", "checks_region"),
    [
        ("ADMIN", "CANCELLED", "REPAIR_PHOTO", None, True, False),
        ("INSPECTOR", "AI_CANDIDATE_PENDING", "INSPECTION_PHOTO", None, True, True),
        ("INSPECTOR", "PENDING_DISPATCH", "ANNOTATED_PHOTO", None, True, True),
        ("INSPECTOR", "PENDING_ACCEPTANCE", "ACCEPTANCE_PHOTO", None, True, True),
        ("TECHNICIAN", "IN_REPAIR", "REPAIR_PHOTO", 12, True, False),
        ("TECHNICIAN", "IN_REPAIR", "REPAIR_PHOTO", None, False, False),
        ("TECHNICIAN", "PENDING_ACCEPTANCE", "REPAIR_PHOTO", 12, False, False),
        ("TECHNICIAN", "IN_REPAIR", "ACCEPTANCE_PHOTO", 12, False, False),
        ("INSPECTOR", "IN_REPAIR", "INSPECTION_PHOTO", None, False, False),
        ("INSPECTOR", "PENDING_DISPATCH", "ACCEPTANCE_PHOTO", None, False, False),
    ],
)
async def test_evidence_write_access_matrix(
    monkeypatch: pytest.MonkeyPatch,
    role: str,
    status: str,
    evidence_type: str,
    assigned: int | None,
    allowed: bool,
    checks_region: bool,
) -> None:
    session = MagicMock()
    session.scalar = AsyncMock(return_value=assigned)
    region_check = AsyncMock()
    monkeypatch.setattr(tickets, "ensure_region_scope", region_check)
    ticket = cast(FaultTicket, SimpleNamespace(id=7, region_id=3, status=status))
    kwargs: EvidenceAccessArgs = {
        "ctx": _context(),
        "principal": _principal(role),
        "ticket": ticket,
        "evidence_type": evidence_type,
    }

    if allowed:
        await tickets._check_evidence_write_access(session, **kwargs)
    else:
        with pytest.raises(AppError):
            await tickets._check_evidence_write_access(session, **kwargs)

    if checks_region:
        region_check.assert_awaited_once()
        assert region_check.await_args is not None
        assert region_check.await_args.kwargs["scope_type"] == "INSPECT"
        assert region_check.await_args.kwargs["region_id"] == 3
    else:
        region_check.assert_not_awaited()
    if (
        role == "TECHNICIAN"
        and status == "IN_REPAIR"
        and evidence_type == "REPAIR_PHOTO"
    ):
        statement = session.scalar.await_args.args[0]
        compiled = statement.compile()
        assert "dispatch_records.status" in str(compiled)
        assert {7, 9, "ACCEPTED"}.issubset(set(compiled.params.values()))
    else:
        session.scalar.assert_not_awaited()


@pytest.mark.asyncio
async def test_inspector_region_denial_is_not_bypassed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = MagicMock()
    denied = AppError(FORBIDDEN_ROLE, "out of region")
    region_check = AsyncMock(side_effect=denied)
    monkeypatch.setattr(tickets, "ensure_region_scope", region_check)
    with pytest.raises(AppError) as exc:
        await tickets._check_evidence_write_access(
            session,
            ctx=_context(),
            principal=_principal("INSPECTOR"),
            ticket=cast(
                FaultTicket,
                SimpleNamespace(id=7, region_id=3, status="PENDING_DISPATCH"),
            ),
            evidence_type="INSPECTION_PHOTO",
        )
    assert exc.value is denied
