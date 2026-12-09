"""A failed unlink during manual ticket rollback preserves the business error."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import cast

import pytest
from fastapi import FastAPI, Request, Response
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from integration.conftest import auth_headers_for, make_static_image, new_idem_key
from integration.test_api_tickets import _upload_files
from integration.test_task147_region_race import _points
from tomori.api.errors import VALIDATION_ERROR, AppError, register_exception_handlers
from tomori.api.v1 import tickets
from tomori.models.audit_log import AuditLog
from tomori.models.fault_evidence import FaultEvidence
from tomori.models.fault_ticket import FaultTicket
from tomori.services.media_io.images import validate_and_normalize_image


@pytest.fixture(autouse=True)
def handled_app_errors(
    monkeypatch: pytest.MonkeyPatch, migrated_test_db: str, isolated_upload_dir: Path
) -> list[AppError]:
    """Observe the real handler before the ASGI lifespan builds the middleware stack."""
    from tomori import main

    handled: list[AppError] = []

    def register_with_observer(app: FastAPI) -> None:
        register_exception_handlers(app)
        original = cast(
            Callable[[Request, Exception], Awaitable[Response]],
            app.exception_handlers[AppError],
        )

        async def observe(request: Request, exc: Exception) -> Response:
            assert isinstance(exc, AppError)
            handled.append(exc)
            return await original(request, exc)

        app.add_exception_handler(AppError, observe)

    monkeypatch.setattr(main, "register_exception_handlers", register_with_observer)
    return handled


async def test_manual_ticket_keeps_business_error_when_one_upload_cannot_be_removed(
    api_client: AsyncClient,
    async_engine: AsyncEngine,
    isolated_upload_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    handled_app_errors: list[AppError],
) -> None:
    headers = await auth_headers_for(api_client, "inspector1")
    point, _ = await _points(api_client, await auth_headers_for(api_client, "admin"))
    key = new_idem_key("manual-cleanup")
    before = _upload_files(isolated_upload_dir)
    jpeg = make_static_image("JPEG")
    png = make_static_image("PNG")
    expected = {
        "image/jpeg": validate_and_normalize_image(jpeg).content,
        "image/png": validate_and_normalize_image(png).content,
    }
    owned: dict[Path, bytes] = {}
    attempted: list[Path] = []
    ticket_id: int | None = None
    evidence_ids: list[int] = []
    primary = AppError(
        VALIDATION_ERROR, "manual ticket rejected after upload", {"stage": "enrich"}
    )
    secondary = PermissionError("injected unlink failure")

    async def reject_after_upload(session: AsyncSession, ticket: FaultTicket) -> None:
        nonlocal ticket_id
        ticket_id = ticket.id
        assert (
            await session.scalar(
                select(FaultTicket.id).where(FaultTicket.id == ticket_id)
            )
            == ticket_id
        )
        rows = (
            await session.scalars(
                select(FaultEvidence).where(FaultEvidence.ticket_id == ticket_id)
            )
        ).all()
        assert len(rows) == 2
        assert {row.media_mime for row in rows} == set(expected)
        for row in rows:
            path = isolated_upload_dir / row.storage_path
            assert path.read_bytes() == expected[row.media_mime]
            owned[path] = expected[row.media_mime]
            evidence_ids.append(row.id)
        assert len(owned) == 2
        raise primary

    original_unlink = Path.unlink

    def fail_first_owned_unlink(path: Path, missing_ok: bool = False) -> None:
        if path in owned:
            attempted.append(path)
            if len(attempted) == 1:
                raise secondary
        original_unlink(path, missing_ok=missing_ok)

    monkeypatch.setattr(tickets, "_enrich_ticket_out", reject_after_upload)
    monkeypatch.setattr(Path, "unlink", fail_first_owned_unlink)
    with caplog.at_level(logging.ERROR, logger="tomori.services.media_journal"):
        response = await api_client.post(
            "/api/v1/tickets",
            headers={**headers, "Idempotency-Key": key},
            data={
                "lighting_point_id": str(point["id"]),
                "fault_type": "LAMP_OUT",
                "title": "媒体清理双错",
            },
            files=[
                ("files", ("lamp.jpg", jpeg, "image/jpeg")),
                ("files", ("lamp.png", png, "image/png")),
            ],
        )

    assert response.status_code == 422, response.text
    (handled_error,) = handled_app_errors
    assert handled_error is primary
    error = response.json()["error"]
    assert (error["code"], error["message"], error["details"]) == (
        VALIDATION_ERROR,
        primary.message,
        {"stage": "enrich"},
    )
    retained, removed = attempted
    assert set(attempted) == set(owned)
    assert retained.read_bytes() == owned[retained]
    assert not removed.exists()
    assert _upload_files(isolated_upload_dir) == before | {
        retained.relative_to(isolated_upload_dir)
    }
    assert any(
        record.name == "tomori.services.media_journal"
        and record.levelno == logging.ERROR
        and str(retained) in record.getMessage()
        and record.exc_info is not None
        and record.exc_info[1] is secondary
        for record in caplog.records
    )
    async with AsyncSession(async_engine) as observer:
        assert ticket_id is not None
        assert await observer.get(FaultTicket, ticket_id) is None
        assert not (
            await observer.scalars(
                select(FaultEvidence.id).where(FaultEvidence.id.in_(evidence_ids))
            )
        ).all()
        assert (
            await observer.scalar(
                select(AuditLog.id).where(AuditLog.idempotency_key == key)
            )
            is None
        )
