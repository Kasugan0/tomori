"""Rich seed browser checks, isolated in the seed group of run_split."""

import os
import subprocess
from collections import Counter
from pathlib import Path

import pytest
from playwright.sync_api import Page, expect

from integration.conftest import build_ticket_operation_headers
from integration.e2e.conftest import (
    BACKEND_ROOT,
    REPO_ROOT,
    _cli_env,
    api_get,
    api_login,
    confirm_message_box,
    login,
    logout,
    select_option,
)


def _seed_rich() -> None:
    assert os.environ.get("TOMORI_E2E_SEED_GROUP") == "1", (
        "Rich seed requires the isolated seed group in "
        "tests/integration/e2e/run_split.py"
    )
    result = subprocess.run(  # noqa: S603 - fixed arguments without shell
        [
            "uv",
            "run",
            "--no-sync",
            "--project",
            str(BACKEND_ROOT),
            "tomori",
            "init-db",
            "--profile",
            "rich",
        ],
        cwd=REPO_ROOT,
        env=_cli_env(seed_demo=True),
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def _assert_rich_role_worklists(page: Page, frontend_url: str) -> None:
    page.set_viewport_size({"width": 1280, "height": 800})
    login(page, frontend_url, "inspector1")
    page.wait_for_url("**/inspection/new", timeout=20_000)
    with page.expect_response(
        lambda response: (
            response.request.method == "GET"
            and response.url.split("?", 1)[0].endswith("/api/v1/tickets")
        )
    ) as listed:
        page.goto(f"{frontend_url}/tickets", wait_until="networkidle")
    assert listed.value.status == 200, listed.value.text()
    expected_tickets = {
        "FT-DEMO-0001",
        "FT-DEMO-0002",
        "FT-DEMO-0003",
        "FT-DEMO-0004",
        "FT-2026-0001",
        "FT-2026-0002",
    }
    payload = listed.value.json()
    assert payload["total"] == 6
    assert {row["ticket_no"] for row in payload["items"]} == expected_tickets
    expect(page.get_by_text("共 6 张工单", exact=True)).to_be_visible()
    expect(page.locator('[data-testid^="workorder-row-FT-"]')).to_have_count(6)
    for number in expected_tickets:
        expect(page.get_by_test_id(f"workorder-row-{number}")).to_be_visible()
    expect(page.get_by_test_id("workorder-row-FT-DEMO-0012")).to_have_count(0)
    logout(page)

    login(page, frontend_url, "tech1")
    page.wait_for_url("**/repairs", timeout=20_000)
    with page.expect_response(
        lambda response: (
            response.request.method == "GET"
            and response.url.split("?", 1)[0].endswith("/api/v1/dispatches")
        )
    ) as dispatched:
        page.goto(f"{frontend_url}/repairs", wait_until="networkidle")
    assert dispatched.value.status == 200, dispatched.value.text()
    expected_dispatches = {
        "FT-DEMO-0002": "PENDING_ACCEPT",
        "FT-DEMO-0004": "COMPLETED",
        "FT-DEMO-0010": "COMPLETED",
    }
    payload = dispatched.value.json()
    assert payload["total"] == 3
    assert {
        row["ticket_no"]: row["status"] for row in payload["items"]
    } == expected_dispatches
    for label, count in (("全部派工", 3), ("待接单", 1), ("维修中", 0), ("已完工", 2)):
        expect(
            page.get_by_role("tab").filter(has_text=label).locator(".tab-count")
        ).to_have_text(str(count))
    expect(page.locator('[data-testid^="repair-row-"]')).to_have_count(3)
    for row in payload["items"]:
        expect(page.get_by_test_id(f"repair-row-{row['id']}")).to_contain_text(
            row["ticket_no"]
        )
    page.get_by_role("tab").filter(has_text="待接单").click()
    expect(page.locator('[data-testid^="repair-row-"]')).to_have_count(1)
    expect(page.locator('[data-testid^="repair-row-"]')).to_contain_text("FT-DEMO-0002")
    page.get_by_role("tab").filter(has_text="已完工").click()
    expect(page.locator('[data-testid^="repair-row-"]')).to_have_count(2)
    logout(page)


def test_rich_seed_is_visible_to_three_roles_and_repeatable(
    page: Page,
    frontend_url: str,
    backend_server: str,
    e2e_upload_files: dict[str, Path],
) -> None:
    _seed_rich()
    _assert_rich_role_worklists(page, frontend_url)
    token = api_login(backend_server, "admin")
    response = api_get(backend_server, token, "/api/v1/tickets?page_size=100")
    assert response.status_code == 200, response.text
    by_number = {item["ticket_no"]: item for item in response.json()["items"]}
    expected = {
        "FT-DEMO-0001": "PENDING_DISPATCH",
        "FT-DEMO-0002": "DISPATCHED",
        "FT-DEMO-0003": "IN_REPAIR",
        "FT-DEMO-0004": "PENDING_ACCEPTANCE",
        "FT-DEMO-0005": "CLOSED",
        "FT-DEMO-0006": "PENDING_DISPATCH",
        "FT-DEMO-0007": "REWORK_PENDING_DISPATCH",
        "FT-DEMO-0008": "MANUAL_REVIEW",
        "FT-DEMO-0009": "IN_REPAIR",
        "FT-DEMO-0010": "CLOSED",
        "FT-DEMO-0011": "CANCELLED",
        "FT-DEMO-0012": "DISPATCHED",
        "FT-2026-0001": "PENDING_DISPATCH",
        "FT-2026-0002": "AI_CANDIDATE_PENDING",
    }
    assert {key: by_number[key]["status"] for key in expected} == expected
    expected_evidence = {
        "FT-DEMO-0001": {"INSPECTION_PHOTO": 1},
        "FT-DEMO-0002": {"INSPECTION_PHOTO": 1},
        "FT-DEMO-0003": {"INSPECTION_PHOTO": 1},
        "FT-DEMO-0004": {},
        "FT-DEMO-0005": {},
        "FT-DEMO-0006": {"INSPECTION_PHOTO": 2},
        "FT-DEMO-0007": {"INSPECTION_PHOTO": 2},
        "FT-DEMO-0008": {"INSPECTION_PHOTO": 1},
        "FT-DEMO-0009": {"INSPECTION_PHOTO": 1},
        "FT-DEMO-0010": {"INSPECTION_PHOTO": 1, "ACCEPTANCE_PHOTO": 1},
        "FT-DEMO-0011": {"INSPECTION_PHOTO": 1},
        "FT-DEMO-0012": {"INSPECTION_PHOTO": 1},
        "FT-2026-0001": {"INSPECTION_PHOTO": 1},
        "FT-2026-0002": {"INSPECTION_PHOTO": 1},
    }
    assert set(expected_evidence) == set(expected)
    evidence_ids: list[int] = []
    for number, expected_types in expected_evidence.items():
        ticket_id = by_number[number]["id"]
        evidences = api_get(
            backend_server, token, f"/api/v1/tickets/{ticket_id}/evidences"
        )
        assert evidences.status_code == 200, evidences.text
        items = evidences.json()
        assert Counter(item["evidence_type"] for item in items) == Counter(
            expected_types
        ), number
        assert all(item["ticket_id"] == ticket_id for item in items), number
        evidence_ids.extend(item["id"] for item in items)
    assert len(evidence_ids) == len(set(evidence_ids)) == 15

    page.set_viewport_size({"width": 1280, "height": 800})
    login(page, frontend_url, "admin")
    page.wait_for_url("**/dashboard", timeout=20_000)
    image_results = page.evaluate(
        """async (ids) => {
  const token = sessionStorage.getItem('tomori_access_token');
  if (!token) throw new Error('missing browser session');
  const results = [];
  for (const id of ids) {
    const response = await fetch(`/api/v1/evidence/${id}/raw`, {
      headers: {Authorization: `Bearer ${token}`}
    });
    if (!response.ok) {
      results.push({id, status: response.status, width: 0}); continue;
    }
    const url = URL.createObjectURL(await response.blob());
    try {
      const image = new Image();
      image.src = url;
      await image.decode();
      results.push({id, status: response.status, width: image.naturalWidth});
    } finally { URL.revokeObjectURL(url); }
  }
  return results;
}""",
        evidence_ids,
    )
    assert len(image_results) == len(evidence_ids)
    assert all(
        result["status"] == 200 and result["width"] > 0 for result in image_results
    ), image_results
    page.get_by_test_id("nav-desktop-dispatch").click()
    page.get_by_test_id("dispatch-queue-row-FT-DEMO-0001").click()
    page.get_by_test_id("dispatch-open-btn").click()
    page.get_by_test_id("dispatch-assignee-select").click()
    page.get_by_test_id("dispatch-assignee-option-tech1").click()
    ticket_id = by_number["FT-DEMO-0001"]["id"]
    with page.expect_response(
        lambda response: (
            response.request.method == "POST"
            and response.url.endswith(f"/api/v1/tickets/{ticket_id}/dispatch")
        )
    ) as dispatched:
        page.get_by_test_id("dispatch-confirm-btn").click()
        confirm_message_box(page, "确认")
    assert dispatched.value.status == 201, dispatched.value.text()
    new_dispatch = dispatched.value.json()
    assert new_dispatch["ticket_status"] == "DISPATCHED"
    logout(page)

    login(page, frontend_url, "inspector1")
    page.goto(f"{frontend_url}/tickets/{ticket_id}")
    expect(page.get_by_test_id("workorder-detail-no")).to_have_text(
        "FT-DEMO-0001", timeout=30_000
    )
    page.reload()
    expect(page.get_by_test_id("workorder-detail-no")).to_have_text(
        "FT-DEMO-0001", timeout=30_000
    )
    acceptance_id = by_number["FT-DEMO-0004"]["id"]
    page.goto(f"{frontend_url}/tickets/{acceptance_id}")
    page.get_by_test_id("accept-evidence-compare").wait_for(
        state="visible", timeout=20_000
    )
    page.locator('input[type="file"]').first.set_input_files(
        str(e2e_upload_files["acceptance_photo"])
    )
    with page.expect_response(
        lambda response: (
            response.request.method == "POST"
            and response.url.endswith(f"/api/v1/tickets/{acceptance_id}/evidences")
        )
    ) as upload:
        page.get_by_role("button", name="立即上传", exact=False).click()
    assert upload.value.status in {200, 201}, upload.value.text()
    assert {item["evidence_type"] for item in upload.value.json()} == {
        "ACCEPTANCE_PHOTO"
    }
    page.get_by_test_id("accept-pass-btn").click()
    page.get_by_test_id("accept-comment-input").fill("演示工单现场复核通过")
    with page.expect_response(
        lambda response: (
            response.request.method == "POST"
            and response.url.endswith(f"/api/v1/tickets/{acceptance_id}/acceptance")
        )
    ) as acceptance:
        page.get_by_test_id("accept-submit-btn").click()
        confirm_message_box(page, "确认通过")
    assert acceptance.value.status == 200, acceptance.value.text()
    assert acceptance.value.json()["ticket"]["status"] == "CLOSED"
    logout(page)

    tech_token = api_login(backend_server, "tech1")
    notices = api_get(
        backend_server,
        tech_token,
        "/api/v1/notifications?event_type=TICKET_DISPATCHED&page_size=100",
    )
    assert notices.status_code == 200, notices.text
    assert any(
        notice["event_type"] == "TICKET_DISPATCHED"
        and notice["related_ticket_id"] == ticket_id
        and notice["payload_json"]["ticket_id"] == ticket_id
        and notice["payload_json"]["deep_link"] == f"/tickets/{ticket_id}"
        and notice["recipient_account_id"] == new_dispatch["technician_account_id"]
        for notice in notices.json()["items"]
    )
    token = api_login(backend_server, "admin")
    audits = api_get(
        backend_server,
        token,
        f"/api/v1/audit-logs?ticket_id={ticket_id}&action=TICKET_DISPATCHED&page_size=100",
    )
    assert audits.status_code == 200, audits.text
    assert any(
        row["ticket_id"] == ticket_id and row["action"] == "TICKET_DISPATCHED"
        for row in audits.json()["items"]
    )
    dispatches = api_get(
        backend_server,
        tech_token,
        f"/api/v1/dispatches?ticket_id={by_number['FT-DEMO-0002']['id']}",
    )
    assert dispatches.status_code == 200, dispatches.text
    records = dispatches.json()["items"]
    assert len(records) == 1 and records[0]["technician_username"] == "tech1"
    login(page, frontend_url, "tech1")
    page.wait_for_url("**/repairs", timeout=20_000)
    dispatch_id = records[0]["id"]
    row = page.get_by_test_id(f"repair-row-{dispatch_id}")
    expect(row).to_be_visible(timeout=30_000)
    row.click()
    with page.expect_response(
        lambda response: (
            response.request.method == "POST"
            and response.url.endswith(f"/api/v1/dispatches/{dispatch_id}/accept")
        )
    ) as accepted:
        page.get_by_test_id("repair-accept-btn").click()
    assert accepted.value.status == 200, accepted.value.text()
    assert accepted.value.json()["status"] == "ACCEPTED"
    page.reload()
    expect(page.get_by_test_id("repair-arrival-checkin-btn")).to_be_visible(
        timeout=30_000
    )
    page.get_by_test_id("repair-arrival-checkin-btn").click()
    page.get_by_test_id("repair-safety-checkbox").check()
    safety_items = (
        "repair-safety-item-power-isolated",
        "repair-safety-item-voltage-verified-zero",
        "repair-safety-item-insulation-intact",
        "repair-safety-item-grounding-connected",
        "repair-safety-item-ppe-worn",
    )
    for item in safety_items:
        page.get_by_test_id(item).check()
    page.get_by_test_id("repair-safety-note-input").fill(
        "演示流程：断电、验电及防护检查完成"
    )
    page.get_by_test_id("repair-process-note-input").fill(
        "演示流程：更换损坏部件并复测"
    )
    submit = page.get_by_test_id("repair-complete-submit-btn")
    expect(submit).to_be_enabled()
    for item in safety_items:
        page.get_by_test_id(item).uncheck()
        expect(submit).to_be_disabled()
        page.get_by_test_id(item).check()
        expect(submit).to_be_enabled()
    page.locator('input[type="file"]').first.set_input_files(
        str(e2e_upload_files["repair_photo"])
    )
    with page.expect_response(
        lambda response: (
            response.request.method == "POST"
            and response.url.endswith(
                f"/api/v1/tickets/{by_number['FT-DEMO-0002']['id']}/evidences"
            )
        )
    ) as repair_upload:
        page.get_by_role("button", name="上传维修照片", exact=False).click()
    assert repair_upload.value.status in {200, 201}, repair_upload.value.text()
    assert {item["evidence_type"] for item in repair_upload.value.json()} == {
        "REPAIR_PHOTO"
    }
    with page.expect_response(
        lambda response: (
            response.request.method == "POST"
            and response.url.endswith(f"/api/v1/dispatches/{dispatch_id}/complete")
        )
    ) as complete:
        submit.click()
    assert complete.value.status == 200, complete.value.text()
    assert complete.value.json()["ticket"]["status"] == "PENDING_ACCEPTANCE"
    logout(page)

    _seed_rich()
    repeated = api_get(backend_server, token, "/api/v1/tickets?page_size=100")
    assert repeated.status_code == 200, repeated.text
    again = {item["ticket_no"]: item for item in repeated.json()["items"]}
    assert {key: again[key]["id"] for key in expected} == {
        key: by_number[key]["id"] for key in expected
    }
    assert again["FT-DEMO-0001"]["status"] == "DISPATCHED"
    assert again["FT-DEMO-0002"]["status"] == "PENDING_ACCEPTANCE"
    assert again["FT-DEMO-0004"]["status"] == "CLOSED"
    assert all(
        again[key]["status"] == status
        for key, status in expected.items()
        if key not in {"FT-DEMO-0001", "FT-DEMO-0002", "FT-DEMO-0004"}
    )
    tech_token = api_login(backend_server, "tech1")
    after_dispatch = api_get(
        backend_server,
        tech_token,
        f"/api/v1/dispatches?ticket_id={by_number['FT-DEMO-0002']['id']}",
    )
    assert after_dispatch.status_code == 200, after_dispatch.text
    assert [
        (item["id"], item["status"]) for item in after_dispatch.json()["items"]
    ] == [(dispatch_id, "COMPLETED")]


@pytest.mark.parametrize(
    ("number", "expected_status"),
    [("FT-DEMO-0005", "CLOSED"), ("FT-DEMO-0011", "CANCELLED")],
)
def test_terminal_seed_tickets_reject_cancel_without_state_change(
    page: Page,
    frontend_url: str,
    backend_server: str,
    number: str,
    expected_status: str,
) -> None:
    _seed_rich()
    token = api_login(backend_server, "admin")
    response = api_get(backend_server, token, f"/api/v1/tickets?keyword={number}")
    assert response.status_code == 200, response.text
    matching = [row for row in response.json()["items"] if row["ticket_no"] == number]
    assert len(matching) == 1
    original = matching[0]
    assert original["status"] == expected_status
    login(page, frontend_url, "admin")
    page.goto(f"{frontend_url}/tickets/{original['id']}")
    expect(page.get_by_test_id("workorder-detail-no")).to_have_text(
        number, timeout=30_000
    )
    expect(page.get_by_test_id("workorder-cancel-btn")).to_be_disabled()
    ticket_id = original["id"]
    browser_token = page.evaluate("() => sessionStorage.getItem('tomori_access_token')")
    assert isinstance(browser_token, str) and browser_token
    me = api_get(backend_server, browser_token, "/api/v1/auth/me")
    assert me.status_code == 200, me.text
    fence = api_get(
        backend_server, browser_token, f"/api/v1/tickets/{ticket_id}/operation-fence"
    )
    assert fence.status_code == 200, fence.text
    snapshot = fence.json()
    assert snapshot["version"] == 1
    headers = build_ticket_operation_headers(
        {
            "Authorization": f"Bearer {browser_token}",
            "Content-Type": "application/json",
        },
        ticket_id,
        "cancel",
        epoch=snapshot["epoch"],
        owner_id=me.json()["account"]["id"],
        generation=int(snapshot["generation"]),
    )
    result = page.evaluate(
        """async ({id, headers}) => {
      const response = await fetch(`/api/v1/tickets/${id}/cancel`, {
        method: 'POST',
        headers,
        body: JSON.stringify({cancel_reason: '终态不得修改'})
      });
      return {status: response.status, body: await response.json()};
    }""",
        {"id": ticket_id, "headers": headers},
    )
    assert result["status"] == 422
    assert result["body"]["error"]["code"] == "INVALID_STATE_TRANSITION"
    after = api_get(backend_server, token, f"/api/v1/tickets/{original['id']}")
    assert after.status_code == 200, after.text
    assert after.json()["status"] == original["status"]


def test_duplicate_seed_ticket_links_to_existing_workorder(
    page: Page,
    frontend_url: str,
    backend_server: str,
    e2e_upload_files: dict[str, Path],
) -> None:
    _seed_rich()
    admin = api_login(backend_server, "admin")
    before = api_get(backend_server, admin, "/api/v1/tickets?keyword=FT-DEMO-0001")
    assert before.status_code == 200, before.text
    matching = [
        row for row in before.json()["items"] if row["ticket_no"] == "FT-DEMO-0001"
    ]
    assert len(matching) == 1
    existing_id = matching[0]["id"]
    page.set_viewport_size({"width": 1280, "height": 800})
    login(page, frontend_url, "inspector1")
    page.get_by_test_id("inspection-manual-mode-toggle").click()
    select_option(
        page, "inspection-pole-select", "inspection-pole-option-SL-ZZ-JS-0001"
    )
    page.get_by_test_id("inspection-photo-input").set_input_files(
        str(e2e_upload_files["occluded_fault"])
    )
    page.get_by_test_id("inspection-fault-desc-input").fill(
        "重复报障测试：已有未关闭灭灯工单"
    )
    with page.expect_response(
        lambda response: (
            response.request.method == "POST"
            and response.url.endswith("/api/v1/tickets")
        )
    ) as submitted:
        page.get_by_test_id("inspection-submit-btn").click()
        confirm_message_box(page, "确认提交")
    assert submitted.value.status == 409, submitted.value.text()
    error = submitted.value.json()["error"]
    assert error["code"] == "DUPLICATE_ACTIVE_TICKET"
    assert error["details"]["existing_ticket_id"] == existing_id
    link = page.get_by_test_id("conflict-existing-workorder-link")
    expect(link).to_have_attribute("href", f"/tickets/{existing_id}")
    link.click()
    confirm_message_box(page, "离开")
    expect(page.get_by_test_id("workorder-detail-no")).to_have_text(
        "FT-DEMO-0001", timeout=30_000
    )


def test_cross_region_and_cross_technician_access_is_rejected(
    page: Page, frontend_url: str, backend_server: str
) -> None:
    _seed_rich()
    admin = api_login(backend_server, "admin")
    tickets = api_get(backend_server, admin, "/api/v1/tickets?keyword=FT-DEMO-0012")
    assert tickets.status_code == 200, tickets.text
    matching = [
        ticket
        for ticket in tickets.json()["items"]
        if ticket["ticket_no"] == "FT-DEMO-0012"
    ]
    assert len(matching) == 1
    ticket_id = matching[0]["id"]
    dispatches = api_get(
        backend_server, admin, f"/api/v1/dispatches?ticket_id={ticket_id}"
    )
    assert dispatches.status_code == 200, dispatches.text
    records = dispatches.json()["items"]
    assert len(records) == 1 and records[0]["technician_username"] == "tech3"
    assert records[0]["status"] == "PENDING_ACCEPT"
    dispatch_id = records[0]["id"]

    login(page, frontend_url, "inspector1")
    region_denial = page.evaluate(
        """async (id) => {
      const token = sessionStorage.getItem('tomori_access_token');
      const response = await fetch(`/api/v1/tickets/${id}`, {
        headers: {Authorization: `Bearer ${token}`}
      });
      return {status: response.status, body: await response.json()};
    }""",
        ticket_id,
    )
    assert region_denial["status"] == 403
    assert region_denial["body"]["error"]["code"] == "FORBIDDEN_REGION_SCOPE"
    logout(page)

    login(page, frontend_url, "tech1")
    person_denial = page.evaluate(
        """async (id) => {
      const token = sessionStorage.getItem('tomori_access_token');
      const response = await fetch(`/api/v1/dispatches/${id}/accept`, {
        method: 'POST', headers: {Authorization: `Bearer ${token}`,
          'Idempotency-Key': `cross-tech-${id}-001`}
      });
      return {status: response.status, body: await response.json()};
    }""",
        dispatch_id,
    )
    assert person_denial["status"] == 403
    assert person_denial["body"]["error"]["code"] == "FORBIDDEN_ROLE"
    after = api_get(backend_server, admin, f"/api/v1/dispatches?ticket_id={ticket_id}")
    assert after.status_code == 200, after.text
    assert [(row["id"], row["status"]) for row in after.json()["items"]] == [
        (dispatch_id, "PENDING_ACCEPT")
    ]


def test_seed_rework_history_and_manual_review_survive_reseed(
    page: Page, frontend_url: str, backend_server: str
) -> None:
    _seed_rich()
    admin = api_login(backend_server, "admin")
    tickets = api_get(backend_server, admin, "/api/v1/tickets?page_size=100")
    assert tickets.status_code == 200, tickets.text
    by_number = {item["ticket_no"]: item for item in tickets.json()["items"]}
    rework_id = by_number["FT-DEMO-0007"]["id"]
    review_id = by_number["FT-DEMO-0008"]["id"]
    assert by_number["FT-DEMO-0007"]["status"] == "REWORK_PENDING_DISPATCH"
    assert by_number["FT-DEMO-0008"]["status"] == "MANUAL_REVIEW"
    login(page, frontend_url, "admin")
    page.goto(f"{frontend_url}/tickets/{rework_id}")
    expect(page.get_by_test_id("workorder-detail-no")).to_have_text(
        "FT-DEMO-0007", timeout=30_000
    )
    expect(page.get_by_test_id("workorder-detail-rework-count")).to_have_text("1")
    page.get_by_test_id("nav-desktop-dispatch").click()
    page.get_by_test_id("dispatch-queue-row-FT-DEMO-0007").click()
    page.get_by_test_id("dispatch-open-btn").click()
    page.get_by_test_id("dispatch-assignee-select").click()
    page.get_by_test_id("dispatch-assignee-option-tech3").click()
    with page.expect_response(
        lambda response: (
            response.request.method == "POST"
            and response.url.endswith(f"/api/v1/tickets/{rework_id}/dispatch")
        )
    ) as reassigned:
        page.get_by_test_id("dispatch-confirm-btn").click()
        confirm_message_box(page, "确认")
    assert reassigned.value.status == 201, reassigned.value.text()
    assert reassigned.value.json()["ticket_status"] == "DISPATCHED"
    assert reassigned.value.json()["rework_order_id"] is not None
    page.goto(f"{frontend_url}/tickets/{review_id}")
    expect(page.get_by_test_id("workorder-manual-review-notice")).to_be_visible(
        timeout=30_000
    )
    expect(page.get_by_test_id("workorder-detail-rework-count")).to_have_text("3")
    page.get_by_test_id("escalation-manual-review-btn").click()
    page.locator('input[name="review-resolution"][value="TERMINATE_CANCEL"]').check()
    page.get_by_test_id("escalation-resolve-reason-input").fill(
        "演示：人工复核确认终止处理"
    )
    page.get_by_test_id("escalation-resolve-btn").click()
    with page.expect_response(
        lambda response: (
            response.request.method == "POST"
            and response.url.endswith(f"/api/v1/tickets/{review_id}/review-resolve")
        )
    ) as resolved:
        confirm_message_box(page, "确认裁决")
    assert resolved.value.status == 200, resolved.value.text()
    assert resolved.value.json()["status"] == "CANCELLED"
    page.reload()
    expect(page.get_by_test_id("workorder-detail-no")).to_have_text(
        "FT-DEMO-0008", timeout=30_000
    )
    _seed_rich()
    after = api_get(backend_server, admin, f"/api/v1/tickets/{review_id}")
    after_rework = api_get(backend_server, admin, f"/api/v1/tickets/{rework_id}")
    assert after.status_code == 200 and after_rework.status_code == 200
    assert after.json()["status"] == "CANCELLED"
    assert after_rework.json()["status"] == "DISPATCHED"
