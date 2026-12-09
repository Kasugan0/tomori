"""Serialize scope changes and AI results on the exact PostgreSQL advisory key."""

import asyncio
from collections.abc import Awaitable, Callable, Coroutine
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Literal
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from sqlalchemy.pool import AsyncAdaptedQueuePool

from integration.conftest import (
    auth_headers_for,
    make_night_normal_lit_png,
    make_occluded_fault_png,
    new_idem_key,
)
from tomori.db.session import get_engine
from tomori.models.audit_log import AuditLog
from tomori.models.fault_evidence import FaultEvidence
from tomori.models.fault_ticket import FaultTicket
from tomori.models.scope_authorization import ScopeAuthorization
from tomori.services.scope_locks import LockMode

_SCOPE = "/api/v1/scope-authorizations"
_AI = "/api/v1/tickets/ai-candidates"
_TIMEOUT = 15
_LOCK_MODES = {"shared": "ShareLock", "exclusive": "ExclusiveLock"}
_Request = Callable[[], Coroutine[Any, Any, Response]]


async def _race(
    engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    lock_name: str,
    first: _Request,
    second: _Request,
    modes: tuple[LockMode, LockMode],
    *,
    while_waiting: Callable[[], Awaitable[None]] | None = None,
) -> tuple[Response, Response]:
    role: ContextVar[str] = ContextVar("scope_race_request", default="")
    pids: dict[str, int] = {}
    held = asyncio.Event()
    release = asyncio.Event()
    ready = asyncio.Event()
    original_execute = AsyncSession.execute
    original_commit = AsyncSession.commit

    async def record_lock(
        session: AsyncSession, statement: Any, *args: Any, **kwargs: Any
    ) -> Any:
        tag = role.get()
        params = args[0] if args else kwargs.get("params")
        if (
            tag in {"holder", "waiter"}
            and "pg_advisory_xact_lock" in str(statement)
            and params == {"lock_name": lock_name}
        ):
            pid = await session.scalar(text("SELECT pg_backend_pid()"))
            assert isinstance(pid, int)
            pids[tag] = pid
            if tag == "waiter":
                ready.set()
        return await original_execute(session, statement, *args, **kwargs)

    async def hold_commit(session: AsyncSession) -> None:
        if role.get() == "holder" and "holder" in pids:
            held.set()
            await asyncio.wait_for(release.wait(), 4 * _TIMEOUT)
        await original_commit(session)

    async def run(tag: str, request: _Request) -> Response:
        token = role.set(tag)
        try:
            return await request()
        finally:
            role.reset(token)

    monkeypatch.setattr(AsyncSession, "execute", record_lock)
    monkeypatch.setattr(AsyncSession, "commit", hold_commit)
    tasks = [asyncio.create_task(run("holder", first))]
    try:
        await asyncio.wait_for(held.wait(), _TIMEOUT)
        tasks.append(asyncio.create_task(run("waiter", second)))
        await asyncio.wait_for(ready.wait(), _TIMEOUT)
        assert pids["holder"] != pids["waiter"]
        await _wait_on_scope(engine, pids, modes, tasks[1])
        if while_waiting is not None:
            await asyncio.wait_for(while_waiting(), _TIMEOUT)
            assert not tasks[1].done()
        release.set()
        left, right = await asyncio.wait_for(asyncio.gather(*tasks), _TIMEOUT)
        pool = get_engine().pool
        assert isinstance(pool, AsyncAdaptedQueuePool)
        assert pool.checkedout() == 0
        return left, right
    finally:
        release.set()
        for task in tasks:
            if not task.done():
                task.cancel()
        done, pending = await asyncio.wait(tasks, timeout=_TIMEOUT)
        await asyncio.gather(*done, return_exceptions=True)
        assert not pending, "scope HTTP tasks did not finish after cancellation"


async def _wait_on_scope(
    engine: AsyncEngine,
    pids: dict[str, int],
    modes: tuple[LockMode, LockMode],
    waiter: asyncio.Task[Response],
) -> None:
    statement = text(
        """
        SELECT EXISTS (
            SELECT 1 FROM pg_locks holder
            JOIN pg_locks waiter ON (waiter.locktype, waiter.database, waiter.classid,
                waiter.objid, waiter.objsubid) = (holder.locktype, holder.database,
                holder.classid, holder.objid, holder.objsubid)
            WHERE holder.locktype = 'advisory' AND holder.granted AND NOT waiter.granted
              AND holder.pid = :holder AND waiter.pid = :waiter
              AND holder.mode = :holder_mode AND waiter.mode = :waiter_mode
              AND holder.pid = ANY(pg_blocking_pids(waiter.pid))
        )
        """
    )
    async with AsyncSession(engine) as observer, asyncio.timeout(_TIMEOUT):
        while True:
            if await observer.scalar(
                statement,
                {
                    **pids,
                    "holder_mode": _LOCK_MODES[modes[0]],
                    "waiter_mode": _LOCK_MODES[modes[1]],
                },
            ):
                return
            assert not waiter.done(), (
                "HTTP request completed without the expected scope wait"
            )
            await asyncio.sleep(0.02)


async def _account(client: AsyncClient, headers: dict[str, str]) -> int:
    me = await client.get("/api/v1/auth/me", headers=headers)
    assert me.status_code == 200, me.text
    account_id = me.json()["account"]["id"]
    assert isinstance(account_id, int)
    return account_id


async def _region(client: AsyncClient, admin: dict[str, str], suffix: str) -> int:
    response = await client.post(
        "/api/v1/regions",
        headers=admin,
        json={"region_code": f"TASK238-{suffix}", "name": f"Task238 {suffix}"},
    )
    assert response.status_code == 201, response.text
    region_id = response.json()["id"]
    assert isinstance(region_id, int)
    return region_id


async def _assert_grants(
    engine: AsyncEngine, account_id: int, region_id: int, expected: dict[int, bool]
) -> None:
    async with AsyncSession(engine) as session:
        rows = await session.execute(
            select(ScopeAuthorization.id, ScopeAuthorization.is_active).where(
                ScopeAuthorization.account_id == account_id,
                ScopeAuthorization.region_id == region_id,
                ScopeAuthorization.scope_type == "INSPECT",
            )
        )
        assert {row.id: row.is_active for row in rows} == expected


async def _audit(engine: AsyncEngine, request_id: str, action: str) -> AuditLog:
    async with AsyncSession(engine) as session:
        audit = (
            await session.scalars(
                select(AuditLog).where(
                    AuditLog.request_id == UUID(request_id), AuditLog.action == action
                )
            )
        ).one()
        assert audit.business_snapshot_json is not None
        assert audit.business_snapshot_json["raw_request_id"] == request_id
        return audit


async def _request_ai(
    client: AsyncClient,
    inspector: dict[str, str],
    request_id: str,
    target: dict[str, str],
    *,
    fault: bool,
) -> Response:
    image = make_occluded_fault_png() if fault else make_night_normal_lit_png()
    return await client.post(
        _AI,
        headers={
            **inspector,
            "X-Request-Id": request_id,
            "Idempotency-Key": new_idem_key("task238-scope-ai"),
        },
        data={**target, "scene_lighting_hint": "night"},
        files=[("files", ("inspection.png", image, "image/png"))],
    )


@pytest.mark.parametrize(
    "existing", [False, True], ids=["empty-grant", "replace-before-delete"]
)
async def test_scope_grant_serializes_exact_key_but_allows_other_region(
    api_client: AsyncClient,
    async_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    existing: bool,
) -> None:
    admin = await auth_headers_for(api_client, "admin")
    inspector = await auth_headers_for(api_client, "inspector1")
    account_id = await _account(api_client, inspector)
    region = await _region(api_client, admin, "A")
    other = await _region(api_client, admin, "B")
    payload = {"account_id": account_id, "region_id": region, "scope_type": "INSPECT"}
    first_id, second_id, other_id, denial_id = (str(uuid4()) for _ in range(4))
    initial_id = None
    if existing:
        initial = await api_client.post(_SCOPE, headers=admin, json=payload)
        assert initial.status_code == 201, initial.text
        initial_id = initial.json()["id"]

    async def first() -> Response:
        return await api_client.post(
            _SCOPE, headers={**admin, "X-Request-Id": first_id}, json=payload
        )

    async def second() -> Response:
        headers = {**admin, "X-Request-Id": second_id}
        if initial_id is not None:
            return await api_client.delete(f"{_SCOPE}/{initial_id}", headers=headers)
        return await api_client.post(_SCOPE, headers=headers, json=payload)

    async def parallel_grant() -> None:
        response = await api_client.post(
            _SCOPE,
            headers={**admin, "X-Request-Id": other_id},
            json={**payload, "region_id": other},
        )
        assert response.status_code == 201, response.text
        await _assert_grants(
            async_engine, account_id, other, {response.json()["id"]: True}
        )
        if not existing:
            denied = await _request_ai(
                api_client,
                inspector,
                denial_id,
                {"region_id": str(region)},
                fault=False,
            )
            assert denied.status_code == 403, denied.text
            assert denied.json()["error"]["code"] == "FORBIDDEN_REGION_SCOPE"

    first_response, second_response = await _race(
        async_engine,
        monkeypatch,
        f"tomori:scope:{account_id}:{region}:INSPECT",
        first,
        second,
        ("exclusive", "exclusive"),
        while_waiting=parallel_grant,
    )
    assert first_response.status_code == 201, first_response.text
    assert second_response.status_code == (200 if existing else 201), (
        second_response.text
    )
    first_grant = first_response.json()["id"]
    second_grant = second_response.json()["id"]
    assert first_grant != second_grant
    assert second_response.json()["is_active"] is not existing
    if existing:
        assert second_grant == initial_id
    await _assert_grants(
        async_engine,
        account_id,
        region,
        {first_grant: existing, second_grant: not existing},
    )
    granted = await _audit(async_engine, first_id, "SCOPE_AUTHORIZATION_GRANTED")
    assert granted.resource_id == first_grant
    assert granted.business_snapshot_json == {**payload, "raw_request_id": first_id}
    action = (
        "SCOPE_AUTHORIZATION_REVOKED" if existing else "SCOPE_AUTHORIZATION_GRANTED"
    )
    second_audit = await _audit(async_engine, second_id, action)
    assert second_audit.resource_id == second_grant
    assert second_audit.response_status == second_response.status_code
    assert second_audit.actor_username == granted.actor_username == "admin"
    parallel_audit = await _audit(async_engine, other_id, "SCOPE_AUTHORIZATION_GRANTED")
    assert parallel_audit.business_snapshot_json == {
        **payload,
        "region_id": other,
        "raw_request_id": other_id,
    }
    if not existing:
        denial = await _audit(async_engine, denial_id, "FORBIDDEN_ACCESS_DENIED")
        assert denial.actor_account_id == account_id
        assert denial.response_status == 403
        assert denial.error_code == "FORBIDDEN_REGION_SCOPE"
        allowed = await asyncio.wait_for(
            _request_ai(
                api_client,
                inspector,
                str(uuid4()),
                {"region_id": str(region)},
                fault=False,
            ),
            _TIMEOUT,
        )
        assert allowed.status_code == 200, allowed.text
        assert allowed.json()["ticket"] is None
        assert len(allowed.json()["evidences"]) == 1


@pytest.mark.parametrize(
    ("change", "ai_first", "fault", "moves", "expected_status"),
    [
        ("delete", False, False, False, 403),
        ("delete", True, True, False, 201),
        ("replace", False, True, False, 201),
        ("replace", True, False, False, 200),
        ("expire", False, True, False, 403),
        ("replace", False, False, True, 422),
    ],
    ids=[
        "delete-before-zero-result",
        "candidate-before-delete",
        "replacement-before-candidate",
        "zero-result-before-replacement",
        "expired-replacement-before-candidate",
        "region-changes-before-zero-result",
    ],
)
async def test_scope_change_serializes_with_ai_result(
    api_client: AsyncClient,
    async_engine: AsyncEngine,
    isolated_upload_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    change: Literal["delete", "replace", "expire"],
    ai_first: bool,
    fault: bool,
    moves: bool,
    expected_status: int,
) -> None:
    admin = await auth_headers_for(api_client, "admin")
    inspector = await auth_headers_for(api_client, "inspector1")
    account_id = await _account(api_client, inspector)
    region = await _region(api_client, admin, "AI")
    outside = await _region(api_client, admin, "MOVE") if moves else None
    admin_id = await _account(api_client, admin)
    managed_regions = (region,) if outside is None else (region, outside)
    for managed_region in managed_regions:
        grant = await api_client.post(
            _SCOPE,
            headers=admin,
            json={
                "account_id": admin_id,
                "region_id": managed_region,
                "scope_type": "MANAGE",
            },
        )
        assert grant.status_code == 201, grant.text

    point = await api_client.post(
        "/api/v1/lighting-points",
        headers=admin,
        json={
            "point_code": "TASK238-POINT",
            "region_id": region,
            "name": "Task238 AI point",
            "road_name": "Task238 road",
            "road_level": "MAIN",
            "longitude": 113,
            "latitude": 34,
        },
    )
    assert point.status_code == 201, point.text
    point_id = point.json()["id"]
    payload = {"account_id": account_id, "region_id": region, "scope_type": "INSPECT"}
    initial = await api_client.post(_SCOPE, headers=admin, json=payload)
    assert initial.status_code == 201, initial.text
    initial_id = initial.json()["id"]
    ai_id, change_id = str(uuid4()), str(uuid4())
    evidence_ids = select(FaultEvidence.id).where(
        FaultEvidence.uploaded_by_account_id == account_id
    )
    async with AsyncSession(async_engine) as observer:
        initial_evidence_ids = (await observer.scalars(evidence_ids)).all()

    def saved_files() -> set[Path]:
        return {path for path in isolated_upload_dir.rglob("*") if path.is_file()}

    initial_files = await asyncio.to_thread(saved_files)

    async def scope_change() -> Response:
        headers = {**admin, "X-Request-Id": change_id}
        if change == "delete":
            return await api_client.delete(f"{_SCOPE}/{initial_id}", headers=headers)
        window = (
            {"valid_from": "2000-01-01T00:00:00Z", "valid_to": "2000-01-02T00:00:00Z"}
            if change == "expire"
            else {}
        )
        return await api_client.post(
            _SCOPE, headers=headers, json={**payload, **window}
        )

    async def ai() -> Response:
        return await _request_ai(
            api_client,
            inspector,
            ai_id,
            {"lighting_point_id": str(point_id)},
            fault=fault,
        )

    async def move_point() -> None:
        assert outside is not None
        moved = await api_client.patch(
            f"/api/v1/lighting-points/{point_id}",
            headers=admin,
            json={"region_id": outside},
        )
        assert moved.status_code == 200, moved.text
        assert moved.json()["region_id"] == outside

    lock_name = f"tomori:scope:{account_id}:{region}:INSPECT"
    if ai_first:
        result, changed = await _race(
            async_engine,
            monkeypatch,
            lock_name,
            ai,
            scope_change,
            ("shared", "exclusive"),
        )
    else:
        changed, result = await _race(
            async_engine,
            monkeypatch,
            lock_name,
            scope_change,
            ai,
            ("exclusive", "shared"),
            while_waiting=move_point if moves else None,
        )
    assert result.status_code == expected_status, result.text
    assert changed.status_code == (200 if change == "delete" else 201), changed.text
    changed_id = changed.json()["id"]
    expected_grants = {initial_id: False}
    action = "SCOPE_AUTHORIZATION_REVOKED"
    if change == "delete":
        assert changed_id == initial_id
    else:
        assert changed_id != initial_id
        expected_grants[changed_id] = True
        action = "SCOPE_AUTHORIZATION_GRANTED"
    scope_audit = await _audit(async_engine, change_id, action)
    assert scope_audit.resource_id == changed_id
    assert scope_audit.response_status == changed.status_code
    await _assert_grants(async_engine, account_id, region, expected_grants)

    async with AsyncSession(async_engine) as observer:
        tickets = (
            await observer.scalars(
                select(FaultTicket).where(FaultTicket.lighting_point_id == point_id)
            )
        ).all()
        evidences = (
            await observer.scalars(
                select(FaultEvidence).where(
                    FaultEvidence.uploaded_by_account_id == account_id,
                    FaultEvidence.id.not_in(initial_evidence_ids),
                )
            )
        ).all()
    if expected_status in {200, 201}:
        body = result.json()
        audit = await _audit(async_engine, ai_id, "AI_CANDIDATE_GENERATED")
        assert audit.response_status == expected_status
        assert audit.actor_account_id == account_id
        assert len(evidences) == len(body["evidences"]) == 1
        assert evidences[0].id == body["evidences"][0]["id"]
        if expected_status == 201:
            assert len(tickets) == 1
            assert tickets[0].id == evidences[0].ticket_id == body["ticket"]["id"]
            assert tickets[0].region_id == region
            assert tickets[0].status == "AI_CANDIDATE_PENDING"
        else:
            assert body["ticket"] is None
            assert evidences[0].ticket_id is None
            assert not tickets
    else:
        error_code = "VALIDATION_ERROR" if moves else "FORBIDDEN_REGION_SCOPE"
        assert result.json()["error"]["code"] == error_code
        if not moves:
            denial = await _audit(async_engine, ai_id, "FORBIDDEN_ACCESS_DENIED")
            assert denial.error_code == error_code
            assert denial.response_status == 403
        assert not tickets
        assert not evidences
        assert await asyncio.to_thread(saved_files) == initial_files
