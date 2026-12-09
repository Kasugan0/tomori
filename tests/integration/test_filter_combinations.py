(
    """P2 deep filter-combination tests: multi-"""
    """param AND semantics + param boundaries.\n"""
    """\nHonest parameter surface (verified agai"""
    """nst `api/v1/*` — task brief's `channel=`"""
    """/`status=`/\n`related_ticket_id=`/`date_f"""
    """rom` params do NOT all exist; real param"""
    """s tested instead):\n\n- `GET /audit-logs`:"""
    """ `action`+`actor_account_id`+`resource_t"""
    """ype` AND-combination,\n  `resource_id` nu"""
    """meric-only guard, `created_from`/`create"""
    """d_to` boundaries,\n  `response_status`, `"""
    """ticket_id`;\n- `GET /notifications`: `is_"""
    """read`+`event_type` AND-combination (no `"""
    """channel`/`related_ticket_id`\n  params ex"""
    """ist — unknown params are ignored by Fast"""
    """API, asserted as boundary);\n- `GET /faci"""
    """lity-assets`: `asset_type`+`lighting_poi"""
    """nt_id`+`importance` AND-combination\n  (n"""
    """o `status` param exists);\n- `GET /repair"""
    """-processes`: `ticket_id`+`technician_acc"""
    """ount_id` AND-combination\n  (no `status` """
    """param exists — `RepairProcess` has no st"""
    """atus column).\n"""
)

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from integration.conftest import (
    auth_headers_for,
    new_idem_key,
    ticket_operation_headers,
)
from tomori.models.account import Account
from tomori.services.state_machine import (
    create_notification_task,
    transition_notification,
)


def _paginated(body: dict[str, Any]) -> None:
    for key in ("items", "total", "page", "page_size", "total_pages"):
        assert key in body
    assert isinstance(body["items"], list)


async def test_audit_logs_multi_filter_combination_and_date_boundaries(
    api_client: AsyncClient,
) -> None:
    (
        """`/audit-logs`: action+actor+resource_typ"""
        """e AND-combination + date bounds + numeri"""
        """c guard."""
    )
    admin_hdr = await auth_headers_for(api_client, "admin")
    insp_hdr = await auth_headers_for(api_client, "inspector1")
    accs = (await api_client.get("/api/v1/accounts", headers=admin_hdr)).json()["items"]
    inspector = next(a for a in accs if a["username"] == "inspector1")

    # Seed an audit row via a real failed login (LOGIN_FAILED audit, actor NULL)
    await api_client.post(
        "/api/v1/auth/login",
        json={"username": "inspector1", "password": "wrong-secret-x"},
    )

    points = (await api_client.get("/api/v1/lighting-points", headers=insp_hdr)).json()[
        "items"
    ]
    point = next(p for p in points if p["point_code"] == "SL-ZZ-JS-0001")
    ticket_ids = []
    for actor, label, fault in (
        (insp_hdr, "target", "LAMP_OUT"),
        (admin_hdr, "other-actor", "FIXTURE_DAMAGED"),
    ):
        created = await api_client.post(
            "/api/v1/tickets",
            json={
                "lighting_point_id": point["id"],
                "fault_type": fault,
                "title": f"审计组合 {label}",
                "safety_flag": False,
            },
            headers={**actor, "Idempotency-Key": new_idem_key("audit-combo")},
        )
        assert created.status_code == 201, created.text
        ticket_ids.append(created.json()["id"])

    audit_ids = []
    for ticket_id in ticket_ids:
        response = await api_client.get(
            "/api/v1/audit-logs",
            params={"ticket_id": ticket_id, "action": "TICKET_CREATED"},
            headers=admin_hdr,
        )
        assert response.status_code == 200
        rows = response.json()["items"]
        assert len(rows) == 1
        audit_ids.append(rows[0]["id"])

    # 1) action+actor_account_id+resource_type AND-combination
    r_combo = await api_client.get(
        "/api/v1/audit-logs?action=TICKET_CREATED&resource_type=FAULT_TICKET"
        f"&actor_account_id={inspector['id']}&page_size=100",
        headers=admin_hdr,
    )
    assert r_combo.status_code == 200
    combo = r_combo.json()
    _paginated(combo)
    combo_ids = {row["id"] for row in combo["items"]}
    assert audit_ids[0] in combo_ids
    assert audit_ids[1] not in combo_ids
    assert combo["total"] == len(combo["items"])
    for row in combo["items"]:
        assert row["action"] == "TICKET_CREATED"
        assert row["resource_type"] == "FAULT_TICKET"
        assert row["actor_account_id"] == inspector["id"]

    # 2) created_from/created_to boundary (URL-safe params dict — `+` in isoformat
    #    would be decoded as a space and 422, so params= is mandatory)
    now = datetime.now(UTC)
    r_win = await api_client.get(
        "/api/v1/audit-logs",
        params={
            "action": "LOGIN_FAILED",
            "created_from": (now - timedelta(minutes=5)).isoformat(),
            "created_to": (now + timedelta(minutes=5)).isoformat(),
        },
        headers=admin_hdr,
    )
    assert r_win.status_code == 200
    failed_rows = r_win.json()["items"]
    assert r_win.json()["total"] >= 1
    assert failed_rows
    assert all(a["action"] == "LOGIN_FAILED" for a in failed_rows)
    failed_id = failed_rows[0]["id"]
    cutoff = failed_rows[0]["created_at"]
    all_failed = await api_client.get(
        "/api/v1/audit-logs",
        params={"action": "LOGIN_FAILED", "page_size": 100},
        headers=admin_hdr,
    )
    assert all_failed.status_code == 200
    expected_before = {
        row["id"]
        for row in all_failed.json()["items"]
        if datetime.fromisoformat(row["created_at"]) <= datetime.fromisoformat(cutoff)
    }
    bounded = await api_client.get(
        "/api/v1/audit-logs",
        params={"action": "LOGIN_FAILED", "created_to": cutoff, "page_size": 100},
        headers=admin_hdr,
    )
    assert bounded.status_code == 200
    assert expected_before
    assert {row["id"] for row in bounded.json()["items"]} == expected_before

    # Exercise each dimension independently with both matching and excluded IDs.
    for params, expected_id, excluded_id in (
        ({"action": "TICKET_CREATED"}, audit_ids[0], failed_id),
        ({"resource_type": "FAULT_TICKET"}, audit_ids[0], failed_id),
        ({"actor_account_id": inspector["id"]}, audit_ids[0], audit_ids[1]),
    ):
        filtered = await api_client.get(
            "/api/v1/audit-logs", params={**params, "page_size": 100}, headers=admin_hdr
        )
        assert filtered.status_code == 200, filtered.text
        filtered_ids = {row["id"] for row in filtered.json()["items"]}
        assert expected_id in filtered_ids
        assert excluded_id not in filtered_ids

    r_future = await api_client.get(
        "/api/v1/audit-logs",
        params={"created_from": (now + timedelta(hours=1)).isoformat()},
        headers=admin_hdr,
    )
    assert r_future.status_code == 200
    assert r_future.json()["items"] == []
    assert r_future.json()["total"] == 0

    r_past = await api_client.get(
        "/api/v1/audit-logs",
        params={"created_to": (now - timedelta(hours=1)).isoformat(), "page_size": 100},
        headers=admin_hdr,
    )
    assert r_past.status_code == 200
    assert failed_id not in {row["id"] for row in r_past.json()["items"]}

    # 3) resource_id numeric-only guard rejects non-numeric values.
    r_nonstr = await api_client.get(
        "/api/v1/audit-logs?resource_id=not-a-number&page_size=5", headers=admin_hdr
    )
    assert r_nonstr.status_code == 422
    assert r_nonstr.json()["error"]["code"] == "VALIDATION_ERROR"

    # 4) response_status filter includes the created ticket and excludes failed login.
    r_2xx = await api_client.get(
        "/api/v1/audit-logs?response_status=201&page_size=100", headers=admin_hdr
    )
    assert r_2xx.status_code == 200
    status_rows = r_2xx.json()["items"]
    status_ids = {row["id"] for row in status_rows}
    assert audit_ids[0] in status_ids
    assert failed_id not in status_ids
    assert all(row["response_status"] == 201 for row in status_rows)

    # 5) ticket_id filter on nonexistent ticket -> empty
    r_tid = await api_client.get(
        "/api/v1/audit-logs?ticket_id=999999", headers=admin_hdr
    )
    assert r_tid.status_code == 200
    assert r_tid.json()["items"] == []

    # inspector forbidden on admin-only audit-logs
    r_403 = await api_client.get("/api/v1/audit-logs", headers=insp_hdr)
    assert r_403.status_code == 403


async def test_notifications_is_read_event_type_combination_and_unknown_param_boundary(
    api_client: AsyncClient,
    async_engine: AsyncEngine,
) -> None:
    (
        """`/notifications`: is_read+event_type AND"""
        """-combination; unknown `channel` param ig"""
        """nored."""
    )
    insp_hdr = await auth_headers_for(api_client, "inspector1")

    async with AsyncSession(async_engine, expire_on_commit=False) as s, s.begin():
        inspector = await s.scalar(
            select(Account).where(Account.username == "inspector1")
        )
        assert inspector is not None
        n1 = create_notification_task(
            s,
            recipient_account_id=inspector.id,
            event_type="AI_CANDIDATE_CREATED",
            channel="IN_APP",
            title="P2 过滤组合-未读",
            body="AI 候选待确认",
        )
        n2 = create_notification_task(
            s,
            recipient_account_id=inspector.id,
            event_type="TICKET_DISPATCHED",
            channel="SMS",
            title="P2 过滤组合-已读",
            body="已派工通知",
        )
        same_event_read = create_notification_task(
            s,
            recipient_account_id=inspector.id,
            event_type="AI_CANDIDATE_CREATED",
            channel="IN_APP",
            title="P2 相同事件已读反例",
            body="过滤参数生效检查",
        )
        same_event_read.is_read = True
        same_event_read.read_at = datetime.now(UTC)
        dead_letter = create_notification_task(
            s,
            recipient_account_id=inspector.id,
            event_type="TICKET_DISPATCHED",
            channel="EMAIL",
            title="P2 过滤组合-死信",
            body="配送失败进入死信",
        )
        await s.flush()
        n1_id, n2_id, dead_id, same_read_id = (
            n1.id,
            n2.id,
            dead_letter.id,
            same_event_read.id,
        )
        n2.is_read = True
        n2.read_at = datetime.now(UTC)
        await transition_notification(s, dead_letter, to_status="PROCESSING")
        await transition_notification(
            s,
            dead_letter,
            to_status="DEAD_LETTER",
            attempt_count=dead_letter.max_attempts,
            last_error="test delivery failure",
        )

    # is_read=false + event_type=AI_CANDIDATE_CREATED -> only n1 matches
    r = await api_client.get(
        "/api/v1/notifications?is_read=false&event_type=AI_CANDIDATE_CREATED&page_size=100",
        headers=insp_hdr,
    )
    assert r.status_code == 200
    body = r.json()
    _paginated(body)
    ids = {n["id"] for n in body["items"]}
    assert ids == {n1_id}
    assert n2_id not in ids
    assert same_read_id not in ids
    assert all(
        not n["is_read"] and n["event_type"] == "AI_CANDIDATE_CREATED"
        for n in body["items"]
    )

    # is_read=true -> n2 present, n1 absent
    r_read = await api_client.get(
        "/api/v1/notifications?is_read=true&page_size=100", headers=insp_hdr
    )
    assert n2_id in {n["id"] for n in r_read.json()["items"]}
    assert n1_id not in {n["id"] for n in r_read.json()["items"]}

    # Boundary: `channel=` is NOT a real query param — FastAPI ignores it, no 422
    r_chan = await api_client.get(
        "/api/v1/notifications?channel=EMAIL&page_size=5", headers=insp_hdr
    )
    assert r_chan.status_code == 200

    # dead-letters: only DEAD_LETTER rows + pagination (no related_ticket_id param)
    dead = await api_client.get(
        "/api/v1/notifications/dead-letters?page_size=100",
        headers=await auth_headers_for(api_client, "admin"),
    )
    assert dead.status_code == 200
    dead_body = dead.json()
    _paginated(dead_body)
    dead_ids = {n["id"] for n in dead_body["items"]}
    assert dead_id in dead_ids
    assert n1_id not in dead_ids and n2_id not in dead_ids
    assert all(n["status"] == "DEAD_LETTER" for n in dead_body["items"])


async def test_facility_assets_asset_type_point_importance_combination(
    api_client: AsyncClient,
) -> None:
    """`/facility-assets`: asset_type+lighting_point_id+importance AND-combination."""
    admin_hdr = await auth_headers_for(api_client, "admin")
    pts = (await api_client.get("/api/v1/lighting-points", headers=admin_hdr)).json()[
        "items"
    ]
    pt = pts[0]

    r_create = await api_client.post(
        "/api/v1/facility-assets",
        json={
            "asset_code": f"AST-P2-{pt['id']}",
            "lighting_point_id": pt["id"],
            "asset_type": "LUMINAIRE",
            "name": "P2 过滤组合灯具",
            "importance": "HIGH",
        },
        headers=admin_hdr,
    )
    assert r_create.status_code == 201, r_create.text
    new_asset = r_create.json()

    # AND-combination: all three must hold
    r_all = await api_client.get(
        "/api/v1/facility-assets?asset_type=LUMINAIRE"
        f"&lighting_point_id={pt['id']}&importance=HIGH&page_size=100",
        headers=admin_hdr,
    )
    assert r_all.status_code == 200
    body = r_all.json()
    _paginated(body)
    assert new_asset["id"] in {a["id"] for a in body["items"]}
    for a in body["items"]:
        assert a["asset_type"] == "LUMINAIRE"
        assert a["lighting_point_id"] == pt["id"]
        assert a["importance"] == "HIGH"

    # Tightening: importance=NORMAL on same point+type must EXCLUDE the HIGH asset
    r_norm = await api_client.get(
        "/api/v1/facility-assets?asset_type=LUMINAIRE"
        f"&lighting_point_id={pt['id']}&importance=NORMAL&page_size=100",
        headers=admin_hdr,
    )
    assert new_asset["id"] not in {a["id"] for a in r_norm.json()["items"]}

    # Boundary: `status=` is NOT a real query param — ignored (documented surface)
    r_status = await api_client.get(
        "/api/v1/facility-assets?status=IN_SERVICE&page_size=5", headers=admin_hdr
    )
    assert r_status.status_code == 200


async def test_repair_processes_ticket_and_technician_combination(
    api_client: AsyncClient,
) -> None:
    (
        """Repair filters distinguish another ticke"""
        """t by the same technician and ownership."""
    )
    admin_hdr = await auth_headers_for(api_client, "admin")
    insp_hdr = await auth_headers_for(api_client, "inspector1")
    tech_headers = {
        name: await auth_headers_for(api_client, name) for name in ("tech1", "tech2")
    }
    accs = (await api_client.get("/api/v1/accounts", headers=admin_hdr)).json()["items"]
    tech_ids = {a["username"]: a["id"] for a in accs if a["username"] in tech_headers}
    pts = (await api_client.get("/api/v1/lighting-points", headers=admin_hdr)).json()[
        "items"
    ]
    point = next(p for p in pts if p["point_code"] == "SL-ZZ-JS-0001")
    records = []
    for technician, fault in (
        ("tech1", "FIXTURE_DAMAGED"),
        ("tech1", "LAMP_OUT"),
        ("tech2", "OCCLUDED"),
    ):
        created = await api_client.post(
            "/api/v1/tickets",
            json={
                "lighting_point_id": point["id"],
                "fault_type": fault,
                "title": f"P2 维修组合 {technician} {fault}",
                "safety_flag": False,
            },
            headers={**insp_hdr, "Idempotency-Key": new_idem_key("p2rp")},
        )
        assert created.status_code == 201, created.text
        ticket_id = int(created.json()["id"])
        candidates = await api_client.get(
            f"/api/v1/tickets/{ticket_id}/dispatch-candidates", headers=admin_hdr
        )
        assert candidates.status_code == 200
        candidate = next(
            c for c in candidates.json()["candidates"] if c["username"] == technician
        )
        dispatched = await api_client.post(
            f"/api/v1/tickets/{ticket_id}/dispatch",
            json={
                "technician_account_id": candidate["account_id"],
                "scope_authorization_id": candidate["scope_authorization_id"],
            },
            headers=await ticket_operation_headers(
                api_client, admin_hdr, ticket_id, "dispatch"
            ),
        )
        assert dispatched.status_code == 201, dispatched.text
        dispatch_id = dispatched.json()["id"]
        accepted = await api_client.post(
            f"/api/v1/dispatches/{dispatch_id}/accept",
            headers={
                **tech_headers[technician],
                "Idempotency-Key": new_idem_key("p2rpa"),
            },
        )
        assert accepted.status_code == 200, accepted.text
        now = datetime.now(UTC)
        completed = await api_client.post(
            f"/api/v1/dispatches/{dispatch_id}/complete",
            json={
                "electrical_safety_checked": True,
                "safety_checklist": {
                    "power_isolated": True,
                    "voltage_verified_zero": True,
                    "insulation_intact": True,
                    "grounding_connected": True,
                    "ppe_worn": True,
                },
                "safety_note": "六件套完成",
                "arrived_at": (now - timedelta(minutes=20)).isoformat(),
                "repair_summary": "P2 完工",
                "materials": [],
            },
            headers={
                **tech_headers[technician],
                "Idempotency-Key": new_idem_key("p2rpc"),
            },
        )
        assert completed.status_code == 200, completed.text
        listed = await api_client.get(
            "/api/v1/repair-processes",
            params={"ticket_id": ticket_id},
            headers=admin_hdr,
        )
        assert listed.status_code == 200
        assert len(listed.json()["items"]) == 1
        records.append((ticket_id, listed.json()["items"][0]["id"]))

    tid, target_id = records[0]
    for params, expected in (
        ({"ticket_id": tid, "technician_account_id": tech_ids["tech1"]}, {target_id}),
        ({"technician_account_id": tech_ids["tech1"]}, {target_id, records[1][1]}),
        ({"ticket_id": tid, "technician_account_id": tech_ids["tech2"]}, set()),
    ):
        response = await api_client.get(
            "/api/v1/repair-processes",
            params={**params, "page_size": 100},
            headers=admin_hdr,
        )
        assert response.status_code == 200, response.text
        _paginated(response.json())
        assert {row["id"] for row in response.json()["items"]} == expected
        assert response.json()["total"] == len(expected)

    for technician, expected in (
        ("tech1", {target_id, records[1][1]}),
        ("tech2", {records[2][1]}),
    ):
        response = await api_client.get(
            "/api/v1/repair-processes?page_size=100", headers=tech_headers[technician]
        )
        assert response.status_code == 200
        assert {row["id"] for row in response.json()["items"]} == expected

    r_status = await api_client.get(
        "/api/v1/repair-processes?status=COMPLETED&page_size=5", headers=admin_hdr
    )
    assert r_status.status_code == 200
    r_403 = await api_client.get("/api/v1/repair-processes", headers=insp_hdr)
    assert r_403.status_code == 403
