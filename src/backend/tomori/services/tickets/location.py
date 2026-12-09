"""巡查识别与人工报障的目标点位校验。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tomori.models.facility_asset import FacilityAsset
from tomori.models.lighting_point import LightingPoint
from tomori.models.maintenance_region import MaintenanceRegion
from tomori.services.exceptions import RESOURCE_NOT_FOUND, VALIDATION_ERROR, AppError


async def resolve_asset_point_id(
    session: AsyncSession,
    lighting_point_id: int | None,
    facility_asset_id: int | None,
    has_inspect_scope_fn: Callable[[int], Awaitable[None]],
) -> int | None:
    """显式资产先反解点位，避免以首个授权区域代替现场位置。"""
    if facility_asset_id is None:
        return lighting_point_id
    asset = await session.scalar(
        select(FacilityAsset).where(FacilityAsset.id == facility_asset_id)
    )
    if asset is None:
        raise AppError(RESOURCE_NOT_FOUND, "设施资产不存在")
    asset_point = await session.scalar(
        select(LightingPoint).where(LightingPoint.id == asset.lighting_point_id)
    )
    if asset_point is None:
        raise AppError(RESOURCE_NOT_FOUND, "设施资产关联点位不存在")
    await has_inspect_scope_fn(asset_point.region_id)
    if lighting_point_id is not None and lighting_point_id != asset_point.id:
        raise AppError(
            VALIDATION_ERROR,
            "设施资产不属于指定照明点位",
            {
                "facility_asset_id": facility_asset_id,
                "lighting_point_id": lighting_point_id,
            },
        )
    return asset_point.id


async def lock_inspection_point(
    session: AsyncSession,
    *,
    point: LightingPoint,
    target_region_id: int,
    facility_asset_id: int | None,
) -> LightingPoint:
    """锁住目标点位与资产，并重新确认推理期间二者的区域和归属。"""
    locked_point = await session.scalar(
        select(LightingPoint)
        .where(LightingPoint.id == point.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if locked_point is None or locked_point.region_id != target_region_id:
        raise AppError(
            VALIDATION_ERROR,
            "点位所属区域已变更，请重新提交",
            {"region_id": target_region_id},
        )
    if facility_asset_id is not None:
        asset = await session.scalar(
            select(FacilityAsset)
            .where(FacilityAsset.id == facility_asset_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if asset is None or asset.lighting_point_id != locked_point.id:
            raise AppError(VALIDATION_ERROR, "设施资产关联点位已变更，请重新提交")
    return locked_point


async def resolve_manual_report_target(
    session: AsyncSession, *, lighting_point_id: int, facility_asset_id: int | None
) -> tuple[LightingPoint, str | None]:
    """锁定人工报障点位，校验所选资产并返回分级所需的重要性。"""
    point = await session.scalar(
        select(LightingPoint)
        .where(LightingPoint.id == lighting_point_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if point is None:
        raise AppError(
            RESOURCE_NOT_FOUND,
            "照明点位不存在",
            {"resource_type": "LIGHTING_POINT", "resource_id": lighting_point_id},
        )

    asset_importance: str | None = None
    if facility_asset_id is not None:
        asset = await session.scalar(
            select(FacilityAsset).where(FacilityAsset.id == facility_asset_id)
        )
        if asset is None:
            raise AppError(
                RESOURCE_NOT_FOUND,
                "设施资产不存在",
                {"resource_type": "FACILITY_ASSET", "resource_id": facility_asset_id},
            )
        if asset.lighting_point_id != point.id:
            raise AppError(
                VALIDATION_ERROR,
                "设施资产不属于指定照明点位",
                {"facility_asset_id": asset.id, "lighting_point_id": point.id},
            )
        asset_importance = asset.importance
    return point, asset_importance


async def resolve_inspection_point(
    session: AsyncSession, *, lighting_point_id: int, region_id: int | None
) -> LightingPoint:
    """加载巡查点位并校验显式区域参数与其归属。"""
    point = await session.scalar(
        select(LightingPoint).where(LightingPoint.id == lighting_point_id)
    )
    if point is None:
        raise AppError(
            RESOURCE_NOT_FOUND,
            "照明点位不存在",
            {"resource_type": "LIGHTING_POINT", "resource_id": lighting_point_id},
        )
    if region_id is not None and point.region_id != region_id:
        raise AppError(
            VALIDATION_ERROR,
            "传入 region_id 与点位所属区域不一致",
            {"point_region_id": point.region_id, "region_id": region_id},
        )
    return point


async def require_inspection_region(session: AsyncSession, region_id: int) -> None:
    """确认显式选择的巡查区域存在，授权由调用方校验。"""
    exists = await session.scalar(
        select(MaintenanceRegion.id).where(MaintenanceRegion.id == region_id)
    )
    if exists is None:
        raise AppError(
            RESOURCE_NOT_FOUND,
            "运维区域不存在",
            {"resource_type": "REGION", "resource_id": region_id},
        )
