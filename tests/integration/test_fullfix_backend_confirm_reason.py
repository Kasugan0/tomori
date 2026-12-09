from typing import Any

import pytest
from httpx import AsyncClient
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from integration.conftest import auth_headers_for, ticket_operation_headers
from integration.test_candidate_decisions_persistence import (
    _fault_cands,
    _point_id,
    _two_evidence_draft,
)
from tomori.models.account import Account
from tomori.models.audit_log import AuditLog
from tomori.models.fault_ticket import FaultTicket
from tomori.models.lighting_point import LightingPoint
from tomori.schemas.ticket import TicketConfirmIn
from tomori.services.exceptions import AppError
from tomori.services.grading import evaluate_ticket_grading
from tomori.services.tickets.lifecycle import confirm_ticket_flow


async def _draft(client: AsyncClient) -> tuple[dict[str, str], int, dict[str, Any]]:
    headers = await auth_headers_for(client, "inspector1")
    point_id = await _point_id(client, headers, "SL-ZZ-JS-0001")
    draft = await _two_evidence_draft(client, headers, point_id)
    decisions = [
        {
            "evidence_id": evidence["id"],
            "candidate_id": candidate["candidate_id"],
            "decision": "confirmed",
        }
        for evidence in draft["evidences"]
        for candidate in _fault_cands(evidence)
    ]
    return (
        headers,
        int(draft["ticket"]["id"]),
        {
            "fault_type": "OCCLUDED",
            "candidate_decisions": decisions,
        },
    )


async def _rule_priority(engine: AsyncEngine, ticket_id: int) -> str:
    async with AsyncSession(engine) as session:
        ticket = await session.get(FaultTicket, ticket_id)
        assert ticket is not None and ticket.facility_asset_id is None
        point = await session.get(LightingPoint, ticket.lighting_point_id)
        assert point is not None
        result = await evaluate_ticket_grading(
            session,
            fault_type="OCCLUDED",
            road_level=point.road_level,
            asset_importance=None,
            safety_flag=False,
        )
        return result.priority


@pytest.mark.parametrize(
    ("note", "include_note"),
    [(None, False), (None, True), ("", True), ("   ", True), ("\t\n", True)],
)
@pytest.mark.parametrize("same_priority", [True, False])
async def test_override_without_reason_is_rejected_atomically(
    api_client: AsyncClient,
    async_engine: AsyncEngine,
    note: str | None,
    include_note: bool,
    same_priority: bool,
) -> None:
    headers, ticket_id, payload = await _draft(api_client)
    rule_priority = await _rule_priority(async_engine, ticket_id)
    payload["priority_override"] = (
        rule_priority if same_priority else ("P2" if rule_priority == "P1" else "P1")
    )
    if include_note:
        payload["manual_note"] = note

    async with AsyncSession(async_engine) as session:
        ticket = await session.get(FaultTicket, ticket_id)
        assert ticket is not None
        before = (
            ticket.status,
            ticket.priority,
            ticket.description,
            ticket.confirmed_by_inspector,
        )
        audits_before = set(
            (
                await session.scalars(
                    select(AuditLog.id).where(AuditLog.ticket_id == ticket_id)
                )
            ).all()
        )

    response = await api_client.post(
        f"/api/v1/tickets/{ticket_id}/confirm",
        json=payload,
        headers=await ticket_operation_headers(
            api_client, headers, ticket_id, "confirm"
        ),
    )
    assert response.status_code == 422, response.text
    async with AsyncSession(async_engine) as session:
        ticket = await session.get(FaultTicket, ticket_id)
        assert ticket is not None
        assert (
            ticket.status,
            ticket.priority,
            ticket.description,
            ticket.confirmed_by_inspector,
        ) == before
        new_audits = (
            await session.scalars(
                select(AuditLog).where(AuditLog.ticket_id == ticket_id)
            )
        ).all()
        assert not any(
            audit.id not in audits_before
            and audit.response_status is not None
            and 200 <= audit.response_status < 300
            and audit.action in {"TICKET_CONFIRMED", "TICKET_GRADED"}
            for audit in new_audits
        )


@pytest.mark.parametrize("note", [None, "", "   ", "\t\n"])
async def test_schema_and_service_guard_independently(
    api_client: AsyncClient, async_engine: AsyncEngine, note: str | None
) -> None:
    _, ticket_id, payload = await _draft(api_client)
    payload.update(priority_override="P1", manual_note=note)
    with pytest.raises(ValidationError):
        TicketConfirmIn.model_validate(payload)

    valid = TicketConfirmIn.model_validate({**payload, "manual_note": "有效理由"})
    bypassed = TicketConfirmIn.model_construct(
        **{**valid.__dict__, "manual_note": note}
    )
    async with AsyncSession(async_engine) as session:
        ticket = await session.get(FaultTicket, ticket_id)
        actor = await session.scalar(
            select(Account).where(Account.username == "inspector1")
        )
        assert ticket is not None and actor is not None
        with pytest.raises(AppError) as error:
            await confirm_ticket_flow(
                session,
                ticket=ticket,
                payload=bypassed,
                actor=actor,
                actor_role_code="INSPECTOR",
            )
        assert error.value.http_status == 422
        assert ticket.status == "AI_CANDIDATE_PENDING"


@pytest.mark.parametrize("same_priority", [True, False])
async def test_override_reason_persists_in_success_audit(
    api_client: AsyncClient, async_engine: AsyncEngine, same_priority: bool
) -> None:
    headers, ticket_id, payload = await _draft(api_client)
    rule_priority = await _rule_priority(async_engine, ticket_id)
    override = (
        rule_priority if same_priority else ("P2" if rule_priority == "P1" else "P1")
    )
    payload.update(priority_override=override, manual_note=" 现场人工复核理由  ")
    response = await api_client.post(
        f"/api/v1/tickets/{ticket_id}/confirm",
        json=payload,
        headers=await ticket_operation_headers(
            api_client, headers, ticket_id, "confirm"
        ),
    )
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "PENDING_DISPATCH"
    assert response.json()["priority"] == override
    async with AsyncSession(async_engine) as session:
        ticket = await session.get(FaultTicket, ticket_id)
        assert ticket is not None and ticket.grading_snapshot_json is not None
        if not same_priority:
            assert ticket.grading_snapshot_json["override_reason"] == "现场人工复核理由"
        audits = (
            await session.scalars(
                select(AuditLog).where(
                    AuditLog.ticket_id == ticket_id,
                    AuditLog.action == "TICKET_CONFIRMED",
                    AuditLog.response_status == 200,
                )
            )
        ).all()
        assert len(audits) == 1
        assert audits[0].business_snapshot_json is not None
        assert audits[0].business_snapshot_json["override_reason"] == "现场人工复核理由"
        assert audits[0].business_snapshot_json["priority_override"] == override


async def test_explicit_null_override_and_description_confirm(
    api_client: AsyncClient, async_engine: AsyncEngine
) -> None:
    headers, ticket_id, payload = await _draft(api_client)
    edited = await api_client.patch(
        f"/api/v1/tickets/{ticket_id}",
        json={"description": "原始现场描述"},
        headers=headers,
    )
    assert edited.status_code == 200, edited.text
    async with AsyncSession(async_engine) as session:
        ticket = await session.get(FaultTicket, ticket_id)
        assert ticket is not None and ticket.description == "原始现场描述"
    payload.update(priority_override=None, description=None)
    response = await api_client.post(
        f"/api/v1/tickets/{ticket_id}/confirm",
        json=payload,
        headers=await ticket_operation_headers(
            api_client, headers, ticket_id, "confirm"
        ),
    )
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "PENDING_DISPATCH"
    assert response.json()["description"] is None
    async with AsyncSession(async_engine) as session:
        ticket = await session.get(FaultTicket, ticket_id)
        assert ticket is not None and ticket.description is None


async def test_omitted_description_preserves_draft_value(
    api_client: AsyncClient, async_engine: AsyncEngine
) -> None:
    headers, ticket_id, payload = await _draft(api_client)
    edited = await api_client.patch(
        f"/api/v1/tickets/{ticket_id}",
        json={"description": "原始现场描述"},
        headers=headers,
    )
    assert edited.status_code == 200, edited.text
    async with AsyncSession(async_engine) as session:
        ticket = await session.get(FaultTicket, ticket_id)
        assert ticket is not None and ticket.description == "原始现场描述"
    assert "description" not in payload
    response = await api_client.post(
        f"/api/v1/tickets/{ticket_id}/confirm",
        json=payload,
        headers=await ticket_operation_headers(
            api_client, headers, ticket_id, "confirm"
        ),
    )
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "PENDING_DISPATCH"
    assert response.json()["description"] == "原始现场描述"
    async with AsyncSession(async_engine) as session:
        ticket = await session.get(FaultTicket, ticket_id)
        assert ticket is not None and ticket.description == "原始现场描述"


async def test_no_override_accepts_empty_description_without_reason(
    api_client: AsyncClient, async_engine: AsyncEngine
) -> None:
    headers, ticket_id, payload = await _draft(api_client)
    payload["description"] = ""
    response = await api_client.post(
        f"/api/v1/tickets/{ticket_id}/confirm",
        json=payload,
        headers=await ticket_operation_headers(
            api_client, headers, ticket_id, "confirm"
        ),
    )
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "PENDING_DISPATCH"
    assert response.json()["description"] == ""
    async with AsyncSession(async_engine) as session:
        ticket = await session.get(FaultTicket, ticket_id)
        assert ticket is not None and ticket.description == ""
