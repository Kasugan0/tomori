"""验收与人工复核的公共入口，由调用方管理事务。"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tomori.db.types import ensure_utc
from tomori.models.acceptance_record import AcceptanceRecord
from tomori.models.account import Account
from tomori.models.audit_log import AuditLog
from tomori.models.fault_ticket import FaultTicket
from tomori.models.rework_order import ReworkOrder
from tomori.schemas.operations import AcceptanceSubmitIn, ReviewResolveIn
from tomori.services.acceptance.records import (
    approve_acceptance,
    load_pending_repair,
    reject_acceptance,
    validate_acceptance_evidence,
)
from tomori.services.acceptance.resolution import resolve_review
from tomori.services.auth import has_valid_region_scope
from tomori.services.exceptions import (
    FORBIDDEN_REGION_SCOPE,
    FORBIDDEN_ROLE,
    INVALID_STATE_TRANSITION,
    RESOURCE_NOT_FOUND,
    AppError,
)
from tomori.services.state_machine import (
    build_audit_entry,
    list_all_active_admin_ids,
    list_region_admin_ids,
    transition_ticket,
)

__all__ = [
    "review_resolve_ticket",
    "submit_acceptance",
]

type AcceptanceOutcome = tuple[
    AcceptanceRecord, FaultTicket, ReworkOrder | None, list[AuditLog]
]


async def submit_acceptance(
    session: AsyncSession,
    *,
    ticket_id: int | None = None,
    ticket: FaultTicket | None = None,
    payload: AcceptanceSubmitIn,
    actor: Account,
    actor_role_code: str,
    now: datetime | None = None,
) -> AcceptanceOutcome:
    """巡查员现场验收（A11 通过 / A12 正常返修 / A13 超阈值强进人工复核）。"""
    if actor_role_code != "INSPECTOR":
        raise AppError(FORBIDDEN_ROLE, "仅巡查员可以执行现场验收")

    target_ticket = await _resolve_locked_ticket(
        session, ticket_id=ticket_id, ticket=ticket
    )
    ts = ensure_utc(now)
    await _validate_inspection(session, target_ticket, payload, actor.id, ts)
    await validate_acceptance_evidence(session, target_ticket.id, payload.evidence_ids)
    repair_process, tech_id = await load_pending_repair(session, target_ticket.id)

    finish = _finish_approval if payload.decision == "APPROVED" else _finish_rejection
    return await finish(
        session,
        ticket=target_ticket,
        payload=payload,
        repair_process_id=repair_process.id,
        tech_id=tech_id,
        actor=actor,
        actor_role_code=actor_role_code,
        now=ts,
    )


async def review_resolve_ticket(
    session: AsyncSession,
    *,
    ticket_id: int | None = None,
    ticket: FaultTicket | None = None,
    payload: ReviewResolveIn,
    actor: Account,
    actor_role_code: str,
    now: datetime | None = None,
) -> tuple[FaultTicket, list[AuditLog]]:
    """管理员人工复核裁决三出口（A15 改派 / A16 特批关单 / A17 撤销）。"""
    ts = ensure_utc(now)
    target_ticket = await _resolve_locked_ticket(
        session, ticket_id=ticket_id, ticket=ticket
    )
    return await resolve_review(
        session,
        target_ticket=target_ticket,
        payload=payload,
        actor=actor,
        actor_role_code=actor_role_code,
        now=ts,
    )


async def _resolve_locked_ticket(
    session: AsyncSession,
    *,
    ticket_id: int | None,
    ticket: FaultTicket | None,
) -> FaultTicket:
    if ticket is not None:
        return ticket
    if ticket_id is None:
        raise ValueError("Either ticket_id or ticket must be provided")
    loaded = await session.scalar(
        select(FaultTicket).where(FaultTicket.id == ticket_id).with_for_update()
    )
    if loaded is None:
        raise AppError(
            RESOURCE_NOT_FOUND,
            "故障工单不存在",
            {"resource_type": "FAULT_TICKET", "resource_id": ticket_id},
        )
    return loaded


async def _validate_inspection(
    session: AsyncSession,
    ticket: FaultTicket,
    payload: AcceptanceSubmitIn,
    inspector_id: int,
    now: datetime,
) -> None:
    valid_scope = await has_valid_region_scope(
        session,
        account_id=inspector_id,
        region_id=ticket.region_id,
        scope_type="INSPECT",
        at=now,
    )
    if valid_scope is None:
        raise AppError(
            FORBIDDEN_REGION_SCOPE,
            "您没有该运维区域的对应业务范围授权",
            {"region_id": ticket.region_id, "required_scope": "INSPECT"},
        )
    if ticket.status != "PENDING_ACCEPTANCE":
        raise AppError(
            INVALID_STATE_TRANSITION,
            f"工单当前状态 {ticket.status} 不允许提交验收"
            "（仅 PENDING_ACCEPTANCE 可验收）",
            {
                "entity": "fault_tickets",
                "from_status": ticket.status,
                "to_status": (
                    "CLOSED"
                    if payload.decision == "APPROVED"
                    else "REWORK_PENDING_DISPATCH"
                ),
                "allowed_from": ["PENDING_ACCEPTANCE"],
            },
        )


async def _finish_approval(
    session: AsyncSession,
    *,
    ticket: FaultTicket,
    payload: AcceptanceSubmitIn,
    repair_process_id: int,
    tech_id: int,
    actor: Account,
    actor_role_code: str,
    now: datetime,
) -> AcceptanceOutcome:
    acceptance, rework, rework_audit = await approve_acceptance(
        session,
        ticket_id=ticket.id,
        repair_process_id=repair_process_id,
        inspector_id=actor.id,
        comment=payload.comment,
        now=now,
    )
    snapshot: dict[str, Any] = {
        "acceptance_id": acceptance.id,
        "repair_process_id": repair_process_id,
        "decision": "APPROVED",
    }
    if rework is not None:
        snapshot["rework_order_id"] = rework.id
    if payload.evidence_ids:
        snapshot["evidence_ids"] = list(payload.evidence_ids)
    ticket_audit = await transition_ticket(
        session,
        ticket,
        to_status="CLOSED",
        actor_account_id=actor.id,
        actor_username=actor.username,
        actor_role_code=actor_role_code,
        action="ACCEPTANCE_APPROVED",
        now=now,
        notify=[
            ("ACCEPTANCE_APPROVED", [tech_id]),
            ("TICKET_CLOSED", [ticket.reporter_account_id, tech_id]),
        ],
        persist_audit=False,
    )
    operation_audit = build_audit_entry(
        action="ACCEPTANCE_APPROVED",
        resource_type="ACCEPTANCE",
        resource_id=acceptance.id,
        ticket_id=ticket.id,
        actor_account_id=actor.id,
        actor_username=actor.username,
        actor_role_code=actor_role_code,
        snapshot=snapshot,
    )
    audits = [operation_audit, ticket_audit]
    if rework_audit is not None:
        audits.append(rework_audit)
    return acceptance, ticket, rework, audits


async def _finish_rejection(
    session: AsyncSession,
    *,
    ticket: FaultTicket,
    payload: AcceptanceSubmitIn,
    repair_process_id: int,
    tech_id: int,
    actor: Account,
    actor_role_code: str,
    now: datetime,
) -> AcceptanceOutcome:
    rejection = await reject_acceptance(
        session,
        ticket=ticket,
        repair_process_id=repair_process_id,
        inspector_id=actor.id,
        comment=payload.comment,
        now=now,
    )
    acceptance, rework = rejection.acceptance, rejection.rework
    exceed = rejection.exceeds_threshold
    region_admin_ids = await list_region_admin_ids(session, ticket.region_id)
    tech_and_admins = [tech_id, *region_admin_ids]
    notify = [
        ("ACCEPTANCE_REJECTED", tech_and_admins),
        ("REWORK_CREATED", tech_and_admins),
    ]
    if exceed:
        all_admin_ids = await list_all_active_admin_ids(session)
        notify.append(("REWORK_MANUAL_REVIEW_REQUIRED", all_admin_ids))

    snapshot: dict[str, Any] = {
        "acceptance_id": acceptance.id,
        "repair_process_id": repair_process_id,
        "decision": "REJECTED",
        "rework_order_id": rework.id,
        "rework_no": rework.rework_no,
        "round_no": rejection.round_no,
        "max_rework_rounds": rejection.max_rework_rounds,
        "exceed_threshold": exceed,
    }
    if payload.evidence_ids:
        snapshot["evidence_ids"] = list(payload.evidence_ids)
    ticket_audit = await transition_ticket(
        session,
        ticket,
        to_status="MANUAL_REVIEW" if exceed else "REWORK_PENDING_DISPATCH",
        actor_account_id=actor.id,
        actor_username=actor.username,
        actor_role_code=actor_role_code,
        action="ACCEPTANCE_REJECTED",
        manual_review_reason="rework_threshold_exceeded" if exceed else None,
        now=now,
        notify=notify,
        persist_audit=False,
    )
    operation_audit = build_audit_entry(
        action="ACCEPTANCE_REJECTED",
        resource_type="ACCEPTANCE",
        resource_id=acceptance.id,
        ticket_id=ticket.id,
        actor_account_id=actor.id,
        actor_username=actor.username,
        actor_role_code=actor_role_code,
        snapshot=snapshot,
    )
    rework_created_audit = build_audit_entry(
        action="REWORK_CREATED",
        resource_type="REWORK",
        resource_id=rework.id,
        ticket_id=ticket.id,
        actor_account_id=actor.id,
        actor_username=actor.username,
        actor_role_code=actor_role_code,
        snapshot={
            "rework_no": rework.rework_no,
            "round_no": rejection.round_no,
            "requires_manual_review": exceed,
            "status": rework.status,
            "source_acceptance_id": acceptance.id,
        },
    )
    audits = [operation_audit, ticket_audit]
    if rejection.previous_rework_audit is not None:
        audits.append(rejection.previous_rework_audit)
    audits.append(rework_created_audit)
    if exceed:
        audits.append(
            build_audit_entry(
                action="REWORK_MANUAL_REVIEW_REQUIRED",
                resource_type="FAULT_TICKET",
                resource_id=ticket.id,
                ticket_id=ticket.id,
                actor_account_id=actor.id,
                actor_username=actor.username,
                actor_role_code=actor_role_code,
                snapshot={
                    "rework_order_id": rework.id,
                    "rework_no": rework.rework_no,
                    "round_no": rejection.round_no,
                    "max_rework_rounds": rejection.max_rework_rounds,
                    "manual_review_reason": "rework_threshold_exceeded",
                },
            )
        )
    return acceptance, ticket, rework, audits
