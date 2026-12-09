(
    """Historical SLA policies must reject new use until a valid replacement """
    """is published."""
)

from datetime import timedelta

from httpx import AsyncClient, Response
from sqlalchemy import Text, cast, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from integration.conftest import auth_headers_for, new_idem_key
from integration.test_api_state_machine import _create_manual_ticket
from tomori.models import (
    Account,
    AuditLog,
    BusinessRule,
    FaultEvidence,
    FaultTicket,
    NotificationTask,
    ScopeAuthorization,
)

_RULES_PATH = "/api/v1/business-rules"
_TICKETS_PATH = "/api/v1/tickets"


async def _persisted_effects(engine: AsyncEngine, rule_id: int) -> tuple[object, ...]:
    async with engine.connect() as conn:
        rules = (
            await conn.execute(
                select(BusinessRule.__table__)
                .where(BusinessRule.rule_code == "sla_policy")
                .order_by(BusinessRule.version)
            )
        ).all()
        counts = (
            await conn.execute(
                select(
                    select(func.count()).select_from(FaultTicket).scalar_subquery(),
                    select(func.count()).select_from(FaultEvidence).scalar_subquery(),
                    select(func.count())
                    .select_from(NotificationTask)
                    .scalar_subquery(),
                    select(func.count())
                    .select_from(AuditLog)
                    .where(
                        or_(
                            AuditLog.path.in_((_TICKETS_PATH, _RULES_PATH)),
                            AuditLog.path == f"{_RULES_PATH}/{rule_id}",
                        )
                    )
                    .scalar_subquery(),
                )
            )
        ).one()
    return rules, counts


def _assert_activation_rejected(response: Response) -> None:
    assert response.status_code == 422, response.text
    error = response.json()["error"]
    assert error["code"] == "INVALID_RULE_PAYLOAD"
    assert error["details"]["rule_code"] == "sla_policy"
    assert [item["loc"] for item in error["details"]["errors"]] == [
        ["statutory_deadline_hours"]
    ]


async def test_historical_active_sla_rejects_new_use_until_replaced(
    api_client: AsyncClient, async_engine: AsyncEngine
) -> None:
    admin = await auth_headers_for(api_client, "admin")
    inspector = await auth_headers_for(api_client, "inspector1")
    original = await api_client.post(
        _RULES_PATH,
        headers=admin,
        json={
            "rule_code": "sla_policy",
            "rule_value": {"statutory_deadline_hours": 48, "response_minutes": 19},
        },
    )
    assert original.status_code == 201, original.text
    original_rule = original.json()
    old_ticket = await _create_manual_ticket(api_client, inspector)
    old_ticket_id = int(old_ticket["id"])
    assert old_ticket["report_source"] == "MANUAL_INSPECT"
    ticket_sla = select(
        FaultTicket.confirmed_at,
        FaultTicket.response_deadline_at,
        FaultTicket.repair_deadline_at,
        cast(FaultTicket.grading_snapshot_json, Text),
    )
    old_ticket_sla = ticket_sla.where(FaultTicket.id == old_ticket_id)
    async with async_engine.connect() as conn:
        old_snapshot = (await conn.execute(old_ticket_sla)).one()
        inspect_scope = await conn.scalar(
            select(ScopeAuthorization.id)
            .join(Account, Account.id == ScopeAuthorization.account_id)
            .where(
                Account.username == "inspector1",
                Account.id == old_ticket["reporter_account_id"],
                ScopeAuthorization.region_id == old_ticket["region_id"],
                ScopeAuthorization.scope_type == "INSPECT",
                ScopeAuthorization.is_active.is_(True),
                ScopeAuthorization.valid_from <= func.now(),
                or_(
                    ScopeAuthorization.valid_to.is_(None),
                    ScopeAuthorization.valid_to > func.now(),
                ),
            )
        )
    assert inspect_scope is not None
    confirmed_at, response_deadline, repair_deadline, grading_snapshot = old_snapshot
    assert confirmed_at is not None
    assert response_deadline == confirmed_at + timedelta(minutes=19)
    assert repair_deadline == confirmed_at + timedelta(hours=48)
    assert grading_snapshot is not None

    # At 5ae8f38 the publish validator accepted any positive integer statutory deadline.
    async with AsyncSession(async_engine) as session, session.begin():
        await session.execute(
            update(BusinessRule)
            .where(BusinessRule.id == original_rule["id"])
            .values(is_active=False)
        )
        historical = BusinessRule(
            rule_code="sla_policy",
            version=original_rule["version"] + 1,
            rule_value={**original_rule["rule_value"], "statutory_deadline_hours": 96},
            description="Historical 96-hour policy",
            is_active=True,
            created_by_account_id=original_rule["created_by_account_id"],
        )
        session.add(historical)
        await session.flush()
        historical_id = historical.id
        historical_version = historical.version

    before = await _persisted_effects(async_engine, historical_id)
    headers = {**inspector, "Idempotency-Key": new_idem_key("historical-sla")}
    payload = {
        "lighting_point_id": old_ticket["lighting_point_id"],
        "fault_type": "FIXTURE_DAMAGED",
        "title": "Historical SLA replacement",
        "safety_flag": False,
    }
    rejected = await api_client.post(_TICKETS_PATH, headers=headers, json=payload)
    assert rejected.status_code == 422, rejected.text
    error = rejected.json()["error"]
    assert error["code"] == "INVALID_RULE_PAYLOAD"
    assert error["details"] == {
        "statutory_deadline_hours": 96,
        "expected_statutory_deadline_hours": 48,
    }
    assert await _persisted_effects(async_engine, historical_id) == before

    historical_path = f"{_RULES_PATH}/{historical_id}"
    activation_payload = {"is_active": True, "description": "Must roll back"}
    activation = await api_client.patch(
        historical_path, headers=admin, json=activation_payload
    )
    _assert_activation_rejected(activation)
    assert await _persisted_effects(async_engine, historical_id) == before

    replacement = await api_client.post(
        _RULES_PATH,
        headers=admin,
        json={
            "rule_code": "sla_policy",
            "rule_value": {"statutory_deadline_hours": 48, "response_minutes": 37},
        },
    )
    assert replacement.status_code == 201, replacement.text
    new_rule = replacement.json()
    assert new_rule["version"] == historical_version + 1

    created = await api_client.post(_TICKETS_PATH, headers=headers, json=payload)
    assert created.status_code == 201, created.text
    new_ticket = created.json()
    new_ticket_id = int(new_ticket["id"])
    assert new_ticket_id != old_ticket_id
    assert new_ticket["report_source"] == "MANUAL_INSPECT"
    for field in ("reporter_account_id", "region_id", "lighting_point_id"):
        assert new_ticket[field] == old_ticket[field]

    active_sla_id = select(BusinessRule.id).where(
        BusinessRule.rule_code == "sla_policy", BusinessRule.is_active.is_(True)
    )
    async with async_engine.connect() as conn:
        assert (await conn.execute(active_sla_id)).scalar_one() == new_rule["id"]
        historical_active = await conn.scalar(
            select(BusinessRule.is_active).where(BusinessRule.id == historical_id)
        )
        assert historical_active is False
        confirmed_at, response_deadline, repair_deadline, _ = (
            await conn.execute(ticket_sla.where(FaultTicket.id == new_ticket_id))
        ).one()
        assert confirmed_at is not None
        assert response_deadline == confirmed_at + timedelta(minutes=37)
        assert repair_deadline == confirmed_at + timedelta(hours=48)
        assert (await conn.execute(old_ticket_sla)).one() == old_snapshot

    replacement_path = f"{_RULES_PATH}/{new_rule['id']}"
    still_active = await api_client.patch(
        replacement_path, headers=admin, json={"is_active": True}
    )
    assert still_active.status_code == 200, still_active.text
    assert still_active.json()["id"] == new_rule["id"]
    assert still_active.json()["is_active"] is True

    before = await _persisted_effects(async_engine, historical_id)
    reactivation = await api_client.patch(
        historical_path, headers=admin, json=activation_payload
    )
    _assert_activation_rejected(reactivation)
    assert await _persisted_effects(async_engine, historical_id) == before

    deactivated = await api_client.patch(
        replacement_path, headers=admin, json={"is_active": False}
    )
    assert deactivated.status_code == 200, deactivated.text
    assert deactivated.json()["id"] == new_rule["id"]
    assert deactivated.json()["is_active"] is False
    async with async_engine.connect() as conn:
        assert (await conn.execute(active_sla_id)).scalar_one_or_none() is None
