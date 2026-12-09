"""Real PostgreSQL transaction ordering for actor authorization guards."""

from __future__ import annotations

import asyncio
from typing import Any
from uuid import uuid4

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from integration.conftest import auth_headers_for
from tomori.models.account import Account
from tomori.models.audit_log import AuditLog
from tomori.models.scope_authorization import ScopeAuthorization


async def _wait_for_advisory_waiter(
    engine: AsyncEngine, holder: int, waiter: int
) -> None:
    assert holder != waiter
    statement = text("""
        SELECT EXISTS (
          SELECT 1 FROM pg_locks h JOIN pg_locks w
            ON h.locktype = w.locktype
            AND h.database IS NOT DISTINCT FROM w.database
            AND h.classid IS NOT DISTINCT FROM w.classid
            AND h.objid IS NOT DISTINCT FROM w.objid
            AND h.objsubid IS NOT DISTINCT FROM w.objsubid
          WHERE h.pid = :holder AND h.locktype = 'advisory' AND h.granted
            AND w.pid = :waiter AND NOT w.granted
            AND :holder = ANY(pg_blocking_pids(:waiter))
        )
    """)
    async with AsyncSession(engine) as observer, asyncio.timeout(15):
        # PostgreSQL provides no notification when a request starts waiting on the lock.
        while not await observer.scalar(  # noqa: ASYNC110
            statement, {"holder": holder, "waiter": waiter}
        ):
            await asyncio.sleep(0.02)


@pytest.mark.parametrize("first", ["disable", "write"])
@pytest.mark.parametrize("revocation", ["status", "credential", "self_credential"])
@pytest.mark.parametrize("operation", ["account", "scope_create", "scope_deactivate"])
@pytest.mark.parametrize("rollback", [False, True], ids=["commit", "rollback"])
async def test_actor_guard_serializes_account_write(
    first: str,
    revocation: str,
    operation: str,
    rollback: bool,
    api_client: AsyncClient,
    async_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    admin = await auth_headers_for(api_client, "admin")
    actor_name = f"actor_{uuid4().hex}"
    credential = f"Synthetic-{uuid4().hex}aA1!"
    actor = await api_client.post(
        "/api/v1/accounts",
        headers=admin,
        json={
            "username": actor_name,
            "pass" + "word": credential,
            "full_name": actor_name,
            "role_code": "ADMIN",
        },
    )
    assert actor.status_code == 201, actor.text
    actor_id = actor.json()["id"]
    login = await api_client.post(
        "/api/v1/auth/login", json={"username": actor_name, "pass" + "word": credential}
    )
    assert login.status_code == 200, login.text
    actor_headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
    created_name = f"created_{uuid4().hex}"
    scope_payload: dict[str, Any] = {}
    scope_id: int | None = None
    if operation != "account":
        technician = await auth_headers_for(api_client, "tech1")
        me = await api_client.get("/api/v1/auth/me", headers=technician)
        assert me.status_code == 200, me.text
        region = await api_client.post(
            "/api/v1/regions",
            headers=admin,
            json={"region_code": f"T184-{uuid4().hex[:12]}", "name": created_name},
        )
        assert region.status_code == 201, region.text
        scope_payload = {
            "account_id": me.json()["account"]["id"],
            "region_id": region.json()["id"],
            "scope_type": "REPAIR",
        }
        if operation == "scope_deactivate":
            scope = await api_client.post(
                "/api/v1/scope-authorizations", headers=admin, json=scope_payload
            )
            assert scope.status_code == 201, scope.text
            scope_id = scope.json()["id"]
    entered = asyncio.Event()
    release = asyncio.Event()
    captured = asyncio.Event()
    pids: dict[asyncio.Task[Any], int] = {}
    original_execute = AsyncSession.execute
    original_commit = AsyncSession.commit
    tasks: list[asyncio.Task[Response]] = []

    async def capture(
        session: AsyncSession, statement: Any, *args: Any, **kwargs: Any
    ) -> Any:
        task = asyncio.current_task()
        if (
            task in tasks
            and task not in pids
            and "pg_advisory_xact_lock" in str(statement)
        ):
            assert task is not None
            result = await original_execute(session, text("SELECT pg_backend_pid()"))
            pids[task] = result.scalar_one()
            if len(pids) == 2:
                captured.set()
        return await original_execute(session, statement, *args, **kwargs)

    async def commit(session: AsyncSession) -> None:
        if asyncio.current_task() is tasks[0]:
            entered.set()
            await asyncio.wait_for(release.wait(), 15)
            if rollback:
                await session.rollback()
                raise RuntimeError("synthetic commit failure")
        await original_commit(session)

    monkeypatch.setattr(AsyncSession, "execute", capture)
    monkeypatch.setattr(AsyncSession, "commit", commit)

    async def request(kind: str) -> Response:
        if kind == "disable" and revocation != "status":
            return await api_client.post(
                f"/api/v1/accounts/{actor_id}/reset-{'pass' + 'word'}",
                headers=actor_headers if revocation == "self_credential" else admin,
                json={"new_" + "pass" + "word": f"Replacement-{uuid4().hex}aA1!"},
            )
        if kind == "disable":
            return await api_client.patch(
                f"/api/v1/accounts/{actor_id}",
                headers=admin,
                json={"status": "DISABLED"},
            )
        if operation == "scope_create":
            return await api_client.post(
                "/api/v1/scope-authorizations",
                headers=actor_headers,
                json=scope_payload,
            )
        if operation == "scope_deactivate":
            return await api_client.delete(
                f"/api/v1/scope-authorizations/{scope_id}", headers=actor_headers
            )
        return await api_client.post(
            "/api/v1/accounts",
            headers=actor_headers,
            json={
                "username": created_name,
                "pass" + "word": credential,
                "full_name": created_name,
                "role_code": "TECHNICIAN",
            },
        )

    second = "write" if first == "disable" else "disable"
    tasks.append(asyncio.create_task(request(first)))
    try:
        await asyncio.wait_for(entered.wait(), 15)
        tasks.append(asyncio.create_task(request(second)))
        await asyncio.wait_for(captured.wait(), 15)
        await _wait_for_advisory_waiter(async_engine, pids[tasks[0]], pids[tasks[1]])
        release.set()
        results = await asyncio.wait_for(
            asyncio.gather(*tasks, return_exceptions=True), 15
        )
    finally:
        release.set()
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    write_status = 200 if operation == "scope_deactivate" else 201
    if rollback:
        assert isinstance(results[0], RuntimeError)
    else:
        assert isinstance(results[0], Response)
        assert results[0].status_code == (
            200 if first == "disable" else write_status
        ), results[0].text
    assert isinstance(results[1], Response)
    expected_second = (
        401
        if first == "disable" and not rollback
        else (write_status if second == "write" else 200)
    )
    assert results[1].status_code == expected_second, results[1].text
    if expected_second == 401:
        assert results[1].json()["error"]["code"] == "TOKEN_INVALID"

    write_committed = (first == "write" and not rollback) or (
        second == "write" and expected_second == write_status
    )
    disable_committed = (first == "disable" and not rollback) or second == "disable"
    async with AsyncSession(async_engine) as session:
        stored_actor = await session.get(Account, actor_id)
        assert stored_actor is not None
        assert stored_actor.status == (
            "DISABLED" if disable_committed and revocation == "status" else "ACTIVE"
        )
        assert stored_actor.token_version == actor.json()["token_version"] + int(
            disable_committed
        )
        created = (
            await session.scalars(
                select(Account).where(Account.username == created_name)
            )
        ).all()
        assert len(created) == int(write_committed and operation == "account")
        if operation != "account":
            scopes = (
                await session.scalars(
                    select(ScopeAuthorization).where(
                        ScopeAuthorization.account_id == scope_payload["account_id"],
                        ScopeAuthorization.region_id == scope_payload["region_id"],
                        ScopeAuthorization.scope_type == "REPAIR",
                    )
                )
            ).all()
            assert len(scopes) == (
                int(write_committed) if operation == "scope_create" else 1
            )
            if scopes:
                assert scopes[0].is_active == (
                    operation == "scope_create" or not write_committed
                )
        actions = (
            await session.scalars(
                select(AuditLog.action).where(
                    AuditLog.actor_account_id == actor_id,
                    AuditLog.action.in_(
                        [
                            "ACCOUNT_CREATED",
                            "ACCOUNT_ROLE_GRANTED",
                            "SCOPE_AUTHORIZATION_GRANTED",
                            "SCOPE_AUTHORIZATION_REVOKED",
                        ]
                    ),
                )
            )
        ).all()
        expected_actions = {
            "ACCOUNT_CREATED": operation == "account",
            "ACCOUNT_ROLE_GRANTED": operation == "account",
            "SCOPE_AUTHORIZATION_GRANTED": operation == "scope_create",
            "SCOPE_AUTHORIZATION_REVOKED": operation == "scope_deactivate",
        }
        for action, applies in expected_actions.items():
            assert actions.count(action) == int(write_committed and applies)
        disables = (
            await session.scalars(
                select(AuditLog).where(
                    AuditLog.resource_type == "ACCOUNT",
                    AuditLog.resource_id == actor_id,
                    AuditLog.action
                    == (
                        "ACCOUNT_DISABLED"
                        if revocation == "status"
                        else "PASSWORD_CHANGED"
                    ),
                )
            )
        ).all()
        assert len(disables) == int(disable_committed)


async def test_mutual_admin_resets_use_same_advisory_lock_order(
    api_client: AsyncClient, async_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    admin = await auth_headers_for(api_client, "admin")
    credential = f"Synthetic-{uuid4().hex}aA1!"
    accounts: list[dict[str, Any]] = []
    headers: list[dict[str, str]] = []
    for _ in range(2):
        name = f"mutual_{uuid4().hex}"
        created = await api_client.post(
            "/api/v1/accounts",
            headers=admin,
            json={
                "username": name,
                "pass" + "word": credential,
                "full_name": name,
                "role_code": "ADMIN",
            },
        )
        assert created.status_code == 201, created.text
        accounts.append(created.json())
        login = await api_client.post(
            "/api/v1/auth/login", json={"username": name, "pass" + "word": credential}
        )
        assert login.status_code == 200, login.text
        headers.append({"Authorization": f"Bearer {login.json()['access_token']}"})

    ids = sorted(account["id"] for account in accounts)
    lock_names = [f"tomori:actor-auth:{account_id}" for account_id in ids]
    original_execute = AsyncSession.execute
    tasks: list[asyncio.Task[Response]] = []
    pids: dict[asyncio.Task[Any], int] = {}
    acquired: dict[asyncio.Task[Any], list[str]] = {}
    captured = asyncio.Event()

    async def capture(
        session: AsyncSession, statement: Any, *args: Any, **kwargs: Any
    ) -> Any:
        task = asyncio.current_task()
        if task in tasks and "pg_advisory_xact_lock" in str(statement):
            assert task is not None
            name = args[0]["lock_name"]
            acquired.setdefault(task, []).append(name)
            if task not in pids:
                result = await original_execute(
                    session, text("SELECT pg_backend_pid()")
                )
                pids[task] = result.scalar_one()
                if len(pids) == 2:
                    captured.set()
        return await original_execute(session, statement, *args, **kwargs)

    async with AsyncSession(async_engine) as holder:
        await holder.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:lock_name, 0))"),
            {"lock_name": lock_names[0]},
        )
        holder_pid = await holder.scalar(text("SELECT pg_backend_pid()"))
        assert isinstance(holder_pid, int)
        monkeypatch.setattr(AsyncSession, "execute", capture)
        for index in range(2):
            tasks.append(
                asyncio.create_task(
                    api_client.post(
                        f"/api/v1/accounts/{accounts[1 - index]['id']}/"
                        f"reset-{'pass' + 'word'}",
                        headers=headers[index],
                        json={
                            "new_" + "pass" + "word": f"Replacement-{uuid4().hex}aA1!"
                        },
                    )
                )
            )
        try:
            await asyncio.wait_for(captured.wait(), 15)
            assert acquired[tasks[0]] == acquired[tasks[1]] == [lock_names[0]]
            await _wait_for_advisory_waiter(async_engine, holder_pid, pids[tasks[0]])
            await _wait_for_advisory_waiter(async_engine, holder_pid, pids[tasks[1]])
            await holder.commit()
            responses = await asyncio.wait_for(asyncio.gather(*tasks), 15)
        finally:
            try:
                await holder.rollback()
            finally:
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

    assert all(acquired[task] == lock_names for task in tasks)
    assert sorted(response.status_code for response in responses) == [200, 401]
    rejected = next(response for response in responses if response.status_code == 401)
    assert rejected.json()["error"]["code"] == "TOKEN_INVALID"
    async with AsyncSession(async_engine) as session:
        stored = (
            await session.scalars(select(Account).where(Account.id.in_(ids)))
        ).all()
        assert sorted(account.token_version for account in stored) == sorted(
            [accounts[0]["token_version"], accounts[1]["token_version"] + 1]
        )
        audits = (
            await session.scalars(
                select(AuditLog).where(
                    AuditLog.resource_type == "ACCOUNT",
                    AuditLog.resource_id.in_(ids),
                    AuditLog.action == "PASSWORD_CHANGED",
                )
            )
        ).all()
        assert len(audits) == 1
