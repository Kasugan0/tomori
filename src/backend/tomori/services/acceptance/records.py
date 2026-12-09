"""验收和返修记录的查询、编号与事务内写入。"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Final
from zoneinfo import ZoneInfo

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from tomori.models.acceptance_record import AcceptanceRecord
from tomori.models.audit_log import AuditLog
from tomori.models.dispatch_record import DispatchRecord
from tomori.models.fault_evidence import FaultEvidence
from tomori.models.fault_ticket import FaultTicket
from tomori.models.repair_process import RepairProcess
from tomori.models.rework_order import ReworkOrder
from tomori.services.exceptions import (
    INVALID_STATE_TRANSITION,
    VALIDATION_ERROR,
    AppError,
)
from tomori.services.grading import get_active_rule
from tomori.services.state_machine.rework import create_rework_order, transition_rework

_SHANGHAI_TZ: Final[ZoneInfo] = ZoneInfo("Asia/Shanghai")
_DEFAULT_MAX_REWORK_ROUNDS: Final[int] = 2


@dataclass(frozen=True)
class RejectedAcceptance:
    """驳回记录、关联返修单和本次裁决使用的轮次阈值。"""

    acceptance: AcceptanceRecord
    rework: ReworkOrder
    round_no: int
    max_rework_rounds: int
    exceeds_threshold: bool
    previous_rework_audit: AuditLog | None


async def validate_acceptance_evidence(
    session: AsyncSession, ticket_id: int, evidence_ids: list[int]
) -> None:
    """校验证据归属，并持有证据行的共享锁直到事务结束。"""
    if not evidence_ids:
        return
    if any(
        type(evidence_id) is not int or evidence_id <= 0 for evidence_id in evidence_ids
    ):
        raise AppError(
            VALIDATION_ERROR, "evidence_ids 必须为正整数", {"field": "evidence_ids"}
        )
    unique_ids = set(evidence_ids)
    if len(evidence_ids) != len(unique_ids):
        raise AppError(
            VALIDATION_ERROR, "evidence_ids 不得重复", {"field": "evidence_ids"}
        )
    matching_ids = set(
        await session.scalars(
            select(FaultEvidence.id)
            .where(
                FaultEvidence.id.in_(evidence_ids), FaultEvidence.ticket_id == ticket_id
            )
            .with_for_update(read=True)
        )
    )
    if matching_ids != unique_ids:
        raise AppError(
            VALIDATION_ERROR,
            "验收证据不存在或不属于当前工单",
            {"field": "evidence_ids"},
        )


async def load_pending_repair(
    session: AsyncSession, ticket_id: int
) -> tuple[RepairProcess, int]:
    """读取最新未验收的维修过程及本次验收应通知的维修人员。"""
    accepted_rp_ids = select(AcceptanceRecord.repair_process_id).where(
        AcceptanceRecord.ticket_id == ticket_id
    )
    repair_process = await session.scalar(
        select(RepairProcess)
        .where(
            RepairProcess.ticket_id == ticket_id,
            RepairProcess.id.notin_(accepted_rp_ids),
        )
        .order_by(RepairProcess.created_at.desc(), RepairProcess.id.desc())
        .limit(1)
    )
    if repair_process is None:
        raise AppError(
            INVALID_STATE_TRANSITION,
            "工单缺少待验收的维修过程记录",
            {"entity": "repair_processes", "ticket_id": ticket_id},
        )
    completed_dispatch = await session.scalar(
        select(DispatchRecord).where(
            DispatchRecord.id == repair_process.dispatch_record_id,
            DispatchRecord.status == "COMPLETED",
        )
    )
    technician_id = (
        completed_dispatch.technician_account_id
        if completed_dispatch is not None
        else repair_process.technician_account_id
    )
    return repair_process, technician_id


async def lock_active_rework(
    session: AsyncSession, ticket_id: int
) -> ReworkOrder | None:
    """锁定当前工单尚未终止的返修单。"""
    active_rework: ReworkOrder | None = await session.scalar(
        select(ReworkOrder)
        .where(
            ReworkOrder.ticket_id == ticket_id,
            ReworkOrder.status.notin_(("PASSED", "CLOSED_BY_REVIEW", "CANCELLED")),
        )
        .with_for_update()
    )
    return active_rework


async def _insert_acceptance(
    session: AsyncSession,
    *,
    ticket_id: int,
    repair_process_id: int,
    inspector_id: int,
    comment: str | None,
    now: datetime,
) -> AcceptanceRecord:
    # 驳回记录先以 APPROVED 插入来满足非延迟外键及验收约束，取主键后才可创建返修单。
    acceptance = AcceptanceRecord(
        ticket_id=ticket_id,
        repair_process_id=repair_process_id,
        rework_order_id=None,
        inspector_account_id=inspector_id,
        decision="APPROVED",
        comment=comment,
        accepted_at=now,
    )
    session.add(acceptance)
    await session.flush()
    return acceptance


async def approve_acceptance(
    session: AsyncSession,
    *,
    ticket_id: int,
    repair_process_id: int,
    inspector_id: int,
    comment: str | None,
    now: datetime,
) -> tuple[AcceptanceRecord, ReworkOrder | None, AuditLog | None]:
    """在调用方已锁工单的事务内写入验收记录并通过待验收返修单。"""
    acceptance = await _insert_acceptance(
        session,
        ticket_id=ticket_id,
        repair_process_id=repair_process_id,
        inspector_id=inspector_id,
        comment=comment,
        now=now,
    )
    active_rework = await session.scalar(
        select(ReworkOrder)
        .where(
            ReworkOrder.ticket_id == ticket_id,
            ReworkOrder.status == "PENDING_ACCEPTANCE",
        )
        .with_for_update()
    )
    rework_audit = None
    if active_rework is not None:
        rework_audit = await transition_rework(
            session,
            active_rework,
            to_status="PASSED",
            actor_account_id=inspector_id,
            now=now,
            persist_audit=False,
        )
    return acceptance, active_rework, rework_audit


async def reject_acceptance(
    session: AsyncSession,
    *,
    ticket: FaultTicket,
    repair_process_id: int,
    inspector_id: int,
    comment: str | None,
    now: datetime,
) -> RejectedAcceptance:
    """在调用方已锁工单的事务内写入驳回记录并绑定新返修单。"""
    reason = (comment or "").strip()
    if not reason:
        raise AppError(
            VALIDATION_ERROR,
            "驳回返修 (REJECTED) 时必须填写非空 comment",
            {"field": "comment"},
        )
    acceptance = await _insert_acceptance(
        session,
        ticket_id=ticket.id,
        repair_process_id=repair_process_id,
        inspector_id=inspector_id,
        comment=reason,
        now=now,
    )
    ticket.rework_count += 1
    round_no = ticket.rework_count
    previous_rework = await lock_active_rework(session, ticket.id)
    previous_rework_audit = None
    if previous_rework is not None:
        previous_rework_audit = await transition_rework(
            session,
            previous_rework,
            to_status="CANCELLED",
            actor_account_id=inspector_id,
            now=now,
            persist_audit=False,
        )
        # 先释放活动返修单的唯一索引槽位，再插入新返修单。
        await session.flush()

    max_rework_rounds = await _get_max_rework_rounds(session)
    exceeds_threshold = round_no > max_rework_rounds
    rework_no = await _next_rework_no(session, now=now)
    rework = await create_rework_order(
        session,
        rework_no=rework_no,
        ticket=ticket,
        source_acceptance_id=acceptance.id,
        round_no=round_no,
        reject_reason=reason,
        requires_manual_review=exceeds_threshold,
    )
    acceptance.decision = "REJECTED"
    acceptance.rework_order_id = rework.id
    await session.flush()
    return RejectedAcceptance(
        acceptance,
        rework,
        round_no,
        max_rework_rounds,
        exceeds_threshold,
        previous_rework_audit,
    )


async def _get_max_rework_rounds(session: AsyncSession) -> int:
    loaded = await get_active_rule(session, "rework_policy")
    if loaded is None:
        return _DEFAULT_MAX_REWORK_ROUNDS
    raw = loaded[1].get("max_rework_rounds", _DEFAULT_MAX_REWORK_ROUNDS)
    if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
        return raw
    return _DEFAULT_MAX_REWORK_ROUNDS


async def _next_rework_no(session: AsyncSession, *, now: datetime) -> str:
    """在事务级咨询锁内分配上海时区当天的返修单号。"""
    day_str = now.astimezone(_SHANGHAI_TZ).strftime("%Y%m%d")
    prefix = f"RW-{day_str}-"
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:lock_key, 0))"),
        {"lock_key": f"rework_no:{day_str}"},
    )
    existing_nos = list(
        (
            await session.scalars(
                select(ReworkOrder.rework_no).where(
                    ReworkOrder.rework_no.startswith(prefix)
                )
            )
        ).all()
    )
    suffixes = (code[len(prefix) :] for code in existing_nos)
    next_seq = (
        max((int(suffix) for suffix in suffixes if suffix.isdigit()), default=0) + 1
    )
    if next_seq <= 9999:
        candidate = f"{prefix}{next_seq:04d}"
        if candidate not in existing_nos:
            return candidate
    return f"{prefix}{uuid.uuid4().hex[:8].upper()}"
