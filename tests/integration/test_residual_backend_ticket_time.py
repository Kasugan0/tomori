"""HTTP contract for ticket creation-time filters."""

from datetime import timedelta, timezone

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from integration.conftest import auth_headers_for, new_idem_key
from tomori.models.fault_ticket import FaultTicket


async def _create_ticket(client: AsyncClient, headers: dict[str, str]) -> int:
    points = await client.get("/api/v1/lighting-points", headers=headers)
    assert points.status_code == 200, points.text
    point = next(
        row for row in points.json()["items"] if row["point_code"] == "SL-ZZ-JS-0001"
    )
    response = await client.post(
        "/api/v1/tickets",
        headers={**headers, "Idempotency-Key": new_idem_key("ticket-time")},
        json={
            "lighting_point_id": point["id"],
            "fault_type": "LAMP_OUT",
            "title": "Ticket time filter",
            "safety_flag": False,
        },
    )
    assert response.status_code == 201, response.text
    return int(response.json()["id"])


@pytest.mark.parametrize("field", ["created_from", "created_to"])
async def test_naive_ticket_time_rejected_without_ticket_writes(
    api_client: AsyncClient, async_engine: AsyncEngine, field: str
) -> None:
    headers = await auth_headers_for(api_client, "admin")
    await _create_ticket(api_client, headers)
    async with AsyncSession(async_engine) as session:
        before = (
            await session.execute(
                select(FaultTicket.__table__).order_by(FaultTicket.id)
            )
        ).all()

    response = await api_client.get(
        "/api/v1/tickets", headers=headers, params={field: "2026-01-01T00:00:00"}
    )
    assert response.status_code == 422, response.text
    error = response.json()["error"]
    assert error["code"] == "VALIDATION_ERROR"
    assert [(entry["loc"], entry["type"]) for entry in error["details"]["errors"]] == [
        (["query", field], "timezone_aware")
    ]
    async with AsyncSession(async_engine) as session:
        after = (
            await session.execute(
                select(FaultTicket.__table__).order_by(FaultTicket.id)
            )
        ).all()
    assert before == after


async def test_ticket_time_defaults_and_aware_inclusive_boundaries(
    api_client: AsyncClient, async_engine: AsyncEngine
) -> None:
    headers = await auth_headers_for(api_client, "admin")
    ticket_id = await _create_ticket(api_client, headers)
    async with AsyncSession(async_engine) as session:
        created_at = await session.scalar(
            select(FaultTicket.created_at).where(FaultTicket.id == ticket_id)
        )
    assert created_at is not None and created_at.utcoffset() is not None

    default = await api_client.get("/api/v1/tickets", headers=headers)
    assert default.status_code == 200, default.text
    assert ticket_id in {item["id"] for item in default.json()["items"]}

    plus_eight = timezone(timedelta(hours=8))
    minus_five = timezone(timedelta(hours=-5))
    lower = created_at.astimezone(plus_eight)
    upper = created_at.astimezone(minus_five)
    for params, expected in (
        ({"created_from": lower.isoformat(), "created_to": upper.isoformat()}, True),
        ({"created_from": (lower + timedelta(microseconds=1)).isoformat()}, False),
        ({"created_to": (upper - timedelta(microseconds=1)).isoformat()}, False),
    ):
        response = await api_client.get(
            "/api/v1/tickets", headers=headers, params=params
        )
        assert response.status_code == 200, response.text
        assert (
            ticket_id in {item["id"] for item in response.json()["items"]}
        ) is expected
