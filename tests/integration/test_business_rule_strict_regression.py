"""Prevent publishing or activating rules that runtime consumers cannot read."""

from __future__ import annotations

import copy
from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from integration.conftest import auth_headers_for
from integration.test_business_transitions import _mk_ai_draft
from tomori.models.audit_log import AuditLog
from tomori.models.business_rule import BusinessRule
from tomori.models.fault_ticket import FaultTicket
from tomori.services.grading import DEFAULT_BUSINESS_RULES
from tomori.services.sla import get_ticket_deadlines
from tomori.workers.sla_scanner import expire_stale_ai_candidates_once


@pytest.mark.parametrize("value", ["72", True, 1.5, 0])
async def test_invalid_rule_publish_leaves_active_version_and_audit_unchanged(
    api_client: AsyncClient, async_engine: AsyncEngine, value: object
) -> None:
    headers = await auth_headers_for(api_client, "admin")
    before = (await api_client.get("/api/v1/business-rules", headers=headers)).json()[
        "items"
    ]
    async with async_engine.connect() as conn:
        count = await conn.scalar(
            select(func.count())
            .select_from(AuditLog)
            .where(AuditLog.action == "BUSINESS_RULE_CREATED")
        )
    response = await api_client.post(
        "/api/v1/business-rules",
        headers=headers,
        json={
            "rule_code": "ai_candidate_ttl_hours",
            "rule_value": {"ttl_hours": value},
        },
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "INVALID_RULE_PAYLOAD"
    assert response.json()["error"]["details"]["errors"]
    assert (await api_client.get("/api/v1/business-rules", headers=headers)).json()[
        "items"
    ] == before
    async with async_engine.connect() as conn:
        assert (
            await conn.scalar(
                select(func.count())
                .select_from(AuditLog)
                .where(AuditLog.action == "BUSINESS_RULE_CREATED")
            )
            == count
        )


async def test_publish_strict_grading_ids_and_normalizes_valid_value(
    api_client: AsyncClient,
) -> None:
    headers = await auth_headers_for(api_client, "admin")
    original = copy.deepcopy(DEFAULT_BUSINESS_RULES["grading_rules"])
    for invalid_id in (" ", ""):
        value = copy.deepcopy(original)
        value["rules"][0]["rule_id"] = invalid_id
        response = await api_client.post(
            "/api/v1/business-rules",
            headers=headers,
            json={"rule_code": "grading_rules", "rule_value": value},
        )
        assert response.status_code == 422
        assert response.json()["error"]["code"] == "INVALID_RULE_PAYLOAD"
    value = copy.deepcopy(original)
    value["rules"][1]["rule_id"] = f" {value['rules'][0]['rule_id']} "
    response = await api_client.post(
        "/api/v1/business-rules",
        headers=headers,
        json={"rule_code": "grading_rules", "rule_value": value},
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "INVALID_RULE_PAYLOAD"
    value = copy.deepcopy(original)
    value["rules"][0]["rule_id"] = f"  {value['rules'][0]['rule_id']}  "
    response = await api_client.post(
        "/api/v1/business-rules",
        headers=headers,
        json={"rule_code": "grading_rules", "rule_value": value},
    )
    assert response.status_code == 201
    assert (
        response.json()["rule_value"]["rules"][0]["rule_id"]
        == original["rules"][0]["rule_id"]
    )
    rows = (await api_client.get("/api/v1/business-rules", headers=headers)).json()[
        "items"
    ]
    assert (
        next(row for row in rows if row["id"] == response.json()["id"])["rule_value"]
        == response.json()["rule_value"]
    )


async def test_invalid_historical_activation_preserves_current_and_description(
    api_client: AsyncClient, async_engine: AsyncEngine
) -> None:
    headers = await auth_headers_for(api_client, "admin")
    response = await api_client.post(
        "/api/v1/business-rules",
        headers=headers,
        json={"rule_code": "ai_candidate_ttl_hours", "rule_value": {"ttl_hours": 96}},
    )
    assert response.status_code == 201
    active_id = response.json()["id"]
    rows = (await api_client.get("/api/v1/business-rules", headers=headers)).json()[
        "items"
    ]
    old = next(
        row
        for row in rows
        if row["rule_code"] == "ai_candidate_ttl_hours" and row["version"] == 1
    )
    async with async_engine.begin() as conn:
        await conn.execute(
            update(BusinessRule)
            .where(BusinessRule.id == old["id"])
            .values(rule_value={"ttl_hours": "72"})
        )
        audit_count = await conn.scalar(
            select(func.count())
            .select_from(AuditLog)
            .where(AuditLog.action == "BUSINESS_RULE_UPDATED")
        )
    response = await api_client.patch(
        f"/api/v1/business-rules/{old['id']}",
        headers=headers,
        json={"is_active": True, "description": "must not persist"},
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "INVALID_RULE_PAYLOAD"
    rows = (await api_client.get("/api/v1/business-rules", headers=headers)).json()[
        "items"
    ]
    active = [
        row
        for row in rows
        if row["rule_code"] == "ai_candidate_ttl_hours" and row["is_active"]
    ]
    assert [row["id"] for row in active] == [active_id]
    assert active[0]["version"] == 2
    bad = next(row for row in rows if row["id"] == old["id"])
    assert bad["rule_value"] == {"ttl_hours": "72"}
    assert bad["description"] == old["description"]
    async with async_engine.connect() as conn:
        assert (
            await conn.scalar(
                select(func.count())
                .select_from(AuditLog)
                .where(AuditLog.action == "BUSINESS_RULE_UPDATED")
            )
            == audit_count
        )
    now = datetime(2026, 11, 24, 14, 0, 0, tzinfo=UTC)
    ticket_id, _, _ = await _mk_ai_draft(api_client, idem_prefix="ttl96")
    async with AsyncSession(async_engine, expire_on_commit=False) as session:
        async with session.begin():
            await session.execute(
                update(FaultTicket)
                .where(FaultTicket.id == ticket_id)
                .values(created_at=now - timedelta(hours=96))
            )
        assert (
            await expire_stale_ai_candidates_once(
                session, now=now - timedelta(minutes=1)
            )
            == 0
        )
        ticket = await session.scalar(
            select(FaultTicket).where(FaultTicket.id == ticket_id)
        )
        assert ticket is not None and ticket.status == "AI_CANDIDATE_PENDING"
        assert await expire_stale_ai_candidates_once(session, now=now) == 1
        await session.refresh(ticket)
        assert ticket.status == "CANCELLED"
        assert ticket.cancel_reason == "AI candidate expired after 96h TTL"


async def test_sla_policy_rejects_96_hours_and_consumes_valid_response_minutes(
    api_client: AsyncClient, async_engine: AsyncEngine
) -> None:
    headers = await auth_headers_for(api_client, "admin")
    before = (await api_client.get("/api/v1/business-rules", headers=headers)).json()[
        "items"
    ]
    async with async_engine.connect() as conn:
        audit_count = await conn.scalar(
            select(func.count())
            .select_from(AuditLog)
            .where(AuditLog.action == "BUSINESS_RULE_CREATED")
        )
    invalid = await api_client.post(
        "/api/v1/business-rules",
        headers=headers,
        json={
            "rule_code": "sla_policy",
            "rule_value": {"statutory_deadline_hours": 96},
        },
    )
    assert invalid.status_code == 422
    error = invalid.json()["error"]
    assert error["code"] == "INVALID_RULE_PAYLOAD"
    assert error["details"]["rule_code"] == "sla_policy"
    assert any(
        e["loc"] == ["statutory_deadline_hours"] for e in error["details"]["errors"]
    )
    assert (await api_client.get("/api/v1/business-rules", headers=headers)).json()[
        "items"
    ] == before
    async with async_engine.connect() as conn:
        assert (
            await conn.scalar(
                select(func.count())
                .select_from(AuditLog)
                .where(AuditLog.action == "BUSINESS_RULE_CREATED")
            )
            == audit_count
        )

    valid = await api_client.post(
        "/api/v1/business-rules",
        headers=headers,
        json={
            "rule_code": "sla_policy",
            "rule_value": {"statutory_deadline_hours": 48, "response_minutes": 37},
        },
    )
    assert valid.status_code == 201, valid.text
    rows = (await api_client.get("/api/v1/business-rules", headers=headers)).json()[
        "items"
    ]
    active_ids = [
        row["id"]
        for row in rows
        if row["rule_code"] == "sla_policy" and row["is_active"]
    ]
    assert active_ids == [valid.json()["id"]]
    confirmed_at = datetime(2026, 11, 24, 14, 0, 0, tzinfo=UTC)
    async with AsyncSession(async_engine) as session:
        response_deadline, repair_deadline = await get_ticket_deadlines(
            session, confirmed_at=confirmed_at
        )
    assert response_deadline == confirmed_at + timedelta(minutes=37)
    assert repair_deadline == confirmed_at + timedelta(hours=48)
