(
    """L2 API 4-state-machine coverage: all 11 terminal states, >=3 """
    """illegals each, rework & review."""
)

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from httpx import AsyncClient, Response
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from integration.conftest import (
    auth_headers_for,
    login_user,
    make_static_image,
    new_idem_key,
    ticket_operation_headers,
)
from tomori.models.acceptance_record import AcceptanceRecord
from tomori.models.audit_log import AuditLog
from tomori.models.dispatch_record import DispatchRecord
from tomori.models.fault_ticket import FaultTicket
from tomori.models.notification_task import NotificationTask
from tomori.models.rework_order import ReworkOrder
from tomori.services.exceptions import INVALID_STATE_TRANSITION, AppError
from tomori.services.state_machine import (
    DISPATCH_STATES,
    DISPATCH_TERMINAL_STATES,
    NOTIFICATION_STATES,
    NOTIFICATION_TERMINAL_STATES,
    REWORK_STATES,
    REWORK_TERMINAL_STATES,
    TICKET_STATES,
    TICKET_TERMINAL_STATES,
    transition_notification,
    transition_rework,
)

SAFETY_OK: dict[str, object] = {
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


async def _create_manual_ticket(
    client: AsyncClient,
    headers: dict[str, str],
    *,
    point_code: str = "SL-ZZ-JS-0001",
    fault_type: str = "LAMP_OUT",
    manual_note: str | None = None,
) -> dict[str, Any]:
    pts = (await client.get("/api/v1/lighting-points", headers=headers)).json()["items"]
    pt = next(p for p in pts if p["point_code"] == point_code)
    r = await client.post(
        "/api/v1/tickets",
        json={
            "lighting_point_id": pt["id"],
            "fault_type": fault_type,
            "title": f"SM-{point_code}-{fault_type}",
            "safety_flag": False,
            **({"manual_note": manual_note} if manual_note is not None else {}),
        },
        headers={**headers, "Idempotency-Key": new_idem_key("sm-new")},
    )
    assert r.status_code == 201, r.text
    res: dict[str, Any] = r.json()
    return res


async def _dispatch_to_tech1(
    client: AsyncClient,
    admin_hdr: dict[str, str],
    ticket_id: int,
    *,
    username: str = "tech1",
) -> dict[str, Any]:
    cands = (
        await client.get(
            f"/api/v1/tickets/{ticket_id}/dispatch-candidates", headers=admin_hdr
        )
    ).json()["candidates"]
    cand = next(c for c in cands if c["username"] == username)
    r = await client.post(
        f"/api/v1/tickets/{ticket_id}/dispatch",
        json={
            "technician_account_id": cand["account_id"],
            "scope_authorization_id": cand["scope_authorization_id"],
        },
        headers=await ticket_operation_headers(
            client, admin_hdr, ticket_id, "dispatch"
        ),
    )
    assert r.status_code == 201, r.text
    res: dict[str, Any] = r.json()
    return res


async def _accept_and_complete(
    client: AsyncClient,
    tech_hdr: dict[str, str],
    dispatch_id: int,
) -> None:
    r_acc = await client.post(
        f"/api/v1/dispatches/{dispatch_id}/accept",
        headers={**tech_hdr, "Idempotency-Key": new_idem_key("sm-acc")},
    )
    assert r_acc.status_code == 200, r_acc.text
    now = datetime.now(UTC)
    r_comp = await client.post(
        f"/api/v1/dispatches/{dispatch_id}/complete",
        json={
            **SAFETY_OK,
            "arrived_at": (now - timedelta(minutes=20)).isoformat(),
            "repair_started_at": (now - timedelta(minutes=15)).isoformat(),
            "repair_finished_at": now.isoformat(),
            "root_cause": "LED 驱动电源故障",
            "repair_summary": "已更换电源模块并亮灯复测正常",
            "materials": [
                {
                    "material_code": "MAT-DRV-150",
                    "material_name": "150W 恒流驱动",
                    "quantity": 1,
                    "unit": "PCS",
                    "unit_price": 120.0,
                }
            ],
        },
        headers={**tech_hdr, "Idempotency-Key": new_idem_key("sm-comp")},
    )
    assert r_comp.status_code == 200, r_comp.text


def test_state_machine_constants_match_29_states_and_11_terminals() -> None:
    """Check the identity of every state and terminal, not just their counts."""
    assert {
        "AI_CANDIDATE_PENDING",
        "PENDING_DISPATCH",
        "DISPATCHED",
        "IN_REPAIR",
        "PENDING_ACCEPTANCE",
        "REWORK_PENDING_DISPATCH",
        "MANUAL_REVIEW",
        "CLOSED",
        "CANCELLED",
    } == TICKET_STATES
    assert {
        "PENDING_ACCEPT",
        "ACCEPTED",
        "REJECTED",
        "TIMEOUT_REASSIGNED",
        "COMPLETED",
        "ESCALATED",
        "CANCELLED",
    } == DISPATCH_STATES
    assert {
        "PENDING_DISPATCH",
        "IN_MANUAL_REVIEW",
        "DISPATCHED",
        "IN_REPAIR",
        "PENDING_ACCEPTANCE",
        "PASSED",
        "CLOSED_BY_REVIEW",
        "CANCELLED",
    } == REWORK_STATES
    assert {
        "PENDING",
        "PROCESSING",
        "FAILED",
        "DEAD_LETTER",
        "SENT",
    } == NOTIFICATION_STATES
    assert {"CLOSED", "CANCELLED"} == TICKET_TERMINAL_STATES
    assert {
        "REJECTED",
        "COMPLETED",
        "TIMEOUT_REASSIGNED",
        "ESCALATED",
        "CANCELLED",
    } == DISPATCH_TERMINAL_STATES
    assert {"PASSED", "CLOSED_BY_REVIEW", "CANCELLED"} == REWORK_TERMINAL_STATES
    assert {"SENT"} == NOTIFICATION_TERMINAL_STATES


async def test_ticket_and_dispatch_terminal_states(
    api_client: AsyncClient,
    async_engine: AsyncEngine,
) -> None:
    (
        """Cover ticket CLOSED/CANCELLED and dispatch """
        """COMPLETED/REJECTED/CANCELLED/ESCALATED/TIMEOUT."""
    )
    admin_hdr = await auth_headers_for(api_client, "admin")
    insp_hdr = await auth_headers_for(api_client, "inspector1")
    tech1_hdr = await auth_headers_for(api_client, "tech1")
    tech2_hdr = await auth_headers_for(api_client, "tech2")

    # 1) Ticket -> CANCELLED via /cancel + illegal transitions on CANCELLED
    t_cancel = await _create_manual_ticket(api_client, insp_hdr, fault_type="OTHER")
    cancel_id = int(t_cancel["id"])
    r_c = await api_client.post(
        f"/api/v1/tickets/{cancel_id}/cancel",
        json={"cancel_reason": "现场核实误报撤销"},
        headers=await ticket_operation_headers(
            api_client, insp_hdr, cancel_id, "cancel"
        ),
    )
    assert r_c.status_code == 200
    assert r_c.json()["status"] == "CANCELLED"

    # Ticket illegal transitions >= 3 (on CANCELLED & PENDING_DISPATCH)
    for kind, body, auth_hdr in (
        ("cancel", {"cancel_reason": "again"}, admin_hdr),
        (
            "regrade",
            {"priority": "P1", "reason": "bad"},
            admin_hdr,
        ),
        (
            "confirm",
            {
                "fault_type": "LAMP_OUT",
                "safety_flag": False,
                "candidate_decisions": [
                    {"evidence_id": 1, "candidate_id": "x", "decision": "confirmed"}
                ],
            },
            insp_hdr,
        ),
    ):
        r_bad = await api_client.post(
            f"/api/v1/tickets/{cancel_id}/{kind}",
            json=body,
            headers=await ticket_operation_headers(
                api_client, auth_hdr, cancel_id, kind
            ),
        )
        assert r_bad.status_code == 422
        assert r_bad.json()["error"]["code"] == "INVALID_STATE_TRANSITION"

    # 2) Dispatch terminal: REJECTED, CANCELLED (reassign escalate=False),
    #    ESCALATED (reassign escalate=True), TIMEOUT_REASSIGNED (sla scan),
    #    COMPLETED -> Ticket CLOSED
    t_main = await _create_manual_ticket(api_client, insp_hdr, fault_type="LAMP_OUT")
    tid = int(t_main["id"])

    # Illegal transition on PENDING_DISPATCH: acceptance & review-resolve
    r_ill_acc = await api_client.post(
        f"/api/v1/tickets/{tid}/acceptance",
        json={"decision": "APPROVED"},
        headers=await ticket_operation_headers(api_client, insp_hdr, tid, "acceptance"),
    )
    assert r_ill_acc.status_code == 422
    assert r_ill_acc.json()["error"]["code"] == "INVALID_STATE_TRANSITION"

    # d1 -> REJECTED
    d1 = await _dispatch_to_tech1(api_client, admin_hdr, tid, username="tech1")
    r_rej = await api_client.post(
        f"/api/v1/dispatches/{d1['id']}/reject",
        json={"reject_reason": "工具未带齐"},
        headers={**tech1_hdr, "Idempotency-Key": new_idem_key("sm-rej")},
    )
    assert r_rej.status_code == 200
    assert r_rej.json()["status"] == "REJECTED"

    # Dispatch illegal transitions >= 3: accept/complete on REJECTED
    for suffix, payload in (
        ("accept", None),
        ("reject", {"reject_reason": "dup"}),
        (
            "complete",
            {
                **SAFETY_OK,
                "arrived_at": datetime.now(UTC).isoformat(),
                "repair_summary": "illegal",
            },
        ),
    ):
        r_d_bad = await api_client.post(
            f"/api/v1/dispatches/{d1['id']}/{suffix}",
            json=payload,
            headers={**tech1_hdr, "Idempotency-Key": new_idem_key("sm-d-bad")},
        )
        assert r_d_bad.status_code == 422
        assert r_d_bad.json()["error"]["code"] == "INVALID_STATE_TRANSITION"

    # d2 -> CANCELLED via reassign(escalate=False)
    d2 = await _dispatch_to_tech1(api_client, admin_hdr, tid, username="tech1")
    cands = (
        await api_client.get(
            f"/api/v1/tickets/{tid}/dispatch-candidates", headers=admin_hdr
        )
    ).json()["candidates"]
    t2_cand = next(c for c in cands if c["username"] == "tech2")
    r_re1 = await api_client.post(
        f"/api/v1/tickets/{tid}/reassign",
        json={
            "technician_account_id": t2_cand["account_id"],
            "scope_authorization_id": t2_cand["scope_authorization_id"],
            "reason": "协调王强就近接单",
            "escalate": False,
        },
        headers=await ticket_operation_headers(api_client, admin_hdr, tid, "reassign"),
    )
    assert r_re1.status_code == 200
    d3 = r_re1.json()

    # d3 -> ESCALATED via reassign(escalate=True)
    t1_cand = next(c for c in cands if c["username"] == "tech1")
    r_re2 = await api_client.post(
        f"/api/v1/tickets/{tid}/reassign",
        json={
            "technician_account_id": t1_cand["account_id"],
            "scope_authorization_id": t1_cand["scope_authorization_id"],
            "reason": "响应超时管理员升级改派",
            "escalate": True,
        },
        headers=await ticket_operation_headers(api_client, admin_hdr, tid, "reassign"),
    )
    assert r_re2.status_code == 200
    d4 = r_re2.json()

    # d4 -> TIMEOUT_REASSIGNED via POST /sla/scan after expired accept_deadline_at
    async with AsyncSession(async_engine, expire_on_commit=False) as s:
        await s.execute(
            text(
                "UPDATE dispatch_records SET accept_deadline_at = :past WHERE id = :did"
            ),
            {"past": datetime.now(UTC) - timedelta(hours=1), "did": d4["id"]},
        )
        await s.commit()
    r_scan = await api_client.post("/api/v1/sla/scan", headers=admin_hdr)
    assert r_scan.status_code == 200
    assert r_scan.json()["timeout_reassigned"] >= 1

    # d5 -> COMPLETED -> Acceptance APPROVED -> Ticket CLOSED
    d5 = await _dispatch_to_tech1(api_client, admin_hdr, tid, username="tech2")
    await _accept_and_complete(api_client, tech2_hdr, int(d5["id"]))
    r_pass = await api_client.post(
        f"/api/v1/tickets/{tid}/acceptance",
        json={"decision": "APPROVED", "comment": "亮灯恢复正常"},
        headers=await ticket_operation_headers(api_client, insp_hdr, tid, "acceptance"),
    )
    assert r_pass.status_code == 200
    assert r_pass.json()["ticket"]["status"] == "CLOSED"

    async with AsyncSession(async_engine, expire_on_commit=False) as s:
        statuses = {
            row[0]: row[1]
            for row in (
                await s.execute(
                    select(DispatchRecord.id, DispatchRecord.status).where(
                        DispatchRecord.ticket_id == tid
                    )
                )
            ).all()
        }
        assert statuses[int(d1["id"])] == "REJECTED"
        assert statuses[int(d2["id"])] == "CANCELLED"
        assert statuses[int(d3["id"])] == "ESCALATED"
        assert statuses[int(d4["id"])] == "TIMEOUT_REASSIGNED"
        assert statuses[int(d5["id"])] == "COMPLETED"


async def test_rework_round2_threshold_and_round3_manual_review_three_exits(
    api_client: AsyncClient,
    async_engine: AsyncEngine,
) -> None:
    (
        """Rework: round 1 & 2 stay REWORK_PENDING_DISPATCH; round 3 -> """
        """MANUAL_REVIEW; 3 exits."""
    )
    admin_hdr = await auth_headers_for(api_client, "admin")
    insp_hdr = await auth_headers_for(api_client, "inspector1")
    tech1_hdr = await auth_headers_for(api_client, "tech1")

    # ── Path A: Rework -> PASSED (rework terminal #1) & Rework -> CANCELLED (terminal
    # #3) ──
    t_a = await _create_manual_ticket(api_client, insp_hdr, fault_type="LAMP_OUT")
    tid_a = int(t_a["id"])

    # Round 0 repair -> Reject 1 -> Rework #1 (round_no=1 <= 2 ->
    # REWORK_PENDING_DISPATCH)
    d0 = await _dispatch_to_tech1(api_client, admin_hdr, tid_a)
    await _accept_and_complete(api_client, tech1_hdr, int(d0["id"]))
    r_rej1 = await api_client.post(
        f"/api/v1/tickets/{tid_a}/acceptance",
        json={"decision": "REJECTED", "comment": "第1次验收仍不亮"},
        headers=await ticket_operation_headers(
            api_client, insp_hdr, tid_a, "acceptance"
        ),
    )
    assert r_rej1.status_code == 200
    assert r_rej1.json()["ticket"]["status"] == "REWORK_PENDING_DISPATCH"
    rw1 = r_rej1.json()["rework_order"]
    assert rw1["round_no"] == 1
    assert rw1["requires_manual_review"] is False
    assert rw1["status"] == "PENDING_DISPATCH"

    # Rework illegal transition check while active rework in PENDING_DISPATCH
    r_rw_cancel_bad = await api_client.post(
        f"/api/v1/tickets/{tid_a}/cancel",
        json={"cancel_reason": "返修中不准直接 cancel"},
        headers=await ticket_operation_headers(api_client, insp_hdr, tid_a, "cancel"),
    )
    assert r_rw_cancel_bad.status_code == 422
    assert r_rw_cancel_bad.json()["error"]["code"] == "INVALID_STATE_TRANSITION"

    # Round 1 repair -> Reject 2 -> Rework #2 (round_no == max_rework_rounds=2 -> NOT
    # exceed!)
    d1 = await _dispatch_to_tech1(api_client, admin_hdr, tid_a)
    await _accept_and_complete(api_client, tech1_hdr, int(d1["id"]))
    r_rej2 = await api_client.post(
        f"/api/v1/tickets/{tid_a}/acceptance",
        json={"decision": "REJECTED", "comment": "第2次验收照度仍不达标"},
        headers=await ticket_operation_headers(
            api_client, insp_hdr, tid_a, "acceptance"
        ),
    )
    assert r_rej2.status_code == 200
    assert r_rej2.json()["ticket"]["status"] == "REWORK_PENDING_DISPATCH"
    rw2 = r_rej2.json()["rework_order"]
    assert rw2["round_no"] == 2
    assert rw2["requires_manual_review"] is False
    assert rw2["status"] == "PENDING_DISPATCH"

    # Round 2 repair -> Reject 3 -> round_no=3 > 2 -> MANUAL_REVIEW + rw3
    # IN_MANUAL_REVIEW!
    d2 = await _dispatch_to_tech1(api_client, admin_hdr, tid_a)
    await _accept_and_complete(api_client, tech1_hdr, int(d2["id"]))
    r_rej3 = await api_client.post(
        f"/api/v1/tickets/{tid_a}/acceptance",
        json={"decision": "REJECTED", "comment": "第3次仍不合格触发强制复核"},
        headers=await ticket_operation_headers(
            api_client, insp_hdr, tid_a, "acceptance"
        ),
    )
    assert r_rej3.status_code == 200
    assert r_rej3.json()["ticket"]["status"] == "MANUAL_REVIEW"
    assert r_rej3.json()["ticket"]["rework_count"] == 3
    rw3 = r_rej3.json()["rework_order"]
    assert rw3["round_no"] == 3
    assert rw3["requires_manual_review"] is True
    assert rw3["status"] == "IN_MANUAL_REVIEW"

    # Exit 1: APPROVE_REASSIGN -> ticket PENDING_DISPATCH, rw3 CLOSED_BY_REVIEW
    # (terminal #2)
    r_exit1 = await api_client.post(
        f"/api/v1/tickets/{tid_a}/review-resolve",
        json={"resolution": "APPROVE_REASSIGN", "reason": "批准重新派工检修"},
        headers=await ticket_operation_headers(
            api_client, admin_hdr, tid_a, "review_resolve"
        ),
    )
    assert r_exit1.status_code == 200
    assert r_exit1.json()["status"] == "PENDING_DISPATCH"

    # Complete after APPROVE_REASSIGN -> APPROVED -> CLOSED
    d_after = await _dispatch_to_tech1(api_client, admin_hdr, tid_a)
    await _accept_and_complete(api_client, tech1_hdr, int(d_after["id"]))
    r_close = await api_client.post(
        f"/api/v1/tickets/{tid_a}/acceptance",
        json={"decision": "APPROVED"},
        headers=await ticket_operation_headers(
            api_client, insp_hdr, tid_a, "acceptance"
        ),
    )
    assert r_close.status_code == 200
    assert r_close.json()["ticket"]["status"] == "CLOSED"

    # Rework PASSED terminal path on separate ticket
    t_p = await _create_manual_ticket(api_client, insp_hdr, fault_type="OCCLUDED")
    tid_p = int(t_p["id"])
    dp0 = await _dispatch_to_tech1(api_client, admin_hdr, tid_p)
    await _accept_and_complete(api_client, tech1_hdr, int(dp0["id"]))
    await api_client.post(
        f"/api/v1/tickets/{tid_p}/acceptance",
        json={"decision": "REJECTED", "comment": "未修剪干净"},
        headers=await ticket_operation_headers(
            api_client, insp_hdr, tid_p, "acceptance"
        ),
    )
    dp1 = await _dispatch_to_tech1(api_client, admin_hdr, tid_p)
    await _accept_and_complete(api_client, tech1_hdr, int(dp1["id"]))
    r_passed = await api_client.post(
        f"/api/v1/tickets/{tid_p}/acceptance",
        json={"decision": "APPROVED", "comment": "返修验收合格"},
        headers=await ticket_operation_headers(
            api_client, insp_hdr, tid_p, "acceptance"
        ),
    )
    assert r_passed.status_code == 200
    assert r_passed.json()["rework_order"]["status"] == "PASSED"

    # ── Path B & C: Enter MANUAL_REVIEW via dispatch escalate -> SPECIAL_CLOSE &
    # TERMINATE_CANCEL
    t_b = await _create_manual_ticket(
        api_client, insp_hdr, fault_type="FIXTURE_DAMAGED"
    )
    tid_b = int(t_b["id"])
    db = await _dispatch_to_tech1(api_client, admin_hdr, tid_b)
    await api_client.post(
        f"/api/v1/dispatches/{db['id']}/accept",
        headers={**tech1_hdr, "Idempotency-Key": new_idem_key("esc-acc")},
    )
    r_esc = await api_client.post(
        f"/api/v1/dispatches/{db['id']}/escalate",
        json={"escalate_reason": "现场发现供电箱高空作业需特批"},
        headers=tech1_hdr,
    )
    assert r_esc.status_code == 200
    assert r_esc.json()["status"] == "ESCALATED"
    assert r_esc.json()["ticket_status"] == "MANUAL_REVIEW"

    # SPECIAL_CLOSE requires len(reason) >= 10 -> <10 rejected 422 VALIDATION_ERROR
    r_short = await api_client.post(
        f"/api/v1/tickets/{tid_b}/review-resolve",
        json={"resolution": "SPECIAL_CLOSE", "reason": "太短"},
        headers=await ticket_operation_headers(
            api_client, admin_hdr, tid_b, "review_resolve"
        ),
    )
    assert r_short.status_code == 422
    assert r_short.json()["error"]["code"] == "VALIDATION_ERROR"

    # SPECIAL_CLOSE requires urged_at/urged_unit/urge_evidence_ids (evidence on this
    # ticket)
    r_ev = await api_client.post(
        f"/api/v1/tickets/{tid_b}/evidences",
        data={"evidence_type": "INSPECTION_PHOTO"},
        files=[("files", ("urge.jpg", make_static_image("JPEG"), "image/jpeg"))],
        headers=admin_hdr,
    )
    assert r_ev.status_code == 201, r_ev.text
    assert r_ev.json()[0]["ticket_id"] == tid_b
    urge_evidence_id = int(r_ev.json()[0]["id"])

    r_exit2 = await api_client.post(
        f"/api/v1/tickets/{tid_b}/review-resolve",
        json={
            "resolution": "SPECIAL_CLOSE",
            "reason": "经核实已合并市政改造工程特批关单",
            "urged_at": datetime.now(UTC).isoformat(),
            "urged_unit": "郑州市市政设施维护单位",
            "urge_evidence_ids": [urge_evidence_id],
        },
        headers=await ticket_operation_headers(
            api_client, admin_hdr, tid_b, "review_resolve"
        ),
    )
    assert r_exit2.status_code == 200
    assert r_exit2.json()["status"] == "CLOSED"

    # Exit 3: TERMINATE_CANCEL (and rework_order terminal CANCELLED / PASSED checks)
    t_c = await _create_manual_ticket(
        api_client,
        insp_hdr,
        fault_type="FLICKERING",
        manual_note="现场确认灯具持续闪烁",
    )
    tid_c = int(t_c["id"])
    dc = await _dispatch_to_tech1(api_client, admin_hdr, tid_c)
    await api_client.post(
        f"/api/v1/dispatches/{dc['id']}/accept",
        headers={**tech1_hdr, "Idempotency-Key": new_idem_key("esc-acc2")},
    )
    await api_client.post(
        f"/api/v1/dispatches/{dc['id']}/escalate",
        json={"escalate_reason": "该点位市政拆迁撤销"},
        headers=tech1_hdr,
    )
    r_exit3 = await api_client.post(
        f"/api/v1/tickets/{tid_c}/review-resolve",
        json={"resolution": "TERMINATE_CANCEL", "reason": "市政拆除终止工单"},
        headers=await ticket_operation_headers(
            api_client, admin_hdr, tid_c, "review_resolve"
        ),
    )
    assert r_exit3.status_code == 200
    assert r_exit3.json()["status"] == "CANCELLED"

    # Verify rework_orders terminal rows & >=3 illegal transitions on rework_orders
    async with AsyncSession(async_engine, expire_on_commit=False) as s:
        rw_statuses = {
            row[0]: row[1]
            for row in (
                await s.execute(select(ReworkOrder.id, ReworkOrder.status))
            ).all()
        }
        assert rw_statuses[rw1["id"]] == "CANCELLED"
        assert rw_statuses[rw2["id"]] == "CANCELLED"
        assert rw_statuses[rw3["id"]] == "CLOSED_BY_REVIEW"
        assert "PASSED" in rw_statuses.values()

        for rwid, bad_dst in (
            (rw1["id"], "IN_REPAIR"),
            (rw3["id"], "PENDING_DISPATCH"),
            (r_passed.json()["rework_order"]["id"], "DISPATCHED"),
        ):
            rw_row = await s.scalar(select(ReworkOrder).where(ReworkOrder.id == rwid))
            assert rw_row is not None
            with pytest.raises(AppError) as exc_rw:
                await transition_rework(s, rw_row, to_status=bad_dst)
            assert exc_rw.value.code == INVALID_STATE_TRANSITION


async def test_notification_terminal_sent_and_three_illegal_transitions_via_api(
    api_client: AsyncClient,
    async_engine: AsyncEngine,
) -> None:
    """Cover notification terminal SENT and >=3 illegal transitions via API."""
    admin_hdr = await auth_headers_for(api_client, "admin")
    insp_hdr = await auth_headers_for(api_client, "inspector1")

    t = await _create_manual_ticket(api_client, insp_hdr, fault_type="LAMP_OUT")
    assert t["status"] == "PENDING_DISPATCH"

    # Pending notification exists right after ticket creation
    async with AsyncSession(async_engine, expire_on_commit=False) as s:
        notif = await s.scalar(
            select(NotificationTask)
            .where(NotificationTask.related_ticket_id == t["id"])
            .order_by(NotificationTask.id.asc())
        )
        assert notif is not None
        assert notif.status == "PENDING"
        nid = notif.id

    # Illegal 1 & 2: PENDING cannot /retry or /acknowledge (only DEAD_LETTER allowed)
    r_bad1 = await api_client.post(
        f"/api/v1/notifications/{nid}/retry", headers=admin_hdr
    )
    assert r_bad1.status_code == 422
    assert r_bad1.json()["error"]["code"] == "INVALID_STATE_TRANSITION"

    r_bad2 = await api_client.post(
        f"/api/v1/notifications/{nid}/acknowledge", headers=admin_hdr
    )
    assert r_bad2.status_code == 422
    assert r_bad2.json()["error"]["code"] == "INVALID_STATE_TRANSITION"

    # Advance notification through domain transitions: PENDING -> PROCESSING ->
    # DEAD_LETTER
    async with AsyncSession(async_engine, expire_on_commit=False) as s:
        notif_row = await s.scalar(
            select(NotificationTask).where(NotificationTask.id == nid)
        )
        assert notif_row is not None
        await transition_notification(s, notif_row, to_status="PROCESSING")
        notif_row.attempt_count = notif_row.max_attempts
        await transition_notification(
            s,
            notif_row,
            to_status="DEAD_LETTER",
            last_error="simulated gateway delivery exhausted",
        )
        await s.commit()

    r_dl = await api_client.get("/api/v1/notifications/dead-letters", headers=admin_hdr)
    assert r_dl.status_code == 200
    assert any(item["id"] == nid for item in r_dl.json()["items"])

    r_ack = await api_client.post(
        f"/api/v1/notifications/{nid}/acknowledge", headers=admin_hdr
    )
    assert r_ack.status_code == 200
    assert r_ack.json()["status"] == "SENT"

    # Illegal 3 & 4: terminal SENT cannot /retry or /acknowledge
    for suffix in ("retry", "acknowledge"):
        r_bad_term = await api_client.post(
            f"/api/v1/notifications/{nid}/{suffix}",
            headers=admin_hdr,
        )
        assert r_bad_term.status_code == 422
        assert r_bad_term.json()["error"]["code"] == "INVALID_STATE_TRANSITION"


# ── FR-29 entity-audit coverage (merged from test_fr29_*_audit.py) ──


@dataclass(frozen=True)
class Actor:
    headers: dict[str, str]
    account_id: int


@dataclass(frozen=True)
class AcceptanceCase:
    admin: Actor
    inspector: Actor
    technician: Actor
    ticket_id: int


async def _login_acceptance(client: AsyncClient, username: str) -> Actor:
    session = await login_user(client, username)
    return Actor(
        headers={"Authorization": f"Bearer {session['access_token']}"},
        account_id=session["account"]["id"],
    )


@pytest_asyncio.fixture
async def acceptance_case(api_client: AsyncClient) -> AcceptanceCase:
    admin = await _login_acceptance(api_client, "admin")
    inspector = await _login_acceptance(api_client, "inspector1")
    technician = await _login_acceptance(api_client, "tech1")
    ticket = await _create_manual_ticket(api_client, inspector.headers)
    assert ticket["status"] == "PENDING_DISPATCH"
    return AcceptanceCase(admin, inspector, technician, ticket["id"])


async def _open_rework(client: AsyncClient, case: AcceptanceCase) -> int:
    dispatch = await _dispatch_to_tech1(client, case.admin.headers, case.ticket_id)
    await _accept_and_complete(client, case.technician.headers, dispatch["id"])
    rejected = await client.post(
        f"/api/v1/tickets/{case.ticket_id}/acceptance",
        json={"decision": "REJECTED", "comment": "照度仍不达标"},
        headers=await ticket_operation_headers(
            client, case.inspector.headers, case.ticket_id, "acceptance"
        ),
    )
    assert rejected.status_code == 200, rejected.text
    body = rejected.json()
    assert body["ticket"]["status"] == "REWORK_PENDING_DISPATCH"
    assert body["rework_order"]["status"] == "PENDING_DISPATCH"
    return int(body["rework_order"]["id"])


@dataclass(frozen=True)
class AuditRow:
    resource_type: str
    resource_id: int
    action: str
    from_status: str | None = None
    to_status: str | None = None
    idempotency_key: str | None = None


async def _committed_audits(engine: AsyncEngine, request_id: UUID) -> list[AuditLog]:
    async with AsyncSession(engine) as session:
        return list(
            await session.scalars(
                select(AuditLog).where(AuditLog.request_id == request_id)
            )
        )


async def _assert_acceptance_audits(
    client: AsyncClient,
    engine: AsyncEngine,
    case: AcceptanceCase,
    actor: Actor,
    response: Response,
    request_id: UUID,
    expected: list[AuditRow],
) -> set[int]:
    rows = await _committed_audits(engine, request_id)
    observed = Counter[AuditRow]()
    for row in rows:
        assert row.ticket_id == case.ticket_id
        assert row.actor_account_id == actor.account_id
        assert row.method == "POST"
        assert row.path == response.request.url.path
        assert row.response_status == 200
        assert row.error_code is None
        assert row.resource_id is not None
        snapshot = row.business_snapshot_json or {}
        assert ("from_status" in snapshot) == ("to_status" in snapshot)
        if "from_status" in snapshot:
            assert (
                snapshot["from_status"] is not None
                and snapshot["to_status"] is not None
            )
        observed[
            AuditRow(
                row.resource_type,
                row.resource_id,
                row.action,
                snapshot.get("from_status"),
                snapshot.get("to_status"),
                row.idempotency_key,
            )
        ] += 1
    assert observed == Counter(expected)

    found = await client.get(
        "/api/v1/audit-logs",
        params={"request_id": str(request_id)},
        headers=case.admin.headers,
    )
    assert found.status_code == 200, found.text
    body = found.json()
    sql_rows = {row.id: row for row in rows}
    assert body["total"] == len(body["items"]) == len(sql_rows)
    assert {item["id"] for item in body["items"]} == sql_rows.keys()
    for item in body["items"]:
        row = sql_rows[item["id"]]
        assert item["request_id"] == str(request_id)
        assert item["resource_type"] == row.resource_type
        assert item["resource_id"] == str(row.resource_id)
        assert item["action"] == row.action
        assert item["idempotency_key"] == row.idempotency_key
        assert item["business_snapshot_json"] == row.business_snapshot_json
    return set(sql_rows)


async def _assert_replay(
    client: AsyncClient,
    engine: AsyncEngine,
    case: AcceptanceCase,
    actor: Actor,
    response: Response,
    request_id: UUID,
    headers: dict[str, str],
    payload: dict[str, object],
    expected: list[AuditRow],
) -> None:
    audit_ids = await _assert_acceptance_audits(
        client, engine, case, actor, response, request_id, expected
    )
    replay_request_id = uuid4()
    replay = await client.post(
        response.request.url.path,
        json=payload,
        headers={**headers, "X-Request-Id": str(replay_request_id)},
    )
    assert replay.status_code == 200, replay.text
    assert replay.json() == response.json()
    assert not await _committed_audits(engine, replay_request_id)
    assert (
        await _assert_acceptance_audits(
            client, engine, case, actor, response, request_id, expected
        )
        == audit_ids
    )


# Resource type, resource ID, action, previous status, new status, replay key.
type AuditTransition = tuple[str, int, str, str | None, str, str | None]


@dataclass(frozen=True)
class DispatchCase:
    ticket_id: int
    rework_id: int | None
    admin: dict[str, str]
    admin_id: int
    technician: dict[str, str]
    technician_id: int


async def _login_dispatch(
    client: AsyncClient, username: str
) -> tuple[dict[str, str], int]:
    login = await login_user(client, username)
    return {"Authorization": f"Bearer {login['access_token']}"}, login["account"]["id"]


@pytest_asyncio.fixture(params=[False, True], ids=["ordinary", "rework"])
async def dispatch_case(
    api_client: AsyncClient, request: pytest.FixtureRequest
) -> DispatchCase:
    admin, admin_id = await _login_dispatch(api_client, "admin")
    technician, technician_id = await _login_dispatch(api_client, "tech1")
    inspector, _ = await _login_dispatch(api_client, "inspector1")
    ticket = await _create_manual_ticket(api_client, inspector)
    ticket_id = ticket["id"]
    assert ticket["status"] == "PENDING_DISPATCH"

    rework_id = None
    if request.param:
        initial = await _dispatch_to_tech1(api_client, admin, ticket_id)
        await _accept_and_complete(api_client, technician, initial["id"])
        rejected = await api_client.post(
            f"/api/v1/tickets/{ticket_id}/acceptance",
            json={"decision": "REJECTED", "comment": "照度仍不达标"},
            headers=await ticket_operation_headers(
                api_client, inspector, ticket_id, "acceptance"
            ),
        )
        assert rejected.status_code == 200, rejected.text
        body = rejected.json()
        assert body["ticket"]["status"] == "REWORK_PENDING_DISPATCH"
        assert body["rework_order"]["status"] == "PENDING_DISPATCH"
        rework_id = body["rework_order"]["id"]

    return DispatchCase(
        ticket_id, rework_id, admin, admin_id, technician, technician_id
    )


async def _assert_dispatch_audits(
    client: AsyncClient,
    case: DispatchCase,
    response: Response,
    request_id: str,
    actor_id: int,
    expected: list[AuditTransition],
    *,
    scan: bool = False,
) -> set[int]:
    result = await client.get(
        "/api/v1/audit-logs",
        params={"request_id": request_id},
        headers=case.admin,
    )
    assert result.status_code == 200, result.text
    body = result.json()
    assert body["total"] == len(body["items"])
    observed = Counter[AuditTransition]()
    row_ids = set()
    for row in body["items"]:
        assert row["request_id"] == request_id
        assert row["ticket_id"] == case.ticket_id
        assert row["actor_account_id"] == actor_id
        assert row["method"] == "POST"
        assert row["path"] == response.request.url.path
        assert row["response_status"] == response.status_code
        assert row["error_code"] is None
        row_ids.add(row["id"])
        snapshot = row["business_snapshot_json"]
        if scan and row["action"] == "SLA_TIMEOUT_MARKED":
            assert "from_status" not in snapshot and "to_status" not in snapshot
            continue
        observed[
            (
                row["resource_type"],
                int(row["resource_id"]),
                row["action"],
                snapshot["from_status"],
                snapshot["to_status"],
                row["idempotency_key"],
            )
        ] += 1
    assert observed == Counter(expected)
    return row_ids


async def _assignment_payload(
    client: AsyncClient, case: DispatchCase, username: str
) -> dict[str, int]:
    response = await client.get(
        f"/api/v1/tickets/{case.ticket_id}/dispatch-candidates", headers=case.admin
    )
    assert response.status_code == 200, response.text
    candidate = next(
        item for item in response.json()["candidates"] if item["username"] == username
    )
    return {
        "technician_account_id": candidate["account_id"],
        "scope_authorization_id": candidate["scope_authorization_id"],
    }


async def _dispatch_and_check(
    client: AsyncClient, case: DispatchCase, *, ticket_before: str
) -> Response:
    headers = await ticket_operation_headers(
        client, case.admin, case.ticket_id, "dispatch"
    )
    request_id = str(uuid4())
    response = await client.post(
        f"/api/v1/tickets/{case.ticket_id}/dispatch",
        json=await _assignment_payload(client, case, "tech1"),
        headers={**headers, "X-Request-Id": request_id},
    )
    assert response.status_code == 201, response.text
    dispatch = response.json()
    assert dispatch["status"] == "PENDING_ACCEPT"
    assert dispatch["ticket_status"] == "DISPATCHED"
    assert dispatch["rework_order_id"] == case.rework_id
    expected: list[AuditTransition] = [
        (
            "DISPATCH",
            dispatch["id"],
            "TICKET_DISPATCHED",
            None,
            "PENDING_ACCEPT",
            headers["Idempotency-Key"],
        ),
        (
            "FAULT_TICKET",
            case.ticket_id,
            "TICKET_DISPATCHED",
            ticket_before,
            "DISPATCHED",
            None,
        ),
    ]
    if case.rework_id is not None:
        expected.append(
            (
                "REWORK",
                case.rework_id,
                "REWORK_DISPATCHED",
                "PENDING_DISPATCH",
                "DISPATCHED",
                None,
            )
        )
    await _assert_dispatch_audits(
        client, case, response, request_id, case.admin_id, expected
    )
    return response


async def _assert_ticket_state(
    client: AsyncClient, case: DispatchCase, ticket_status: str, rework_status: str
) -> None:
    response = await client.get(f"/api/v1/tickets/{case.ticket_id}", headers=case.admin)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == ticket_status
    assert {item["id"]: item["status"] for item in body["rework_orders"]} == (
        {} if case.rework_id is None else {case.rework_id: rework_status}
    )


@pytest.mark.parametrize("rework", [False, True], ids=["ordinary", "rework"])
async def test_acceptance_approval_audits_each_entity_once(
    api_client: AsyncClient,
    async_engine: AsyncEngine,
    acceptance_case: AcceptanceCase,
    rework: bool,
) -> None:
    case = acceptance_case
    rework_id = await _open_rework(api_client, case) if rework else None
    dispatch = await _dispatch_to_tech1(api_client, case.admin.headers, case.ticket_id)
    assert dispatch["rework_order_id"] == rework_id
    await _accept_and_complete(api_client, case.technician.headers, dispatch["id"])

    headers = await ticket_operation_headers(
        api_client, case.inspector.headers, case.ticket_id, "acceptance"
    )
    payload: dict[str, object] = {"decision": "APPROVED", "comment": "现场复测照度达标"}
    request_id = uuid4()
    approved = await api_client.post(
        f"/api/v1/tickets/{case.ticket_id}/acceptance",
        json=payload,
        headers={**headers, "X-Request-Id": str(request_id)},
    )
    assert approved.status_code == 200, approved.text
    body = approved.json()
    assert body["decision"] == "APPROVED"
    assert body["ticket"]["status"] == "CLOSED"
    expected = [
        AuditRow(
            "ACCEPTANCE",
            body["acceptance_id"],
            "ACCEPTANCE_APPROVED",
            idempotency_key=headers["Idempotency-Key"],
        ),
        AuditRow(
            "FAULT_TICKET",
            case.ticket_id,
            "ACCEPTANCE_APPROVED",
            "PENDING_ACCEPTANCE",
            "CLOSED",
        ),
    ]
    if rework_id is None:
        assert body["rework_order"] is None
    else:
        assert body["rework_order"]["id"] == rework_id
        assert body["rework_order"]["status"] == "PASSED"
        expected.append(
            AuditRow(
                "REWORK", rework_id, "REWORK_PASSED", "PENDING_ACCEPTANCE", "PASSED"
            )
        )
    await _assert_replay(
        api_client,
        async_engine,
        case,
        case.inspector,
        approved,
        request_id,
        headers,
        payload,
        expected,
    )

    async with AsyncSession(async_engine) as session:
        record_ids = list(
            await session.scalars(
                select(AcceptanceRecord.id).where(
                    AcceptanceRecord.ticket_id == case.ticket_id,
                    AcceptanceRecord.decision == "APPROVED",
                )
            )
        )
        assert record_ids == [body["acceptance_id"]]
        ticket = await session.get(FaultTicket, case.ticket_id)
        assert ticket is not None and ticket.status == "CLOSED"
        if rework_id is not None:
            order = await session.get(ReworkOrder, rework_id)
            assert order is not None and order.status == "PASSED"


@pytest.mark.parametrize(
    ("resolution", "ticket_status", "rework_status"),
    [
        pytest.param(
            "APPROVE_REASSIGN", "PENDING_DISPATCH", "CLOSED_BY_REVIEW", id="reassign"
        ),
        pytest.param("SPECIAL_CLOSE", "CLOSED", "CLOSED_BY_REVIEW", id="special-close"),
        pytest.param("TERMINATE_CANCEL", "CANCELLED", "CANCELLED", id="terminate"),
    ],
)
async def test_manual_review_resolution_audits_each_entity_once(
    api_client: AsyncClient,
    async_engine: AsyncEngine,
    acceptance_case: AcceptanceCase,
    resolution: str,
    ticket_status: str,
    rework_status: str,
) -> None:
    case = acceptance_case
    rework_id = await _open_rework(api_client, case)
    dispatch = await _dispatch_to_tech1(api_client, case.admin.headers, case.ticket_id)
    assert dispatch["rework_order_id"] == rework_id
    dispatch_id = dispatch["id"]
    accepted = await api_client.post(
        f"/api/v1/dispatches/{dispatch_id}/accept",
        headers={
            **case.technician.headers,
            "Idempotency-Key": new_idem_key("audit-accept"),
        },
    )
    assert accepted.status_code == 200, accepted.text
    escalated = await api_client.post(
        f"/api/v1/dispatches/{dispatch_id}/escalate",
        json={"escalate_reason": "现场条件超出返修方案，需要管理员复核"},
        headers=case.technician.headers,
    )
    assert escalated.status_code == 200, escalated.text
    assert escalated.json()["status"] == "ESCALATED"
    assert escalated.json()["ticket_status"] == "MANUAL_REVIEW"

    payload: dict[str, object] = {
        "resolution": resolution,
        "reason": "管理员核实现场处置方案并作出裁决",
    }
    if resolution == "SPECIAL_CLOSE":
        evidence = await api_client.post(
            f"/api/v1/tickets/{case.ticket_id}/evidences",
            data={"evidence_type": "INSPECTION_PHOTO"},
            files={"files": ("urge.jpg", make_static_image("JPEG"), "image/jpeg")},
            headers=case.admin.headers,
        )
        assert evidence.status_code == 201, evidence.text
        (photo,) = evidence.json()
        assert photo["ticket_id"] == case.ticket_id
        payload.update(
            urged_at=datetime.now(UTC).isoformat(),
            urged_unit="市政照明维护单位",
            urge_evidence_ids=[photo["id"]],
        )
    headers = await ticket_operation_headers(
        api_client, case.admin.headers, case.ticket_id, "review_resolve"
    )
    request_id = uuid4()
    resolved = await api_client.post(
        f"/api/v1/tickets/{case.ticket_id}/review-resolve",
        json=payload,
        headers={**headers, "X-Request-Id": str(request_id)},
    )
    assert resolved.status_code == 200, resolved.text
    assert resolved.json()["status"] == ticket_status
    expected = [
        AuditRow(
            "FAULT_TICKET",
            case.ticket_id,
            "MANUAL_REVIEW_RESOLVED",
            "MANUAL_REVIEW",
            ticket_status,
            headers["Idempotency-Key"],
        ),
        AuditRow(
            "REWORK",
            rework_id,
            "MANUAL_REVIEW_RESOLVED",
            "IN_MANUAL_REVIEW",
            rework_status,
        ),
    ]
    if resolution == "TERMINATE_CANCEL":
        expected.append(AuditRow("FAULT_TICKET", case.ticket_id, "TICKET_CANCELLED"))
    await _assert_replay(
        api_client,
        async_engine,
        case,
        case.admin,
        resolved,
        request_id,
        headers,
        payload,
        expected,
    )

    async with AsyncSession(async_engine) as session:
        ticket = await session.get(FaultTicket, case.ticket_id)
        order = await session.get(ReworkOrder, rework_id)
        resolved_dispatch = await session.get(DispatchRecord, dispatch_id)
        assert ticket is not None and ticket.status == ticket_status
        assert order is not None and order.status == rework_status
        assert order.manual_review_decision == resolution
        if resolution == "TERMINATE_CANCEL":
            notices = await session.scalars(
                select(NotificationTask.id).where(
                    NotificationTask.related_ticket_id == case.ticket_id,
                    NotificationTask.event_type == "TICKET_CANCELLED",
                    NotificationTask.recipient_account_id == case.inspector.account_id,
                )
            )
            assert len(notices.all()) == 1
        assert resolved_dispatch is not None and resolved_dispatch.status == "ESCALATED"


@pytest.mark.asyncio
async def test_initial_dispatch_reassign_accept_and_escalate_audit_each_entity(
    api_client: AsyncClient, dispatch_case: DispatchCase
) -> None:
    case = dispatch_case
    ticket_before = (
        "PENDING_DISPATCH" if case.rework_id is None else "REWORK_PENDING_DISPATCH"
    )
    initial = await _dispatch_and_check(api_client, case, ticket_before=ticket_before)
    old_dispatch_id = initial.json()["id"]

    reassign_headers = await ticket_operation_headers(
        api_client, case.admin, case.ticket_id, "reassign"
    )
    request_id = str(uuid4())
    reassigned = await api_client.post(
        f"/api/v1/tickets/{case.ticket_id}/reassign",
        json={
            **await _assignment_payload(api_client, case, "tech2"),
            "reason": "原维修员临时无法到场",
            "escalate": False,
        },
        headers={**reassign_headers, "X-Request-Id": request_id},
    )
    assert reassigned.status_code == 200, reassigned.text
    dispatch = reassigned.json()
    dispatch_id = dispatch["id"]
    assert dispatch_id != old_dispatch_id
    assert dispatch["status"] == "PENDING_ACCEPT"
    assert dispatch["ticket_status"] == "DISPATCHED"
    assert dispatch["rework_order_id"] == case.rework_id
    old_dispatch = await api_client.get(
        f"/api/v1/dispatches/{old_dispatch_id}", headers=case.admin
    )
    assert old_dispatch.status_code == 200, old_dispatch.text
    assert old_dispatch.json()["status"] == "CANCELLED"
    await _assert_dispatch_audits(
        api_client,
        case,
        reassigned,
        request_id,
        case.admin_id,
        [
            (
                "DISPATCH",
                old_dispatch_id,
                "DISPATCH_CANCELLED",
                "PENDING_ACCEPT",
                "CANCELLED",
                None,
            ),
            (
                "DISPATCH",
                dispatch_id,
                "TICKET_REASSIGNED",
                None,
                "PENDING_ACCEPT",
                reassign_headers["Idempotency-Key"],
            ),
        ],
    )

    technician, technician_id = await _login_dispatch(api_client, "tech2")
    request_id = str(uuid4())
    key = new_idem_key("fr29-accept")
    accept_headers = {**technician, "X-Request-Id": request_id, "Idempotency-Key": key}
    accept_url = f"/api/v1/dispatches/{dispatch_id}/accept"
    accepted = await api_client.post(accept_url, headers=accept_headers)
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["status"] == "ACCEPTED"
    assert accepted.json()["ticket_status"] == "IN_REPAIR"
    expected: list[AuditTransition] = [
        (
            "DISPATCH",
            dispatch_id,
            "DISPATCH_ACCEPTED",
            "PENDING_ACCEPT",
            "ACCEPTED",
            key,
        ),
        (
            "FAULT_TICKET",
            case.ticket_id,
            "DISPATCH_ACCEPTED",
            "DISPATCHED",
            "IN_REPAIR",
            None,
        ),
    ]
    if case.rework_id is not None:
        expected.append(
            (
                "REWORK",
                case.rework_id,
                "DISPATCH_ACCEPTED",
                "DISPATCHED",
                "IN_REPAIR",
                None,
            )
        )
    audit_ids = await _assert_dispatch_audits(
        api_client, case, accepted, request_id, technician_id, expected
    )
    replay = await api_client.post(accept_url, headers=accept_headers)
    assert replay.status_code == 200, replay.text
    assert replay.json() == accepted.json()
    assert (
        await _assert_dispatch_audits(
            api_client, case, replay, request_id, technician_id, expected
        )
        == audit_ids
    )

    request_id = str(uuid4())
    escalated = await api_client.post(
        f"/api/v1/dispatches/{dispatch_id}/escalate",
        json={"escalate_reason": "故障需停电审批"},
        headers={**technician, "X-Request-Id": request_id},
    )
    assert escalated.status_code == 200, escalated.text
    assert escalated.json()["status"] == "ESCALATED"
    expected = [
        ("DISPATCH", dispatch_id, "DISPATCH_ESCALATED", "ACCEPTED", "ESCALATED", None),
        (
            "FAULT_TICKET",
            case.ticket_id,
            "DISPATCH_ESCALATED",
            "IN_REPAIR",
            "MANUAL_REVIEW",
            None,
        ),
    ]
    if case.rework_id is not None:
        expected.append(
            (
                "REWORK",
                case.rework_id,
                "DISPATCH_ESCALATED",
                "IN_REPAIR",
                "IN_MANUAL_REVIEW",
                None,
            )
        )
    await _assert_dispatch_audits(
        api_client, case, escalated, request_id, technician_id, expected
    )
    await _assert_ticket_state(api_client, case, "MANUAL_REVIEW", "IN_MANUAL_REVIEW")


@pytest.mark.asyncio
async def test_dispatch_rejections_audit_recovery_and_review_threshold(
    api_client: AsyncClient, dispatch_case: DispatchCase
) -> None:
    case = dispatch_case
    ticket_before = (
        "PENDING_DISPATCH" if case.rework_id is None else "REWORK_PENDING_DISPATCH"
    )
    for reject_count in range(1, 4):
        dispatch = await _dispatch_and_check(
            api_client, case, ticket_before=ticket_before
        )
        dispatch_id = dispatch.json()["id"]
        request_id = str(uuid4())
        key = new_idem_key("fr29-reject")
        rejected = await api_client.post(
            f"/api/v1/dispatches/{dispatch_id}/reject",
            json={"reject_reason": "当前车辆无法进入作业路段"},
            headers={
                **case.technician,
                "X-Request-Id": request_id,
                "Idempotency-Key": key,
            },
        )
        assert rejected.status_code == 200, rejected.text
        assert rejected.json()["status"] == "REJECTED"
        ticket_after = "MANUAL_REVIEW" if reject_count == 3 else "PENDING_DISPATCH"
        rework_after = "IN_MANUAL_REVIEW" if reject_count == 3 else "PENDING_DISPATCH"
        expected: list[AuditTransition] = [
            (
                "DISPATCH",
                dispatch_id,
                "DISPATCH_REJECTED",
                "PENDING_ACCEPT",
                "REJECTED",
                key,
            ),
            (
                "FAULT_TICKET",
                case.ticket_id,
                "DISPATCH_REJECTED",
                "DISPATCHED",
                ticket_after,
                None,
            ),
        ]
        if case.rework_id is not None:
            expected.append(
                (
                    "REWORK",
                    case.rework_id,
                    "DISPATCH_REJECTED",
                    "DISPATCHED",
                    rework_after,
                    None,
                )
            )
        await _assert_dispatch_audits(
            api_client, case, rejected, request_id, case.technician_id, expected
        )
        await _assert_ticket_state(api_client, case, ticket_after, rework_after)
        ticket_before = ticket_after


@pytest.mark.asyncio
async def test_dispatch_timeout_scan_audits_each_reclaimed_entity_once(
    api_client: AsyncClient,
    dispatch_case: DispatchCase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tomori.api.v1 import operations
    from tomori.services.sla import run_sla_scan

    case = dispatch_case
    ticket_before = (
        "PENDING_DISPATCH" if case.rework_id is None else "REWORK_PENDING_DISPATCH"
    )
    dispatched = await _dispatch_and_check(
        api_client, case, ticket_before=ticket_before
    )
    dispatch = dispatched.json()
    dispatch_id = dispatch["id"]
    deadline = datetime.fromisoformat(dispatch["accept_deadline_at"])
    monkeypatch.setattr(
        operations,
        "run_sla_scan",
        partial(run_sla_scan, now=deadline + timedelta(seconds=1)),
    )

    request_id = str(uuid4())
    scanned = await api_client.post(
        "/api/v1/sla/scan", headers={**case.admin, "X-Request-Id": request_id}
    )
    assert scanned.status_code == 200, scanned.text
    assert scanned.json()["timeout_reassigned"] == 1
    reclaimed = await api_client.get(
        f"/api/v1/dispatches/{dispatch_id}", headers=case.admin
    )
    assert reclaimed.status_code == 200, reclaimed.text
    assert reclaimed.json()["status"] == "TIMEOUT_REASSIGNED"
    await _assert_ticket_state(api_client, case, "PENDING_DISPATCH", "PENDING_DISPATCH")
    action = "DISPATCH_TIMEOUT_REASSIGNED"
    expected: list[AuditTransition] = [
        ("DISPATCH", dispatch_id, action, "PENDING_ACCEPT", "TIMEOUT_REASSIGNED", None),
        (
            "FAULT_TICKET",
            case.ticket_id,
            action,
            "DISPATCHED",
            "PENDING_DISPATCH",
            None,
        ),
    ]
    if case.rework_id is not None:
        expected.append(
            ("REWORK", case.rework_id, action, "DISPATCHED", "PENDING_DISPATCH", None)
        )
    await _assert_dispatch_audits(
        api_client, case, scanned, request_id, case.admin_id, expected, scan=True
    )

    request_id = str(uuid4())
    rescanned = await api_client.post(
        "/api/v1/sla/scan", headers={**case.admin, "X-Request-Id": request_id}
    )
    assert rescanned.status_code == 200, rescanned.text
    assert rescanned.json()["timeout_reassigned"] == 0
    await _assert_dispatch_audits(
        api_client, case, rescanned, request_id, case.admin_id, [], scan=True
    )


@pytest.mark.asyncio
async def test_rework_completion_and_rejection_audit_each_entity(
    api_client: AsyncClient, async_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    admin = await auth_headers_for(api_client, "admin")
    inspector = await auth_headers_for(api_client, "inspector1")
    technician = await auth_headers_for(api_client, "tech1")
    ticket = await _create_manual_ticket(api_client, inspector)
    ticket_id = ticket["id"]
    initial = await _dispatch_to_tech1(api_client, admin, ticket_id)
    await _accept_and_complete(api_client, technician, initial["id"])
    reject_url = f"/api/v1/tickets/{ticket_id}/acceptance"
    reject_payload = {"decision": "REJECTED", "comment": "照度仍不达标"}
    first = await api_client.post(
        reject_url,
        json=reject_payload,
        headers=await ticket_operation_headers(
            api_client, inspector, ticket_id, "acceptance"
        ),
    )
    assert first.status_code == 200, first.text
    old_rework_id = first.json()["rework_order"]["id"]
    dispatch = await _dispatch_to_tech1(api_client, admin, ticket_id)
    dispatch_id = dispatch["id"]
    accepted = await api_client.post(
        f"/api/v1/dispatches/{dispatch_id}/accept",
        headers={**technician, "Idempotency-Key": new_idem_key("audit-accept")},
    )
    assert accepted.status_code == 200, accepted.text
    complete_url = f"/api/v1/dispatches/{dispatch_id}/complete"
    now = datetime.now(UTC)
    complete_payload = {
        **SAFETY_OK,
        "arrived_at": (now - timedelta(minutes=20)).isoformat(),
        "repair_started_at": (now - timedelta(minutes=15)).isoformat(),
        "repair_finished_at": now.isoformat(),
        "root_cause": "驱动电源故障",
        "repair_summary": "更换电源模块",
        "materials": [],
    }
    complete_headers = {**technician, "Idempotency-Key": new_idem_key("audit-complete")}

    type StateChange = tuple[str, int, str, str]

    async def verify_audits(
        session: AsyncSession,
        request_id: UUID,
        state_changes: Sequence[StateChange],
        operation: tuple[str, str, str],
    ) -> tuple[AuditLog, Sequence[AuditLog]]:
        rows = (
            await session.scalars(
                select(AuditLog).where(AuditLog.request_id == request_id)
            )
        ).all()
        observed = []
        for row in rows:
            snapshot = row.business_snapshot_json or {}
            if "from_status" in snapshot:
                assert row.idempotency_key is None
                observed.append(
                    (
                        row.resource_type,
                        row.resource_id,
                        snapshot["from_status"],
                        snapshot["to_status"],
                    )
                )
        assert sorted(observed) == sorted(state_changes)
        (primary,) = (row for row in rows if row.idempotency_key is not None)
        assert (
            primary.action,
            primary.resource_type,
            primary.idempotency_key,
        ) == operation
        assert "to_status" not in (primary.business_snapshot_json or {})
        assert all(
            row.ticket_id == ticket_id
            and row.actor_account_id == primary.actor_account_id
            for row in rows
        )
        return primary, rows

    async def exercise(
        url: str,
        payload: Mapping[str, object],
        headers: Mapping[str, str],
        state_changes: Sequence[StateChange],
        action: str,
        resource_type: str,
        expected_status: str,
    ) -> tuple[Response, int | None]:
        request_id = uuid4()
        headers = {**headers, "X-Request-Id": str(request_id)}
        marker = "fail after business rows and entity audits have flushed"
        commit = AsyncSession.commit
        observed_failure = False
        operation = (action, resource_type, headers["Idempotency-Key"])

        async def fail_commit(session: AsyncSession) -> None:
            nonlocal observed_failure
            await verify_audits(session, request_id, state_changes, operation)
            observed_failure = True
            raise RuntimeError(marker)

        with monkeypatch.context() as patch:
            patch.setattr(AsyncSession, "commit", fail_commit)
            with pytest.raises(RuntimeError, match=marker):
                await api_client.post(url, json=payload, headers=headers)
        assert observed_failure
        assert AsyncSession.commit is commit
        async with AsyncSession(async_engine) as session:
            assert (
                await session.scalar(
                    select(AuditLog.id).where(AuditLog.request_id == request_id)
                )
                is None
            )
        detail = await api_client.get(f"/api/v1/tickets/{ticket_id}", headers=admin)
        assert detail.status_code == 200, detail.text
        assert detail.json()["status"] == expected_status
        result = await api_client.post(url, json=payload, headers=headers)
        assert result.status_code == 200, result.text
        async with AsyncSession(async_engine) as session:
            primary, rows = await verify_audits(
                session, request_id, state_changes, operation
            )
            primary_id, audit_ids = primary.resource_id, {row.id for row in rows}
        for entity, entity_id, before, after in state_changes:
            found = await api_client.get(
                "/api/v1/audit-logs",
                params={
                    "request_id": str(request_id),
                    "resource_type": entity,
                    "resource_id": entity_id,
                },
                headers=admin,
            )
            assert found.status_code == 200, found.text
            (item,) = found.json()["items"]
            assert (
                item["business_snapshot_json"]["from_status"],
                item["business_snapshot_json"]["to_status"],
            ) == (before, after)
        replay = await api_client.post(url, json=payload, headers=headers)
        assert replay.status_code == 200 and replay.json() == result.json()
        async with AsyncSession(async_engine) as session:
            _, rows = await verify_audits(session, request_id, state_changes, operation)
            assert {row.id for row in rows} == audit_ids
        return result, primary_id

    completed, repair_id = await exercise(
        complete_url,
        complete_payload,
        complete_headers,
        [
            ("FAULT_TICKET", ticket_id, "IN_REPAIR", "PENDING_ACCEPTANCE"),
            ("DISPATCH", dispatch_id, "ACCEPTED", "COMPLETED"),
            ("REWORK", old_rework_id, "IN_REPAIR", "PENDING_ACCEPTANCE"),
        ],
        "REPAIR_COMPLETED",
        "REPAIR",
        "IN_REPAIR",
    )
    assert repair_id == completed.json()["repair_process_id"]
    rejected, acceptance_id = await exercise(
        reject_url,
        reject_payload,
        await ticket_operation_headers(api_client, inspector, ticket_id, "acceptance"),
        [
            (
                "FAULT_TICKET",
                ticket_id,
                "PENDING_ACCEPTANCE",
                "REWORK_PENDING_DISPATCH",
            ),
            ("REWORK", old_rework_id, "PENDING_ACCEPTANCE", "CANCELLED"),
        ],
        "ACCEPTANCE_REJECTED",
        "ACCEPTANCE",
        "PENDING_ACCEPTANCE",
    )
    assert acceptance_id == rejected.json()["acceptance_id"]
    assert rejected.json()["rework_order"]["id"] != old_rework_id
    assert rejected.json()["rework_order"]["status"] == "PENDING_DISPATCH"
