"""派工事务内的身份复核与行锁查询。"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from tomori.models.dispatch_record import DispatchRecord
from tomori.models.fault_ticket import FaultTicket
from tomori.models.rework_order import ReworkOrder
from tomori.services.exceptions import (
    INVALID_STATE_TRANSITION,
    RESOURCE_NOT_FOUND,
    AppError,
)


async def _resolve_locked_ticket(
    session: AsyncSession,
    ticket_id: int,
) -> FaultTicket:
    loaded = await session.scalar(
        select(FaultTicket)
        .where(FaultTicket.id == ticket_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if loaded is None:
        raise AppError(
            RESOURCE_NOT_FOUND,
            "故障工单不存在",
            {"resource_type": "FAULT_TICKET", "resource_id": ticket_id},
        )
    return loaded


async def _resolve_locked_dispatch_and_ticket(
    session: AsyncSession,
    *,
    dispatch_id: int | None,
    dispatch: DispatchRecord | None,
    ticket: FaultTicket | None,
    dispatch_no_key_update: bool = False,
) -> tuple[DispatchRecord, FaultTicket]:
    """按 ticket → dispatch 加锁，并在等待行锁后刷新 ORM 状态。"""
    target_id = dispatch_id
    if target_id is None and dispatch is not None:
        target_id = dispatch.id
    if target_id is None:
        raise ValueError("Either dispatch_id or dispatch must be provided")
    ticket_id = await session.scalar(
        select(DispatchRecord.ticket_id).where(DispatchRecord.id == target_id)
    )
    if ticket_id is None:
        raise AppError(
            RESOURCE_NOT_FOUND,
            "派工记录不存在",
            {"resource_type": "DISPATCH", "resource_id": target_id},
        )
    locked_ticket = await session.scalar(
        select(FaultTicket)
        .where(FaultTicket.id == ticket_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if locked_ticket is None:
        raise AppError(
            RESOURCE_NOT_FOUND,
            "关联故障工单不存在",
            {"resource_type": "FAULT_TICKET", "resource_id": ticket_id},
        )
    locked_dispatch = await session.scalar(
        select(DispatchRecord)
        .where(DispatchRecord.id == target_id)
        .with_for_update(key_share=dispatch_no_key_update)
        .execution_options(populate_existing=True)
    )
    if locked_dispatch is None or locked_dispatch.ticket_id != ticket_id:
        raise AppError(
            RESOURCE_NOT_FOUND,
            "派工记录不存在或关联工单已变更",
            {"resource_type": "DISPATCH", "resource_id": target_id},
        )
    return locked_dispatch, locked_ticket


async def _clock_time(session: AsyncSession) -> datetime:
    timestamp = await session.scalar(select(func.clock_timestamp()))
    if not isinstance(timestamp, datetime):
        raise TypeError("clock_timestamp() must return a datetime")
    return timestamp


def _check_locked_region(ticket: FaultTicket, region_id: int) -> None:
    if ticket.region_id != region_id:
        raise AppError(
            INVALID_STATE_TRANSITION,
            "加锁期间工单所属区域已变更，请重新读取后重试",
            {"entity": "fault_tickets", "ticket_id": ticket.id},
        )


async def lock_pending_rework(
    session: AsyncSession, ticket: FaultTicket
) -> ReworkOrder | None:
    """在工单行锁之后锁定可派工的返修单。"""
    # 拒单或超时回收后，工单可处于 PENDING_DISPATCH。
    if not ticket.confirmed_by_inspector or ticket.status not in {
        "PENDING_DISPATCH",
        "REWORK_PENDING_DISPATCH",
    }:
        return None
    rework: ReworkOrder | None = await session.scalar(
        select(ReworkOrder)
        .where(
            ReworkOrder.ticket_id == ticket.id,
            ReworkOrder.status == "PENDING_DISPATCH",
            ReworkOrder.requires_manual_review.is_(False),
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return rework


async def lock_active_dispatch(
    session: AsyncSession, ticket: FaultTicket
) -> DispatchRecord | None:
    """在工单行锁之后锁定改派目标，并刷新等待期间可能变化的状态。"""
    if ticket.status != "DISPATCHED":
        return None
    dispatch: DispatchRecord | None = await session.scalar(
        select(DispatchRecord)
        .where(
            DispatchRecord.ticket_id == ticket.id,
            DispatchRecord.status.in_(("PENDING_ACCEPT", "ACCEPTED")),
        )
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    )
    return dispatch


async def lock_linked_rework(
    session: AsyncSession, dispatch: DispatchRecord, expected_status: str
) -> ReworkOrder | None:
    """在工单和派工行锁之后锁定关联返修单，仅返回可转换的状态。"""
    if dispatch.rework_order_id is None:
        return None
    rework = await session.scalar(
        select(ReworkOrder)
        .where(ReworkOrder.id == dispatch.rework_order_id)
        .with_for_update()
    )
    if rework is not None and rework.status == expected_status:
        return rework
    return None
