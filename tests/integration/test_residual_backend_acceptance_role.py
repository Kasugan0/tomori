"""HTTP regression tests for acceptance role and region-scope isolation."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from integration.conftest import (
    auth_headers_for,
    build_ticket_operation_headers,
    login_user,
    new_idem_key,
    ticket_operation_headers,
)
from tomori.models.acceptance_record import AcceptanceRecord
from tomori.models.account import Account
from tomori.models.account_role import AccountRole
from tomori.models.audit_log import AuditLog
from tomori.models.business_rule import BusinessRule
from tomori.models.dispatch_record import DispatchRecord
from tomori.models.facility_asset import FacilityAsset
from tomori.models.fault_evidence import FaultEvidence
from tomori.models.fault_ticket import FaultTicket
from tomori.models.lighting_point import LightingPoint
from tomori.models.maintenance_region import MaintenanceRegion
from tomori.models.material_usage import MaterialUsage
from tomori.models.notification_task import NotificationTask
from tomori.models.operation_fence import TicketOperationFence
from tomori.models.repair_process import RepairProcess
from tomori.models.rework_order import ReworkOrder
from tomori.models.role import Role
from tomori.models.scope_authorization import ScopeAuthorization

_SAFETY_OK: dict[str, object] = {
    "electrical_safety_checked": True,
    "safety_checklist": {
        "power_isolated": True,
        "voltage_verified_zero": True,
        "insulation_intact": True,
        "grounding_connected": True,
        "ppe_worn": True,
    },
    "safety_note": "已断电、验电为零并穿戴绝缘护具",
}


async def _business_snapshot(engine: AsyncEngine) -> dict[str, list[dict[str, object]]]:
    async with AsyncSession(engine, expire_on_commit=False) as session:
        return {
            model.__tablename__: [
                dict(row)
                for row in (
                    await session.execute(
                        select(model.__table__).order_by(*model.__table__.primary_key)
                    )
                ).mappings()
            ]
            for model in (
                MaintenanceRegion,
                Role,
                LightingPoint,
                Account,
                AccountRole,
                ScopeAuthorization,
                BusinessRule,
                FacilityAsset,
                FaultTicket,
                FaultEvidence,
                DispatchRecord,
                RepairProcess,
                MaterialUsage,
                ReworkOrder,
                AcceptanceRecord,
                NotificationTask,
                TicketOperationFence,
            )
        }


async def _acceptance_audits(
    session: AsyncSession,
    request_id: str,
    ticket_id: int,
    action: str,
    to_status: str,
    acceptance_id: int,
    idem_key: str,
    rework_id: int | None = None,
) -> dict[str, AuditLog]:
    rows = (
        await session.scalars(
            select(AuditLog).where(AuditLog.request_id == UUID(request_id))
        )
    ).all()
    expected = {
        ("ACCEPTANCE", acceptance_id, action, idem_key),
        ("FAULT_TICKET", ticket_id, action, None),
    }
    if rework_id is not None:
        expected.add(("REWORK", rework_id, "REWORK_CREATED", None))
    assert len(rows) == len(expected)
    assert {
        (r.resource_type, r.resource_id, r.action, r.idempotency_key) for r in rows
    } == expected
    assert all(r.ticket_id == ticket_id for r in rows)
    by_entity = {r.resource_type: r for r in rows}
    assert by_entity["FAULT_TICKET"].business_snapshot_json == {
        "from_status": "PENDING_ACCEPTANCE",
        "to_status": to_status,
        "raw_request_id": request_id,
    }
    return by_entity


async def _latest_audit_id(engine: AsyncEngine) -> int:
    async with AsyncSession(engine, expire_on_commit=False) as session:
        latest = await session.scalar(select(func.max(AuditLog.id)))
        return int(latest or 0)


async def _audits_after(engine: AsyncEngine, after_id: int) -> list[AuditLog]:
    async with AsyncSession(engine, expire_on_commit=False) as session:
        return list(
            (
                await session.scalars(
                    select(AuditLog).where(AuditLog.id > after_id).order_by(AuditLog.id)
                )
            ).all()
        )


async def _prepare_pending_acceptance_ticket(
    client: AsyncClient,
    *,
    creator_headers: dict[str, str],
    admin_headers: dict[str, str],
    tech_headers: dict[str, str],
    point_code: str,
    tech_username: str,
    fault_type: str = "LAMP_OUT",
) -> dict[str, int]:
    points_resp = await client.get("/api/v1/lighting-points", headers=admin_headers)
    assert points_resp.status_code == 200, points_resp.text
    point = next(
        row for row in points_resp.json()["items"] if row["point_code"] == point_code
    )

    ticket_resp = await client.post(
        "/api/v1/tickets",
        json={
            "lighting_point_id": point["id"],
            "fault_type": fault_type,
            "title": f"Acceptance role regression {point_code}",
            "safety_flag": False,
        },
        headers={**creator_headers, "Idempotency-Key": new_idem_key("acc-role-ticket")},
    )
    assert ticket_resp.status_code == 201, ticket_resp.text
    ticket_id = int(ticket_resp.json()["id"])

    cands_resp = await client.get(
        f"/api/v1/tickets/{ticket_id}/dispatch-candidates", headers=admin_headers
    )
    assert cands_resp.status_code == 200, cands_resp.text
    cand = next(
        row
        for row in cands_resp.json()["candidates"]
        if row["username"] == tech_username
    )

    dispatch_resp = await client.post(
        f"/api/v1/tickets/{ticket_id}/dispatch",
        json={
            "technician_account_id": cand["account_id"],
            "scope_authorization_id": cand["scope_authorization_id"],
        },
        headers=await ticket_operation_headers(
            client, admin_headers, ticket_id, "dispatch"
        ),
    )
    assert dispatch_resp.status_code == 201, dispatch_resp.text
    dispatch_id = int(dispatch_resp.json()["id"])

    accept_resp = await client.post(
        f"/api/v1/dispatches/{dispatch_id}/accept",
        headers={**tech_headers, "Idempotency-Key": new_idem_key("acc-role-accept")},
    )
    assert accept_resp.status_code == 200, accept_resp.text

    now = datetime.now(UTC)
    complete_resp = await client.post(
        f"/api/v1/dispatches/{dispatch_id}/complete",
        json={
            **_SAFETY_OK,
            "arrived_at": (now - timedelta(minutes=20)).isoformat(),
            "repair_started_at": (now - timedelta(minutes=15)).isoformat(),
            "repair_finished_at": now.isoformat(),
            "root_cause": "LED 驱动电源故障",
            "repair_summary": "已更换电源模块并亮灯复测正常",
            "materials": [],
        },
        headers={**tech_headers, "Idempotency-Key": new_idem_key("acc-role-comp")},
    )
    assert complete_resp.status_code == 200, complete_resp.text
    complete_data: dict[str, Any] = complete_resp.json()
    assert complete_data["ticket"]["status"] == "PENDING_ACCEPTANCE"
    return {
        "ticket_id": ticket_id,
        "region_id": int(point["region_id"]),
        "dispatch_id": dispatch_id,
        "repair_process_id": int(complete_data["repair_process_id"]),
    }


async def test_acceptance_admin_and_cross_region_inspector_403_no_writes_with_audit(
    api_client: AsyncClient,
    async_engine: AsyncEngine,
) -> None:
    (
        """ADMIN and cross-region INSPECTOR get 403 without business writes; """
        """in-region succeeds."""
    )
    admin_login = await login_user(api_client, "admin")
    inspector_login = await login_user(api_client, "inspector1")
    admin_id = int(admin_login["account"]["id"])
    inspector1_id = int(inspector_login["account"]["id"])
    admin_hdr = {"Authorization": f"Bearer {admin_login['access_token']}"}
    insp_hdr = {"Authorization": f"Bearer {inspector_login['access_token']}"}
    tech1_hdr = await auth_headers_for(api_client, "tech1")
    tech2_hdr = await auth_headers_for(api_client, "tech2")

    js_ctx = await _prepare_pending_acceptance_ticket(
        api_client,
        creator_headers=insp_hdr,
        admin_headers=admin_hdr,
        tech_headers=tech1_hdr,
        point_code="SL-ZZ-JS-0001",
        tech_username="tech1",
    )
    zd_ctx = await _prepare_pending_acceptance_ticket(
        api_client,
        creator_headers=admin_hdr,
        admin_headers=admin_hdr,
        tech_headers=tech2_hdr,
        point_code="SL-ZZ-ZD-0001",
        tech_username="tech2",
    )
    js_ticket_id = js_ctx["ticket_id"]
    zd_ticket_id = zd_ctx["ticket_id"]
    zd_region_id = zd_ctx["region_id"]

    admin_approve_headers = await ticket_operation_headers(
        api_client, admin_hdr, js_ticket_id, "acceptance"
    )
    before_business = await _business_snapshot(async_engine)
    before_audit_id = await _latest_audit_id(async_engine)

    req_admin_approve = str(uuid4())
    admin_approve_headers["X-Request-Id"] = req_admin_approve
    r_admin_approve = await api_client.post(
        f"/api/v1/tickets/{js_ticket_id}/acceptance",
        json={"decision": "APPROVED", "comment": "管理员不应越权通过验收"},
        headers=admin_approve_headers,
    )
    assert r_admin_approve.status_code == 403, r_admin_approve.text
    assert r_admin_approve.headers["X-Request-Id"] == req_admin_approve
    assert r_admin_approve.json()["error"]["code"] == "FORBIDDEN_ROLE"
    assert r_admin_approve.json()["error"]["request_id"] == req_admin_approve
    assert await _business_snapshot(async_engine) == before_business

    req_admin_reject = str(uuid4())
    r_admin_reject = await api_client.post(
        f"/api/v1/tickets/{zd_ticket_id}/acceptance",
        json={"decision": "REJECTED", "comment": "管理员不应越权驳回返修"},
        headers={**admin_hdr, "X-Request-Id": req_admin_reject},
    )
    assert r_admin_reject.status_code == 403, r_admin_reject.text
    assert r_admin_reject.headers["X-Request-Id"] == req_admin_reject
    assert r_admin_reject.json()["error"]["code"] == "FORBIDDEN_ROLE"
    assert r_admin_reject.json()["error"]["request_id"] == req_admin_reject
    assert await _business_snapshot(async_engine) == before_business

    # This inspector has no prior fenced writes on the Zhengdong ticket.
    req_cross_approve = str(uuid4())
    cross_approve_headers = build_ticket_operation_headers(
        insp_hdr,
        zd_ticket_id,
        "acceptance",
        epoch=admin_approve_headers["X-Operation-Epoch"],
        owner_id=inspector1_id,
        generation=0,
    )
    cross_approve_headers["X-Request-Id"] = req_cross_approve
    r_cross_approve = await api_client.post(
        f"/api/v1/tickets/{zd_ticket_id}/acceptance",
        json={"decision": "APPROVED", "comment": "跨区巡查员不应通过验收"},
        headers=cross_approve_headers,
    )
    assert r_cross_approve.status_code == 403, r_cross_approve.text
    assert r_cross_approve.headers["X-Request-Id"] == req_cross_approve
    cross_app_err = r_cross_approve.json()["error"]
    assert cross_app_err["code"] == "FORBIDDEN_REGION_SCOPE"
    assert cross_app_err["details"] == {
        "region_id": zd_region_id,
        "required_scope": "INSPECT",
    }
    assert cross_app_err["request_id"] == req_cross_approve
    assert await _business_snapshot(async_engine) == before_business

    req_cross_reject = str(uuid4())
    cross_reject_headers = build_ticket_operation_headers(
        insp_hdr,
        zd_ticket_id,
        "acceptance",
        epoch=admin_approve_headers["X-Operation-Epoch"],
        owner_id=inspector1_id,
        generation=0,
    )
    cross_reject_headers["X-Request-Id"] = req_cross_reject
    r_cross_reject = await api_client.post(
        f"/api/v1/tickets/{zd_ticket_id}/acceptance",
        json={"decision": "REJECTED", "comment": "跨区巡查员不应驳回返修"},
        headers=cross_reject_headers,
    )
    assert r_cross_reject.status_code == 403, r_cross_reject.text
    assert r_cross_reject.headers["X-Request-Id"] == req_cross_reject
    cross_rej_err = r_cross_reject.json()["error"]
    assert cross_rej_err["code"] == "FORBIDDEN_REGION_SCOPE"
    assert cross_rej_err["details"] == {
        "region_id": zd_region_id,
        "required_scope": "INSPECT",
    }
    assert cross_rej_err["request_id"] == req_cross_reject
    assert await _business_snapshot(async_engine) == before_business

    for tid in (js_ticket_id, zd_ticket_id):
        detail = await api_client.get(f"/api/v1/tickets/{tid}", headers=admin_hdr)
        assert detail.status_code == 200, detail.text
        detail_json = detail.json()
        assert detail_json["status"] == "PENDING_ACCEPTANCE"
        assert detail_json["rework_count"] == 0
        assert detail_json["acceptances"] == []
        assert detail_json["closed_at"] is None

    new_audits = await _audits_after(async_engine, before_audit_id)
    assert len(new_audits) == 4
    async with AsyncSession(async_engine, expire_on_commit=False) as session:
        consumed_keys = list(
            (
                await session.scalars(
                    select(AuditLog.idempotency_key).where(
                        AuditLog.idempotency_key.in_(
                            [
                                headers["Idempotency-Key"]
                                for headers in (
                                    admin_approve_headers,
                                    cross_approve_headers,
                                    cross_reject_headers,
                                )
                            ]
                        )
                    )
                )
            ).all()
        )
    assert consumed_keys == []

    a0, a1, a2, a3 = new_audits
    for audit, req_id, path in (
        (a0, req_admin_approve, f"/api/v1/tickets/{js_ticket_id}/acceptance"),
        (a1, req_admin_reject, f"/api/v1/tickets/{zd_ticket_id}/acceptance"),
    ):
        assert str(audit.request_id) == req_id
        assert audit.actor_account_id == admin_id
        assert audit.actor_username == "admin"
        assert audit.actor_role_code == "ADMIN"
        assert audit.action == "FORBIDDEN_ACCESS_DENIED"
        assert audit.resource_type == "AUTH"
        assert audit.resource_id is None
        assert audit.ticket_id is None
        assert audit.method == "POST"
        assert audit.path == path
        assert audit.response_status == 403
        assert audit.error_code == "FORBIDDEN_ROLE"
        assert audit.idempotency_key is None
        assert audit.business_snapshot_json == {
            "reason": "role ADMIN not in ['INSPECTOR']",
            "raw_request_id": req_id,
        }

    for audit, req_id in ((a2, req_cross_approve), (a3, req_cross_reject)):
        assert str(audit.request_id) == req_id
        assert audit.actor_account_id == inspector1_id
        assert audit.actor_username == "inspector1"
        assert audit.actor_role_code == "INSPECTOR"
        assert audit.action == "FORBIDDEN_ACCESS_DENIED"
        assert audit.resource_type == "ACCEPTANCE"
        assert audit.resource_id == zd_ticket_id
        assert audit.ticket_id == zd_ticket_id
        assert audit.method == "POST"
        assert audit.path == f"/api/v1/tickets/{zd_ticket_id}/acceptance"
        assert audit.response_status == 403
        assert audit.error_code == "FORBIDDEN_REGION_SCOPE"
        assert audit.idempotency_key is None
        assert audit.business_snapshot_json == {
            "reason": f"missing INSPECT scope for region_id={zd_region_id}",
            "raw_request_id": req_id,
        }

    # In-region INSPECTOR succeeds normally on the ZZ-JS-01 ticket afterward.
    req_ok = str(uuid4())
    ok_headers = await ticket_operation_headers(
        api_client, insp_hdr, js_ticket_id, "acceptance"
    )
    ok_headers["X-Request-Id"] = req_ok
    idem_ok = ok_headers["Idempotency-Key"]
    r_ok = await api_client.post(
        f"/api/v1/tickets/{js_ticket_id}/acceptance",
        json={"decision": "APPROVED", "comment": "本区巡查员现场验收通过"},
        headers=ok_headers,
    )
    assert r_ok.status_code == 200, r_ok.text
    assert r_ok.headers["X-Request-Id"] == req_ok
    ok_body = r_ok.json()
    acceptance_id = int(ok_body["acceptance_id"])
    assert ok_body["decision"] == "APPROVED"
    assert ok_body["ticket"]["id"] == js_ticket_id
    assert ok_body["ticket"]["status"] == "CLOSED"
    assert ok_body["ticket"]["closed_at"] is not None
    assert ok_body["rework_order"] is None

    async with AsyncSession(async_engine, expire_on_commit=False) as session:
        acc_row = await session.get(AcceptanceRecord, acceptance_id)
        assert acc_row is not None
        assert acc_row.ticket_id == js_ticket_id
        assert acc_row.repair_process_id == js_ctx["repair_process_id"]
        assert acc_row.inspector_account_id == inspector1_id
        assert acc_row.decision == "APPROVED"
        assert acc_row.rework_order_id is None

        js_ticket = await session.get(FaultTicket, js_ticket_id)
        zd_ticket = await session.get(FaultTicket, zd_ticket_id)
        assert js_ticket is not None and js_ticket.status == "CLOSED"
        assert zd_ticket is not None and zd_ticket.status == "PENDING_ACCEPTANCE"

        rows = await _acceptance_audits(
            session,
            req_ok,
            js_ticket_id,
            "ACCEPTANCE_APPROVED",
            "CLOSED",
            acceptance_id,
            idem_ok,
        )
        ok_audit = rows["ACCEPTANCE"]
        assert str(ok_audit.request_id) == req_ok
        assert ok_audit.action == "ACCEPTANCE_APPROVED"
        assert ok_audit.resource_type == "ACCEPTANCE"
        assert ok_audit.resource_id == acceptance_id
        assert ok_audit.ticket_id == js_ticket_id
        assert ok_audit.actor_account_id == inspector1_id
        assert ok_audit.actor_username == "inspector1"
        assert ok_audit.actor_role_code == "INSPECTOR"
        assert ok_audit.response_status == 200
        assert ok_audit.error_code is None
        assert ok_audit.business_snapshot_json == {
            "acceptance_id": acceptance_id,
            "repair_process_id": js_ctx["repair_process_id"],
            "decision": "APPROVED",
            "raw_request_id": req_ok,
        }


async def test_acceptance_in_region_inspector_reject_and_scoped_inspector_isolation(
    api_client: AsyncClient,
    async_engine: AsyncEngine,
) -> None:
    (
        """Scoped INSPECTOR gets 403 cross-region and succeeds in-region """
        """(REJECTED/APPROVED)."""
    )
    admin_hdr = await auth_headers_for(api_client, "admin")
    insp1_login = await login_user(api_client, "inspector1")
    insp1_id = int(insp1_login["account"]["id"])
    insp1_hdr = {"Authorization": f"Bearer {insp1_login['access_token']}"}
    tech1_hdr = await auth_headers_for(api_client, "tech1")
    tech2_hdr = await auth_headers_for(api_client, "tech2")

    regions_resp = await api_client.get("/api/v1/regions", headers=admin_hdr)
    assert regions_resp.status_code == 200, regions_resp.text
    zd_region_id = int(
        next(r["id"] for r in regions_resp.json() if r["region_code"] == "ZZ-ZD-01")
    )

    zd_username = f"insp_zd_{uuid4().hex[:8]}"
    zd_secret = "InspectorZd!2026"
    r_create_acc = await api_client.post(
        "/api/v1/accounts",
        json={
            "username": zd_username,
            "password": zd_secret,
            "full_name": "郑东巡查员",
            "role_code": "INSPECTOR",
        },
        headers=admin_hdr,
    )
    assert r_create_acc.status_code == 201, r_create_acc.text
    insp_zd_id = int(r_create_acc.json()["id"])

    r_grant = await api_client.post(
        "/api/v1/scope-authorizations",
        json={
            "account_id": insp_zd_id,
            "region_id": zd_region_id,
            "scope_type": "INSPECT",
            "remark": "Zhengdong acceptance scope",
        },
        headers=admin_hdr,
    )
    assert r_grant.status_code == 201, r_grant.text

    r_login_zd = await api_client.post(
        "/api/v1/auth/login",
        json={"username": zd_username, "password": zd_secret},
    )
    assert r_login_zd.status_code == 200, r_login_zd.text
    insp_zd_hdr = {"Authorization": f"Bearer {r_login_zd.json()['access_token']}"}

    js_ctx = await _prepare_pending_acceptance_ticket(
        api_client,
        creator_headers=insp1_hdr,
        admin_headers=admin_hdr,
        tech_headers=tech1_hdr,
        point_code="SL-ZZ-JS-0001",
        tech_username="tech1",
    )
    zd_ctx = await _prepare_pending_acceptance_ticket(
        api_client,
        creator_headers=insp_zd_hdr,
        admin_headers=admin_hdr,
        tech_headers=tech2_hdr,
        point_code="SL-ZZ-ZD-0001",
        tech_username="tech2",
    )
    js_ticket_id = js_ctx["ticket_id"]
    js_region_id = js_ctx["region_id"]
    zd_ticket_id = zd_ctx["ticket_id"]

    zd_ok_headers = await ticket_operation_headers(
        api_client, insp_zd_hdr, zd_ticket_id, "acceptance"
    )
    before_business = await _business_snapshot(async_engine)
    before_audit_id = await _latest_audit_id(async_engine)

    # This inspector has no prior fenced writes on the Jinshui ticket.
    req_zd_cross = str(uuid4())
    zd_cross_headers = build_ticket_operation_headers(
        insp_zd_hdr,
        js_ticket_id,
        "acceptance",
        epoch=zd_ok_headers["X-Operation-Epoch"],
        owner_id=insp_zd_id,
        generation=0,
    )
    zd_cross_headers["X-Request-Id"] = req_zd_cross
    r_zd_cross = await api_client.post(
        f"/api/v1/tickets/{js_ticket_id}/acceptance",
        json={"decision": "REJECTED", "comment": "跨区巡查员无权驳回"},
        headers=zd_cross_headers,
    )
    assert r_zd_cross.status_code == 403, r_zd_cross.text
    assert r_zd_cross.headers["X-Request-Id"] == req_zd_cross
    cross_err = r_zd_cross.json()["error"]
    assert cross_err["code"] == "FORBIDDEN_REGION_SCOPE"
    assert cross_err["request_id"] == req_zd_cross
    assert cross_err["details"] == {
        "region_id": js_region_id,
        "required_scope": "INSPECT",
    }

    assert await _business_snapshot(async_engine) == before_business
    cross_audits = await _audits_after(async_engine, before_audit_id)
    assert len(cross_audits) == 1
    cross_audit = cross_audits[0]
    assert str(cross_audit.request_id) == req_zd_cross
    assert cross_audit.actor_account_id == insp_zd_id
    assert cross_audit.actor_username == zd_username
    assert cross_audit.actor_role_code == "INSPECTOR"
    assert cross_audit.action == "FORBIDDEN_ACCESS_DENIED"
    assert cross_audit.resource_type == "ACCEPTANCE"
    assert cross_audit.resource_id == js_ticket_id
    assert cross_audit.ticket_id == js_ticket_id
    assert cross_audit.response_status == 403
    assert cross_audit.error_code == "FORBIDDEN_REGION_SCOPE"
    assert cross_audit.idempotency_key is None
    assert cross_audit.business_snapshot_json == {
        "reason": f"missing INSPECT scope for region_id={js_region_id}",
        "raw_request_id": req_zd_cross,
    }

    # In-region ZZ-JS-01 inspector legitimately rejects and triggers rework order.
    req_js_rej = str(uuid4())
    js_rej_headers = await ticket_operation_headers(
        api_client, insp1_hdr, js_ticket_id, "acceptance"
    )
    js_rej_headers["X-Request-Id"] = req_js_rej
    idem_js_rej = js_rej_headers["Idempotency-Key"]
    r_js_rej = await api_client.post(
        f"/api/v1/tickets/{js_ticket_id}/acceptance",
        json={"decision": "REJECTED", "comment": "本区复验照度不足，退回返修"},
        headers=js_rej_headers,
    )
    assert r_js_rej.status_code == 200, r_js_rej.text
    assert r_js_rej.headers["X-Request-Id"] == req_js_rej
    rej_body = r_js_rej.json()
    js_acc_id = int(rej_body["acceptance_id"])
    rework_id = int(rej_body["rework_order"]["id"])
    assert rej_body["decision"] == "REJECTED"
    assert rej_body["ticket"]["status"] == "REWORK_PENDING_DISPATCH"
    assert rej_body["ticket"]["rework_count"] == 1
    assert rej_body["rework_order"]["round_no"] == 1
    assert rej_body["rework_order"]["status"] == "PENDING_DISPATCH"

    # In-region ZZ-ZD-01 inspector legitimately approves ZZ-ZD-01 ticket.
    req_zd_ok = str(uuid4())
    zd_ok_headers["X-Request-Id"] = req_zd_ok
    idem_zd_ok = zd_ok_headers["Idempotency-Key"]
    r_zd_ok = await api_client.post(
        f"/api/v1/tickets/{zd_ticket_id}/acceptance",
        json={"decision": "APPROVED", "comment": "郑东本区现场验收通过"},
        headers=zd_ok_headers,
    )
    assert r_zd_ok.status_code == 200, r_zd_ok.text
    assert r_zd_ok.headers["X-Request-Id"] == req_zd_ok
    ok_body = r_zd_ok.json()
    zd_acc_id = int(ok_body["acceptance_id"])
    assert ok_body["decision"] == "APPROVED"
    assert ok_body["ticket"]["status"] == "CLOSED"
    assert ok_body["rework_order"] is None

    async with AsyncSession(async_engine, expire_on_commit=False) as session:
        js_acc = await session.get(AcceptanceRecord, js_acc_id)
        rework = await session.get(ReworkOrder, rework_id)
        zd_acc = await session.get(AcceptanceRecord, zd_acc_id)
        assert js_acc is not None
        assert js_acc.inspector_account_id == insp1_id
        assert js_acc.decision == "REJECTED"
        assert js_acc.rework_order_id == rework_id
        assert rework is not None
        assert rework.source_acceptance_id == js_acc_id
        assert rework.status == "PENDING_DISPATCH"
        assert zd_acc is not None
        assert zd_acc.inspector_account_id == insp_zd_id
        assert zd_acc.decision == "APPROVED"

        rejected = await _acceptance_audits(
            session,
            req_js_rej,
            js_ticket_id,
            "ACCEPTANCE_REJECTED",
            "REWORK_PENDING_DISPATCH",
            js_acc_id,
            idem_js_rej,
            rework_id,
        )
        rej_audit = rejected["ACCEPTANCE"]
        rework_audit = rejected["REWORK"]
        approved = await _acceptance_audits(
            session,
            req_zd_ok,
            zd_ticket_id,
            "ACCEPTANCE_APPROVED",
            "CLOSED",
            zd_acc_id,
            idem_zd_ok,
        )
        zd_audit = approved["ACCEPTANCE"]
        assert rej_audit is not None and rej_audit.action == "ACCEPTANCE_REJECTED"
        assert str(rej_audit.request_id) == req_js_rej
        assert rej_audit.business_snapshot_json is not None
        assert rej_audit.business_snapshot_json["raw_request_id"] == req_js_rej
        assert "from_status" not in rej_audit.business_snapshot_json
        assert "to_status" not in rej_audit.business_snapshot_json
        assert rework_audit is not None and rework_audit.idempotency_key is None
        assert str(rework_audit.request_id) == req_js_rej
        assert rework_audit.business_snapshot_json == {
            "rework_no": rework.rework_no,
            "round_no": 1,
            "requires_manual_review": False,
            "status": "PENDING_DISPATCH",
            "source_acceptance_id": js_acc_id,
            "raw_request_id": req_js_rej,
        }
        assert zd_audit is not None and zd_audit.action == "ACCEPTANCE_APPROVED"
        assert str(zd_audit.request_id) == req_zd_ok
        assert zd_audit.business_snapshot_json == {
            "acceptance_id": zd_acc_id,
            "repair_process_id": zd_ctx["repair_process_id"],
            "decision": "APPROVED",
            "raw_request_id": req_zd_ok,
        }


async def test_acceptance_revoked_inspector_scope_403_without_writes_and_audits(
    api_client: AsyncClient,
    async_engine: AsyncEngine,
) -> None:
    """Revoking an INSPECTOR's INSPECT scope blocks acceptance with 403 and audit."""
    admin_hdr = await auth_headers_for(api_client, "admin")
    insp_login = await login_user(api_client, "inspector1")
    insp_id = int(insp_login["account"]["id"])
    insp_hdr = {"Authorization": f"Bearer {insp_login['access_token']}"}
    tech1_hdr = await auth_headers_for(api_client, "tech1")

    js_ctx = await _prepare_pending_acceptance_ticket(
        api_client,
        creator_headers=insp_hdr,
        admin_headers=admin_hdr,
        tech_headers=tech1_hdr,
        point_code="SL-ZZ-JS-0001",
        tech_username="tech1",
    )
    js_ticket_id = js_ctx["ticket_id"]
    js_region_id = js_ctx["region_id"]

    scopes_resp = await api_client.get(
        "/api/v1/scope-authorizations",
        headers=admin_hdr,
        params={"account_id": insp_id, "scope_type": "INSPECT", "is_active": "true"},
    )
    assert scopes_resp.status_code == 200, scopes_resp.text
    scope_id = int(
        next(
            s["id"]
            for s in scopes_resp.json()["items"]
            if s["region_id"] == js_region_id
        )
    )
    revoked_headers = await ticket_operation_headers(
        api_client, insp_hdr, js_ticket_id, "acceptance"
    )
    revoke_resp = await api_client.delete(
        f"/api/v1/scope-authorizations/{scope_id}", headers=admin_hdr
    )
    assert revoke_resp.status_code == 200, revoke_resp.text
    assert revoke_resp.json()["is_active"] is False

    before_business = await _business_snapshot(async_engine)
    before_audit_id = await _latest_audit_id(async_engine)

    revoked_request_uuid = uuid4()
    req_revoked = f"{{{revoked_request_uuid}}}"
    revoked_headers["X-Request-Id"] = req_revoked
    r_revoked = await api_client.post(
        f"/api/v1/tickets/{js_ticket_id}/acceptance",
        json={"decision": "APPROVED", "comment": "授权已停用不应通过"},
        headers=revoked_headers,
    )
    assert r_revoked.status_code == 403, r_revoked.text
    assert r_revoked.headers["X-Request-Id"] == req_revoked
    err_body = r_revoked.json()["error"]
    assert err_body["code"] == "FORBIDDEN_REGION_SCOPE"
    assert err_body["details"] == {
        "region_id": js_region_id,
        "required_scope": "INSPECT",
    }
    assert err_body["request_id"] == req_revoked

    assert await _business_snapshot(async_engine) == before_business
    new_audits = await _audits_after(async_engine, before_audit_id)
    assert len(new_audits) == 1
    audit = new_audits[0]
    assert audit.request_id == revoked_request_uuid
    assert audit.actor_account_id == insp_id
    assert audit.actor_username == "inspector1"
    assert audit.actor_role_code == "INSPECTOR"
    assert audit.action == "FORBIDDEN_ACCESS_DENIED"
    assert audit.resource_type == "ACCEPTANCE"
    assert audit.resource_id == js_ticket_id
    assert audit.ticket_id == js_ticket_id
    assert audit.method == "POST"
    assert audit.path == f"/api/v1/tickets/{js_ticket_id}/acceptance"
    assert audit.response_status == 403
    assert audit.error_code == "FORBIDDEN_REGION_SCOPE"
    assert audit.idempotency_key is None
    assert audit.business_snapshot_json == {
        "reason": f"missing INSPECT scope for region_id={js_region_id}",
        "raw_request_id": req_revoked,
    }
