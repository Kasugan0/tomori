"""Technician workbench loads historical dispatches beyond the first page."""

import sys
from functools import partial
from typing import Any
from uuid import uuid4

import pytest
from playwright.sync_api import Page, expect

from integration.conftest import build_ticket_operation_headers
from integration.e2e.conftest import (
    _localhost_client,
    api_get,
    api_login,
    create_lighting_point,
    login,
)
from integration.e2e.test_deep_business_flows import (
    _api_reject_dispatch,
    _create_ticket,
    _dispatch,
)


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


def _reject_if_pending(
    backend: str, token: str, dispatch: int, pending: list[bool]
) -> None:
    if pending[0]:
        _api_reject_dispatch(backend, token, dispatch, "E2E 验证结束")


def test_repair_workbench_loads_second_page_and_reports_failure(
    page: Page, frontend_url: str, backend_server: str, request: pytest.FixtureRequest
) -> None:
    admin = api_login(backend_server, "admin")
    run_id = uuid4().hex[:12]
    inspector = api_login(backend_server, "inspector1")
    tech = api_login(backend_server, "tech1")
    first = None
    for i in range(101):
        point = create_lighting_point(
            backend_server, admin, point_code=f"SL-TODO-{run_id}-{i:03d}"
        )
        request.addfinalizer(
            partial(
                _retire, backend_server, admin, f"lighting-points/{point}", "RETIRED"
            )
        )
        ticket = _create_ticket(
            backend_server,
            inspector,
            fault_type="OTHER",
            title=f"待办分页{i}",
            point_id=point,
        )
        request.addfinalizer(partial(_cancel, backend_server, admin, ticket))
        dispatch = _dispatch(backend_server, admin, ticket)
        pending = [True]
        request.addfinalizer(
            partial(_reject_if_pending, backend_server, tech, dispatch, pending)
        )
        if first is None:
            first = dispatch
        _api_reject_dispatch(backend_server, tech, dispatch, "当前无法处理")
        pending[0] = False

    other_point = create_lighting_point(
        backend_server, admin, point_code=f"SL-TODO-{run_id}-OTHER"
    )
    request.addfinalizer(
        partial(
            _retire, backend_server, admin, f"lighting-points/{other_point}", "RETIRED"
        )
    )
    other_ticket = _create_ticket(
        backend_server,
        inspector,
        fault_type="OTHER",
        title="另一维修员待办",
        point_id=other_point,
    )
    request.addfinalizer(partial(_cancel, backend_server, admin, other_ticket))
    tech2 = api_login(backend_server, "tech2")
    other_dispatch = _dispatch(backend_server, admin, other_ticket, username="tech2")
    request.addfinalizer(
        partial(
            _api_reject_dispatch, backend_server, tech2, other_dispatch, "E2E 验证结束"
        )
    )
    other_response = api_get(
        backend_server, tech2, "/api/v1/dispatches?page=1&page_size=100"
    )
    assert other_response.status_code == 200, other_response.text
    other_ids = {item["id"] for item in other_response.json()["items"]}
    assert other_dispatch in other_ids and first not in other_ids
    first_page = api_get(
        backend_server, tech, "/api/v1/dispatches?page=1&page_size=100"
    )
    second = api_get(backend_server, tech, "/api/v1/dispatches?page=2&page_size=100")
    assert first_page.status_code == 200, first_page.text
    assert second.status_code == 200, second.text
    first_ids = {item["id"] for item in first_page.json()["items"]}
    second_ids = {item["id"] for item in second.json()["items"]}
    assert first in second_ids
    assert not (first_ids & second_ids)
    assert other_dispatch not in first_ids | second_ids
    login(page, frontend_url, "tech1")
    page.goto(f"{frontend_url}/repairs", wait_until="networkidle")
    page.get_by_test_id(f"repair-row-{first}").wait_for(state="visible")
    expect(page.get_by_test_id(f"repair-row-{other_dispatch}")).to_have_count(0)
    hits: list[str] = []

    def fail(route: Any) -> None:
        hits.append(route.request.url)
        route.fulfill(
            status=500,
            content_type="application/json",
            body='{"error":{"code":"TODO_PAGE_ERROR","message":"待办后页错误"}}',
        )

    def match(url: Any) -> bool:
        return "/api/v1/dispatches?" in url and "page=2" in url

    page.route(match, fail)
    try:
        page.reload(wait_until="networkidle")
        assert hits
        assert (
            "待办后页错误" in page.get_by_test_id("error-banner-message").inner_text()
        )
    finally:
        failure = sys.exception()
        try:
            page.unroute(match, handler=fail)
        except Exception as cleanup_error:
            if failure is None:
                raise
            failure.add_note(f"注销分页路由失败: {cleanup_error!r}")
