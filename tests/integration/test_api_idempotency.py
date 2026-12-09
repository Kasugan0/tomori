(
    """L2 API 12 idempotent POST endpoints, replay/mismatch, and real-PG """
    """concurrency tests."""
)

from __future__ import annotations

import asyncio
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from integration.conftest import (
    auth_headers_for,
    build_confirm_payload,
    make_occluded_fault_png,
    make_static_image,
    new_idem_key,
    ticket_operation_headers,
)
from tomori.models.audit_log import AuditLog
from tomori.models.fault_ticket import FaultTicket
from tomori.services.request_identity import canonical_audit_request_id


async def _assert_idempotent_json_cycle(
    client: AsyncClient,
    engine: AsyncEngine,
    *,
    path: str,
    headers: dict[str, str],
    payload: dict[str, Any] | None,
    mismatch_payload: dict[str, Any] | None,
    expected_status: int,
    operation: tuple[int, str] | None = None,
) -> dict[str, Any]:
    (
        """Verify missing/invalid key -> first 2xx -> replay -> payload """
        """mismatch for one POST."""
    )
    if operation is None:
        request_headers = {**headers, "Idempotency-Key": new_idem_key("idem-ok")}
        missing_code = "IDEMPOTENCY_KEY_REQUIRED"
        invalid_code = "IDEMPOTENCY_KEY_INVALID"
    else:
        ticket_id, kind = operation
        request_headers = await ticket_operation_headers(
            client, headers, ticket_id, kind
        )
        missing_code = invalid_code = "OPERATION_IDENTITY_INVALID"
    key = request_headers["Idempotency-Key"]

    # 1. Missing Idempotency-Key -> 400
    missing_key_headers = request_headers.copy()
    del missing_key_headers["Idempotency-Key"]
    r_req = await client.post(path, json=payload, headers=missing_key_headers)
    assert r_req.status_code == 400, (
        f"{path} missing key -> {r_req.status_code}: {r_req.text}"
    )
    assert r_req.json()["error"]["code"] == missing_code

    # 2. Invalid Idempotency-Key -> 400
    for bad_key in ("short", "bad key with spaces!"):
        r_inv = await client.post(
            path,
            json=payload,
            headers={**request_headers, "Idempotency-Key": bad_key},
        )
        assert r_inv.status_code == 400, (
            f"{path} invalid key -> {r_inv.status_code}: {r_inv.text}"
        )
        assert r_inv.json()["error"]["code"] == invalid_code

    # 3. Valid request -> expected 2xx (no X-Idempotent-Replay)
    r_ok = await client.post(
        path,
        json=payload,
        headers=request_headers,
    )
    assert r_ok.status_code == expected_status, (
        f"{path} ok -> {r_ok.status_code}: {r_ok.text}"
    )
    assert r_ok.headers.get("x-idempotent-replay") is None
    first_body: dict[str, Any] = r_ok.json()

    # 4. Same key + same payload -> exact replay + X-Idempotent-Replay: true
    r_rep = await client.post(
        path,
        json=payload,
        headers=request_headers,
    )
    assert r_rep.status_code == expected_status
    assert r_rep.headers.get("x-idempotent-replay") == "true"
    assert r_rep.json() == first_body

    # 5. Same key + different payload -> 422 IDEMPOTENCY_PAYLOAD_MISMATCH
    if mismatch_payload is not None:
        r_mis = await client.post(
            path,
            json=mismatch_payload,
            headers=request_headers,
        )
        assert r_mis.status_code == 422, (
            f"{path} mismatch -> {r_mis.status_code}: {r_mis.text}"
        )
        assert r_mis.json()["error"]["code"] == "IDEMPOTENCY_PAYLOAD_MISMATCH"

    # 6. Exactly 1 audit_logs row for this idempotency key
    async with AsyncSession(engine, expire_on_commit=False) as s:
        cnt = int(
            (
                await s.scalar(
                    select(func.count(AuditLog.id)).where(
                        AuditLog.idempotency_key == key
                    )
                )
            )
            or 0
        )
        assert cnt == 1
    return first_body


async def test_all_12_idempotent_posts_cycle(
    api_client: AsyncClient,
    async_engine: AsyncEngine,
) -> None:
    """Exercise every one of the 12 mandatory idempotent POST endpoints end-to-end."""
    admin_hdr = await auth_headers_for(api_client, "admin")
    insp_hdr = await auth_headers_for(api_client, "inspector1")
    tech1_hdr = await auth_headers_for(api_client, "tech1")

    pts = (await api_client.get("/api/v1/lighting-points", headers=admin_hdr)).json()[
        "items"
    ]
    pt1 = next(p for p in pts if p["point_code"] == "SL-ZZ-JS-0001")
    pt2 = next(p for p in pts if p["point_code"] == "SL-ZZ-JS-0002")

    # ── #1: POST /tickets/ai-candidates (multipart) ──
    occluded_png = make_occluded_fault_png()
    r_ai_req = await api_client.post(
        "/api/v1/tickets/ai-candidates",
        data={"lighting_point_id": str(pt1["id"]), "scene_lighting_hint": "night"},
        files=[("files", ("occ.png", occluded_png, "image/png"))],
        headers=insp_hdr,
    )
    assert r_ai_req.status_code == 400
    assert r_ai_req.json()["error"]["code"] == "IDEMPOTENCY_KEY_REQUIRED"

    r_ai_inv = await api_client.post(
        "/api/v1/tickets/ai-candidates",
        data={"lighting_point_id": str(pt1["id"]), "scene_lighting_hint": "night"},
        files=[("files", ("occ.png", occluded_png, "image/png"))],
        headers={**insp_hdr, "Idempotency-Key": "bad!"},
    )
    assert r_ai_inv.status_code == 400
    assert r_ai_inv.json()["error"]["code"] == "IDEMPOTENCY_KEY_INVALID"

    ai_key = new_idem_key("idem-ai")
    r_ai_ok = await api_client.post(
        "/api/v1/tickets/ai-candidates",
        data={"lighting_point_id": str(pt1["id"]), "scene_lighting_hint": "night"},
        files=[("files", ("occ.png", occluded_png, "image/png"))],
        headers={**insp_hdr, "Idempotency-Key": ai_key},
    )
    assert r_ai_ok.status_code == 201
    r_ai_rep = await api_client.post(
        "/api/v1/tickets/ai-candidates",
        data={"lighting_point_id": str(pt1["id"]), "scene_lighting_hint": "night"},
        files=[("files", ("occ.png", occluded_png, "image/png"))],
        headers={**insp_hdr, "Idempotency-Key": ai_key},
    )
    assert r_ai_rep.status_code == 201
    assert r_ai_rep.headers.get("x-idempotent-replay") == "true"
    assert r_ai_rep.json()["ticket"]["id"] == r_ai_ok.json()["ticket"]["id"]

    other_jpg = make_static_image("JPEG")
    r_ai_mis = await api_client.post(
        "/api/v1/tickets/ai-candidates",
        data={"lighting_point_id": str(pt1["id"]), "scene_lighting_hint": "night"},
        files=[("files", ("other.jpg", other_jpg, "image/jpeg"))],
        headers={**insp_hdr, "Idempotency-Key": ai_key},
    )
    assert r_ai_mis.status_code == 422
    assert r_ai_mis.json()["error"]["code"] == "IDEMPOTENCY_PAYLOAD_MISMATCH"
    ai_ticket_id = int(r_ai_ok.json()["ticket"]["id"])

    # ── #2: POST /tickets (manual report) ──
    manual_t = await _assert_idempotent_json_cycle(
        api_client,
        async_engine,
        path="/api/v1/tickets",
        headers=insp_hdr,
        payload={
            "lighting_point_id": pt2["id"],
            "fault_type": "LAMP_OUT",
            "title": "Idem manual ticket",
            "safety_flag": False,
        },
        mismatch_payload={
            "lighting_point_id": pt2["id"],
            "fault_type": "LAMP_OUT",
            "title": "Different title",
            "safety_flag": False,
        },
        expected_status=201,
    )
    manual_tid = int(manual_t["id"])

    # ── #3: POST /tickets/{id}/confirm (task-25: per-candidate decisions) ──
    confirm_evidences = r_ai_ok.json()["evidences"]
    await _assert_idempotent_json_cycle(
        api_client,
        async_engine,
        path=f"/api/v1/tickets/{ai_ticket_id}/confirm",
        operation=(ai_ticket_id, "confirm"),
        headers=insp_hdr,
        payload=build_confirm_payload(confirm_evidences),
        mismatch_payload=build_confirm_payload(confirm_evidences, safety_flag=True),
        expected_status=200,
    )

    # ── #4: POST /tickets/{id}/cancel (on AI-confirmed ticket) ──
    await _assert_idempotent_json_cycle(
        api_client,
        async_engine,
        path=f"/api/v1/tickets/{ai_ticket_id}/cancel",
        operation=(ai_ticket_id, "cancel"),
        headers=insp_hdr,
        payload={"cancel_reason": "误报撤销"},
        mismatch_payload={"cancel_reason": "另一个理由"},
        expected_status=200,
    )

    # ── #5: POST /tickets/{id}/regrade ──
    await _assert_idempotent_json_cycle(
        api_client,
        async_engine,
        path=f"/api/v1/tickets/{manual_tid}/regrade",
        operation=(manual_tid, "regrade"),
        headers=admin_hdr,
        payload={"priority": "P1", "reason": "重点路段升级"},
        mismatch_payload={"priority": "P3", "reason": "降级"},
        expected_status=200,
    )

    # ── #6: POST /tickets/{id}/dispatch ──
    cands = (
        await api_client.get(
            f"/api/v1/tickets/{manual_tid}/dispatch-candidates", headers=admin_hdr
        )
    ).json()["candidates"]
    t1_c = next(c for c in cands if c["username"] == "tech1")
    t2_c = next(c for c in cands if c["username"] == "tech2")
    await _assert_idempotent_json_cycle(
        api_client,
        async_engine,
        path=f"/api/v1/tickets/{manual_tid}/dispatch",
        operation=(manual_tid, "dispatch"),
        headers=admin_hdr,
        payload={
            "technician_account_id": t1_c["account_id"],
            "scope_authorization_id": t1_c["scope_authorization_id"],
        },
        mismatch_payload={
            "technician_account_id": t2_c["account_id"],
            "scope_authorization_id": t2_c["scope_authorization_id"],
        },
        expected_status=201,
    )

    # ── #7: POST /tickets/{id}/reassign ──
    d2 = await _assert_idempotent_json_cycle(
        api_client,
        async_engine,
        path=f"/api/v1/tickets/{manual_tid}/reassign",
        operation=(manual_tid, "reassign"),
        headers=admin_hdr,
        payload={
            "technician_account_id": t1_c["account_id"],
            "scope_authorization_id": t1_c["scope_authorization_id"],
            "reason": "重新指定张伟",
            "escalate": False,
        },
        mismatch_payload={
            "technician_account_id": t2_c["account_id"],
            "scope_authorization_id": t2_c["scope_authorization_id"],
            "reason": "改另一个人",
            "escalate": True,
        },
        expected_status=200,
    )
    d2_id = int(d2["id"])

    # ── #8: POST /dispatches/{id}/reject ──
    await _assert_idempotent_json_cycle(
        api_client,
        async_engine,
        path=f"/api/v1/dispatches/{d2_id}/reject",
        headers=tech1_hdr,
        payload={"reject_reason": "设备不足"},
        mismatch_payload={"reject_reason": "距离太远"},
        expected_status=200,
    )

    # Re-dispatch so we can test #9 accept, #10 complete, #11 acceptance, #12
    # review-resolve
    r_d3 = await api_client.post(
        f"/api/v1/tickets/{manual_tid}/dispatch",
        json={
            "technician_account_id": t1_c["account_id"],
            "scope_authorization_id": t1_c["scope_authorization_id"],
        },
        headers=await ticket_operation_headers(
            api_client, admin_hdr, manual_tid, "dispatch"
        ),
    )
    assert r_d3.status_code == 201
    d3_id = int(r_d3.json()["id"])

    # ── #9: POST /dispatches/{id}/accept (body-less endpoint: payload_hash derived from
    # route) ──
    await _assert_idempotent_json_cycle(
        api_client,
        async_engine,
        path=f"/api/v1/dispatches/{d3_id}/accept",
        headers=tech1_hdr,
        payload=None,
        mismatch_payload=None,
        expected_status=200,
    )

    # ── #10: POST /dispatches/{id}/complete ──
    now_iso = datetime.now(UTC).isoformat()
    comp_base: dict[str, Any] = {
        "electrical_safety_checked": True,
        "safety_checklist": {
            "power_isolated": True,
            "voltage_verified_zero": True,
            "insulation_intact": True,
            "grounding_connected": True,
            "ppe_worn": True,
        },
        "safety_note": "安全检查已全部确认",
        "arrived_at": now_iso,
        "repair_summary": "已更换光源",
        "materials": [],
    }
    await _assert_idempotent_json_cycle(
        api_client,
        async_engine,
        path=f"/api/v1/dispatches/{d3_id}/complete",
        headers=tech1_hdr,
        payload=comp_base,
        mismatch_payload={**comp_base, "repair_summary": "不同摘要"},
        expected_status=200,
    )

    # ── #11: POST /tickets/{id}/acceptance (with 4xx-no-consume check first) ──
    acceptance_headers = await ticket_operation_headers(
        api_client, insp_hdr, manual_tid, "acceptance"
    )
    acceptance_path = f"/api/v1/tickets/{manual_tid}/acceptance"
    r_4xx = await api_client.post(
        acceptance_path,
        json={"decision": "REJECTED", "comment": ""},
        headers=acceptance_headers,
    )
    assert r_4xx.status_code == 422

    # Failed 4xx MUST NOT consume Idempotency-Key: same key now succeeds with APPROVED
    approval_payload = {"decision": "APPROVED", "comment": "合格关闭"}
    r_after_4xx = await api_client.post(
        acceptance_path, json=approval_payload, headers=acceptance_headers
    )
    assert r_after_4xx.status_code == 200, r_after_4xx.text
    assert r_after_4xx.headers.get("x-idempotent-replay") is None

    r_acc_replay = await api_client.post(
        acceptance_path, json=approval_payload, headers=acceptance_headers
    )
    assert r_acc_replay.status_code == 200, r_acc_replay.text
    assert r_acc_replay.headers.get("x-idempotent-replay") == "true"
    assert r_acc_replay.json() == r_after_4xx.json()

    r_acc_mis = await api_client.post(
        acceptance_path,
        json={**approval_payload, "comment": "换个备注"},
        headers=acceptance_headers,
    )
    assert r_acc_mis.status_code == 422
    assert r_acc_mis.json()["error"]["code"] == "IDEMPOTENCY_PAYLOAD_MISMATCH"

    # ── #12: POST /tickets/{id}/review-resolve ──
    t_rev = await api_client.post(
        "/api/v1/tickets",
        json={
            "lighting_point_id": pt2["id"],
            "fault_type": "OTHER",
            "title": "Review resolve idem ticket",
            "safety_flag": False,
        },
        headers={**insp_hdr, "Idempotency-Key": new_idem_key("idem-rev-t")},
    )
    assert t_rev.status_code == 201
    rev_tid = int(t_rev.json()["id"])
    r_dr = await api_client.post(
        f"/api/v1/tickets/{rev_tid}/dispatch",
        json={
            "technician_account_id": t1_c["account_id"],
            "scope_authorization_id": t1_c["scope_authorization_id"],
        },
        headers=await ticket_operation_headers(
            api_client, admin_hdr, rev_tid, "dispatch"
        ),
    )
    dr_id = int(r_dr.json()["id"])
    await api_client.post(
        f"/api/v1/dispatches/{dr_id}/accept",
        headers={**tech1_hdr, "Idempotency-Key": new_idem_key("idem-rev-a")},
    )
    await api_client.post(
        f"/api/v1/dispatches/{dr_id}/escalate",
        json={"escalate_reason": "需要管理员裁决"},
        headers=tech1_hdr,
    )
    await _assert_idempotent_json_cycle(
        api_client,
        async_engine,
        path=f"/api/v1/tickets/{rev_tid}/review-resolve",
        operation=(rev_tid, "review_resolve"),
        headers=admin_hdr,
        payload={"resolution": "APPROVE_REASSIGN", "reason": "同意改派"},
        mismatch_payload={"resolution": "TERMINATE_CANCEL", "reason": "直接终止"},
        expected_status=200,
    )


async def test_ordinary_idempotent_replay_preserves_request_id_contract(
    api_client: AsyncClient,
    async_engine: AsyncEngine,
) -> None:
    (
        """Audit the original opaque ID on every business row and echo the """
        """replay's own ID."""
    )
    inspector_headers = await auth_headers_for(api_client, "inspector1")
    points = await api_client.get("/api/v1/lighting-points", headers=inspector_headers)
    assert points.status_code == 200, points.text
    point = next(
        p for p in points.json()["items"] if p["point_code"] == "SL-ZZ-JS-0001"
    )
    path = "/api/v1/tickets"
    key = new_idem_key("request-id")
    headers = {**inspector_headers, "Idempotency-Key": key}
    payload = {
        "lighting_point_id": point["id"],
        "fault_type": "LAMP_OUT",
        "title": "Idempotent request identity",
        "safety_flag": False,
    }
    first_request_id = "report-request:first"
    replay_request_id = "report-request:replay"

    first = await api_client.post(
        path, json=payload, headers={**headers, "X-Request-ID": first_request_id}
    )
    assert first.status_code == 201, first.text
    assert first.headers["X-Request-ID"] == first_request_id
    assert first.headers.get("X-Idempotent-Replay") is None
    body = first.json()

    audit_query = (
        select(
            AuditLog.id,
            AuditLog.ticket_id,
            AuditLog.action,
            AuditLog.request_id,
            AuditLog.idempotency_key,
            AuditLog.response_status,
            AuditLog.business_snapshot_json,
        )
        .where(AuditLog.path == path, AuditLog.method == "POST")
        .order_by(AuditLog.id)
    )
    async with AsyncSession(async_engine) as session:
        first_audits = (await session.execute(audit_query)).all()
    assert len(first_audits) == 2
    assert {row.action: row.idempotency_key for row in first_audits} == {
        "TICKET_CREATED": key,
        "TICKET_GRADED": None,
    }
    expected_request_id = canonical_audit_request_id(first_request_id)
    assert expected_request_id.version == 5
    for row in first_audits:
        assert row.ticket_id == body["id"]
        assert row.response_status == 201
        assert row.request_id == expected_request_id
        assert (row.business_snapshot_json or {})["raw_request_id"] == first_request_id

    replay = await api_client.post(
        path, json=payload, headers={**headers, "X-Request-ID": replay_request_id}
    )
    assert replay.status_code == 201, replay.text
    assert replay.headers["X-Request-ID"] == replay_request_id
    assert replay.headers["X-Idempotent-Replay"] == "true"
    assert replay.json() == body
    async with AsyncSession(async_engine) as session:
        assert (await session.execute(audit_query)).all() == first_audits


async def test_concurrent_gather_invariants_without_artificial_delay(
    api_client: AsyncClient,
    async_engine: AsyncEngine,
) -> None:
    (
        """Natural asyncio.gather on POST /tickets preserves §6.5 invariants: """
        """+1 ticket, 1 audit key."""
    )
    admin_hdr = await auth_headers_for(api_client, "admin")
    insp_hdr = await auth_headers_for(api_client, "inspector1")
    pts = (await api_client.get("/api/v1/lighting-points", headers=admin_hdr)).json()[
        "items"
    ]
    pt = next(p for p in pts if p["point_code"] == "SL-ZZ-JS-0001")

    shared_key = new_idem_key("gather-nat")
    payload = {
        "lighting_point_id": pt["id"],
        "fault_type": "LAMP_OUT",
        "title": "Natural concurrent idempotency",
        "safety_flag": False,
    }

    async def _post_one() -> tuple[int, str | None]:
        r = await api_client.post(
            "/api/v1/tickets",
            json=payload,
            headers={**insp_hdr, "Idempotency-Key": shared_key},
        )
        return r.status_code, r.headers.get("x-idempotent-replay")

    results = await asyncio.gather(*(_post_one() for _ in range(4)))
    statuses = [st for st, _ in results]
    assert set(statuses).issubset({201, 409})
    assert 201 in statuses

    async with AsyncSession(async_engine, expire_on_commit=False) as s:
        t_cnt = int((await s.scalar(select(func.count(FaultTicket.id)))) or 0)
        a_cnt = int(
            (
                await s.scalar(
                    select(func.count(AuditLog.id)).where(
                        AuditLog.idempotency_key == shared_key
                    )
                )
            )
            or 0
        )
        assert t_cnt == 1
        assert a_cnt == 1


async def test_concurrent_advisory_lock_triggers_409_in_progress_real_pg(
    api_client: AsyncClient,
    async_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two real PG17 connections competing on pg_try_advisory_xact_lock -> 201 + 409."""
    from tomori.vision import client as vision_client_mod

    admin_hdr = await auth_headers_for(api_client, "admin")
    insp_hdr = await auth_headers_for(api_client, "inspector1")
    pts = (await api_client.get("/api/v1/lighting-points", headers=admin_hdr)).json()[
        "items"
    ]
    pt = next(p for p in pts if p["point_code"] == "SL-ZZ-JS-0001")

    real_analyze_image = vision_client_mod.analyze_image
    loop = asyncio.get_running_loop()
    async_lock_held = asyncio.Event()
    release_first = threading.Event()
    call_counter = 0
    counter_lock = threading.Lock()

    def _pausing_analyze_image(path: Path | str, **kwargs: Any) -> Any:
        nonlocal call_counter
        with counter_lock:
            call_counter += 1
            is_first = call_counter == 1
        if is_first:
            loop.call_soon_threadsafe(async_lock_held.set)
            assert release_first.wait(timeout=10.0), "timed out waiting for contender"
        return real_analyze_image(path, **kwargs)

    monkeypatch.setattr(vision_client_mod, "analyze_image", _pausing_analyze_image)

    shared_key = new_idem_key("advisory-409")
    occluded_png = make_occluded_fault_png()

    async def _req1() -> Any:
        return await api_client.post(
            "/api/v1/tickets/ai-candidates",
            data={"lighting_point_id": str(pt["id"]), "scene_lighting_hint": "night"},
            files=[("files", ("occ.png", occluded_png, "image/png"))],
            headers={**insp_hdr, "Idempotency-Key": shared_key},
        )

    async def _req2() -> Any:
        try:
            await asyncio.wait_for(async_lock_held.wait(), timeout=10)
            return await api_client.post(
                "/api/v1/tickets/ai-candidates",
                data={
                    "lighting_point_id": str(pt["id"]),
                    "scene_lighting_hint": "night",
                },
                files=[("files", ("occ.png", occluded_png, "image/png"))],
                headers={**insp_hdr, "Idempotency-Key": shared_key},
            )
        finally:
            release_first.set()

    tasks = [asyncio.create_task(_req1()), asyncio.create_task(_req2())]
    try:
        done, pending = await asyncio.wait(tasks, timeout=30)
        if pending:
            raise TimeoutError("concurrent requests did not finish")
        r1, r2 = (task.result() for task in tasks)
    finally:
        release_first.set()
        for task in tasks:
            task.cancel()
        done, pending = await asyncio.wait(tasks, timeout=10)
        for task in done:
            if not task.cancelled():
                task.exception()
        if pending:
            raise TimeoutError("request tasks did not stop after cancellation")
    assert r1.status_code == 201, r1.text
    assert r2.status_code == 409, r2.text
    assert r2.json()["error"]["code"] == "IDEMPOTENCY_REQUEST_IN_PROGRESS"

    # Once Req 1 commits & frees the advisory lock, Req 3 with same key & payload
    # replays 201
    r3 = await api_client.post(
        "/api/v1/tickets/ai-candidates",
        data={"lighting_point_id": str(pt["id"]), "scene_lighting_hint": "night"},
        files=[("files", ("occ.png", occluded_png, "image/png"))],
        headers={**insp_hdr, "Idempotency-Key": shared_key},
    )
    assert r3.status_code == 201
    assert r3.headers.get("x-idempotent-replay") == "true"
    assert r3.json()["ticket"]["id"] == r1.json()["ticket"]["id"]

    async with AsyncSession(async_engine, expire_on_commit=False) as s:
        assert int((await s.scalar(select(func.count(FaultTicket.id)))) or 0) == 1
        assert (
            int(
                (
                    await s.scalar(
                        select(func.count(AuditLog.id)).where(
                            AuditLog.idempotency_key == shared_key
                        )
                    )
                )
                or 0
            )
            == 1
        )
