"""PostgreSQL regressions for authentication and credential revocation races."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from typing import Any, cast

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from integration.conftest import auth_headers_for
from tomori.models.account import Account
from tomori.models.audit_log import AuditLog


async def _create_account(
    client: AsyncClient, headers: dict[str, str], role: str
) -> dict[str, Any]:
    username = f"race_{uuid.uuid4().hex}"
    response = await client.post(
        "/api/v1/accounts",
        headers=headers,
        json={
            "username": username,
            "password": "initial-secret-123",
            "full_name": username,
            "role_code": role,
        },
    )
    assert response.status_code == 201, response.text
    return cast(dict[str, Any], response.json())


async def _wait_blocked(
    engine: AsyncEngine, holder_pid: int, expected_pids: set[int] | None = None
) -> None:
    async with AsyncSession(engine) as observer, asyncio.timeout(15):
        while True:
            await observer.execute(text("SELECT pg_stat_clear_snapshot()"))
            blocked = set(
                (
                    await observer.scalars(
                        text(
                            (
                                """
                    WITH RECURSIVE blocked(pid) AS (
                        SELECT CAST(:pid AS integer)
                        UNION
                        SELECT activity.pid
                        FROM pg_stat_activity AS activity
                        JOIN blocked ON """
                                """blocked.pid = ANY(pg_blocking_pids(activity.pid))
                    )
                    SELECT pid FROM blocked WHERE pid != :pid
                    """
                            )
                        ),
                        {"pid": holder_pid},
                    )
                ).all()
            )
            if (
                expected_pids.issubset(blocked)
                if expected_pids is not None
                else bool(blocked)
            ):
                return
            await asyncio.sleep(0.02)


@pytest.mark.parametrize("first", ["login", "reset"])
async def test_login_and_reset_are_serialized(
    first: str,
    api_client: AsyncClient,
    async_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    admin = await auth_headers_for(api_client, "admin")
    account = await _create_account(api_client, admin, "TECHNICIAN")
    account_id = account["id"]
    entered = asyncio.Event()
    release = asyncio.Event()
    holder_pid: int | None = None
    original_commit = AsyncSession.commit
    first_task: asyncio.Task[Response] | None = None

    async def controlled_commit(session: AsyncSession) -> None:
        nonlocal holder_pid
        if asyncio.current_task() is first_task:
            holder_pid = await session.scalar(text("SELECT pg_backend_pid()"))
            entered.set()
            await asyncio.wait_for(release.wait(), timeout=15)
        await original_commit(session)

    monkeypatch.setattr(AsyncSession, "commit", controlled_commit)

    def login() -> Awaitable[Response]:
        return api_client.post(
            "/api/v1/auth/login",
            json={"username": account["username"], "password": "initial-secret-123"},
        )

    def reset() -> Awaitable[Response]:
        return api_client.post(
            f"/api/v1/accounts/{account_id}/reset-password",
            headers=admin,
            json={"new_password": "replacement-secret-456"},
        )

    requests: dict[str, Callable[[], Awaitable[Response]]] = {
        "login": login,
        "reset": reset,
    }
    second = "reset" if first == "login" else "login"
    first_task = asyncio.ensure_future(requests[first]())
    second_task: asyncio.Future[Response] | None = None
    try:
        await asyncio.wait_for(entered.wait(), timeout=15)
        assert holder_pid is not None
        second_task = asyncio.ensure_future(requests[second]())
        await _wait_blocked(async_engine, holder_pid)
        release.set()
        first_response, second_response = await asyncio.wait_for(
            asyncio.gather(first_task, second_task), timeout=15
        )
    finally:
        release.set()
        for task in (first_task, second_task):
            if task is not None and not task.done():
                task.cancel()
        await asyncio.gather(
            *(task for task in (first_task, second_task) if task),
            return_exceptions=True,
        )

    responses = {first: first_response, second: second_response}
    assert responses["reset"].status_code == 200, responses["reset"].text
    if first == "login":
        assert responses["login"].status_code == 200, responses["login"].text
        old_token = responses["login"].json()["access_token"]
        me = await api_client.get(
            "/api/v1/auth/me", headers={"Authorization": f"Bearer {old_token}"}
        )
        assert me.status_code == 401
    else:
        assert responses["login"].status_code == 401, responses["login"].text
        assert responses["login"].json()["error"]["code"] == "INVALID_CREDENTIALS"
    new_login = await api_client.post(
        "/api/v1/auth/login",
        json={"username": account["username"], "password": "replacement-secret-456"},
    )
    assert new_login.status_code == 200, new_login.text
    async with AsyncSession(async_engine) as session:
        stored = await session.get(Account, account_id)
        assert stored is not None
        assert stored.token_version == account["token_version"] + 1
        assert new_login.json()["account"]["token_version"] == stored.token_version
        actions = list(
            (
                await session.scalars(
                    select(AuditLog.action).where(
                        AuditLog.resource_id == account_id,
                        AuditLog.resource_type.in_(["AUTH", "ACCOUNT"]),
                    )
                )
            ).all()
        )
        assert "PASSWORD_CHANGED" in actions
        assert "LOGIN_SUCCEEDED" in actions


async def test_cross_admin_resets_do_not_deadlock(
    api_client: AsyncClient, async_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    admin = await auth_headers_for(api_client, "admin")
    accounts = [await _create_account(api_client, admin, "ADMIN") for _ in range(2)]
    headers = []
    for account in accounts:
        response = await api_client.post(
            "/api/v1/auth/login",
            json={"username": account["username"], "password": "initial-secret-123"},
        )
        assert response.status_code == 200, response.text
        headers.append({"Authorization": f"Bearer {response.json()['access_token']}"})

    original_scalar = AsyncSession.scalar
    request_pids: dict[asyncio.Task[Any], int] = {}
    captured = asyncio.Event()
    tasks: list[asyncio.Task[Response]] = []

    async def capture_pid(
        session: AsyncSession, statement: Any, *args: Any, **kwargs: Any
    ) -> Any:
        task = asyncio.current_task()
        if task is not None and task in tasks and task not in request_pids:
            request_pids[task] = await original_scalar(
                session, text("SELECT pg_backend_pid()")
            )
            if len(request_pids) == 2:
                captured.set()
        return await original_scalar(session, statement, *args, **kwargs)

    monkeypatch.setattr(AsyncSession, "scalar", capture_pid)
    async with AsyncSession(async_engine) as holder:
        await holder.scalar(
            select(Account)
            .where(Account.id == min(a["id"] for a in accounts))
            .with_for_update(key_share=True)
        )
        pid = await holder.scalar(text("SELECT pg_backend_pid()"))
        assert pid is not None
        tasks = [
            asyncio.create_task(
                api_client.post(
                    f"/api/v1/accounts/{accounts[1 - index]['id']}/reset-password",
                    headers=headers[index],
                    json={"new_password": "replacement-secret-456"},
                )
            )
            for index in range(2)
        ]
        try:
            await asyncio.wait_for(captured.wait(), timeout=15)
            await _wait_blocked(
                async_engine, pid, expected_pids=set(request_pids.values())
            )
            await holder.commit()
            responses = await asyncio.wait_for(asyncio.gather(*tasks), timeout=15)
        finally:
            await holder.rollback()
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
    assert sorted(response.status_code for response in responses) == [200, 401]
    async with AsyncSession(async_engine) as session:
        rows = list(
            (
                await session.scalars(
                    select(Account).where(Account.id.in_([a["id"] for a in accounts]))
                )
            ).all()
        )
        assert sorted(row.token_version for row in rows) == sorted(
            [accounts[0]["token_version"], accounts[1]["token_version"] + 1]
        )
        audits = list(
            (
                await session.scalars(
                    select(AuditLog).where(
                        AuditLog.action == "PASSWORD_CHANGED",
                        AuditLog.resource_id.in_([a["id"] for a in accounts]),
                    )
                )
            ).all()
        )
        assert len(audits) == 1
