"""业务范围授权列表查询。"""

from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy import Row, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from tomori.models.maintenance_region import MaintenanceRegion
from tomori.models.scope_authorization import ScopeAuthorization
from tomori.schemas.common import ScopeType


async def list_scope_rows(
    session: AsyncSession,
    *,
    account_id: int | None,
    region_id: int | None,
    scope_type: ScopeType | None,
    is_active: bool | None,
    page: int,
    page_size: int,
) -> tuple[Sequence[Row[tuple[ScopeAuthorization, str, str]]], int]:
    """先按筛选条件统计总数，再按授权 ID 倒序分页，返回行与总数。"""
    stmt = select(
        ScopeAuthorization, MaintenanceRegion.region_code, MaintenanceRegion.name
    ).join(MaintenanceRegion, MaintenanceRegion.id == ScopeAuthorization.region_id)
    if account_id is not None:
        stmt = stmt.where(ScopeAuthorization.account_id == account_id)
    if region_id is not None:
        stmt = stmt.where(ScopeAuthorization.region_id == region_id)
    if scope_type is not None:
        stmt = stmt.where(ScopeAuthorization.scope_type == scope_type)
    if is_active is not None:
        stmt = stmt.where(ScopeAuthorization.is_active.is_(is_active))

    total = (
        await session.scalar(select(func.count()).select_from(stmt.subquery()))
    ) or 0
    rows = (
        await session.execute(
            stmt.order_by(ScopeAuthorization.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    ).all()
    return rows, total
