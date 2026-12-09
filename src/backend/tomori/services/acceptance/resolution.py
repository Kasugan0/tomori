"""处理人工复核裁决及其派工、返修与审计记录。"""

from __future__ import annotations

from datetime import datetime
from typing import Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tomori.db.types import ensure_utc
from tomori.models.account import Account
from tomori.models.audit_log import AuditLog
from tomori.models.dispatch_record import DispatchRecord
from tomori.models.fault_evidence import FaultEvidence
from tomori.models.fault_ticket import FaultTicket
from tomori.models.rework_order import ReworkOrder
from tomori.schemas.common import ReviewResolution
from tomori.schemas.operations import ReviewResolveIn
from tomori.services.acceptance.records import lock_active_rework
from tomori.services.exceptions import (
    INVALID_STATE_TRANSITION,
    VALIDATION_ERROR,
    AppError,
)
from tomori.services.state_machine.dispatch import transition_dispatch
from tomori.services.state_machine.recipients import list_region_admin_ids
from tomori.services.state_machine.rework import transition_rework
from tomori.services.state_machine.support import build_audit_entry
from tomori.services.state_machine.ticket import transition_ticket

_REVIEW_OUTCOMES: Final[dict[ReviewResolution, tuple[str, str]]] = {
    "APPROVE_REASSIGN": ("PENDING_DISPATCH", "TICKET_CONFIRMED"),
    "SPECIAL_CLOSE": ("CLOSED", "TICKET_CLOSED"),
    "TERMINATE_CANCEL": ("CANCELLED", "TICKET_CANCELLED"),
}


def _validate_review(ticket: FaultTicket, payload: ReviewResolveIn) -> str:
    if ticket.status != "MANUAL_REVIEW":
        raise AppError(
            INVALID_STATE_TRANSITION,
            f"仅 MANUAL_REVIEW 状态的工单允许人工复核裁决（当前为 {ticket.status}）",
            {
                "entity": "fault_tickets",
                "from_status": ticket.status,
                "allowed_from": ["MANUAL_REVIEW"],
            },
        )

    reason = payload.reason.strip()
    if not reason:
        raise AppError(
            VALIDATION_ERROR, "人工复核裁决理由 reason 不能为空白", {"field": "reason"}
        )
    if payload.resolution == "SPECIAL_CLOSE" and len(reason) < 10:
        raise AppError(
            VALIDATION_ERROR,
            "特批关单 (SPECIAL_CLOSE) 理由长度不少于 10 个字符",
            {"field": "reason", "min_length": 10, "actual_length": len(reason)},
        )
    return reason


async def _cancel_lingering_dispatches(
    session: AsyncSession,
    *,
    ticket_id: int,
    actor: Account,
    reason: str,
    now: datetime,
) -> list[AuditLog]:
    dispatches = (
        await session.scalars(
            select(DispatchRecord)
            .where(
                DispatchRecord.ticket_id == ticket_id,
                DispatchRecord.status.in_(("PENDING_ACCEPT", "ACCEPTED")),
            )
            .with_for_update()
        )
    ).all()
    audits = []
    for dispatch in dispatches:
        audit = await transition_dispatch(
            session,
            dispatch,
            to_status="CANCELLED",
            actor_account_id=actor.id,
            action="DISPATCH_CANCELLED",
            reason=reason,
            now=now,
            persist_audit=False,
        )
        audits.append(audit)
    if dispatches:
        await session.flush()
    return audits


async def _validate_urge_details(
    session: AsyncSession,
    *,
    ticket_id: int,
    payload: ReviewResolveIn,
) -> tuple[str, list[int]]:
    evidence_ids = list(dict.fromkeys(payload.urge_evidence_ids))
    urged_unit = (payload.urged_unit or "").strip()
    evidence = (
        await session.scalars(
            select(FaultEvidence).where(FaultEvidence.id.in_(evidence_ids))
        )
    ).all()
    if len(evidence) != len(evidence_ids) or any(
        row.ticket_id != ticket_id for row in evidence
    ):
        raise AppError(
            VALIDATION_ERROR,
            "urge_evidence_ids 必须引用本工单已上传的证据",
            {
                "field": "urge_evidence_ids",
                "urge_evidence_ids": payload.urge_evidence_ids,
            },
        )
    return urged_unit, evidence_ids


async def _resolve_rework(
    session: AsyncSession,
    rework: ReworkOrder | None,
    *,
    resolution: ReviewResolution,
    actor: Account,
    reason: str,
    now: datetime,
) -> AuditLog | None:
    if rework is None or rework.status != "IN_MANUAL_REVIEW":
        return None

    return await transition_rework(
        session,
        rework,
        to_status="CANCELLED"
        if resolution == "TERMINATE_CANCEL"
        else "CLOSED_BY_REVIEW",
        actor_account_id=actor.id,
        action="MANUAL_REVIEW_RESOLVED",
        decision=resolution,
        note=reason,
        now=now,
        persist_audit=False,
    )


async def resolve_review(
    session: AsyncSession,
    *,
    target_ticket: FaultTicket,
    payload: ReviewResolveIn,
    actor: Account,
    actor_role_code: str,
    now: datetime,
) -> tuple[FaultTicket, list[AuditLog]]:
    """裁决已锁定工单的人工复核，返回更新后的工单及主审计在前的记录。"""
    reason = _validate_review(target_ticket, payload)
    active_rework = await lock_active_rework(session, target_ticket.id)
    extra_audits = await _cancel_lingering_dispatches(
        session, ticket_id=target_ticket.id, actor=actor, reason=reason, now=now
    )
    region_admin_ids = await list_region_admin_ids(session, target_ticket.region_id)

    resolution = payload.resolution
    if resolution not in ("APPROVE_REASSIGN", "SPECIAL_CLOSE"):
        resolution = "TERMINATE_CANCEL"
    urge_evidence = (
        await _validate_urge_details(
            session, ticket_id=target_ticket.id, payload=payload
        )
        if resolution == "SPECIAL_CLOSE"
        else None
    )
    rework_audit = await _resolve_rework(
        session,
        active_rework,
        resolution=resolution,
        actor=actor,
        reason=reason,
        now=now,
    )
    snapshot: dict[str, object] = {"resolution": resolution, "reason": reason}
    if urge_evidence is not None:
        urged_unit, evidence_ids = urge_evidence
        snapshot.update(
            urged_at=ensure_utc(payload.urged_at).isoformat(),
            urged_unit=urged_unit,
            urge_evidence_ids=evidence_ids,
        )
    if rework_audit is not None:
        snapshot["rework_order_id"] = rework_audit.resource_id
        extra_audits.append(rework_audit)
    ticket_status, notification = _REVIEW_OUTCOMES[resolution]
    recipients = (
        region_admin_ids
        if resolution == "APPROVE_REASSIGN"
        else [target_ticket.reporter_account_id, *region_admin_ids]
    )
    ticket_audit = await transition_ticket(
        session,
        target_ticket,
        to_status=ticket_status,
        actor_account_id=actor.id,
        actor_username=actor.username,
        actor_role_code=actor_role_code,
        action="MANUAL_REVIEW_RESOLVED",
        cancel_reason=reason if resolution == "TERMINATE_CANCEL" else None,
        now=now,
        snapshot_extra=snapshot,
        notify=[(notification, recipients)],
        persist_audit=False,
    )
    if resolution == "TERMINATE_CANCEL":
        cancel_snapshot: dict[str, object] = {"cancel_reason": reason}
        if rework_audit is not None:
            cancel_snapshot["rework_order_id"] = rework_audit.resource_id
        extra_audits.append(
            build_audit_entry(
                action="TICKET_CANCELLED",
                resource_type="FAULT_TICKET",
                resource_id=target_ticket.id,
                ticket_id=target_ticket.id,
                actor_account_id=actor.id,
                actor_username=actor.username,
                actor_role_code=actor_role_code,
                snapshot=cancel_snapshot,
            )
        )
    return target_ticket, [ticket_audit, *extra_audits]
