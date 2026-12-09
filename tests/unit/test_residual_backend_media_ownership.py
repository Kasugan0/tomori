"""Ownership of files created while saving uploads."""

import os
import uuid
from datetime import datetime
from pathlib import Path
from types import TracebackType
from typing import Any, BinaryIO
from uuid import UUID

import pytest

from tomori.services.media_io import images, storage
from tomori.services.media_journal import FileJournal


class UploadFailure(BaseException):
    pass


@pytest.fixture
def upload() -> images.ValidatedMediaFile:
    return images.ValidatedMediaFile(
        content=b"image bytes",
        ext="png",
        mime="image/png",
        width=1,
        height=1,
        sha256="hash",
        size_bytes=11,
    )


@pytest.fixture
def target(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(uuid, "uuid4", lambda: UUID(int=1))
    return tmp_path / "2025" / "01" / f"{UUID(int=1)}.png"


NOW = datetime(2025, 1, 2)


def test_existing_file_survives_collision(
    upload: images.ValidatedMediaFile, tmp_path: Path, target: Path
) -> None:
    target.parent.mkdir(parents=True)
    target.write_bytes(b"old")
    called: list[Path] = []
    with pytest.raises(FileExistsError):
        storage.save_upload_file(
            upload,
            tmp_path,
            now=NOW,
            on_created=lambda path, created_stat: called.append(path),
        )
    assert target.read_bytes() == b"old"
    assert called == []


def test_callback_observes_empty_file_before_write(
    upload: images.ValidatedMediaFile, tmp_path: Path, target: Path
) -> None:
    observed: list[tuple[Path, bytes]] = []

    def observe(path: Path, created_stat: os.stat_result) -> None:
        assert os.path.samestat(created_stat, path.lstat())
        observed.append((path, path.read_bytes()))

    relative, full = storage.save_upload_file(
        upload, tmp_path, now=NOW, on_created=observe
    )
    assert observed == [(target, b"")]
    assert full == target
    assert relative == target.relative_to(tmp_path).as_posix()
    assert target.read_bytes() == upload.content


def test_callback_failure_preserves_identity_and_removes_owned_file(
    upload: images.ValidatedMediaFile, tmp_path: Path, target: Path
) -> None:
    failure = UploadFailure("callback")

    def fail(path: Path, created_stat: os.stat_result) -> None:
        assert path == target
        raise failure

    with pytest.raises(UploadFailure) as caught:
        storage.save_upload_file(upload, tmp_path, now=NOW, on_created=fail)
    assert caught.value is failure
    assert not target.exists()


def test_callback_replacement_is_not_removed(
    upload: images.ValidatedMediaFile, tmp_path: Path, target: Path
) -> None:
    failure = UploadFailure("callback")
    moved = tmp_path / "original"

    def replace(path: Path, created_stat: os.stat_result) -> None:
        path.rename(moved)
        path.write_bytes(b"replacement")
        raise failure

    with pytest.raises(UploadFailure) as caught:
        storage.save_upload_file(upload, tmp_path, now=NOW, on_created=replace)
    assert caught.value is failure
    assert target.read_bytes() == b"replacement"
    assert moved.read_bytes() == b""


class FailingFile:
    def __init__(self, stream: BinaryIO, failure: BaseException, phase: str) -> None:
        self.stream = stream
        self.failure = failure
        self.phase = phase

    def __enter__(self) -> "FailingFile":
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    def fileno(self) -> int:
        return self.stream.fileno()

    def write(self, data: bytes) -> int:
        if self.phase in {"write", "both"}:
            raise self.failure
        return self.stream.write(data)

    def close(self) -> None:
        self.stream.close()
        if self.phase == "close":
            raise self.failure
        if self.phase == "both":
            raise OSError("close failed")


@pytest.mark.parametrize("phase", ["write", "close", "both"])
def test_io_failure_preserves_identity_and_removes_owned_file(
    upload: images.ValidatedMediaFile,
    tmp_path: Path,
    target: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    phase: str,
) -> None:
    failure = UploadFailure(phase)
    original_open = Path.open

    def open_failing(path: Path, *args: Any, **kwargs: Any) -> Any:
        stream = original_open(path, *args, **kwargs)
        if path == target and args and args[0] == "xb":
            return FailingFile(stream, failure, phase)
        return stream

    monkeypatch.setattr(Path, "open", open_failing)
    with pytest.raises(UploadFailure) as caught:
        storage.save_upload_file(upload, tmp_path, now=NOW)
    assert caught.value is failure
    assert not target.exists()
    if phase == "both":
        assert "close failed" in caplog.text


def test_fstat_failure_retains_unverified_file_and_closes_handle(
    upload: images.ValidatedMediaFile,
    tmp_path: Path,
    target: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    failure = OSError("fstat failed")
    retry_failure = OSError("fstat retry failed")
    original_open = Path.open
    original_fstat = os.fstat
    opened: list[BinaryIO] = []
    called: list[Path] = []
    calls: list[int] = []

    def track_open(path: Path, *args: Any, **kwargs: Any) -> Any:
        stream = original_open(path, *args, **kwargs)
        if path == target and args and args[0] == "xb":
            opened.append(stream)
        return stream

    def fail_fstat(fd: int) -> os.stat_result:
        if opened and not opened[0].closed and fd == opened[0].fileno():
            calls.append(fd)
            raise failure if len(calls) == 1 else retry_failure
        return original_fstat(fd)

    monkeypatch.setattr(Path, "open", track_open)
    monkeypatch.setattr(os, "fstat", fail_fstat)
    with pytest.raises(OSError) as caught:
        storage.save_upload_file(
            upload,
            tmp_path,
            now=NOW,
            on_created=lambda path, created_stat: called.append(path),
        )
    assert caught.value is failure
    assert called == []
    assert len(opened) == 1 and opened[0].closed
    assert len(calls) == 2
    assert target.read_bytes() == b""
    assert str(target) in caplog.text
    assert any(
        record.exc_info and record.exc_info[1] is failure for record in caplog.records
    )
    assert any(
        record.exc_info and record.exc_info[1] is retry_failure
        for record in caplog.records
    )


def test_fstat_retry_cleans_up_and_close_failure_keeps_first_error(
    upload: images.ValidatedMediaFile,
    tmp_path: Path,
    target: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    failure = OSError("first fstat failed")
    close_failure = OSError("close failed")
    original_open = Path.open
    original_fstat = os.fstat
    opened: list[BinaryIO] = []
    called: list[Path] = []
    calls: list[int] = []

    def track_open(path: Path, *args: Any, **kwargs: Any) -> Any:
        stream = original_open(path, *args, **kwargs)
        if path == target and args and args[0] == "xb":
            opened.append(stream)
            return FailingFile(stream, close_failure, "close")
        return stream

    def fail_once(fd: int) -> os.stat_result:
        if opened and not opened[0].closed and fd == opened[0].fileno():
            calls.append(fd)
            if len(calls) == 1:
                raise failure
        return original_fstat(fd)

    monkeypatch.setattr(Path, "open", track_open)
    monkeypatch.setattr(os, "fstat", fail_once)
    with pytest.raises(OSError) as caught:
        storage.save_upload_file(
            upload,
            tmp_path,
            now=NOW,
            on_created=lambda path, created_stat: called.append(path),
        )
    assert caught.value is failure
    assert called == []
    assert len(calls) == 2
    assert len(opened) == 1 and opened[0].closed
    assert not target.exists()
    assert "close failed" in caplog.text


def test_cleanup_failure_is_logged_without_masking_original(
    upload: images.ValidatedMediaFile,
    tmp_path: Path,
    target: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    failure = UploadFailure("callback")
    original_unlink = Path.unlink

    def unlink(path: Path, *args: Any, **kwargs: Any) -> None:
        if path == target:
            raise OSError("cleanup denied")
        original_unlink(path, *args, **kwargs)

    def fail(path: Path, created_stat: os.stat_result) -> None:
        raise failure

    monkeypatch.setattr(Path, "unlink", unlink)
    with pytest.raises(UploadFailure) as caught:
        storage.save_upload_file(upload, tmp_path, now=NOW, on_created=fail)
    assert caught.value is failure
    assert target.exists()
    assert "cleanup denied" in caplog.text


def test_fd_identity_reaches_journal_after_path_replacement(
    upload: images.ValidatedMediaFile,
    tmp_path: Path,
    target: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_fstat = os.fstat
    moved = tmp_path / "created-inode"
    captured: list[os.stat_result] = []
    journal = FileJournal()

    def replace_after_fstat(fd: int) -> os.stat_result:
        created_stat = original_fstat(fd)
        if not captured:
            captured.append(created_stat)
            target.rename(moved)
            target.write_bytes(b"replacement")
        return created_stat

    monkeypatch.setattr(os, "fstat", replace_after_fstat)
    storage.save_upload_file(
        upload, tmp_path, now=NOW, on_created=journal.track_created
    )
    assert os.path.samestat(captured[0], moved.lstat())
    assert not os.path.samestat(captured[0], target.lstat())
    with pytest.raises(RuntimeError, match="media identity changed"):
        journal.discard_owned(target)
    assert target.read_bytes() == b"replacement"
    assert moved.read_bytes() == upload.content
