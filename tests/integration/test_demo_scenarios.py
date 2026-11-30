"""演示图片场景：真实归一化媒体、重复播种及用户修改保留。"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from tomori.models.fault_evidence import FaultEvidence
from tomori.models.fault_ticket import FaultTicket
from tomori.services.auth import seed_demo_data
from tomori.services.demo_seed import (
    _load_validated_demo_image,
    _save_new_demo_media,
    resolve_demo_assets_dir,
)


async def test_demo_scenarios_repeat_and_restore(
    asgi_app: object, async_engine: AsyncEngine, isolated_upload_dir: object
) -> None:
    upload_dir = Path(str(isolated_upload_dir))
    assets_dir = resolve_demo_assets_dir()
    existing_files = []
    for filename in ("unlit-02.jpg", "damaged-01.jpg"):
        image = _load_validated_demo_image(assets_dir, filename, max_upload_bytes=15 * 1024 * 1024)
        relative_path, created = _save_new_demo_media(image, upload_dir, now=datetime.now(UTC))
        assert created
        path = upload_dir / relative_path
        existing_files.append((path, path.stat().st_ino))

    async with AsyncSession(async_engine) as session, session.begin():
        first = await seed_demo_data(session, include_scenarios=True, upload_dir=upload_dir)
        assert first["tickets"] == 5
        assert first["evidences"] == 3
        assert first["files_written"] == 1
        assert all(path.stat().st_ino == inode for path, inode in existing_files)

    async with AsyncSession(async_engine) as session, session.begin():
        ticket = await session.scalar(
            select(FaultTicket).where(FaultTicket.ticket_no == "FT-DEMO-0001")
        )
        assert ticket is not None
        ticket.title = "用户修改"
        evidences = list((await session.scalars(select(FaultEvidence))).all())
        assert len(evidences) == 3
        for evidence in evidences:
            image_path = upload_dir / evidence.storage_path
            assert hashlib.sha256(image_path.read_bytes()).hexdigest() == evidence.sha256
            assert evidence.ai_result_json is None
        missing = upload_dir / evidences[0].storage_path
        assert missing.is_relative_to(upload_dir / "demo")
        missing.unlink()

    async with AsyncSession(async_engine) as session, session.begin():
        second = await seed_demo_data(session, include_scenarios=True, upload_dir=upload_dir)
        assert second["tickets"] == 0
        assert second["evidences"] == 0
        assert second["files_written"] == 1

    async with AsyncSession(async_engine) as session:
        ticket = await session.scalar(
            select(FaultTicket).where(FaultTicket.ticket_no == "FT-DEMO-0001")
        )
        assert ticket is not None and ticket.title == "用户修改"
        assert missing.is_file()
