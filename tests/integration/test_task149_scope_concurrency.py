"""Real PostgreSQL concurrency regressions for scope authorization grants."""

import asyncio
from typing import Any
from uuid import uuid4

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from integration.conftest import auth_headers_for
from tomori.models.audit_log import AuditLog
from tomori.models.scope_authorization import ScopeAuthorization


async def _wait_for_waiters(
    session: AsyncSession, holder_pid: int, expected_pids: set[int]
) -> None:
    assert expected_pids
    assert holder_pid not in expected_pids
    statement = text(
        """
        SELECT waiter.pid
        FROM pg_locks holder
        JOIN pg_locks waiter ON waiter.locktype = holder.locktype
          AND waiter.database IS NOT DISTINCT FROM holder.database
          AND waiter.classid IS NOT DISTINCT FROM holder.classid
          AND waiter.objid IS NOT DISTINCT FROM holder.objid
          AND waiter.objsubid IS NOT DISTINCT FROM holder.objsubid
        WHERE holder.pid = :pid AND holder.locktype = 'advisory' AND holder.granted
          AND NOT waiter.granted
          AND :pid = ANY(pg_blocking_pids(waiter.pid))
        """
    )
    async with asyncio.timeout(15):
        while True:
            waiting_pids = set(
                (await session.scalars(statement, {"pid": holder_pid})).all()
            )
            if waiting_pids == expected_pids:
                return
            await asyncio.sleep(0.02)


@pytest.mark.parametrize("existing", [False, True], ids=["empty", "existing"])
async def test_concurrent_scope_grants_preserve_history(
    api_client: AsyncClient,
    async_engine: AsyncEngine,
    existing: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    admin = await auth_headers_for(api_client, "admin")
    tech = await auth_headers_for(api_client, "tech1")
    me = await api_client.get("/api/v1/auth/me", headers=tech)
    assert me.status_code == 200, me.text
    account_id = me.json()["account"]["id"]
    region_ids = []
    for index in range(2):
        region = await api_client.post(
            "/api/v1/regions",
            headers=admin,
            json={"region_code": f"TASK149-{index}", "name": f"task149-{index}"},
        )
        assert region.status_code == 201, region.text
        region_ids.append(region.json()["id"])

    payload = {
        "account_id": account_id,
        "region_id": region_ids[0],
        "scope_type": "REPAIR",
    }
    previous_id = None
    if existing:
        previous = await api_client.post(
            "/api/v1/scope-authorizations",
            headers=admin,
            json={**payload, "remark": "previous"},
        )
        assert previous.status_code == 201, previous.text
        previous_id = previous.json()["id"]

    lock_name = f"tomori:scope:{account_id}:{region_ids[0]}:REPAIR"
    request_ids = [uuid4(), uuid4(), uuid4()]
    original_execute = AsyncSession.execute
    request_pids: dict[asyncio.Task[Any], int] = {}
    captured = asyncio.Event()
    tasks: list[asyncio.Task[Response]] = []

    async def capture_pid(
        session: AsyncSession, statement: Any, *args: Any, **kwargs: Any
    ) -> Any:
        task = asyncio.current_task()
        if (
            task in tasks
            and "pg_advisory_xact_lock" in str(statement)
            and args
            and args[0] == {"lock_name": lock_name}
        ):
            assert task is not None
            pid = await session.scalar(text("SELECT pg_backend_pid()"))
            assert isinstance(pid, int)
            request_pids[task] = pid
            captured.set()
        return await original_execute(session, statement, *args, **kwargs)

    monkeypatch.setattr(AsyncSession, "execute", capture_pid)
    async with (
        AsyncSession(async_engine) as holder,
        AsyncSession(async_engine) as observer,
    ):
        await holder.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:name, 0))"),
            {"name": lock_name},
        )
        pid = await holder.scalar(text("SELECT pg_backend_pid()"))
        assert isinstance(pid, int)
        try:
            for remark, request_id in zip(
                ("first", "second"), request_ids[:2], strict=True
            ):
                captured.clear()
                tasks.append(
                    asyncio.create_task(
                        api_client.post(
                            "/api/v1/scope-authorizations",
                            headers={**admin, "X-Request-Id": str(request_id)},
                            json={**payload, "remark": remark},
                        )
                    )
                )
                await asyncio.wait_for(captured.wait(), timeout=15)
                assert len(set(request_pids.values())) == len(tasks)
                await _wait_for_waiters(observer, pid, set(request_pids.values()))

            other = await asyncio.wait_for(
                api_client.post(
                    "/api/v1/scope-authorizations",
                    headers={**admin, "X-Request-Id": str(request_ids[2])},
                    json={**payload, "region_id": region_ids[1], "remark": "other"},
                ),
                timeout=15,
            )
            assert other.status_code == 201, other.text
            async with AsyncSession(async_engine) as session:
                stored_other = await session.get(ScopeAuthorization, other.json()["id"])
                assert stored_other is not None
                assert stored_other.account_id == account_id
                assert stored_other.region_id == region_ids[1]
                assert stored_other.scope_type == "REPAIR"
                assert stored_other.remark == "other"
                assert stored_other.is_active is True
            assert all(not task.done() for task in tasks)
            await holder.commit()
            responses = await asyncio.wait_for(asyncio.gather(*tasks), timeout=15)
        finally:
            await holder.rollback()
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    assert all(response.status_code == 201 for response in responses), [
        (response.status_code, response.text) for response in responses
    ]
    bodies = [response.json() for response in responses]
    assert len({body["id"] for body in bodies}) == 2
    assert [body["remark"] for body in bodies] == ["first", "second"]

    async with AsyncSession(async_engine) as session:
        rows = list(
            (
                await session.scalars(
                    select(ScopeAuthorization).where(
                        ScopeAuthorization.account_id == account_id,
                        ScopeAuthorization.region_id == region_ids[0],
                        ScopeAuthorization.scope_type == "REPAIR",
                    )
                )
            ).all()
        )
        other_rows = list(
            (
                await session.scalars(
                    select(ScopeAuthorization).where(
                        ScopeAuthorization.account_id == account_id,
                        ScopeAuthorization.region_id == region_ids[1],
                        ScopeAuthorization.scope_type == "REPAIR",
                    )
                )
            ).all()
        )
        assert len(other_rows) == 1
        stored_other = other_rows[0]
        assert stored_other.id == other.json()["id"]
        assert stored_other.remark == "other"
        assert stored_other.is_active is True
        all_bodies = [*bodies, other.json()]
        audits = list(
            (
                await session.scalars(
                    select(AuditLog).where(AuditLog.request_id.in_(request_ids))
                )
            ).all()
        )
        assert len(audits) == 3
        by_request = {audit.request_id: audit for audit in audits}
        assert set(by_request) == set(request_ids)
        for body, request_id in zip(all_bodies, request_ids, strict=True):
            audit = by_request[request_id]
            assert audit.action == "SCOPE_AUTHORIZATION_GRANTED"
            assert audit.resource_type == "SCOPE_AUTHORIZATION"
            assert audit.resource_id == body["id"]
            assert audit.response_status == 201
            assert audit.error_code is None
            assert audit.method == "POST"
            assert audit.path == "/api/v1/scope-authorizations"
            assert audit.actor_username == "admin"
            assert audit.actor_role_code == "ADMIN"
            assert audit.business_snapshot_json == {
                "account_id": account_id,
                "region_id": body["region_id"],
                "scope_type": "REPAIR",
                "raw_request_id": str(request_id),
            }
    expected_ids = {body["id"] for body in bodies}
    if previous_id is not None:
        expected_ids.add(previous_id)
    assert {row.id for row in rows} == expected_ids
    assert len(rows) == len(expected_ids)
    active_ids = {row.id for row in rows if row.is_active}
    assert len(active_ids) == 1
    assert active_ids <= {body["id"] for body in bodies}
    assert {row.id for row in rows if not row.is_active} == expected_ids - active_ids
