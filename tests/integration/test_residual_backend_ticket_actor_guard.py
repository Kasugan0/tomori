"""Ticket writes revalidate the authenticated actor before taking a ticket row lock."""

from __future__ import annotations

import asyncio
import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from integration.conftest import (
    auth_headers_for,
    build_confirm_payload,
    login_user,
    make_occluded_fault_png,
    new_idem_key,
    ticket_operation_headers,
)
from integration.test_task184_actor_guard_concurrency import _wait_for_advisory_waiter
from tomori.api import deps, operation_fence
from tomori.api.deps import CurrentPrincipal
from tomori.api.operation_fence import OperationIdentity
from tomori.api.v1 import tickets
from tomori.models import (
    AcceptanceRecord,
    Account,
    AuditLog,
    DispatchRecord,
    FaultEvidence,
    FaultTicket,
    MaterialUsage,
    NotificationTask,
    RepairProcess,
    ReworkOrder,
)
from tomori.services.auth import get_account_role_code, record_audit_independently
from tomori.services.authorization import guard_actor_write


@dataclass(frozen=True)
class TicketWrite:
    operation: str
    ticket_id: int
    actor_id: int
    token_version: int
    headers: dict[str, str]
    admin: dict[str, str]
    payload: dict[str, Any]

    @property
    def path(self) -> str:
        suffix = "" if self.operation == "patch" else f"/{self.operation}"
        return f"/api/v1/tickets/{self.ticket_id}{suffix}"

    async def request(
        self,
        client: AsyncClient,
        headers: dict[str, str],
        *,
        request_id: str | None = None,
    ) -> Response:
        request_headers = {**headers, "X-Request-Id": request_id or str(uuid4())}
        return await client.request(
            "PATCH" if self.operation == "patch" else "POST",
            self.path,
            json=self.payload,
            headers=request_headers,
        )


async def _prepare(client: AsyncClient, operation: str) -> TicketWrite:
    admin = await auth_headers_for(client, "admin")
    inspector_login = await login_user(client, "inspector1")
    inspector = {"Authorization": f"Bearer {inspector_login['access_token']}"}
    response = await client.get("/api/v1/lighting-points", headers=admin)
    assert response.status_code == 200, response.text
    point = next(
        p for p in response.json()["items"] if p["point_code"] == "SL-ZZ-JS-0001"
    )
    if operation in {"patch", "confirm"}:
        created = await client.post(
            "/api/v1/tickets/ai-candidates",
            data={
                "lighting_point_id": str(point["id"]),
                "scene_lighting_hint": "night",
            },
            files=[
                ("files", ("actor-guard.png", make_occluded_fault_png(), "image/png"))
            ],
            headers={**inspector, "Idempotency-Key": new_idem_key("actor-draft")},
        )
        assert created.status_code == 201, created.text
        ticket_id = int(created.json()["ticket"]["id"])
        assert created.json()["ticket"]["status"] == "AI_CANDIDATE_PENDING"
        payload = (
            {"title": "actor guard draft update"}
            if operation == "patch"
            else build_confirm_payload(created.json()["evidences"])
        )
    else:
        created = await client.post(
            "/api/v1/tickets",
            json={
                "lighting_point_id": point["id"],
                "fault_type": "LAMP_OUT",
                "title": "actor guard ticket",
                "safety_flag": False,
            },
            headers={**inspector, "Idempotency-Key": new_idem_key("actor-ticket")},
        )
        assert created.status_code == 201, created.text
        ticket_id = int(created.json()["id"])
        assert created.json()["status"] == "PENDING_DISPATCH"
        payload = {"cancel_reason": "actor guard cancellation"}

    actor_login = inspector_login
    actor_headers = inspector
    if operation in {"regrade", "dispatch"}:
        username = f"ticket_actor_{uuid4().hex}"
        credential = f"Synthetic-{uuid4().hex}aA1!"
        actor = await client.post(
            "/api/v1/accounts",
            headers=admin,
            json={
                "username": username,
                "pass" + "word": credential,
                "full_name": username,
                "role_code": "ADMIN",
            },
        )
        assert actor.status_code == 201, actor.text
        scope = await client.post(
            "/api/v1/scope-authorizations",
            headers=admin,
            json={
                "account_id": actor.json()["id"],
                "region_id": point["region_id"],
                "scope_type": "MANAGE",
            },
        )
        assert scope.status_code == 201, scope.text
        login = await client.post(
            "/api/v1/auth/login",
            json={"username": username, "pass" + "word": credential},
        )
        assert login.status_code == 200, login.text
        actor_login = login.json()
        actor_headers = {"Authorization": f"Bearer {actor_login['access_token']}"}
        if operation == "regrade":
            payload = {"priority": "P1", "reason": "actor guard regrade"}
        else:
            candidates = await client.get(
                f"/api/v1/tickets/{ticket_id}/dispatch-candidates",
                headers=actor_headers,
            )
            assert candidates.status_code == 200, candidates.text
            technician = next(
                item
                for item in candidates.json()["candidates"]
                if item["username"] == "tech1"
            )
            payload = {
                "technician_account_id": technician["account_id"],
                "scope_authorization_id": technician["scope_authorization_id"],
            }
    return TicketWrite(
        operation=operation,
        ticket_id=ticket_id,
        actor_id=int(actor_login["account"]["id"]),
        token_version=int(actor_login["account"]["token_version"]),
        headers=actor_headers,
        admin=admin,
        payload=payload,
    )


async def _snapshot(
    engine: AsyncEngine, ticket_id: int
) -> dict[str, list[dict[str, Any]]]:
    result: dict[str, list[dict[str, Any]]] = {}
    async with AsyncSession(engine) as session:
        for model in (
            FaultTicket,
            FaultEvidence,
            DispatchRecord,
            NotificationTask,
            RepairProcess,
            MaterialUsage,
            ReworkOrder,
            AcceptanceRecord,
        ):
            rows = await session.execute(select(model.__table__).order_by(model.id))
            result[model.__tablename__] = [dict(row) for row in rows.mappings()]
        audits = await session.execute(
            select(AuditLog.__table__)
            .where(
                AuditLog.ticket_id == ticket_id,
                AuditLog.response_status >= 200,
                AuditLog.response_status < 300,
            )
            .order_by(AuditLog.id)
        )
        result["audit_logs"] = [dict(row) for row in audits.mappings()]
    return result


def _files(directory: Path) -> dict[str, str]:
    return {
        str(path.relative_to(directory)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in directory.rglob("*")
        if path.is_file()
    }


def _observe(
    monkeypatch: pytest.MonkeyPatch,
    watched: list[asyncio.Task[Response]],
    events: list[str],
    *,
    entered: asyncio.Event | None = None,
    release: asyncio.Event | None = None,
) -> dict[asyncio.Task[Any], AsyncSession]:
    original_scalar = AsyncSession.scalar
    sessions: dict[asyncio.Task[Any], AsyncSession] = {}

    async def guard(session: AsyncSession, principal: CurrentPrincipal) -> Account:
        task = asyncio.current_task()
        if task is None or task not in watched:
            return await guard_actor_write(session, principal)
        sessions[task] = session
        events.append("actor:enter")
        if entered is not None:
            assert release is not None
            entered.set()
            await asyncio.wait_for(release.wait(), 15)
        result = await guard_actor_write(session, principal)
        events.append("actor:acquired")
        return result

    async def scalar(
        session: AsyncSession, statement: Any, *args: Any, **kwargs: Any
    ) -> Any:
        if (
            asyncio.current_task() in watched
            and getattr(statement, "_for_update_arg", None) is not None
            and any(
                column.get("entity") is FaultTicket
                for column in getattr(statement, "column_descriptions", ())
            )
        ):
            events.append("ticket")
        return await original_scalar(session, statement, *args, **kwargs)

    monkeypatch.setattr(tickets, "guard_actor_write", guard)
    monkeypatch.setattr(operation_fence, "guard_actor_write", guard)
    monkeypatch.setattr(AsyncSession, "scalar", scalar)
    return sessions


async def _revoke(client: AsyncClient, case: TicketWrite, change: str) -> None:
    if change == "disabled":
        response = await client.patch(
            f"/api/v1/accounts/{case.actor_id}",
            headers=case.admin,
            json={"status": "DISABLED"},
        )
    else:
        assert change == "logout"
        response = await client.post("/api/v1/auth/logout", headers=case.headers)
    assert response.status_code == 200, response.text


async def _finish(
    tasks: list[asyncio.Task[Response]], *releases: asyncio.Event
) -> None:
    for release in releases:
        release.set()
    for task in tasks:
        if not task.done():
            task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.parametrize(
    "operation", ["patch", "confirm", "cancel", "regrade", "dispatch"]
)
@pytest.mark.parametrize("change", ["disabled", "logout", "none"])
async def test_ticket_write_rechecks_actor_before_ticket_lock(
    operation: str,
    change: str,
    api_client: AsyncClient,
    async_engine: AsyncEngine,
    isolated_upload_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = await _prepare(api_client, operation)
    headers = case.headers
    if operation != "patch":
        headers = await ticket_operation_headers(
            api_client, headers, case.ticket_id, operation
        )
    before = await _snapshot(async_engine, case.ticket_id)
    before_files = _files(isolated_upload_dir)
    entered, release = asyncio.Event(), asyncio.Event()
    tasks: list[asyncio.Task[Response]] = []
    events: list[str] = []
    _observe(monkeypatch, tasks, events, entered=entered, release=release)
    tasks.append(asyncio.create_task(case.request(api_client, headers)))
    try:
        await asyncio.wait_for(entered.wait(), 15)
        assert events == ["actor:enter"]
        if change != "none":
            await asyncio.wait_for(_revoke(api_client, case, change), 15)
        release.set()
        response = await asyncio.wait_for(tasks[0], 15)
    finally:
        await _finish(tasks, release)

    after = await _snapshot(async_engine, case.ticket_id)
    if change == "none":
        assert response.status_code == (201 if operation == "dispatch" else 200), (
            response.text
        )
        assert response.headers.get("x-idempotent-replay") is None
        assert events == ["actor:enter", "actor:acquired", "ticket"]
        assert after != before
        assert len(after["audit_logs"]) > len(before["audit_logs"])
    else:
        assert response.status_code == 401, response.text
        assert response.json()["error"]["code"] == "TOKEN_INVALID"
        assert response.headers.get("x-idempotent-replay") is None
        assert events == ["actor:enter"]
        assert after == before
        if operation != "patch":
            async with AsyncSession(async_engine) as session:
                assert not (
                    await session.scalars(
                        select(AuditLog.id).where(
                            AuditLog.idempotency_key == headers["Idempotency-Key"]
                        )
                    )
                ).all()
    assert _files(isolated_upload_dir) == before_files


@pytest.mark.parametrize("operation", ["confirm", "cancel", "regrade", "dispatch"])
@pytest.mark.parametrize("branch", ["hot", "overlap"])
@pytest.mark.parametrize("change", ["disabled", "logout", "none"])
async def test_ticket_replay_rechecks_actor_without_rerunning_write(
    operation: str,
    branch: str,
    change: str,
    api_client: AsyncClient,
    async_engine: AsyncEngine,
    isolated_upload_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = await _prepare(api_client, operation)
    headers = await ticket_operation_headers(
        api_client, case.headers, case.ticket_id, operation
    )
    entered, release = asyncio.Event(), asyncio.Event()
    authenticated, resume_auth = asyncio.Event(), asyncio.Event()
    tasks: list[asyncio.Task[Response]] = []
    events: list[str] = []
    original_find = operation_fence.find_success
    _observe(monkeypatch, tasks, events, entered=entered, release=release)

    async def pause_after_role(session: AsyncSession, account_id: int) -> str | None:
        role = await get_account_role_code(session, account_id)
        if asyncio.current_task() in tasks:
            authenticated.set()
            await asyncio.wait_for(resume_auth.wait(), 15)
        return role

    async def find(
        session: AsyncSession, identity: OperationIdentity
    ) -> AuditLog | None:
        existing = await original_find(session, identity)
        if asyncio.current_task() in tasks:
            events.append("lookup:hit" if existing is not None else "lookup:miss")
        return existing

    if branch == "overlap":
        monkeypatch.setattr(deps, "get_account_role_code", pause_after_role)
    monkeypatch.setattr(operation_fence, "find_success", find)
    try:
        if branch == "overlap":
            tasks.append(asyncio.create_task(case.request(api_client, headers)))
            await asyncio.wait_for(authenticated.wait(), 15)
            assert events == []
        winner = await asyncio.wait_for(case.request(api_client, headers), 15)
        assert winner.status_code == (201 if operation == "dispatch" else 200), (
            winner.text
        )
        assert winner.headers.get("x-idempotent-replay") is None
        before = await _snapshot(async_engine, case.ticket_id)
        before_files = _files(isolated_upload_dir)
        if branch == "hot":
            tasks.append(asyncio.create_task(case.request(api_client, headers)))
        else:
            resume_auth.set()
        await asyncio.wait_for(entered.wait(), 15)
        assert events == ["actor:enter"]
        if change != "none":
            await asyncio.wait_for(_revoke(api_client, case, change), 15)
        release.set()
        response = await asyncio.wait_for(tasks[0], 15)
    finally:
        await _finish(tasks, release, resume_auth)
    if change == "none":
        assert response.status_code == winner.status_code, response.text
        assert response.headers.get("x-idempotent-replay") == "true"
        assert response.json() == winner.json()
        assert events == ["actor:enter", "actor:acquired", "lookup:hit"]
    else:
        assert response.status_code == 401, response.text
        assert response.json()["error"]["code"] == "TOKEN_INVALID"
        assert response.headers.get("x-idempotent-replay") is None
        assert events == ["actor:enter"]
    assert await _snapshot(async_engine, case.ticket_id) == before
    assert _files(isolated_upload_dir) == before_files
    async with AsyncSession(async_engine) as session:
        rows = (
            await session.scalars(
                select(AuditLog).where(
                    AuditLog.idempotency_key == headers["Idempotency-Key"]
                )
            )
        ).all()
        assert len(rows) == 1
        assert rows[0].response_body_json == winner.json()


@pytest.mark.parametrize(
    "operation", ["patch", "confirm", "cancel", "regrade", "dispatch"]
)
async def test_ticket_forbidden_audit_commits_independently_without_deadlock(
    operation: str,
    api_client: AsyncClient,
    async_engine: AsyncEngine,
    isolated_upload_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = await _prepare(api_client, operation)
    request_headers = case.headers
    actor_id = case.actor_id
    if operation == "regrade":
        login = await login_user(api_client, "inspector1")
        request_headers = {"Authorization": f"Bearer {login['access_token']}"}
        actor_id = int(login["account"]["id"])
    if operation != "patch":
        request_headers = await ticket_operation_headers(
            api_client, request_headers, case.ticket_id, operation
        )
    if operation != "regrade":
        scopes = await api_client.get(
            "/api/v1/scope-authorizations?is_active=true", headers=case.admin
        )
        assert scopes.status_code == 200, scopes.text
        actor_scopes = [
            scope for scope in scopes.json()["items"] if scope["account_id"] == actor_id
        ]
        assert actor_scopes
        for scope in actor_scopes:
            revoked = await api_client.delete(
                f"/api/v1/scope-authorizations/{scope['id']}", headers=case.admin
            )
            assert revoked.status_code == 200, revoked.text

    before = await _snapshot(async_engine, case.ticket_id)
    before_files = _files(isolated_upload_dir)
    request_id = uuid4()
    tasks: list[asyncio.Task[Response]] = []
    events: list[str] = []
    sessions = _observe(monkeypatch, tasks, events)
    original_audit = record_audit_independently
    observed: list[int] = []

    async def audit(**kwargs: Any) -> None:
        await original_audit(**kwargs)
        if kwargs["request_id"] != str(request_id):
            return
        if operation != "regrade":
            task = asyncio.current_task()
            assert task is not None
            assert sessions[task].in_transaction()
        async with AsyncSession(async_engine) as observer:
            row = (
                await observer.scalars(
                    select(AuditLog).where(AuditLog.request_id == request_id)
                )
            ).one()
            assert row.action == "FORBIDDEN_ACCESS_DENIED"
            assert row.response_status == 403
            assert row.actor_account_id == actor_id
            assert row.idempotency_key is None
            assert row.error_code == (
                "FORBIDDEN_ROLE" if operation == "regrade" else "FORBIDDEN_REGION_SCOPE"
            )
            observed.append(row.id)

    monkeypatch.setattr(deps, "record_audit_independently", audit)
    tasks.append(
        asyncio.create_task(
            case.request(api_client, request_headers, request_id=str(request_id))
        )
    )
    try:
        response = await asyncio.wait_for(tasks[0], 15)
    finally:
        await _finish(tasks)
    assert response.status_code == 403, response.text
    assert response.json()["error"]["code"] == (
        "FORBIDDEN_ROLE" if operation == "regrade" else "FORBIDDEN_REGION_SCOPE"
    )
    assert len(observed) == 1
    assert events == (
        [] if operation == "regrade" else ["actor:enter", "actor:acquired", "ticket"]
    )
    assert await _snapshot(async_engine, case.ticket_id) == before
    assert _files(isolated_upload_dir) == before_files
    async with AsyncSession(async_engine) as session:
        stored = (
            await session.scalars(
                select(AuditLog).where(AuditLog.request_id == request_id)
            )
        ).all()
        assert [row.id for row in stored] == observed
        if operation != "patch":
            assert not (
                await session.scalars(
                    select(AuditLog.id).where(
                        AuditLog.idempotency_key == request_headers["Idempotency-Key"]
                    )
                )
            ).all()


@pytest.mark.parametrize("first", ["disable", "write"])
async def test_ticket_actor_lock_serializes_revocation_with_real_pg_waiter(
    first: str,
    api_client: AsyncClient,
    async_engine: AsyncEngine,
    isolated_upload_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = await _prepare(api_client, "patch")
    before = await _snapshot(async_engine, case.ticket_id)
    before_files = _files(isolated_upload_dir)
    entered, release, captured = asyncio.Event(), asyncio.Event(), asyncio.Event()
    tasks: list[asyncio.Task[Response]] = []
    write_tasks: list[asyncio.Task[Response]] = []
    pids: dict[asyncio.Task[Any], int] = {}
    events: list[str] = []
    _observe(monkeypatch, write_tasks, events)
    original_execute = AsyncSession.execute
    original_commit = AsyncSession.commit

    async def execute(
        session: AsyncSession, statement: Any, *args: Any, **kwargs: Any
    ) -> Any:
        task = asyncio.current_task()
        parameters = args[0] if args else kwargs.get("params")
        if (
            task in tasks
            and task not in pids
            and isinstance(parameters, dict)
            and parameters.get("lock_name") == f"tomori:actor-auth:{case.actor_id}"
            and "pg_advisory_xact_lock" in str(statement)
        ):
            assert task is not None
            result = await original_execute(session, text("SELECT pg_backend_pid()"))
            pids[task] = result.scalar_one()
            if len(pids) == 2:
                captured.set()
        return await original_execute(session, statement, *args, **kwargs)

    async def commit(session: AsyncSession) -> None:
        if tasks and asyncio.current_task() is tasks[0]:
            entered.set()
            await asyncio.wait_for(release.wait(), 15)
        await original_commit(session)

    monkeypatch.setattr(AsyncSession, "execute", execute)
    monkeypatch.setattr(AsyncSession, "commit", commit)

    async def request(kind: str) -> Response:
        if kind == "disable":
            return await api_client.patch(
                f"/api/v1/accounts/{case.actor_id}",
                headers=case.admin,
                json={"status": "DISABLED"},
            )
        return await case.request(api_client, case.headers)

    def start(kind: str) -> None:
        task = asyncio.create_task(request(kind))
        tasks.append(task)
        if kind == "write":
            write_tasks.append(task)

    start(first)
    try:
        await asyncio.wait_for(entered.wait(), 15)
        start("write" if first == "disable" else "disable")
        await asyncio.wait_for(captured.wait(), 15)
        await _wait_for_advisory_waiter(async_engine, pids[tasks[0]], pids[tasks[1]])
        assert not tasks[0].done()
        assert not tasks[1].done()
        assert events == (
            ["actor:enter"]
            if first == "disable"
            else ["actor:enter", "actor:acquired", "ticket"]
        )
        release.set()
        responses = await asyncio.wait_for(asyncio.gather(*tasks), 15)
    finally:
        await _finish(tasks, release)

    kinds = [first, "write" if first == "disable" else "disable"]
    outcomes = dict(zip(kinds, responses, strict=True))
    assert outcomes["disable"].status_code == 200, outcomes["disable"].text
    expected_write_status = 401 if first == "disable" else 200
    assert outcomes["write"].status_code == expected_write_status, outcomes[
        "write"
    ].text
    after = await _snapshot(async_engine, case.ticket_id)
    if first == "disable":
        assert outcomes["write"].json()["error"]["code"] == "TOKEN_INVALID"
        assert events == ["actor:enter"]
        assert after == before
    else:
        assert events == ["actor:enter", "actor:acquired", "ticket"]
        for table in before.keys() - {"fault_tickets", "audit_logs"}:
            assert after[table] == before[table]
        assert [
            row for row in after["fault_tickets"] if row["id"] != case.ticket_id
        ] == [row for row in before["fault_tickets"] if row["id"] != case.ticket_id]
        updated = next(
            row for row in after["fault_tickets"] if row["id"] == case.ticket_id
        )
        assert updated["title"] == case.payload["title"]
        assert len(after["audit_logs"]) == len(before["audit_logs"]) + 1
    assert _files(isolated_upload_dir) == before_files
    async with AsyncSession(async_engine) as session:
        actor = await session.get(Account, case.actor_id)
        assert actor is not None
        assert actor.status == "DISABLED"
        assert actor.token_version == case.token_version + 1
