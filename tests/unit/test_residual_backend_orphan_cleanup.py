"""Offline regression tests for orphan upload cleanup failures."""

import logging
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from tomori.workers import sla_scanner


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["resolve", "lstat", "stat", "unlink"])
async def test_io_failure_is_logged_and_cleanup_continues(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    operation: str,
) -> None:
    folder = tmp_path / "demo"
    folder.mkdir()
    failed = folder / f"{'0' * 64}.jpg"
    cleaned = folder / f"{'1' * 64}.jpg"
    failed.write_bytes(b"failed")
    cleaned.write_bytes(b"cleaned")
    error = OSError(f"injected {operation} failure")
    session = MagicMock()
    session.scalar = AsyncMock(side_effect=["read committed", True])
    session.execute = AsyncMock(return_value=MagicMock(all=MagicMock(return_value=[])))
    original_resolve = Path.resolve
    original_lstat = Path.lstat
    original_stat = Path.stat
    original_unlink = Path.unlink
    resolved_failed = False

    def resolve(path: Path, strict: bool = False) -> Path:
        nonlocal resolved_failed
        if path == failed:
            if operation == "resolve":
                raise error
            resolved_failed = True
        return original_resolve(path, strict=strict)

    def lstat(path: Path) -> os.stat_result:
        if path == failed and operation == "lstat":
            raise error
        return original_lstat(path)

    def stat(path: Path, *, follow_symlinks: bool = True) -> os.stat_result:
        if path == failed and operation == "stat" and resolved_failed:
            raise error
        return original_stat(path, follow_symlinks=follow_symlinks)

    def unlink(path: Path, missing_ok: bool = False) -> None:
        if path == failed and operation == "unlink":
            raise error
        original_unlink(path, missing_ok=missing_ok)

    with (
        monkeypatch.context() as patch,
        caplog.at_level(logging.WARNING, logger=sla_scanner.__name__),
    ):
        patch.setattr(Path, "resolve", resolve)
        patch.setattr(Path, "lstat", lstat)
        patch.setattr(Path, "stat", stat)
        patch.setattr(Path, "unlink", unlink)
        deleted = await sla_scanner.cleanup_orphan_uploads_once(
            session, upload_dir=tmp_path, now=datetime.now(UTC) + timedelta(days=2)
        )

    assert deleted == 1
    assert failed.read_bytes() == b"failed"
    assert not cleaned.exists()
    logged_operation = {"unlink": "remove", "lstat": "stat"}.get(operation, operation)
    records = [
        record
        for record in caplog.records
        if f"Failed to {logged_operation}" in record.getMessage()
    ]
    assert len(records) == 1
    assert str(failed) in records[0].getMessage()
    assert records[0].exc_info is not None
    assert records[0].exc_info[1] is error


@pytest.mark.asyncio
async def test_value_error_during_resolve_is_silently_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    folder = tmp_path / "demo"
    folder.mkdir()
    skipped = folder / f"{'0' * 64}.jpg"
    cleaned = folder / f"{'1' * 64}.jpg"
    skipped.write_bytes(b"skipped")
    cleaned.write_bytes(b"cleaned")
    session = MagicMock()
    session.scalar = AsyncMock(side_effect=["read committed", True])
    session.execute = AsyncMock(return_value=MagicMock(all=MagicMock(return_value=[])))
    original_resolve = Path.resolve

    def resolve(path: Path, strict: bool = False) -> Path:
        if path == skipped:
            raise ValueError("outside root")
        return original_resolve(path, strict=strict)

    with (
        monkeypatch.context() as patch,
        caplog.at_level(logging.WARNING, logger=sla_scanner.__name__),
    ):
        patch.setattr(Path, "resolve", resolve)
        deleted = await sla_scanner.cleanup_orphan_uploads_once(
            session, upload_dir=tmp_path, now=datetime.now(UTC) + timedelta(days=2)
        )

    assert deleted == 1
    assert skipped.read_bytes() == b"skipped"
    assert not cleaned.exists()
    assert not [
        record for record in caplog.records if record.name == sla_scanner.__name__
    ]


@pytest.mark.asyncio
async def test_demo_temporary_cleanup_respects_age_name_and_location(
    tmp_path: Path,
) -> None:
    root = tmp_path / "uploads"
    demo = root / "demo"
    demo.mkdir(parents=True)
    now = datetime.now(UTC)
    old = demo / f".demo-tmp-{'a' * 32}.tmp"
    recent = demo / f".demo-tmp-{'b' * 32}.tmp"
    near_names = [
        demo / f".demo-tmp-{'c' * 31}.tmp",
        demo / f".demo-tmp-{'D' * 32}.tmp",
        demo / f".demo-tmp-{'e' * 32}.jpg",
        demo / f"demo-tmp-{'f' * 32}.tmp",
    ]
    elsewhere = root / f".demo-tmp-{'1' * 32}.tmp"
    outside = tmp_path / f".demo-tmp-{'2' * 32}.tmp"
    link_target = tmp_path / "link-target"
    link = demo / f".demo-tmp-{'3' * 32}.tmp"
    retained = [recent, *near_names, elsewhere, outside, link_target]
    for path in [old, *retained]:
        path.write_bytes(b"data")
        if path != recent:
            timestamp = (now - timedelta(days=2)).timestamp()
            os.utime(path, (timestamp, timestamp))
    link.symlink_to(link_target)
    session = MagicMock()
    session.scalar = AsyncMock(side_effect=["read committed", True])
    session.execute = AsyncMock(return_value=MagicMock(all=MagicMock(return_value=[])))

    deleted = await sla_scanner.cleanup_orphan_uploads_once(
        session, upload_dir=root, now=now
    )

    assert deleted == 1
    assert not old.exists()
    assert all(path.read_bytes() == b"data" for path in retained)
    assert link.is_symlink()
    assert link.read_bytes() == b"data"


@pytest.mark.asyncio
async def test_demo_temporary_cleanup_requires_lock(tmp_path: Path) -> None:
    demo = tmp_path / "demo"
    demo.mkdir()
    old = demo / f".demo-tmp-{'a' * 32}.tmp"
    old.write_bytes(b"data")
    now = datetime.now(UTC) + timedelta(days=2)
    session = MagicMock()
    session.scalar = AsyncMock(side_effect=["read committed", False])
    session.execute = AsyncMock()

    deleted = await sla_scanner.cleanup_orphan_uploads_once(
        session, upload_dir=tmp_path, now=now
    )

    assert deleted == 0
    assert old.read_bytes() == b"data"
    session.execute.assert_not_awaited()
