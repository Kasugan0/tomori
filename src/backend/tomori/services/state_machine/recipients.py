"""Resolve active administrator recipients for state notifications."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tomori.db.types import ensure_utc
from tomori.models.account import Account
from tomori.models.account_role import AccountRole
from tomori.models.role import Role
from tomori.models.scope_authorization import ScopeAuthorization


async def list_all_admin_ids(session: AsyncSession) -> list[int]:
    """查询全部在岗 `ACTIVE` 的 `ADMIN` 账号 ID。"""
    stmt = (
        select(Account.id)
        .join(AccountRole, AccountRole.account_id == Account.id)
        .join(Role, Role.id == AccountRole.role_id)
        .where(Account.status == "ACTIVE", Role.code == "ADMIN")
        .order_by(Account.id.asc())
    )
    return list((await session.scalars(stmt)).all())


list_all_active_admin_ids = list_all_admin_ids


async def list_region_admin_ids(
    session: AsyncSession,
    region_id: int,
    *,
    now: datetime | None = None,
) -> list[int]:
    ts = ensure_utc(now)
    stmt = (
        select(Account.id)
        .join(AccountRole, AccountRole.account_id == Account.id)
        .join(Role, Role.id == AccountRole.role_id)
        .join(ScopeAuthorization, ScopeAuthorization.account_id == Account.id)
        .where(
            Account.status == "ACTIVE",
            Role.code == "ADMIN",
            ScopeAuthorization.region_id == region_id,
            ScopeAuthorization.scope_type == "MANAGE",
            ScopeAuthorization.is_active.is_(True),
            ScopeAuthorization.valid_from <= ts,
            (ScopeAuthorization.valid_to.is_(None))
            | (ScopeAuthorization.valid_to > ts),
        )
        .distinct()
        .order_by(Account.id.asc())
    )
    scoped = list((await session.scalars(stmt)).all())
    if scoped:
        return scoped
    return await list_all_admin_ids(session)
