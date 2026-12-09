"""The dispatch board retrieves pending tickets beyond the first API page."""

import sys
from functools import partial
from typing import Any
from uuid import uuid4

import pytest
from playwright.sync_api import Page

from integration.conftest import build_ticket_operation_headers
from integration.e2e.conftest import (
    _localhost_client,
    api_get,
    api_login,
    create_lighting_point,
    login,
)
from integration.e2e.test_deep_business_flows import _create_ticket


def _retire(backend: str, token: str, path: str, status: str) -> None:
    with _localhost_client() as client:
        response = client.patch(
            f"{backend}/api/v1/{path}",
            headers={"Authorization": f"Bearer {token}"},
            json={"status": status},
        )
    assert response.status_code == 200, response.text


def _cancel(backend: str, token: str, ticket: int) -> None:
    auth_headers = {"Authorization": f"Bearer {token}"}
    url = f"{backend}/api/v1/tickets/{ticket}"
    with _localhost_client() as client:
        me = client.get(f"{backend}/api/v1/auth/me", headers=auth_headers)
        assert me.status_code == 200, me.text
        fence = client.get(f"{url}/operation-fence", headers=auth_headers)
        assert fence.status_code == 200, fence.text
        snapshot = fence.json()
        assert snapshot["version"] == 1
        response = client.post(
            f"{url}/cancel",
            headers=build_ticket_operation_headers(
                auth_headers,
                ticket,
                "cancel",
                epoch=snapshot["epoch"],
                owner_id=me.json()["account"]["id"],
                generation=int(snapshot["generation"]),
            ),
            json={"cancel_reason": "E2E 验证结束"},
        )
    assert response.status_code == 200, response.text


def test_dispatch_board_loads_old_ticket_beyond_first_page(
    page: Page, frontend_url: str, backend_server: str, request: pytest.FixtureRequest
) -> None:
    admin = api_login(backend_server, "admin")
    run_id = uuid4().hex[:12]
    inspector = api_login(backend_server, "inspector1")
    first_id = None
    for index in range(101):
        point = create_lighting_point(
            backend_server, admin, point_code=f"SL-QUEUE-{run_id}-{index:03d}"
        )
        request.addfinalizer(
            partial(
                _retire, backend_server, admin, f"lighting-points/{point}", "RETIRED"
            )
        )
        ticket_id = _create_ticket(
            backend_server,
            inspector,
            fault_type="OTHER",
            title=f"分页队列 {index}",
            point_id=point,
        )
        request.addfinalizer(partial(_cancel, backend_server, admin, ticket_id))
        if first_id is None:
            first_id = ticket_id
    response = api_get(
        backend_server,
        admin,
        "/api/v1/tickets?status=PENDING_DISPATCH&page=2&page_size=100",
    )
    assert response.status_code == 200, response.text
    second = response.json()["items"]
    assert second, "must establish a real second page"
    old = next((item for item in second if item["id"] == first_id), None)
    assert old is not None, "the earliest created ticket must appear on the second page"
    login(page, frontend_url, "admin")
    page.goto(f"{frontend_url}/dispatch", wait_until="networkidle")
    page.get_by_test_id(f"dispatch-queue-row-{old['ticket_no']}").wait_for(
        state="visible"
    )

    hits: list[str] = []

    def page_two(route: Any) -> None:
        hits.append(route.request.url)
        route.fulfill(
            status=500,
            content_type="application/json",
            body='{"error":{"code":"QUEUE_PAGE2_FAIL","message":"队列后页失败"}}',
        )

    def target(url: Any) -> bool:
        return (
            "/api/v1/tickets?" in url
            and "page=2" in url
            and "status=PENDING_DISPATCH" in url
        )

    page.route(target, page_two)
    try:
        page.reload(wait_until="networkidle")
        assert hits
        assert (
            "队列后页失败" in page.get_by_test_id("error-banner-message").inner_text()
        )
    finally:
        failure = sys.exception()
        try:
            page.unroute(target, handler=page_two)
        except Exception as cleanup_error:
            if failure is None:
                raise
            failure.add_note(f"注销分页路由失败: {cleanup_error!r}")
