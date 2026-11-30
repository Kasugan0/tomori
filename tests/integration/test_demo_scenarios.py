"""演示图片场景：真实归一化媒体、重复播种及用户修改保留。"""

from __future__ import annotations

import asyncio
import hashlib
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from integration.conftest import auth_headers_for, reset_to_post_migration_baseline
from integration.test_api_state_machine import _create_manual_ticket
from tomori.models.account import Account
from tomori.models.account_role import AccountRole
from tomori.models.audit_log import AuditLog
from tomori.models.facility_asset import FacilityAsset
from tomori.models.fault_evidence import FaultEvidence
from tomori.models.fault_ticket import FaultTicket
from tomori.models.lighting_point import LightingPoint
from tomori.models.maintenance_region import MaintenanceRegion
from tomori.models.notification_task import NotificationTask
from tomori.models.role import Role
from tomori.models.scope_authorization import ScopeAuthorization
from tomori.schemas.ticket import TicketCancelIn
from tomori.services.auth import seed_demo_data
from tomori.services.demo_seed import (
    _load_validated_demo_image,
    _save_new_demo_media,
    resolve_demo_assets_dir,
)
from tomori.services.exceptions import AppError
from tomori.services.ticket_service import cancel_ticket_flow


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
        first = await seed_demo_data(session, profile="basic", upload_dir=upload_dir)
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
        second = await seed_demo_data(session, profile="basic", upload_dir=upload_dir)
        assert second["tickets"] == 0
        assert second["evidences"] == 0
        assert second["files_written"] == 1

    async with AsyncSession(async_engine) as session:
        ticket = await session.scalar(
            select(FaultTicket).where(FaultTicket.ticket_no == "FT-DEMO-0001")
        )
        assert ticket is not None and ticket.title == "用户修改"
        assert missing.is_file()


async def test_rich_scenarios(
    asgi_app: object, async_engine: AsyncEngine, isolated_upload_dir: Path
) -> None:
    async with AsyncSession(async_engine) as session, session.begin():
        counts = await seed_demo_data(session, profile="rich", upload_dir=isolated_upload_dir)
        assert counts["tickets"] == 12
    async with AsyncSession(async_engine) as session:
        tickets = list((await session.scalars(select(FaultTicket))).all())
        assert {ticket.status for ticket in tickets} >= {
            "PENDING_DISPATCH",
            "DISPATCHED",
            "IN_REPAIR",
            "PENDING_ACCEPTANCE",
            "REWORK_PENDING_DISPATCH",
            "MANUAL_REVIEW",
            "CLOSED",
            "CANCELLED",
        }
        evidences = list((await session.scalars(select(FaultEvidence))).all())
        image_names = (
            "lit-01.jpg",
            "lit-02.jpg",
            "street-01.jpg",
            "unlit-02.jpg",
            "damaged-01.jpg",
            "damaged-02.jpg",
            "damaged-03.jpg",
            "damaged-06.jpg",
        )
        expected_hashes = {
            _load_validated_demo_image(
                resolve_demo_assets_dir(), name, max_upload_bytes=15 * 1024 * 1024
            ).sha256
            for name in image_names
        }
        assert len(expected_hashes) == 8
        assert {ev.sha256 for ev in evidences} == expected_hashes
        for ev in evidences:
            assert (
                hashlib.sha256((isolated_upload_dir / ev.storage_path).read_bytes()).hexdigest()
                == ev.sha256
            )
            assert ev.ai_result_json is None

    async with AsyncSession(async_engine) as session, session.begin():
        ticket = await session.scalar(
            select(FaultTicket).where(FaultTicket.ticket_no == "FT-DEMO-0001")
        )
        assert ticket is not None
        ticket.title = "用户修改"
        reporter = await session.get(Account, ticket.reporter_account_id)
        assert reporter is not None
        ticket, audits = await cancel_ticket_flow(
            session,
            ticket=ticket,
            payload=TicketCancelIn(cancel_reason="用户现场复核后撤销"),
            actor=reporter,
            actor_role_code="INSPECTOR",
        )
        session.add_all(audits)
        assert ticket.status == "CANCELLED"
        evidence = evidences[0]
        missing = isolated_upload_dir / evidence.storage_path
        expected_hash = evidence.sha256
        missing.unlink()
    async with AsyncSession(async_engine) as session, session.begin():
        counts = await seed_demo_data(session, profile="rich", upload_dir=isolated_upload_dir)
        assert counts["tickets"] == 0
        assert counts["evidences"] == 0
        assert counts["files_written"] == 1
        ticket = await session.scalar(
            select(FaultTicket).where(FaultTicket.ticket_no == "FT-DEMO-0001")
        )
        assert ticket is not None and ticket.title == "用户修改"
        assert ticket.status == "CANCELLED"
        assert hashlib.sha256(missing.read_bytes()).hexdigest() == expected_hash


async def test_rich_seed_leaves_non_demo_overdue_ticket_untouched(
    asgi_app: object, async_engine: AsyncEngine, isolated_upload_dir: Path
) -> None:
    async with AsyncSession(async_engine) as session, session.begin():
        await seed_demo_data(session, profile="basic", upload_dir=isolated_upload_dir)
        ticket = await session.scalar(
            select(FaultTicket).where(FaultTicket.ticket_no == "FT-DEMO-0001")
        )
        assert ticket is not None
        ticket.ticket_no = "FT-USER-OVERDUE"
        ticket.repair_deadline_at = datetime.now(UTC) - timedelta(days=3)
        ticket_id = ticket.id
    async with AsyncSession(async_engine) as session:
        before = await session.get(FaultTicket, ticket_id)
        assert before is not None
        snapshot = (
            before.status,
            before.is_sla_overdue,
            before.overdue_stage,
            before.overdue_marked_at,
        )
        audits = [
            row.id
            for row in (
                await session.scalars(select(AuditLog).where(AuditLog.ticket_id == ticket_id))
            ).all()
        ]
        notices = [
            row.id
            for row in (
                await session.scalars(
                    select(NotificationTask).where(NotificationTask.related_ticket_id == ticket_id)
                )
            ).all()
        ]
    async with AsyncSession(async_engine) as session, session.begin():
        await seed_demo_data(session, profile="rich", upload_dir=isolated_upload_dir)
    async with AsyncSession(async_engine) as session:
        after = await session.get(FaultTicket, ticket_id)
        assert after is not None
        assert (
            after.status,
            after.is_sla_overdue,
            after.overdue_stage,
            after.overdue_marked_at,
        ) == snapshot
        assert [
            row.id
            for row in (
                await session.scalars(select(AuditLog).where(AuditLog.ticket_id == ticket_id))
            ).all()
        ] == audits
        assert [
            row.id
            for row in (
                await session.scalars(
                    select(NotificationTask).where(NotificationTask.related_ticket_id == ticket_id)
                )
            ).all()
        ] == notices


@pytest.mark.parametrize("corrupt", [False, True])
async def test_rich_bad_assets_roll_back(
    asgi_app: object,
    async_engine: AsyncEngine,
    isolated_upload_dir: Path,
    tmp_path: Path,
    corrupt: bool,
) -> None:
    assets = tmp_path / "assets"
    if corrupt:
        shutil.copytree(resolve_demo_assets_dir(), assets)
        (assets / "damaged-06.jpg").write_bytes(b"not an image")
    with pytest.raises(AppError if corrupt else FileNotFoundError):
        async with AsyncSession(async_engine) as session, session.begin():
            await seed_demo_data(
                session, profile="rich", upload_dir=isolated_upload_dir, demo_assets_dir=assets
            )
    async with AsyncSession(async_engine) as session:
        assert list((await session.scalars(select(FaultTicket))).all()) == []
        assert list((await session.scalars(select(FaultEvidence))).all()) == []
    assert not (isolated_upload_dir / "demo").exists()


async def test_rich_seed_rejects_unowned_account_without_granting_role(
    asgi_app: object, async_engine: AsyncEngine, isolated_upload_dir: Path
) -> None:
    async with AsyncSession(async_engine) as session, session.begin():
        foreign = Account(
            username="inspector2", full_name="真实账号", password_hash="unrelated", status="ACTIVE"
        )
        session.add(foreign)
        await session.flush()
        foreign_id = foreign.id
    with pytest.raises(RuntimeError, match="演示"):
        async with AsyncSession(async_engine) as session, session.begin():
            await seed_demo_data(session, profile="rich", upload_dir=isolated_upload_dir)
    async with AsyncSession(async_engine) as session:
        assert await session.get(Account, foreign_id) is not None
        assert (
            await session.scalar(select(AccountRole).where(AccountRole.account_id == foreign_id))
            is None
        )
        assert (
            await session.scalar(
                select(ScopeAuthorization).where(ScopeAuthorization.account_id == foreign_id)
            )
            is None
        )
        assert (
            await session.scalar(
                select(MaintenanceRegion).where(MaintenanceRegion.region_code == "ZZ-GX-01")
            )
            is None
        )
        assert await session.scalar(select(FaultTicket)) is None


async def test_rich_seed_rejects_unmarked_account_even_with_expected_role(
    asgi_app: object, async_engine: AsyncEngine, isolated_upload_dir: Path
) -> None:
    async with AsyncSession(async_engine) as session, session.begin():
        role = await session.scalar(select(Role).where(Role.code == "INSPECTOR"))
        assert role is not None
        foreign = Account(
            username="inspector2",
            full_name="旧库未标记账号",
            password_hash="unrelated",
            status="ACTIVE",
        )
        session.add(foreign)
        await session.flush()
        foreign_id = foreign.id
        session.add(AccountRole(account_id=foreign_id, role_id=role.id))
        region = await session.scalar(
            select(MaintenanceRegion).where(MaintenanceRegion.region_code == "ZZ-ZD-01")
        )
        assert region is not None
        scope = ScopeAuthorization(
            account_id=foreign_id,
            region_id=region.id,
            scope_type="INSPECT",
            valid_from=datetime.now(UTC) - timedelta(days=1),
            is_active=True,
        )
        session.add(scope)
        await session.flush()
        scope_id = scope.id
    async with AsyncSession(async_engine) as session:
        before = set(
            (
                await session.scalars(
                    select(AuditLog.id).where(AuditLog.action == "DEMO_SEED_ENTITY_CREATED")
                )
            ).all()
        )
    with pytest.raises(RuntimeError, match="演示实体来源无法确认"):
        async with AsyncSession(async_engine) as session, session.begin():
            await seed_demo_data(session, profile="rich", upload_dir=isolated_upload_dir)
    async with AsyncSession(async_engine) as session:
        scopes = list(
            (
                await session.scalars(
                    select(ScopeAuthorization).where(ScopeAuthorization.account_id == foreign_id)
                )
            ).all()
        )
        assert len(scopes) == 1 and scopes[0].id == scope_id and scopes[0].is_active
        assert (
            set(
                (
                    await session.scalars(
                        select(AuditLog.id).where(AuditLog.action == "DEMO_SEED_ENTITY_CREATED")
                    )
                ).all()
            )
            == before
        )
        assert (
            await session.scalar(
                select(MaintenanceRegion).where(MaintenanceRegion.region_code == "ZZ-GX-01")
            )
            is None
        )


async def test_rich_seed_rejects_unowned_region_without_new_authorizations(
    asgi_app: object, async_engine: AsyncEngine, isolated_upload_dir: Path
) -> None:
    async with AsyncSession(async_engine) as session, session.begin():
        hq = await session.scalar(
            select(MaintenanceRegion).where(MaintenanceRegion.region_code == "ZZ-HQ-01")
        )
        assert hq is not None
        foreign = MaintenanceRegion(
            region_code="ZZ-GX-01",
            name="非演示区域",
            parent_region_id=hq.id,
            level=2,
            is_active=True,
        )
        session.add(foreign)
        await session.flush()
        region_id = foreign.id
    with pytest.raises(RuntimeError, match="演示"):
        async with AsyncSession(async_engine) as session, session.begin():
            await seed_demo_data(session, profile="rich", upload_dir=isolated_upload_dir)
    async with AsyncSession(async_engine) as session:
        region = await session.get(MaintenanceRegion, region_id)
        assert region is not None and region.name == "非演示区域"
        assert (
            await session.scalar(
                select(ScopeAuthorization).where(ScopeAuthorization.region_id == region_id)
            )
            is None
        )
        assert await session.scalar(select(Account).where(Account.username == "inspector2")) is None
        assert await session.scalar(select(FaultTicket)) is None


async def test_base_seed_rejects_unmarked_headquarters_region(
    migrated_test_db: str, async_engine: AsyncEngine, isolated_upload_dir: Path
) -> None:
    await reset_to_post_migration_baseline(async_engine)
    try:
        async with AsyncSession(async_engine) as session, session.begin():
            region = MaintenanceRegion(
                region_code="ZZ-HQ-01", name="外部总部", level=1, is_active=True
            )
            session.add(region)
            await session.flush()
            region_id = region.id
        with pytest.raises(RuntimeError, match="演示实体来源无法确认"):
            async with AsyncSession(async_engine) as session, session.begin():
                await seed_demo_data(session, profile="rich", upload_dir=isolated_upload_dir)
        async with AsyncSession(async_engine) as session:
            saved = await session.get(MaintenanceRegion, region_id)
            assert saved is not None and saved.name == "外部总部"
            assert await session.scalar(select(Account)) is None
            assert (
                await session.scalar(
                    select(AuditLog).where(AuditLog.action == "DEMO_SEED_ENTITY_CREATED")
                )
                is None
            )
    finally:
        await reset_to_post_migration_baseline(async_engine)


@pytest.mark.parametrize("collision", ["point", "asset"])
async def test_demo_seed_rejects_foreign_point_or_asset_collision(
    asgi_app: object, async_engine: AsyncEngine, isolated_upload_dir: Path, collision: str
) -> None:
    async with AsyncSession(async_engine) as session, session.begin():
        base_point = await session.scalar(
            select(LightingPoint).where(LightingPoint.point_code == "SL-ZZ-JS-0001")
        )
        assert base_point is not None
        base_point_id = base_point.id
        if collision == "point":
            foreign_point = LightingPoint(
                point_code="SL-ZZ-JS-0003",
                region_id=base_point.region_id,
                name="真实用户点位",
                road_name="真实道路",
                road_level="BRANCH",
                longitude=base_point.longitude,
                latitude=base_point.latitude,
            )
            session.add(foreign_point)
            await session.flush()
            foreign_id = foreign_point.id
        else:
            foreign_asset = FacilityAsset(
                asset_code="AST-ZZ-JS-0002-L1",
                lighting_point_id=base_point.id,
                asset_type="LUMINAIRE",
                name="真实用户资产",
                importance="HIGH",
                status="IN_SERVICE",
            )
            session.add(foreign_asset)
            await session.flush()
            foreign_id = foreign_asset.id
    async with AsyncSession(async_engine) as session:
        before = set((await session.scalars(select(AuditLog.id))).all())
    with pytest.raises(RuntimeError, match="演示"):
        async with AsyncSession(async_engine) as session, session.begin():
            await seed_demo_data(session, profile="basic", upload_dir=isolated_upload_dir)
    async with AsyncSession(async_engine) as session:
        if collision == "point":
            saved = await session.get(LightingPoint, foreign_id)
            assert saved is not None and saved.name == "真实用户点位"
        else:
            asset = await session.get(FacilityAsset, foreign_id)
            assert (
                asset is not None
                and asset.name == "真实用户资产"
                and asset.lighting_point_id == base_point_id
            )
        assert await session.scalar(select(FaultTicket)) is None
        assert set((await session.scalars(select(AuditLog.id))).all()) == before


async def test_demo_seed_rejects_foreign_ticket_number_without_modification(
    api_client: AsyncClient, async_engine: AsyncEngine, isolated_upload_dir: Path
) -> None:
    inspector = await auth_headers_for(api_client, "inspector1")
    created = await _create_manual_ticket(api_client, inspector)
    ticket_id = int(created["id"])
    async with AsyncSession(async_engine) as session, session.begin():
        ticket = await session.get(FaultTicket, ticket_id)
        assert ticket is not None
        ticket.ticket_no = "FT-DEMO-0001"
        original_title, original_status = ticket.title, ticket.status
    async with AsyncSession(async_engine) as session:
        before = set((await session.scalars(select(AuditLog.id))).all())
    with pytest.raises(RuntimeError, match="演示"):
        async with AsyncSession(async_engine) as session, session.begin():
            await seed_demo_data(session, profile="basic", upload_dir=isolated_upload_dir)
    async with AsyncSession(async_engine) as session:
        ticket = await session.get(FaultTicket, ticket_id)
        assert ticket is not None and (ticket.title, ticket.status) == (
            original_title,
            original_status,
        )
        assert (await session.scalars(select(FaultTicket.id))).all() == [ticket_id]
        assert set((await session.scalars(select(AuditLog.id))).all()) == before
        assert (
            await session.scalar(select(FaultEvidence).where(FaultEvidence.ticket_id == ticket_id))
            is None
        )


@pytest.mark.parametrize("moved", ["point", "asset", "ticket"])
async def test_demo_seed_rejects_changed_entity_relationships(
    asgi_app: object, async_engine: AsyncEngine, isolated_upload_dir: Path, moved: str
) -> None:
    async with AsyncSession(async_engine) as session, session.begin():
        await seed_demo_data(session, profile="basic", upload_dir=isolated_upload_dir)
    async with AsyncSession(async_engine) as session, session.begin():
        alternative = await session.scalar(
            select(LightingPoint).where(LightingPoint.point_code == "SL-ZZ-ZD-0001")
        )
        assert alternative is not None
        if moved == "point":
            point = await session.scalar(
                select(LightingPoint).where(LightingPoint.point_code == "SL-ZZ-JS-0003")
            )
            assert point is not None
            point.region_id = alternative.region_id
        elif moved == "asset":
            asset = await session.scalar(
                select(FacilityAsset).where(FacilityAsset.asset_code == "AST-ZZ-JS-0002-L1")
            )
            assert asset is not None
            asset.lighting_point_id = alternative.id
        else:
            ticket = await session.scalar(
                select(FaultTicket).where(FaultTicket.ticket_no == "FT-DEMO-0001")
            )
            assert ticket is not None
            ticket.lighting_point_id = alternative.id
        alternative_id, alternative_region = alternative.id, alternative.region_id
    with pytest.raises(RuntimeError, match="演示"):
        async with AsyncSession(async_engine) as session, session.begin():
            await seed_demo_data(session, profile="basic", upload_dir=isolated_upload_dir)
    async with AsyncSession(async_engine) as session:
        if moved == "point":
            point = await session.scalar(
                select(LightingPoint).where(LightingPoint.point_code == "SL-ZZ-JS-0003")
            )
            assert point is not None and point.region_id == alternative_region
        elif moved == "asset":
            asset = await session.scalar(
                select(FacilityAsset).where(FacilityAsset.asset_code == "AST-ZZ-JS-0002-L1")
            )
            assert asset is not None and asset.lighting_point_id == alternative_id
        else:
            ticket = await session.scalar(
                select(FaultTicket).where(FaultTicket.ticket_no == "FT-DEMO-0001")
            )
            assert ticket is not None and ticket.lighting_point_id == alternative_id


@pytest.mark.parametrize(
    ("username", "region_code", "scope_type"),
    [
        ("inspector1", "ZZ-JS-01", "INSPECT"),
        ("tech3", "ZZ-GX-01", "REPAIR"),
    ],
)
async def test_seed_never_recreates_revoked_scope(
    asgi_app: object,
    async_engine: AsyncEngine,
    isolated_upload_dir: Path,
    username: str,
    region_code: str,
    scope_type: str,
) -> None:
    async with AsyncSession(async_engine) as session, session.begin():
        await seed_demo_data(session, profile="rich", upload_dir=isolated_upload_dir)
    async with AsyncSession(async_engine) as session, session.begin():
        scope = await session.scalar(
            select(ScopeAuthorization)
            .join(Account, Account.id == ScopeAuthorization.account_id)
            .join(MaintenanceRegion, MaintenanceRegion.id == ScopeAuthorization.region_id)
            .where(
                Account.username == username,
                MaintenanceRegion.region_code == region_code,
                ScopeAuthorization.scope_type == scope_type,
            )
        )
        assert scope is not None and scope.is_active
        scope.is_active = False
        scope_id = scope.id
    with pytest.raises(RuntimeError, match="演示"):
        async with AsyncSession(async_engine) as session, session.begin():
            await seed_demo_data(session, profile="rich", upload_dir=isolated_upload_dir)
    async with AsyncSession(async_engine) as session:
        scopes = list(
            (
                await session.scalars(
                    select(ScopeAuthorization)
                    .join(Account, Account.id == ScopeAuthorization.account_id)
                    .join(MaintenanceRegion, MaintenanceRegion.id == ScopeAuthorization.region_id)
                    .where(
                        Account.username == username,
                        MaintenanceRegion.region_code == region_code,
                        ScopeAuthorization.scope_type == scope_type,
                    )
                )
            ).all()
        )
        assert len(scopes) == 1 and scopes[0].id == scope_id and not scopes[0].is_active
        assert len((await session.scalars(select(FaultTicket))).all()) == 12


@pytest.mark.parametrize(
    "invalid", ["wrong_role", "expired_scope", "disabled_account", "disabled_region"]
)
async def test_seed_rejects_insufficient_existing_authorization(
    asgi_app: object, async_engine: AsyncEngine, isolated_upload_dir: Path, invalid: str
) -> None:
    async with AsyncSession(async_engine) as session, session.begin():
        account = await session.scalar(select(Account).where(Account.username == "inspector1"))
        assert account is not None
        if invalid == "wrong_role":
            role = await session.scalar(select(Role).where(Role.code == "TECHNICIAN"))
            binding = await session.scalar(
                select(AccountRole).where(AccountRole.account_id == account.id)
            )
            assert role is not None and binding is not None
            binding.role_id = role.id
        elif invalid == "disabled_account":
            account.status = "DISABLED"
        elif invalid == "disabled_region":
            region = await session.scalar(
                select(MaintenanceRegion).where(MaintenanceRegion.region_code == "ZZ-JS-01")
            )
            assert region is not None
            region.is_active = False
        else:
            scope = await session.scalar(
                select(ScopeAuthorization).where(ScopeAuthorization.account_id == account.id)
            )
            assert scope is not None
            scope.valid_to = datetime.now(UTC) - timedelta(seconds=1)
    async with AsyncSession(async_engine) as session:
        marker_ids = set(
            (
                await session.scalars(
                    select(AuditLog.id).where(AuditLog.action == "DEMO_SEED_ENTITY_CREATED")
                )
            ).all()
        )
    with pytest.raises(RuntimeError, match="演示"):
        async with AsyncSession(async_engine) as session, session.begin():
            await seed_demo_data(session, profile="rich", upload_dir=isolated_upload_dir)
    async with AsyncSession(async_engine) as session:
        assert (
            set(
                (
                    await session.scalars(
                        select(AuditLog.id).where(AuditLog.action == "DEMO_SEED_ENTITY_CREATED")
                    )
                ).all()
            )
            == marker_ids
        )
        assert await session.scalar(select(Account).where(Account.username == "inspector2")) is None
        assert await session.scalar(select(FaultTicket)) is None


async def test_concurrent_rich_seed_serializes_and_replays(
    asgi_app: object, async_engine: AsyncEngine, isolated_upload_dir: Path
) -> None:
    async def run_seed() -> dict[str, int]:
        async with AsyncSession(async_engine) as session, session.begin():
            return await seed_demo_data(session, profile="rich", upload_dir=isolated_upload_dir)

    first, second = await asyncio.gather(run_seed(), run_seed())
    assert sorted([first["tickets"], second["tickets"]]) == [0, 12]
    async with AsyncSession(async_engine) as session:
        tickets = list((await session.scalars(select(FaultTicket))).all())
        assert len(tickets) == 12
        assert len({ticket.ticket_no for ticket in tickets}) == 12
