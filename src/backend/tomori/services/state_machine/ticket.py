"""Create and transition fault tickets with their audit and notification writes."""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from decimal import Decimal
from typing import Any, Final

from sqlalchemy.ext.asyncio import AsyncSession

from tomori.db.types import ensure_utc
from tomori.models.audit_log import AuditLog
from tomori.models.fault_ticket import FaultTicket
from tomori.services.exceptions import (
    INVALID_STATE_TRANSITION,
    VALIDATION_ERROR,
    AppError,
)
from tomori.services.state_machine.notification import enqueue_notifications
from tomori.services.state_machine.support import (
    allowed_from_map,
    assert_transition,
    build_audit_entry,
)

TICKET_INITIAL_STATES: Final[frozenset[str]] = frozenset(
    {"AI_CANDIDATE_PENDING", "PENDING_DISPATCH"}
)
TICKET_TERMINAL_STATES: Final[frozenset[str]] = frozenset({"CLOSED", "CANCELLED"})
TICKET_TRANSITIONS: Final[dict[str, frozenset[str]]] = {
    "AI_CANDIDATE_PENDING": frozenset({"PENDING_DISPATCH", "CANCELLED"}),  # A3, A4
    "PENDING_DISPATCH": frozenset({"DISPATCHED", "CANCELLED"}),  # A6, A5
    "DISPATCHED": frozenset(
        {"IN_REPAIR", "PENDING_DISPATCH", "MANUAL_REVIEW"}
    ),  # A7, A8/B4
    "IN_REPAIR": frozenset(
        {"PENDING_ACCEPTANCE", "MANUAL_REVIEW"}
    ),  # A9, A10 (禁直入返修 MUT-09)
    "PENDING_ACCEPTANCE": frozenset(
        {"CLOSED", "REWORK_PENDING_DISPATCH", "MANUAL_REVIEW"}
    ),  # A11, A12, A13
    "REWORK_PENDING_DISPATCH": frozenset({"DISPATCHED"}),  # A14
    "MANUAL_REVIEW": frozenset(
        {"PENDING_DISPATCH", "CLOSED", "CANCELLED"}
    ),  # A15, A16, A17
    "CLOSED": frozenset(),
    "CANCELLED": frozenset(),
}
TICKET_STATES: Final[frozenset[str]] = frozenset(TICKET_TRANSITIONS.keys())

_DEFAULT_TICKET_ACTIONS: Final[dict[tuple[str, str], str]] = {
    ("AI_CANDIDATE_PENDING", "PENDING_DISPATCH"): "TICKET_CONFIRMED",
    ("AI_CANDIDATE_PENDING", "CANCELLED"): "TICKET_CANCELLED",
    ("PENDING_DISPATCH", "CANCELLED"): "TICKET_CANCELLED",
    ("PENDING_DISPATCH", "DISPATCHED"): "TICKET_DISPATCHED",
    ("DISPATCHED", "IN_REPAIR"): "DISPATCH_ACCEPTED",
    ("DISPATCHED", "PENDING_DISPATCH"): "DISPATCH_REJECTED",
    ("DISPATCHED", "MANUAL_REVIEW"): "DISPATCH_REJECTED",
    ("IN_REPAIR", "PENDING_ACCEPTANCE"): "REPAIR_COMPLETED",
    ("IN_REPAIR", "MANUAL_REVIEW"): "DISPATCH_ESCALATED",
    ("PENDING_ACCEPTANCE", "CLOSED"): "ACCEPTANCE_APPROVED",
    ("PENDING_ACCEPTANCE", "REWORK_PENDING_DISPATCH"): "ACCEPTANCE_REJECTED",
    ("PENDING_ACCEPTANCE", "MANUAL_REVIEW"): "ACCEPTANCE_REJECTED",
    ("REWORK_PENDING_DISPATCH", "DISPATCHED"): "TICKET_DISPATCHED",
    ("MANUAL_REVIEW", "PENDING_DISPATCH"): "MANUAL_REVIEW_RESOLVED",
    ("MANUAL_REVIEW", "CLOSED"): "MANUAL_REVIEW_RESOLVED",
    ("MANUAL_REVIEW", "CANCELLED"): "MANUAL_REVIEW_RESOLVED",
}

_TICKET_ALLOWED_FROM: Final = allowed_from_map(TICKET_TRANSITIONS)
_AI_FORBIDDEN_FAULT_TYPES: Final = frozenset({"FLICKERING", "ELECTRIC_HAZARD"})


def ticket_deep_link(ticket_id: int) -> str:
    """工单详情前端路由唯一事实源。

    对齐 `src/frontend/src/router/index.ts` 的 `tickets/:ticketId` 路由。
    """
    return f"/tickets/{ticket_id}"


def _validate_initial_ticket(status: str, report_source: str, fault_type: str) -> None:
    if status not in TICKET_INITIAL_STATES:
        raise AppError(
            INVALID_STATE_TRANSITION,
            f"新建工单初始状态非法: {status}",
            {
                "entity": "fault_tickets",
                "from_status": None,
                "to_status": status,
                "allowed_to": sorted(TICKET_INITIAL_STATES),
                "allowed_from": [],
            },
        )
    if report_source == "AI_CANDIDATE" and fault_type in _AI_FORBIDDEN_FAULT_TYPES:
        raise AppError(
            VALIDATION_ERROR,
            "AI 候选来源工单不允许直接标记为 FLICKERING 或 ELECTRIC_HAZARD",
            {"report_source": report_source, "fault_type": fault_type},
        )


def _creation_audits(
    ticket: FaultTicket,
    action: str,
    extra_actions: Sequence[str],
    *,
    snapshot: dict[str, Any],
    actor_account_id: int,
    actor_username: str | None,
    actor_role_code: str | None,
    idempotency_key: str | None,
    audit_meta: Mapping[str, Any] | None,
) -> list[AuditLog]:
    """Only the primary audit may claim the request's idempotency key."""

    def entry(
        name: str, key: str | None, metadata: Mapping[str, Any] | None
    ) -> AuditLog:
        return build_audit_entry(
            action=name,
            resource_type="FAULT_TICKET",
            resource_id=ticket.id,
            ticket_id=ticket.id,
            actor_account_id=actor_account_id,
            actor_username=actor_username,
            actor_role_code=actor_role_code,
            idempotency_key=key,
            snapshot=snapshot,
            audit_meta=metadata,
        )

    audits = [entry(action, idempotency_key, audit_meta)]
    for extra in extra_actions:
        audits.append(
            entry(extra, None, {**(audit_meta or {}), "idempotency_key": None})
        )
    return audits


async def create_ticket_record(
    session: AsyncSession,
    *,
    ticket_no: str,
    region_id: int,
    lighting_point_id: int,
    report_source: str,
    fault_type: str,
    title: str,
    reporter_account_id: int,
    initial_status: str,
    facility_asset_id: int | None = None,
    description: str | None = None,
    priority: str | None = None,
    grading_snapshot_json: dict[str, Any] | None = None,
    confirmed_by_inspector: bool = False,
    confirmed_by_inspector_id: int | None = None,
    confirmed_at: datetime | None = None,
    ai_suggestion_json: dict[str, Any] | None = None,
    ai_max_confidence: Decimal | None = None,
    response_deadline_at: datetime | None = None,
    repair_deadline_at: datetime | None = None,
    actor_account_id: int | None = None,
    actor_username: str | None = None,
    actor_role_code: str | None = None,
    action: str | None = None,
    extra_actions: Sequence[str] = (),
    idempotency_key: str | None = None,
    audit_meta: Mapping[str, Any] | None = None,
    notify: Iterable[tuple[str, Sequence[int]]] = (),
    persist_audit: bool = True,
    write_audit: bool | None = None,
    now: datetime | None = None,
) -> tuple[FaultTicket, list[AuditLog]]:
    _validate_initial_ticket(initial_status, report_source, fault_type)

    ts = ensure_utc(now)
    effective_actor = (
        actor_account_id if actor_account_id is not None else reporter_account_id
    )

    is_candidate = initial_status == "AI_CANDIDATE_PENDING"
    confirmer_id = None
    confirmation_time = None
    if not is_candidate:
        confirmer_id = (
            confirmed_by_inspector_id
            if confirmed_by_inspector_id is not None
            else effective_actor
        )
        confirmation_time = ensure_utc(confirmed_at) if confirmed_at is not None else ts

    _ = confirmed_by_inspector
    ticket = FaultTicket(
        ticket_no=ticket_no,
        region_id=region_id,
        lighting_point_id=lighting_point_id,
        facility_asset_id=facility_asset_id,
        report_source=report_source,
        fault_type=fault_type,
        title=title,
        description=description,
        status=initial_status,
        priority=priority,
        grading_score=None,
        grading_snapshot_json=grading_snapshot_json,
        reporter_account_id=reporter_account_id,
        confirmed_by_inspector=not is_candidate,
        confirmed_by_inspector_id=confirmer_id,
        confirmed_at=confirmation_time,
        ai_suggestion_json=ai_suggestion_json,
        ai_max_confidence=ai_max_confidence,
        response_deadline_at=(
            ensure_utc(response_deadline_at)
            if response_deadline_at is not None
            else None
        ),
        repair_deadline_at=(
            ensure_utc(repair_deadline_at) if repair_deadline_at is not None else None
        ),
    )
    session.add(ticket)
    await session.flush()

    audits = _creation_audits(
        ticket,
        action or ("AI_CANDIDATE_GENERATED" if is_candidate else "TICKET_CREATED"),
        extra_actions,
        snapshot={"to_status": initial_status, "priority": priority},
        actor_account_id=effective_actor,
        actor_username=actor_username,
        actor_role_code=actor_role_code,
        idempotency_key=idempotency_key,
        audit_meta=audit_meta,
    )
    should_persist = persist_audit if write_audit is None else write_audit
    if should_persist:
        for audit_row in audits:
            session.add(audit_row)

    if notify:
        enqueue_notifications(
            session,
            notify=notify,
            title=f"工单 {ticket.ticket_no}: {ticket.title}",
            body=f"工单 {ticket.ticket_no} 已创建，当前状态 {initial_status}。",
            related_ticket_id=ticket.id,
            payload_json={
                "ticket_id": ticket.id,
                "deep_link": ticket_deep_link(ticket.id),
            },
        )

    return ticket, audits


def _required_reason(value: str | None, field: str, message: str) -> str:
    reason = (value or "").strip()
    if not reason:
        raise AppError(VALIDATION_ERROR, message, {"field": field})
    return reason[:256]


def _apply_ticket_transition(
    ticket: FaultTicket,
    from_status: str,
    to_status: str,
    *,
    actor_account_id: int | None,
    confirmed_by_inspector_id: int | None,
    confirmed_at: datetime | None,
    manual_review_reason: str | None,
    cancel_reason: str | None,
    cancelled_by_account_id: int | None,
    now: datetime | None,
) -> None:
    if to_status == "CANCELLED":
        reason = _required_reason(
            cancel_reason if cancel_reason is not None else ticket.cancel_reason,
            "cancel_reason",
            "撤销工单 (CANCELLED) 必须提供非空 cancel_reason",
        )
        cancelled_by = cancelled_by_account_id
        if cancelled_by is None:
            cancelled_by = (
                actor_account_id
                if actor_account_id is not None
                else ticket.reporter_account_id
            )
        if cancelled_by is None:
            raise AppError(
                VALIDATION_ERROR,
                "撤销工单必须指定有效 cancelled_by_account_id",
                {"field": "cancelled_by_account_id"},
            )
        ts = ensure_utc(now)
        ticket.cancel_reason = reason
        ticket.cancelled_by_account_id = cancelled_by
        ticket.cancelled_at = ts
    elif to_status == "MANUAL_REVIEW":
        reason = _required_reason(
            manual_review_reason
            if manual_review_reason is not None
            else ticket.manual_review_reason,
            "manual_review_reason",
            "流转至 MANUAL_REVIEW 状态必须提供非空 manual_review_reason",
        )
        ensure_utc(now)
        ticket.manual_review_reason = reason
    else:
        ts = ensure_utc(now)
        if from_status == "AI_CANDIDATE_PENDING" and not ticket.confirmed_by_inspector:
            confirmer = confirmed_by_inspector_id
            if confirmer is None:
                confirmer = (
                    actor_account_id
                    if actor_account_id is not None
                    else ticket.reporter_account_id
                )
            ticket.confirmed_by_inspector = True
            ticket.confirmed_by_inspector_id = confirmer
            ticket.confirmed_at = (
                ensure_utc(confirmed_at) if confirmed_at is not None else ts
            )
        if to_status == "CLOSED":
            ticket.closed_at = ts
            ticket.manual_review_reason = None
        elif from_status == "MANUAL_REVIEW" and to_status == "PENDING_DISPATCH":
            ticket.manual_review_reason = None
    ticket.status = to_status


async def transition_ticket(
    session: AsyncSession,
    ticket: FaultTicket,
    to_status: str,
    *,
    actor_account_id: int | None = None,
    action: str | None = None,
    actor_username: str | None = None,
    actor_role_code: str | None = None,
    confirmed_by_inspector_id: int | None = None,
    confirmed_at: datetime | None = None,
    manual_review_reason: str | None = None,
    cancel_reason: str | None = None,
    cancelled_by_account_id: int | None = None,
    now: datetime | None = None,
    snapshot_extra: dict[str, Any] | None = None,
    idempotency_key: str | None = None,
    request_id: str | uuid.UUID | None = None,
    audit_meta: Mapping[str, Any] | None = None,
    notify: Iterable[tuple[str, Sequence[int]]] = (),
    persist_audit: bool = True,
    write_audit: bool | None = None,
) -> AuditLog:
    from_status = ticket.status
    assert_transition(
        entity="fault_tickets",
        from_status=from_status,
        to_status=to_status,
        transitions=TICKET_TRANSITIONS,
        allowed_from_map=_TICKET_ALLOWED_FROM,
    )

    if (
        ticket.report_source == "AI_CANDIDATE"
        and ticket.fault_type in _AI_FORBIDDEN_FAULT_TYPES
    ):
        raise AppError(
            VALIDATION_ERROR,
            "AI 候选来源工单改判为闪烁或电气隐患时必须变更为人工来源",
            {"report_source": ticket.report_source, "fault_type": ticket.fault_type},
        )

    _apply_ticket_transition(
        ticket,
        from_status,
        to_status,
        actor_account_id=actor_account_id,
        confirmed_by_inspector_id=confirmed_by_inspector_id,
        confirmed_at=confirmed_at,
        manual_review_reason=manual_review_reason,
        cancel_reason=cancel_reason,
        cancelled_by_account_id=cancelled_by_account_id,
        now=now,
    )

    snapshot: dict[str, Any] = {"from_status": from_status, "to_status": to_status}
    if snapshot_extra:
        snapshot.update(snapshot_extra)

    resolved_action = action or _DEFAULT_TICKET_ACTIONS.get(
        (from_status, to_status),
        f"TICKET_{to_status}",
    )
    audit = build_audit_entry(
        action=resolved_action,
        resource_type="FAULT_TICKET",
        resource_id=ticket.id,
        ticket_id=ticket.id,
        actor_account_id=actor_account_id,
        actor_username=actor_username,
        actor_role_code=actor_role_code,
        request_id=request_id,
        idempotency_key=idempotency_key,
        snapshot=snapshot,
        audit_meta=audit_meta,
    )
    should_persist = persist_audit if write_audit is None else write_audit
    if should_persist:
        session.add(audit)

    if notify:
        enqueue_notifications(
            session,
            notify=notify,
            title=f"工单 {ticket.ticket_no} 状态更新 ({to_status})",
            body=f"工单 {ticket.ticket_no} 已由 {from_status} 流转至 {to_status}。",
            related_ticket_id=ticket.id,
            payload_json={
                "ticket_id": ticket.id,
                "from_status": from_status,
                "to_status": to_status,
                "deep_link": ticket_deep_link(ticket.id),
            },
        )

    return audit
