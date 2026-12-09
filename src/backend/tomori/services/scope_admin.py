"""业务范围授权的授予校验和事务内写入。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable
from datetime import UTC, datetime
from typing import Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tomori.models.account import Account
from tomori.models.maintenance_region import MaintenanceRegion
from tomori.models.scope_authorization import ScopeAuthorization
from tomori.services.exceptions import RESOURCE_NOT_FOUND, VALIDATION_ERROR, AppError
from tomori.services.scope_locks import LockMode, ScopeKey, ScopeLocks

_ROLE_SCOPE_TYPE: Final[dict[str, str]] = {
    "ADMIN": "MANAGE",
    "INSPECTOR": "INSPECT",
    "TECHNICIAN": "REPAIR",
}

_AcquireScopeLocks = Callable[
    [AsyncSession, Iterable[tuple[ScopeKey, LockMode]]], Awaitable[ScopeLocks]
]


async def load_grant_region(
    session: AsyncSession,
    *,
    account_id: int,
    region_id: int,
    scope_type: str,
    get_role_code: Callable[[AsyncSession, int], Awaitable[str | None]],
) -> MaintenanceRegion:
    """返回目标区域，依次校验账号存在、角色有效、授权类型匹配和区域存在。"""
    acc = await session.scalar(select(Account).where(Account.id == account_id))
    if acc is None:
        raise AppError(
            RESOURCE_NOT_FOUND,
            "目标账号不存在",
            {"resource_type": "ACCOUNT", "resource_id": account_id},
        )

    role_code = await get_role_code(session, acc.id)
    expected_scope = _ROLE_SCOPE_TYPE.get(role_code or "")
    if expected_scope is None:
        raise AppError(
            VALIDATION_ERROR,
            "目标账号缺少有效角色，无法授予区域授权",
            {"account_id": acc.id, "role_code": role_code},
        )
    if scope_type != expected_scope:
        raise AppError(
            VALIDATION_ERROR,
            "角色与授权类型不匹配",
            {
                "account_id": acc.id,
                "role_code": role_code,
                "scope_type": scope_type,
                "expected_scope_type": expected_scope,
            },
        )

    region = await session.scalar(
        select(MaintenanceRegion).where(MaintenanceRegion.id == region_id)
    )
    if region is None:
        raise AppError(
            RESOURCE_NOT_FOUND,
            "目标运维区域不存在",
            {"resource_type": "REGION", "resource_id": region_id},
        )
    return region


async def replace_scope(
    session: AsyncSession,
    *,
    account_id: int,
    region_id: int,
    scope_type: str,
    valid_from: datetime | None,
    valid_to: datetime | None,
    remark: str | None,
    actor: Account,
    acquire_locks: _AcquireScopeLocks,
) -> ScopeAuthorization:
    """在排他锁内重读并停用旧授权，保留历史记录。

    第一次 flush 写入停用状态，第二次 flush 写入新授权供调用方审计。调用方负责提交。
    """
    key = (account_id, region_id, scope_type)
    locks = await acquire_locks(session, [(key, "exclusive")])
    old_active = (
        await session.scalars(
            select(ScopeAuthorization)
            .where(
                ScopeAuthorization.account_id == account_id,
                ScopeAuthorization.region_id == region_id,
                ScopeAuthorization.scope_type == scope_type,
                ScopeAuthorization.is_active.is_(True),
            )
            .execution_options(populate_existing=True)
        )
    ).all()
    locks.require(key, "exclusive")
    for prev in old_active:
        prev.is_active = False

    await session.flush()

    new_scope = ScopeAuthorization(
        account_id=account_id,
        region_id=region_id,
        scope_type=scope_type,
        is_active=True,
        valid_from=valid_from or datetime.now(UTC),
        valid_to=valid_to,
        granted_by_account_id=actor.id,
        remark=remark,
    )
    session.add(new_scope)
    await session.flush()
    return new_scope


async def deactivate_scope(
    session: AsyncSession,
    scope_id: int,
    *,
    acquire_locks: _AcquireScopeLocks,
) -> tuple[ScopeAuthorization, str, str]:
    """查出锁键后取得排他锁，重读并停用授权。调用方负责提交。"""
    not_found = AppError(
        RESOURCE_NOT_FOUND,
        "授权记录不存在",
        {"resource_type": "SCOPE_AUTHORIZATION", "resource_id": scope_id},
    )
    key_row = (
        await session.execute(
            select(
                ScopeAuthorization.account_id,
                ScopeAuthorization.region_id,
                ScopeAuthorization.scope_type,
            ).where(ScopeAuthorization.id == scope_id)
        )
    ).first()
    if key_row is None:
        raise not_found
    account_id, region_id, scope_type = key_row
    locks = await acquire_locks(
        session, [((account_id, region_id, scope_type), "exclusive")]
    )
    row = (
        await session.execute(
            select(
                ScopeAuthorization,
                MaintenanceRegion.region_code,
                MaintenanceRegion.name,
            )
            .join(
                MaintenanceRegion, MaintenanceRegion.id == ScopeAuthorization.region_id
            )
            .where(ScopeAuthorization.id == scope_id)
            .execution_options(populate_existing=True)
        )
    ).first()
    if row is None:
        raise not_found
    scope, rcode, rname = row
    locks.require((scope.account_id, scope.region_id, scope.scope_type), "exclusive")
    scope.is_active = False
    return scope, rcode, rname
