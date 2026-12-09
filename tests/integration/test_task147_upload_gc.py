"""PostgreSQL transaction-lock regressions for orphan upload cleanup."""

from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from httpx import AsyncClient
from PIL import Image
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from integration.conftest import auth_headers_for, make_static_image
from integration.test_api_state_machine import _create_manual_ticket
from tomori.models.account import Account
from tomori.models.fault_evidence import FaultEvidence
from tomori.services.media_io.images import validate_and_normalize_image
from tomori.services.media_journal import FileJournal
from tomori.services.tickets.evidence import _lock_upload_files
from tomori.workers.sla_scanner import cleanup_orphan_uploads_once

NOW = datetime(2025, 1, 2, tzinfo=UTC)


def _file(root: Path, name: str, *, old: bool = True) -> Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"image")
    mtime = (NOW - timedelta(days=2) if old else NOW).timestamp()
    os.utime(path, (mtime, mtime))
    return path


@pytest.mark.parametrize("end_transaction", ["commit", "rollback"])
async def test_shared_upload_lock_skips_gc_until_transaction_ends(
    async_engine: AsyncEngine, tmp_path: Path, end_transaction: str
) -> None:
    orphan = _file(tmp_path, f"2024/12/{uuid4()}.jpg")
    unmanaged = _file(tmp_path, "2024/12/keep-me.jpg")
    recent = _file(tmp_path, f"2024/12/{uuid4()}.png", old=False)
    temporary = _file(tmp_path, f"demo/.demo-tmp-{uuid4().hex}.tmp")
    recent_temporary = _file(tmp_path, f"demo/.demo-tmp-{uuid4().hex}.tmp", old=False)
    unmanaged_temporary = _file(tmp_path, "demo/.demo-tmp-1234abcd.tmp")

    async with AsyncSession(async_engine) as upload, AsyncSession(async_engine) as gc:
        await asyncio.wait_for(_lock_upload_files(upload), timeout=5)
        deleted = await asyncio.wait_for(
            cleanup_orphan_uploads_once(gc, upload_dir=tmp_path, now=NOW), timeout=5
        )
        assert deleted == 0
        assert orphan.exists() and unmanaged.exists() and recent.exists()
        assert (
            temporary.exists()
            and recent_temporary.exists()
            and unmanaged_temporary.exists()
        )
        assert not await gc.scalar(
            text(
                "SELECT "
                "pg_try_advisory_xact_lock(hashtextextended('tomori:upload-files', "
                "0))"
            )
        )
        await gc.rollback()
        await getattr(upload, end_transaction)()

        assert (
            await asyncio.wait_for(
                cleanup_orphan_uploads_once(gc, upload_dir=tmp_path, now=NOW), timeout=5
            )
            == 2
        )
        assert not orphan.exists()
        assert not temporary.exists()
        assert unmanaged.exists() and recent.exists()
        assert recent_temporary.exists() and unmanaged_temporary.exists()
        await gc.commit()


@pytest.mark.parametrize("end_transaction", ["commit", "rollback"])
async def test_gc_exclusive_lock_lasts_until_transaction_ends(
    async_engine: AsyncEngine, tmp_path: Path, end_transaction: str
) -> None:
    first = _file(tmp_path, f"2024/12/{uuid4()}.jpg")
    async with AsyncSession(async_engine) as gc1, AsyncSession(async_engine) as gc2:
        assert await cleanup_orphan_uploads_once(gc1, upload_dir=tmp_path, now=NOW) == 1
        assert not first.exists()
        second = _file(tmp_path, f"vision/{uuid4()}_annotated.jpg")
        assert (
            await asyncio.wait_for(
                cleanup_orphan_uploads_once(gc2, upload_dir=tmp_path, now=NOW),
                timeout=5,
            )
            == 0
        )
        assert second.exists()
        await gc2.rollback()
        await getattr(gc1, end_transaction)()

        assert await cleanup_orphan_uploads_once(gc2, upload_dir=tmp_path, now=NOW) == 1
        assert not second.exists()
        await gc2.commit()


async def test_gc_failure_rollback_releases_exclusive_lock(
    async_engine: AsyncEngine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    orphan = _file(tmp_path, f"2024/12/{uuid4()}.jpg")
    async with AsyncSession(async_engine) as failed, AsyncSession(async_engine) as gc:

        async def fail_query(*args: object, **kwargs: object) -> None:
            raise RuntimeError("injected evidence query failure")

        monkeypatch.setattr(failed, "execute", fail_query)
        with pytest.raises(RuntimeError, match="injected evidence query failure"):
            await cleanup_orphan_uploads_once(failed, upload_dir=tmp_path, now=NOW)
        assert (
            await asyncio.wait_for(
                cleanup_orphan_uploads_once(gc, upload_dir=tmp_path, now=NOW), timeout=5
            )
            == 0
        )
        assert orphan.exists()
        await gc.rollback()
        await failed.rollback()

        assert await cleanup_orphan_uploads_once(gc, upload_dir=tmp_path, now=NOW) == 1
        assert not orphan.exists()
        await gc.commit()


async def test_committed_evidence_preserves_original_and_annotated_images(
    async_engine: AsyncEngine, tmp_path: Path
) -> None:
    analysis_id = uuid4()
    original_name = f"2024/12/{uuid4()}.jpg"
    annotated_name = f"vision/{analysis_id}_annotated.jpg"
    url_name = f"vision/{uuid4()}_annotated.jpg"
    original = _file(tmp_path, original_name)
    annotated = _file(tmp_path, annotated_name)
    url_annotated = _file(tmp_path, url_name)
    orphan = _file(tmp_path, f"2024/12/{uuid4()}.jpg")
    account_id = None
    evidence_id = None
    try:
        async with AsyncSession(async_engine, expire_on_commit=False) as writer:
            await _lock_upload_files(writer)
            account = Account(
                username=f"gc-{uuid4().hex}",
                password_hash="unused",
                full_name="GC test",
            )
            writer.add(account)
            await writer.flush()
            account_id = account.id
            evidence = FaultEvidence(
                analysis_id=analysis_id,
                evidence_type="INSPECTION_PHOTO",
                media_mime="image/jpeg",
                storage_path=f"./{tmp_path.name}//./"
                + original_name.replace("/", "\\"),
                file_size_bytes=5,
                sha256="a" * 64,
                image_width=1,
                image_height=1,
                uploaded_by_account_id=account_id,
                ai_result_json={
                    "annotated_image_url": str(tmp_path / url_name),
                    "requires_inspector_confirmation": True,
                    "replaces_electrical_safety_check": False,
                },
            )
            writer.add(evidence)
            await writer.flush()
            evidence_id = evidence.id
            async with AsyncSession(async_engine) as gc:
                assert (
                    await asyncio.wait_for(
                        cleanup_orphan_uploads_once(gc, upload_dir=tmp_path, now=NOW),
                        timeout=5,
                    )
                    == 0
                )
                assert orphan.exists()
                assert (
                    original.exists() and annotated.exists() and url_annotated.exists()
                )
                await gc.rollback()
            await writer.commit()

        async with AsyncSession(async_engine) as gc:
            assert (
                await cleanup_orphan_uploads_once(gc, upload_dir=tmp_path, now=NOW) == 1
            )
            assert not orphan.exists()
            assert original.exists() and annotated.exists() and url_annotated.exists()
            await gc.commit()
    finally:
        async with AsyncSession(async_engine) as cleanup:
            if evidence_id is not None:
                await cleanup.execute(
                    delete(FaultEvidence).where(FaultEvidence.id == evidence_id)
                )
            if account_id is not None:
                await cleanup.execute(delete(Account).where(Account.id == account_id))
            await cleanup.commit()


async def test_api_upload_holds_gc_lock_until_commit(
    api_client: AsyncClient,
    async_engine: AsyncEngine,
    isolated_upload_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inspector = await auth_headers_for(api_client, "inspector1")
    ticket = await _create_manual_ticket(api_client, inspector)
    ticket_id = int(ticket["id"])
    image_size = (160, 120)
    image = make_static_image("JPEG", size=image_size)
    expected_bytes = validate_and_normalize_image(
        image, filename="image.jpg", content_type="image/jpeg"
    ).content
    assert expected_bytes != image
    orphan = _file(isolated_upload_dir, f"2024/12/{uuid4()}.jpg")
    gc_now = datetime.now(UTC) + timedelta(days=2)
    reached_commit = asyncio.Event()
    release_commit = asyncio.Event()
    upload_info: dict[str, object] = {}
    original_commit = FileJournal.commit

    async def pause_before_commit(journal: FileJournal, session: AsyncSession) -> None:
        evidence = await session.scalar(
            select(FaultEvidence).where(FaultEvidence.ticket_id == ticket_id)
        )
        assert evidence is not None
        upload_info.update(
            pid=await session.scalar(text("SELECT pg_backend_pid()")),
            evidence_id=evidence.id,
            storage_path=evidence.storage_path,
        )
        reached_commit.set()
        await release_commit.wait()
        await original_commit(journal, session)

    monkeypatch.setattr(FileJournal, "commit", pause_before_commit)
    upload = asyncio.create_task(
        api_client.post(
            f"/api/v1/tickets/{ticket_id}/evidences",
            data={"evidence_type": "INSPECTION_PHOTO"},
            files={"files": ("image.jpg", image, "image/jpeg")},
            headers=inspector,
        )
    )
    waiter: asyncio.Task[None] | None = None
    try:
        await asyncio.wait_for(reached_commit.wait(), timeout=10)
        holder_pid = upload_info["pid"]
        evidence_id = upload_info["evidence_id"]
        uploaded = isolated_upload_dir / str(upload_info["storage_path"])
        assert uploaded.read_bytes() == expected_bytes
        async with AsyncSession(async_engine) as observer:
            lock_name = "tomori:upload-files"
            lock_key = await observer.scalar(
                text("SELECT hashtextextended(:lock_name, 0)"), {"lock_name": lock_name}
            )
            assert isinstance(lock_key, int)
            # PostgreSQL splits its bigint advisory key into two unsigned 32-bit fields.
            lock_identity = {
                "classid": (lock_key >> 32) & 0xFFFFFFFF,
                "objid": lock_key & 0xFFFFFFFF,
            }
            assert (
                await observer.scalar(
                    text(
                        """
                        SELECT count(*) FROM pg_locks
                        WHERE pid = :holder AND locktype = 'advisory'
                          AND database = (
                              SELECT oid FROM """
                        """pg_database WHERE datname = current_database()
                          )
                          AND relation IS NULL AND objsubid = 1
                          AND classid::bigint = :classid AND objid::bigint = :objid
                          AND mode = 'ShareLock' AND granted
                        """
                    ),
                    {"holder": holder_pid, **lock_identity},
                )
                == 1
            )
            assert await observer.get(FaultEvidence, evidence_id) is None
            probe_ready = asyncio.Event()
            probe_info: dict[str, object] = {}

            async def acquire_exclusive_lock() -> None:
                async with AsyncSession(async_engine) as probe:
                    probe_info["pid"] = await probe.scalar(
                        text("SELECT pg_backend_pid()")
                    )
                    probe_ready.set()
                    await probe.execute(
                        text("SELECT pg_advisory_xact_lock(CAST(:lock_key AS bigint))"),
                        {"lock_key": lock_key},
                    )
                    await probe.rollback()

            waiter = asyncio.create_task(acquire_exclusive_lock())
            await asyncio.wait_for(probe_ready.wait(), timeout=10)
            probe_pid = probe_info["pid"]

            blocked = text(
                """
                SELECT EXISTS (
                    SELECT 1 FROM pg_locks AS waiting
                    JOIN pg_locks AS holding USING (locktype, """
                """database, classid, objid, objsubid)
                    WHERE waiting.pid = :waiter AND holding.pid = :holder
                      AND waiting.locktype = 'advisory'
                      AND waiting.database = (
                          SELECT oid FROM pg_database WHERE datname = current_database()
                      )
                      AND waiting.relation IS NULL AND holding.relation IS NULL
                      AND waiting.objsubid = 1
                      AND waiting.classid::bigint = :classid """
                """AND waiting.objid::bigint = :objid
                      AND waiting.mode = 'ExclusiveLock' AND NOT waiting.granted
                      AND holding.mode = 'ShareLock' AND holding.granted
                      AND :holder = ANY(pg_blocking_pids(:waiter))
                )
                """
            )

            async def wait_for_probe() -> None:
                while True:
                    await observer.execute(text("SELECT pg_stat_clear_snapshot()"))
                    if await observer.scalar(
                        blocked,
                        {"holder": holder_pid, "waiter": probe_pid, **lock_identity},
                    ):
                        return
                    if waiter is not None and waiter.done():
                        raise AssertionError(
                            "exclusive lock probe finished without waiting"
                        )
                    await asyncio.sleep(0.02)

            await asyncio.wait_for(wait_for_probe(), timeout=10)
            async with AsyncSession(async_engine) as gc:
                assert (
                    await asyncio.wait_for(
                        cleanup_orphan_uploads_once(
                            gc, upload_dir=isolated_upload_dir, now=gc_now
                        ),
                        timeout=5,
                    )
                    == 0
                )
                assert uploaded.exists() and orphan.exists()
                await gc.rollback()
            release_commit.set()
            response = await asyncio.wait_for(upload, timeout=10)
            assert response.status_code == 201, response.text
            await asyncio.wait_for(waiter, timeout=10)

        async with AsyncSession(async_engine) as observer:
            evidence = await observer.get(FaultEvidence, evidence_id)
            assert evidence is not None
            assert evidence.ticket_id == ticket_id
            assert evidence.storage_path == upload_info["storage_path"]
        async with AsyncSession(async_engine) as gc:
            await asyncio.wait_for(
                cleanup_orphan_uploads_once(
                    gc, upload_dir=isolated_upload_dir, now=gc_now
                ),
                timeout=5,
            )
            await gc.commit()
        assert uploaded.read_bytes() == expected_bytes
        with Image.open(uploaded) as saved_image:
            saved_image.load()
            assert saved_image.format == "JPEG"
            assert saved_image.size == image_size
        assert not orphan.exists()
    finally:
        release_commit.set()
        if not upload.done():
            upload.cancel()
        await asyncio.gather(upload, return_exceptions=True)
        if waiter is not None and not waiter.done():
            waiter.cancel()
        if waiter is not None:
            await asyncio.gather(waiter, return_exceptions=True)
