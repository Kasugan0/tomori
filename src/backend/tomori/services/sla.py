"""郑州市令第 152 号 48h 法定 SLA 计算与三段幂等扫描（`POST /sla/scan`）。

严格遵循 `docs/DESIGN.md` §3.3 与 `docs/API.md` §2.5 / §9.1 / §9.2：
- 唯一法定时限 = 48 小时（2880 分钟），自 `T_discover` (`confirmed_at`) 起算；
- `response_deadline_at` 在现行基线下默认 `None`（仅配置正整数 `response_minutes`
时计算）；
- `P4`「观察」同等受 48h 约束，不得免除（`MUT-17`）；`regrade` / 改派不顺延
`repair_deadline_at`；
- `run_sla_scan` 三段处理：
  1) 响应阶段超时标记（`is_sla_overdue=false` 幂等守卫，`DISPATCH_RESPONSE_TIMEOUT`
     通知 + `SLA_TIMEOUT_MARKED` 审计）；
  2) 修复阶段 48h 超时标记（覆盖 `PENDING_DISPATCH` / `REWORK_PENDING_DISPATCH` /
     `DISPATCHED` / `IN_REPAIR` / `MANUAL_REVIEW`，允许响应超时升级为维修超时，
     `REPAIR_SLA_TIMEOUT` 通知区域 ADMIN 与在途维修员 + `SLA_TIMEOUT_MARKED` 审计）；
  3) 派工接单超 `accept_deadline_at` 防死锁回收（`state_machine.transition_dispatch` 置
     `TIMEOUT_REASSIGNED` + `state_machine.transition_ticket` 推回
     `PENDING_DISPATCH`）。
- 严禁依赖 `fastapi`，所有时间戳统一采用 tz-aware `datetime.now(UTC)`。
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any, Final, Literal

from sqlalchemy import Select, select
from sqlalchemy.ext.asyncio import AsyncSession

from tomori.db.types import ensure_utc
from tomori.models.dispatch_record import DispatchRecord
from tomori.models.fault_ticket import FaultTicket
from tomori.models.rework_order import ReworkOrder
from tomori.services.exceptions import INVALID_RULE_PAYLOAD, AppError
from tomori.services.grading import get_active_rule
from tomori.services.state_machine import (
    build_audit_entry,
    enqueue_notifications,
    list_region_admin_ids,
    ticket_deep_link,
    transition_dispatch,
    transition_rework,
    transition_ticket,
)

__all__ = [
    "DEFAULT_SLA_POLICY",
    "compute_accept_deadline",
    "compute_deadlines",
    "get_ticket_deadlines",
    "run_sla_scan",
]

DEFAULT_SLA_POLICY: Final[dict[str, Any]] = {
    "statutory_deadline_hours": 48,
    "response_minutes": None,
    "emergency_notice_hours": 24,
    "applies_to_priorities": ["P1", "P2", "P3", "P4"],
}

_RESPONSE_OVERDUE_STATUSES: Final[tuple[str, ...]] = (
    "PENDING_DISPATCH",
    "REWORK_PENDING_DISPATCH",
    "DISPATCHED",
)
_REPAIR_OVERDUE_STATUSES: Final[tuple[str, ...]] = (
    "PENDING_DISPATCH",
    "REWORK_PENDING_DISPATCH",
    "DISPATCHED",
    "IN_REPAIR",
    "MANUAL_REVIEW",
)


def compute_deadlines(
    confirmed_at: datetime,
    sla_policy: Mapping[str, Any] | None = None,
) -> tuple[datetime | None, datetime]:
    """根据 `sla_policy` 计算 `(response_deadline_at,
    repair_deadline_at)`（全等级统一适用）。"""
    base_time = ensure_utc(confirmed_at)
    policy = sla_policy if sla_policy is not None else DEFAULT_SLA_POLICY

    raw_hours = policy.get("statutory_deadline_hours", 48)
    if not isinstance(raw_hours, int) or isinstance(raw_hours, bool) or raw_hours != 48:
        raise AppError(
            INVALID_RULE_PAYLOAD,
            "sla_policy.statutory_deadline_hours 必须为整数 48；"
            "请由运维创建并启用新的 48 小时 SLA 规则后重试。",
            {
                "statutory_deadline_hours": raw_hours,
                "expected_statutory_deadline_hours": 48,
            },
        )

    response_minutes = policy.get("response_minutes")
    response_deadline: datetime | None = None
    if response_minutes is not None:
        if (
            not isinstance(response_minutes, int)
            or isinstance(response_minutes, bool)
            or response_minutes <= 0
        ):
            raise AppError(
                INVALID_RULE_PAYLOAD,
                "sla_policy.response_minutes 必须为 null 或正整数",
                {"response_minutes": response_minutes},
            )
        response_deadline = base_time + timedelta(minutes=response_minutes)

    repair_deadline = base_time + timedelta(hours=raw_hours)
    return response_deadline, repair_deadline


def compute_accept_deadline(
    dispatched_at: datetime,
    repair_deadline_at: datetime,
    sla_policy: Mapping[str, Any] | None = None,
) -> datetime:
    """计算派工接单防死锁时限（`response_minutes=null` 时取所属票
    `repair_deadline_at`）。"""
    disp_utc = ensure_utc(dispatched_at)
    repair_utc = ensure_utc(repair_deadline_at)
    policy = sla_policy if sla_policy is not None else DEFAULT_SLA_POLICY
    response_minutes = policy.get("response_minutes")
    if (
        isinstance(response_minutes, int)
        and not isinstance(response_minutes, bool)
        and response_minutes > 0
    ):
        return min(disp_utc + timedelta(minutes=response_minutes), repair_utc)
    return repair_utc


async def get_ticket_deadlines(
    session: AsyncSession,
    *,
    confirmed_at: datetime,
) -> tuple[datetime | None, datetime]:
    """读取活跃 `sla_policy` 并计算 `(response_deadline_at, repair_deadline_at)`。"""
    _, policy = await get_active_rule(session, "sla_policy")
    return compute_deadlines(confirmed_at, policy)


async def run_sla_scan(
    session: AsyncSession,
    *,
    actor_account_id: int | None = None,
    request_id: str | uuid.UUID | None = None,
    now: datetime | None = None,
) -> dict[str, int]:
    """执行三段幂等 SLA 扫描，并由调用者提交事务。

    marked_overdue 统计阶段标记次数，同一张票可先后计入响应和维修阶段。
    跳过的锁定行在后续扫描重试，持续锁竞争下处理时限可能延长。
    """
    current_time = ensure_utc(now)
    scan_request_id = request_id if request_id is not None else uuid.uuid4()

    response_query = (
        select(FaultTicket)
        .where(
            FaultTicket.status.in_(_RESPONSE_OVERDUE_STATUSES),
            FaultTicket.response_deadline_at.is_not(None),
            FaultTicket.response_deadline_at < current_time,
            FaultTicket.is_sla_overdue.is_(False),
        )
        .order_by(FaultTicket.id.asc())
        .with_for_update(skip_locked=True)
        .execution_options(populate_existing=True)
    )
    response_count, response_notifications = await _mark_overdue(
        session,
        response_query,
        "RESPONSE",
        current_time,
        actor_account_id,
        scan_request_id,
    )

    repair_query = (
        select(FaultTicket)
        .where(
            FaultTicket.status.in_(_REPAIR_OVERDUE_STATUSES),
            FaultTicket.repair_deadline_at.is_not(None),
            FaultTicket.repair_deadline_at < current_time,
            (
                FaultTicket.is_sla_overdue.is_(False)
                | (FaultTicket.overdue_stage == "RESPONSE")
            ),
        )
        .order_by(FaultTicket.id.asc())
        .with_for_update(skip_locked=True)
        .execution_options(populate_existing=True)
    )
    repair_count, repair_notifications = await _mark_overdue(
        session, repair_query, "REPAIR", current_time, actor_account_id, scan_request_id
    )
    timeout_count, timeout_notifications = await _reclaim_expired_dispatches(
        session, current_time, actor_account_id, scan_request_id
    )
    await session.flush()
    return {
        "marked_overdue": response_count + repair_count,
        "timeout_reassigned": timeout_count,
        "notifications_created": response_notifications
        + repair_notifications
        + timeout_notifications,
    }


async def _mark_overdue(
    session: AsyncSession,
    query: Select[tuple[FaultTicket]],
    stage: Literal["RESPONSE", "REPAIR"],
    current_time: datetime,
    actor_account_id: int | None,
    request_id: str | uuid.UUID,
) -> tuple[int, int]:
    tickets = (await session.scalars(query)).all()
    notifications_created = 0
    for ticket in tickets:
        ticket.is_sla_overdue = True
        ticket.overdue_stage = stage
        ticket.overdue_marked_at = current_time

        recipients = await list_region_admin_ids(
            session, ticket.region_id, now=current_time
        )
        active_dispatch_id = None
        if stage == "REPAIR":
            active_dispatch = await session.scalar(
                select(DispatchRecord).where(
                    DispatchRecord.ticket_id == ticket.id,
                    DispatchRecord.status.in_(("PENDING_ACCEPT", "ACCEPTED")),
                )
            )
            if active_dispatch is not None:
                recipients = [*recipients, active_dispatch.technician_account_id]
                active_dispatch_id = active_dispatch.id
            event = "REPAIR_SLA_TIMEOUT"
            title = f"工单 {ticket.ticket_no} 超过维修期限"
            message = f"工单 {ticket.ticket_no} 已超过维修期限，请尽快处理。"
            deadline = {"repair_deadline_at": ticket.repair_deadline_at}
        else:
            event = "DISPATCH_RESPONSE_TIMEOUT"
            title = f"工单 {ticket.ticket_no} 响应阶段超时"
            message = f"工单 {ticket.ticket_no} 已超过响应截止时间，请及时关注。"
            deadline = {"response_deadline_at": ticket.response_deadline_at}

        tasks = enqueue_notifications(
            session,
            recipients,
            event,
            title,
            message,
            related_ticket_id=ticket.id,
            related_dispatch_id=active_dispatch_id,
            payload_json={
                "ticket_id": ticket.id,
                "overdue_stage": stage,
                "deep_link": ticket_deep_link(ticket.id),
            },
        )
        notifications_created += len(tasks)
        session.add(
            build_audit_entry(
                action="SLA_TIMEOUT_MARKED",
                resource_type="FAULT_TICKET",
                resource_id=ticket.id,
                ticket_id=ticket.id,
                actor_account_id=actor_account_id,
                path="/api/v1/sla/scan",
                request_id=request_id,
                snapshot={
                    "ticket_no": ticket.ticket_no,
                    "status": ticket.status,
                    "priority": ticket.priority,
                    "overdue_stage": stage,
                    **deadline,
                },
            )
        )
    if tickets:
        await session.flush()
    return len(tickets), notifications_created


async def _reclaim_expired_dispatches(
    session: AsyncSession,
    current_time: datetime,
    actor_account_id: int | None,
    scan_request_id: str | uuid.UUID,
) -> tuple[int, int]:
    timeout_reassigned = 0
    notifications_created = 0
    timeout_dispatch_ids = list(
        (
            await session.scalars(
                select(DispatchRecord.id)
                .where(
                    DispatchRecord.status == "PENDING_ACCEPT",
                    DispatchRecord.accept_deadline_at < current_time,
                )
                .order_by(DispatchRecord.id.asc())
            )
        ).all()
    )
    for disp_id in timeout_dispatch_ids:
        locked = await _lock_expired_dispatch(session, disp_id, current_time)
        if locked is None:
            continue
        disp_ticket, disp = locked
        ticket_is_dispatched = disp_ticket.status == "DISPATCHED"

        await transition_dispatch(
            session,
            disp,
            "TIMEOUT_REASSIGNED",
            actor_account_id=actor_account_id,
            action="DISPATCH_TIMEOUT_REASSIGNED",
            reason="accept_deadline_at expired",
            now=current_time,
            request_id=scan_request_id,
            audit_meta={"path": "/api/v1/sla/scan"},
            persist_audit=True,
        )
        timeout_reassigned += 1

        if disp.rework_order_id is not None:
            rework = await session.scalar(
                select(ReworkOrder)
                .where(ReworkOrder.id == disp.rework_order_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if rework is not None and rework.status == "DISPATCHED":
                await transition_rework(
                    session,
                    rework,
                    "PENDING_DISPATCH",
                    actor_account_id=actor_account_id,
                    action="DISPATCH_TIMEOUT_REASSIGNED",
                    now=current_time,
                    request_id=scan_request_id,
                    audit_meta={"path": "/api/v1/sla/scan"},
                    persist_audit=True,
                )

        if ticket_is_dispatched:
            admin_ids = await list_region_admin_ids(
                session, disp_ticket.region_id, now=current_time
            )
            unique_recipients = list(
                dict.fromkeys([*admin_ids, disp.technician_account_id])
            )
            await transition_ticket(
                session,
                disp_ticket,
                "PENDING_DISPATCH",
                actor_account_id=actor_account_id,
                action="DISPATCH_TIMEOUT_REASSIGNED",
                now=current_time,
                request_id=scan_request_id,
                audit_meta={"path": "/api/v1/sla/scan"},
                snapshot_extra={
                    "dispatch_id": disp.id,
                    "timed_out_technician_id": disp.technician_account_id,
                },
                notify=[("DISPATCH_TIMEOUT_REASSIGNED", unique_recipients)],
                persist_audit=True,
            )
            notifications_created += len(unique_recipients)

    return timeout_reassigned, notifications_created


async def _lock_expired_dispatch(
    session: AsyncSession, dispatch_id: int, current_time: datetime
) -> tuple[FaultTicket, DispatchRecord] | None:
    """按工单、派工顺序跳过锁定行，并在持锁后复核到期条件。"""
    probe = await session.scalar(
        select(DispatchRecord.ticket_id).where(DispatchRecord.id == dispatch_id)
    )
    if probe is None:
        return None
    disp_ticket = await session.scalar(
        select(FaultTicket)
        .where(FaultTicket.id == probe)
        .with_for_update(skip_locked=True)
        .execution_options(populate_existing=True)
    )
    if disp_ticket is None:
        return None
    disp = await session.scalar(
        select(DispatchRecord)
        .where(DispatchRecord.id == dispatch_id)
        .with_for_update(skip_locked=True)
        .execution_options(populate_existing=True)
    )
    if (
        disp is None
        or disp.ticket_id != probe
        or disp.status != "PENDING_ACCEPT"
        or ensure_utc(disp.accept_deadline_at) >= current_time
    ):
        return None
    return disp_ticket, disp
