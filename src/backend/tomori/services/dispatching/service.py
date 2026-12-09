"""区域授权派工、候选人启发式排序推荐、接单/拒单/升级/完工与维修过程服务。

严格遵循 `docs/DESIGN.md` §2.1 (A6–A10, A14) / §2.2 (B1–B7) / §3.2 与
`docs/API.md` §2.3 / §2.4 / §7.2 / §7.3：
- 全部状态机表 (`fault_tickets`, `dispatch_records`, `rework_orders`) 的 `status`
  仅通过 `tomori.services.state_machine` 修改，本模块绝不直接赋值 `.status`。
- 403（操作人无权 / 区域授权失效）与 422（被指派维修员不合格
  `DISPATCH_TECHNICIAN_NOT_ELIGIBLE` / `TECHNICIAN_OVERLOADED`）严格分界。
- 完工及安全检查开启时，一次性收集电气安全检查全部缺失项并抛出
  `ELECTRICAL_SAFETY_CHECK_REQUIRED`。
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime, timedelta
from typing import Any, Final

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from tomori.db.types import ensure_utc
from tomori.models.account import Account
from tomori.models.audit_log import AuditLog
from tomori.models.dispatch_record import DispatchRecord
from tomori.models.fault_ticket import FaultTicket
from tomori.models.material_usage import MaterialUsage
from tomori.models.repair_process import RepairProcess
from tomori.models.rework_order import ReworkOrder
from tomori.models.scope_authorization import ScopeAuthorization
from tomori.schemas.dispatch import (
    CompleteRepairIn,
    DispatchEscalateIn,
    DispatchRejectIn,
    TicketDispatchIn,
    TicketReassignIn,
)
from tomori.services.auth import (
    get_account_role_code,
    has_valid_region_scope,
)
from tomori.services.dispatching.candidates import (
    _build_candidate_snapshot,
    _is_scope_valid_at,
)
from tomori.services.dispatching.locks import (
    _check_locked_region,
    _clock_time,
    _resolve_locked_dispatch_and_ticket,
    _resolve_locked_ticket,
    lock_active_dispatch,
    lock_linked_rework,
    lock_pending_rework,
)
from tomori.services.dispatching.repair import (
    _list_region_inspector_ids,
    add_material_usages,
    save_completed_repair,
)
from tomori.services.exceptions import (
    AI_CANDIDATE_NOT_CONFIRMED,
    DISPATCH_TECHNICIAN_NOT_ELIGIBLE,
    FORBIDDEN_REGION_SCOPE,
    FORBIDDEN_ROLE,
    INVALID_STATE_TRANSITION,
    RESOURCE_NOT_FOUND,
    TECHNICIAN_OVERLOADED,
    VALIDATION_ERROR,
    AppError,
)
from tomori.services.grading import get_active_rule
from tomori.services.scope_locks import acquire_scope_locks
from tomori.services.sla import compute_accept_deadline
from tomori.services.state_machine import (
    build_audit_entry,
    create_dispatch_record,
    enqueue_notifications,
    list_all_active_admin_ids,
    list_region_admin_ids,
    ticket_deep_link,
    transition_dispatch,
    transition_rework,
    transition_ticket,
)

__all__ = [
    "accept_dispatch",
    "complete_dispatch",
    "dispatch_ticket",
    "escalate_dispatch",
    "reassign_ticket",
    "reject_dispatch",
    "verify_technician_eligible",
]

_DISPATCH_REJECT_ESCALATION_THRESHOLD: Final[int] = 3


async def _count_active_dispatches(session: AsyncSession, account_id: int) -> int:
    cnt = await session.scalar(
        select(func.count(DispatchRecord.id)).where(
            DispatchRecord.technician_account_id == account_id,
            DispatchRecord.status.in_(("PENDING_ACCEPT", "ACCEPTED")),
        )
    )
    return int(cnt or 0)


def _accept_window_timedelta(policy: Mapping[str, Any] | None) -> timedelta:
    """接单防死锁窗口：`sla_policy.response_minutes` 正整数优先，否则法定 48h。"""
    if policy is not None:
        minutes = policy.get("response_minutes")
        if isinstance(minutes, int) and not isinstance(minutes, bool) and minutes > 0:
            return timedelta(minutes=minutes)
        hours = policy.get("statutory_deadline_hours")
        if isinstance(hours, int) and not isinstance(hours, bool) and hours > 0:
            return timedelta(hours=hours)
    return timedelta(hours=48)


async def _resolve_accept_deadline(
    session: AsyncSession, ticket: FaultTicket, ts: datetime
) -> datetime:
    """派工接单防死锁时限 = 新派工时刻 + 既有接单窗口（上限为票 repair_deadline_at）。

    `repair_deadline_at` 仍在未来时沿用 `sla.compute_accept_deadline` 语义
    （`min(ts + response_minutes, repair_deadline)`，`response_minutes=null` 时即
    `repair_deadline`）；已逾期或缺失时回退 `ts + 接单窗口`，不得沿用已过期时间，
    否则派工即刻死锁（接单 422 → SLA 回收 → 再派工循环）。
    """
    loaded = await get_active_rule(session, "sla_policy")
    policy = loaded[1] if loaded is not None else None
    repair_deadline = ticket.repair_deadline_at
    if repair_deadline is not None:
        computed = compute_accept_deadline(ts, ensure_utc(repair_deadline), policy)
        if computed > ts:
            return computed
    return ts + _accept_window_timedelta(policy)


async def _lock_dispatch_assignment(
    session: AsyncSession,
    *,
    ticket_id: int | None,
    ticket: FaultTicket | None,
    actor_id: int,
    technician_id: int,
) -> tuple[FaultTicket, Account | None]:
    target_id = (
        ticket_id
        if ticket_id is not None
        else ticket.id
        if ticket is not None
        else None
    )
    if target_id is None:
        raise ValueError("Either ticket_id or ticket must be provided")
    region_id = await session.scalar(
        select(FaultTicket.region_id).where(FaultTicket.id == target_id)
    )
    if region_id is None:
        raise AppError(
            RESOURCE_NOT_FOUND,
            "故障工单不存在",
            {"resource_type": "FAULT_TICKET", "resource_id": target_id},
        )
    keys = ((actor_id, region_id, "MANAGE"), (technician_id, region_id, "REPAIR"))
    account_query = (
        select(Account)
        .where(Account.id == technician_id)
        .execution_options(populate_existing=True)
    )
    account = await session.scalar(account_query.with_for_update(key_share=True))
    await acquire_scope_locks(session, ((key, "shared") for key in keys))
    target_ticket = await _resolve_locked_ticket(session, target_id)
    _check_locked_region(target_ticket, region_id)
    return target_ticket, account


async def _resolve_repair_scope(
    session: AsyncSession,
    *,
    region_id: int,
    technician_account_id: int,
    scope_authorization_id: int,
    now: datetime,
) -> ScopeAuthorization:
    provided = await session.scalar(
        select(ScopeAuthorization)
        .where(ScopeAuthorization.id == scope_authorization_id)
        .execution_options(populate_existing=True)
    )
    # 调用方提交的授权 ID 必须精确匹配该维修员 + 本区 + REPAIR；
    # 不存在/张冠李戴/错类型一律 422，禁止静默替换为其他有效授权（反静默失败）
    if (
        provided is None
        or provided.account_id != technician_account_id
        or provided.region_id != region_id
        or provided.scope_type != "REPAIR"
    ):
        raise AppError(
            DISPATCH_TECHNICIAN_NOT_ELIGIBLE,
            "提交的 scope_authorization_id 无效或与目标维修员/区域/授权类型不匹配",
            {
                "reason": "NO_REGION_SCOPE",
                "account_id": technician_account_id,
                "region_id": region_id,
                "scope_authorization_id": scope_authorization_id,
            },
        )
    if not _is_scope_valid_at(provided, now):
        raise AppError(
            DISPATCH_TECHNICIAN_NOT_ELIGIBLE,
            "目标维修人员在该运维区域的维修授权已停用或已过期",
            {
                "reason": "SCOPE_EXPIRED",
                "account_id": technician_account_id,
                "region_id": region_id,
                "scope_authorization_id": provided.id,
            },
        )
    return provided


async def verify_technician_eligible(
    session: AsyncSession,
    *,
    ticket: FaultTicket,
    technician_account_id: int,
    scope_authorization_id: int,
    account: Account | None,
    now: datetime,
) -> tuple[Account, ScopeAuthorization, int, int]:
    """持目标账号容量锁和区域授权后复核维修员资格。"""
    ts = ensure_utc(now)
    if account is None:
        raise AppError(
            RESOURCE_NOT_FOUND,
            "目标维修人员账号不存在",
            {"resource_type": "ACCOUNT", "resource_id": technician_account_id},
        )

    role_code = await get_account_role_code(session, account.id)
    if role_code != "TECHNICIAN":
        raise AppError(
            DISPATCH_TECHNICIAN_NOT_ELIGIBLE,
            "目标账号不是维修人员角色",
            {
                "reason": "WRONG_ROLE",
                "account_id": account.id,
                "role_code": role_code,
            },
        )

    if account.status != "ACTIVE":
        raise AppError(
            DISPATCH_TECHNICIAN_NOT_ELIGIBLE,
            "目标维修人员账号已停用或锁定",
            {
                "reason": "ACCOUNT_INACTIVE",
                "account_id": account.id,
                "status": account.status,
            },
        )

    scope = await _resolve_repair_scope(
        session,
        region_id=ticket.region_id,
        technician_account_id=technician_account_id,
        scope_authorization_id=scope_authorization_id,
        now=ts,
    )

    active_count = await _count_active_dispatches(session, technician_account_id)
    if active_count >= account.max_active_dispatch:
        raise AppError(
            TECHNICIAN_OVERLOADED,
            "目标维修人员当前在途工单数已达上限",
            {
                "reason": "OVERLOADED",
                "account_id": technician_account_id,
                "active_dispatch_count": active_count,
                "max_active_dispatch": account.max_active_dispatch,
            },
        )

    return account, scope, active_count, account.max_active_dispatch


async def _require_manage_scope(
    session: AsyncSession,
    *,
    actor: Account,
    ticket: FaultTicket,
    at: datetime,
    on_manage_denied: Callable[[FaultTicket], Awaitable[None]] | None,
) -> None:
    scope = await has_valid_region_scope(
        session,
        account_id=actor.id,
        region_id=ticket.region_id,
        scope_type="MANAGE",
        at=at,
    )
    if scope is None:
        if on_manage_denied is not None:
            await on_manage_denied(ticket)
        raise AppError(
            FORBIDDEN_REGION_SCOPE,
            "您没有该运维区域的对应业务范围授权",
            {"region_id": ticket.region_id, "required_scope": "MANAGE"},
        )


async def _require_no_active_dispatch(
    session: AsyncSession, target_ticket: FaultTicket
) -> None:
    existing_active = await session.scalar(
        select(DispatchRecord).where(
            DispatchRecord.ticket_id == target_ticket.id,
            DispatchRecord.status.in_(("PENDING_ACCEPT", "ACCEPTED")),
        )
    )
    if existing_active is not None:
        raise AppError(
            INVALID_STATE_TRANSITION,
            "该工单已存在活跃派工记录，请使用改派流程",
            {
                "entity": "dispatch_records",
                "ticket_id": target_ticket.id,
                "existing_dispatch_id": existing_active.id,
                "existing_status": existing_active.status,
            },
        )


def _require_confirmed_pending_ticket(target_ticket: FaultTicket) -> None:
    if not target_ticket.confirmed_by_inspector:
        raise AppError(
            AI_CANDIDATE_NOT_CONFIRMED,
            "AI 故障候选尚未经巡查员人工确认，禁止派工",
            {"ticket_id": target_ticket.id, "status": target_ticket.status},
        )

    if target_ticket.status not in {"PENDING_DISPATCH", "REWORK_PENDING_DISPATCH"}:
        raise AppError(
            INVALID_STATE_TRANSITION,
            f"当前工单状态 {target_ticket.status} 不允许派工",
            {
                "entity": "fault_tickets",
                "from_status": target_ticket.status,
                "to_status": "DISPATCHED",
                "allowed_from": ["PENDING_DISPATCH", "REWORK_PENDING_DISPATCH"],
            },
        )


async def _dispatch_rework(
    session: AsyncSession,
    target_ticket: FaultTicket,
    rework: ReworkOrder | None,
    actor: Account,
    ts: datetime,
) -> AuditLog | None:
    if target_ticket.status == "REWORK_PENDING_DISPATCH" and rework is None:
        raise AppError(
            INVALID_STATE_TRANSITION,
            "返修待派工单缺少可用的活跃返修单",
            {"entity": "rework_orders", "ticket_id": target_ticket.id},
        )
    if rework is None:
        return None
    return await transition_rework(
        session,
        rework,
        to_status="DISPATCHED",
        actor_account_id=actor.id,
        now=ts,
        persist_audit=False,
    )


def _record_reassignment(
    session: AsyncSession,
    *,
    target_ticket: FaultTicket,
    old_dispatch: DispatchRecord,
    new_dispatch: DispatchRecord,
    old_tech_id: int,
    tech_account: Account,
    actor: Account,
    actor_role_code: str,
    payload: TicketReassignIn,
) -> AuditLog:
    notification_payload = {
        "ticket_id": target_ticket.id,
        "old_dispatch_id": old_dispatch.id,
        "new_dispatch_id": new_dispatch.id,
        "deep_link": ticket_deep_link(target_ticket.id),
    }
    for event_type, recipient_id, related_dispatch_id in (
        ("TICKET_DISPATCHED", tech_account.id, new_dispatch.id),
        ("DISPATCH_TIMEOUT_REASSIGNED", old_tech_id, old_dispatch.id),
    ):
        enqueue_notifications(
            session,
            [recipient_id],
            event_type,
            title=f"工单 {target_ticket.ticket_no} 派工已改派",
            body=f"工单 {target_ticket.ticket_no} 已改派：{payload.reason}",
            related_ticket_id=target_ticket.id,
            related_dispatch_id=related_dispatch_id,
            payload_json=notification_payload,
        )

    return build_audit_entry(
        action="TICKET_REASSIGNED",
        resource_type="DISPATCH",
        resource_id=new_dispatch.id,
        ticket_id=target_ticket.id,
        actor_account_id=actor.id,
        actor_username=actor.username,
        actor_role_code=actor_role_code,
        snapshot={
            "from_status": None,
            "to_status": new_dispatch.status,
            "old_dispatch_id": old_dispatch.id,
            "old_dispatch_status": old_dispatch.status,
            "old_technician_account_id": old_tech_id,
            "new_dispatch_id": new_dispatch.id,
            "new_technician_account_id": tech_account.id,
            "reason": payload.reason,
            "escalate": payload.escalate,
        },
    )


def _require_reassignable_ticket(target_ticket: FaultTicket) -> None:
    if target_ticket.status != "DISPATCHED":
        raise AppError(
            INVALID_STATE_TRANSITION,
            f"当前工单状态 {target_ticket.status} 不允许改派"
            "（仅 DISPATCHED 状态可改派）",
            {
                "entity": "fault_tickets",
                "from_status": target_ticket.status,
                "to_status": "DISPATCHED",
                "allowed_from": ["DISPATCHED"],
            },
        )


async def _authorize_assignment(
    session: AsyncSession,
    target_ticket: FaultTicket,
    account: Account | None,
    *,
    actor: Account,
    payload: TicketDispatchIn | TicketReassignIn,
    require_state: Callable[[FaultTicket], None],
    now: datetime | None,
    on_manage_denied: Callable[[FaultTicket], Awaitable[None]] | None,
) -> tuple[datetime, Account, ScopeAuthorization, int, int]:
    """Recheck both actors after all assignment locks have been acquired."""
    auth_time = await _clock_time(session)
    ts = ensure_utc(now) if now is not None else auth_time
    await _require_manage_scope(
        session,
        actor=actor,
        ticket=target_ticket,
        at=auth_time,
        on_manage_denied=on_manage_denied,
    )

    require_state(target_ticket)
    tech_account, scope, active_count, max_active = await verify_technician_eligible(
        session,
        ticket=target_ticket,
        technician_account_id=payload.technician_account_id,
        scope_authorization_id=payload.scope_authorization_id,
        account=account,
        now=auth_time,
    )

    return ts, tech_account, scope, active_count, max_active


async def _record_initial_dispatch(
    session: AsyncSession,
    ticket: FaultTicket,
    dispatch: DispatchRecord,
    *,
    actor: Account,
    actor_role_code: str,
    now: datetime,
    tech_account: Account,
    snapshot_extra: dict[str, Any],
) -> AuditLog:
    from_status = ticket.status
    ticket_audit = await transition_ticket(
        session,
        ticket,
        to_status="DISPATCHED",
        actor_account_id=actor.id,
        actor_username=actor.username,
        actor_role_code=actor_role_code,
        action="TICKET_DISPATCHED",
        now=now,
        snapshot_extra=snapshot_extra,
        persist_audit=False,
    )
    enqueue_notifications(
        session,
        [tech_account.id],
        "TICKET_DISPATCHED",
        title=f"工单 {ticket.ticket_no} 状态更新 ({ticket.status})",
        body=f"工单 {ticket.ticket_no} 已由 {from_status} 流转至 {ticket.status}。",
        related_ticket_id=ticket.id,
        related_dispatch_id=dispatch.id,
        payload_json={
            "ticket_id": ticket.id,
            "from_status": from_status,
            "to_status": ticket.status,
            "deep_link": ticket_deep_link(ticket.id),
        },
    )
    return ticket_audit


async def dispatch_ticket(
    session: AsyncSession,
    *,
    ticket_id: int | None = None,
    ticket: FaultTicket | None = None,
    payload: TicketDispatchIn,
    actor: Account,
    actor_role_code: str,
    now: datetime | None = None,
    on_manage_denied: Callable[[FaultTicket], Awaitable[None]] | None = None,
) -> tuple[DispatchRecord, FaultTicket, list[AuditLog]]:
    """执行工单派工（A6 / A14 + B1 + C3）。"""
    target_ticket, account = await _lock_dispatch_assignment(
        session,
        ticket_id=ticket_id,
        ticket=ticket,
        actor_id=actor.id,
        technician_id=payload.technician_account_id,
    )
    rework = await lock_pending_rework(session, target_ticket)
    ts, tech_account, scope, active_count, max_active = await _authorize_assignment(
        session,
        target_ticket,
        account,
        actor=actor,
        payload=payload,
        require_state=_require_confirmed_pending_ticket,
        now=now,
        on_manage_denied=on_manage_denied,
    )

    await _require_no_active_dispatch(session, target_ticket)

    rec_score, cand_snapshot = await _build_candidate_snapshot(
        session,
        ticket=target_ticket,
        tech_account=tech_account,
        scope=scope,
        active_count=active_count,
        max_active=max_active,
        dispatch_mode=payload.dispatch_mode,
        extra={"remark": payload.remark} if payload.remark is not None else None,
    )

    rework_audit = await _dispatch_rework(session, target_ticket, rework, actor, ts)
    rework_order_id = rework.id if rework is not None else None

    accept_deadline_at = await _resolve_accept_deadline(session, target_ticket, ts)
    target_ticket_id = target_ticket.id
    try:
        dispatch = await create_dispatch_record(
            session,
            ticket=target_ticket,
            technician_account_id=tech_account.id,
            scope_authorization_id=scope.id,
            dispatched_by_account_id=actor.id,
            dispatch_mode=payload.dispatch_mode,
            accept_deadline_at=accept_deadline_at,
            rework_order_id=rework_order_id,
            recommend_score=rec_score,
            candidate_snapshot_json=cand_snapshot,
            dispatched_at=ts,
        )
    except IntegrityError as exc:
        diag = getattr(exc.orig, "diag", None)
        constraint_name = getattr(diag, "constraint_name", None)
        if constraint_name != "uq_dispatch_records_active_ticket":
            raise
        raise AppError(
            INVALID_STATE_TRANSITION,
            "该工单当前已存在活跃派工记录",
            {"entity": "dispatch_records", "ticket_id": target_ticket_id},
        ) from exc

    snapshot_extra: dict[str, Any] = {
        "dispatch_id": dispatch.id,
        "technician_account_id": tech_account.id,
        "scope_authorization_id": scope.id,
        "dispatch_mode": payload.dispatch_mode,
    }
    if rework_order_id is not None:
        snapshot_extra["rework_order_id"] = rework_order_id

    ticket_audit = await _record_initial_dispatch(
        session,
        target_ticket,
        dispatch,
        actor=actor,
        actor_role_code=actor_role_code,
        now=ts,
        tech_account=tech_account,
        snapshot_extra=snapshot_extra,
    )
    dispatch_audit = build_audit_entry(
        action="TICKET_DISPATCHED",
        resource_type="DISPATCH",
        resource_id=dispatch.id,
        ticket_id=target_ticket.id,
        actor_account_id=actor.id,
        actor_username=actor.username,
        actor_role_code=actor_role_code,
        snapshot={"from_status": None, "to_status": dispatch.status, **snapshot_extra},
    )
    audits = [dispatch_audit, ticket_audit]
    if rework_audit is not None:
        audits.append(rework_audit)
    return dispatch, target_ticket, audits


async def reassign_ticket(
    session: AsyncSession,
    *,
    ticket_id: int | None = None,
    ticket: FaultTicket | None = None,
    payload: TicketReassignIn,
    actor: Account,
    actor_role_code: str,
    now: datetime | None = None,
    on_manage_denied: Callable[[FaultTicket], Awaitable[None]] | None = None,
) -> tuple[DispatchRecord, FaultTicket, list[AuditLog]]:
    target_ticket, account = await _lock_dispatch_assignment(
        session,
        ticket_id=ticket_id,
        ticket=ticket,
        actor_id=actor.id,
        technician_id=payload.technician_account_id,
    )
    old_dispatch = await lock_active_dispatch(session, target_ticket)
    ts, tech_account, scope, active_count, max_active = await _authorize_assignment(
        session,
        target_ticket,
        account,
        actor=actor,
        payload=payload,
        require_state=_require_reassignable_ticket,
        now=now,
        on_manage_denied=on_manage_denied,
    )

    if old_dispatch is None:
        raise AppError(
            INVALID_STATE_TRANSITION,
            "当前工单缺少可改派的活跃派工记录",
            {"entity": "dispatch_records", "ticket_id": target_ticket.id},
        )

    old_tech_id = old_dispatch.technician_account_id
    target_old_status = "ESCALATED" if payload.escalate else "CANCELLED"
    old_action = "DISPATCH_ESCALATED" if payload.escalate else "DISPATCH_CANCELLED"
    old_dispatch_audit = await transition_dispatch(
        session,
        old_dispatch,
        to_status=target_old_status,
        actor_account_id=actor.id,
        action=old_action,
        reason=payload.reason,
        now=ts,
        persist_audit=False,
    )
    await session.flush()

    rec_score, cand_snapshot = await _build_candidate_snapshot(
        session,
        ticket=target_ticket,
        tech_account=tech_account,
        scope=scope,
        active_count=active_count,
        max_active=max_active,
        dispatch_mode="REASSIGN",
        extra={
            "reassign_reason": payload.reason,
            "escalate": payload.escalate,
            "previous_dispatch_id": old_dispatch.id,
        },
    )

    accept_deadline_at = await _resolve_accept_deadline(session, target_ticket, ts)
    new_dispatch = await create_dispatch_record(
        session,
        ticket=target_ticket,
        technician_account_id=tech_account.id,
        scope_authorization_id=scope.id,
        dispatched_by_account_id=actor.id,
        dispatch_mode="REASSIGN",
        accept_deadline_at=accept_deadline_at,
        rework_order_id=old_dispatch.rework_order_id,
        recommend_score=rec_score,
        candidate_snapshot_json=cand_snapshot,
        dispatched_at=ts,
    )

    new_dispatch_audit = _record_reassignment(
        session,
        target_ticket=target_ticket,
        old_dispatch=old_dispatch,
        new_dispatch=new_dispatch,
        old_tech_id=old_tech_id,
        tech_account=tech_account,
        actor=actor,
        actor_role_code=actor_role_code,
        payload=payload,
    )
    return new_dispatch, target_ticket, [new_dispatch_audit, old_dispatch_audit]


async def _lock_acceptance(
    session: AsyncSession,
    *,
    dispatch_id: int | None,
    dispatch: DispatchRecord | None,
    ticket: FaultTicket | None,
    actor: Account,
) -> tuple[DispatchRecord, FaultTicket, ReworkOrder | None]:
    target_id = (
        dispatch_id
        if dispatch_id is not None
        else dispatch.id
        if dispatch is not None
        else None
    )
    if target_id is None:
        raise ValueError("Either dispatch_id or dispatch must be provided")
    identity = (
        await session.execute(
            select(DispatchRecord.ticket_id, FaultTicket.region_id)
            .join(FaultTicket, FaultTicket.id == DispatchRecord.ticket_id)
            .where(DispatchRecord.id == target_id)
        )
    ).one_or_none()
    if identity is None:
        raise AppError(
            RESOURCE_NOT_FOUND,
            "派工记录不存在",
            {"resource_type": "DISPATCH", "resource_id": target_id},
        )
    key = (actor.id, identity.region_id, "REPAIR")
    await acquire_scope_locks(session, [(key, "shared")])
    target_dispatch, target_ticket = await _resolve_locked_dispatch_and_ticket(
        session,
        dispatch_id=target_id,
        dispatch=dispatch,
        ticket=ticket,
        dispatch_no_key_update=True,
    )

    if target_ticket.id != identity.ticket_id:
        raise AppError(
            RESOURCE_NOT_FOUND,
            "派工记录不存在或关联工单已变更",
            {"resource_type": "DISPATCH", "resource_id": target_id},
        )
    _check_locked_region(target_ticket, identity.region_id)
    rework = None
    if (
        target_dispatch.rework_order_id is not None
        and target_dispatch.technician_account_id == actor.id
        and target_dispatch.status == "PENDING_ACCEPT"
    ):
        rework = await session.scalar(
            select(ReworkOrder)
            .where(ReworkOrder.id == target_dispatch.rework_order_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    return target_dispatch, target_ticket, rework


def _require_assignee(dispatch: DispatchRecord, actor: Account, message: str) -> None:
    if dispatch.technician_account_id != actor.id:
        raise AppError(
            FORBIDDEN_ROLE,
            message,
            {
                "dispatch_id": dispatch.id,
                "expected_technician_id": dispatch.technician_account_id,
                "actor_account_id": actor.id,
            },
        )


async def _require_acceptance(
    session: AsyncSession,
    target_dispatch: DispatchRecord,
    target_ticket: FaultTicket,
    actor: Account,
    auth_time: datetime,
    ts: datetime,
) -> None:
    _require_assignee(target_dispatch, actor, "仅被指派维修人员本人可执行接单操作")
    valid_scope = await has_valid_region_scope(
        session,
        account_id=actor.id,
        region_id=target_ticket.region_id,
        scope_type="REPAIR",
        at=auth_time,
    )
    if valid_scope is None:
        raise AppError(
            FORBIDDEN_REGION_SCOPE,
            "您在该运维区域的维修授权已被停用或已过期，无法接单",
            {
                "region_id": target_ticket.region_id,
                "required_scope": "REPAIR",
                "dispatch_id": target_dispatch.id,
            },
        )

    if target_dispatch.status != "PENDING_ACCEPT":
        raise AppError(
            INVALID_STATE_TRANSITION,
            f"派工记录当前状态 {target_dispatch.status} 不允许接单",
            {
                "entity": "dispatch_records",
                "from_status": target_dispatch.status,
                "to_status": "ACCEPTED",
                "allowed_from": ["PENDING_ACCEPT"],
            },
        )

    accept_deadline = ensure_utc(target_dispatch.accept_deadline_at)
    if ts > accept_deadline:
        raise AppError(
            INVALID_STATE_TRANSITION,
            "已超过派工接单截止时间，请等待 SLA 扫描回收或管理员改派",
            {
                "entity": "dispatch_records",
                "from_status": target_dispatch.status,
                "to_status": "ACCEPTED",
                "accept_deadline_at": accept_deadline.isoformat(),
                "now": ts.isoformat(),
            },
        )


async def accept_dispatch(
    session: AsyncSession,
    *,
    dispatch_id: int | None = None,
    dispatch: DispatchRecord | None = None,
    ticket: FaultTicket | None = None,
    actor: Account,
    actor_role_code: str,
    now: datetime | None = None,
) -> tuple[DispatchRecord, FaultTicket, list[AuditLog]]:
    """维修员接单（A7 + B2 + C4，接单时再次强校验区域 REPAIR 授权与接单时限）。"""
    target_dispatch, target_ticket, rework = await _lock_acceptance(
        session,
        dispatch_id=dispatch_id,
        dispatch=dispatch,
        ticket=ticket,
        actor=actor,
    )
    auth_time = await _clock_time(session)
    ts = ensure_utc(now) if now is not None else auth_time

    await _require_acceptance(
        session, target_dispatch, target_ticket, actor, auth_time, ts
    )
    dispatch_audit = await transition_dispatch(
        session,
        target_dispatch,
        to_status="ACCEPTED",
        actor_account_id=actor.id,
        action="DISPATCH_ACCEPTED",
        now=ts,
        persist_audit=False,
    )

    audits = [dispatch_audit]
    if rework is not None and rework.status == "DISPATCHED":
        rework_audit = await transition_rework(
            session,
            rework,
            to_status="IN_REPAIR",
            actor_account_id=actor.id,
            action="DISPATCH_ACCEPTED",
            now=ts,
            persist_audit=False,
        )
        audits.append(rework_audit)

    region_admin_ids = await list_region_admin_ids(session, target_ticket.region_id)
    snapshot_extra: dict[str, Any] = {"dispatch_id": target_dispatch.id}
    if target_dispatch.rework_order_id is not None:
        snapshot_extra["rework_order_id"] = target_dispatch.rework_order_id

    dispatch_audit.business_snapshot_json = {
        **(dispatch_audit.business_snapshot_json or {}),
        **snapshot_extra,
    }
    ticket_audit = await transition_ticket(
        session,
        target_ticket,
        to_status="IN_REPAIR",
        actor_account_id=actor.id,
        actor_username=actor.username,
        actor_role_code=actor_role_code,
        action="DISPATCH_ACCEPTED",
        now=ts,
        notify=[
            (
                "DISPATCH_ACCEPTED",
                [*region_admin_ids, target_ticket.reporter_account_id],
            )
        ],
        persist_audit=False,
    )
    audits.append(ticket_audit)
    return target_dispatch, target_ticket, audits


async def reject_dispatch(
    session: AsyncSession,
    *,
    dispatch_id: int | None = None,
    dispatch: DispatchRecord | None = None,
    ticket: FaultTicket | None = None,
    payload: DispatchRejectIn,
    actor: Account,
    actor_role_code: str,
    now: datetime | None = None,
) -> tuple[DispatchRecord, FaultTicket, list[AuditLog]]:
    """维修员拒单（A8 + B3；累计拒单 >= 3 次强制流转 MANUAL_REVIEW）。"""
    ts = ensure_utc(now)
    target_dispatch, target_ticket = await _resolve_locked_dispatch_and_ticket(
        session,
        dispatch_id=dispatch_id,
        dispatch=dispatch,
        ticket=ticket,
    )

    _require_assignee(target_dispatch, actor, "仅被指派维修人员本人可执行拒单操作")

    if target_dispatch.status != "PENDING_ACCEPT":
        raise AppError(
            INVALID_STATE_TRANSITION,
            f"派工记录当前状态 {target_dispatch.status} 不允许拒单",
            {
                "entity": "dispatch_records",
                "from_status": target_dispatch.status,
                "to_status": "REJECTED",
                "allowed_from": ["PENDING_ACCEPT"],
            },
        )

    reject_reason = payload.reject_reason.strip()
    if not reject_reason:
        raise AppError(
            VALIDATION_ERROR,
            "拒单原因 reject_reason 不能为空白",
            {"field": "reject_reason"},
        )

    dispatch_audit = await transition_dispatch(
        session,
        target_dispatch,
        to_status="REJECTED",
        actor_account_id=actor.id,
        action="DISPATCH_REJECTED",
        reason=reject_reason,
        now=ts,
        persist_audit=False,
    )

    target_ticket.dispatch_reject_count += 1
    exceeded = (
        target_ticket.dispatch_reject_count >= _DISPATCH_REJECT_ESCALATION_THRESHOLD
    )

    rework = await lock_linked_rework(session, target_dispatch, "DISPATCHED")
    audits = [dispatch_audit]
    if rework is not None:
        rework_audit = await transition_rework(
            session,
            rework,
            to_status="IN_MANUAL_REVIEW" if exceeded else "PENDING_DISPATCH",
            actor_account_id=actor.id,
            action="DISPATCH_REJECTED",
            now=ts,
            persist_audit=False,
        )
        audits.append(rework_audit)

    region_admin_ids = await list_region_admin_ids(session, target_ticket.region_id)
    notify_list: list[tuple[str, list[int]]] = [("DISPATCH_REJECTED", region_admin_ids)]
    if exceeded:
        all_admin_ids = await list_all_active_admin_ids(session)
        notify_list.append(("MANUAL_REVIEW_REQUIRED", all_admin_ids))

    snapshot_extra = {
        "dispatch_id": target_dispatch.id,
        "reject_reason": reject_reason,
        "dispatch_reject_count": target_ticket.dispatch_reject_count,
        "exceeded_threshold": exceeded,
    }

    dispatch_audit.business_snapshot_json = {
        **(dispatch_audit.business_snapshot_json or {}),
        **snapshot_extra,
    }
    ticket_audit = await transition_ticket(
        session,
        target_ticket,
        to_status="MANUAL_REVIEW" if exceeded else "PENDING_DISPATCH",
        actor_account_id=actor.id,
        actor_username=actor.username,
        actor_role_code=actor_role_code,
        action="DISPATCH_REJECTED",
        manual_review_reason="dispatch_reject_threshold_exceeded" if exceeded else None,
        now=ts,
        notify=notify_list,
        persist_audit=False,
    )
    audits.append(ticket_audit)
    return target_dispatch, target_ticket, audits


async def escalate_dispatch(
    session: AsyncSession,
    *,
    dispatch_id: int | None = None,
    dispatch: DispatchRecord | None = None,
    ticket: FaultTicket | None = None,
    payload: DispatchEscalateIn | None = None,
    escalate_reason: str | None = None,
    actor: Account,
    actor_role_code: str,
    now: datetime | None = None,
    request_id: str | uuid.UUID | None = None,
) -> tuple[DispatchRecord, FaultTicket]:
    """维修员异常升级（A10 + B6；直接持久化审计与通知）。"""
    ts = ensure_utc(now)
    target_dispatch, target_ticket = await _resolve_locked_dispatch_and_ticket(
        session,
        dispatch_id=dispatch_id,
        dispatch=dispatch,
        ticket=ticket,
    )

    _require_assignee(target_dispatch, actor, "仅被指派维修人员本人可发起异常升级")

    if target_dispatch.status != "ACCEPTED" or target_ticket.status != "IN_REPAIR":
        raise AppError(
            INVALID_STATE_TRANSITION,
            (
                f"仅已接单且维修中的工单允许异常升级"
                f"（派工={target_dispatch.status}, 工单={target_ticket.status}）"
            ),
            {
                "entity": "dispatch_records",
                "from_status": target_dispatch.status,
                "ticket_status": target_ticket.status,
                "to_status": "ESCALATED",
            },
        )

    raw_reason = (
        payload.escalate_reason if payload is not None else (escalate_reason or "")
    )
    resolved_reason = raw_reason.strip()
    if not resolved_reason:
        raise AppError(
            VALIDATION_ERROR,
            "异常升级原因 escalate_reason 不能为空白",
            {"field": "escalate_reason"},
        )

    audit_request_id = request_id if request_id is not None else uuid.uuid4()
    audit_meta = {
        "path": f"/api/v1/dispatches/{target_dispatch.id}/escalate",
        "actor_username": actor.username,
        "actor_role_code": actor_role_code,
    }
    await transition_dispatch(
        session,
        target_dispatch,
        to_status="ESCALATED",
        actor_account_id=actor.id,
        action="DISPATCH_ESCALATED",
        reason=resolved_reason,
        now=ts,
        request_id=audit_request_id,
        audit_meta=audit_meta,
        persist_audit=True,
    )

    rework = await lock_linked_rework(session, target_dispatch, "IN_REPAIR")
    if rework is not None:
        await transition_rework(
            session,
            rework,
            to_status="IN_MANUAL_REVIEW",
            actor_account_id=actor.id,
            action="DISPATCH_ESCALATED",
            now=ts,
            note=resolved_reason,
            request_id=audit_request_id,
            audit_meta=audit_meta,
            persist_audit=True,
        )

    all_admin_ids = await list_all_active_admin_ids(session)
    await transition_ticket(
        session,
        target_ticket,
        to_status="MANUAL_REVIEW",
        actor_account_id=actor.id,
        actor_username=actor.username,
        actor_role_code=actor_role_code,
        action="DISPATCH_ESCALATED",
        manual_review_reason=resolved_reason,
        now=ts,
        snapshot_extra={
            "dispatch_id": target_dispatch.id,
            "escalate_reason": resolved_reason,
        },
        notify=[
            ("TICKET_ESCALATED", all_admin_ids),
            ("MANUAL_REVIEW_REQUIRED", all_admin_ids),
        ],
        request_id=audit_request_id,
        audit_meta=audit_meta,
        persist_audit=True,
    )
    return target_dispatch, target_ticket


async def complete_dispatch(
    session: AsyncSession,
    *,
    dispatch_id: int | None = None,
    dispatch: DispatchRecord | None = None,
    ticket: FaultTicket | None = None,
    payload: CompleteRepairIn,
    actor: Account,
    actor_role_code: str,
    now: datetime | None = None,
) -> tuple[
    DispatchRecord, FaultTicket, RepairProcess, list[MaterialUsage], list[AuditLog]
]:
    """维修完工提交（A9 + B5 + C5 + 电气安全 6 件套强制收集全部缺失项）。"""
    ts = ensure_utc(now)
    target_dispatch, target_ticket = await _resolve_locked_dispatch_and_ticket(
        session,
        dispatch_id=dispatch_id,
        dispatch=dispatch,
        ticket=ticket,
    )

    _require_assignee(target_dispatch, actor, "仅被指派维修人员本人可提交维修完工")

    if target_dispatch.status != "ACCEPTED" or target_ticket.status != "IN_REPAIR":
        raise AppError(
            INVALID_STATE_TRANSITION,
            (
                f"仅维修中工单允许提交完工"
                f"（派工={target_dispatch.status}, 工单={target_ticket.status}）"
            ),
            {
                "entity": "fault_tickets",
                "from_status": target_ticket.status,
                "dispatch_status": target_dispatch.status,
                "to_status": "PENDING_ACCEPTANCE",
            },
        )

    repair_process = await save_completed_repair(
        session,
        dispatch_id=target_dispatch.id,
        ticket_id=target_ticket.id,
        actor_id=actor.id,
        payload=payload,
        now=ts,
    )

    target_dispatch.completed_repair_id = repair_process.id
    dispatch_audit = await transition_dispatch(
        session,
        target_dispatch,
        to_status="COMPLETED",
        actor_account_id=actor.id,
        action="REPAIR_COMPLETED",
        now=ts,
        persist_audit=False,
    )
    await session.flush()

    material_usages = add_material_usages(
        session,
        repair_process_id=repair_process.id,
        ticket_id=target_ticket.id,
        items=payload.materials,
    )
    if material_usages:
        await session.flush()

    state_audits = [dispatch_audit]
    rework = await lock_linked_rework(session, target_dispatch, "IN_REPAIR")
    if rework is not None:
        rework_audit = await transition_rework(
            session,
            rework,
            to_status="PENDING_ACCEPTANCE",
            actor_account_id=actor.id,
            now=ts,
            persist_audit=False,
        )
        state_audits.append(rework_audit)

    inspector_ids = await _list_region_inspector_ids(
        session, target_ticket.region_id, at=ts
    )
    notify_recipients = [target_ticket.reporter_account_id, *inspector_ids]

    snapshot_extra: dict[str, Any] = {
        "dispatch_id": target_dispatch.id,
        "repair_process_id": repair_process.id,
        "material_count": len(material_usages),
    }
    if target_dispatch.rework_order_id is not None:
        snapshot_extra["rework_order_id"] = target_dispatch.rework_order_id

    ticket_audit = await transition_ticket(
        session,
        target_ticket,
        to_status="PENDING_ACCEPTANCE",
        actor_account_id=actor.id,
        actor_username=actor.username,
        actor_role_code=actor_role_code,
        action="REPAIR_COMPLETED",
        now=ts,
        notify=[("REPAIR_COMPLETED", notify_recipients)],
        persist_audit=False,
    )
    operation_audit = build_audit_entry(
        action="REPAIR_COMPLETED",
        resource_type="REPAIR",
        resource_id=repair_process.id,
        ticket_id=target_ticket.id,
        actor_account_id=actor.id,
        actor_username=actor.username,
        actor_role_code=actor_role_code,
        snapshot=snapshot_extra,
    )
    return (
        target_dispatch,
        target_ticket,
        repair_process,
        material_usages,
        [operation_audit, *state_audits, ticket_audit],
    )
