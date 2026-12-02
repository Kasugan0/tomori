"""Real PostgreSQL concurrency regressions for scope authorization grants."""

import asyncio

import pytest
from httpx import AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from integration.conftest import auth_headers_for
from tomori.models.scope_authorization import ScopeAuthorization


async def _wait_for_waiters(session: AsyncSession, holder_pid: int, count: int) -> None:
    statement = text(
        """
        SELECT count(*)
        FROM pg_locks holder
        JOIN pg_locks waiter ON waiter.locktype = holder.locktype
          AND waiter.database IS NOT DISTINCT FROM holder.database
          AND waiter.classid IS NOT DISTINCT FROM holder.classid
          AND waiter.objid IS NOT DISTINCT FROM holder.objid
          AND waiter.objsubid IS NOT DISTINCT FROM holder.objsubid
        WHERE holder.pid = :pid AND holder.locktype = 'advisory' AND holder.granted
          AND NOT waiter.granted
        """
    )
    async with asyncio.timeout(15):
        while await session.scalar(statement, {"pid": holder_pid}) != count:  # noqa: ASYNC110
            await asyncio.sleep(0.02)


@pytest.mark.parametrize("existing", [False, True], ids=["empty", "existing"])
async def test_concurrent_scope_grants_preserve_history(
    api_client: AsyncClient, async_engine: AsyncEngine, existing: bool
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
    async with (
        AsyncSession(async_engine) as holder,
        AsyncSession(async_engine) as observer,
    ):
        await holder.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:name, 0))"),
            {"name": lock_name},
        )
        pid = await holder.scalar(text("SELECT pg_backend_pid()"))
        assert pid is not None
        tasks = []
        try:
            for remark in ("first", "second"):
                tasks.append(
                    asyncio.create_task(
                        api_client.post(
                            "/api/v1/scope-authorizations",
                            headers=admin,
                            json={**payload, "remark": remark},
                        )
                    )
                )
                await _wait_for_waiters(observer, pid, len(tasks))

            other = await asyncio.wait_for(
                api_client.post(
                    "/api/v1/scope-authorizations",
                    headers=admin,
                    json={**payload, "region_id": region_ids[1], "remark": "other"},
                ),
                timeout=15,
            )
            assert other.status_code == 201, other.text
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
    assert all(body["is_active"] for body in bodies)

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
    expected_ids = {body["id"] for body in bodies}
    if previous_id is not None:
        expected_ids.add(previous_id)
    assert {row.id for row in rows} == expected_ids
    assert len(rows) == len(expected_ids)
    assert [(row.id, row.remark) for row in rows if row.is_active] == [
        (bodies[1]["id"], "second")
    ]
    assert {row.id for row in rows if not row.is_active} == expected_ids - {
        bodies[1]["id"]
    }
