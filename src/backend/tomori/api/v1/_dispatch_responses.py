"""派工、维修过程与耗材的响应构造。"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tomori.models.account import Account
from tomori.models.dispatch_record import DispatchRecord
from tomori.models.fault_ticket import FaultTicket
from tomori.models.lighting_point import LightingPoint
from tomori.models.maintenance_region import MaintenanceRegion
from tomori.models.material_usage import MaterialUsage
from tomori.models.repair_process import RepairProcess
from tomori.schemas.dispatch import (
    DispatchRecordOut,
    MaterialUsageOut,
    RepairProcessOut,
)
from tomori.services.tickets.detail import dispatch_record_out


async def enrich_dispatch_out(
    session: AsyncSession,
    dispatch: DispatchRecord,
    *,
    ticket: FaultTicket | None = None,
) -> DispatchRecordOut:
    """加载关联展示字段并构造派工响应，优先复用调用方传入的工单。

    查询关联字段后，先 flush 会话的待写入变更，再刷新派工记录以读取数据库生成的值。
    如需刷新工单，由调用方处理。调用方负责提交或回滚。
    """
    ticket = ticket or await session.scalar(
        select(FaultTicket).where(FaultTicket.id == dispatch.ticket_id)
    )
    tech = await session.scalar(
        select(Account).where(Account.id == dispatch.technician_account_id)
    )
    region_name = await session.scalar(
        select(MaintenanceRegion.name).where(MaintenanceRegion.id == dispatch.region_id)
    )
    point = (
        await session.scalar(
            select(LightingPoint).where(LightingPoint.id == ticket.lighting_point_id)
        )
        if ticket is not None
        else None
    )
    await session.flush()
    await session.refresh(dispatch)
    return dispatch_record_out(
        dispatch,
        ticket=ticket,
        region_name=region_name,
        point=(point.point_code, point.name) if point is not None else None,
        technician=(tech.username, tech.full_name) if tech is not None else None,
    )


async def build_repair_process_out(
    session: AsyncSession, rp: RepairProcess
) -> RepairProcessOut:
    """构造维修过程响应，以耗材 ID 升序返回当前事务可见的明细。

    先 flush 会话的待写入变更，再刷新维修过程并查询耗材，以便快照纳入已写入的变更。
    调用方负责提交或回滚。
    """
    await session.flush()
    await session.refresh(rp)
    materials = (
        await session.scalars(
            select(MaterialUsage)
            .where(MaterialUsage.repair_process_id == rp.id)
            .order_by(MaterialUsage.id.asc())
        )
    ).all()
    out = RepairProcessOut.model_validate(rp)
    out.materials = [
        MaterialUsageOut.model_validate(material) for material in materials
    ]
    return out
