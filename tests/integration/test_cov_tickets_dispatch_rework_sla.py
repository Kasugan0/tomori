import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from integration.conftest import (
    auth_headers_for,
    make_night_normal_lit_png,
    make_static_image,
    new_idem_key,
    ticket_operation_headers,
)
from integration.test_api_state_machine import (
    SAFETY_OK,
    _accept_and_complete,
    _create_manual_ticket,
    _dispatch_to_tech1,
)
from integration.test_candidate_decisions_persistence import (
    _fault_cands,
    _point_id,
    _two_evidence_draft,
)
from tomori.api import operation_fence
from tomori.api.operation_fence import OperationIdentity
from tomori.models.acceptance_record import AcceptanceRecord
from tomori.models.account import Account
from tomori.models.audit_log import AuditLog
from tomori.models.dispatch_record import DispatchRecord
from tomori.models.facility_asset import FacilityAsset
from tomori.models.fault_evidence import FaultEvidence
from tomori.models.fault_ticket import FaultTicket
from tomori.models.lighting_point import LightingPoint
from tomori.models.material_usage import MaterialUsage
from tomori.models.notification_task import NotificationTask
from tomori.models.repair_process import RepairProcess
from tomori.models.rework_order import ReworkOrder
from tomori.models.scope_authorization import ScopeAuthorization
from tomori.schemas.dispatch import CompleteRepairIn
from tomori.services.acceptance import service as rework_service
from tomori.services.dispatching import service as dispatch_service
from tomori.services.sla import run_sla_scan
from tomori.services.state_machine import transition_ticket
from tomori.workers.notifier import process_due_notifications_once


async def test_ticket_list_combined_filters_and_role_scope(
    api_client: AsyncClient, async_engine: AsyncEngine
) -> None:
    admin = await auth_headers_for(api_client, "admin")
    inspector = await auth_headers_for(api_client, "inspector1")
    technician = await auth_headers_for(api_client, "tech1")
    since = datetime.now(UTC) - timedelta(minutes=1)
    chosen = await _create_manual_ticket(api_client, inspector, fault_type="LAMP_OUT")
    other = await _create_manual_ticket(api_client, inspector, fault_type="OCCLUDED")
    ticket_id = int(chosen["id"])
    await _dispatch_to_tech1(api_client, admin, ticket_id)
    async with AsyncSession(async_engine) as session:
        tech = await session.scalar(select(Account).where(Account.username == "tech1"))
        reporter = await session.scalar(
            select(Account).where(Account.username == "inspector1")
        )
        assert tech is not None and reporter is not None
        tech_id, reporter_id = tech.id, reporter.id

    params = {
        "status": "DISPATCHED",
        "priority": chosen["priority"],
        "fault_type": "LAMP_OUT",
        "region_id": chosen["region_id"],
        "lighting_point_id": chosen["lighting_point_id"],
        "reporter_account_id": reporter_id,
        "technician_account_id": tech_id,
        "is_sla_overdue": "false",
        "created_from": since.isoformat(),
        "created_to": (datetime.now(UTC) + timedelta(minutes=1)).isoformat(),
        "keyword": chosen["ticket_no"],
    }
    filtered = await api_client.get("/api/v1/tickets", params=params, headers=admin)
    assert filtered.status_code == 200, filtered.text
    assert filtered.json()["total"] == 1
    assert [item["id"] for item in filtered.json()["items"]] == [ticket_id]
    for headers in (inspector, technician):
        visible = await api_client.get("/api/v1/tickets", headers=headers)
        assert visible.status_code == 200, visible.text
        assert {ticket_id, int(other["id"])} <= {
            row["id"] for row in visible.json()["items"]
        }

    async with AsyncSession(async_engine) as session, session.begin():
        await session.execute(
            update(ScopeAuthorization)
            .where(ScopeAuthorization.account_id.in_([reporter_id, tech_id]))
            .values(is_active=False)
        )
    denied_inspector = await api_client.get("/api/v1/tickets", headers=inspector)
    assert denied_inspector.status_code == 200
    assert denied_inspector.json()["total"] == 0
    assigned_technician = await api_client.get("/api/v1/tickets", headers=technician)
    assert assigned_technician.status_code == 200
    assert [row["id"] for row in assigned_technician.json()["items"]] == [ticket_id]
    allowed = await api_client.get(f"/api/v1/tickets/{ticket_id}", headers=technician)
    assert allowed.status_code == 200 and allowed.json()["id"] == ticket_id
    forbidden = await api_client.get(
        f"/api/v1/tickets/{other['id']}", headers=technician
    )
    assert forbidden.status_code == 403
    assert forbidden.json()["error"]["code"] == "FORBIDDEN_REGION_SCOPE"
    denied = await api_client.get(f"/api/v1/tickets/{ticket_id}", headers=inspector)
    assert denied.status_code == 403


async def test_concurrent_duplicate_evidence_upload_has_one_winner(
    api_client: AsyncClient, async_engine: AsyncEngine
) -> None:
    inspector = await auth_headers_for(api_client, "inspector1")
    ticket = await _create_manual_ticket(api_client, inspector)
    ticket_id = int(ticket["id"])
    image = make_static_image("JPEG")

    async def upload() -> Any:
        return await api_client.post(
            f"/api/v1/tickets/{ticket_id}/evidences",
            data={"evidence_type": "INSPECTION_PHOTO"},
            files={"files": ("same.jpg", image, "image/jpeg")},
            headers=inspector,
        )

    async with AsyncSession(async_engine) as holder:
        pid = await holder.scalar(text("SELECT pg_backend_pid()"))
        await holder.scalar(
            select(FaultTicket).where(FaultTicket.id == ticket_id).with_for_update()
        )
        tasks = [asyncio.create_task(upload()) for _ in range(2)]
        try:
            async with AsyncSession(async_engine) as observer:

                async def both_waiting() -> None:
                    while True:
                        await observer.execute(text("SELECT pg_stat_clear_snapshot()"))
                        count = await observer.scalar(
                            text(
                                "SELECT count(*) FROM pg_stat_activity "
                                "WHERE datname=current_database() AND "
                                "wait_event_type='Lock'"
                            )
                        )
                        blocked = await observer.scalar(
                            text(
                                "SELECT count(*) FROM pg_stat_activity "
                                "WHERE :pid = ANY(pg_blocking_pids(pid))"
                            ),
                            {"pid": pid},
                        )
                        if (
                            count >= 2
                            and blocked >= 1
                            and all(not task.done() for task in tasks)
                        ):
                            return
                        await asyncio.sleep(0.02)

                await asyncio.wait_for(both_waiting(), timeout=10)
            await holder.commit()
            responses = await asyncio.gather(*tasks)
        finally:
            await holder.rollback()
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
    assert sorted(response.status_code for response in responses) == [201, 422]
    rejected = next(response for response in responses if response.status_code == 422)
    assert rejected.json()["error"]["code"] == "VALIDATION_ERROR"
    assert rejected.json()["error"]["details"]["reason"] == "DUPLICATE_EVIDENCE"
    async with AsyncSession(async_engine) as session:
        assert (
            await session.scalar(
                select(func.count())
                .select_from(FaultEvidence)
                .where(FaultEvidence.ticket_id == ticket_id)
            )
            == 1
        )


async def test_ticket_evidence_api_rejects_invalid_files_and_broken_paths(
    api_client: AsyncClient, async_engine: AsyncEngine
) -> None:
    inspector = await auth_headers_for(api_client, "inspector1")
    ticket = await _create_manual_ticket(api_client, inspector)
    ticket_id = int(ticket["id"])
    url = f"/api/v1/tickets/{ticket_id}/evidences"
    image = make_static_image("JPEG")
    bad_type = await api_client.post(
        url,
        data={"evidence_type": "UNKNOWN"},
        files={"files": ("image.jpg", image, "image/jpeg")},
        headers=inspector,
    )
    assert bad_type.status_code == 422
    assert bad_type.json()["error"]["code"] == "VALIDATION_ERROR"
    no_files = await api_client.post(
        url, data={"evidence_type": "INSPECTION_PHOTO"}, headers=inspector
    )
    assert no_files.status_code == 422
    uploaded = await api_client.post(
        url,
        data={"evidence_type": "INSPECTION_PHOTO"},
        files={"files": ("image.jpg", image, "image/jpeg")},
        headers=inspector,
    )
    assert uploaded.status_code == 201, uploaded.text
    evidence_id = int(uploaded.json()[0]["id"])
    listing = await api_client.get(url, headers=inspector)
    assert listing.status_code == 200
    assert [row["id"] for row in listing.json()] == [evidence_id]
    raw = await api_client.get(f"/api/v1/evidence/{evidence_id}/raw", headers=inspector)
    assert raw.status_code == 200 and raw.headers["content-type"].startswith(
        "image/jpeg"
    )
    annotated = await api_client.get(
        f"/api/v1/evidence/{evidence_id}/annotated", headers=inspector
    )
    assert annotated.status_code == 404
    assert annotated.json()["error"]["code"] == "EVIDENCE_NOT_ANNOTATED"
    async with AsyncSession(async_engine) as session, session.begin():
        evidence = await session.get(FaultEvidence, evidence_id)
        assert evidence is not None
        evidence.storage_path = "../outside.jpg"
    traversal = await api_client.get(
        f"/api/v1/evidence/{evidence_id}/raw", headers=inspector
    )
    assert traversal.status_code == 422
    assert traversal.json()["error"]["code"] == "VALIDATION_ERROR"
    async with AsyncSession(async_engine) as session, session.begin():
        evidence = await session.get(FaultEvidence, evidence_id)
        assert evidence is not None
        evidence.storage_path = "missing/absent.jpg"
    missing = await api_client.get(
        f"/api/v1/evidence/{evidence_id}/raw", headers=inspector
    )
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "RESOURCE_NOT_FOUND"


async def test_edit_ai_draft_rejects_invalid_asset_without_partial_write(
    api_client: AsyncClient, async_engine: AsyncEngine
) -> None:
    inspector = await auth_headers_for(api_client, "inspector1")
    point_id = await _point_id(api_client, inspector, "SL-ZZ-JS-0001")
    draft = await _two_evidence_draft(api_client, inspector, point_id)
    ticket_id = int(draft["ticket"]["id"])
    old_title = draft["ticket"]["title"]
    rejected = await api_client.patch(
        f"/api/v1/tickets/{ticket_id}",
        json={"title": "不应保存", "facility_asset_id": 999999999},
        headers=inspector,
    )
    assert rejected.status_code == 422
    assert rejected.json()["error"]["code"] == "VALIDATION_ERROR"
    async with AsyncSession(async_engine) as session:
        unchanged = await session.get(FaultTicket, ticket_id)
        assert unchanged is not None and unchanged.title == old_title
    request_id = uuid.uuid4()
    changes = {
        "title": "人工修订草稿",
        "description": "现场复核记录",
        "fault_type": "FLICKERING",
        "manual_note": "人工核验发现频闪",
    }
    updated = await api_client.patch(
        f"/api/v1/tickets/{ticket_id}",
        json=changes,
        headers={**inspector, "X-Request-Id": str(request_id)},
    )
    assert updated.status_code == 200, updated.text
    assert updated.headers["X-Request-Id"] == str(request_id)
    assert updated.json()["title"] == changes["title"]
    assert updated.json()["description"] == changes["description"]
    assert updated.json()["fault_type"] == changes["fault_type"]
    assert updated.json()["report_source"] == "MANUAL_INSPECT"

    async with AsyncSession(async_engine) as observer:
        actor = (
            await observer.scalars(
                select(Account).where(Account.username == "inspector1")
            )
        ).one()
        audit = (
            await observer.scalars(
                select(AuditLog).where(
                    AuditLog.request_id == request_id,
                    AuditLog.action == "TICKET_DRAFT_UPDATED",
                )
            )
        ).one()
        assert (audit.ticket_id, audit.resource_type, audit.resource_id) == (
            ticket_id,
            "FAULT_TICKET",
            ticket_id,
        )
        assert (
            audit.actor_account_id,
            audit.actor_username,
            audit.actor_role_code,
        ) == (
            actor.id,
            actor.username,
            "INSPECTOR",
        )
        assert audit.business_snapshot_json == {
            "previous_fault_type": draft["ticket"]["fault_type"],
            "fault_type": changes["fault_type"],
            "changes": changes,
            "raw_request_id": str(request_id),
        }


async def test_cancel_modified_ai_draft_preserves_unconfirmed_state(
    api_client: AsyncClient, async_engine: AsyncEngine
) -> None:
    inspector = await auth_headers_for(api_client, "inspector1")
    point_id = await _point_id(api_client, inspector, "SL-ZZ-JS-0001")
    draft = await _two_evidence_draft(api_client, inspector, point_id)
    ticket_id = int(draft["ticket"]["id"])
    edited = await api_client.patch(
        f"/api/v1/tickets/{ticket_id}",
        json={"fault_type": "FLICKERING", "manual_note": "人工核验发现频闪"},
        headers=inspector,
    )
    assert edited.status_code == 200
    assert edited.json()["report_source"] == "MANUAL_INSPECT"
    cancelled = await api_client.post(
        f"/api/v1/tickets/{ticket_id}/cancel",
        json={"cancel_reason": "现场复核撤销"},
        headers=await ticket_operation_headers(
            api_client, inspector, ticket_id, "cancel"
        ),
    )
    assert cancelled.status_code == 200
    async with AsyncSession(async_engine) as session:
        stored = await session.get(FaultTicket, ticket_id)
        assert stored is not None and stored.status == "CANCELLED"
        assert stored.report_source == "MANUAL_INSPECT"
        assert stored.confirmed_by_inspector is False
        assert stored.confirmed_at is None
        assert stored.confirmed_by_inspector_id is None
    manual = await _create_manual_ticket(api_client, inspector)
    manual_id = int(manual["id"])
    cancelled_manual = await api_client.post(
        f"/api/v1/tickets/{manual_id}/cancel",
        json={"cancel_reason": "现场复核撤销"},
        headers=await ticket_operation_headers(
            api_client, inspector, manual_id, "cancel"
        ),
    )
    assert cancelled_manual.status_code == 200
    async with AsyncSession(async_engine) as session:
        stored = await session.get(FaultTicket, manual_id)
        assert stored is not None and stored.status == "CANCELLED"
        assert stored.confirmed_by_inspector is True
        assert stored.confirmed_at is not None
        assert stored.confirmed_by_inspector_id is not None


async def test_confirm_ai_candidate_records_manual_priority_override(
    api_client: AsyncClient, async_engine: AsyncEngine
) -> None:
    inspector = await auth_headers_for(api_client, "inspector1")
    point_id = await _point_id(api_client, inspector, "SL-ZZ-JS-0001")
    draft = await _two_evidence_draft(api_client, inspector, point_id)
    ticket_id = int(draft["ticket"]["id"])
    decisions = [
        {
            "evidence_id": ev["id"],
            "candidate_id": candidate["candidate_id"],
            "decision": "confirmed",
        }
        for ev in draft["evidences"]
        for candidate in _fault_cands(ev)
    ]
    response = await api_client.post(
        f"/api/v1/tickets/{ticket_id}/confirm",
        json={
            "fault_type": "OCCLUDED",
            "candidate_decisions": decisions,
            "priority_override": "P1",
            "manual_note": "现场人工提高优先级",
            "title": "已确认人工复核",
            "description": "现场补充情况",
        },
        headers=await ticket_operation_headers(
            api_client, inspector, ticket_id, "confirm"
        ),
    )
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "PENDING_DISPATCH"
    assert response.json()["priority"] == "P1"
    assert response.json()["title"] == "已确认人工复核"
    async with AsyncSession(async_engine) as session:
        ticket = await session.get(FaultTicket, ticket_id)
        assert ticket is not None and ticket.grading_snapshot_json is not None
        assert ticket.grading_snapshot_json["manual_override"] is True
        assert ticket.grading_snapshot_json["override_reason"] == "现场人工提高优先级"
        assert ticket.description == "现场补充情况"


async def test_manual_ticket_multipart_rejects_invalid_evidence_fields_atomically(
    api_client: AsyncClient, async_engine: AsyncEngine
) -> None:
    inspector = await auth_headers_for(api_client, "inspector1")
    point_id = await _point_id(api_client, inspector, "SL-ZZ-JS-0001")
    img = make_static_image("JPEG")
    base = {
        "lighting_point_id": str(point_id),
        "fault_type": "LAMP_OUT",
        "title": "拒绝非法证据",
    }
    for field, value in (
        ("evidence_ids", "[0]"),
        ("evidence_ids", "[true]"),
        ("evidence_ids", "[not-json]"),
        ("candidate_decisions", "not-json"),
    ):
        key = new_idem_key("cov-invalid-upload")
        response = await api_client.post(
            "/api/v1/tickets",
            data={**base, field: value},
            files={"files": ("image.jpg", img, "image/jpeg")},
            headers={**inspector, "Idempotency-Key": key},
        )
        assert response.status_code == 422, response.text
        assert response.json()["error"]["code"] == "VALIDATION_ERROR"
        async with AsyncSession(async_engine) as session:
            assert (
                await session.scalar(
                    select(FaultTicket).where(FaultTicket.title == base["title"])
                )
                is None
            )
            assert (
                await session.scalar(
                    select(AuditLog).where(AuditLog.idempotency_key == key)
                )
                is None
            )


async def test_other_technician_cannot_operate_assigned_dispatch(
    api_client: AsyncClient, async_engine: AsyncEngine
) -> None:
    admin = await auth_headers_for(api_client, "admin")
    inspector = await auth_headers_for(api_client, "inspector1")
    owner = await auth_headers_for(api_client, "tech1")
    other = await auth_headers_for(api_client, "tech2")
    ticket = await _create_manual_ticket(api_client, inspector)
    ticket_id = int(ticket["id"])
    dispatch = await _dispatch_to_tech1(api_client, admin, ticket_id)
    dispatch_id = int(dispatch["id"])
    async with AsyncSession(async_engine) as session:
        before = await session.scalar(select(func.coalesce(func.max(AuditLog.id), 0)))
        assert before is not None
    for action, payload in (
        ("accept", None),
        ("reject", {"reject_reason": "无法处理"}),
    ):
        response = await api_client.post(
            f"/api/v1/dispatches/{dispatch_id}/{action}",
            json=payload,
            headers={**other, "Idempotency-Key": new_idem_key("cov-wrong-tech")},
        )
        assert response.status_code == 403, response.text
        assert response.json()["error"]["code"] == "FORBIDDEN_ROLE"
    accept_key = new_idem_key("cov-owner-accept")
    accepted = await api_client.post(
        f"/api/v1/dispatches/{dispatch_id}/accept",
        headers={**owner, "Idempotency-Key": accept_key},
    )
    assert accepted.status_code == 200, accepted.text
    denied = await api_client.post(
        f"/api/v1/dispatches/{dispatch_id}/escalate",
        json={"escalate_reason": "超出职责"},
        headers=other,
    )
    assert (
        denied.status_code == 403 and denied.json()["error"]["code"] == "FORBIDDEN_ROLE"
    )
    async with AsyncSession(async_engine) as session:
        saved_ticket = await session.get(FaultTicket, ticket_id)
        saved_dispatch = await session.get(DispatchRecord, dispatch_id)
        assert saved_ticket is not None and saved_ticket.status == "IN_REPAIR"
        assert saved_dispatch is not None and saved_dispatch.status == "ACCEPTED"
        rows = (
            await session.scalars(
                select(AuditLog).where(
                    AuditLog.ticket_id == ticket_id, AuditLog.id > before
                )
            )
        ).all()
        assert len(rows) == 2
        assert all(
            str(row.request_id) == accepted.headers["X-Request-Id"] for row in rows
        )
        assert {
            (row.resource_type, row.resource_id, row.action, row.idempotency_key)
            for row in rows
        } == {
            ("DISPATCH", dispatch_id, "DISPATCH_ACCEPTED", accept_key),
            ("FAULT_TICKET", ticket_id, "DISPATCH_ACCEPTED", None),
        }


async def test_dispatch_accept_rechecks_revoked_scope_and_allows_retry(
    api_client: AsyncClient, async_engine: AsyncEngine
) -> None:
    admin = await auth_headers_for(api_client, "admin")
    inspector = await auth_headers_for(api_client, "inspector1")
    technician = await auth_headers_for(api_client, "tech1")
    ticket = await _create_manual_ticket(api_client, inspector)
    ticket_id = int(ticket["id"])
    dispatch = await _dispatch_to_tech1(api_client, admin, ticket_id)
    dispatch_id = int(dispatch["id"])
    async with AsyncSession(async_engine) as session, session.begin():
        scope = await session.get(
            ScopeAuthorization, int(dispatch["scope_authorization_id"])
        )
        assert scope is not None
        scope.is_active = False
    key = new_idem_key("cov-revoked")
    headers = {**technician, "Idempotency-Key": key}
    denied = await api_client.post(
        f"/api/v1/dispatches/{dispatch_id}/accept", headers=headers
    )
    assert (
        denied.status_code == 403
        and denied.json()["error"]["code"] == "FORBIDDEN_REGION_SCOPE"
    )
    async with AsyncSession(async_engine) as session, session.begin():
        current_ticket = await session.get(FaultTicket, ticket_id)
        current_dispatch = await session.get(DispatchRecord, dispatch_id)
        assert current_ticket is not None and current_ticket.status == "DISPATCHED"
        assert (
            current_dispatch is not None and current_dispatch.status == "PENDING_ACCEPT"
        )
        assert (
            await session.scalar(
                select(AuditLog).where(AuditLog.idempotency_key == key)
            )
            is None
        )
        scope = await session.get(
            ScopeAuthorization, int(dispatch["scope_authorization_id"])
        )
        assert scope is not None
        scope.is_active = True
    accepted = await api_client.post(
        f"/api/v1/dispatches/{dispatch_id}/accept", headers=headers
    )
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["status"] == "ACCEPTED"


@pytest.mark.parametrize("resolution", ["SPECIAL_CLOSE", "TERMINATE_CANCEL"])
async def test_manual_review_resolves_active_rework_and_checks_evidence_ownership(
    api_client: AsyncClient, async_engine: AsyncEngine, resolution: str
) -> None:
    admin = await auth_headers_for(api_client, "admin")
    inspector = await auth_headers_for(api_client, "inspector1")
    technician = await auth_headers_for(api_client, "tech1")
    ticket = await _create_manual_ticket(api_client, inspector)
    ticket_id = int(ticket["id"])
    rework_id = 0
    for cycle in range(3):
        dispatch = await _dispatch_to_tech1(api_client, admin, ticket_id)
        await _accept_and_complete(api_client, technician, int(dispatch["id"]))
        rejected = await api_client.post(
            f"/api/v1/tickets/{ticket_id}/acceptance",
            json={"decision": "REJECTED", "comment": f"第{cycle + 1}次验收仍不合格"},
            headers=await ticket_operation_headers(
                api_client, inspector, ticket_id, "acceptance"
            ),
        )
        assert rejected.status_code == 200, rejected.text
        rework_id = int(rejected.json()["rework_order"]["id"])
    assert rejected.json()["ticket"]["status"] == "MANUAL_REVIEW"
    assert rejected.json()["rework_order"]["status"] == "IN_MANUAL_REVIEW"
    payload: dict[str, Any] = {
        "resolution": resolution,
        "reason": "现场复核后执行人工裁决处理",
    }
    headers = await ticket_operation_headers(
        api_client, admin, ticket_id, "review_resolve"
    )
    key = headers["Idempotency-Key"]
    if resolution == "SPECIAL_CLOSE":
        other_ticket = await _create_manual_ticket(
            api_client, inspector, fault_type="OCCLUDED"
        )

        async def upload(to_ticket_id: int, headers: dict[str, str]) -> int:
            response = await api_client.post(
                f"/api/v1/tickets/{to_ticket_id}/evidences",
                data={"evidence_type": "INSPECTION_PHOTO"},
                files={
                    "files": ("evidence.jpg", make_static_image("JPEG"), "image/jpeg")
                },
                headers=headers,
            )
            assert response.status_code == 201, response.text
            return int(response.json()[0]["id"])

        denied_upload = await api_client.post(
            f"/api/v1/tickets/{ticket_id}/evidences",
            data={"evidence_type": "INSPECTION_PHOTO"},
            files={"files": ("evidence.jpg", make_static_image("JPEG"), "image/jpeg")},
            headers=inspector,
        )
        assert denied_upload.status_code == 403
        assert denied_upload.json()["error"]["code"] == "FORBIDDEN_ROLE"
        assert denied_upload.json()["error"]["details"] == {
            "evidence_type": "INSPECTION_PHOTO",
            "status": "MANUAL_REVIEW",
        }
        foreign_evidence = await upload(int(other_ticket["id"]), inspector)
        payload.update(
            {
                "urged_at": datetime.now(UTC).isoformat(),
                "urged_unit": "市政维修单位",
                "urge_evidence_ids": [foreign_evidence],
            }
        )
        denied = await api_client.post(
            f"/api/v1/tickets/{ticket_id}/review-resolve",
            json=payload,
            headers=headers,
        )
        assert (
            denied.status_code == 422
            and denied.json()["error"]["code"] == "VALIDATION_ERROR"
        )
        async with AsyncSession(async_engine) as session:
            current = await session.get(ReworkOrder, rework_id)
            assert current is not None and current.status == "IN_MANUAL_REVIEW"
            assert (
                await session.scalar(
                    select(AuditLog).where(AuditLog.idempotency_key == key)
                )
                is None
            )
        payload["urge_evidence_ids"] = [await upload(ticket_id, admin)]
    resolved = await api_client.post(
        f"/api/v1/tickets/{ticket_id}/review-resolve",
        json=payload,
        headers=headers,
    )
    assert resolved.status_code == 200, resolved.text
    assert resolved.json()["status"] == (
        "CLOSED" if resolution == "SPECIAL_CLOSE" else "CANCELLED"
    )
    async with AsyncSession(async_engine) as session:
        current = await session.get(ReworkOrder, rework_id)
        assert current is not None
        assert current.status == (
            "CLOSED_BY_REVIEW" if resolution == "SPECIAL_CLOSE" else "CANCELLED"
        )


async def test_ai_candidate_region_and_asset_authorization_boundaries(
    api_client: AsyncClient, async_engine: AsyncEngine
) -> None:
    inspector = await auth_headers_for(api_client, "inspector1")
    admin = await auth_headers_for(api_client, "admin")
    async with AsyncSession(async_engine) as session:
        point = await session.scalar(
            select(LightingPoint).where(LightingPoint.point_code == "SL-ZZ-JS-0001")
        )
        foreign_point = await session.scalar(
            select(LightingPoint).where(LightingPoint.point_code == "SL-ZZ-ZD-0001")
        )
        actor = await session.scalar(
            select(Account).where(Account.username == "inspector1")
        )
        assert point is not None and foreign_point is not None and actor is not None
        foreign_asset = await session.scalar(
            select(FacilityAsset).where(
                FacilityAsset.lighting_point_id == foreign_point.id
            )
        )
        assert foreign_asset is not None
        point_id, region_id, foreign_region = (
            point.id,
            point.region_id,
            foreign_point.region_id,
        )
        asset_id, actor_id = foreign_asset.id, actor.id
    image = make_night_normal_lit_png()
    for form, headers, expected_status, expected_code, message in (
        (
            {"lighting_point_id": "999999999"},
            inspector,
            404,
            "RESOURCE_NOT_FOUND",
            "照明点位不存在",
        ),
        (
            {"region_id": "999999999"},
            inspector,
            404,
            "RESOURCE_NOT_FOUND",
            "运维区域不存在",
        ),
        (
            {"lighting_point_id": str(point_id), "region_id": str(foreign_region)},
            inspector,
            422,
            "VALIDATION_ERROR",
            "传入 region_id 与点位所属区域不一致",
        ),
        (
            {"facility_asset_id": str(asset_id)},
            inspector,
            403,
            "FORBIDDEN_REGION_SCOPE",
            "",
        ),
        (
            {"lighting_point_id": str(point_id), "facility_asset_id": str(asset_id)},
            admin,
            422,
            "VALIDATION_ERROR",
            "设施资产不属于指定照明点位",
        ),
        (
            {"region_id": str(region_id), "facility_asset_id": str(asset_id)},
            admin,
            422,
            "VALIDATION_ERROR",
            "传入 region_id 与点位所属区域不一致",
        ),
    ):
        key = new_idem_key("cov-ai-scope")
        response = await api_client.post(
            "/api/v1/tickets/ai-candidates",
            data={**form, "scene_lighting_hint": "night"},
            files={"files": ("normal.png", image, "image/png")},
            headers={**headers, "Idempotency-Key": key},
        )
        assert response.status_code == expected_status, response.text
        error = response.json()["error"]
        assert error["code"] == expected_code
        if message:
            assert error["message"] == message
        else:
            assert error["details"]["region_id"] == foreign_region
            assert error["details"]["required_scope"] == "INSPECT"
        async with AsyncSession(async_engine) as session:
            assert await session.scalar(select(FaultEvidence.id)) is None
            assert await session.scalar(select(FaultTicket.id)) is None
            assert (
                await session.scalar(
                    select(AuditLog.id).where(AuditLog.idempotency_key == key)
                )
                is None
            )
    for form in ({"region_id": str(region_id)}, {}):
        response = await api_client.post(
            "/api/v1/tickets/ai-candidates",
            data={**form, "scene_lighting_hint": "night"},
            files={"files": ("normal.png", image, "image/png")},
            headers={**inspector, "Idempotency-Key": new_idem_key("cov-ai-valid")},
        )
        assert response.status_code == 200, response.text
        assert response.json()["ticket"] is None
        assert len(response.json()["evidences"]) == 1
    async with AsyncSession(async_engine) as session, session.begin():
        await session.execute(
            update(ScopeAuthorization)
            .where(ScopeAuthorization.account_id == actor_id)
            .values(is_active=False)
        )
    denied = await api_client.post(
        "/api/v1/tickets/ai-candidates",
        data={"scene_lighting_hint": "night"},
        files={"files": ("normal.png", image, "image/png")},
        headers={**inspector, "Idempotency-Key": new_idem_key("cov-ai-no-scope")},
    )
    assert (
        denied.status_code == 403
        and denied.json()["error"]["code"] == "FORBIDDEN_REGION_SCOPE"
    )
    async with AsyncSession(async_engine) as session:
        assert (
            await session.scalar(select(func.count()).select_from(FaultEvidence)) == 2
        )
        assert await session.scalar(select(FaultTicket.id)) is None


async def test_acceptance_evidence_ids_are_validated_and_scoped(
    api_client: AsyncClient, async_engine: AsyncEngine
) -> None:
    admin = await auth_headers_for(api_client, "admin")
    inspector = await auth_headers_for(api_client, "inspector1")
    technician = await auth_headers_for(api_client, "tech1")
    ticket = await _create_manual_ticket(api_client, inspector)
    other = await _create_manual_ticket(api_client, inspector, fault_type="OCCLUDED")
    ticket_id, other_id = int(ticket["id"]), int(other["id"])

    async def upload(target_id: int) -> int:
        response = await api_client.post(
            f"/api/v1/tickets/{target_id}/evidences",
            data={"evidence_type": "INSPECTION_PHOTO"},
            files={"files": ("photo.jpg", make_static_image("JPEG"), "image/jpeg")},
            headers=inspector,
        )
        assert response.status_code == 201
        return int(response.json()[0]["id"])

    own = await upload(ticket_id)
    foreign = await upload(other_id)
    dispatch = await _dispatch_to_tech1(api_client, admin, ticket_id)
    await _accept_and_complete(api_client, technician, int(dispatch["id"]))
    async with AsyncSession(async_engine) as session:
        max_id = await session.scalar(select(func.max(FaultEvidence.id)))
    assert max_id is not None
    for evidence_ids in ([0], [-1], [own, own], [max_id + 1000], [foreign]):
        headers = await ticket_operation_headers(
            api_client, inspector, ticket_id, "acceptance"
        )
        key = headers["Idempotency-Key"]
        response = await api_client.post(
            f"/api/v1/tickets/{ticket_id}/acceptance",
            json={"decision": "APPROVED", "evidence_ids": evidence_ids},
            headers=headers,
        )
        assert response.status_code == 422
        async with AsyncSession(async_engine) as session:
            stored = await session.get(FaultTicket, ticket_id)
            assert stored is not None and stored.status == "PENDING_ACCEPTANCE"
            assert (
                await session.scalar(
                    select(AcceptanceRecord.id).where(
                        AcceptanceRecord.ticket_id == ticket_id
                    )
                )
                is None
            )
            assert (
                await session.scalar(
                    select(AuditLog.id).where(AuditLog.idempotency_key == key)
                )
                is None
            )
    accepted = await api_client.post(
        f"/api/v1/tickets/{ticket_id}/acceptance",
        json={"decision": "APPROVED", "evidence_ids": [own]},
        headers=await ticket_operation_headers(
            api_client, inspector, ticket_id, "acceptance"
        ),
    )
    assert accepted.status_code == 200


async def test_acceptance_failure_after_flush_rolls_back_all_effects(
    api_client: AsyncClient, async_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    admin = await auth_headers_for(api_client, "admin")
    inspector = await auth_headers_for(api_client, "inspector1")
    technician = await auth_headers_for(api_client, "tech1")
    ticket = await _create_manual_ticket(api_client, inspector)
    ticket_id = int(ticket["id"])
    dispatch = await _dispatch_to_tech1(api_client, admin, ticket_id)
    await _accept_and_complete(api_client, technician, int(dispatch["id"]))

    async with AsyncSession(async_engine) as session:
        audit_count = await session.scalar(
            select(func.count())
            .select_from(AuditLog)
            .where(AuditLog.ticket_id == ticket_id)
        )
        notification_count = await session.scalar(
            select(func.count())
            .select_from(NotificationTask)
            .where(NotificationTask.related_ticket_id == ticket_id)
        )

    async def fail_transition(*args: object, **kwargs: object) -> None:
        raise RuntimeError("injected after acceptance flush")

    monkeypatch.setattr(rework_service, "transition_ticket", fail_transition)
    headers = await ticket_operation_headers(
        api_client, inspector, ticket_id, "acceptance"
    )
    key = headers["Idempotency-Key"]
    with pytest.raises(RuntimeError, match="injected after acceptance flush"):
        await api_client.post(
            f"/api/v1/tickets/{ticket_id}/acceptance",
            json={"decision": "REJECTED", "comment": "演示驳回"},
            headers=headers,
        )

    async with AsyncSession(async_engine) as session:
        assert (
            await session.scalar(
                select(AuditLog).where(AuditLog.idempotency_key == key)
            )
            is None
        )
        stored = await session.get(FaultTicket, ticket_id)
        assert (
            stored is not None
            and stored.status == "PENDING_ACCEPTANCE"
            and stored.rework_count == 0
        )
        assert (
            await session.scalar(
                select(func.count())
                .select_from(AcceptanceRecord)
                .where(AcceptanceRecord.ticket_id == ticket_id)
            )
            == 0
        )
        assert (
            await session.scalar(
                select(func.count())
                .select_from(ReworkOrder)
                .where(ReworkOrder.ticket_id == ticket_id)
            )
            == 0
        )
        assert (
            await session.scalar(
                select(func.count())
                .select_from(AuditLog)
                .where(AuditLog.ticket_id == ticket_id)
            )
            == audit_count
        )
        assert (
            await session.scalar(
                select(func.count())
                .select_from(NotificationTask)
                .where(NotificationTask.related_ticket_id == ticket_id)
            )
            == notification_count
        )

    monkeypatch.setattr(rework_service, "transition_ticket", transition_ticket)
    retried = await api_client.post(
        f"/api/v1/tickets/{ticket_id}/acceptance",
        json={"decision": "REJECTED", "comment": "演示驳回"},
        headers=headers,
    )
    assert retried.status_code == 200, retried.text
    assert retried.json()["ticket"]["status"] == "REWORK_PENDING_DISPATCH"


async def test_competing_acceptance_decisions_have_one_winner(
    api_client: AsyncClient, async_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    admin = await auth_headers_for(api_client, "admin")
    inspector = await auth_headers_for(api_client, "inspector1")
    technician = await auth_headers_for(api_client, "tech1")
    ticket = await _create_manual_ticket(api_client, inspector)
    ticket_id = int(ticket["id"])
    dispatch = await _dispatch_to_tech1(api_client, admin, ticket_id)
    await _accept_and_complete(api_client, technician, int(dispatch["id"]))

    first_headers = await ticket_operation_headers(
        api_client, inspector, ticket_id, "acceptance"
    )
    second_headers = await ticket_operation_headers(
        api_client, inspector, ticket_id, "acceptance"
    )
    generation = int(first_headers["X-Operation-Generation"])
    assert int(second_headers["X-Operation-Generation"]) == generation
    assert first_headers["Idempotency-Key"] != second_headers["Idempotency-Key"]
    path = f"/api/v1/tickets/{ticket_id}/acceptance"
    approve = {"decision": "APPROVED", "comment": "并发验收通过"}
    reject = {"decision": "REJECTED", "comment": "并发验收驳回"}

    ready = asyncio.Event()
    release = asyncio.Event()
    advance = operation_fence.advance_generation

    async def pause_before_commit(
        session: AsyncSession, identity: OperationIdentity
    ) -> None:
        await advance(session, identity)
        await session.flush()
        ready.set()
        await release.wait()

    monkeypatch.setattr(operation_fence, "advance_generation", pause_before_commit)
    async with asyncio.timeout(20), asyncio.TaskGroup() as group:
        first = group.create_task(
            api_client.post(path, json=approve, headers=first_headers)
        )
        try:
            await ready.wait()
            async with AsyncSession(async_engine) as observer:
                stored = await observer.get(FaultTicket, ticket_id)
                assert stored is not None and stored.status == "PENDING_ACCEPTANCE"
                with pytest.raises(DBAPIError) as lock_error:
                    await observer.scalar(
                        select(FaultTicket.id)
                        .where(FaultTicket.id == ticket_id)
                        .with_for_update(nowait=True)
                    )
                assert getattr(lock_error.value.orig, "sqlstate", None) == "55P03"
            second = await api_client.post(path, json=reject, headers=second_headers)
            assert second.status_code == 409, second.text
            assert second.json()["error"]["code"] == "OPERATION_BUSY"
            assert not first.done()
        finally:
            release.set()

    winner = first.result()
    assert winner.status_code == 200, winner.text
    assert winner.json()["decision"] == "APPROVED"
    assert winner.json()["ticket"]["status"] == "CLOSED"

    replay = await api_client.post(path, json=approve, headers=first_headers)
    assert replay.status_code == 200, replay.text
    assert replay.headers["X-Idempotent-Replay"] == "true"
    assert replay.json() == winner.json()

    stale = await api_client.post(path, json=reject, headers=second_headers)
    assert stale.status_code == 409, stale.text
    assert stale.json()["error"]["code"] == "OPERATION_FENCED"
    retry_headers = await ticket_operation_headers(
        api_client, inspector, ticket_id, "acceptance"
    )
    assert int(retry_headers["X-Operation-Generation"]) == generation + 1
    retried = await api_client.post(path, json=reject, headers=retry_headers)
    assert retried.status_code == 422, retried.text
    assert retried.json()["error"]["code"] == "INVALID_STATE_TRANSITION"

    async with AsyncSession(async_engine) as session:
        acceptances = (
            await session.scalars(
                select(AcceptanceRecord).where(AcceptanceRecord.ticket_id == ticket_id)
            )
        ).all()
        assert len(acceptances) == 1
        assert acceptances[0].id == winner.json()["acceptance_id"]
        assert acceptances[0].decision == "APPROVED"
        assert (
            await session.scalar(
                select(ReworkOrder.id).where(ReworkOrder.ticket_id == ticket_id)
            )
            is None
        )
        stored = await session.get(FaultTicket, ticket_id)
        assert (
            stored is not None
            and stored.status == "CLOSED"
            and stored.rework_count == 0
        )
        audits = (
            await session.scalars(
                select(AuditLog).where(
                    AuditLog.ticket_id == ticket_id, AuditLog.path == path
                )
            )
        ).all()
        assert len(audits) == 2
        assert all(
            str(row.request_id) == winner.headers["X-Request-Id"] for row in audits
        )
        assert {
            (row.resource_type, row.resource_id, row.action, row.idempotency_key)
            for row in audits
        } == {
            (
                "ACCEPTANCE",
                acceptances[0].id,
                "ACCEPTANCE_APPROVED",
                first_headers["Idempotency-Key"],
            ),
            ("FAULT_TICKET", ticket_id, "ACCEPTANCE_APPROVED", None),
        }
        notices = await session.scalars(
            select(NotificationTask.event_type)
            .where(
                NotificationTask.related_ticket_id == ticket_id,
                NotificationTask.event_type.in_(
                    ["ACCEPTANCE_APPROVED", "ACCEPTANCE_REJECTED", "TICKET_CLOSED"]
                ),
            )
            .order_by(NotificationTask.event_type)
        )
        assert list(notices) == [
            "ACCEPTANCE_APPROVED",
            "TICKET_CLOSED",
            "TICKET_CLOSED",
        ]


async def test_completion_failure_after_material_flush_rolls_back(
    api_client: AsyncClient, async_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    admin = await auth_headers_for(api_client, "admin")
    inspector = await auth_headers_for(api_client, "inspector1")
    technician = await auth_headers_for(api_client, "tech1")
    ticket = await _create_manual_ticket(api_client, inspector)
    ticket_id = int(ticket["id"])
    dispatch = await _dispatch_to_tech1(api_client, admin, ticket_id)
    dispatch_id = int(dispatch["id"])
    accepted = await api_client.post(
        f"/api/v1/dispatches/{dispatch_id}/accept",
        headers={**technician, "Idempotency-Key": new_idem_key("cov-start")},
    )
    assert accepted.status_code == 200, accepted.text
    async with AsyncSession(async_engine) as session:
        audit_count = await session.scalar(
            select(func.count())
            .select_from(AuditLog)
            .where(AuditLog.ticket_id == ticket_id)
        )
        notification_count = await session.scalar(
            select(func.count())
            .select_from(NotificationTask)
            .where(NotificationTask.related_ticket_id == ticket_id)
        )
    now = datetime.now(UTC)
    payload = CompleteRepairIn.model_validate(
        {
            **SAFETY_OK,
            "arrived_at": now,
            "repair_summary": "完成更换",
            "materials": [
                {
                    "material_code": "TEST-COV",
                    "material_name": "驱动器",
                    "quantity": 1,
                    "unit": "PCS",
                }
            ],
        }
    )

    async def fail_transition(*args: object, **kwargs: object) -> None:
        raise RuntimeError("injected after material flush")

    monkeypatch.setattr(dispatch_service, "transition_ticket", fail_transition)
    key = new_idem_key("cov-fail-complete")
    with pytest.raises(RuntimeError, match="injected after material flush"):
        await api_client.post(
            f"/api/v1/dispatches/{dispatch_id}/complete",
            json=payload.model_dump(mode="json"),
            headers={**technician, "Idempotency-Key": key},
        )
    async with AsyncSession(async_engine) as session:
        stored = await session.get(FaultTicket, ticket_id)
        stored_dispatch = await session.get(DispatchRecord, dispatch_id)
        assert (
            await session.scalar(
                select(AuditLog).where(AuditLog.idempotency_key == key)
            )
            is None
        )
        assert stored is not None and stored.status == "IN_REPAIR"
        assert stored_dispatch is not None and stored_dispatch.status == "ACCEPTED"
        assert (
            await session.scalar(
                select(func.count())
                .select_from(RepairProcess)
                .where(RepairProcess.ticket_id == ticket_id)
            )
            == 0
        )
        assert (
            await session.scalar(
                select(func.count())
                .select_from(MaterialUsage)
                .where(MaterialUsage.ticket_id == ticket_id)
            )
            == 0
        )
        assert (
            await session.scalar(
                select(func.count())
                .select_from(AuditLog)
                .where(AuditLog.ticket_id == ticket_id)
            )
            == audit_count
        )
        assert (
            await session.scalar(
                select(func.count())
                .select_from(NotificationTask)
                .where(NotificationTask.related_ticket_id == ticket_id)
            )
            == notification_count
        )


async def test_sla_rechecks_deadline_after_candidate_lookup(
    api_client: AsyncClient, async_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    admin = await auth_headers_for(api_client, "admin")
    inspector = await auth_headers_for(api_client, "inspector1")
    ticket = await _create_manual_ticket(api_client, inspector)
    ticket_id = int(ticket["id"])
    dispatch = await _dispatch_to_tech1(api_client, admin, ticket_id)
    dispatch_id = int(dispatch["id"])
    now = datetime.now(UTC)
    async with AsyncSession(async_engine) as session, session.begin():
        await session.execute(
            update(DispatchRecord)
            .where(DispatchRecord.id == dispatch_id)
            .values(accept_deadline_at=now - timedelta(seconds=1))
        )
    async with AsyncSession(async_engine) as scan_session:
        original = scan_session.scalars
        intercepted = False

        async def intercept(statement: Any, *args: Any, **kwargs: Any) -> Any:
            nonlocal intercepted
            result = await original(statement, *args, **kwargs)
            sql = str(statement)
            if (
                not intercepted
                and "SELECT dispatch_records.id" in sql
                and "accept_deadline_at" in sql
            ):
                intercepted = True
                async with AsyncSession(async_engine) as competing, competing.begin():
                    await competing.execute(
                        update(DispatchRecord)
                        .where(DispatchRecord.id == dispatch_id)
                        .values(accept_deadline_at=now + timedelta(hours=1))
                    )
            return result

        monkeypatch.setattr(scan_session, "scalars", intercept)
        async with scan_session.begin():
            result = await run_sla_scan(scan_session, now=now)
        assert intercepted
        assert result["timeout_reassigned"] == 0
    async with AsyncSession(async_engine) as session:
        stored = await session.get(DispatchRecord, dispatch_id)
        stored_ticket = await session.get(FaultTicket, ticket_id)
        assert stored is not None and stored.status == "PENDING_ACCEPT"
        assert stored_ticket is not None and stored_ticket.status == "DISPATCHED"


async def test_sla_rechecks_after_http_accept_holds_row_lock(
    api_client: AsyncClient, async_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tomori.services.state_machine import transition_dispatch

    admin = await auth_headers_for(api_client, "admin")
    inspector = await auth_headers_for(api_client, "inspector1")
    technician = await auth_headers_for(api_client, "tech1")
    ticket = await _create_manual_ticket(api_client, inspector)
    ticket_id = int(ticket["id"])
    dispatch = await _dispatch_to_tech1(api_client, admin, ticket_id)
    dispatch_id = int(dispatch["id"])
    retry_ticket = await _create_manual_ticket(
        api_client, inspector, fault_type="OTHER"
    )
    retry_ticket_id = int(retry_ticket["id"])
    retry_dispatch = await _dispatch_to_tech1(
        api_client, admin, retry_ticket_id, username="tech2"
    )
    retry_dispatch_id = int(retry_dispatch["id"])
    locked = asyncio.Event()
    release = asyncio.Event()

    async def pause_after_accept(*args: Any, **kwargs: Any) -> Any:
        result = await transition_dispatch(*args, **kwargs)
        if kwargs.get("action") == "DISPATCH_ACCEPTED":
            locked.set()
            await asyncio.wait_for(release.wait(), timeout=20)
        return result

    monkeypatch.setattr(dispatch_service, "transition_dispatch", pause_after_accept)

    async def scan() -> dict[str, int]:
        async with AsyncSession(async_engine) as session, session.begin():
            return await run_sla_scan(
                session, now=datetime.now(UTC) + timedelta(days=3)
            )

    async def assert_effects(
        current_ticket_id: int,
        current_dispatch_id: int,
        ticket_status: str,
        dispatch_status: str,
        timed_out: bool,
    ) -> None:
        async with AsyncSession(async_engine) as session:
            stored_dispatch = await session.get(DispatchRecord, current_dispatch_id)
            stored_ticket = await session.get(FaultTicket, current_ticket_id)
            assert (
                stored_dispatch is not None
                and stored_dispatch.status == dispatch_status
            )
            assert stored_ticket is not None and stored_ticket.status == ticket_status
            rows = (
                await session.scalars(
                    select(AuditLog).where(
                        AuditLog.ticket_id == current_ticket_id,
                        AuditLog.action == "DISPATCH_TIMEOUT_REASSIGNED",
                    )
                )
            ).all()
            if timed_out:
                assert len(rows) == 2
                assert rows[0].request_id == rows[1].request_id
                assert {
                    (r.resource_type, r.resource_id, r.idempotency_key) for r in rows
                } == {
                    ("DISPATCH", current_dispatch_id, None),
                    ("FAULT_TICKET", current_ticket_id, None),
                }
            else:
                assert not rows

    accept_task = asyncio.create_task(
        api_client.post(
            f"/api/v1/dispatches/{dispatch_id}/accept",
            headers={**technician, "Idempotency-Key": new_idem_key("cov-sla-accept")},
        )
    )
    try:
        await asyncio.wait_for(locked.wait(), timeout=10)
        async with AsyncSession(async_engine) as holder, holder.begin():
            held = await holder.scalar(
                select(FaultTicket)
                .where(FaultTicket.id == retry_ticket_id)
                .with_for_update()
            )
            assert held is not None and held.status == "DISPATCHED"
            first = await asyncio.wait_for(scan(), timeout=10)
            assert first["timeout_reassigned"] == 0
            await assert_effects(
                ticket_id, dispatch_id, "DISPATCHED", "PENDING_ACCEPT", False
            )
            await assert_effects(
                retry_ticket_id,
                retry_dispatch_id,
                "DISPATCHED",
                "PENDING_ACCEPT",
                False,
            )
            release.set()
            response = await asyncio.wait_for(accept_task, timeout=10)
            assert response.status_code == 200, response.text

        second = await asyncio.wait_for(scan(), timeout=10)
        assert second["timeout_reassigned"] == 1
        await assert_effects(ticket_id, dispatch_id, "IN_REPAIR", "ACCEPTED", False)
        await assert_effects(
            retry_ticket_id,
            retry_dispatch_id,
            "PENDING_DISPATCH",
            "TIMEOUT_REASSIGNED",
            True,
        )
    finally:
        release.set()
        if not accept_task.done():
            accept_task.cancel()
        done, pending = await asyncio.wait({accept_task}, timeout=10)
        for task in done:
            if not task.cancelled():
                task.exception()
        if pending:
            raise TimeoutError("accept task did not stop after cancellation")


async def test_repair_sla_skips_locked_manual_review_then_marks_on_rescan(
    api_client: AsyncClient, async_engine: AsyncEngine
) -> None:
    admin = await auth_headers_for(api_client, "admin")
    inspector = await auth_headers_for(api_client, "inspector1")
    technician = await auth_headers_for(api_client, "tech1")
    manual_ticket = await _create_manual_ticket(api_client, inspector)
    manual_id = int(manual_ticket["id"])
    for _ in range(3):
        dispatch = await _dispatch_to_tech1(api_client, admin, manual_id)
        rejected = await api_client.post(
            f"/api/v1/dispatches/{dispatch['id']}/reject",
            json={"reject_reason": "无法继续维修"},
            headers={**technician, "Idempotency-Key": new_idem_key("cov-sla-reject")},
        )
        assert rejected.status_code == 200, rejected.text
    manual_detail = await api_client.get(f"/api/v1/tickets/{manual_id}", headers=admin)
    assert manual_detail.status_code == 200
    assert manual_detail.json()["status"] == "MANUAL_REVIEW"

    other_ticket = await _create_manual_ticket(
        api_client, inspector, fault_type="OTHER"
    )
    other_id = int(other_ticket["id"])
    past = datetime.now(UTC) - timedelta(hours=49)
    async with AsyncSession(async_engine) as session, session.begin():
        await session.execute(
            update(FaultTicket)
            .where(FaultTicket.id.in_([manual_id, other_id]))
            .values(repair_deadline_at=past)
        )

    async def assert_effects(ticket_id: int, marked: bool) -> int:
        async with AsyncSession(async_engine) as observer:
            ticket = await observer.get(FaultTicket, ticket_id)
            assert ticket is not None
            assert ticket.status == (
                "MANUAL_REVIEW" if ticket_id == manual_id else "PENDING_DISPATCH"
            )
            assert ticket.is_sla_overdue is marked
            assert ticket.overdue_stage == ("REPAIR" if marked else None)
            assert (ticket.overdue_marked_at is not None) is marked
            audits = await observer.scalar(
                select(func.count())
                .select_from(AuditLog)
                .where(
                    AuditLog.ticket_id == ticket_id,
                    AuditLog.action == "SLA_TIMEOUT_MARKED",
                )
            )
            notifications = await observer.scalar(
                select(func.count())
                .select_from(NotificationTask)
                .where(
                    NotificationTask.related_ticket_id == ticket_id,
                    NotificationTask.event_type == "REPAIR_SLA_TIMEOUT",
                )
            )
            assert audits == int(marked)
            assert notifications is not None
            assert (notifications > 0) is marked
            return notifications

    async with AsyncSession(async_engine) as holder, holder.begin():
        locked = await holder.scalar(
            select(FaultTicket).where(FaultTicket.id == manual_id).with_for_update()
        )
        assert locked is not None and locked.status == "MANUAL_REVIEW"
        async with AsyncSession(async_engine) as contender:
            with pytest.raises(DBAPIError) as lock_error:
                await contender.scalar(
                    select(FaultTicket)
                    .where(FaultTicket.id == manual_id)
                    .with_for_update(nowait=True)
                )
            assert getattr(lock_error.value.orig, "sqlstate", None) == "55P03"
        first = await asyncio.wait_for(
            api_client.post("/api/v1/sla/scan", headers=admin), timeout=10
        )
        assert first.status_code == 200, first.text
        assert first.json()["marked_overdue"] == 1
        await assert_effects(manual_id, False)
        await assert_effects(other_id, True)

    second = await api_client.post("/api/v1/sla/scan", headers=admin)
    assert second.status_code == 200, second.text
    assert second.json()["marked_overdue"] == 1
    manual_notifications = await assert_effects(manual_id, True)
    other_notifications = await assert_effects(other_id, True)
    third = await api_client.post("/api/v1/sla/scan", headers=admin)
    assert third.status_code == 200, third.text
    assert third.json()["marked_overdue"] == 0
    assert await assert_effects(manual_id, True) == manual_notifications
    assert await assert_effects(other_id, True) == other_notifications
    print(
        "repair_sla_lock_sqlstate=55P03 "
        f"first={first.json()['marked_overdue']} "
        f"second={second.json()['marked_overdue']} "
        f"third={third.json()['marked_overdue']}"
    )


async def test_dispatch_during_claimed_notification_delivery(
    api_client: AsyncClient, async_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    admin = await auth_headers_for(api_client, "admin")
    inspector = await auth_headers_for(api_client, "inspector1")
    first_ticket = await _create_manual_ticket(api_client, inspector)
    first_id = int(first_ticket["id"])
    first_dispatch = await _dispatch_to_tech1(api_client, admin, first_id)
    tech_id = int(first_dispatch["technician_account_id"])
    second_ticket = await _create_manual_ticket(
        api_client, inspector, fault_type="OTHER"
    )
    second_id = int(second_ticket["id"])

    entered = asyncio.Event()
    release = asyncio.Event()
    dispatch_entered = asyncio.Event()
    dispatch_release = asyncio.Event()
    worker_pid: int | None = None
    dispatch_pid: int | None = None
    original_verify = dispatch_service.verify_technician_eligible

    async def pause_dispatch(session: AsyncSession, **kwargs: Any) -> Any:
        nonlocal dispatch_pid
        dispatch_pid = await session.scalar(text("SELECT pg_backend_pid()"))
        dispatch_entered.set()
        await dispatch_release.wait()
        return await original_verify(session, **kwargs)

    monkeypatch.setattr(dispatch_service, "verify_technician_eligible", pause_dispatch)

    async def dispatcher(task: NotificationTask) -> None:
        if (
            task.related_ticket_id == first_id
            and task.event_type == "TICKET_DISPATCHED"
        ):
            entered.set()
            await release.wait()

    async def worker() -> dict[str, int]:
        nonlocal worker_pid
        async with AsyncSession(async_engine) as session, session.begin():
            worker_pid = await session.scalar(text("SELECT pg_backend_pid()"))
            return await process_due_notifications_once(session, dispatcher=dispatcher)

    worker_task = asyncio.create_task(worker())
    dispatch_task: asyncio.Task[dict[str, Any]] | None = None
    try:
        await asyncio.wait_for(entered.wait(), timeout=10)
        assert worker_pid is not None
        async with AsyncSession(async_engine) as observer:
            with pytest.raises(DBAPIError) as notification_lock:
                await observer.scalar(
                    select(NotificationTask)
                    .where(
                        NotificationTask.related_ticket_id == first_id,
                        NotificationTask.event_type == "TICKET_DISPATCHED",
                    )
                    .with_for_update(nowait=True)
                )
            assert getattr(notification_lock.value.orig, "sqlstate", None) == "55P03"
        async with AsyncSession(async_engine) as observer, observer.begin():
            account = await observer.scalar(
                select(Account)
                .where(Account.id == tech_id)
                .with_for_update(nowait=True)
            )
            assert account is not None
        dispatch_task = asyncio.create_task(
            _dispatch_to_tech1(api_client, admin, second_id)
        )
        await asyncio.wait_for(dispatch_entered.wait(), timeout=10)
        assert dispatch_pid is not None and dispatch_pid != worker_pid
        async with AsyncSession(async_engine) as observer:
            with pytest.raises(DBAPIError) as same_ticket_notice_lock:
                await observer.scalar(
                    select(NotificationTask)
                    .where(
                        NotificationTask.related_ticket_id == second_id,
                        NotificationTask.event_type == "TICKET_CONFIRMED",
                    )
                    .with_for_update(nowait=True)
                )
            assert (
                getattr(same_ticket_notice_lock.value.orig, "sqlstate", None) == "55P03"
            )
        async with AsyncSession(async_engine) as observer:
            with pytest.raises(DBAPIError) as ticket_lock:
                await observer.scalar(
                    select(FaultTicket)
                    .where(FaultTicket.id == second_id)
                    .with_for_update(nowait=True)
                )
            assert getattr(ticket_lock.value.orig, "sqlstate", None) == "55P03"
        release.set()
        async with AsyncSession(async_engine) as observer:

            async def observe_worker_wait() -> tuple[str, list[int], str]:
                while True:
                    await observer.execute(text("SELECT pg_stat_clear_snapshot()"))
                    row = (
                        await observer.execute(
                            text(
                                "SELECT wait_event_type, pg_blocking_pids(pid), query "
                                "FROM pg_stat_activity WHERE pid = :pid"
                            ),
                            {"pid": worker_pid},
                        )
                    ).one()
                    if row[0] == "Lock" and dispatch_pid in row[1]:
                        return str(row[0]), list(row[1]), str(row[2])
                    await asyncio.sleep(0.02)

            wait_type, blockers, waiting_sql = await asyncio.wait_for(
                observe_worker_wait(), timeout=5
            )

        async def observe_account_blockers(
            *, no_key_update: bool, expected_blocker: int
        ) -> list[int]:
            probe_ready = asyncio.Event()
            probe_pid: int | None = None

            async def account_probe() -> None:
                nonlocal probe_pid
                async with AsyncSession(async_engine) as session, session.begin():
                    probe_pid = await session.scalar(text("SELECT pg_backend_pid()"))
                    probe_ready.set()
                    await session.scalar(
                        select(Account)
                        .where(Account.id == tech_id)
                        .with_for_update(key_share=no_key_update)
                    )

            probe_task = asyncio.create_task(account_probe())
            try:
                await asyncio.wait_for(probe_ready.wait(), timeout=5)
                assert probe_pid is not None and probe_pid not in {
                    worker_pid,
                    dispatch_pid,
                }
                async with AsyncSession(async_engine) as observer:

                    async def observe_account_wait() -> list[int]:
                        while True:
                            await observer.execute(
                                text("SELECT pg_stat_clear_snapshot()")
                            )
                            pids = await observer.scalar(
                                text("SELECT pg_blocking_pids(:pid)"),
                                {"pid": probe_pid},
                            )
                            if pids and expected_blocker in pids:
                                return list(pids)
                            await asyncio.sleep(0.02)

                    return await asyncio.wait_for(observe_account_wait(), timeout=5)
            finally:
                probe_task.cancel()
                await asyncio.gather(probe_task, return_exceptions=True)

        update_blockers = await observe_account_blockers(
            no_key_update=False, expected_blocker=worker_pid
        )
        no_key_update_blockers = await observe_account_blockers(
            no_key_update=True, expected_blocker=dispatch_pid
        )
        assert worker_pid not in no_key_update_blockers
        async with AsyncSession(async_engine) as observer:
            with pytest.raises(DBAPIError) as account_lock:
                await observer.scalar(
                    select(Account)
                    .where(Account.id == tech_id)
                    .with_for_update(nowait=True)
                )
            assert getattr(account_lock.value.orig, "sqlstate", None) == "55P03"
        async with AsyncSession(async_engine) as observer:
            with pytest.raises(DBAPIError) as capacity_lock:
                await observer.scalar(
                    select(Account)
                    .where(Account.id == tech_id)
                    .with_for_update(nowait=True, key_share=True)
                )
            assert getattr(capacity_lock.value.orig, "sqlstate", None) == "55P03"
        async with AsyncSession(async_engine) as observer, observer.begin():
            account = await observer.scalar(
                select(Account)
                .where(Account.id == tech_id)
                .with_for_update(nowait=True, read=True, key_share=True)
            )
            assert account is not None
        print(
            f"worker_pid={worker_pid} dispatch_pid={dispatch_pid} "
            f"first_ticket={first_id} second_ticket={second_id} "
            f"wait_type={wait_type} blockers={blockers} waiting_sql={waiting_sql} "
            f"account_update_blockers={update_blockers} "
            f"account_no_key_update_blockers={no_key_update_blockers} "
            "account_for_update=55P03 account_no_key_update=55P03 "
            "account_key_share=acquired"
        )
        dispatch_release.set()
        second_dispatch = await asyncio.wait_for(dispatch_task, timeout=10)
        assert second_dispatch["technician_account_id"] == tech_id
        summary = await asyncio.wait_for(asyncio.shield(worker_task), timeout=10)
    finally:
        release.set()
        dispatch_release.set()
        tasks = [worker_task, *([dispatch_task] if dispatch_task else [])]
        for task in tasks:
            if not task.done():
                task.cancel()
        done, pending = await asyncio.wait(tasks, timeout=10)
        for task in done:
            if not task.cancelled():
                task.exception()
        if pending:
            raise TimeoutError("worker tasks did not stop after cancellation")
    assert summary["sent"] > 0
    async with AsyncSession(async_engine) as session:
        notice = await session.scalar(
            select(NotificationTask).where(
                NotificationTask.related_ticket_id == first_id,
                NotificationTask.event_type == "TICKET_DISPATCHED",
            )
        )
        assert notice is not None and notice.status == "SENT"
        assert (
            await session.scalar(
                select(func.count())
                .select_from(NotificationTask)
                .where(
                    NotificationTask.related_ticket_id == first_id,
                    NotificationTask.event_type == "TICKET_DISPATCHED",
                )
            )
            == 1
        )
        new_notice = await session.scalar(
            select(NotificationTask).where(
                NotificationTask.related_ticket_id == second_id,
                NotificationTask.event_type == "TICKET_DISPATCHED",
            )
        )
        assert new_notice is not None and new_notice.recipient_account_id == tech_id


async def test_reassign_respects_technician_capacity_without_partial_changes(
    api_client: AsyncClient, async_engine: AsyncEngine
) -> None:
    admin = await auth_headers_for(api_client, "admin")
    inspector = await auth_headers_for(api_client, "inspector1")
    target = await _create_manual_ticket(api_client, inspector)
    ticket_id = int(target["id"])
    old_dispatch = await _dispatch_to_tech1(
        api_client, admin, ticket_id, username="tech2"
    )
    old_id = int(old_dispatch["id"])
    candidates = await api_client.get(
        f"/api/v1/tickets/{ticket_id}/dispatch-candidates", headers=admin
    )
    assert candidates.status_code == 200
    tech1 = next(c for c in candidates.json()["candidates"] if c["username"] == "tech1")
    tech1_id, scope_id = int(tech1["account_id"]), int(tech1["scope_authorization_id"])
    async with AsyncSession(async_engine) as session, session.begin():
        await session.execute(
            update(Account).where(Account.id == tech1_id).values(max_active_dispatch=1)
        )
    other = await _create_manual_ticket(api_client, inspector, fault_type="OTHER")
    await _dispatch_to_tech1(api_client, admin, int(other["id"]))
    headers = await ticket_operation_headers(api_client, admin, ticket_id, "reassign")
    key = headers["Idempotency-Key"]
    response = await api_client.post(
        f"/api/v1/tickets/{ticket_id}/reassign",
        json={
            "technician_account_id": tech1_id,
            "scope_authorization_id": scope_id,
            "reason": "容量边界验证",
        },
        headers=headers,
    )
    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "TECHNICIAN_OVERLOADED"
    async with AsyncSession(async_engine) as session:
        current = await session.get(DispatchRecord, old_id)
        ticket = await session.get(FaultTicket, ticket_id)
        assert current is not None and current.status == "PENDING_ACCEPT"
        assert ticket is not None and ticket.status == "DISPATCHED"
        assert (
            await session.scalar(
                select(func.count())
                .select_from(DispatchRecord)
                .where(DispatchRecord.ticket_id == ticket_id)
            )
            == 1
        )
        assert (
            await session.scalar(
                select(AuditLog.id).where(AuditLog.idempotency_key == key)
            )
            is None
        )


async def test_response_sla_is_strictly_after_deadline(
    api_client: AsyncClient, async_engine: AsyncEngine
) -> None:
    inspector = await auth_headers_for(api_client, "inspector1")
    ticket = await _create_manual_ticket(api_client, inspector)
    ticket_id = int(ticket["id"])
    deadline = datetime.now(UTC)
    async with AsyncSession(async_engine) as session, session.begin():
        await session.execute(
            update(FaultTicket)
            .where(FaultTicket.id == ticket_id)
            .values(response_deadline_at=deadline)
        )

    async with AsyncSession(async_engine) as session, session.begin():
        result = await run_sla_scan(session, now=deadline)
        assert result["marked_overdue"] == 0
    async with AsyncSession(async_engine) as session, session.begin():
        result = await run_sla_scan(session, now=deadline + timedelta(microseconds=1))
        assert result["marked_overdue"] == 1
    async with AsyncSession(async_engine) as session:
        stored = await session.get(FaultTicket, ticket_id)
        assert (
            stored is not None
            and stored.is_sla_overdue
            and stored.overdue_stage == "RESPONSE"
        )
        audits = list(
            (
                await session.scalars(
                    select(AuditLog).where(
                        AuditLog.ticket_id == ticket_id,
                        AuditLog.action == "SLA_TIMEOUT_MARKED",
                    )
                )
            ).all()
        )
        assert len(audits) == 1
