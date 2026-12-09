"""Unit coverage for authorization locks and post-lock actor validation."""

import asyncio
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import Select
from sqlalchemy.ext.asyncio import AsyncSession

from tomori.api.deps import CurrentPrincipal
from tomori.models.account import Account
from tomori.services.authorization import guard_actor_write, lock_actor_accounts
from tomori.services.exceptions import TOKEN_INVALID, AppError


def test_actor_guard_locks_before_refresh_and_checks_frozen_token_version() -> None:
    events: list[str] = []
    account = Account(id=7, status="ACTIVE", token_version=3)
    principal = CurrentPrincipal(
        account=account, role_code="ADMIN", authenticated_token_version=3
    )
    session = SimpleNamespace()

    async def execute(*args: object) -> None:
        events.append("lock")

    async def scalar(statement: Select[Any]) -> Account:
        events.append("account")
        assert statement.get_execution_options().get("populate_existing") is True
        return account

    async def scalars(statement: object) -> Mock:
        events.append("roles")
        return Mock(all=Mock(return_value=["ADMIN"]))

    session.execute = AsyncMock(side_effect=execute)
    session.scalar = AsyncMock(side_effect=scalar)
    session.scalars = AsyncMock(side_effect=scalars)
    assert (
        asyncio.run(guard_actor_write(cast(AsyncSession, session), principal))
        is account
    )
    assert events == ["lock", "account", "roles"]
    assert "pg_advisory_xact_lock_shared" in str(session.execute.await_args.args[0])
    assert session.execute.await_args.args[1] == {"lock_name": "tomori:actor-auth:7"}


@pytest.mark.parametrize(
    ("status", "version", "missing"),
    [("DISABLED", 3, False), ("ACTIVE", 4, False), ("ACTIVE", 3, True)],
)
def test_actor_guard_rejects_stale_or_missing_account(
    status: str, version: int, missing: bool
) -> None:
    account = Account(id=7, status="ACTIVE", token_version=3)
    principal = CurrentPrincipal(
        account=account, role_code="ADMIN", authenticated_token_version=3
    )
    refreshed = None if missing else Account(id=7, status=status, token_version=version)
    session = SimpleNamespace(
        execute=AsyncMock(),
        scalar=AsyncMock(return_value=refreshed),
        scalars=AsyncMock(),
    )
    with pytest.raises(AppError) as caught:
        asyncio.run(guard_actor_write(cast(AsyncSession, session), principal))
    assert caught.value.code == TOKEN_INVALID
    session.scalars.assert_not_awaited()


def test_actor_guard_rejects_identity_map_token_change() -> None:
    account = Account(id=7, status="ACTIVE", token_version=3)
    principal = CurrentPrincipal(
        account=account, role_code="ADMIN", authenticated_token_version=3
    )

    async def refresh(statement: object) -> Account:
        account.token_version = 4
        return account

    session = SimpleNamespace(
        execute=AsyncMock(), scalar=AsyncMock(side_effect=refresh)
    )
    with pytest.raises(AppError) as caught:
        asyncio.run(guard_actor_write(cast(AsyncSession, session), principal))
    assert caught.value.code == TOKEN_INVALID


@pytest.mark.parametrize(
    "roles", [[], ["INSPECTOR"], ["ADMIN", "ADMIN"], ["ADMIN", "INSPECTOR"]]
)
def test_actor_guard_requires_exactly_one_matching_role(roles: list[str]) -> None:
    account = Account(id=7, status="ACTIVE", token_version=3)
    principal = CurrentPrincipal(
        account=account, role_code="ADMIN", authenticated_token_version=3
    )
    session = SimpleNamespace(
        execute=AsyncMock(),
        scalar=AsyncMock(return_value=account),
        scalars=AsyncMock(return_value=Mock(all=Mock(return_value=roles))),
    )
    with pytest.raises(AppError) as caught:
        asyncio.run(guard_actor_write(cast(AsyncSession, session), principal))
    assert caught.value.code == TOKEN_INVALID


@pytest.mark.parametrize(
    ("exclusive", "function"),
    [(False, "pg_advisory_xact_lock_shared"), (True, "pg_advisory_xact_lock")],
)
def test_actor_locks_are_sorted_deduplicated_and_use_requested_mode(
    exclusive: bool, function: str
) -> None:
    session = SimpleNamespace(execute=AsyncMock())
    asyncio.run(
        lock_actor_accounts(
            cast(AsyncSession, session), [9, 2, 9, 4], exclusive=exclusive
        )
    )
    calls = session.execute.await_args_list
    assert [item.args[1]["lock_name"] for item in calls] == [
        "tomori:actor-auth:2",
        "tomori:actor-auth:4",
        "tomori:actor-auth:9",
    ]
    assert all(
        str(item.args[0]) == f"SELECT {function}(hashtextextended(:lock_name, 0))"
        for item in calls
    )
