"""故障单列表的可见性、筛选和分页查询。"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import Select, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from tomori.api.deps import CurrentPrincipal
from tomori.models.dispatch_record import DispatchRecord
from tomori.models.fault_ticket import FaultTicket
from tomori.models.lighting_point import LightingPoint
from tomori.models.maintenance_region import MaintenanceRegion
from tomori.schemas.common import (
    FaultType,
    PaginatedResponse,
    PriorityCode,
    TicketStatus,
)
from tomori.schemas.ticket import FaultTicketOut
from tomori.services.auth import get_authorized_region_ids
from tomori.services.exceptions import VALIDATION_ERROR, AppError
from tomori.services.tickets.detail import ticket_to_out

type _TicketSelect = Select[tuple[FaultTicket, str, str, str]]


def _assigned_to(account_id: int) -> ColumnElement[bool]:
    assigned_tickets = select(DispatchRecord.ticket_id).where(
        DispatchRecord.technician_account_id == account_id
    )
    return FaultTicket.id.in_(assigned_tickets)


async def _scope_tickets(
    stmt: _TicketSelect, session: AsyncSession, principal: CurrentPrincipal
) -> _TicketSelect | None:
    role = principal.role_code
    if role == "ADMIN":
        return stmt
    account_id = principal.account.id
    scope_type = "INSPECT" if role == "INSPECTOR" else "REPAIR"
    allowed_regions = await get_authorized_region_ids(
        session, account_id, scope_type=scope_type
    )
    if role == "TECHNICIAN":
        assigned = _assigned_to(account_id)
        if not allowed_regions:
            return stmt.where(assigned)
        return stmt.where(or_(FaultTicket.region_id.in_(allowed_regions), assigned))
    if not allowed_regions:
        return None
    return stmt.where(FaultTicket.region_id.in_(allowed_regions))


def _filter_tickets(
    stmt: _TicketSelect,
    *,
    ticket_status: TicketStatus | None,
    priority: PriorityCode | None,
    fault_type: FaultType | None,
    region_id: int | None,
    lighting_point_id: int | None,
    reporter_account_id: int | None,
    technician_account_id: int | None,
    is_sla_overdue: bool | None,
    keyword: str | None,
    created_from: datetime | None,
    created_to: datetime | None,
) -> _TicketSelect:
    for column, value in (
        (FaultTicket.status, ticket_status),
        (FaultTicket.priority, priority),
        (FaultTicket.fault_type, fault_type),
        (FaultTicket.region_id, region_id),
        (FaultTicket.lighting_point_id, lighting_point_id),
        (FaultTicket.reporter_account_id, reporter_account_id),
    ):
        if value is not None:
            stmt = stmt.where(column == value)
    if technician_account_id is not None:
        stmt = stmt.where(_assigned_to(technician_account_id))
    if is_sla_overdue is not None:
        stmt = stmt.where(FaultTicket.is_sla_overdue.is_(is_sla_overdue))
    if created_from is not None:
        stmt = stmt.where(FaultTicket.created_at >= created_from)
    if created_to is not None:
        stmt = stmt.where(FaultTicket.created_at <= created_to)
    term = keyword.strip() if keyword else ""
    if term:
        pattern = f"%{term}%"
        stmt = stmt.where(
            or_(
                FaultTicket.ticket_no.ilike(pattern),
                FaultTicket.title.ilike(pattern),
                LightingPoint.point_code.ilike(pattern),
                LightingPoint.name.ilike(pattern),
            )
        )
    return stmt


async def _paginate_tickets(
    stmt: _TicketSelect,
    session: AsyncSession,
    *,
    sort: str,
    order: str,
    page: int,
    page_size: int,
) -> PaginatedResponse[FaultTicketOut]:
    total = (
        await session.scalar(select(func.count()).select_from(stmt.subquery()))
    ) or 0
    sort_col = {
        "created_at": FaultTicket.created_at,
        "updated_at": FaultTicket.updated_at,
        "repair_deadline_at": FaultTicket.repair_deadline_at,
        "priority": FaultTicket.priority,
        "id": FaultTicket.id,
    }.get(sort, FaultTicket.created_at)
    order_expr = sort_col.asc() if order.lower() == "asc" else sort_col.desc()
    rows = (
        await session.execute(
            stmt.order_by(order_expr, FaultTicket.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    ).all()
    items = [
        ticket_to_out(
            ticket,
            region_name=region_name,
            point_code=point_code,
            point_name=point_name,
        )
        for ticket, region_name, point_code, point_name in rows
    ]
    return PaginatedResponse[FaultTicketOut](
        items=items, total=int(total), page=page, page_size=page_size
    )


async def list_visible_tickets(
    session: AsyncSession,
    principal: CurrentPrincipal,
    *,
    ticket_status: TicketStatus | None,
    priority: PriorityCode | None,
    fault_type: FaultType | None,
    region_id: int | None,
    lighting_point_id: int | None,
    reporter_account_id: int | None,
    technician_account_id: int | None,
    is_sla_overdue: bool | None,
    keyword: str | None,
    created_from: datetime | None,
    created_to: datetime | None,
    sort: str,
    order: str,
    page: int,
    page_size: int,
    dispatch_snapshot: bool = False,
) -> PaginatedResponse[FaultTicketOut]:
    """分页查询当前登录人可见的工单。

    管理员可查全部区域，巡查员按 INSPECT 区域授权过滤，维修员可见 REPAIR 授权区域
    内的工单和派给本人的工单。调用方筛选条件与可见性条件取交集，先计数再分页。

    Args:
        session: 调用方管理的异步数据库会话。
        principal: 决定数据可见范围的登录身份。
        ticket_status: 工单状态筛选。
        priority: 优先级筛选。
        fault_type: 故障类型筛选。
        region_id: 区域 ID 筛选。
        lighting_point_id: 照明点位 ID 筛选。
        reporter_account_id: 报障账号 ID 筛选。
        technician_account_id: 派工记录中的维修账号 ID 筛选。
        is_sla_overdue: SLA 超时状态筛选。
        keyword: 模糊匹配工单编号、标题、点位编号或名称的关键字。
        created_from: 创建时间的起始值，含边界。
        created_to: 创建时间的截止值，含边界。
        sort: 排序字段，未识别的字段回退到创建时间。
        order: 排序方向，`asc` 为升序，其余值为降序。
        page: 从 1 开始的页码。
        page_size: 每页工单数量上限。

    Returns:
        当前页的可见工单、筛选后总数和分页参数。
    """
    stmt = (
        select(
            FaultTicket,
            MaintenanceRegion.name,
            LightingPoint.point_code,
            LightingPoint.name,
        )
        .join(MaintenanceRegion, MaintenanceRegion.id == FaultTicket.region_id)
        .join(LightingPoint, LightingPoint.id == FaultTicket.lighting_point_id)
    )
    visible = await _scope_tickets(stmt, session, principal)
    if visible is None:
        return PaginatedResponse[FaultTicketOut](
            items=[],
            total=0,
            page=1 if dispatch_snapshot else page,
            page_size=1000 if dispatch_snapshot else page_size,
        )
    filtered = _filter_tickets(
        visible,
        ticket_status=ticket_status,
        priority=priority,
        fault_type=fault_type,
        region_id=region_id,
        lighting_point_id=lighting_point_id,
        reporter_account_id=reporter_account_id,
        technician_account_id=technician_account_id,
        is_sla_overdue=is_sla_overdue,
        keyword=keyword,
        created_from=created_from,
        created_to=created_to,
    )
    if dispatch_snapshot:
        statuses = (
            "PENDING_DISPATCH",
            "REWORK_PENDING_DISPATCH",
            "DISPATCHED",
            "IN_REPAIR",
            "MANUAL_REVIEW",
        )
        rows = (
            await session.execute(
                filtered.where(FaultTicket.status.in_(statuses))
                .order_by(FaultTicket.id.desc())
                .limit(1001)
            )
        ).all()
        if len(rows) > 1000:
            raise AppError(VALIDATION_ERROR, "派工队列超过 1000 条，请缩小筛选范围")
        items = [
            ticket_to_out(
                ticket,
                region_name=region_name,
                point_code=point_code,
                point_name=point_name,
            )
            for ticket, region_name, point_code, point_name in rows
        ]
        return PaginatedResponse[FaultTicketOut](
            items=items, total=len(items), page=1, page_size=1000
        )
    return await _paginate_tickets(
        filtered, session, sort=sort, order=order, page=page, page_size=page_size
    )
