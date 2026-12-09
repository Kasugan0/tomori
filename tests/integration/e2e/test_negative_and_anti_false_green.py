"""Browser-level rejection checks against the real inspection form."""

from pathlib import Path
from typing import TypedDict

import pytest
from playwright.sync_api import Page, expect

from integration.e2e.conftest import login, select_option


class UploadFile(TypedDict):
    name: str
    mimeType: str
    buffer: bytes


@pytest.mark.parametrize("bad_kind", ["corrupt", "mime"])
def test_inspection_rejects_bad_image_and_recovers_without_request(
    page: Page,
    frontend_url: str,
    e2e_upload_files: dict[str, Path],
    bad_kind: str,
) -> None:
    page.set_viewport_size({"width": 1280, "height": 800})
    login(page, frontend_url, "inspector1")
    page.wait_for_url("**/inspection/new", timeout=20_000)
    select_option(
        page, "inspection-pole-select", "inspection-pole-option-SL-ZZ-JS-0001"
    )
    valid = e2e_upload_files["night_normal_lit"].read_bytes()
    image: UploadFile = {
        "name": "inspection.png",
        "mimeType": "image/png" if bad_kind == "corrupt" else "application/pdf",
        "buffer": b"not an image" if bad_kind == "corrupt" else valid,
    }
    requests: list[str] = []
    page.on(
        "request",
        lambda request: (
            requests.append(request.url)
            if request.method == "POST"
            and request.url.endswith("/api/v1/tickets/ai-candidates")
            else None
        ),
    )
    page.get_by_test_id("inspection-photo-input").set_input_files(image)
    error = page.get_by_test_id("inspection-photo-error")
    expect(error).to_have_attribute(
        "data-code", "UNSUPPORTED_IMAGE_FORMAT", timeout=15_000
    )
    expect(page.get_by_test_id("inspection-ai-analyze-btn")).to_be_disabled()
    assert requests == []

    page.get_by_test_id("inspection-photo-input").set_input_files(
        str(e2e_upload_files["night_normal_lit"])
    )
    expect(error).to_have_count(0)
    expect(page.get_by_test_id("inspection-ai-analyze-btn")).to_be_enabled()
    with page.expect_response(
        lambda response: (
            response.request.method == "POST"
            and response.url.endswith("/api/v1/tickets/ai-candidates")
        ),
        timeout=30_000,
    ) as analyzed:
        page.get_by_test_id("inspection-ai-analyze-btn").click()
    assert analyzed.value.status in {200, 201}, analyzed.value.text()
    assert len(requests) == 1
    expect(page.get_by_test_id("inspection-candidates-list")).to_be_visible(
        timeout=20_000
    )
