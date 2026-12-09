"""业务规则版本发布与启停。"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tomori.models.business_rule import BusinessRule
from tomori.services.exceptions import RESOURCE_NOT_FOUND, AppError


async def insert_business_rule(
    session: AsyncSession,
    *,
    rule_code: str,
    description: str | None,
    rule_value: dict[str, Any],
    account_id: int,
) -> BusinessRule:
    """停用同规则旧活跃版本并写入新版本。

    调用前须已校验载荷并持有 rule_code advisory 锁；函数内仅执行 flush，
    审计记录与 commit/refresh 归调用方负责。
    """
    existing_rows = (
        await session.scalars(
            select(BusinessRule)
            .where(BusinessRule.rule_code == rule_code)
            .with_for_update()
        )
    ).all()
    max_version = max((row.version for row in existing_rows), default=0)
    for row in existing_rows:
        if row.is_active:
            row.is_active = False
    await session.flush()

    new_rule = BusinessRule(
        rule_code=rule_code,
        version=max_version + 1,
        rule_value=rule_value,
        description=description,
        is_active=True,
        effective_from=datetime.now(UTC),
        created_by_account_id=account_id,
    )
    session.add(new_rule)
    await session.flush()
    return new_rule


async def require_business_rule_code(session: AsyncSession, rule_id: int) -> str:
    """上锁前读取目标版本所属 rule_code，缺失抛 404。

    取得 advisory 锁后须再经 lock_business_rule_version 行锁重查。
    """
    rule_code = await session.scalar(
        select(BusinessRule.rule_code).where(BusinessRule.id == rule_id)
    )
    if rule_code is None:
        raise AppError(
            RESOURCE_NOT_FOUND,
            "业务规则版本不存在",
            {"resource_type": "BUSINESS_RULE", "resource_id": rule_id},
        )
    return rule_code


async def lock_business_rule_version(
    session: AsyncSession, rule_id: int
) -> BusinessRule:
    rule = await session.scalar(
        select(BusinessRule).where(BusinessRule.id == rule_id).with_for_update()
    )
    if rule is None:
        raise AppError(
            RESOURCE_NOT_FOUND,
            "业务规则版本不存在",
            {"resource_type": "BUSINESS_RULE", "resource_id": rule_id},
        )
    return rule


async def set_business_rule_active(
    session: AsyncSession,
    rule: BusinessRule,
    *,
    is_active: bool,
) -> None:
    """在 rule_code advisory 锁及行锁下切换版本启停状态。

    激活前须由调用方校验载荷；函数内先停用其他活跃版本并 flush，
    审计记录与 commit/refresh 归调用方负责。
    """
    if is_active and not rule.is_active:
        others = (
            await session.scalars(
                select(BusinessRule)
                .where(
                    BusinessRule.rule_code == rule.rule_code,
                    BusinessRule.id != rule.id,
                    BusinessRule.is_active.is_(True),
                )
                .with_for_update()
            )
        ).all()
        for other in others:
            other.is_active = False
        await session.flush()
        rule.is_active = True
    elif not is_active:
        rule.is_active = False
