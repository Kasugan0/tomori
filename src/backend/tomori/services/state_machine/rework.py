"""返修状态机的入口、合法转移和审计。"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from datetime import datetime
from typing import Any, Final

from sqlalchemy.ext.asyncio import AsyncSession

from tomori.db.types import ensure_utc
from tomori.models.audit_log import AuditLog
from tomori.models.fault_ticket import FaultTicket
from tomori.models.rework_order import ReworkOrder
from tomori.services.exceptions import VALIDATION_ERROR, AppError
from tomori.services.state_machine.support import (
    allowed_from_map,
    assert_transition,
    build_audit_entry,
    get_ticket_location,
)

__all__ = [
    "REWORK_STATES",
    "REWORK_TERMINAL_STATES",
    "REWORK_TRANSITIONS",
    "create_rework_order",
    "transition_rework",
]

REWORK_TERMINAL_STATES: Final[frozenset[str]] = frozenset(
    {"PASSED", "CLOSED_BY_REVIEW", "CANCELLED"}
)
REWORK_TRANSITIONS: Final[dict[str, frozenset[str]]] = {
    "PENDING_DISPATCH": frozenset({"DISPATCHED", "CANCELLED"}),  # C3 + A17 终止
    "IN_MANUAL_REVIEW": frozenset({"CLOSED_BY_REVIEW", "CANCELLED"}),  # C9, C10
    "DISPATCHED": frozenset(
        {"IN_REPAIR", "PENDING_DISPATCH", "IN_MANUAL_REVIEW", "CANCELLED"}
    ),  # C4 + 拒单/超时回退/升级/终止
    "IN_REPAIR": frozenset(
        {"PENDING_ACCEPTANCE", "IN_MANUAL_REVIEW", "CANCELLED"}
    ),  # C5 + 升级/终止
    "PENDING_ACCEPTANCE": frozenset(
        {"PASSED", "IN_MANUAL_REVIEW", "CANCELLED"}
    ),  # C6, C7, C8
    "PASSED": frozenset(),
    "CLOSED_BY_REVIEW": frozenset(),
    "CANCELLED": frozenset(),
}
REWORK_STATES: Final[frozenset[str]] = frozenset(REWORK_TRANSITIONS)

_REVIEW_CLOSING_DECISIONS: Final[frozenset[str]] = frozenset(
    {"APPROVE_REASSIGN", "SPECIAL_CLOSE"}
)
_REWORK_DECISIONS: Final[frozenset[str]] = _REVIEW_CLOSING_DECISIONS | {
    "TERMINATE_CANCEL"
}
_REWORK_ALLOWED_FROM: Final = allowed_from_map(REWORK_TRANSITIONS)


async def create_rework_order(
    session: AsyncSession,
    *,
    rework_no: str,
    source_acceptance_id: int,
    round_no: int,
    reject_reason: str,
    requires_manual_review: bool,
    ticket: FaultTicket | None = None,
    ticket_id: int | None = None,
    region_id: int | None = None,
) -> ReworkOrder:
    """创建并刷新待派工或待人工复核的返修单（C1、C2）。"""
    resolved_ticket_id, resolved_region_id = get_ticket_location(
        ticket, ticket_id, region_id
    )
    if round_no < 1:
        raise AppError(
            VALIDATION_ERROR,
            "返修轮次 round_no 必须 >= 1",
            {"field": "round_no", "round_no": round_no},
        )
    if not reject_reason or not reject_reason.strip():
        raise AppError(
            VALIDATION_ERROR,
            "创建返修单必须提供非空 reject_reason",
            {"field": "reject_reason"},
        )

    initial_status = (
        "IN_MANUAL_REVIEW" if requires_manual_review else "PENDING_DISPATCH"
    )
    rework = ReworkOrder(
        rework_no=rework_no,
        ticket_id=resolved_ticket_id,
        source_acceptance_id=source_acceptance_id,
        round_no=round_no,
        region_id=resolved_region_id,
        status=initial_status,
        reject_reason=reject_reason.strip()[:512],
        requires_manual_review=requires_manual_review,
    )
    session.add(rework)
    await session.flush()
    return rework


def _validate_review_decision(
    to_status: str, decision: str | None, actor_account_id: int | None
) -> None:
    closing_by_review = to_status == "CLOSED_BY_REVIEW"
    if not closing_by_review and decision is None:
        return

    allowed = _REVIEW_CLOSING_DECISIONS if closing_by_review else _REWORK_DECISIONS
    if decision not in allowed:
        message = (
            "CLOSED_BY_REVIEW 必须指定 decision 为 APPROVE_REASSIGN 或 SPECIAL_CLOSE"
            if closing_by_review
            else f"非法的返修人工复核决定: {decision}"
        )
        raise AppError(
            VALIDATION_ERROR, message, {"field": "decision", "decision": decision}
        )
    if actor_account_id is None:
        message = (
            "CLOSED_BY_REVIEW 必须提供裁决管理员账号 actor_account_id"
            if closing_by_review
            else "写入返修人工复核决定时必须提供 actor_account_id"
        )
        raise AppError(VALIDATION_ERROR, message, {"field": "actor_account_id"})


async def transition_rework(
    session: AsyncSession,
    rework: ReworkOrder,
    to_status: str,
    *,
    actor_account_id: int | None = None,
    action: str | None = None,
    decision: str | None = None,
    note: str | None = None,
    now: datetime | None = None,
    request_id: str | uuid.UUID | None = None,
    audit_meta: Mapping[str, Any] | None = None,
    persist_audit: bool = False,
    write_audit: bool | None = None,
) -> AuditLog:
    """应用返修状态转移（C3–C10），并返回审计记录。"""
    from_status = rework.status
    assert_transition(
        entity="rework_orders",
        from_status=from_status,
        to_status=to_status,
        transitions=REWORK_TRANSITIONS,
        allowed_from_map=_REWORK_ALLOWED_FROM,
    )
    _validate_review_decision(to_status, decision, actor_account_id)

    ts = ensure_utc(now)
    if to_status in {"IN_MANUAL_REVIEW", "CLOSED_BY_REVIEW"}:
        rework.requires_manual_review = True
    if to_status in REWORK_TERMINAL_STATES:
        rework.closed_at = ts
    if decision is not None:
        rework.manual_review_decision = decision
        rework.manual_review_decided_by_account_id = actor_account_id
        rework.manual_review_decided_at = ts
    if note is not None:
        rework.manual_review_note = note[:512]
    rework.status = to_status

    resolved_action = action or (
        "MANUAL_REVIEW_RESOLVED"
        if to_status == "CLOSED_BY_REVIEW"
        else f"REWORK_{to_status}"
    )
    audit = build_audit_entry(
        action=resolved_action,
        resource_type="REWORK",
        resource_id=rework.id,
        ticket_id=rework.ticket_id,
        actor_account_id=actor_account_id,
        request_id=request_id,
        snapshot={"from_status": from_status, "to_status": to_status},
        audit_meta=audit_meta,
    )
    should_persist = persist_audit if write_audit is None else write_audit
    if should_persist:
        session.add(audit)
    return audit
