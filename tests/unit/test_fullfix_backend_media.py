import asyncio
import hashlib
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from tomori.services.demo_seed import _repair_ticket_evidences
from tomori.services.media import ValidatedMediaFile, cleanup_files


def image(content: bytes) -> ValidatedMediaFile:
    return ValidatedMediaFile(
        content=content,
        ext="png",
        mime="image/png",
        width=1,
        height=1,
        sha256=hashlib.sha256(content).hexdigest(),
        size_bytes=len(content),
    )


def test_cleanup_logs_failure_and_continues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    blocked = tmp_path / "blocked"
    other = tmp_path / "other"
    blocked.write_bytes(b"one")
    other.write_bytes(b"two")
    original = Path.unlink

    def unlink(path: Path, *, missing_ok: bool = False) -> None:
        if path == blocked:
            raise PermissionError("denied")
        original(path, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", unlink)
    with caplog.at_level(logging.ERROR):
        cleanup_files([blocked, other])
    assert blocked.exists()
    assert not other.exists()
    assert str(blocked) in caplog.text
    assert "PermissionError: denied" in caplog.text


def test_changed_source_does_not_hide_missing_historical_evidence(tmp_path: Path) -> None:
    old = image(b"historical")
    new = image(b"new source")
    evidence = SimpleNamespace(storage_path="old.png", sha256=old.sha256)
    result = SimpleNamespace(all=lambda: [evidence])
    session = AsyncMock(spec=AsyncSession)
    session.scalars.return_value = result
    with pytest.raises(RuntimeError, match="no source matches historical SHA256"):
        asyncio.run(_repair_ticket_evidences(session, 1, {"source.png": new}, tmp_path))
    assert not (tmp_path / "old.png").exists()
    assert evidence.sha256 == old.sha256
    session.scalars.assert_awaited_once()


def test_matching_historical_source_repairs_and_existing_conflict_is_preserved(
    tmp_path: Path,
) -> None:
    old = image(b"historical")
    evidence = SimpleNamespace(storage_path="old.png", sha256=old.sha256)
    result = SimpleNamespace(all=lambda: [evidence])
    session = AsyncMock(spec=AsyncSession)
    session.scalars.return_value = result
    assert asyncio.run(_repair_ticket_evidences(session, 1, {"source": old}, tmp_path)) == 1
    path = tmp_path / "old.png"
    assert path.read_bytes() == old.content
    path.write_bytes(b"conflicting evidence")
    with pytest.raises(RuntimeError, match="checksum mismatch"):
        asyncio.run(_repair_ticket_evidences(session, 1, {"source": old}, tmp_path))
    assert path.read_bytes() == b"conflicting evidence"
