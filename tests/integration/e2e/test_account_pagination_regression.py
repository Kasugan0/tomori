"""Audit filters load all account options and send numeric query parameters."""

import sys
from functools import partial
from typing import Any
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest
from playwright.sync_api import Page, Response, expect

from integration.e2e.conftest import _localhost_client, api_get, api_login, login


def _retire(backend: str, token: str, path: str, status: str) -> None:
    with _localhost_client() as client:
        response = client.patch(
            f"{backend}/api/v1/{path}",
            headers={"Authorization": f"Bearer {token}"},
            json={"status": status},
        )
    assert response.status_code == 200, response.text


def test_account_second_page_option_and_failure(
    page: Page, frontend_url: str, backend_server: str, request: pytest.FixtureRequest
) -> None:
    admin = api_login(backend_server, "admin")
    run_id = uuid4().hex[:12]
    with _localhost_client() as client:
        for i in range(101):
            response = client.post(
                f"{backend_server}/api/v1/accounts",
                headers={"Authorization": f"Bearer {admin}"},
                json={
                    "username": f"page_{run_id}_{i:03d}",
                    "password": "PageTestPassword123!",
                    "full_name": f"分页账号{i}",
                    "role_code": "INSPECTOR",
                },
            )
            assert response.status_code == 201, response.text
            created = response.json()
            request.addfinalizer(
                partial(
                    _retire,
                    backend_server,
                    admin,
                    f"accounts/{created['id']}",
                    "DISABLED",
                )
            )
            if i == 0:
                account = created
    first = api_get(backend_server, admin, "/api/v1/accounts?page=1&page_size=100")
    second = api_get(backend_server, admin, "/api/v1/accounts?page=2&page_size=100")
    assert first.status_code == second.status_code == 200
    assert account["id"] not in {item["id"] for item in first.json()["items"]}
    assert account["id"] in {item["id"] for item in second.json()["items"]}
    login(page, frontend_url, "admin")
    page.goto(f"{frontend_url}/audit", wait_until="networkidle")
    page.get_by_placeholder("全部操作人").click()
    page.get_by_role(
        "option", name=f"{account['full_name']} ({account['username']})"
    ).click()
    with page.expect_response(
        lambda r: (
            urlsplit(r.url).path == "/api/v1/audit-logs" and r.request.method == "GET"
        )
    ) as filtered:
        page.get_by_role("button", name="筛选", exact=True).click()
    assert filtered.value.status == 200
    assert parse_qs(urlsplit(filtered.value.url).query)["actor_account_id"] == [
        str(account["id"])
    ]
    assert all(
        item["actor_account_id"] == account["id"]
        for item in filtered.value.json()["items"]
    )
    hits: list[str] = []

    def fail(route: Any) -> None:
        hits.append(route.request.url)
        route.fulfill(
            status=500,
            content_type="application/json",
            body='{"error":{"code":"ACCOUNT_PAGE_ERROR","message":"账号后页错误"}}',
        )

    def match(url: Any) -> bool:
        return "/api/v1/accounts?" in url and "page=2" in url

    page.route(match, fail)
    try:
        page.reload(wait_until="networkidle")
        assert hits
        assert (
            "账号后页错误" in page.get_by_test_id("error-banner-message").inner_text()
        )
    finally:
        failure = sys.exception()
        try:
            page.unroute(match, handler=fail)
        except Exception as cleanup_error:
            if failure is None:
                raise
            failure.add_note(f"注销分页路由失败: {cleanup_error!r}")


def test_audit_numeric_filters_send_exact_query_parameters(
    page: Page, frontend_url: str
) -> None:
    """Number inputs must send GET filters; clearing and reset must omit them."""
    unexpected: list[str] = []

    def mock_api(route: Any) -> None:
        request = route.request
        path = urlsplit(request.url).path
        if request.method == "GET" and path == "/api/v1/auth/me":
            route.fulfill(
                json={
                    "account": {
                        "id": 1,
                        "username": "audit-filter-test",
                        "full_name": "审计筛选测试",
                        "role_code": "ADMIN",
                    },
                    "role_code": "ADMIN",
                    "scope_authorizations": [],
                }
            )
        elif request.method == "GET" and path in (
            "/api/v1/accounts",
            "/api/v1/audit-logs",
        ):
            route.fulfill(json={"items": [], "total": 0, "page": 1, "page_size": 100})
        else:
            unexpected.append(f"{request.method} {path}")
            route.fulfill(
                status=599, json={"error": {"code": "UNEXPECTED_TEST_REQUEST"}}
            )

    page.route("**/api/v1/**", mock_api)
    try:
        page.add_init_script(
            "sessionStorage.setItem('tomori_access_token', 'audit-filter-mock');"
            "sessionStorage.setItem('tomori_role_code', 'ADMIN');"
        )
        page.goto(f"{frontend_url}/audit", wait_until="networkidle")
        ticket_id = page.get_by_label("工单 ID", exact=True)
        status = page.get_by_label("HTTP 状态", exact=True)
        search = page.get_by_role("button", name="筛选", exact=True)
        expected_base = {"page": ["1"], "page_size": ["30"]}

        def audit_response(response: Response) -> bool:
            return (
                urlsplit(response.url).path == "/api/v1/audit-logs"
                and response.request.method == "GET"
            )

        for ticket_value, status_value in (
            ("42", ""),
            ("", "503"),
            ("42", "503"),
            ("", ""),
        ):
            ticket_id.fill(ticket_value)
            status.fill(status_value)
            with page.expect_response(audit_response) as response_info:
                search.click()
            response = response_info.value
            expected_query = dict(expected_base)
            if ticket_value:
                expected_query["ticket_id"] = [ticket_value]
            if status_value:
                expected_query["response_status"] = [status_value]
            assert response.status == 200
            assert parse_qs(urlsplit(response.url).query) == expected_query

        ticket_id.fill("73")
        status.fill("201")
        with page.expect_response(audit_response) as reset_response:
            page.get_by_role("button", name="重置", exact=True).click()
        assert reset_response.value.status == 200
        assert parse_qs(urlsplit(reset_response.value.url).query) == expected_base
        expect(ticket_id).to_have_value("")
        expect(status).to_have_value("")
        assert not unexpected, unexpected
    finally:
        failure = sys.exception()
        try:
            page.unroute("**/api/v1/**", handler=mock_api)
        except Exception as cleanup_error:
            if failure is None:
                raise
            failure.add_note(f"注销模拟路由失败: {cleanup_error!r}")
