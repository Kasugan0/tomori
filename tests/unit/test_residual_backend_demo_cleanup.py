"""Regression coverage for atomic demo media cleanup failures."""

import asyncio
import copy
import hashlib
import io
import logging
import os
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO, Literal, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from PIL import Image
from sqlalchemy.ext.asyncio import AsyncSession

from tomori.models.fault_evidence import FaultEvidence
from tomori.services import demo_seed
from tomori.services.media import validate_and_normalize_image

CONTENT = b"demo media"
SHA256 = hashlib.sha256(CONTENT).hexdigest()


def write(target: Path) -> bool:
    return demo_seed._write_atomic_exclusive(target, CONTENT, expected_sha256=SHA256)


def fail_temporary_unlink(
    monkeypatch: pytest.MonkeyPatch,
    error: OSError,
    *,
    before_failure: Callable[[], None] | None = None,
    target_error: OSError | None = None,
    target: Path | None = None,
) -> list[Path]:
    original_unlink = Path.unlink
    temporary_paths: list[Path] = []

    def unlink(path: Path, missing_ok: bool = False) -> None:
        if path.name.startswith(".demo-tmp-"):
            temporary_paths.append(path)
            if before_failure is not None:
                before_failure()
            raise error
        if target_error is not None and path == target:
            raise target_error
        original_unlink(path, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", unlink)
    return temporary_paths


@pytest.mark.parametrize("operation", ["fsync", "link"])
def test_primary_io_error_survives_temporary_cleanup_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    operation: str,
) -> None:
    target = tmp_path / "media.png"
    primary = OSError(f"primary {operation} failure")
    secondary = OSError("secondary temporary unlink failure")
    temporary_paths = fail_temporary_unlink(monkeypatch, secondary)

    def fail(*args: object, **kwargs: object) -> None:
        raise primary

    monkeypatch.setattr(os, operation, fail)
    with caplog.at_level(logging.ERROR), pytest.raises(OSError) as caught:
        write(target)

    assert caught.value is primary
    assert len(temporary_paths) == 1
    assert temporary_paths[0].exists()
    assert str(temporary_paths[0]) in caplog.text
    assert str(secondary) in caplog.text
    assert any(record.exc_info and record.exc_info[1] is secondary for record in caplog.records)
    assert not target.exists()


@pytest.mark.parametrize("operation", ["write", "flush"])
def test_primary_write_error_survives_close_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    operation: str,
) -> None:
    target = tmp_path / "media.png"
    primary = OSError(f"primary {operation} failure")
    secondary = OSError("secondary close failure")
    original_fdopen = os.fdopen
    attempts: list[OSError] = []
    temporary_paths: list[Path] = []

    def inject_failures(handle: BinaryIO) -> BinaryIO:
        original_operation = getattr(handle, operation)
        original_close = handle.close

        def fail_operation(*args: object) -> None:
            temporary_paths.extend(tmp_path.glob(".demo-tmp-*"))
            attempts.append(primary)
            raise primary

        def fail_close() -> None:
            # A real close may flush internally. Restore the method so it releases the fd.
            monkeypatch.setattr(handle, operation, original_operation)
            original_close()
            assert handle.closed
            attempts.append(secondary)
            raise secondary

        monkeypatch.setattr(handle, operation, fail_operation)
        monkeypatch.setattr(handle, "close", fail_close)
        return handle

    def open_temporary(
        path: Path, mode: Literal["xb"], *, opener: Callable[[str, int], int]
    ) -> BinaryIO:
        return inject_failures(open(path, mode, opener=opener))

    def fdopen_temporary(fd: int, mode: Literal["wb"]) -> BinaryIO:
        return inject_failures(original_fdopen(fd, mode))

    monkeypatch.setattr(demo_seed, "open", open_temporary, raising=False)
    monkeypatch.setattr(os, "fdopen", fdopen_temporary)
    with caplog.at_level(logging.ERROR), pytest.raises(OSError) as caught:
        write(target)

    assert attempts == [primary, secondary]
    assert caught.value is primary
    assert len(temporary_paths) == 1
    assert any(
        record.exc_info is not None
        and record.exc_info[1] is secondary
        and str(temporary_paths[0]) in record.getMessage()
        for record in caplog.records
    )
    assert list(tmp_path.iterdir()) == []


def test_new_target_is_removed_when_temporary_unlink_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    target = tmp_path / "media.png"
    error = OSError("temporary unlink failed")
    temporary_paths = fail_temporary_unlink(monkeypatch, error)

    with caplog.at_level(logging.ERROR), pytest.raises(OSError) as caught:
        write(target)

    assert caught.value is error
    assert len(temporary_paths) == 1
    assert temporary_paths[0].read_bytes() == CONTENT
    assert not target.exists()
    assert str(temporary_paths[0]) in caplog.text
    assert any(record.exc_info and record.exc_info[1] is error for record in caplog.records)


def test_existing_matching_target_survives_temporary_unlink_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "media.png"
    target.write_bytes(CONTENT)
    original_stat = target.stat()
    error = OSError("temporary unlink failed")
    fail_temporary_unlink(monkeypatch, error)

    with pytest.raises(OSError) as caught:
        write(target)

    assert caught.value is error
    assert target.read_bytes() == CONTENT
    assert target.stat().st_ino == original_stat.st_ino


def test_existing_conflicting_target_preserves_checksum_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    target = tmp_path / "media.png"
    target.write_bytes(b"existing different media")
    original_stat = target.stat()
    secondary = OSError("secondary temporary unlink failure")
    temporary_paths = fail_temporary_unlink(monkeypatch, secondary)

    with (
        caplog.at_level(logging.ERROR),
        pytest.raises(RuntimeError, match="checksum mismatch"),
    ):
        write(target)

    assert target.read_bytes() == b"existing different media"
    assert (target.stat().st_dev, target.stat().st_ino) == (
        original_stat.st_dev,
        original_stat.st_ino,
    )
    assert len(temporary_paths) == 1
    assert str(temporary_paths[0]) in caplog.text
    assert str(secondary) in caplog.text


def test_target_cleanup_failure_preserves_temporary_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    target = tmp_path / "media.png"
    primary = OSError("temporary unlink failed")
    secondary = OSError("target unlink failed")
    temporary_paths = fail_temporary_unlink(
        monkeypatch, primary, target_error=secondary, target=target
    )

    with caplog.at_level(logging.ERROR), pytest.raises(OSError) as caught:
        write(target)

    assert caught.value is primary
    assert len(temporary_paths) == 1
    assert temporary_paths[0].exists()
    assert target.read_bytes() == CONTENT
    assert str(target) in caplog.text
    assert str(secondary) in caplog.text
    assert any(record.exc_info and record.exc_info[1] is secondary for record in caplog.records)


@pytest.mark.parametrize("replacement", ["file", "symlink", "missing"])
def test_changed_target_is_not_removed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    replacement: str,
) -> None:
    target = tmp_path / "media.png"
    original = tmp_path / "original.png"
    replacement_content = tmp_path / "replacement.png"
    replacement_content.write_bytes(b"replacement")
    error = OSError("temporary unlink failed")

    def change_target() -> None:
        target.rename(original)
        if replacement == "file":
            target.write_bytes(b"replacement")
        elif replacement == "symlink":
            target.symlink_to(replacement_content)

    temporary_paths = fail_temporary_unlink(monkeypatch, error, before_failure=change_target)
    with caplog.at_level(logging.ERROR), pytest.raises(OSError) as caught:
        write(target)

    assert caught.value is error
    assert len(temporary_paths) == 1
    assert original.read_bytes() == CONTENT
    assert str(target) in caplog.text
    if replacement == "missing":
        assert not target.exists()
    else:
        assert target.read_bytes() == b"replacement"
        assert target.is_symlink() == (replacement == "symlink")


def test_existing_temporary_candidate_is_not_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixed_id = uuid.UUID("12345678-1234-5678-1234-567812345678")
    candidate = tmp_path / f".demo-tmp-{fixed_id.hex}.tmp"
    candidate.write_bytes(b"owned by another operation")
    original_stat = candidate.stat()
    monkeypatch.setattr(uuid, "uuid4", lambda: fixed_id)
    target = tmp_path / "media.png"

    with pytest.raises(FileExistsError):
        write(target)

    assert candidate.read_bytes() == b"owned by another operation"
    assert (candidate.stat().st_dev, candidate.stat().st_ino) == (
        original_stat.st_dev,
        original_stat.st_ino,
    )
    assert not target.exists()


def test_repair_conflict_then_retry_preserves_history(tmp_path: Path) -> None:
    images = {}
    for color in ("red", "green", "blue"):
        buffer = io.BytesIO()
        Image.new("RGB", (4, 3), color).save(buffer, format="PNG")
        images[color] = validate_and_normalize_image(buffer.getvalue(), filename="source.png")
    media, conflict_media, valid_media = images.values()
    assert hashlib.sha256(media.content).hexdigest() == media.sha256
    now = datetime(2024, 1, 1, tzinfo=UTC)
    evidences = [
        FaultEvidence(
            id=index,
            ticket_id=7,
            analysis_id=None,
            evidence_type="INSPECTION_PHOTO",
            media_mime=media.mime,
            storage_path=name,
            file_size_bytes=media.size_bytes,
            sha256=media.sha256,
            image_width=media.width,
            image_height=media.height,
            ai_result_json=None,
            ai_is_baseline_mode=False,
            uploaded_by_account_id=1,
            captured_at=now,
            created_at=now,
        )
        for index, (name, media) in enumerate(
            zip(("missing.png", "conflict.png", "valid.png"), images.values(), strict=True), 1
        )
    ]
    columns = [column.key for column in FaultEvidence.__table__.columns]

    def snapshot() -> list[dict[str, object]]:
        return [
            {name: copy.deepcopy(getattr(evidence, name)) for name in columns}
            for evidence in evidences
        ]

    history = snapshot()
    missing, conflict, valid = (tmp_path / ev.storage_path for ev in evidences)
    conflict.write_bytes(b"conflicting bytes")
    valid.write_bytes(valid_media.content)
    valid_stat = valid.stat()
    result = MagicMock()
    result.all.return_value = evidences
    session = AsyncMock(spec=AsyncSession)
    session.scalars.return_value = result

    def repair() -> int:
        return asyncio.run(
            demo_seed._repair_ticket_evidences(cast(AsyncSession, session), 7, images, tmp_path)
        )

    with pytest.raises(RuntimeError, match="checksum mismatch"):
        repair()

    assert hashlib.sha256(missing.read_bytes()).hexdigest() == media.sha256
    with Image.open(missing) as image:
        image.load()
        assert image.size == (4, 3)
    assert conflict.read_bytes() == b"conflicting bytes"
    assert snapshot() == history
    assert valid.read_bytes() == valid_media.content
    assert valid.stat().st_ino == valid_stat.st_ino

    conflict.write_bytes(conflict_media.content)
    assert repair() == 0
    assert repair() == 0
    assert snapshot() == history
    assert valid.read_bytes() == valid_media.content
    assert valid.stat().st_ino == valid_stat.st_ino
    assert missing.read_bytes() == media.content
    assert conflict.read_bytes() == conflict_media.content
