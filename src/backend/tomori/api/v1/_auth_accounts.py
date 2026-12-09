"""账号查询、创建与状态更新。"""

from collections.abc import Sequence
from datetime import UTC, datetime

from sqlalchemy import Row, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from tomori.models.account import Account
from tomori.models.account_role import AccountRole
from tomori.models.role import Role
from tomori.models.scope_authorization import ScopeAuthorization
from tomori.schemas.auth import AccountCreateIn, AccountUpdateIn
from tomori.schemas.common import AccountStatus, RoleCode
from tomori.services.account_admin import ACCOUNT_PROFILE_FIELDS


async def list_account_rows(
    session: AsyncSession,
    *,
    role_code: RoleCode | None,
    region_id: int | None,
    account_status: AccountStatus | None,
    keyword: str | None,
    page: int,
    page_size: int,
) -> tuple[Sequence[Row[tuple[Account, str]]], int]:
    """先统计筛选后的总数，再按账号 ID 降序分页。"""
    stmt = (
        select(Account, Role.code)
        .join(AccountRole, AccountRole.account_id == Account.id)
        .join(Role, Role.id == AccountRole.role_id)
    )
    if role_code is not None:
        stmt = stmt.where(Role.code == role_code)
    if account_status is not None:
        stmt = stmt.where(Account.status == account_status)
    if region_id is not None:
        now = datetime.now(UTC)
        scope_sub = select(ScopeAuthorization.account_id).where(
            ScopeAuthorization.region_id == region_id,
            ScopeAuthorization.is_active.is_(True),
            ScopeAuthorization.valid_from <= now,
            (ScopeAuthorization.valid_to.is_(None))
            | (ScopeAuthorization.valid_to > now),
        )
        stmt = stmt.where(Account.id.in_(scope_sub))
    if keyword and keyword.strip():
        kw = f"%{keyword.strip()}%"
        stmt = stmt.where(
            or_(
                Account.username.ilike(kw),
                Account.full_name.ilike(kw),
                Account.employee_no.ilike(kw),
            )
        )

    total = (
        await session.scalar(select(func.count()).select_from(stmt.subquery()))
    ) or 0
    rows = await session.execute(
        stmt.order_by(Account.id.desc()).offset((page - 1) * page_size).limit(page_size)
    )
    return rows.all(), total


def build_new_account(payload: AccountCreateIn) -> Account:
    """按创建请求构造活动账号，供服务写入凭证并绑定角色。"""
    return Account(
        username=payload.username,
        full_name=payload.full_name,
        employee_no=payload.employee_no,
        phone=payload.phone,
        email=payload.email,
        status="ACTIVE",
        skills=payload.skills,
        max_active_dispatch=payload.max_active_dispatch,
        manager_account_id=payload.manager_account_id,
    )


def profile_changes(payload: AccountUpdateIn) -> dict[str, object]:
    """提取显式提交的资料字段；工号、电话、邮箱和上级账号可用 null 清空。"""
    nullable = {"employee_no", "phone", "email", "manager_account_id"}
    changes = payload.model_dump(
        include=set(ACCOUNT_PROFILE_FIELDS), exclude_unset=True
    )
    return {
        key: value
        for key, value in changes.items()
        if value is not None or key in nullable
    }
