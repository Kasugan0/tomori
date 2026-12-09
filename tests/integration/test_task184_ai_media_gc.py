"""Exercise scope revocation and upload GC against real AI media transactions."""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from integration.conftest import (
    auth_headers_for,
    make_night_normal_lit_png,
    make_occluded_fault_png,
    new_idem_key,
)
from integration.test_residual_backend_role_contract import _scope
from integration.test_task147_region_race import _points
from tomori.api.v1 import auth
from tomori.models.audit_log import AuditLog
from tomori.models.fault_evidence import FaultEvidence
from tomori.models.fault_ticket import FaultTicket
from tomori.services.media_io.images import validate_and_normalize_image
from tomori.services.media_journal import FileJournal
from tomori.services.scope_locks import (
    LockMode,
    ScopeKey,
    ScopeLocks,
    acquire_scope_locks,
)
from tomori.services.tickets import service as ticket_service
from tomori.services.tickets.ai import _run_vision_on_file
from tomori.services.tickets.evidence import _lock_upload_files
from tomori.workers.sla_scanner import cleanup_orphan_uploads_once

AI_URL = "/api/v1/tickets/ai-candidates"
UPLOAD_LOCK = text(
    "SELECT pg_advisory_xact_lock(hashtextextended('tomori:upload-files', 0))"
)


@dataclass(frozen=True)
class _Media:
    original: Path
    original_bytes: bytes
    annotated: Path
    annotated_bytes: bytes
    analysis_id: str

    async def assert_preserved(self) -> None:
        assert await asyncio.to_thread(self.original.read_bytes) == self.original_bytes
        assert (
            await asyncio.to_thread(self.annotated.read_bytes) == self.annotated_bytes
        )


async def _pid(session: AsyncSession) -> int:
    pid = await session.scalar(text("SELECT pg_backend_pid()"))
    assert isinstance(pid, int)
    return pid


async def _wait_for_blocker(
    observer: AsyncSession, *, holder: int, waiter: int
) -> None:
    assert holder != waiter
    blocked = text(
        "SELECT EXISTS (SELECT 1 FROM pg_locks AS waiting JOIN pg_locks AS holding "
        "USING (locktype, database, classid, objid, objsubid) "
        "WHERE waiting.pid = :waiter AND holding.pid = :holder "
        "AND waiting.locktype = 'advisory' AND waiting.mode = 'ExclusiveLock' "
        "AND holding.mode = 'ShareLock' AND NOT waiting.granted AND holding.granted "
        "AND :holder = ANY(pg_blocking_pids(:waiter)))"
    )
    async with asyncio.timeout(10):
        while not await observer.scalar(blocked, {"holder": holder, "waiter": waiter}):  # noqa: ASYNC110
            await asyncio.sleep(0.02)


@pytest.mark.parametrize(
    "fault", [True, False], ids=["positive-point", "zero-region-only"]
)
@pytest.mark.parametrize(
    "ai_first", [True, False], ids=["ai-commits-first", "revoke-first"]
)
async def test_ai_media_gc_during_scope_revocation(
    api_client: AsyncClient,
    async_engine: AsyncEngine,
    isolated_upload_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    fault: bool,
    ai_first: bool,
) -> None:
    admin = await auth_headers_for(api_client, "admin")
    inspector = await auth_headers_for(api_client, "inspector1")
    point, _ = await _points(api_client, admin)
    scope_id = await _scope(async_engine, "inspector1", "INSPECT")
    revoke_url = f"/api/v1/scope-authorizations/{scope_id}"
    target = (
        {"lighting_point_id": str(point["id"])}
        if fault
        else {"region_id": str(point["region_id"])}
    )
    image = make_occluded_fault_png() if fault else make_night_normal_lit_png()
    expected_original = validate_and_normalize_image(
        image, filename="inspection.png", content_type="image/png"
    ).content
    orphan = isolated_upload_dir / "vision" / f"{uuid4()}_annotated.jpg"
    orphan.parent.mkdir(exist_ok=True)
    orphan_bytes = b"unreferenced managed upload"
    orphan.write_bytes(orphan_bytes)
    gc_now = datetime.now(UTC) + timedelta(days=2)
    request_id = uuid4()
    idem_key = new_idem_key("ai-media-gc")

    loop = asyncio.get_running_loop()
    ai_pid: asyncio.Future[int] = loop.create_future()
    gc_pid: asyncio.Future[int] = loop.create_future()
    revoke_pid: asyncio.Future[int] = loop.create_future()
    inferred_media: asyncio.Future[_Media] = loop.create_future()
    at_commit = asyncio.Event()
    release_ai = asyncio.Event()
    lock_upload = _lock_upload_files
    run_vision = _run_vision_on_file
    commit = FileJournal.commit

    async def capture_upload_pid(session: AsyncSession) -> None:
        ai_pid.set_result(await _pid(session))
        await lock_upload(session)

    async def capture_inference(
        full_path: Path,
        *,
        upload_dir: Path,
        original_image_url: str,
        scene_lighting_hint: str,
        journal: FileJournal,
    ) -> tuple[dict[str, Any], str, bool, Path | None]:
        result = await run_vision(
            full_path,
            upload_dir=upload_dir,
            original_image_url=original_image_url,
            scene_lighting_hint=scene_lighting_hint,
            journal=journal,
        )
        payload, analysis_id, is_baseline, annotated = result
        assert is_baseline
        candidates = payload["candidates"]
        assert candidates
        fault_count = sum(
            candidate["is_fault_candidate"] is True for candidate in candidates
        )
        if fault:
            assert fault_count > 0
        else:
            assert fault_count == 0
            assert any(
                candidate["visual_signal_state"] == "NORMAL_LIT"
                for candidate in candidates
            )
        assert annotated is not None
        assert full_path != annotated
        assert annotated == upload_dir / "vision" / f"{analysis_id}_annotated.jpg"
        original_bytes = await asyncio.to_thread(full_path.read_bytes)
        annotated_bytes = await asyncio.to_thread(annotated.read_bytes)
        assert original_bytes == expected_original
        assert annotated_bytes.startswith(b"\xff\xd8\xff") and annotated_bytes.endswith(
            b"\xff\xd9"
        )
        assert original_bytes != annotated_bytes
        inferred_media.set_result(
            _Media(full_path, original_bytes, annotated, annotated_bytes, analysis_id)
        )
        if not ai_first:
            await release_ai.wait()
        return result

    async def pause_commit(journal: FileJournal, session: AsyncSession) -> None:
        at_commit.set()
        await release_ai.wait()
        await commit(journal, session)

    async def capture_revoke_pid(
        session: AsyncSession, requests: Iterable[tuple[ScopeKey, LockMode]]
    ) -> ScopeLocks:
        batch = tuple(requests)
        assert len(batch) == 1
        key, mode = batch[0]
        assert key[1:] == (int(point["region_id"]), "INSPECT") and mode == "exclusive"
        revoke_pid.set_result(await _pid(session))
        return await acquire_scope_locks(session, batch)

    async def probe_gc_lock() -> None:
        async with AsyncSession(async_engine) as probe, probe.begin():
            gc_pid.set_result(await _pid(probe))
            await probe.execute(UPLOAD_LOCK)

    monkeypatch.setattr(ticket_service, "_lock_upload_files", capture_upload_pid)
    monkeypatch.setattr(ticket_service, "_run_vision_on_file", capture_inference)
    monkeypatch.setattr(auth, "acquire_scope_locks", capture_revoke_pid)
    if ai_first:
        monkeypatch.setattr(FileJournal, "commit", pause_commit)

    async with asyncio.timeout(45), asyncio.TaskGroup() as tasks:
        upload = tasks.create_task(
            api_client.post(
                AI_URL,
                headers={
                    **inspector,
                    "Idempotency-Key": idem_key,
                    "X-Request-ID": str(request_id),
                },
                data={**target, "scene_lighting_hint": "night"},
                files={"files": ("inspection.png", image, "image/png")},
            )
        )
        async with asyncio.timeout(15):
            media = await inferred_media
            if ai_first:
                await at_commit.wait()
        gc_waiter = tasks.create_task(probe_gc_lock())
        async with AsyncSession(async_engine) as observer:
            holder = ai_pid.result()
            await _wait_for_blocker(observer, holder=holder, waiter=await gc_pid)
            assert (await observer.scalars(select(FaultEvidence))).all() == []
            assert (await observer.scalars(select(FaultTicket))).all() == []
            assert (
                await cleanup_orphan_uploads_once(
                    observer, upload_dir=isolated_upload_dir, now=gc_now
                )
                == 0
            )
        await media.assert_preserved()
        assert await asyncio.to_thread(orphan.read_bytes) == orphan_bytes

        revoke = tasks.create_task(api_client.delete(revoke_url, headers=admin))
        if ai_first:
            async with AsyncSession(async_engine) as observer:
                waiter = await revoke_pid
                assert waiter != gc_pid.result()
                await _wait_for_blocker(observer, holder=holder, waiter=waiter)
        else:
            revoked = await revoke
            assert revoked.status_code == 200, revoked.text
            assert revoked.json()["is_active"] is False

        release_ai.set()
        response = await upload
        revoked = await revoke
        assert revoked.status_code == 200, revoked.text
        assert revoked.json()["is_active"] is False
        await gc_waiter

        async with AsyncSession(async_engine) as observer:
            evidences = (await observer.scalars(select(FaultEvidence))).all()
            tickets = (await observer.scalars(select(FaultTicket))).all()
            audits = (
                await observer.scalars(
                    select(AuditLog).where(AuditLog.request_id == request_id)
                )
            ).all()
        if ai_first:
            assert response.status_code == (201 if fault else 200), response.text
            body = response.json()
            (evidence,) = evidences
            assert len(body["evidences"]) == 1
            assert body["evidences"][0]["id"] == evidence.id
            assert (
                evidence.storage_path
                == media.original.relative_to(isolated_upload_dir).as_posix()
            )
            assert str(evidence.analysis_id) == media.analysis_id
            assert evidence.sha256 == hashlib.sha256(media.original_bytes).hexdigest()
            if fault:
                (ticket,) = tickets
                assert ticket.id == evidence.ticket_id == body["ticket"]["id"]
                assert ticket.status == "AI_CANDIDATE_PENDING"
            else:
                assert not tickets
                assert evidence.ticket_id is None and body["ticket"] is None
            (success,) = [
                audit for audit in audits if audit.action == "AI_CANDIDATE_GENERATED"
            ]
            assert success.idempotency_key == idem_key
            assert success.response_status == response.status_code
            assert not any(
                audit.action == "FORBIDDEN_ACCESS_DENIED" for audit in audits
            )
        else:
            assert response.status_code == 403, response.text
            assert response.json()["error"]["code"] == "FORBIDDEN_REGION_SCOPE"
            assert not evidences and not tickets
            (denied,) = audits
            assert denied.action == "FORBIDDEN_ACCESS_DENIED"
            assert denied.response_status == 403
            assert denied.error_code == "FORBIDDEN_REGION_SCOPE"
            remaining = await asyncio.to_thread(
                lambda: {
                    path for path in isolated_upload_dir.rglob("*") if path.is_file()
                }
            )
            assert remaining == {orphan}

        async with AsyncSession(async_engine) as gc, gc.begin():
            assert (
                await cleanup_orphan_uploads_once(
                    gc, upload_dir=isolated_upload_dir, now=gc_now
                )
                == 1
            )
        assert not await asyncio.to_thread(orphan.exists)
        if ai_first:
            await media.assert_preserved()
