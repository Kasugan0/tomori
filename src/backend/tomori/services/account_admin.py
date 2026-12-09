"""管理员创建账号、修改资料和撤销凭证的写入规则。"""

from collections.abc import Mapping

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from tomori.models.account import Account
from tomori.models.account_role import AccountRole
from tomori.models.role import Role
from tomori.services.auth import hash_password
from tomori.services.exceptions import VALIDATION_ERROR, AppError

ACCOUNT_PROFILE_FIELDS = (
    "full_name",
    "employee_no",
    "phone",
    "email",
    "skills",
    "max_active_dispatch",
    "manager_account_id",
)


async def insert_account(
    session: AsyncSession,
    account: Account,
    *,
    password: str,
    role: Role,
    actor: Account,
) -> Account:
    """先 flush 新账号，再绑定角色。flush 遇到完整性冲突时回滚并报告校验错误。"""
    username = account.username
    account.password_hash = hash_password(password)
    session.add(account)
    try:
        await session.flush()
    except IntegrityError as exc:
        await session.rollback()
        raise AppError(
            VALIDATION_ERROR, "用户名或工号已存在", {"username": username}
        ) from exc

    session.add(
        AccountRole(
            account_id=account.id, role_id=role.id, granted_by_account_id=actor.id
        )
    )
    return account


def apply_account_update(
    account: Account,
    changes: Mapping[str, object],
    *,
    status: str | None,
    updating_self: bool,
) -> tuple[str, bool]:
    """更新资料，拒绝管理员修改自身状态，并在转入非活动状态时撤销旧凭证。"""
    if updating_self and status is not None and status != account.status:
        raise AppError(
            VALIDATION_ERROR,
            "管理员禁止修改自身账号状态以防自锁死",
            {"field": "status"},
        )

    previous_status = account.status
    for field in ACCOUNT_PROFILE_FIELDS:
        if field in changes:
            setattr(account, field, changes[field])

    disabled_now = False
    if status is not None and status != account.status:
        account.status = status
        if status != "ACTIVE":
            account.token_version += 1
            disabled_now = True
    return previous_status, disabled_now
