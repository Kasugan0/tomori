"""Regression checks for the E2E browser event guard.

Uses a self-managed `sync_playwright` browser per test: the pytest-playwright
session fixture keeps a greenlet event loop alive in this process, which would
poison every subsequent asyncio unit test.
"""

import json
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest
from integration.e2e import conftest as e2e_conftest
from playwright.sync_api import Page, sync_playwright


@pytest.fixture
def page() -> Iterator[Page]:
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        try:
            yield browser.new_page()
        finally:
            browser.close()


@pytest.fixture
def capture(page: Page, tmp_path: Path) -> tuple[Iterator[None], Path]:
    node = SimpleNamespace(nodeid="browser-events", stash={})
    fixture = e2e_conftest._artifact_capture._get_wrapped_function()(
        SimpleNamespace(node=node), page, tmp_path
    )
    next(fixture)
    return fixture, tmp_path


@pytest.mark.parametrize("event", ["console", "pageerror", "requestfailed"])
def test_unexpected_browser_event_fails_and_saves_diagnostics(
    page: Page, capture: tuple[Iterator[None], Path], event: str
) -> None:
    fixture, artifacts = capture
    page.set_content("<html><body>ready</body></html>")
    if event == "console":
        page.evaluate("console.error('private detail')")
    elif event == "pageerror":
        page.evaluate("setTimeout(() => { throw new Error('private detail') }, 0)")
        page.wait_for_timeout(100)
    else:
        page.route("**/failed", lambda route: route.abort())
        page.evaluate("fetch('http://example.test/failed').catch(() => {})")
        page.wait_for_timeout(100)
    with pytest.raises(pytest.fail.Exception, match="Unexpected browser events"):
        next(fixture)
    diagnostic = json.loads((artifacts / "browser-events.diagnostic.json").read_text())
    assert any(
        item["event"] == {"console": "console_error"}.get(event, event)
        for item in diagnostic["events"]
    )
    assert "private detail" not in json.dumps(diagnostic)


def test_navigation_abort_request_failed_is_ignored(
    page: Page, capture: tuple[Iterator[None], Path]
) -> None:
    fixture, _ = capture
    page.set_content(
        '<button id="go" onclick="fetch(\'https://httpbin.org/delay/10\'); '
        "location.href='about:blank'\">go</button>"
    )
    page.locator("#go").click()
    page.wait_for_timeout(2000)
    with pytest.raises(StopIteration):
        next(fixture)


def test_connection_refused_request_failed_fails(
    page: Page, capture: tuple[Iterator[None], Path]
) -> None:
    fixture, artifacts = capture
    page.set_content('<img src="http://127.0.0.1:1/no">')
    page.wait_for_timeout(500)
    with pytest.raises(pytest.fail.Exception, match="Unexpected browser events"):
        next(fixture)
    diagnostic = json.loads((artifacts / "browser-events.diagnostic.json").read_text())
    event = next(
        item for item in diagnostic["events"] if item["event"] == "requestfailed"
    )
    assert event["resource_type"] == "image"
    assert event["url"].startswith("http://127.0.0.1:1/")
    assert event["failure"].startswith("net::ERR_")


def test_http_error_console_message_does_not_fail(
    page: Page, capture: tuple[Iterator[None], Path]
) -> None:
    fixture, _ = capture
    messages = []
    page.on("console", lambda message: messages.append(message.text))
    page.route("**/failure", lambda route: route.fulfill(status=500, body="error"))
    page.goto("http://example.test/failure", wait_until="load")
    assert any(message.startswith("Failed to load resource:") for message in messages)
    with pytest.raises(StopIteration):
        next(fixture)
