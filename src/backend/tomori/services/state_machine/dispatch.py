"""派工状态机的入口、合法转移和审计。"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal
from typing import Any, Final

from sqlalchemy.ext.asyncio import AsyncSession

from tomori.db.types import ensure_utc
from tomori.models.audit_log import AuditLog
from tomori.models.dispatch_record import DispatchRecord
from tomori.models.fault_ticket import FaultTicket
from tomori.services.exceptions import VALIDATION_ERROR, AppError
from tomori.services.state_machine.support import (
    allowed_from_map,
    assert_transition,
    build_audit_entry,
    get_ticket_location,
    json_safe,
)

__all__ = [
    "DISPATCH_STATES",
    "DISPATCH_TERMINAL_STATES",
    "DISPATCH_TRANSITIONS",
    "create_dispatch_record",
    "transition_dispatch",
]

DISPATCH_TERMINAL_STATES: Final[frozenset[str]] = frozenset(
    {"REJECTED", "COMPLETED", "TIMEOUT_REASSIGNED", "ESCALATED", "CANCELLED"}
)
DISPATCH_TRANSITIONS: Final[dict[str, frozenset[str]]] = {
    # B2, B3, B4, 管理员升级改派 ESCALATED (`API.md` §2.4/§9.2), B7
    "PENDING_ACCEPT": frozenset(
        {"ACCEPTED", "REJECTED", "TIMEOUT_REASSIGNED", "ESCALATED", "CANCELLED"}
    ),
    "ACCEPTED": frozenset({"COMPLETED", "ESCALATED", "CANCELLED"}),  # B5, B6, B7
    "REJECTED": frozenset(),
    "TIMEOUT_REASSIGNED": frozenset(),
    "COMPLETED": frozenset(),
    "ESCALATED": frozenset(),
    "CANCELLED": frozenset(),
}
DISPATCH_STATES: Final[frozenset[str]] = frozenset(DISPATCH_TRANSITIONS)

_DEFAULT_DISPATCH_ACTIONS: Final[dict[tuple[str, str], str]] = {
    ("PENDING_ACCEPT", "ACCEPTED"): "DISPATCH_ACCEPTED",
    ("PENDING_ACCEPT", "REJECTED"): "DISPATCH_REJECTED",
    ("PENDING_ACCEPT", "TIMEOUT_REASSIGNED"): "DISPATCH_TIMEOUT_REASSIGNED",
    ("PENDING_ACCEPT", "ESCALATED"): "DISPATCH_ESCALATED",
    ("PENDING_ACCEPT", "CANCELLED"): "DISPATCH_CANCELLED",
    ("ACCEPTED", "COMPLETED"): "REPAIR_COMPLETED",
    ("ACCEPTED", "ESCALATED"): "DISPATCH_ESCALATED",
    ("ACCEPTED", "CANCELLED"): "DISPATCH_CANCELLED",
}
_DISPATCH_ALLOWED_FROM: Final = allowed_from_map(DISPATCH_TRANSITIONS)


async def create_dispatch_record(
    session: AsyncSession,
    *,
    technician_account_id: int,
    scope_authorization_id: int,
    dispatched_by_account_id: int,
    dispatch_mode: str,
    accept_deadline_at: datetime,
    ticket: FaultTicket | None = None,
    ticket_id: int | None = None,
    region_id: int | None = None,
    rework_order_id: int | None = None,
    recommend_score: Decimal | None = None,
    candidate_snapshot_json: dict[str, Any] | None = None,
    dispatched_at: datetime | None = None,
) -> DispatchRecord:
    """创建并刷新 PENDING_ACCEPT 派工记录（B1）。"""
    resolved_ticket_id, resolved_region_id = get_ticket_location(
        ticket, ticket_id, region_id
    )
    if dispatch_mode not in {"MANUAL", "AUTO_RECOMMENDED", "REASSIGN"}:
        raise AppError(
            VALIDATION_ERROR,
            f"不支持的派工模式: {dispatch_mode}",
            {"field": "dispatch_mode", "dispatch_mode": dispatch_mode},
        )

    ts = ensure_utc(dispatched_at)
    record = DispatchRecord(
        ticket_id=resolved_ticket_id,
        rework_order_id=rework_order_id,
        region_id=resolved_region_id,
        technician_account_id=technician_account_id,
        scope_authorization_id=scope_authorization_id,
        dispatched_by_account_id=dispatched_by_account_id,
        dispatch_mode=dispatch_mode,
        status="PENDING_ACCEPT",
        recommend_score=recommend_score,
        candidate_snapshot_json=(
            json_safe(candidate_snapshot_json)
            if candidate_snapshot_json is not None
            else None
        ),
        dispatched_at=ts,
        accept_deadline_at=ensure_utc(accept_deadline_at),
    )
    session.add(record)
    await session.flush()
    return record


def _dispatch_reason(
    to_status: str,
    reason: str | None,
    reject_reason: str | None,
    escalate_reason: str | None,
) -> str | None:
    if to_status == "REJECTED":
        resolved = reject_reason if reject_reason is not None else reason
        field = "reject_reason"
        message = "派工拒单 (REJECTED) 必须提供非空拒单原因"
    elif to_status in {"ESCALATED", "TIMEOUT_REASSIGNED"}:
        resolved = escalate_reason if escalate_reason is not None else reason
        if to_status == "TIMEOUT_REASSIGNED":
            return resolved
        field = "escalate_reason"
        message = "派工升级 (ESCALATED) 必须提供非空升级原因"
    else:
        return None

    if not resolved or not resolved.strip():
        raise AppError(VALIDATION_ERROR, message, {"field": field})
    return resolved


def _apply_dispatch_status(
    dispatch: DispatchRecord, to_status: str, ts: datetime, reason: str | None
) -> None:
    if to_status in {"ACCEPTED", "COMPLETED"}:
        dispatch.accepted_at = dispatch.accepted_at or ts
        dispatch.completed_at = ts if to_status == "COMPLETED" else None
    elif to_status in DISPATCH_TERMINAL_STATES:
        if to_status == "REJECTED":
            assert reason is not None
            dispatch.rejected_at = ts
            dispatch.reject_reason = reason.strip()[:256]
        elif to_status in {"ESCALATED", "TIMEOUT_REASSIGNED"}:
            dispatch.escalated_at = ts
            stripped_reason = reason.strip() if reason else ""
            if stripped_reason:
                dispatch.escalate_reason = stripped_reason[:256]
        elif to_status == "CANCELLED":
            dispatch.cancelled_at = ts
        dispatch.accepted_at = None
        dispatch.completed_at = None
    dispatch.status = to_status


async def transition_dispatch(
    session: AsyncSession,
    dispatch: DispatchRecord,
    to_status: str,
    *,
    actor_account_id: int | None = None,
    action: str | None = None,
    reason: str | None = None,
    reject_reason: str | None = None,
    escalate_reason: str | None = None,
    now: datetime | None = None,
    request_id: str | uuid.UUID | None = None,
    audit_meta: Mapping[str, Any] | None = None,
    persist_audit: bool = False,
    write_audit: bool | None = None,
) -> AuditLog:
    """应用派工状态转移（B2–B7），并返回审计记录。"""
    from_status = dispatch.status
    assert_transition(
        entity="dispatch_records",
        from_status=from_status,
        to_status=to_status,
        transitions=DISPATCH_TRANSITIONS,
        allowed_from_map=_DISPATCH_ALLOWED_FROM,
    )
    resolved_reason = _dispatch_reason(
        to_status, reason, reject_reason, escalate_reason
    )
    ts = ensure_utc(now)
    previous_accepted_at = dispatch.accepted_at
    _apply_dispatch_status(dispatch, to_status, ts, resolved_reason)

    snapshot: dict[str, Any] = {"from_status": from_status, "to_status": to_status}
    if previous_accepted_at is not None and dispatch.accepted_at is None:
        snapshot["previous_accepted_at"] = previous_accepted_at.isoformat()

    resolved_action = action or _DEFAULT_DISPATCH_ACTIONS.get(
        (from_status, to_status), f"DISPATCH_{to_status}"
    )
    audit = build_audit_entry(
        action=resolved_action,
        resource_type="DISPATCH",
        resource_id=dispatch.id,
        ticket_id=dispatch.ticket_id,
        actor_account_id=actor_account_id,
        request_id=request_id,
        snapshot=snapshot,
        audit_meta=audit_meta,
    )
    should_persist = persist_audit if write_audit is None else write_audit
    if should_persist:
        session.add(audit)
    return audit
