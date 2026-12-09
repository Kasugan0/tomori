"""Manual ticket creation rechecks the actor after parsing a streamed body."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from integration.conftest import (
    auth_headers_for,
    login_user,
    make_static_image,
    new_idem_key,
)
from integration.test_task147_region_race import _points
from tomori.api.v1 import tickets
from tomori.models.audit_log import AuditLog
from tomori.models.fault_evidence import FaultEvidence
from tomori.models.fault_ticket import FaultTicket
from tomori.models.lighting_point import LightingPoint
from tomori.services.authorization import guard_actor_write

_BOUNDARY = "manual-guard-boundary"


def _body(point_id: int) -> bytes:
    fields = {
        "lighting_point_id": str(point_id),
        "fault_type": "LAMP_OUT",
        "title": "Manual guard",
    }
    parts = [
        (
            f"--{_BOUNDARY}\r\n"
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'
        ).encode()
        for name, value in fields.items()
    ]
    parts.append(
        (
            f'--{_BOUNDARY}\r\nContent-Disposition: form-data; name="files"; '
            'filename="inspection.png"\r\nContent-Type: image/png\r\n\r\n'
        ).encode()
        + make_static_image("PNG")
        + f"\r\n--{_BOUNDARY}--\r\n".encode()
    )
    return b"".join(parts)


async def _results(engine: AsyncEngine) -> tuple[set[int], set[int], set[int]]:
    async with AsyncSession(engine) as session:
        ticket_ids = set(await session.scalars(select(FaultTicket.id)))
        evidence_ids = set(await session.scalars(select(FaultEvidence.id)))
        audit_ids = set(
            await session.scalars(
                select(AuditLog.id).where(AuditLog.action == "TICKET_CREATED")
            )
        )
    return ticket_ids, evidence_ids, audit_ids


def _files(directory: Path) -> set[Path]:
    return {path for path in directory.rglob("*") if path.is_file()}


@pytest.mark.parametrize("change", ["disabled", "logout", "none"])
async def test_manual_stream_rechecks_actor_before_point_lock(
    change: str,
    api_client: AsyncClient,
    async_engine: AsyncEngine,
    isolated_upload_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    admin = await auth_headers_for(api_client, "admin")
    login = await login_user(api_client, "inspector1")
    headers = {"Authorization": f"Bearer {login['access_token']}"}
    point, _ = await _points(api_client, admin)
    body = _body(int(point["id"]))
    waiting, resume = asyncio.Event(), asyncio.Event()
    events: list[str] = []
    original_guard = guard_actor_write
    original_scalar = AsyncSession.scalar

    async def guard(*args: Any, **kwargs: Any) -> Any:
        events.append("actor")
        return await original_guard(*args, **kwargs)

    async def scalar(
        session: AsyncSession, statement: Any, *args: Any, **kwargs: Any
    ) -> Any:
        if getattr(statement, "_for_update_arg", None) is not None:
            columns = [
                column["name"]
                for column in getattr(statement, "column_descriptions", ())
                if column.get("entity") is LightingPoint
            ]
            if columns:
                events.append(f"point:{','.join(columns)}")
        return await original_scalar(session, statement, *args, **kwargs)

    async def stream() -> AsyncIterator[bytes]:
        yield body[:-10]
        waiting.set()
        await resume.wait()
        yield body[-10:]
        events.append("body")

    monkeypatch.setattr(tickets, "guard_actor_write", guard)
    monkeypatch.setattr(AsyncSession, "scalar", scalar)
    before = await _results(async_engine)
    before_files = _files(isolated_upload_dir)
    task = asyncio.create_task(
        api_client.post(
            "/api/v1/tickets",
            content=stream(),
            headers={
                **headers,
                "Content-Type": f"multipart/form-data; boundary={_BOUNDARY}",
                "Idempotency-Key": new_idem_key("manual-guard"),
            },
        )
    )
    try:
        await asyncio.wait_for(waiting.wait(), 15)
        assert events == []
        if change == "disabled":
            changed = await api_client.patch(
                f"/api/v1/accounts/{login['account']['id']}",
                headers=admin,
                json={"status": "DISABLED"},
            )
            assert changed.status_code == 200, changed.text
        elif change == "logout":
            changed = await api_client.post("/api/v1/auth/logout", headers=headers)
            assert changed.status_code == 200, changed.text
        resume.set()
        response = await asyncio.wait_for(task, 15)
    finally:
        resume.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    if change == "none":
        assert response.status_code == 201, response.text
        assert events == ["body", "actor", "point:region_id", "point:LightingPoint"]
        after = await _results(async_engine)
        assert all(len(new - old) == 1 for old, new in zip(before, after, strict=True))
        assert _files(isolated_upload_dir) - before_files
    else:
        assert response.status_code == 401, response.text
        assert response.json()["error"]["code"] == "TOKEN_INVALID"
        assert events == ["body", "actor"]
        assert await _results(async_engine) == before
        assert _files(isolated_upload_dir) == before_files
