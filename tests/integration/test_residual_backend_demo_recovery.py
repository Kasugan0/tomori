"""Demo evidence retries preserve historical content and reject unavailable originals."""

import asyncio
import hashlib
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from integration.conftest import make_static_image
from tomori.models.fault_evidence import FaultEvidence
from tomori.models.fault_ticket import FaultTicket
from tomori.services.auth import seed_demo_data
from tomori.services.demo_seed import get_demo_ticket_specs
from tomori.services.media import validate_and_normalize_image
from tomori.settings import get_settings


def _write_demo_assets(assets_dir: Path) -> None:
    assets_dir.mkdir()
    names = {
        evidence.filename
        for ticket in get_demo_ticket_specs("rich")
        for evidence in ticket.evidences
    }
    for index, name in enumerate(sorted(names)):
        content = make_static_image(bg_color=(index * 20, 45, 70))
        (assets_dir / name).write_bytes(content)


def _file_bytes(root: Path) -> dict[Path, bytes]:
    return {path.relative_to(root): path.read_bytes() for path in root.rglob("*") if path.is_file()}


def _asset_digest(filename: str, content: bytes) -> str:
    return validate_and_normalize_image(
        content, filename=filename, max_bytes=get_settings().max_upload_size_bytes
    ).sha256


async def _evidence_rows(engine: AsyncEngine) -> list[dict[str, Any]]:
    async with AsyncSession(engine) as session:
        result = await session.execute(select(FaultEvidence.__table__).order_by(FaultEvidence.id))
        return [dict(row) for row in result.mappings()]


async def test_demo_evidence_failed_repair_converges(
    asgi_app: object, async_engine: AsyncEngine, isolated_upload_dir: Path, tmp_path: Path
) -> None:
    assets_dir = tmp_path / "demo-assets"
    await asyncio.to_thread(_write_demo_assets, assets_dir)

    async with AsyncSession(async_engine) as session, session.begin():
        initial = await seed_demo_data(
            session, profile="rich", upload_dir=isolated_upload_dir, demo_assets_dir=assets_dir
        )
        assert initial["tickets"] > 0
        assert initial["evidences"] > 0

    async with AsyncSession(async_engine) as session:
        rows = (
            (
                await session.execute(
                    select(FaultEvidence.__table__)
                    .join(FaultTicket, FaultEvidence.ticket_id == FaultTicket.id)
                    .where(FaultTicket.ticket_no == "FT-DEMO-0006")
                    .order_by(FaultEvidence.id)
                )
            )
            .mappings()
            .all()
        )
        assert len(rows) == 2
        before = [dict(row) for row in rows]

    first, second = before
    first_path = isolated_upload_dir / first["storage_path"]
    second_path = isolated_upload_dir / second["storage_path"]
    assert first_path != second_path
    upload_root = await asyncio.to_thread(isolated_upload_dir.resolve)
    assert (await asyncio.to_thread(first_path.resolve)).is_relative_to(upload_root)
    assert (await asyncio.to_thread(second_path.resolve)).is_relative_to(upload_root)
    second_content = await asyncio.to_thread(second_path.read_bytes)
    assert hashlib.sha256(second_content).hexdigest() == second["sha256"]
    await asyncio.to_thread(first_path.unlink)
    await asyncio.to_thread(second_path.write_bytes, b"synthetic conflicting content")

    with pytest.raises(RuntimeError, match="Existing demo evidence file checksum mismatch"):
        async with AsyncSession(async_engine) as session, session.begin():
            await seed_demo_data(
                session, profile="rich", upload_dir=isolated_upload_dir, demo_assets_dir=assets_dir
            )

    async with AsyncSession(async_engine) as session:
        after_failure = (
            (
                await session.execute(
                    select(FaultEvidence.__table__)
                    .where(FaultEvidence.id.in_([first["id"], second["id"]]))
                    .order_by(FaultEvidence.id)
                )
            )
            .mappings()
            .all()
        )
    assert [dict(row) for row in after_failure] == before
    assert (
        hashlib.sha256(await asyncio.to_thread(first_path.read_bytes)).hexdigest()
        == first["sha256"]
    )
    assert await asyncio.to_thread(second_path.read_bytes) == b"synthetic conflicting content"

    await asyncio.to_thread(second_path.write_bytes, second_content)
    for _ in range(2):
        async with AsyncSession(async_engine) as session, session.begin():
            result = await seed_demo_data(
                session, profile="rich", upload_dir=isolated_upload_dir, demo_assets_dir=assets_dir
            )
            assert result["tickets"] == 0
            assert result["evidences"] == 0
            assert result["files_written"] == 0

    async with AsyncSession(async_engine) as session:
        after_retry = (
            (
                await session.execute(
                    select(FaultEvidence.__table__)
                    .where(FaultEvidence.id.in_([first["id"], second["id"]]))
                    .order_by(FaultEvidence.id)
                )
            )
            .mappings()
            .all()
        )
    assert [dict(row) for row in after_retry] == before
    assert (
        hashlib.sha256(await asyncio.to_thread(first_path.read_bytes)).hexdigest()
        == first["sha256"]
    )
    assert (
        hashlib.sha256(await asyncio.to_thread(second_path.read_bytes)).hexdigest()
        == second["sha256"]
    )


async def test_demo_evidence_rejects_missing_historical_source(
    asgi_app: object, async_engine: AsyncEngine, isolated_upload_dir: Path, tmp_path: Path
) -> None:
    assets_dir = tmp_path / "demo-assets"
    await asyncio.to_thread(_write_demo_assets, assets_dir)
    async with AsyncSession(async_engine) as session, session.begin():
        await seed_demo_data(
            session, profile="rich", upload_dir=isolated_upload_dir, demo_assets_dir=assets_dir
        )

    source_name = Path("damaged-03.jpg")
    source = assets_dir / source_name
    original = await asyncio.to_thread(source.read_bytes)
    historical_sha = await asyncio.to_thread(_asset_digest, source_name.name, original)
    rows_before = await _evidence_rows(async_engine)
    historical_rows = [row for row in rows_before if row["sha256"] == historical_sha]
    assert len(historical_rows) == 1
    storage_path = Path(historical_rows[0]["storage_path"])
    missing = isolated_upload_dir / storage_path
    expected_uploads = await asyncio.to_thread(_file_bytes, isolated_upload_dir)
    stored = expected_uploads.pop(storage_path)
    assert hashlib.sha256(stored).hexdigest() == historical_sha
    assert expected_uploads
    await asyncio.to_thread(missing.unlink)

    replacement = make_static_image(size=(192, 160), bg_color=(27, 125, 190))
    await asyncio.to_thread(source.write_bytes, replacement)
    expected_assets = await asyncio.to_thread(_file_bytes, assets_dir)
    assert expected_assets[source_name] == replacement
    for filename, content in expected_assets.items():
        assert await asyncio.to_thread(_asset_digest, filename.name, content) != historical_sha

    with pytest.raises(
        RuntimeError,
        match=(
            "Missing demo evidence cannot be repaired at .*: "
            f"no source matches historical SHA256 {historical_sha}$"
        ),
    ):
        async with AsyncSession(async_engine) as session, session.begin():
            await seed_demo_data(
                session, profile="rich", upload_dir=isolated_upload_dir, demo_assets_dir=assets_dir
            )

    assert await _evidence_rows(async_engine) == rows_before
    assert not await asyncio.to_thread(missing.exists)
    assert await asyncio.to_thread(_file_bytes, isolated_upload_dir) == expected_uploads
    assert await asyncio.to_thread(_file_bytes, assets_dir) == expected_assets
