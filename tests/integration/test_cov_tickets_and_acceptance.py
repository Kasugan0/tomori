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
from tomori.models.facility_asset import FacilityAsset
from tomori.models.fault_evidence import FaultEvidence
from tomori.models.fault_ticket import FaultTicket
from tomori.models.lighting_point import LightingPoint
from tomori.models.notification_task import NotificationTask
from tomori.models.rework_order import ReworkOrder
from tomori.models.scope_authorization import ScopeAuthorization
from tomori.services.acceptance import service as rework_service
from tomori.services.state_machine import transition_ticket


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
