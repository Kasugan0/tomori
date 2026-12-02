"""Rule publication and activation serialize even with no prior row."""

from __future__ import annotations

from httpx import AsyncClient
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from integration.conftest import auth_headers_for
from integration.test_task147_concurrency import _concurrent_posts_behind_lock
from tomori.models.audit_log import AuditLog
from tomori.models.business_rule import BusinessRule


async def test_first_rule_publications_share_code_lock(
    api_client: AsyncClient, async_engine: AsyncEngine
) -> None:
    headers = await auth_headers_for(api_client, "admin")
    code = "ai_candidate_ttl_hours"
    async with AsyncSession(async_engine) as session, session.begin():
        await session.execute(
            delete(BusinessRule).where(BusinessRule.rule_code == code)
        )
    responses = await _concurrent_posts_behind_lock(
        async_engine,
        f"tomori:business-rule:{code}",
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
    assert {r.json()["version"] for r in responses} == {1, 2}
    async with AsyncSession(async_engine) as session:
        rows = (
            await session.scalars(
                select(BusinessRule).where(BusinessRule.rule_code == code)
            )
        ).all()
        assert len(rows) == 2
        assert [row.version for row in rows if row.is_active] == [2]
        ids = [r.json()["id"] for r in responses]
        audits = (
            await session.scalars(
                select(AuditLog).where(
                    AuditLog.action == "BUSINESS_RULE_CREATED",
                    AuditLog.resource_id.in_(ids),
                )
            )
        ).all()
        assert len(audits) == 2


async def test_rule_publish_and_reactivation_serialize(
    api_client: AsyncClient, async_engine: AsyncEngine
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
        old_id, prior_version = old.id, old.version
    first = await api_client.post(
        "/api/v1/business-rules",
        headers=headers,
        json={"rule_code": code, "rule_value": {"ttl_hours": 48}},
    )
    assert first.status_code == 201
    responses = await _concurrent_posts_behind_lock(
        async_engine,
        f"tomori:business-rule:{code}",
        [
            api_client.post(
                "/api/v1/business-rules",
                headers=headers,
                json={"rule_code": code, "rule_value": {"ttl_hours": 72}},
            ),
            api_client.patch(
                f"/api/v1/business-rules/{old_id}",
                headers=headers,
                json={"is_active": True},
            ),
        ],
    )
    assert [r.status_code for r in responses] == [201, 200]
    assert responses[0].json()["version"] == prior_version + 2
    async with AsyncSession(async_engine) as session:
        rows = (
            await session.scalars(
                select(BusinessRule).where(BusinessRule.rule_code == code)
            )
        ).all()
        assert len({r.version for r in rows}) == len(rows)
        active = [row for row in rows if row.is_active]
        assert len(active) == 1 and active[0].id in {old_id, responses[0].json()["id"]}
        actions = (
            await session.scalars(
                select(AuditLog.action).where(
                    AuditLog.resource_id.in_([old_id, responses[0].json()["id"]]),
                    AuditLog.action.in_(
                        ["BUSINESS_RULE_CREATED", "BUSINESS_RULE_UPDATED"]
                    ),
                )
            )
        ).all()
        assert "BUSINESS_RULE_CREATED" in actions and "BUSINESS_RULE_UPDATED" in actions
