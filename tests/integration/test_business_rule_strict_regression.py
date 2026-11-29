"""Prevent publishing or activating rules that runtime consumers cannot read."""

from __future__ import annotations

import copy

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncEngine

from tests.integration.conftest import auth_headers_for
from tomori.models.audit_log import AuditLog
from tomori.models.business_rule import BusinessRule
from tomori.services.grading import DEFAULT_BUSINESS_RULES


@pytest.mark.parametrize("value", ["72", True, 1.5, 0])
async def test_invalid_rule_publish_leaves_active_version_and_audit_unchanged(
    api_client: AsyncClient, async_engine: AsyncEngine, value: object
) -> None:
    headers = await auth_headers_for(api_client, "admin")
    before = (await api_client.get("/api/v1/business-rules", headers=headers)).json()["items"]
    async with async_engine.connect() as conn:
        count = await conn.scalar(
            select(func.count())
            .select_from(AuditLog)
            .where(AuditLog.action == "BUSINESS_RULE_CREATED")
        )
    response = await api_client.post(
        "/api/v1/business-rules",
        headers=headers,
        json={"rule_code": "ai_candidate_ttl_hours", "rule_value": {"ttl_hours": value}},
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
    assert response.json()["rule_value"]["rules"][0]["rule_id"] == original["rules"][0]["rule_id"]
    rows = (await api_client.get("/api/v1/business-rules", headers=headers)).json()["items"]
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
    rows = (await api_client.get("/api/v1/business-rules", headers=headers)).json()["items"]
    old = next(
        row for row in rows if row["rule_code"] == "ai_candidate_ttl_hours" and row["version"] == 1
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
    rows = (await api_client.get("/api/v1/business-rules", headers=headers)).json()["items"]
    current = next(
        row for row in rows if row["rule_code"] == "ai_candidate_ttl_hours" and row["is_active"]
    )
    assert current["version"] == 2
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
