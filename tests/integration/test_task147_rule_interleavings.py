"""Rule publication and activation serialize even with no prior row."""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from typing import Any
from uuid import UUID

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import delete, func, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from integration.conftest import auth_headers_for
from tomori.api.v1 import master_data
from tomori.models.audit_log import AuditLog
from tomori.models.business_rule import BusinessRule


async def _ordered_requests(
    engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    requests: list[Coroutine[Any, Any, Response]],
) -> list[Response]:
    original_lock = master_data._lock_business_rule_code
    acquired = asyncio.Event()
    release = asyncio.Event()
    pids: dict[asyncio.Task[Response], int] = {}
    tasks: list[asyncio.Task[Response]] = []

    async def gated_lock(session: AsyncSession, rule_code: str) -> None:
        task = asyncio.current_task()
        assert task is not None and task in tasks
        pid = await session.scalar(text("SELECT pg_backend_pid()"))
        assert isinstance(pid, int)
        pids[task] = pid
        await original_lock(session, rule_code)
        if task is tasks[0]:
            acquired.set()
            await asyncio.wait_for(release.wait(), timeout=60)

    monkeypatch.setattr(master_data, "_lock_business_rule_code", gated_lock)
    try:
        tasks.append(asyncio.create_task(requests[0]))
        await asyncio.wait_for(acquired.wait(), timeout=15)
        tasks.append(asyncio.create_task(requests[1]))
        async with AsyncSession(engine) as observer:
            async with asyncio.timeout(15):
                while tasks[1] not in pids:  # noqa: ASYNC110
                    await asyncio.sleep(0.02)
                assert pids[tasks[0]] != pids[tasks[1]]
                while not await observer.scalar(  # noqa: ASYNC110
                    text("SELECT :holder = ANY(pg_blocking_pids(:waiter))"),
                    {"holder": pids[tasks[0]], "waiter": pids[tasks[1]]},
                ):
                    await asyncio.sleep(0.02)
        release.set()
        return list(await asyncio.wait_for(asyncio.gather(*tasks), timeout=15))
    finally:
        release.set()
        for task in tasks:
            if not task.done():
                task.cancel()
        done, pending = await asyncio.wait(tasks, timeout=15)
        await asyncio.gather(*done, return_exceptions=True)
        if len(tasks) < 2:
            requests[1].close()
        assert not pending, "request tasks did not stop after cancellation"


async def _assert_rule_audit(
    session: AsyncSession,
    response: Response,
    action: str,
    method: str,
    snapshot: dict[str, object],
) -> None:
    request_id = response.headers["x-request-id"]
    audits = (
        await session.scalars(
            select(AuditLog).where(AuditLog.request_id == UUID(request_id))
        )
    ).all()
    assert len(audits) == 1
    audit = audits[0]
    assert audit.action == action
    assert audit.resource_type == "BUSINESS_RULE"
    assert audit.resource_id == response.json()["id"]
    assert audit.ticket_id is None
    assert audit.method == method
    assert audit.path == response.request.url.path
    assert audit.response_status == response.status_code
    assert audit.error_code is None
    assert audit.business_snapshot_json == {**snapshot, "raw_request_id": request_id}


async def test_first_rule_publications_share_code_lock(
    api_client: AsyncClient, async_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    headers = await auth_headers_for(api_client, "admin")
    code = "ai_candidate_ttl_hours"
    async with AsyncSession(async_engine) as session, session.begin():
        await session.execute(
            delete(BusinessRule).where(BusinessRule.rule_code == code)
        )
    responses = await _ordered_requests(
        async_engine,
        monkeypatch,
        [
            api_client.post(
                "/api/v1/business-rules",
                headers=headers,
                json={"rule_code": code, "rule_value": {"ttl_hours": hours}},
            )
            for hours in (48, 72)
        ],
    )
    assert [r.status_code for r in responses] == [201, 201]
    assert [r.json()["version"] for r in responses] == [1, 2]
    async with AsyncSession(async_engine) as session:
        rows = (
            await session.scalars(
                select(BusinessRule).where(BusinessRule.rule_code == code)
            )
        ).all()
        assert len(rows) == 2
        assert [row.id for row in rows if row.is_active] == [responses[1].json()["id"]]
        assert len({response.headers["x-request-id"] for response in responses}) == 2
        for response in responses:
            await _assert_rule_audit(
                session,
                response,
                "BUSINESS_RULE_CREATED",
                "POST",
                {"rule_code": code, "version": response.json()["version"]},
            )


@pytest.mark.parametrize("first_operation", ["post", "patch"])
async def test_rule_publish_and_reactivation_serialize(
    api_client: AsyncClient,
    async_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    first_operation: str,
) -> None:
    headers = await auth_headers_for(api_client, "admin")
    code = "ai_candidate_ttl_hours"
    async with AsyncSession(async_engine) as session:
        old = await session.scalar(
            select(BusinessRule).where(
                BusinessRule.rule_code == code, BusinessRule.is_active.is_(True)
            )
        )
        assert old is not None
        old_id, old_version = old.id, old.version
        prior_version = await session.scalar(
            select(func.max(BusinessRule.version)).where(BusinessRule.rule_code == code)
        )
        assert prior_version is not None
    first = await api_client.post(
        "/api/v1/business-rules",
        headers=headers,
        json={"rule_code": code, "rule_value": {"ttl_hours": 48}},
    )
    assert first.status_code == 201
    post = api_client.post(
        "/api/v1/business-rules",
        headers=headers,
        json={"rule_code": code, "rule_value": {"ttl_hours": 72}},
    )
    patch = api_client.patch(
        f"/api/v1/business-rules/{old_id}", headers=headers, json={"is_active": True}
    )
    requests = [post, patch] if first_operation == "post" else [patch, post]
    responses = await _ordered_requests(async_engine, monkeypatch, requests)
    post_response, patch_response = (
        responses if first_operation == "post" else responses[::-1]
    )
    assert post_response.status_code == 201
    assert patch_response.status_code == 200
    assert post_response.json()["version"] == prior_version + 2
    assert patch_response.json()["id"] == old_id
    new_id = post_response.json()["id"]
    async with AsyncSession(async_engine) as session:
        rows = (
            await session.scalars(
                select(BusinessRule).where(BusinessRule.rule_code == code)
            )
        ).all()
        assert len({r.version for r in rows}) == len(rows)
        active = [row.id for row in rows if row.is_active]
        assert active == [old_id if first_operation == "post" else new_id]
        assert (
            post_response.headers["x-request-id"]
            != patch_response.headers["x-request-id"]
        )
        await _assert_rule_audit(
            session,
            post_response,
            "BUSINESS_RULE_CREATED",
            "POST",
            {"rule_code": code, "version": prior_version + 2},
        )
        await _assert_rule_audit(
            session,
            patch_response,
            "BUSINESS_RULE_UPDATED",
            "PATCH",
            {"rule_code": code, "version": old_version, "is_active": True},
        )
