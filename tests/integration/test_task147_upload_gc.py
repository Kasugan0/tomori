"""PostgreSQL transaction-lock regressions for orphan upload cleanup."""

from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from tomori.models.account import Account
from tomori.models.fault_evidence import FaultEvidence
from tomori.services.ticket_service import _lock_upload_files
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

    async with AsyncSession(async_engine) as upload, AsyncSession(async_engine) as gc:
        await _lock_upload_files(upload)
        deleted = await asyncio.wait_for(
            cleanup_orphan_uploads_once(gc, upload_dir=tmp_path, now=NOW), timeout=5
        )
        assert deleted == 0
        assert orphan.exists() and unmanaged.exists() and recent.exists()
        await gc.rollback()
        await getattr(upload, end_transaction)()

        assert await cleanup_orphan_uploads_once(gc, upload_dir=tmp_path, now=NOW) == 1
        assert not orphan.exists()
        assert unmanaged.exists() and recent.exists()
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
                storage_path=original_name,
                file_size_bytes=5,
                sha256="a" * 64,
                image_width=1,
                image_height=1,
                uploaded_by_account_id=account_id,
                ai_result_json={
                    "annotated_image_url": url_name,
                    "requires_inspector_confirmation": True,
                    "replaces_electrical_safety_check": False,
                },
            )
            writer.add(evidence)
            await writer.flush()
            evidence_id = evidence.id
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
