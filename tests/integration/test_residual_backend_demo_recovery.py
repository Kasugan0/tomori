"""Demo media replay preserves committed evidence and original assets."""

import hashlib
from pathlib import Path
from typing import Any

import pytest
from PIL import Image
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from tomori.models.fault_evidence import FaultEvidence
from tomori.models.fault_ticket import FaultTicket
from tomori.services.seeding import seed_demo_data

DEMO_ASSETS = Path(__file__).resolve().parents[2] / "src/backend/assets/demo"


def _file_bytes(root: Path) -> dict[Path, bytes]:
    return {
        path.relative_to(root): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file()
    }


@pytest.fixture
def demo_assets(tmp_path: Path) -> tuple[Path, dict[Path, bytes]]:
    assets_dir = tmp_path / "demo-assets"
    assets_dir.mkdir()
    originals = {
        Path(path.name): path.read_bytes() for path in DEMO_ASSETS.glob("*.jpg")
    }
    for name, content in originals.items():
        (assets_dir / name).write_bytes(content)
    return assets_dir, originals


def _storage_path(content: bytes) -> Path:
    return Path("demo") / f"{hashlib.sha256(content).hexdigest()}.jpg"


def _resolve_upload_paths(
    upload_dir: Path, rows: list[dict[str, Any]]
) -> tuple[Path, set[Path]]:
    return upload_dir.resolve(), {
        (upload_dir / row["storage_path"]).resolve() for row in rows
    }


async def _evidence_rows(engine: AsyncEngine) -> list[dict[str, Any]]:
    async with AsyncSession(engine) as session:
        result = await session.execute(
            select(FaultEvidence.__table__, FaultTicket.ticket_no)
            .outerjoin(FaultTicket, FaultEvidence.ticket_id == FaultTicket.id)
            .order_by(FaultEvidence.id)
        )
        return [dict(row) for row in result.mappings()]


async def _seed(engine: AsyncEngine, uploads: Path, assets: Path) -> dict[str, int]:
    async with AsyncSession(engine) as session, session.begin():
        return await seed_demo_data(
            session, profile="rich", upload_dir=uploads, demo_assets_dir=assets
        )


def _expected_uploads(originals: dict[Path, bytes]) -> dict[Path, bytes]:
    return {_storage_path(content): content for content in originals.values()}


def _assert_evidence_asset(
    row: dict[str, Any], assets_dir: Path, filename: str, content: bytes
) -> None:
    assert row["storage_path"] == _storage_path(content).as_posix()
    assert row["sha256"] == hashlib.sha256(content).hexdigest()
    assert row["file_size_bytes"] == len(content)
    assert row["media_mime"] == "image/jpeg"
    with Image.open(assets_dir / filename) as image:
        assert image.format == "JPEG"
        assert (row["image_width"], row["image_height"]) == image.size


async def test_demo_evidence_failed_repair_converges(
    asgi_app: object,
    async_engine: AsyncEngine,
    isolated_upload_dir: Path,
    demo_assets: tuple[Path, dict[Path, bytes]],
) -> None:
    assets_dir, originals = demo_assets
    expected_uploads = _expected_uploads(originals)
    initial = await _seed(async_engine, isolated_upload_dir, assets_dir)
    assert initial["tickets"] > 0
    assert initial["evidences"] > 0
    assert initial["files_written"] == len(expected_uploads)
    assert _file_bytes(isolated_upload_dir) == expected_uploads
    rows = await _evidence_rows(async_engine)

    # Content-addressed uploads: one path can only hold one hash, so distinct
    # hashes imply distinct paths, while evidence rows may share a path.
    sha_by_path: dict[str, str] = {}
    for row in rows:
        sha = sha_by_path.setdefault(row["storage_path"], row["sha256"])
        assert sha == row["sha256"]
    upload_root, resolved_paths = _resolve_upload_paths(isolated_upload_dir, rows)
    assert all(path.is_relative_to(upload_root) for path in resolved_paths)
    assert len(resolved_paths) == len(_file_bytes(isolated_upload_dir))

    # The publisher visits lit-01.jpg before street-01.jpg in filename order.
    first_name, second_name = "lit-01.jpg", "street-01.jpg"
    first_content, second_content = (
        originals[Path(first_name)],
        originals[Path(second_name)],
    )
    first_path = _storage_path(first_content)
    second_path = _storage_path(second_content)
    ticket_rows = {
        row["storage_path"]: row for row in rows if row["ticket_no"] == "FT-DEMO-0006"
    }
    assert sum(row["ticket_no"] == "FT-DEMO-0006" for row in rows) == 2
    assert set(ticket_rows) == {first_path.as_posix(), second_path.as_posix()}
    _assert_evidence_asset(
        ticket_rows[first_path.as_posix()], assets_dir, first_name, first_content
    )
    _assert_evidence_asset(
        ticket_rows[second_path.as_posix()], assets_dir, second_name, second_content
    )

    (isolated_upload_dir / first_path).unlink()
    corrupt = b"conflicting bytes"
    (isolated_upload_dir / second_path).write_bytes(corrupt)

    with pytest.raises(
        RuntimeError, match="Existing demo media file checksum mismatch"
    ):
        await _seed(async_engine, isolated_upload_dir, assets_dir)

    assert await _evidence_rows(async_engine) == rows
    assert _file_bytes(isolated_upload_dir) == {
        **expected_uploads,
        second_path: corrupt,
    }
    assert _file_bytes(assets_dir) == originals

    (isolated_upload_dir / second_path).write_bytes(second_content)
    for _ in range(2):
        result = await _seed(async_engine, isolated_upload_dir, assets_dir)
        assert result["tickets"] == result["evidences"] == result["files_written"] == 0
        assert await _evidence_rows(async_engine) == rows
        assert _file_bytes(isolated_upload_dir) == expected_uploads
        assert _file_bytes(assets_dir) == originals


async def test_demo_evidence_rejects_missing_historical_source(
    asgi_app: object,
    async_engine: AsyncEngine,
    isolated_upload_dir: Path,
    demo_assets: tuple[Path, dict[Path, bytes]],
) -> None:
    assets_dir, originals = demo_assets
    expected_uploads = _expected_uploads(originals)
    await _seed(async_engine, isolated_upload_dir, assets_dir)
    assert _file_bytes(isolated_upload_dir) == expected_uploads
    rows = await _evidence_rows(async_engine)

    filename = Path("damaged-03.jpg")
    original = originals[filename]
    source = assets_dir / filename
    storage_path = _storage_path(original)
    historical_rows = [
        row for row in rows if row["storage_path"] == storage_path.as_posix()
    ]
    assert len(historical_rows) == 1
    assert historical_rows[0]["ticket_no"] == "FT-DEMO-0007"
    _assert_evidence_asset(historical_rows[0], assets_dir, filename.name, original)
    (isolated_upload_dir / storage_path).unlink()

    replacement = originals[Path("damaged-02.jpg")]
    assert replacement != original
    source.write_bytes(replacement)
    with pytest.raises(
        RuntimeError, match=r"Demo asset checksum mismatch: damaged-03\.jpg"
    ):
        await _seed(async_engine, isolated_upload_dir, assets_dir)

    expected_without_missing = expected_uploads.copy()
    del expected_without_missing[storage_path]
    assert await _evidence_rows(async_engine) == rows
    assert _file_bytes(isolated_upload_dir) == expected_without_missing
    assert _file_bytes(assets_dir) == {**originals, filename: replacement}

    source.write_bytes(original)
    repair = await _seed(async_engine, isolated_upload_dir, assets_dir)
    assert repair["tickets"] == repair["evidences"] == 0
    assert repair["files_written"] == 1
    replay = await _seed(async_engine, isolated_upload_dir, assets_dir)
    assert replay["tickets"] == replay["evidences"] == replay["files_written"] == 0
    assert await _evidence_rows(async_engine) == rows
    assert _file_bytes(isolated_upload_dir) == expected_uploads
    assert _file_bytes(assets_dir) == originals
