"""Evidence write authorization through the API and real dispatch lifecycle."""

from datetime import UTC, datetime, timedelta
from typing import cast

from httpx import AsyncClient, Response
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from integration.conftest import (
    auth_headers_for,
    make_static_image,
    new_idem_key,
    ticket_operation_headers,
)
from integration.test_api_state_machine import (
    SAFETY_OK,
    _create_manual_ticket,
    _dispatch_to_tech1,
)
from tomori.models.fault_evidence import FaultEvidence


async def _upload(
    client: AsyncClient,
    headers: dict[str, str],
    ticket_id: int,
    evidence_type: str,
    color: tuple[int, int, int],
) -> Response:
    return await client.post(
        f"/api/v1/tickets/{ticket_id}/evidences",
        data={"evidence_type": evidence_type},
        files={
            "files": ("evidence.jpg", make_static_image(bg_color=color), "image/jpeg")
        },
        headers=headers,
    )


async def _count(engine: AsyncEngine, ticket_id: int) -> int:
    async with AsyncSession(engine) as session:
        return cast(
            int,
            await session.scalar(
                select(func.count())
                .select_from(FaultEvidence)
                .where(FaultEvidence.ticket_id == ticket_id)
            ),
        )


async def _complete_accepted(
    client: AsyncClient, headers: dict[str, str], dispatch_id: int
) -> None:
    now = datetime.now(UTC)
    response = await client.post(
        f"/api/v1/dispatches/{dispatch_id}/complete",
        json={
            **SAFETY_OK,
            "arrived_at": (now - timedelta(minutes=20)).isoformat(),
            "repair_started_at": (now - timedelta(minutes=15)).isoformat(),
            "repair_finished_at": now.isoformat(),
            "root_cause": "驱动故障",
            "repair_summary": "更换驱动并测试",
            "materials": [],
        },
        headers={**headers, "Idempotency-Key": new_idem_key("b04-complete")},
    )
    assert response.status_code == 200, response.text


async def test_evidence_write_permissions_through_rework(
    api_client: AsyncClient, async_engine: AsyncEngine
) -> None:
    admin = await auth_headers_for(api_client, "admin")
    inspector = await auth_headers_for(api_client, "inspector1")
    tech1 = await auth_headers_for(api_client, "tech1")
    tech2 = await auth_headers_for(api_client, "tech2")
    ticket = await _create_manual_ticket(api_client, inspector)
    ticket_id = int(ticket["id"])
    assert ticket["status"] == "PENDING_DISPATCH"

    async def check(
        headers: dict[str, str],
        kind: str,
        status: int,
        color: tuple[int, int, int],
        code: str | None = None,
    ) -> None:
        before = await _count(async_engine, ticket_id)
        response = await _upload(api_client, headers, ticket_id, kind, color)
        assert response.status_code == status, response.text
        if code:
            assert response.json()["error"]["code"] == code
        assert await _count(async_engine, ticket_id) == before + (status == 201)

    await check(inspector, "INSPECTION_PHOTO", 201, (10, 20, 30))
    await check(inspector, "ACCEPTANCE_PHOTO", 403, (11, 20, 30), "FORBIDDEN_ROLE")
    await check(tech1, "REPAIR_PHOTO", 403, (12, 20, 30), "FORBIDDEN_ROLE")
    dispatch1 = await _dispatch_to_tech1(api_client, admin, ticket_id)
    await check(tech1, "REPAIR_PHOTO", 403, (13, 20, 30), "FORBIDDEN_ROLE")
    accepted = await api_client.post(
        f"/api/v1/dispatches/{dispatch1['id']}/accept",
        headers={**tech1, "Idempotency-Key": new_idem_key("b04-accept1")},
    )
    assert accepted.status_code == 200, accepted.text
    await check(tech1, "REPAIR_PHOTO", 201, (14, 20, 30))
    await check(tech2, "REPAIR_PHOTO", 403, (15, 20, 30), "FORBIDDEN_ROLE")
    await check(inspector, "INSPECTION_PHOTO", 403, (16, 20, 30), "FORBIDDEN_ROLE")
    await _complete_accepted(api_client, tech1, dispatch1["id"])
    await check(inspector, "ACCEPTANCE_PHOTO", 201, (17, 20, 30))
    await check(tech1, "REPAIR_PHOTO", 403, (18, 20, 30), "FORBIDDEN_ROLE")

    rejected = await api_client.post(
        f"/api/v1/tickets/{ticket_id}/acceptance",
        json={"decision": "REJECTED", "comment": "返修"},
        headers=await ticket_operation_headers(
            api_client, inspector, ticket_id, "acceptance"
        ),
    )
    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["ticket"]["status"] == "REWORK_PENDING_DISPATCH"
    await check(inspector, "ACCEPTANCE_PHOTO", 403, (19, 20, 30), "FORBIDDEN_ROLE")
    dispatch2 = await _dispatch_to_tech1(api_client, admin, ticket_id, username="tech2")
    accepted = await api_client.post(
        f"/api/v1/dispatches/{dispatch2['id']}/accept",
        headers={**tech2, "Idempotency-Key": new_idem_key("b04-accept2")},
    )
    assert accepted.status_code == 200, accepted.text
    await check(tech1, "REPAIR_PHOTO", 403, (20, 20, 30), "FORBIDDEN_ROLE")
    await check(tech2, "REPAIR_PHOTO", 201, (21, 20, 30))
    await _complete_accepted(api_client, tech2, dispatch2["id"])
    await check(inspector, "ACCEPTANCE_PHOTO", 201, (22, 20, 30))
    approved = await api_client.post(
        f"/api/v1/tickets/{ticket_id}/acceptance",
        json={"decision": "APPROVED"},
        headers=await ticket_operation_headers(
            api_client, inspector, ticket_id, "acceptance"
        ),
    )
    assert approved.status_code == 200, approved.text
    assert approved.json()["ticket"]["status"] == "CLOSED"
    await check(inspector, "ACCEPTANCE_PHOTO", 403, (23, 20, 30), "FORBIDDEN_ROLE")
    await check(tech2, "REPAIR_PHOTO", 403, (24, 20, 30), "FORBIDDEN_ROLE")
    await check(admin, "REPAIR_PHOTO", 422, (25, 20, 30), "INVALID_STATE_TRANSITION")


async def test_inspector_cannot_upload_evidence_in_other_region(
    api_client: AsyncClient, async_engine: AsyncEngine
) -> None:
    admin = await auth_headers_for(api_client, "admin")
    inspector = await auth_headers_for(api_client, "inspector1")
    ticket = await _create_manual_ticket(api_client, admin, point_code="SL-ZZ-ZD-0001")
    ticket_id = int(ticket["id"])
    before = await _count(async_engine, ticket_id)
    response = await _upload(
        api_client, inspector, ticket_id, "INSPECTION_PHOTO", (55, 70, 90)
    )
    assert response.status_code == 403, response.text
    assert response.json()["error"]["code"] == "FORBIDDEN_REGION_SCOPE"
    assert await _count(async_engine, ticket_id) == before
