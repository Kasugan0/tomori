"""活跃单查询和唯一约束冲突翻译。"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable
from contextlib import asynccontextmanager
from typing import Protocol

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from tomori.models.fault_ticket import FaultTicket
from tomori.services.exceptions import DUPLICATE_ACTIVE_TICKET, AppError

# 活跃单部分唯一索引名（`fault_tickets`），并发冲突翻译的唯一判据。
_ACTIVE_TICKET_CONSTRAINT = "uq_fault_tickets_active_point_type"


class ActiveTicketFinder(Protocol):
    def __call__(
        self, session: AsyncSession, *, lighting_point_id: int, fault_type: str
    ) -> Awaitable[FaultTicket | None]: ...


async def _find_active_duplicate_ticket(
    session: AsyncSession,
    *,
    lighting_point_id: int,
    fault_type: str,
) -> FaultTicket | None:
    return (
        await session.scalars(
            select(FaultTicket).where(
                FaultTicket.lighting_point_id == lighting_point_id,
                FaultTicket.fault_type == fault_type,
                FaultTicket.status.notin_(("CLOSED", "CANCELLED")),
            )
        )
    ).first()


def _duplicate_error(existing: FaultTicket) -> AppError:
    """`409` 三字段 details 被前端用于渲染「查看既有工单」链接，属冻结契约。"""
    return AppError(
        DUPLICATE_ACTIVE_TICKET,
        "该照明点位已存在同类型的活跃故障单",
        {
            "existing_ticket_id": existing.id,
            "existing_ticket_no": existing.ticket_no,
            "existing_status": existing.status,
        },
    )


def _is_active_duplicate_violation(exc: IntegrityError) -> bool:
    """仅当 23505 来自活跃单部分唯一索引时才算业务冲突（撞号等真缺陷必须继续上抛）。"""
    return getattr(getattr(exc.orig, "diag", None), "constraint_name", None) == (
        _ACTIVE_TICKET_CONSTRAINT
    )


@asynccontextmanager
async def active_ticket_savepoint(
    session: AsyncSession,
    *,
    lighting_point_id: int,
    fault_type: str,
    find_duplicate: ActiveTicketFinder,
    current_ticket_id: int | None = None,
) -> AsyncIterator[None]:
    """回滚保存点后查找冲突单，只翻译活跃单部分唯一索引错误。

    Args:
        session: 持有外层事务的会话。
        lighting_point_id: 进入保存点前取得的点位 ID，回滚后无需读取 ORM 属性。
        fault_type: 本次写入的故障类型。
        find_duplicate: 回滚后使用同一会话查询活跃单的函数。
        current_ticket_id: 确认草稿时排除的当前单号 ID。

    Raises:
        AppError: 指定活跃单唯一索引冲突，且可以确定冲突工单。
        IntegrityError: 其他完整性错误，或未能确定冲突工单。
    """
    try:
        async with session.begin_nested():
            yield
    except IntegrityError as exc:
        if not _is_active_duplicate_violation(exc):
            raise
        conflict = await find_duplicate(
            session, lighting_point_id=lighting_point_id, fault_type=fault_type
        )
        if conflict is None or (
            current_ticket_id is not None and conflict.id == current_ticket_id
        ):
            raise
        raise _duplicate_error(conflict) from exc
