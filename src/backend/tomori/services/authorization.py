"""事务内认证状态屏障。"""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from tomori.models.account import Account
from tomori.models.account_role import AccountRole
from tomori.models.role import Role
from tomori.services.exceptions import TOKEN_INVALID, AppError

if TYPE_CHECKING:
    from tomori.api.deps import CurrentPrincipal


async def lock_actor_accounts(
    session: AsyncSession, account_ids: Iterable[int], *, exclusive: bool
) -> None:
    """按账号 ID 顺序获取事务级认证咨询锁，须先于账号行锁。"""
    function = "pg_advisory_xact_lock" if exclusive else "pg_advisory_xact_lock_shared"
    for account_id in sorted(set(account_ids)):
        await session.execute(
            text(f"SELECT {function}(hashtextextended(:lock_name, 0))"),
            {"lock_name": f"tomori:actor-auth:{account_id}"},
        )


async def guard_actor_write(
    session: AsyncSession, principal: CurrentPrincipal
) -> Account:
    """持共享锁重新验证写操作的认证主体。"""
    await lock_actor_accounts(session, [principal.account.id], exclusive=False)
    account = await session.scalar(
        select(Account)
        .where(Account.id == principal.account.id)
        .execution_options(populate_existing=True)
    )
    if (
        account is None
        or account.status != "ACTIVE"
        or account.token_version != principal.authenticated_token_version
    ):
        raise AppError(TOKEN_INVALID, "登录凭证已失效或被吊销，请重新登录")
    roles = (
        await session.scalars(
            select(Role.code)
            .join(AccountRole, AccountRole.role_id == Role.id)
            .where(AccountRole.account_id == account.id)
        )
    ).all()
    if len(roles) != 1 or roles[0] != principal.role_code:
        raise AppError(TOKEN_INVALID, "账号角色信息已变更，请重新登录")
    return account
