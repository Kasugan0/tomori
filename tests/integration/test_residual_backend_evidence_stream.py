"""Streaming evidence uploads must parse before locking and clean up their spools."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from tempfile import SpooledTemporaryFile
from typing import Any
from unittest.mock import patch

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncEngine

from integration.conftest import (
    auth_headers_for,
    make_static_image,
    new_idem_key,
    ticket_operation_headers,
)
from integration.test_api_state_machine import _create_manual_ticket
from integration.test_residual_backend_acceptance_role import _business_snapshot
from tomori.settings import MAX_FILES_PER_REQUEST, get_settings

_BOUNDARY = "evidence-stream-boundary"


def _body() -> bytes:
    return (
        (
            f"--{_BOUNDARY}\r\n"
            'Content-Disposition: form-data; name="evidence_type"\r\n\r\n'
            "INSPECTION_PHOTO\r\n"
            f'--{_BOUNDARY}\r\nContent-Disposition: form-data; name="files"; '
            'filename="evidence.png"\r\nContent-Type: image/png\r\n\r\n'
        ).encode()
        + make_static_image("PNG")
        + f"\r\n--{_BOUNDARY}--\r\n".encode()
    )


def _files(directory: Path) -> set[Path]:
    return {path for path in directory.rglob("*") if path.is_file()}


@pytest.fixture
def spools() -> Iterator[list[SpooledTemporaryFile[bytes]]]:
    opened: list[SpooledTemporaryFile[bytes]] = []

    def create(*args: Any, **kwargs: Any) -> SpooledTemporaryFile[bytes]:
        spool: SpooledTemporaryFile[bytes] = SpooledTemporaryFile(*args, **kwargs)  # noqa: SIM115
        opened.append(spool)
        return spool

    with patch("starlette.formparsers.SpooledTemporaryFile", side_effect=create):
        yield opened


@pytest.mark.parametrize("change", ["status", "identity"])
async def test_slow_body_rechecks_state_after_parsing(
    api_client: AsyncClient,
    async_engine: AsyncEngine,
    isolated_upload_dir: Path,
    spools: list[SpooledTemporaryFile[bytes]],
    change: str,
) -> None:
    headers = await auth_headers_for(api_client, "inspector1")
    ticket = await _create_manual_ticket(api_client, headers)
    ticket_id = int(ticket["id"])
    body = _body()
    waiting, resume = asyncio.Event(), asyncio.Event()

    async def stream() -> AsyncIterator[bytes]:
        yield body[:-10]
        waiting.set()
        await resume.wait()
        yield body[-10:]

    if change == "status":
        cancel_headers = await ticket_operation_headers(
            api_client, headers, ticket_id, "cancel"
        )
    before_files = _files(isolated_upload_dir)
    upload = asyncio.create_task(
        api_client.post(
            f"/api/v1/tickets/{ticket_id}/evidences",
            content=stream(),
            headers={
                **headers,
                "Content-Type": f"multipart/form-data; boundary={_BOUNDARY}",
            },
        )
    )
    try:
        await asyncio.wait_for(waiting.wait(), timeout=5)
        if change == "status":
            changed = await asyncio.wait_for(
                api_client.post(
                    f"/api/v1/tickets/{ticket_id}/cancel",
                    json={"cancel_reason": "现场核实误报撤销"},
                    headers=cancel_headers,
                ),
                timeout=10,
            )
            assert changed.status_code == 200, changed.text
            assert changed.json()["status"] == "CANCELLED"
        else:
            changed = await asyncio.wait_for(
                api_client.post("/api/v1/auth/logout", headers=headers), timeout=10
            )
            assert changed.status_code == 200, changed.text
        after_change = await _business_snapshot(async_engine)
        resume.set()
        response = await asyncio.wait_for(upload, timeout=10)
    finally:
        resume.set()
        if not upload.done():
            upload.cancel()
        await asyncio.gather(upload, return_exceptions=True)
    assert response.status_code == (403 if change == "status" else 401), response.text
    assert await _business_snapshot(async_engine) == after_change
    assert _files(isolated_upload_dir) == before_files
    assert spools and all(spool.closed for spool in spools)


@pytest.mark.parametrize("declared_length", [None, "1"])
async def test_actual_body_limit_without_reliable_length(
    api_client: AsyncClient,
    async_engine: AsyncEngine,
    isolated_upload_dir: Path,
    spools: list[SpooledTemporaryFile[bytes]],
    declared_length: str | None,
) -> None:
    headers = await auth_headers_for(api_client, "inspector1")
    ticket = await _create_manual_ticket(api_client, headers)
    ticket_id = int(ticket["id"])
    before = await _business_snapshot(async_engine)
    before_files = _files(isolated_upload_dir)
    limit = get_settings().max_upload_size_bytes * MAX_FILES_PER_REQUEST + 1024 * 1024
    body = _body()

    async def stream() -> AsyncIterator[bytes]:
        yield body
        remaining = limit + 1 - len(body)
        block = b"x" * 65536
        while remaining:
            chunk = block[: min(remaining, len(block))]
            yield chunk
            remaining -= len(chunk)

    request_headers = {
        **headers,
        "Content-Type": f"multipart/form-data; boundary={_BOUNDARY}",
    }
    if declared_length is not None:
        request_headers["Content-Length"] = declared_length
    response = await api_client.post(
        f"/api/v1/tickets/{ticket_id}/evidences",
        content=stream(),
        headers=request_headers,
    )
    assert response.status_code == 413, response.text
    assert await _business_snapshot(async_engine) == before
    assert _files(isolated_upload_dir) == before_files
    assert spools and all(spool.closed for spool in spools)


@pytest.mark.parametrize("endpoint", ["ai", "manual"])
@pytest.mark.parametrize("declared_length", [None, "1"])
@pytest.mark.parametrize("over", [False, True])
async def test_other_multipart_endpoints_enforce_actual_body_size(
    api_client: AsyncClient,
    async_engine: AsyncEngine,
    isolated_upload_dir: Path,
    spools: list[SpooledTemporaryFile[bytes]],
    endpoint: str,
    declared_length: str | None,
    over: bool,
) -> None:
    headers = await auth_headers_for(api_client, "inspector1")
    points = (await api_client.get("/api/v1/lighting-points", headers=headers)).json()[
        "items"
    ]
    point_id = next(p["id"] for p in points if p["point_code"] == "SL-ZZ-JS-0001")
    fields = {"lighting_point_id": str(point_id)}
    if endpoint == "manual":
        fields.update({"fault_type": "LAMP_OUT", "title": "streamed manual report"})
    prefix = b"".join(
        (
            f"--{_BOUNDARY}\r\n"
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'
        ).encode()
        for name, value in fields.items()
    )
    prefix += (
        f'--{_BOUNDARY}\r\nContent-Disposition: form-data; name="files"; '
        'filename="evidence.png"\r\nContent-Type: image/png\r\n\r\n'
    ).encode() + make_static_image("PNG")
    suffix = f"\r\n--{_BOUNDARY}--\r\n".encode()
    limit = get_settings().max_upload_size_bytes * MAX_FILES_PER_REQUEST + 1024 * 1024
    padding = limit + 1 - len(prefix) - len(suffix) if over else 0

    async def stream() -> AsyncIterator[bytes]:
        midpoint = len(prefix) // 2
        yield prefix[:midpoint]
        yield prefix[midpoint:]
        remaining = padding
        block = b"x" * 65536
        while remaining:
            chunk = block[: min(remaining, len(block))]
            yield chunk
            remaining -= len(chunk)
        yield suffix

    before = await _business_snapshot(async_engine)
    before_files = _files(isolated_upload_dir)
    request_headers = {
        **headers,
        "Content-Type": f"multipart/form-data; boundary={_BOUNDARY}",
        "Idempotency-Key": new_idem_key("stream-body"),
    }
    if declared_length is not None:
        request_headers["Content-Length"] = declared_length
    path = "/api/v1/tickets/ai-candidates" if endpoint == "ai" else "/api/v1/tickets"
    response = await api_client.post(path, content=stream(), headers=request_headers)
    if over:
        assert response.status_code == 413, response.text
        assert await _business_snapshot(async_engine) == before
        assert _files(isolated_upload_dir) == before_files
    else:
        assert response.status_code in ({200, 201} if endpoint == "ai" else {201}), (
            response.text
        )
        result = response.json()
        if endpoint == "ai":
            assert result["evidences"]
        else:
            assert result["id"]
        after = await _business_snapshot(async_engine)
        assert len(after["fault_evidences"]) == len(before["fault_evidences"]) + 1
        if endpoint == "manual":
            assert len(after["fault_tickets"]) == len(before["fault_tickets"]) + 1
        assert _files(isolated_upload_dir) - before_files
    assert spools and all(spool.closed for spool in spools)
