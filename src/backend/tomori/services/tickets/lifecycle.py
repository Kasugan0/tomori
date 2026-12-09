"""工单草稿编辑、确认和改级的状态与分级处理。"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tomori.db.types import ensure_utc
from tomori.models.account import Account
from tomori.models.audit_log import AuditLog
from tomori.models.facility_asset import FacilityAsset
from tomori.models.fault_evidence import FaultEvidence
from tomori.models.fault_ticket import FaultTicket
from tomori.models.lighting_point import LightingPoint
from tomori.schemas.ticket import TicketConfirmIn, TicketRegradeIn, TicketUpdateDraftIn
from tomori.services.exceptions import (
    FORBIDDEN_ROLE,
    INVALID_STATE_TRANSITION,
    VALIDATION_ERROR,
    AppError,
)
from tomori.services.grading import evaluate_ticket_grading
from tomori.services.sla import get_ticket_deadlines
from tomori.services.state_machine.recipients import list_region_admin_ids
from tomori.services.state_machine.support import build_audit_entry
from tomori.services.state_machine.ticket import transition_ticket
from tomori.services.tickets.conflicts import (
    ActiveTicketFinder,
    _duplicate_error,
    _find_active_duplicate_ticket,
    active_ticket_savepoint,
)
from tomori.services.tickets.evidence import iter_evidence_candidates

# 视觉侧永不产出的故障类型（V3）：人工改判时必须带 manual_note，
# 并脱离 AI_CANDIDATE 来源。
_MANUAL_NOTE_TYPES: frozenset[str] = frozenset({"FLICKERING", "ELECTRIC_HAZARD"})


def _require_manual_note(fault_type: str, manual_note: str | None) -> None:
    """V3：视觉侧永不产出的类型必须由巡查员给出书面依据。"""
    if fault_type in _MANUAL_NOTE_TYPES and not (manual_note and manual_note.strip()):
        raise AppError(
            VALIDATION_ERROR,
            "改判为 FLICKERING 或 ELECTRIC_HAZARD 时必须填写 manual_note",
            {"field": "manual_note", "fault_type": fault_type},
        )


async def patch_ticket_draft_flow(
    session: AsyncSession,
    *,
    ticket: FaultTicket,
    payload: TicketUpdateDraftIn,
    find_duplicate: ActiveTicketFinder,
) -> FaultTicket:
    """编辑 AI 待确认草稿（仅 `AI_CANDIDATE_PENDING`）。"""
    if ticket.status != "AI_CANDIDATE_PENDING":
        raise AppError(
            INVALID_STATE_TRANSITION,
            f"仅 AI_CANDIDATE_PENDING 草稿允许编辑，当前为 {ticket.status}",
            {
                "entity": "fault_tickets",
                "from_status": ticket.status,
                "to_status": ticket.status,
            },
        )

    if payload.fault_type is not None and payload.fault_type != ticket.fault_type:
        existing = await find_duplicate(
            session,
            lighting_point_id=ticket.lighting_point_id,
            fault_type=payload.fault_type,
        )
        if existing is not None:
            raise _duplicate_error(existing)

    if payload.title is not None:
        ticket.title = payload.title
    if "description" in payload.model_fields_set:
        ticket.description = payload.description

    if (
        "facility_asset_id" in payload.model_fields_set
        and payload.facility_asset_id is not None
    ):
        asset = await session.scalar(
            select(FacilityAsset).where(FacilityAsset.id == payload.facility_asset_id)
        )
        if asset is None or asset.lighting_point_id != ticket.lighting_point_id:
            raise AppError(
                VALIDATION_ERROR,
                "设施资产不存在或不属于当前照明点位",
                {"facility_asset_id": payload.facility_asset_id},
            )
    if "facility_asset_id" in payload.model_fields_set:
        ticket.facility_asset_id = payload.facility_asset_id

    if payload.fault_type is not None and payload.fault_type != ticket.fault_type:
        _require_manual_note(payload.fault_type, payload.manual_note)
        point_id = ticket.lighting_point_id
        async with active_ticket_savepoint(
            session,
            lighting_point_id=point_id,
            fault_type=payload.fault_type,
            find_duplicate=find_duplicate,
        ):
            ticket.fault_type = payload.fault_type
            if (
                ticket.report_source == "AI_CANDIDATE"
                and payload.fault_type in _MANUAL_NOTE_TYPES
            ):
                ticket.report_source = "MANUAL_INSPECT"
            await session.flush()

    await session.flush()
    return ticket


async def _validate_confirmation_decisions(
    session: AsyncSession, ticket_id: int, payload: TicketConfirmIn
) -> None:
    """校验候选处置覆盖范围和保留候选的故障类型。"""
    evidences = (
        await session.scalars(
            select(FaultEvidence).where(FaultEvidence.ticket_id == ticket_id)
        )
    ).all()
    # 决策键 = (evidence_id, candidate_id)：故障候选必须全覆盖唯一；
    # 参考候选（is_fault_candidate=False）可选项处置并留痕，未知/重复一律 422
    candidates = dict(iter_evidence_candidates(evidences))
    fault_keys = {
        key for key, candidate in candidates.items() if candidate["is_fault_candidate"]
    }
    decisions = {
        (entry.evidence_id, entry.candidate_id): entry
        for entry in payload.candidate_decisions
    }
    if (
        not candidates
        or len(decisions) != len(payload.candidate_decisions)
        or not decisions.keys() <= candidates.keys()
        or not fault_keys <= decisions.keys()
    ):
        raise AppError(
            VALIDATION_ERROR,
            "必须对本工单每个故障候选提交唯一处置，且处置须属于本工单候选",
            {"field": "candidate_decisions"},
        )
    # 保留项有效类型：confirmed 取 AI 类型（参考候选无类型只留痕），modified 取改判类型
    retained_types = {
        entry.fault_type
        if entry.decision == "modified"
        else candidates[key]["candidate_fault_type"]
        for key, entry in decisions.items()
        if entry.decision != "rejected"
    }
    retained_types.discard(None)
    if payload.fault_type not in retained_types:
        raise AppError(
            VALIDATION_ERROR,
            "工单故障类型必须来自至少一个保留候选",
            {"field": "fault_type"},
        )


async def _apply_confirmed_fault(
    session: AsyncSession,
    ticket: FaultTicket,
    payload: TicketConfirmIn,
) -> None:
    """在保存点中应用确认字段并检查活跃单冲突。"""
    final_fault_type = payload.fault_type
    # 缓存不可变标量：savepoint 回滚会 expire ORM 属性，except 路径不得再触发懒加载
    lighting_point_id = ticket.lighting_point_id
    ticket_id = ticket.id

    # 改判后的 (点位, 类型) 可能撞上既有活跃单（uq_fault_tickets_active_point_type）：
    # 应用层先查给出 409 冻结契约；savepoint+flush 兜底确认期间的并发竞态。
    conflict = await _find_active_duplicate_ticket(
        session,
        lighting_point_id=lighting_point_id,
        fault_type=final_fault_type,
    )
    if conflict is not None and conflict.id != ticket_id:
        raise _duplicate_error(conflict)

    async with active_ticket_savepoint(
        session,
        lighting_point_id=lighting_point_id,
        fault_type=final_fault_type,
        find_duplicate=_find_active_duplicate_ticket,
        current_ticket_id=ticket_id,
    ):
        if payload.title is not None:
            ticket.title = payload.title
        if "description" in payload.model_fields_set:
            ticket.description = payload.description
        ticket.fault_type = final_fault_type
        if (
            ticket.report_source == "AI_CANDIDATE"
            and final_fault_type in _MANUAL_NOTE_TYPES
        ):
            ticket.report_source = "MANUAL_INSPECT"
        await session.flush()


async def _prepare_confirmed_grade(
    session: AsyncSession, ticket: FaultTicket, payload: TicketConfirmIn
) -> tuple[str, dict[str, Any], str | None]:
    """根据点位和资产计算分级，并应用巡查员的优先级覆盖。"""
    point = await session.scalar(
        select(LightingPoint).where(LightingPoint.id == ticket.lighting_point_id)
    )
    asset_importance: str | None = None
    if ticket.facility_asset_id is not None:
        asset_importance = await session.scalar(
            select(FacilityAsset.importance).where(
                FacilityAsset.id == ticket.facility_asset_id
            )
        )

    grade = await evaluate_ticket_grading(
        session,
        fault_type=payload.fault_type,
        road_level=point.road_level if point is not None else "BRANCH",
        asset_importance=asset_importance,
        safety_flag=payload.safety_flag,
    )
    snapshot: dict[str, Any] = dict(grade.snapshot_json)
    priority = grade.priority
    override_reason = (
        payload.manual_note.strip()
        if payload.priority_override is not None and payload.manual_note
        else None
    )
    if payload.priority_override is not None and payload.priority_override != priority:
        priority = payload.priority_override
        snapshot["manual_override"] = True
        snapshot["priority"] = priority
        snapshot["override_reason"] = override_reason
    return priority, snapshot, override_reason


async def confirm_ticket_flow(
    session: AsyncSession,
    *,
    ticket: FaultTicket,
    payload: TicketConfirmIn,
    actor: Account,
    actor_role_code: str,
    now: datetime | None = None,
) -> tuple[FaultTicket, list[AuditLog]]:
    """巡查员确认 AI 候选：分级 + 48h 基准 deadline + 转 `PENDING_DISPATCH`（A3）。"""
    if actor_role_code != "INSPECTOR":
        raise AppError(FORBIDDEN_ROLE, "仅巡查员可以确认 AI 候选工单")
    ts = ensure_utc(now)
    if ticket.status != "AI_CANDIDATE_PENDING":
        raise AppError(
            INVALID_STATE_TRANSITION,
            f"仅 AI_CANDIDATE_PENDING 可确认，当前为 {ticket.status}",
            {
                "entity": "fault_tickets",
                "from_status": ticket.status,
                "to_status": "PENDING_DISPATCH",
            },
        )

    if payload.priority_override is not None and not (
        payload.manual_note and payload.manual_note.strip()
    ):
        raise AppError(
            VALIDATION_ERROR,
            "指定 priority_override 时必须填写 manual_note",
            {"field": "manual_note"},
        )

    await _validate_confirmation_decisions(session, ticket.id, payload)
    await _apply_confirmed_fault(session, ticket, payload)
    priority, snapshot, override_reason = await _prepare_confirmed_grade(
        session, ticket, payload
    )

    response_deadline_at, repair_deadline_at = await get_ticket_deadlines(
        session, confirmed_at=ts
    )
    admin_ids = await list_region_admin_ids(session, ticket.region_id)

    # 状态机同步写入确认人和时间，满足工单状态与确认字段的数据库约束。
    confirm_audit = await transition_ticket(
        session,
        ticket,
        to_status="PENDING_DISPATCH",
        actor_account_id=actor.id,
        actor_username=actor.username,
        actor_role_code=actor_role_code,
        action="TICKET_CONFIRMED",
        now=ts,
        snapshot_extra={
            "priority": priority,
            "manual_override": bool(snapshot.get("manual_override")),
            "priority_override": payload.priority_override,
            "override_reason": override_reason,
            "candidate_decisions": [
                entry.model_dump(mode="json") for entry in payload.candidate_decisions
            ],
        },
        notify=[("TICKET_CONFIRMED", admin_ids)],
        persist_audit=False,
    )

    ticket.priority = priority
    ticket.grading_score = None
    ticket.grading_snapshot_json = snapshot
    ticket.response_deadline_at = response_deadline_at
    ticket.repair_deadline_at = repair_deadline_at

    graded_audit = build_audit_entry(
        action="TICKET_GRADED",
        resource_type="FAULT_TICKET",
        resource_id=ticket.id,
        ticket_id=ticket.id,
        actor_account_id=actor.id,
        actor_username=actor.username,
        actor_role_code=actor_role_code,
        snapshot=snapshot,
    )
    return ticket, [confirm_audit, graded_audit]


async def regrade_ticket_flow(
    session: AsyncSession,
    *,
    ticket: FaultTicket,
    payload: TicketRegradeIn,
    actor: Account,
    actor_role_code: str,
) -> tuple[FaultTicket, list[AuditLog]]:
    if ticket.status in {"AI_CANDIDATE_PENDING", "CLOSED", "CANCELLED"}:
        raise AppError(
            INVALID_STATE_TRANSITION,
            f"当前状态 {ticket.status} 不允许手工改级",
            {
                "entity": "fault_tickets",
                "from_status": ticket.status,
                "to_status": ticket.status,
            },
        )

    reason = payload.reason.strip()
    previous_priority = ticket.priority
    previous_snapshot = dict(ticket.grading_snapshot_json or {})
    snapshot = {
        **previous_snapshot,
        "priority": payload.priority,
        "manual_override": True,
        "override_reason": reason,
        "previous_priority": previous_priority,
    }

    ticket.priority = payload.priority
    ticket.grading_score = None
    ticket.grading_snapshot_json = snapshot
    await session.flush()

    audit = build_audit_entry(
        action="TICKET_REGRADED",
        resource_type="FAULT_TICKET",
        resource_id=ticket.id,
        ticket_id=ticket.id,
        actor_account_id=actor.id,
        actor_username=actor.username,
        actor_role_code=actor_role_code,
        snapshot={
            "from_priority": previous_priority,
            "to_priority": payload.priority,
            "reason": reason,
            "previous_snapshot": previous_snapshot,
            "repair_deadline_at": ticket.repair_deadline_at,
        },
    )
    return ticket, [audit]
