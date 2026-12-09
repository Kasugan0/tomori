"""照明点位查询、档案构建与迁移校验。"""

from __future__ import annotations

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import ColumnElement

from tomori.models.fault_ticket import FaultTicket
from tomori.models.lighting_point import LightingPoint
from tomori.models.maintenance_region import MaintenanceRegion
from tomori.schemas.common import LightingPointStatus, PaginatedResponse
from tomori.schemas.master_data import (
    LightingPointOut,
    LightingPointUpdateIn,
)
from tomori.services.exceptions import (
    POINT_HAS_ACTIVE_TICKET,
    RESOURCE_NOT_FOUND,
    AppError,
)


async def query_lighting_points(
    session: AsyncSession,
    *,
    region_scope: ColumnElement[bool],
    road_name: str | None,
    point_status: LightingPointStatus | None,
    keyword: str | None,
    page: int,
    page_size: int,
) -> PaginatedResponse[LightingPointOut]:
    """按调用方已完成鉴权的 region_scope 条件执行筛选、总数统计与分页序列化。"""
    stmt = (
        select(LightingPoint, MaintenanceRegion.name)
        .join(MaintenanceRegion, MaintenanceRegion.id == LightingPoint.region_id)
        .where(region_scope)
    )
    if road_name and road_name.strip():
        stmt = stmt.where(LightingPoint.road_name.ilike(f"%{road_name.strip()}%"))
    if point_status is not None:
        stmt = stmt.where(LightingPoint.status == point_status)
    if keyword and keyword.strip():
        kw = f"%{keyword.strip()}%"
        stmt = stmt.where(
            or_(
                LightingPoint.point_code.ilike(kw),
                LightingPoint.pole_number.ilike(kw),
                LightingPoint.name.ilike(kw),
                LightingPoint.road_name.ilike(kw),
            )
        )

    total = (
        await session.scalar(select(func.count()).select_from(stmt.subquery()))
    ) or 0
    rows = (
        await session.execute(
            stmt.order_by(LightingPoint.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    ).all()
    return PaginatedResponse[LightingPointOut](
        items=[lighting_point_out(point, region_name) for point, region_name in rows],
        total=int(total),
        page=page,
        page_size=page_size,
    )


def lighting_point_out(
    point: LightingPoint, region_name: str | None
) -> LightingPointOut:
    out = LightingPointOut.model_validate(point)
    out.region_name = region_name
    return out


def apply_lighting_point_metadata(
    point: LightingPoint, payload: LightingPointUpdateIn
) -> None:
    """原地更新非区域属性，保留可空字段显式置空语义，不执行 flush/commit。"""
    if "pole_number" in payload.model_fields_set:
        point.pole_number = payload.pole_number
    if payload.name is not None:
        point.name = payload.name
    if payload.road_name is not None:
        point.road_name = payload.road_name
    if payload.road_level is not None:
        point.road_level = payload.road_level
    if payload.longitude is not None:
        point.longitude = payload.longitude
    if payload.latitude is not None:
        point.latitude = payload.latitude
    if "install_height_m" in payload.model_fields_set:
        point.install_height_m = payload.install_height_m
    if payload.lamp_count is not None:
        point.lamp_count = payload.lamp_count
    if payload.power_supply_type is not None:
        point.power_supply_type = payload.power_supply_type
    if payload.status is not None:
        point.status = payload.status
    if "description" in payload.model_fields_set:
        point.description = payload.description


async def validate_lighting_point_destination(
    session: AsyncSession, point_id: int, region_id: int
) -> None:
    """校验点位无活跃故障单且目标区域存在。

    调用方须先完成点位 FOR UPDATE 行锁及源/目标区域授权，返回后由其赋值并提交。
    """
    active_ticket_id = await session.scalar(
        select(FaultTicket.id).where(
            FaultTicket.lighting_point_id == point_id,
            FaultTicket.status.notin_(("CLOSED", "CANCELLED")),
        )
    )
    if active_ticket_id is not None:
        raise AppError(
            POINT_HAS_ACTIVE_TICKET,
            "该点位尚有未关闭活跃故障单，禁止迁移所属运维区域",
            {"lighting_point_id": point_id, "active_ticket_id": active_ticket_id},
        )
    new_region = await session.scalar(
        select(MaintenanceRegion).where(MaintenanceRegion.id == region_id)
    )
    if new_region is None:
        raise AppError(
            RESOURCE_NOT_FOUND,
            "目标运维区域不存在",
            {"resource_type": "REGION", "resource_id": region_id},
        )
