"""Ticket detail candidate responses remain scoped to the current ticket."""

import asyncio

import pytest
from playwright.async_api import Route, async_playwright, expect

from integration.e2e.conftest import api_get, api_login, create_lighting_point
from integration.e2e.test_deep_business_flows import _create_ticket
from integration.e2e.test_dispatch_candidate_errors import (
    _candidate_requests,
    _observe_candidate_error,
)


@pytest.fixture(autouse=True)
def _artifact_capture() -> None:
    pass


@pytest.mark.parametrize("case", ["stale500", "current500", "current401"])
async def test_ticket_candidate_error_context(
    backend_server: str, frontend_url: str, case: str
) -> None:
    admin = api_login(backend_server, "admin")
    inspector = api_login(backend_server, "inspector1")
    pa = create_lighting_point(backend_server, admin, point_code=f"SL-TCERR-A-{case}")
    pb = create_lighting_point(backend_server, admin, point_code=f"SL-TCERR-B-{case}")
    a = _create_ticket(
        backend_server, inspector, fault_type="OTHER", title="详情候选A", point_id=pa
    )
    b = _create_ticket(
        backend_server, inspector, fault_type="OTHER", title="详情候选B", point_id=pb
    )
    no_b = api_get(backend_server, admin, f"/api/v1/tickets/{b}").json()["ticket_no"]
    held, release, delivered = asyncio.Event(), asyncio.Event(), asyncio.Event()
    candidate_path = f"/api/v1/tickets/{a}/dispatch-candidates"
    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        try:
            page = await browser.new_page()
            await page.goto(frontend_url)
            await page.evaluate(
                """t => {sessionStorage.setItem('tomori_access_token', t);
              sessionStorage.setItem('tomori_role_code', 'ADMIN');}""",
                admin,
            )
            hits = _candidate_requests(page)
            await page.goto(f"{frontend_url}/tickets/{a}", wait_until="networkidle")

            if case == "stale500":
                await _observe_candidate_error(page, candidate_path)

            async def intercept(route: Route) -> None:
                held.set()
                await release.wait()
                await route.fulfill(
                    status=401 if case == "current401" else 500,
                    content_type="application/json",
                    body='{"error":{"code":"CANDIDATE_FAILURE","message":"详情候选注入失败"}}',
                )
                delivered.set()

            await page.route(f"**{candidate_path}", intercept)
            await page.get_by_role("button", name="立即派工").click()
            await asyncio.wait_for(held.wait(), 10)
            assert hits == [("GET", candidate_path)] and not delivered.is_set()
            if case == "stale500":
                async with page.expect_response(
                    lambda r: r.url.endswith(f"/tickets/{b}") and r.status == 200
                ):
                    await page.evaluate(
                        """async id => (await import('/src/router/index.ts'))
                      .router.push(`/tickets/${id}`)""",
                        b,
                    )
                await expect(page.get_by_test_id("workorder-detail-no")).to_have_text(
                    no_b
                )
            release.set()
            await asyncio.wait_for(delivered.wait(), 10)
            if case == "current401":
                await page.wait_for_url("**/login?**")
                assert (
                    await page.evaluate("sessionStorage.getItem('tomori_access_token')")
                    is None
                )
            elif case == "current500":
                await page.get_by_text("详情候选注入失败", exact=False).first.wait_for(
                    state="visible"
                )
                assert (
                    await page.evaluate("sessionStorage.getItem('tomori_access_token')")
                    == admin
                )
            else:
                await page.wait_for_function("window.__candidateResponseStatus === 500")
                assert (
                    await page.get_by_text("详情候选注入失败", exact=False).count() == 0
                )
                assert (
                    await page.evaluate("sessionStorage.getItem('tomori_access_token')")
                    == admin
                )
                assert (
                    await page.get_by_test_id("workorder-detail-no").inner_text()
                ).strip() == no_b
            assert hits == [("GET", candidate_path)]
        finally:
            await browser.close()
