"""基础档案与版本化业务规则路由。

业务规则仅提供 GET / POST / PATCH；PATCH 携带 rule_value 时抛出 422。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Response, status
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from tomori.api.deps import (
    CurrentPrincipal,
    RequestContext,
    add_request_audit,
    ensure_region_scope,
    get_current_principal,
    get_request_context,
    require_roles,
)
from tomori.api.v1._master_data_points import (
    apply_lighting_point_metadata,
    lighting_point_out,
    query_lighting_points,
    validate_lighting_point_destination,
)
from tomori.db.session import get_session
from tomori.models.business_rule import BusinessRule
from tomori.models.facility_asset import FacilityAsset
from tomori.models.lighting_point import LightingPoint
from tomori.models.maintenance_region import MaintenanceRegion
from tomori.schemas.common import (
    AssetImportance,
    AssetType,
    LightingPointStatus,
    PaginatedResponse,
    RuleCode,
)
from tomori.schemas.master_data import (
    BusinessRuleCreateIn,
    BusinessRuleOut,
    BusinessRulePatchIn,
    FacilityAssetCreateIn,
    FacilityAssetOut,
    FacilityAssetUpdateIn,
    LightingPointCreateIn,
    LightingPointOut,
    LightingPointUpdateIn,
    MaintenanceRegionOut,
    RegionCreateIn,
    RegionUpdateIn,
)
from tomori.services.auth import get_authorized_region_ids
from tomori.services.authorization import guard_actor_write
from tomori.services.business_rule_admin import (
    insert_business_rule,
    lock_business_rule_version,
    require_business_rule_code,
    set_business_rule_active,
)
from tomori.services.exceptions import (
    RESOURCE_NOT_FOUND,
    RULE_VALUE_IMMUTABLE,
    VALIDATION_ERROR,
    AppError,
)
from tomori.services.grading import validate_rule_payload

router = APIRouter(tags=["master-data"])


async def _flush_unique_code(
    session: AsyncSession, *, field: str, value: str, message: str
) -> None:
    try:
        await session.flush()
    except IntegrityError as exc:
        await session.rollback()
        raise AppError(
            VALIDATION_ERROR, message, {"field": field, field: value}
        ) from exc


# 1. GET /regions
@router.get(
    "/regions", response_model=list[MaintenanceRegionOut], summary="运维区域列表"
)
async def list_regions(
    flat: bool = Query(default=True),
    principal: CurrentPrincipal = Depends(get_current_principal),  # noqa: B008
    session: AsyncSession = Depends(get_session),  # noqa: B008
) -> list[MaintenanceRegionOut]:
    _ = flat
    stmt = select(MaintenanceRegion)
    if principal.role_code != "ADMIN":
        allowed_ids = await get_authorized_region_ids(session, principal.account.id)
        if not allowed_ids:
            return []
        stmt = stmt.where(MaintenanceRegion.id.in_(allowed_ids))
    regions = (
        await session.scalars(
            stmt.order_by(MaintenanceRegion.level.asc(), MaintenanceRegion.id.asc())
        )
    ).all()
    return [MaintenanceRegionOut.model_validate(r) for r in regions]


# 2. POST /regions
async def _validate_region_parent(
    session: AsyncSession, parent_id: int | None, *, region_id: int | None = None
) -> None:
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended('tomori:region-tree', 0))")
    )
    seen: set[int] = set()
    current = parent_id
    while current is not None:
        if current == region_id or current in seen:
            raise AppError(
                VALIDATION_ERROR,
                "父级区域形成循环",
                {"field": "parent_region_id"},
            )
        seen.add(current)
        parent = await session.scalar(
            select(MaintenanceRegion)
            .where(MaintenanceRegion.id == current)
            .execution_options(populate_existing=True)
        )
        if parent is None:
            raise AppError(
                RESOURCE_NOT_FOUND,
                "父级区域不存在",
                {"resource_type": "REGION", "resource_id": current},
            )
        current = parent.parent_region_id


@router.post(
    "/regions",
    response_model=MaintenanceRegionOut,
    status_code=status.HTTP_201_CREATED,
    summary="创建运维区域（仅 ADMIN）",
)
async def create_region(
    payload: RegionCreateIn,
    response: Response,
    principal: CurrentPrincipal = Depends(require_roles("ADMIN")),  # noqa: B008
    session: AsyncSession = Depends(get_session),  # noqa: B008
    ctx: RequestContext = Depends(get_request_context),  # noqa: B008
) -> MaintenanceRegionOut:
    await guard_actor_write(session, principal)
    await _validate_region_parent(session, payload.parent_region_id)

    region = MaintenanceRegion(**payload.model_dump(), is_active=True)
    session.add(region)
    await _flush_unique_code(
        session,
        field="region_code",
        value=payload.region_code,
        message="区域编码已存在",
    )

    add_request_audit(
        session,
        ctx,
        actor=principal.account,
        role_code=principal.role_code,
        action="REGION_CREATED",
        resource_type="REGION",
        resource_id=region.id,
        response_status=201,
        snapshot={"region_code": region.region_code},
    )
    await session.commit()
    await session.refresh(region)
    response.headers["Location"] = f"/api/v1/regions/{region.id}"
    return MaintenanceRegionOut.model_validate(region)


# 3. PATCH /regions/{id}
@router.patch(
    "/regions/{region_id}",
    response_model=MaintenanceRegionOut,
    summary="更新运维区域（仅 ADMIN）",
)
async def update_region(
    region_id: int,
    payload: RegionUpdateIn,
    principal: CurrentPrincipal = Depends(require_roles("ADMIN")),  # noqa: B008
    session: AsyncSession = Depends(get_session),  # noqa: B008
    ctx: RequestContext = Depends(get_request_context),  # noqa: B008
) -> MaintenanceRegionOut:
    await guard_actor_write(session, principal)
    if "parent_region_id" in payload.model_fields_set:
        await _validate_region_parent(
            session, payload.parent_region_id, region_id=region_id
        )
    region = await session.scalar(
        select(MaintenanceRegion)
        .where(MaintenanceRegion.id == region_id)
        .execution_options(populate_existing=True)
    )
    if region is None:
        raise AppError(
            RESOURCE_NOT_FOUND,
            "运维区域不存在",
            {"resource_type": "REGION", "resource_id": region_id},
        )
    if "parent_region_id" in payload.model_fields_set:
        region.parent_region_id = payload.parent_region_id
    if payload.name is not None:
        region.name = payload.name
    if payload.level is not None:
        region.level = payload.level
    if "boundary_geojson" in payload.model_fields_set:
        region.boundary_geojson = payload.boundary_geojson
    if "description" in payload.model_fields_set:
        region.description = payload.description
    if payload.is_active is not None:
        region.is_active = payload.is_active

    add_request_audit(
        session,
        ctx,
        actor=principal.account,
        role_code=principal.role_code,
        action="REGION_UPDATED",
        resource_type="REGION",
        resource_id=region.id,
        response_status=200,
        snapshot={"is_active": region.is_active},
    )
    await session.commit()
    await session.refresh(region)
    return MaintenanceRegionOut.model_validate(region)


# 4. GET /lighting-points
@router.get(
    "/lighting-points",
    response_model=PaginatedResponse[LightingPointOut],
    summary="查询照明点位列表",
)
async def list_lighting_points(
    region_id: int | None = Query(default=None, gt=0),
    road_name: str | None = Query(default=None),
    point_status: LightingPointStatus | None = Query(default=None, alias="status"),
    keyword: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    principal: CurrentPrincipal = Depends(get_current_principal),  # noqa: B008
    session: AsyncSession = Depends(get_session),  # noqa: B008
    ctx: RequestContext = Depends(get_request_context),  # noqa: B008
) -> PaginatedResponse[LightingPointOut]:
    scope_type = {"ADMIN": "MANAGE", "INSPECTOR": "INSPECT", "TECHNICIAN": "REPAIR"}[
        principal.role_code
    ]
    if region_id is not None:
        await ensure_region_scope(
            session,
            ctx=ctx,
            principal=principal,
            region_id=region_id,
            scope_type=scope_type,
            resource_type="LIGHTING_POINT",
        )
        region_scope = LightingPoint.region_id == region_id
    else:
        allowed_ids = await get_authorized_region_ids(
            session, principal.account.id, scope_type=scope_type
        )
        region_scope = LightingPoint.region_id.in_(allowed_ids)
    return await query_lighting_points(
        session,
        region_scope=region_scope,
        road_name=road_name,
        point_status=point_status,
        keyword=keyword,
        page=page,
        page_size=page_size,
    )


# 5. POST /lighting-points
@router.post(
    "/lighting-points",
    response_model=LightingPointOut,
    status_code=status.HTTP_201_CREATED,
    summary="创建照明点位（仅 ADMIN）",
)
async def create_lighting_point(
    payload: LightingPointCreateIn,
    response: Response,
    principal: CurrentPrincipal = Depends(require_roles("ADMIN")),  # noqa: B008
    session: AsyncSession = Depends(get_session),  # noqa: B008
    ctx: RequestContext = Depends(get_request_context),  # noqa: B008
) -> LightingPointOut:
    await guard_actor_write(session, principal)
    await ensure_region_scope(
        session,
        ctx=ctx,
        principal=principal,
        region_id=payload.region_id,
        scope_type="MANAGE",
        resource_type="LIGHTING_POINT",
    )
    region = await session.scalar(
        select(MaintenanceRegion).where(MaintenanceRegion.id == payload.region_id)
    )
    if region is None:
        raise AppError(
            RESOURCE_NOT_FOUND,
            "所属运维区域不存在",
            {"resource_type": "REGION", "resource_id": payload.region_id},
        )
    pt = LightingPoint(**payload.model_dump(), status="IN_SERVICE")
    session.add(pt)
    await _flush_unique_code(
        session, field="point_code", value=payload.point_code, message="点位编码已存在"
    )

    add_request_audit(
        session,
        ctx,
        actor=principal.account,
        role_code=principal.role_code,
        action="LIGHTING_POINT_CREATED",
        resource_type="LIGHTING_POINT",
        resource_id=pt.id,
        response_status=201,
        snapshot={"point_code": pt.point_code, "region_id": pt.region_id},
    )
    region_name = region.name
    await session.commit()
    await session.refresh(pt)
    response.headers["Location"] = f"/api/v1/lighting-points/{pt.id}"
    return lighting_point_out(pt, region_name)


# 6. PATCH /lighting-points/{id}
@router.patch(
    "/lighting-points/{point_id}",
    response_model=LightingPointOut,
    summary="编辑照明点位（改 region_id 时若有活跃单返回 422 POINT_HAS_ACTIVE_TICKET）",
)
async def update_lighting_point(
    point_id: int,
    payload: LightingPointUpdateIn,
    principal: CurrentPrincipal = Depends(require_roles("ADMIN")),  # noqa: B008
    session: AsyncSession = Depends(get_session),  # noqa: B008
    ctx: RequestContext = Depends(get_request_context),  # noqa: B008
) -> LightingPointOut:
    await guard_actor_write(session, principal)
    pt = await session.scalar(
        select(LightingPoint).where(LightingPoint.id == point_id).with_for_update()
    )
    if pt is None:
        raise AppError(
            RESOURCE_NOT_FOUND,
            "照明点位不存在",
            {"resource_type": "LIGHTING_POINT", "resource_id": point_id},
        )

    await ensure_region_scope(
        session,
        ctx=ctx,
        principal=principal,
        region_id=pt.region_id,
        scope_type="MANAGE",
        resource_type="LIGHTING_POINT",
        resource_id=pt.id,
    )
    region_changed = False
    if payload.region_id is not None and payload.region_id != pt.region_id:
        await ensure_region_scope(
            session,
            ctx=ctx,
            principal=principal,
            region_id=payload.region_id,
            scope_type="MANAGE",
            resource_type="LIGHTING_POINT",
            resource_id=pt.id,
        )
        await validate_lighting_point_destination(session, pt.id, payload.region_id)
        pt.region_id = payload.region_id
        region_changed = True

    apply_lighting_point_metadata(pt, payload)

    add_request_audit(
        session,
        ctx,
        actor=principal.account,
        role_code=principal.role_code,
        action="POINT_REGION_CHANGED" if region_changed else "LIGHTING_POINT_UPDATED",
        resource_type="LIGHTING_POINT",
        resource_id=pt.id,
        response_status=200,
        snapshot={"region_id": pt.region_id},
    )
    await session.commit()
    await session.refresh(pt)
    rname = await session.scalar(
        select(MaintenanceRegion.name).where(MaintenanceRegion.id == pt.region_id)
    )
    return lighting_point_out(pt, rname)


# 7. GET /facility-assets
@router.get(
    "/facility-assets",
    response_model=PaginatedResponse[FacilityAssetOut],
    summary="查询设施资产列表",
)
async def list_facility_assets(
    lighting_point_id: int | None = Query(default=None, gt=0),
    asset_type: AssetType | None = Query(default=None),
    importance: AssetImportance | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    principal: CurrentPrincipal = Depends(get_current_principal),  # noqa: B008
    session: AsyncSession = Depends(get_session),  # noqa: B008
) -> PaginatedResponse[FacilityAssetOut]:
    stmt = select(FacilityAsset, LightingPoint.point_code).join(
        LightingPoint, LightingPoint.id == FacilityAsset.lighting_point_id
    )
    if principal.role_code != "ADMIN":
        allowed_ids = await get_authorized_region_ids(session, principal.account.id)
        if not allowed_ids:
            return PaginatedResponse[FacilityAssetOut](
                items=[], total=0, page=page, page_size=page_size
            )
        stmt = stmt.where(LightingPoint.region_id.in_(allowed_ids))
    if lighting_point_id is not None:
        stmt = stmt.where(FacilityAsset.lighting_point_id == lighting_point_id)
    if asset_type is not None:
        stmt = stmt.where(FacilityAsset.asset_type == asset_type)
    if importance is not None:
        stmt = stmt.where(FacilityAsset.importance == importance)

    total = (
        await session.scalar(select(func.count()).select_from(stmt.subquery()))
    ) or 0
    rows = (
        await session.execute(
            stmt.order_by(FacilityAsset.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    ).all()
    items: list[FacilityAssetOut] = []
    for asset, pcode in rows:
        out = FacilityAssetOut.model_validate(asset)
        out.point_code = pcode
        items.append(out)
    return PaginatedResponse[FacilityAssetOut](
        items=items,
        total=int(total),
        page=page,
        page_size=page_size,
    )


# 8. POST /facility-assets
@router.post(
    "/facility-assets",
    response_model=FacilityAssetOut,
    status_code=status.HTTP_201_CREATED,
    summary="创建设施资产（仅 ADMIN）",
)
async def create_facility_asset(
    payload: FacilityAssetCreateIn,
    response: Response,
    principal: CurrentPrincipal = Depends(require_roles("ADMIN")),  # noqa: B008
    session: AsyncSession = Depends(get_session),  # noqa: B008
    ctx: RequestContext = Depends(get_request_context),  # noqa: B008
) -> FacilityAssetOut:
    await guard_actor_write(session, principal)
    pt = await session.scalar(
        select(LightingPoint).where(LightingPoint.id == payload.lighting_point_id)
    )
    if pt is None:
        raise AppError(
            RESOURCE_NOT_FOUND,
            "所属照明点位不存在",
            {
                "resource_type": "LIGHTING_POINT",
                "resource_id": payload.lighting_point_id,
            },
        )
    asset = FacilityAsset(**payload.model_dump(), status="IN_SERVICE")
    session.add(asset)
    await _flush_unique_code(
        session, field="asset_code", value=payload.asset_code, message="资产编码已存在"
    )

    add_request_audit(
        session,
        ctx,
        actor=principal.account,
        role_code=principal.role_code,
        action="FACILITY_ASSET_CREATED",
        resource_type="FACILITY_ASSET",
        resource_id=asset.id,
        response_status=201,
        snapshot={"asset_code": asset.asset_code, "importance": asset.importance},
    )
    point_code = pt.point_code
    await session.commit()
    await session.refresh(asset)
    response.headers["Location"] = f"/api/v1/facility-assets/{asset.id}"
    out = FacilityAssetOut.model_validate(asset)
    out.point_code = point_code
    return out


# 9. PATCH /facility-assets/{id}
@router.patch(
    "/facility-assets/{asset_id}",
    response_model=FacilityAssetOut,
    summary="编辑设施资产（仅 ADMIN）",
)
async def update_facility_asset(
    asset_id: int,
    payload: FacilityAssetUpdateIn,
    principal: CurrentPrincipal = Depends(require_roles("ADMIN")),  # noqa: B008
    session: AsyncSession = Depends(get_session),  # noqa: B008
    ctx: RequestContext = Depends(get_request_context),  # noqa: B008
) -> FacilityAssetOut:
    await guard_actor_write(session, principal)
    asset = await session.scalar(
        select(FacilityAsset).where(FacilityAsset.id == asset_id)
    )
    if asset is None:
        raise AppError(
            RESOURCE_NOT_FOUND,
            "设施资产不存在",
            {"resource_type": "FACILITY_ASSET", "resource_id": asset_id},
        )
    if payload.name is not None:
        asset.name = payload.name
    if payload.asset_type is not None:
        asset.asset_type = payload.asset_type
    if "model_spec" in payload.model_fields_set:
        asset.model_spec = payload.model_spec
    if "rated_power_w" in payload.model_fields_set:
        asset.rated_power_w = payload.rated_power_w
    if payload.importance is not None:
        asset.importance = payload.importance
    if payload.status is not None:
        asset.status = payload.status
    if "description" in payload.model_fields_set:
        asset.description = payload.description

    add_request_audit(
        session,
        ctx,
        actor=principal.account,
        role_code=principal.role_code,
        action="FACILITY_ASSET_UPDATED",
        resource_type="FACILITY_ASSET",
        resource_id=asset.id,
        response_status=200,
        snapshot={"importance": asset.importance, "status": asset.status},
    )
    await session.commit()
    await session.refresh(asset)
    pcode = await session.scalar(
        select(LightingPoint.point_code).where(
            LightingPoint.id == asset.lighting_point_id
        )
    )
    out = FacilityAssetOut.model_validate(asset)
    out.point_code = pcode
    return out


# 10. GET /business-rules
@router.get(
    "/business-rules",
    response_model=PaginatedResponse[BusinessRuleOut],
    summary="查询业务规则版本列表（仅 ADMIN）",
)
async def list_business_rules(
    rule_code: RuleCode | None = Query(default=None),
    is_active: bool | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    _principal: CurrentPrincipal = Depends(require_roles("ADMIN")),  # noqa: B008
    session: AsyncSession = Depends(get_session),  # noqa: B008
) -> PaginatedResponse[BusinessRuleOut]:
    stmt = select(BusinessRule)
    if rule_code is not None:
        stmt = stmt.where(BusinessRule.rule_code == rule_code)
    if is_active is not None:
        stmt = stmt.where(BusinessRule.is_active.is_(is_active))
    total = (
        await session.scalar(select(func.count()).select_from(stmt.subquery()))
    ) or 0
    rows = (
        await session.scalars(
            stmt.order_by(BusinessRule.rule_code.asc(), BusinessRule.version.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    ).all()
    return PaginatedResponse[BusinessRuleOut](
        items=[BusinessRuleOut.model_validate(r) for r in rows],
        total=int(total),
        page=page,
        page_size=page_size,
    )


# 11. POST /business-rules
async def _lock_business_rule_code(session: AsyncSession, rule_code: str) -> None:
    # 规则代码级锁覆盖尚无历史行的首次发布。
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:lock_name, 0))"),
        {"lock_name": f"tomori:business-rule:{rule_code}"},
    )


@router.post(
    "/business-rules",
    response_model=BusinessRuleOut,
    status_code=status.HTTP_201_CREATED,
    summary="发布业务规则新版本（仅 ADMIN，同事务停用旧活跃版并递增 version）",
)
async def create_business_rule(
    payload: BusinessRuleCreateIn,
    response: Response,
    principal: CurrentPrincipal = Depends(require_roles("ADMIN")),  # noqa: B008
    session: AsyncSession = Depends(get_session),  # noqa: B008
    ctx: RequestContext = Depends(get_request_context),  # noqa: B008
) -> BusinessRuleOut:
    await guard_actor_write(session, principal)
    rule_value = validate_rule_payload(payload.rule_code, payload.rule_value)
    await _lock_business_rule_code(session, payload.rule_code)

    new_rule = await insert_business_rule(
        session,
        rule_code=payload.rule_code,
        rule_value=rule_value,
        description=payload.description,
        account_id=principal.account.id,
    )
    add_request_audit(
        session,
        ctx,
        actor=principal.account,
        role_code=principal.role_code,
        action="BUSINESS_RULE_CREATED",
        resource_type="BUSINESS_RULE",
        resource_id=new_rule.id,
        response_status=201,
        snapshot={"rule_code": new_rule.rule_code, "version": new_rule.version},
    )
    await session.commit()
    await session.refresh(new_rule)
    response.headers["Location"] = f"/api/v1/business-rules/{new_rule.id}"
    return BusinessRuleOut.model_validate(new_rule)


# 12. PATCH /business-rules/{id}
@router.patch(
    "/business-rules/{rule_id}",
    response_model=BusinessRuleOut,
    summary="更新业务规则元信息（仅可改 is_active/description，改 rule_value 返 422）",
)
async def patch_business_rule(
    rule_id: int,
    payload: BusinessRulePatchIn,
    principal: CurrentPrincipal = Depends(require_roles("ADMIN")),  # noqa: B008
    session: AsyncSession = Depends(get_session),  # noqa: B008
    ctx: RequestContext = Depends(get_request_context),  # noqa: B008
) -> BusinessRuleOut:
    await guard_actor_write(session, principal)
    if "rule_value" in payload.model_fields_set:
        raise AppError(
            RULE_VALUE_IMMUTABLE,
            (
                "禁止原地修改历史版本规则载荷 (rule_value)，"
                r"请调用 POST /business-rules 发布新版本"
            ),
            {"rule_id": rule_id},
        )

    rule_code = await require_business_rule_code(session, rule_id)
    await _lock_business_rule_code(session, rule_code)
    rule = await lock_business_rule_version(session, rule_id)
    if payload.is_active is not None:
        if payload.is_active:
            validate_rule_payload(rule.rule_code, rule.rule_value)
        await set_business_rule_active(session, rule, is_active=payload.is_active)
    if "description" in payload.model_fields_set:
        rule.description = payload.description

    add_request_audit(
        session,
        ctx,
        actor=principal.account,
        role_code=principal.role_code,
        action="BUSINESS_RULE_UPDATED",
        resource_type="BUSINESS_RULE",
        resource_id=rule.id,
        response_status=200,
        snapshot={
            "rule_code": rule.rule_code,
            "version": rule.version,
            "is_active": rule.is_active,
        },
    )
    await session.commit()
    await session.refresh(rule)
    return BusinessRuleOut.model_validate(rule)
