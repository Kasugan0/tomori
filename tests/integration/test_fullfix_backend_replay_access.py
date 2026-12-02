"""Real API and PostgreSQL regressions for authorization of idempotent replays."""

from typing import cast

from httpx import AsyncClient, Response
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from integration.conftest import (
    auth_headers_for,
    login_user,
    make_night_normal_lit_png,
    new_idem_key,
)
from tomori.models.audit_log import AuditLog
from tomori.models.fault_evidence import FaultEvidence
from tomori.models.fault_ticket import FaultTicket


async def _point(client: AsyncClient, admin: dict[str, str]) -> int:
    response = await client.get("/api/v1/lighting-points", headers=admin)
    assert response.status_code == 200, response.text
    return cast(
        int,
        next(
            item["id"] for item in response.json()["items"] if item["point_code"] == "SL-ZZ-JS-0001"
        ),
    )


async def _revoke_scopes(client: AsyncClient, admin: dict[str, str], account_id: int) -> None:
    response = await client.get("/api/v1/scope-authorizations?is_active=true", headers=admin)
    assert response.status_code == 200, response.text
    scopes = [item for item in response.json()["items"] if item["account_id"] == account_id]
    assert scopes
    for scope in scopes:
        revoked = await client.delete(f"/api/v1/scope-authorizations/{scope['id']}", headers=admin)
        assert revoked.status_code == 200, revoked.text
        assert revoked.json()["is_active"] is False


async def _counts(engine: AsyncEngine, key: str) -> tuple[int, int, int]:
    async with AsyncSession(engine) as session:
        tickets = await session.scalar(select(func.count()).select_from(FaultTicket))
        evidences = await session.scalar(select(func.count()).select_from(FaultEvidence))
        audits = await session.scalar(
            select(func.count()).select_from(AuditLog).where(AuditLog.idempotency_key == key)
        )
    return int(tickets or 0), int(evidences or 0), int(audits or 0)


async def test_manual_ticket_replay_checks_current_scope(
    api_client: AsyncClient,
    async_engine: AsyncEngine,
) -> None:
    admin = await auth_headers_for(api_client, "admin")
    login = await login_user(api_client, "inspector1")
    inspector = {"Authorization": f"Bearer {login['access_token']}"}
    payload = {
        "lighting_point_id": await _point(api_client, admin),
        "fault_type": "LAMP_OUT",
        "title": "replay scope regression",
        "safety_flag": False,
    }
    key = new_idem_key("replay-scope")
    headers = {**inspector, "Idempotency-Key": key}
    first = await api_client.post("/api/v1/tickets", json=payload, headers=headers)
    assert first.status_code == 201, first.text
    before = await _counts(async_engine, key)
    replay = await api_client.post("/api/v1/tickets", json=payload, headers=headers)
    assert replay.status_code == 201, replay.text
    assert replay.headers.get("x-idempotent-replay") == "true"
    assert replay.json() == first.json()
    assert await _counts(async_engine, key) == before

    await _revoke_scopes(api_client, admin, login["account"]["id"])
    ticket_id = first.json()["id"]
    ordinary_get = await api_client.get(f"/api/v1/tickets/{ticket_id}", headers=inspector)
    denied = await api_client.post("/api/v1/tickets", json=payload, headers=headers)
    assert ordinary_get.status_code == 403, ordinary_get.text
    assert denied.status_code == ordinary_get.status_code, denied.text
    assert denied.headers.get("x-idempotent-replay") is None
    assert await _counts(async_engine, key) == before


async def test_historical_technician_replay_matches_ticket_get(
    api_client: AsyncClient,
    async_engine: AsyncEngine,
) -> None:
    admin = await auth_headers_for(api_client, "admin")
    inspector = await auth_headers_for(api_client, "inspector1")
    login = await login_user(api_client, "tech1")
    tech = {"Authorization": f"Bearer {login['access_token']}"}
    created = await api_client.post(
        "/api/v1/tickets",
        json={
            "lighting_point_id": await _point(api_client, admin),
            "fault_type": "LAMP_OUT",
            "title": "historical technician",
            "safety_flag": False,
        },
        headers={**inspector, "Idempotency-Key": new_idem_key("historical-ticket")},
    )
    assert created.status_code == 201, created.text
    ticket_id = created.json()["id"]
    candidates = await api_client.get(
        f"/api/v1/tickets/{ticket_id}/dispatch-candidates", headers=admin
    )
    assert candidates.status_code == 200, candidates.text
    candidate = next(c for c in candidates.json()["candidates"] if c["username"] == "tech1")
    dispatched = await api_client.post(
        f"/api/v1/tickets/{ticket_id}/dispatch",
        json={
            "technician_account_id": candidate["account_id"],
            "scope_authorization_id": candidate["scope_authorization_id"],
        },
        headers={**admin, "Idempotency-Key": new_idem_key("historical-dispatch")},
    )
    assert dispatched.status_code == 201, dispatched.text
    key = new_idem_key("historical-reject")
    path = f"/api/v1/dispatches/{dispatched.json()['id']}/reject"
    payload = {"reject_reason": "设备不足"}
    headers = {**tech, "Idempotency-Key": key}
    first = await api_client.post(path, json=payload, headers=headers)
    assert first.status_code == 200, first.text
    await _revoke_scopes(api_client, admin, login["account"]["id"])
    ordinary_get = await api_client.get(f"/api/v1/tickets/{ticket_id}", headers=tech)
    assert ordinary_get.status_code == 200, ordinary_get.text
    before = await _counts(async_engine, key)
    replay = await api_client.post(path, json=payload, headers=headers)
    assert replay.status_code == ordinary_get.status_code, replay.text
    assert replay.headers.get("x-idempotent-replay") == "true"
    assert replay.json() == first.json()
    assert await _counts(async_engine, key) == before


async def _zero_candidate(client: AsyncClient, headers: dict[str, str], point_id: int) -> Response:
    return await client.post(
        "/api/v1/tickets/ai-candidates",
        data={"lighting_point_id": str(point_id), "scene_lighting_hint": "night"},
        files={"files": ("normal.png", make_night_normal_lit_png(), "image/png")},
        headers=headers,
    )


async def test_orphan_replay_then_bound_evidence_obeys_ticket_access(
    api_client: AsyncClient,
    async_engine: AsyncEngine,
) -> None:
    admin = await auth_headers_for(api_client, "admin")
    login = await login_user(api_client, "inspector1")
    inspector = {"Authorization": f"Bearer {login['access_token']}"}
    point_id = await _point(api_client, admin)
    key = new_idem_key("orphan-replay")
    headers = {**inspector, "Idempotency-Key": key}
    first = await _zero_candidate(api_client, headers, point_id)
    assert first.status_code == 200, first.text
    assert first.json()["ticket"] is None
    assert len(first.json()["evidences"]) == 1
    evidence = first.json()["evidences"][0]
    assert evidence["ticket_id"] is None
    await _revoke_scopes(api_client, admin, login["account"]["id"])
    orphan_get = await api_client.get(f"/api/v1/evidence/{evidence['id']}/raw", headers=inspector)
    before_orphan = await _counts(async_engine, key)
    orphan_replay = await _zero_candidate(api_client, headers, point_id)
    assert orphan_get.status_code == 200, orphan_get.text
    assert orphan_replay.status_code == 200, orphan_replay.text
    assert orphan_replay.headers.get("x-idempotent-replay") == "true"
    assert orphan_replay.json() == first.json()
    assert await _counts(async_engine, key) == before_orphan
    bound = await api_client.post(
        "/api/v1/tickets",
        json={
            "lighting_point_id": point_id,
            "fault_type": "LAMP_OUT",
            "title": "bind orphan",
            "evidence_ids": [evidence["id"]],
        },
        headers={**admin, "Idempotency-Key": new_idem_key("bind-orphan")},
    )
    assert bound.status_code == 201, bound.text
    async with AsyncSession(async_engine) as session:
        row = await session.get(FaultEvidence, evidence["id"])
        assert row is not None and row.ticket_id == bound.json()["id"]
    get_evidence = await api_client.get(f"/api/v1/evidence/{evidence['id']}/raw", headers=inspector)
    before = await _counts(async_engine, key)
    denied = await _zero_candidate(api_client, headers, point_id)
    assert get_evidence.status_code == 403, get_evidence.text
    assert denied.status_code == get_evidence.status_code, denied.text
    assert denied.headers.get("x-idempotent-replay") is None
    assert await _counts(async_engine, key) == before


async def test_missing_replay_evidence_does_not_rerun_handler(
    api_client: AsyncClient,
    async_engine: AsyncEngine,
) -> None:
    admin = await auth_headers_for(api_client, "admin")
    inspector = await auth_headers_for(api_client, "inspector1")
    point_id = await _point(api_client, admin)
    key = new_idem_key("missing-evidence")
    headers = {**inspector, "Idempotency-Key": key}
    first = await _zero_candidate(api_client, headers, point_id)
    assert first.status_code == 200, first.text
    assert first.json()["ticket"] is None
    evidence = first.json()["evidences"]
    assert len(evidence) == 1 and evidence[0]["ticket_id"] is None
    async with AsyncSession(async_engine) as session, session.begin():
        await session.execute(delete(FaultEvidence).where(FaultEvidence.id == evidence[0]["id"]))
    before = await _counts(async_engine, key)
    replay = await _zero_candidate(api_client, headers, point_id)
    assert replay.status_code == 404, replay.text
    assert replay.headers.get("x-idempotent-replay") is None
    assert await _counts(async_engine, key) == before
