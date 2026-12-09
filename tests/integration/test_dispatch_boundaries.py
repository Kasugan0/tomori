(
    """P0-3 dispatch boundaries: accept_deadlin"""
    """e, reject>=3, complete detail, reassign/"""
    """timeout.\n\nAll flows use the real API + r"""
    """eal PG17; `accept_deadline_at` is backda"""
    """ted via ORM column\nupdate (a timestamp f"""
    """ield, not a status field) exactly like e"""
    """xisting SLA tests.\n"""
)

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from integration.conftest import (
    auth_headers_for,
    new_idem_key,
    ticket_operation_headers,
)
from tomori.models.account import Account
from tomori.models.audit_log import AuditLog
from tomori.models.dispatch_record import DispatchRecord
from tomori.models.fault_ticket import FaultTicket
from tomori.models.notification_task import NotificationTask
from tomori.services.dispatching.service import accept_dispatch
from tomori.services.exceptions import AppError

SAFETY_OK: dict[str, Any] = {
    "electrical_safety_checked": True,
    "safety_checklist": {
        "power_isolated": True,
        "voltage_verified_zero": True,
        "insulation_intact": True,
        "grounding_connected": True,
        "ppe_worn": True,
    },
    "safety_note": "已断电验电并完成个人防护穿戴",
}


def _err(resp: Any) -> dict[str, Any]:
    err: dict[str, Any] = resp.json()["error"]
    return err


async def _create_ticket_and_dispatch(
    api_client: AsyncClient,
    *,
    point_code: str = "SL-ZZ-JS-0001",
    username: str = "tech1",
    title: str = "P0-3 边界工单",
    fault_type: str = "LAMP_OUT",
) -> tuple[int, int]:
    (
        """Create manual ticket -> dispatch to `use"""
        """rname`. Returns (ticket_id, dispatch_id)"""
        """."""
    )
    admin_hdr = await auth_headers_for(api_client, "admin")
    tid = await _create_ticket(api_client, admin_hdr, point_code, title, fault_type)
    did = await _dispatch_ticket(api_client, admin_hdr, tid, username)
    return tid, did


async def _create_ticket(
    api_client: AsyncClient,
    admin_hdr: dict[str, str],
    point_code: str = "SL-ZZ-JS-0001",
    title: str = "P0-3 边界工单",
    fault_type: str = "LAMP_OUT",
) -> int:
    insp_hdr = await auth_headers_for(api_client, "inspector1")
    pts = (await api_client.get("/api/v1/lighting-points", headers=admin_hdr)).json()[
        "items"
    ]
    pt = next(p for p in pts if p["point_code"] == point_code)
    r_t = await api_client.post(
        "/api/v1/tickets",
        json={
            "lighting_point_id": pt["id"],
            "fault_type": fault_type,
            "title": title,
            "safety_flag": False,
        },
        headers={**insp_hdr, "Idempotency-Key": new_idem_key("p03t")},
    )
    assert r_t.status_code == 201, r_t.text
    return int(r_t.json()["id"])


async def _dispatch_ticket(
    api_client: AsyncClient, admin_hdr: dict[str, str], tid: int, username: str
) -> int:
    cands = (
        await api_client.get(
            f"/api/v1/tickets/{tid}/dispatch-candidates", headers=admin_hdr
        )
    ).json()["candidates"]
    cand = next(c for c in cands if c["username"] == username)
    r_d = await api_client.post(
        f"/api/v1/tickets/{tid}/dispatch",
        json={
            "technician_account_id": cand["account_id"],
            "scope_authorization_id": cand["scope_authorization_id"],
        },
        headers=await ticket_operation_headers(api_client, admin_hdr, tid, "dispatch"),
    )
    assert r_d.status_code == 201, r_d.text
    return int(r_d.json()["id"])


async def _ticket_notifications(
    async_engine: AsyncEngine, tid: int
) -> Sequence[NotificationTask]:
    async with AsyncSession(async_engine) as session:
        return (
            await session.scalars(
                select(NotificationTask).where(
                    NotificationTask.related_ticket_id == tid
                )
            )
        ).all()


def _notification_counts(
    notifications: Sequence[NotificationTask],
) -> Counter[tuple[str, int, int | None]]:
    return Counter(
        (n.event_type, n.recipient_account_id, n.related_dispatch_id)
        for n in notifications
    )


async def test_dispatch_accept_after_accept_deadline_returns_422_exact_code(
    api_client: AsyncClient,
    async_engine: AsyncEngine,
) -> None:
    """accept_deadline_at elapsed -> accept must return 422 INVALID_STATE_TRANSITION."""
    tech1_hdr = await auth_headers_for(api_client, "tech1")
    tid, did = await _create_ticket_and_dispatch(api_client, title="P0-3 接单超时边界")

    # Backdate accept_deadline_at (column, not status) 1 second past
    past = datetime.now(UTC) - timedelta(seconds=1)
    async with AsyncSession(async_engine, expire_on_commit=False) as s:
        await s.execute(
            text(
                "UPDATE dispatch_records SET accept_deadline_at = :past WHERE id = :did"
            ),
            {"past": past, "did": did},
        )
        await s.commit()

    r = await api_client.post(
        f"/api/v1/dispatches/{did}/accept",
        headers={**tech1_hdr, "Idempotency-Key": new_idem_key("p03-acc")},
    )
    assert r.status_code == 422, r.text
    err = _err(r)
    assert err["code"] == "INVALID_STATE_TRANSITION"
    assert err["details"]["accept_deadline_at"] is not None


@pytest.mark.parametrize("late", [False, True])
async def test_accept_deadline_exact_and_one_microsecond_late(
    api_client: AsyncClient, async_engine: AsyncEngine, late: bool
) -> None:
    ticket_id, dispatch_id = await _create_ticket_and_dispatch(
        api_client, title="精确接单边界"
    )
    async with (
        AsyncSession(async_engine, expire_on_commit=False) as session,
        session.begin(),
    ):
        dispatch = await session.get(DispatchRecord, dispatch_id)
        actor = await session.scalar(select(Account).where(Account.username == "tech1"))
        assert dispatch is not None and actor is not None
        deadline = dispatch.accept_deadline_at
        now = deadline + timedelta(microseconds=int(late))
        if late:
            with pytest.raises(AppError) as error:
                await accept_dispatch(
                    session,
                    dispatch_id=dispatch_id,
                    actor=actor,
                    actor_role_code="TECHNICIAN",
                    now=now,
                )
            assert error.value.code == "INVALID_STATE_TRANSITION"
        else:
            accepted, ticket, _ = await accept_dispatch(
                session,
                dispatch_id=dispatch_id,
                actor=actor,
                actor_role_code="TECHNICIAN",
                now=now,
            )
            assert accepted.status == "ACCEPTED"
            assert accepted.accepted_at == deadline
            assert ticket.id == ticket_id and ticket.status == "IN_REPAIR"
    async with AsyncSession(async_engine) as session:
        persisted = await session.get(DispatchRecord, dispatch_id)
        assert persisted is not None
        assert persisted.status == ("PENDING_ACCEPT" if late else "ACCEPTED")


async def test_dispatch_reject_count_three_escalates_to_manual_review(
    api_client: AsyncClient,
    async_engine: AsyncEngine,
) -> None:
    (
        """3 consecutive rejects -> ticket MANUAL_R"""
        """EVIEW, count==3, MANUAL_REVIEW_REQUIRED """
        """notif."""
    )
    admin_hdr = await auth_headers_for(api_client, "admin")
    tech1_hdr = await auth_headers_for(api_client, "tech1")

    tid, did = await _create_ticket_and_dispatch(api_client, title="P0-3 三拒升级")

    rounds = []
    for round_no in range(1, 4):
        if round_no > 1:
            # PENDING_DISPATCH after previous reject -> dispatch again
            cands = (
                await api_client.get(
                    f"/api/v1/tickets/{tid}/dispatch-candidates", headers=admin_hdr
                )
            ).json()["candidates"]
            cand = next(c for c in cands if c["username"] == "tech1")
            r_d = await api_client.post(
                f"/api/v1/tickets/{tid}/dispatch",
                json={
                    "technician_account_id": cand["account_id"],
                    "scope_authorization_id": cand["scope_authorization_id"],
                },
                headers=await ticket_operation_headers(
                    api_client, admin_hdr, tid, "dispatch"
                ),
            )
            did = int(r_d.json()["id"])
        # Reject is only legal from PENDING_ACCEPT (dispatch state machine B edges) — do
        # NOT accept.
        idem_key = new_idem_key(f"p03-rj{round_no}")
        r_rej = await api_client.post(
            f"/api/v1/dispatches/{did}/reject",
            json={"reject_reason": f"第{round_no}次现场不具备维修条件"},
            headers={**tech1_hdr, "Idempotency-Key": idem_key},
        )
        assert r_rej.status_code == 200, r_rej.text
        body = r_rej.json()
        assert body["status"] == "REJECTED"
        rounds.append((did, idem_key, r_rej.headers["X-Request-Id"]))

    async with AsyncSession(async_engine, expire_on_commit=False) as s:
        ticket = await s.scalar(select(FaultTicket).where(FaultTicket.id == tid))
        assert ticket is not None
        assert ticket.status == "MANUAL_REVIEW"
        assert ticket.dispatch_reject_count == 3
        assert ticket.manual_review_reason == "dispatch_reject_threshold_exceeded"

        mrv_notifs = (
            await s.scalars(
                select(NotificationTask).where(
                    NotificationTask.related_ticket_id == tid,
                    NotificationTask.event_type == "MANUAL_REVIEW_REQUIRED",
                )
            )
        ).all()
        assert len(mrv_notifs) >= 1

        audits = (
            await s.scalars(
                select(AuditLog).where(
                    AuditLog.ticket_id == tid,
                    AuditLog.action == "DISPATCH_REJECTED",
                )
            )
        ).all()
        assert len(audits) == 2 * len(rounds)
        for round_no, (dispatch_id, key, request_id) in enumerate(rounds, 1):
            pair = [a for a in audits if str(a.request_id) == request_id]
            assert len(pair) == 2
            assert {
                (a.resource_type, a.resource_id, a.idempotency_key) for a in pair
            } == {("DISPATCH", dispatch_id, key), ("FAULT_TICKET", tid, None)}
            dispatch, ticket_event = sorted(pair, key=lambda a: a.resource_type)
            snapshot = dispatch.business_snapshot_json
            assert snapshot is not None
            assert (snapshot["from_status"], snapshot["to_status"]) == (
                "PENDING_ACCEPT",
                "REJECTED",
            )
            assert snapshot["exceeded_threshold"] is (round_no == 3)
            assert snapshot["dispatch_reject_count"] == round_no
            assert ticket_event.business_snapshot_json == {
                "from_status": "DISPATCHED",
                "to_status": "MANUAL_REVIEW" if round_no == 3 else "PENDING_DISPATCH",
                "raw_request_id": request_id,
            }


async def test_dispatch_complete_timing_fields_and_material_rows(
    api_client: AsyncClient,
    async_engine: AsyncEngine,
) -> None:
    (
        """complete: timing fields + 2 material row"""
        """s -> repair_process + material_usage_ids"""
        """ detail."""
    )
    admin_hdr = await auth_headers_for(api_client, "admin")
    tech1_hdr = await auth_headers_for(api_client, "tech1")
    tid, did = await _create_ticket_and_dispatch(api_client, title="P0-3 完工明细")

    await api_client.post(
        f"/api/v1/dispatches/{did}/accept",
        headers={**tech1_hdr, "Idempotency-Key": new_idem_key("p03c-a")},
    )
    now = datetime.now(UTC)
    r_c = await api_client.post(
        f"/api/v1/dispatches/{did}/complete",
        json={
            **SAFETY_OK,
            "arrived_at": (now - timedelta(minutes=45)).isoformat(),
            "repair_started_at": (now - timedelta(minutes=40)).isoformat(),
            "repair_finished_at": now.isoformat(),
            "root_cause": "驱动电源烧毁",
            "repair_summary": "更换驱动电源并复测正常",
            "materials": [
                {
                    "material_code": "MAT-DRV-150",
                    "material_name": "150W 恒流驱动",
                    "quantity": 1,
                    "unit": "PCS",
                    "unit_price": 120.0,
                },
                {
                    "material_code": "MAT-CABLE-5M",
                    "material_name": "5米耐温电缆",
                    "quantity": 2,
                    "unit": "M",
                    "unit_price": 15.5,
                },
            ],
        },
        headers={**tech1_hdr, "Idempotency-Key": new_idem_key("p03c")},
    )
    assert r_c.status_code == 200, r_c.text
    body = r_c.json()
    assert body["dispatch"]["status"] == "COMPLETED"
    assert body["ticket"]["status"] == "PENDING_ACCEPTANCE"
    assert len(body["material_usage_ids"]) == 2
    assert body["repair_process_id"] > 0

    # Verify persisted detail via real GET /repair-processes/{id}
    rp_id = body["repair_process_id"]
    r_rp = await api_client.get(f"/api/v1/repair-processes/{rp_id}", headers=admin_hdr)
    assert r_rp.status_code == 200, r_rp.text
    rp = r_rp.json()
    assert datetime.fromisoformat(rp["arrived_at"]) == now - timedelta(minutes=45)
    assert datetime.fromisoformat(rp["repair_started_at"]) == now - timedelta(
        minutes=40
    )
    assert datetime.fromisoformat(rp["repair_finished_at"]) == now
    assert rp["root_cause"] == "驱动电源烧毁"
    assert rp["repair_summary"] == "更换驱动电源并复测正常"
    assert rp["electrical_safety_checked"] is True
    assert rp["safety_checklist_json"] == SAFETY_OK["safety_checklist"]
    assert rp["safety_note"] == SAFETY_OK["safety_note"]
    assert len(rp["materials"]) == 2
    assert {
        (
            m["material_code"],
            m["material_name"],
            m["quantity"],
            m["unit"],
            m["unit_price"],
        )
        for m in rp["materials"]
    } == {
        ("MAT-DRV-150", "150W 恒流驱动", 1, "PCS", 120.0),
        ("MAT-CABLE-5M", "5米耐温电缆", 2, "M", 15.5),
    }
    assert {m["id"] for m in rp["materials"]} == set(body["material_usage_ids"])
    assert all(
        m["repair_process_id"] == rp_id and m["ticket_id"] == tid
        for m in rp["materials"]
    )


async def test_reassign_creates_new_dispatch_escalates_old_and_notifies_with_deep_link(
    api_client: AsyncClient,
    async_engine: AsyncEngine,
) -> None:
    (
        """reassign tech1->tech2 escalate=True: old"""
        """ ESCALATED, new dispatch, deep_link noti"""
        """f."""
    )
    admin_hdr = await auth_headers_for(api_client, "admin")
    tid = await _create_ticket(api_client, admin_hdr, title="P0-3 改派")
    async with AsyncSession(async_engine) as session:
        accounts = await session.scalars(
            select(Account).where(Account.username.in_(("admin", "tech1", "tech2")))
        )
        account_ids = {account.username: account.id for account in accounts}

    expected = Counter[tuple[str, int, int | None]](
        {("TICKET_CONFIRMED", account_ids["admin"], None): 1}
    )
    assert (
        _notification_counts(await _ticket_notifications(async_engine, tid)) == expected
    )

    did = await _dispatch_ticket(api_client, admin_hdr, tid, "tech1")
    expected[("TICKET_DISPATCHED", account_ids["tech1"], did)] = 1
    assert (
        _notification_counts(await _ticket_notifications(async_engine, tid)) == expected
    )

    cands = (
        await api_client.get(
            f"/api/v1/tickets/{tid}/dispatch-candidates", headers=admin_hdr
        )
    ).json()["candidates"]
    cand2 = next(c for c in cands if c["username"] == "tech2")

    r_reassign = await api_client.post(
        f"/api/v1/tickets/{tid}/reassign",
        json={
            "technician_account_id": cand2["account_id"],
            "scope_authorization_id": cand2["scope_authorization_id"],
            "reason": "原维修员请病假，紧急改派",
            "escalate": True,
        },
        headers=await ticket_operation_headers(api_client, admin_hdr, tid, "reassign"),
    )
    assert r_reassign.status_code == 200, r_reassign.text
    new_did = int(r_reassign.json()["id"])
    assert new_did != did

    async with AsyncSession(async_engine, expire_on_commit=False) as s:
        old_d = await s.scalar(select(DispatchRecord).where(DispatchRecord.id == did))
        new_d = await s.scalar(
            select(DispatchRecord).where(DispatchRecord.id == new_did)
        )
        assert old_d is not None and old_d.status == "ESCALATED"
        assert new_d is not None and new_d.status == "PENDING_ACCEPT"
        assert new_d.ticket_id == tid

    notifs = await _ticket_notifications(async_engine, tid)
    expected[("TICKET_DISPATCHED", account_ids["tech2"], new_did)] = 1
    expected[("DISPATCH_TIMEOUT_REASSIGNED", account_ids["tech1"], did)] = 1
    assert _notification_counts(notifs) == expected
    t_rea = next(n for n in notifs if n.event_type == "DISPATCH_TIMEOUT_REASSIGNED")
    assert t_rea.payload_json == {
        "ticket_id": tid,
        "old_dispatch_id": did,
        "new_dispatch_id": new_did,
        "deep_link": f"/tickets/{tid}",
    }

    for username, expected_dispatch_id in (("tech1", did), ("tech2", new_did)):
        dispatches = await api_client.get(
            "/api/v1/dispatches",
            params={"ticket_id": tid},
            headers=await auth_headers_for(api_client, username),
        )
        assert dispatches.status_code == 200, dispatches.text
        assert [item["id"] for item in dispatches.json()["items"]] == [
            expected_dispatch_id
        ]


async def test_sla_scan_covers_rework_pending_dispatch_and_manual_review_branches(
    api_client: AsyncClient,
    async_engine: AsyncEngine,
) -> None:
    (
        """Second `/sla/scan` pass covers REWORK_PE"""
        """NDING_DISPATCH + MANUAL_REVIEW overdue t"""
        """ickets."""
    )
    admin_hdr = await auth_headers_for(api_client, "admin")
    tech1_hdr = await auth_headers_for(api_client, "tech1")
    insp_hdr = await auth_headers_for(api_client, "inspector1")

    # Branch A: drive ticket to REWORK_PENDING_DISPATCH (accept->complete->reject)
    tid_rework, did_r = await _create_ticket_and_dispatch(
        api_client, title="P0-3 SLA 返修分支"
    )
    await api_client.post(
        f"/api/v1/dispatches/{did_r}/accept",
        headers={**tech1_hdr, "Idempotency-Key": new_idem_key("p03s-a")},
    )
    now = datetime.now(UTC)
    await api_client.post(
        f"/api/v1/dispatches/{did_r}/complete",
        json={
            **SAFETY_OK,
            "arrived_at": (now - timedelta(minutes=30)).isoformat(),
            "repair_summary": "初修完成",
            "materials": [],
        },
        headers={**tech1_hdr, "Idempotency-Key": new_idem_key("p03s-c")},
    )
    r_rej = await api_client.post(
        f"/api/v1/tickets/{tid_rework}/acceptance",
        json={"decision": "REJECTED", "comment": "验收不合格返修"},
        headers=await ticket_operation_headers(
            api_client, insp_hdr, tid_rework, "acceptance"
        ),
    )
    assert r_rej.status_code == 200
    assert r_rej.json()["ticket"]["status"] == "REWORK_PENDING_DISPATCH"

    # Branch B: drive another ticket to MANUAL_REVIEW (3 rejects)
    tid_mrv, did_i = await _create_ticket_and_dispatch(
        api_client, title="P0-3 SLA 复核分支", fault_type="OCCLUDED"
    )
    for i in range(3):
        if i > 0:
            # after reject ticket -> PENDING_DISPATCH; reject only legal from
            # PENDING_ACCEPT
            cands = (
                await api_client.get(
                    f"/api/v1/tickets/{tid_mrv}/dispatch-candidates", headers=admin_hdr
                )
            ).json()["candidates"]
            cand = next(c for c in cands if c["username"] == "tech1")
            r_d = await api_client.post(
                f"/api/v1/tickets/{tid_mrv}/dispatch",
                json={
                    "technician_account_id": cand["account_id"],
                    "scope_authorization_id": cand["scope_authorization_id"],
                },
                headers=await ticket_operation_headers(
                    api_client, admin_hdr, tid_mrv, "dispatch"
                ),
            )
            did_i = int(r_d.json()["id"])
        await api_client.post(
            f"/api/v1/dispatches/{did_i}/reject",
            json={"reject_reason": f"复核分支第{i + 1}次拒单"},
            headers={**tech1_hdr, "Idempotency-Key": new_idem_key(f"p03m-r{i}")},
        )

    async with AsyncSession(async_engine, expire_on_commit=False) as s:
        t_mrv = await s.scalar(select(FaultTicket).where(FaultTicket.id == tid_mrv))
        assert t_mrv is not None and t_mrv.status == "MANUAL_REVIEW"

    # Backdate repair_deadline_at on both to force overdue marking
    past = datetime.now(UTC) - timedelta(hours=49)
    async with AsyncSession(async_engine, expire_on_commit=False) as s:
        await s.execute(
            text(
                "UPDATE fault_tickets SET repair_deadline_at = :past "
                "WHERE id IN (:t1, :t2)"
            ).bindparams(t1=tid_rework, t2=tid_mrv),
            {"past": past},
        )
        await s.commit()

    r_scan = await api_client.post("/api/v1/sla/scan", headers=admin_hdr)
    assert r_scan.status_code == 200, r_scan.text
    scan = r_scan.json()
    assert scan["marked_overdue"] >= 2

    async with AsyncSession(async_engine, expire_on_commit=False) as s:
        t_rw = await s.scalar(select(FaultTicket).where(FaultTicket.id == tid_rework))
        t_mr = await s.scalar(select(FaultTicket).where(FaultTicket.id == tid_mrv))
        assert t_rw is not None and t_rw.is_sla_overdue is True
        assert t_mr is not None and t_mr.is_sla_overdue is True
        assert t_rw.overdue_stage == "REPAIR"
        assert t_mr.overdue_stage == "REPAIR"

        audits_rw = (
            await s.scalars(
                select(AuditLog.action).where(
                    AuditLog.ticket_id == tid_rework,
                    AuditLog.action == "SLA_TIMEOUT_MARKED",
                )
            )
        ).all()
        assert len(audits_rw) >= 1
        audits_mrv = (
            await s.scalars(
                select(AuditLog.action).where(
                    AuditLog.ticket_id == tid_mrv,
                    AuditLog.action == "SLA_TIMEOUT_MARKED",
                )
            )
        ).all()
        assert len(audits_mrv) >= 1
