"""A late write must not release another session's active ticket lock."""

import asyncio

import pytest
from playwright.async_api import Page, Route, async_playwright, expect

from integration.conftest import DEMO_CREDENTIALS
from integration.e2e.conftest import api_get, api_login, create_lighting_point
from integration.e2e.test_deep_business_flows import _create_ticket


@pytest.fixture(autouse=True)
def _artifact_capture() -> None:
    pass


async def test_old_write_cannot_release_new_write_lock(
    backend_server: str, frontend_url: str
) -> None:
    admin = api_login(backend_server, "admin")
    inspector = api_login(backend_server, "inspector1")
    point = create_lighting_point(backend_server, admin, point_code="SL-E2E-WRITE-SESS")
    tid = _create_ticket(
        backend_server,
        inspector,
        fault_type="OTHER",
        title="跨会话写锁",
        point_id=point,
    )
    a_hit, a_release, a_done = asyncio.Event(), asyncio.Event(), asyncio.Event()
    b_hit, b_release, b_done = asyncio.Event(), asyncio.Event(), asyncio.Event()
    results: list[tuple[str, int]] = []
    auth_headers: dict[str, str] = {}
    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        try:
            page = await browser.new_page()
            await page.goto(frontend_url, wait_until="networkidle")
            await page.evaluate(
                """async ([user, secret]) => {
              const {useAuthStore} = await import('/src/stores/auth.ts');
              const {pinia} = await import('/src/stores/pinia.ts');
              await useAuthStore(pinia).login(user, secret);
            }""",
                list(DEMO_CREDENTIALS["inspector1"]),
            )

            token_a = await page.evaluate(
                "sessionStorage.getItem('tomori_access_token')"
            )

            async def intercept(route: Route) -> None:
                if route.request.url.endswith("/cancel"):
                    auth_headers["A"] = route.request.headers.get("authorization", "")
                    a_hit.set()
                    await a_release.wait()
                    response = await route.fetch()
                    results.append(("A", response.status))
                    await route.fulfill(response=response)
                    a_done.set()
                else:
                    auth_headers["B"] = route.request.headers.get("authorization", "")
                    response = await route.fetch()
                    results.append(("B", response.status))
                    b_hit.set()
                    await b_release.wait()
                    await route.fulfill(response=response)
                    b_done.set()

            await page.route(f"**/api/v1/tickets/{tid}/cancel", intercept)
            await page.route(f"**/api/v1/tickets/{tid}/regrade", intercept)
            await page.evaluate(
                (
                    """async id => {
              const {useTicketsStore} = await import('/src/stores/tickets.ts');
              const {pinia} = await import('/src/stores/pinia.ts');
              window.writeA = """
                    """useTicketsStore(pinia).cancel(id, '旧会话撤销', """
                    """crypto.randomUUID())
                .then(() => 'resolved', () => 'rejected');
            }"""
                ),
                tid,
            )
            await asyncio.wait_for(a_hit.wait(), 10)
            await page.evaluate(
                """async ([user, secret]) => {
              const {useAuthStore} = await import('/src/stores/auth.ts');
              const {pinia} = await import('/src/stores/pinia.ts');
              const auth = useAuthStore(pinia);
              auth.clearSession();
              await auth.login(user, secret);
            }""",
                list(DEMO_CREDENTIALS["admin"]),
            )
            token_b = await page.evaluate(
                "sessionStorage.getItem('tomori_access_token')"
            )
            await page.evaluate(
                """async id => {
              const {useTicketsStore} = await import('/src/stores/tickets.ts');
              const {pinia} = await import('/src/stores/pinia.ts');
              window.writeB = useTicketsStore(pinia).regrade(id,
                {priority: 'P1', reason: '新会话调级'}, crypto.randomUUID())
                .then(() => 'resolved', () => 'rejected');
            }""",
                tid,
            )
            await asyncio.wait_for(b_hit.wait(), 10)
            assert token_a and token_b and token_a != token_b
            assert auth_headers == {"A": f"Bearer {token_a}", "B": f"Bearer {token_b}"}
            assert (
                results == [("B", 200)] and not a_done.is_set() and not b_done.is_set()
            )
            a_release.set()
            await asyncio.wait_for(a_done.wait(), 10)
            assert await page.evaluate("window.writeA") == "rejected"
            locked = await page.evaluate(
                """async id => {
              const {useTicketsStore} = await import('/src/stores/tickets.ts');
              const {pinia} = await import('/src/stores/pinia.ts');
              return useTicketsStore(pinia).writingTicketIds.includes(id);
            }""",
                tid,
            )
            assert locked and not b_done.is_set()
            b_release.set()
            await asyncio.wait_for(b_done.wait(), 10)
            assert await page.evaluate("window.writeB") == "resolved"
            assert results == [("B", 200), ("A", 200)]
            assert not await page.evaluate(
                """async id => {
                  const {useTicketsStore} = await import('/src/stores/tickets.ts');
                  const {pinia} = await import('/src/stores/pinia.ts');
                  return useTicketsStore(pinia).writingTicketIds.includes(id);
                }""",
                tid,
            )
        finally:
            await browser.close()
    detail = api_get(backend_server, admin, f"/api/v1/tickets/{tid}").json()
    assert detail["status"] == "CANCELLED" and detail["priority"] == "P1"


async def test_ui_old_write_does_not_unlock_new_session(
    backend_server: str, frontend_url: str
) -> None:
    (
        """Observe delivery and the new UI lock; deferred unit tests cover promise"""
        """ settlement."""
    )
    admin = api_login(backend_server, "admin")
    inspector = api_login(backend_server, "inspector1")
    point = create_lighting_point(backend_server, admin, point_code="SL-E2E-WRITE-UI")
    tid = _create_ticket(
        backend_server,
        inspector,
        fault_type="OTHER",
        title="界面跨会话写锁",
        point_id=point,
    )
    ticket_no = api_get(backend_server, inspector, f"/api/v1/tickets/{tid}").json()[
        "ticket_no"
    ]
    old_ready, old_release = asyncio.Event(), asyncio.Event()
    new_ready, new_release = asyncio.Event(), asyncio.Event()
    statuses: dict[str, int] = {}
    finished: list[str] = []

    async def login_ui(page: Page, account: str) -> None:
        username, secret = DEMO_CREDENTIALS[account]
        await page.get_by_test_id("auth-username-input").fill(username)
        await page.get_by_placeholder("请输入密码").fill(secret)
        await page.get_by_test_id("auth-login-submit").click()
        await page.wait_for_url(
            "**/dashboard" if account == "admin" else "**/inspection/new"
        )

    async def open_ticket(page: Page) -> None:
        await page.get_by_test_id("nav-desktop-workorders").click()
        await page.wait_for_url("**/tickets")
        await page.get_by_placeholder("搜索工单号 / 标题 / 点位").fill(ticket_no)
        await page.get_by_role("button", name="查询", exact=True).click()
        await page.get_by_test_id(f"workorder-row-{ticket_no}").click()
        await expect(page.get_by_test_id("workorder-detail-no")).to_have_text(ticket_no)

    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        try:
            page = await browser.new_page(viewport={"width": 1280, "height": 800})
            await page.goto(f"{frontend_url}/login")
            await login_ui(page, "admin")
            await open_ticket(page)

            async def intercept(route: Route) -> None:
                old = route.request.url.endswith("/regrade")
                key = "old" if old else "new"
                response = await route.fetch()
                statuses[key] = response.status
                (old_ready if old else new_ready).set()
                await (old_release if old else new_release).wait()
                await route.fulfill(response=response)

            page.on(
                "requestfinished",
                lambda req: finished.append(req.url) if req.method == "POST" else None,
            )
            await page.route(f"**/api/v1/tickets/{tid}/regrade", intercept)
            await page.route(f"**/api/v1/tickets/{tid}/cancel", intercept)
            await page.get_by_role("button", name="手工调级").click()
            dialog = page.get_by_role("dialog", name="手工调整工单优先级")
            await dialog.locator(".arco-select").click()
            await dialog.locator(".arco-select-option").filter(has_text="P1").click()
            await dialog.get_by_placeholder("请填写优先级调整理由").fill("旧会话调级")
            await dialog.get_by_role("button", name="确认调级").click()
            await asyncio.wait_for(old_ready.wait(), 10)
            assert statuses["old"] == 200
            await page.get_by_test_id("auth-logout-btn").first.click()
            await page.wait_for_url("**/login")
            await login_ui(page, "inspector1")
            await open_ticket(page)
            await page.get_by_test_id("workorder-cancel-reason-input").fill(
                "新会话撤销"
            )
            await page.get_by_test_id("workorder-cancel-confirm-btn").click()
            await (
                page.get_by_role("dialog", name="确认撤销误报")
                .get_by_role("button", name="确认撤销", exact=True)
                .click()
            )
            await asyncio.wait_for(new_ready.wait(), 10)
            assert statuses["new"] == 200
            await expect(page.get_by_test_id("workorder-cancel-btn")).to_be_disabled()
            async with page.expect_request_finished(
                lambda req: (
                    req.method == "POST" and req.url.endswith(f"/tickets/{tid}/regrade")
                )
            ):
                old_release.set()
            assert not any(url.endswith(f"/tickets/{tid}/cancel") for url in finished)
            await expect(page.get_by_test_id("workorder-cancel-btn")).to_be_disabled()
            await expect(
                page.get_by_test_id("workorder-detail-status")
            ).to_have_attribute("data-status", "PENDING_DISPATCH")
            async with page.expect_response(
                lambda response: (
                    response.request.method == "POST"
                    and response.url.endswith(f"/tickets/{tid}/cancel")
                )
            ) as cancel_response:
                new_release.set()
            assert (await cancel_response.value).status == 200
            await expect(
                page.get_by_test_id("workorder-detail-status")
            ).to_have_attribute("data-status", "CANCELLED")
            await expect(
                page.get_by_test_id("workorder-detail-priority")
            ).to_have_attribute("data-priority", "P1")
            await expect(page.get_by_test_id("auth-logout-btn").first).to_be_visible()
        finally:
            old_release.set()
            new_release.set()
            await browser.close()
    detail = api_get(backend_server, inspector, f"/api/v1/tickets/{tid}").json()
    assert detail["status"] == "CANCELLED" and detail["priority"] == "P1"
