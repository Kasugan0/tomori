"""非生产环境真实图片演示场景播种（工单、实景证据与模拟业务闭环）。

设计边界：
- 仅在非生产、非 `APP_ENV=test` 环境默认执行（支持显式 `include_scenarios` 参数覆盖），
  避免破坏既有集成/E2E 测试对空工单基线的假设。
- 实景图片源自 `assets/demo/`（远端 `merged_v8/images/test/` 精选样例），全部经
  `validate_and_normalize_image()` 校验与 EXIF 转正重编码后落盘，数据库 `sha256`/尺寸/大小
  严格对应归一化后的最终字节；绝不伪造模型推理结果（`ai_result_json = SQL NULL`）。
- 新建证据采用内容摘要路径；失败保留文件供重试复用，默认不会自动清理。
- 已存在演示工单保留当前业务状态与用户修改，不覆盖重写；若已提交证据的磁盘文件缺失，
  以原子无覆盖方式补齐至其 `storage_path`。
"""

from __future__ import annotations

import hashlib
import logging
import os
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Literal

from sqlalchemy import null, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from tomori.db.types import ensure_utc
from tomori.models.account import Account
from tomori.models.facility_asset import FacilityAsset
from tomori.models.fault_evidence import FaultEvidence
from tomori.models.fault_ticket import FaultTicket
from tomori.models.lighting_point import LightingPoint
from tomori.models.maintenance_region import MaintenanceRegion
from tomori.models.scope_authorization import ScopeAuthorization
from tomori.schemas.common import FaultType, MaterialUnit, ReportSource
from tomori.schemas.dispatch import (
    CompleteRepairIn,
    MaterialItemIn,
    SafetyChecklistIn,
    TicketDispatchIn,
)
from tomori.schemas.operations import AcceptanceSubmitIn
from tomori.services.dispatch import accept_dispatch, complete_dispatch, dispatch_ticket
from tomori.services.grading import evaluate_ticket_grading
from tomori.services.media import (
    ValidatedMediaFile,
    resolve_evidence_paths,
    validate_and_normalize_image,
)
from tomori.services.rework import submit_acceptance
from tomori.services.sla import get_ticket_deadlines
from tomori.services.state_machine import (
    build_audit_entry,
    create_ticket_record,
    list_region_admin_ids,
)
from tomori.services.ticket_service import _is_active_duplicate_violation
from tomori.settings import get_settings

logger = logging.getLogger(__name__)

__all__ = [
    "DEMO_TICKET_SPECS",
    "resolve_demo_assets_dir",
    "seed_demo_scenarios",
]

_DemoTargetStage = Literal[
    "PENDING_DISPATCH",
    "DISPATCHED",
    "IN_REPAIR",
    "PENDING_ACCEPTANCE",
    "CLOSED",
]


@dataclass(frozen=True, slots=True)
class _DemoPointSpec:
    point_code: str
    region_code: str
    name: str
    road_name: str
    road_level: Literal["EXPRESS", "MAIN", "BRANCH"]
    longitude: Decimal
    latitude: Decimal
    lamp_count: int = 2


@dataclass(frozen=True, slots=True)
class _DemoAssetSpec:
    asset_code: str
    point_code: str
    asset_type: Literal["LUMINAIRE", "POLE", "BRACKET", "CONTROL_BOX", "CABLE", "OTHER"]
    name: str
    rated_power_w: Decimal
    importance: Literal["CRITICAL", "HIGH", "NORMAL"]


@dataclass(frozen=True, slots=True)
class _DemoMaterialSpec:
    material_code: str
    material_name: str
    quantity: Decimal
    unit: MaterialUnit
    unit_price: Decimal


@dataclass(frozen=True, slots=True)
class DemoTicketSpec:
    """单条演示工单定义（严格区分实景图片事实与模拟业务流）。"""

    ticket_no: str
    region_code: str
    point_code: str
    asset_code: str
    fault_type: FaultType
    report_source: ReportSource
    reporter_username: str
    reporter_role_code: Literal["ADMIN", "INSPECTOR"]
    title: str
    description: str
    target_status: _DemoTargetStage
    created_hours_ago: int
    image_filename: str | None = None
    technician_username: str | None = None
    dispatched_hours_ago: int | None = None
    accepted_hours_ago: int | None = None
    completed_hours_ago: int | None = None
    closed_hours_ago: int | None = None
    dispatch_remark: str | None = None
    safety_note: str | None = None
    root_cause: str | None = None
    repair_summary: str | None = None
    materials: tuple[_DemoMaterialSpec, ...] = ()
    acceptance_username: str | None = None
    acceptance_role_code: Literal["ADMIN", "INSPECTOR"] | None = None
    acceptance_comment: str | None = None


_EXTRA_DEMO_POINTS: tuple[_DemoPointSpec, ...] = (
    _DemoPointSpec(
        point_code="SL-ZZ-JS-0003",
        region_code="ZZ-JS-01",
        name="农业路经三路东侧第4杆",
        road_name="农业路",
        road_level="MAIN",
        longitude=Decimal("113.6884210"),
        latitude=Decimal("34.7845120"),
        lamp_count=2,
    ),
    _DemoPointSpec(
        point_code="SL-ZZ-JS-0004",
        region_code="ZZ-JS-01",
        name="纬五路东段支路第6杆",
        road_name="纬五路",
        road_level="BRANCH",
        longitude=Decimal("113.6941020"),
        latitude=Decimal("34.7768410"),
        lamp_count=1,
    ),
)

_EXTRA_DEMO_ASSETS: tuple[_DemoAssetSpec, ...] = (
    _DemoAssetSpec(
        asset_code="AST-ZZ-JS-0002-L1",
        point_code="SL-ZZ-JS-0002",
        asset_type="LUMINAIRE",
        name="150W LED 快速路双臂灯具",
        rated_power_w=Decimal("150.00"),
        importance="HIGH",
    ),
    _DemoAssetSpec(
        asset_code="AST-ZZ-JS-0003-L1",
        point_code="SL-ZZ-JS-0003",
        asset_type="LUMINAIRE",
        name="150W LED 双头主路灯具",
        rated_power_w=Decimal("150.00"),
        importance="HIGH",
    ),
    _DemoAssetSpec(
        asset_code="AST-ZZ-JS-0004-L1",
        point_code="SL-ZZ-JS-0004",
        asset_type="LUMINAIRE",
        name="80W LED 支路灯具",
        rated_power_w=Decimal("80.00"),
        importance="NORMAL",
    ),
)

DEMO_TICKET_SPECS: tuple[DemoTicketSpec, ...] = (
    DemoTicketSpec(
        ticket_no="FT-DEMO-0001",
        region_code="ZZ-JS-01",
        point_code="SL-ZZ-JS-0001",
        asset_code="AST-ZZ-JS-0001-L1",
        fault_type="LAMP_OUT",
        report_source="MANUAL_INSPECT",
        reporter_username="inspector1",
        reporter_role_code="INSPECTOR",
        title="[演示] 花园路夜间单杆疑似灭灯待派单",
        description=(
            "[演示数据] 点位与图片的关联为模拟，使用远端测试集样例 unlit-02.jpg"
            "（未经模型推理）："
            "夜间灯具未见发光且画面清晰度较低，已由巡查员人工建单，"
            "待管理员派单并现场核查供电与光源状态。"
        ),
        target_status="PENDING_DISPATCH",
        created_hours_ago=2,
        image_filename="unlit-02.jpg",
    ),
    DemoTicketSpec(
        ticket_no="FT-DEMO-0002",
        region_code="ZZ-JS-01",
        point_code="SL-ZZ-JS-0003",
        asset_code="AST-ZZ-JS-0003-L1",
        fault_type="FIXTURE_DAMAGED",
        report_source="MANUAL_INSPECT",
        reporter_username="inspector1",
        reporter_role_code="INSPECTOR",
        title="[演示] 农业路双头灯具外壳锈蚀损伤待接单",
        description=(
            "[演示数据] 点位与图片的关联为模拟，使用远端测试集样例 damaged-01.jpg（未经模型推理）："
            "日间照片可见双头灯具外壳边缘明显锈蚀损伤，仅凭照片无法判定电气绝缘安全，"
            "须维修员到场执行电气安全检查后处置；派工记录为本地演示模拟流程。"
        ),
        target_status="DISPATCHED",
        created_hours_ago=4,
        image_filename="damaged-01.jpg",
        technician_username="tech1",
        dispatched_hours_ago=0,
        dispatch_remark="[演示模拟] 按金水区灯具破损技能匹配指派维修员 tech1 到场复核处置",
    ),
    DemoTicketSpec(
        ticket_no="FT-DEMO-0003",
        region_code="ZZ-JS-01",
        point_code="SL-ZZ-JS-0002",
        asset_code="AST-ZZ-JS-0002-L1",
        fault_type="LAMP_OUT",
        report_source="MANUAL_INSPECT",
        reporter_username="inspector1",
        reporter_role_code="INSPECTOR",
        title="[演示] 中州大道双臂杆右侧疑似单侧灭灯维修中",
        description=(
            "[演示数据] 点位与图片的关联为模拟，使用远端测试集样例 lit-02.jpg"
            "（原始数据集同时标注亮灯与灭灯目标，"
            "未经模型推理）：画面左侧灯具正常亮灯（仅作正常照明参照，非故障），"
            "右侧臂灯看似未亮，已按本地演示模拟流程派单并由维修员接单到场核查。"
        ),
        target_status="IN_REPAIR",
        created_hours_ago=6,
        image_filename="lit-02.jpg",
        technician_username="tech2",
        dispatched_hours_ago=5,
        accepted_hours_ago=4,
        dispatch_remark="[演示模拟] 快速路双臂杆单侧疑似灭灯特急工单指派维修员 tech2",
    ),
    DemoTicketSpec(
        ticket_no="FT-DEMO-0004",
        region_code="ZZ-JS-01",
        point_code="SL-ZZ-JS-0004",
        asset_code="AST-ZZ-JS-0004-L1",
        fault_type="FIXTURE_DAMAGED",
        report_source="MANUAL_INSPECT",
        reporter_username="inspector1",
        reporter_role_code="INSPECTOR",
        title="[演示] 纬五路支路灯壳紧固件修复待验收",
        description=(
            "[演示模拟] 用于演示完整派工、电气安全检查、耗材登记与巡查员待验收流转；"
            "无同杆维修前后实拍照片。"
        ),
        target_status="PENDING_ACCEPTANCE",
        created_hours_ago=10,
        technician_username="tech1",
        dispatched_hours_ago=9,
        accepted_hours_ago=8,
        completed_hours_ago=5,
        dispatch_remark="[演示模拟] 支路灯具外观紧固维护派工",
        safety_note="[演示模拟] 现场断电挂牌、验电为零、绝缘与接地复核合格并规范佩戴护具。",
        root_cause="[演示模拟] 灯壳防松螺栓老化松动",
        repair_summary="[演示模拟] 断电复核后更换防腐蚀灯壳紧固件并重新密封，现待巡查员验收。",
        materials=(
            _DemoMaterialSpec(
                material_code="MAT-DEMO-BOLT-01",
                material_name="[演示] 不锈钢防松紧固件套装",
                quantity=Decimal("1.00"),
                unit="SET",
                unit_price=Decimal("18.50"),
            ),
        ),
    ),
    DemoTicketSpec(
        ticket_no="FT-DEMO-0005",
        region_code="ZZ-ZD-01",
        point_code="SL-ZZ-ZD-0001",
        asset_code="AST-ZZ-ZD-0001-L1",
        fault_type="LAMP_OUT",
        report_source="MANUAL_ADMIN",
        reporter_username="admin",
        reporter_role_code="ADMIN",
        title="[演示] 商务内环路支路光源更换已闭环",
        description=(
            "[演示模拟] 郑东新区已闭环演示工单，经真实状态机生成派工、维修、耗材与验收闭环记录；"
            "无同杆维修前后实拍照片。"
        ),
        target_status="CLOSED",
        created_hours_ago=18,
        technician_username="tech2",
        dispatched_hours_ago=17,
        accepted_hours_ago=16,
        completed_hours_ago=13,
        closed_hours_ago=11,
        dispatch_remark="[演示模拟] 郑东新区支路灭灯维护派工",
        safety_note="[演示模拟] 现场已执行断电、验电、绝缘与接地检查并全程穿戴绝缘护具。",
        root_cause="[演示模拟] LED 驱动电源失效",
        repair_summary="[演示模拟] 更换同规格 80W LED 驱动模块并通电复测亮灯正常。",
        materials=(
            _DemoMaterialSpec(
                material_code="MAT-DEMO-DRV-80W",
                material_name="[演示] 80W LED 防水驱动电源",
                quantity=Decimal("1.00"),
                unit="PCS",
                unit_price=Decimal("95.00"),
            ),
        ),
        acceptance_username="admin",
        acceptance_role_code="ADMIN",
        acceptance_comment="[演示模拟] 验收通过并归档，无同杆实拍图。",
    ),
)

_ALL_SAFETY_CHECKED = SafetyChecklistIn(
    power_isolated=True,
    voltage_verified_zero=True,
    insulation_intact=True,
    grounding_connected=True,
    ppe_worn=True,
)


def resolve_demo_assets_dir(explicit_dir: Path | None = None) -> Path:
    """解析图片目录：显式参数、环境变量、当前目录、仓根、容器目录。"""
    if explicit_dir is not None:
        resolved = explicit_dir.resolve()
        if not resolved.is_dir():
            raise FileNotFoundError(f"Demo assets directory not found: {resolved}")
        return resolved

    settings_dir = get_settings().demo_assets_dir
    if settings_dir is not None:
        resolved = settings_dir.resolve()
        if not resolved.is_dir():
            raise FileNotFoundError(f"Configured DEMO_ASSETS_DIR directory not found: {resolved}")
        return resolved

    candidates: list[Path] = [Path.cwd() / "assets" / "demo"]
    file_parents = Path(__file__).resolve().parents
    if len(file_parents) > 4:
        candidates.append(file_parents[4] / "assets" / "demo")
    candidates.append(Path("/app/assets/demo"))

    checked: list[str] = []
    for candidate in candidates:
        resolved = candidate.resolve()
        checked.append(str(resolved))
        if resolved.is_dir():
            return resolved

    raise FileNotFoundError(
        "Demo assets directory 'assets/demo' not found; searched: " + ", ".join(checked)
    )


def _load_validated_demo_image(
    assets_dir: Path,
    filename: str,
    *,
    max_upload_bytes: int,
) -> ValidatedMediaFile:
    source_path = (assets_dir / filename).resolve()
    if not source_path.is_relative_to(assets_dir.resolve()) or not source_path.is_file():
        raise FileNotFoundError(f"Demo image asset not found: {source_path}")
    raw_bytes = source_path.read_bytes()
    return validate_and_normalize_image(
        raw_bytes,
        filename=filename,
        content_type="image/jpeg",
        max_bytes=max_upload_bytes,
    )


def _write_atomic_exclusive(
    target: Path,
    content: bytes,
    *,
    expected_sha256: str,
) -> bool:
    """以无覆盖原子方式落盘字节；若目标已存在则校验摘要且绝不覆盖。

    返回值：`True` 表示本次调用新建了 `target`；`False` 表示目标已存在且摘要一致。
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=target.parent,
            prefix=".tmp-seed-",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(content)
            handle.flush()
        os.chmod(tmp_path, 0o644)
        try:
            os.link(tmp_path, target)
            return True
        except FileExistsError:
            actual_sha = hashlib.sha256(target.read_bytes()).hexdigest()
            if actual_sha != expected_sha256:
                raise RuntimeError(
                    f"Existing demo evidence file checksum mismatch at {target}: "
                    f"expected {expected_sha256}, got {actual_sha}"
                ) from None
            return False
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def _save_new_demo_media(
    validated: ValidatedMediaFile,
    upload_dir: Path,
    *,
    now: datetime,
) -> tuple[str, bool]:
    """按归一化内容摘要生成路径，返回路径及是否新建文件。"""
    ext = validated.ext.lstrip(".").lower()
    rel_path = f"demo/{validated.sha256}.{ext}"
    target, _ = resolve_evidence_paths(rel_path, None, upload_dir)
    created = _write_atomic_exclusive(target, validated.content, expected_sha256=validated.sha256)
    return rel_path, created


def _repair_existing_evidence_file(
    ev: FaultEvidence,
    validated: ValidatedMediaFile,
    upload_dir: Path,
) -> bool:
    """仅当已提交证据的磁盘文件缺失时原子补齐；绝不覆盖已存在文件。"""
    raw_path, _ = resolve_evidence_paths(ev.storage_path, None, upload_dir)
    if raw_path.is_file():
        return False
    return _write_atomic_exclusive(raw_path, validated.content, expected_sha256=validated.sha256)


async def _find_active_duplicate_ticket(
    session: AsyncSession,
    *,
    lighting_point_id: int,
    fault_type: str,
) -> FaultTicket | None:
    rows = await session.scalars(
        select(FaultTicket).where(
            FaultTicket.lighting_point_id == lighting_point_id,
            FaultTicket.fault_type == fault_type,
            FaultTicket.status.notin_(("CLOSED", "CANCELLED")),
        )
    )
    return rows.first()


async def seed_demo_scenarios(
    session: AsyncSession,
    *,
    regions: Mapping[str, MaintenanceRegion],
    accounts: Mapping[str, Account],
    scopes: Mapping[tuple[str, str, str], ScopeAuthorization],
    points: dict[str, LightingPoint],
    assets: dict[str, FacilityAsset],
    upload_dir: Path | None = None,
    demo_assets_dir: Path | None = None,
    now: datetime | None = None,
) -> dict[str, int]:
    """幂等写入真实图片演示点位、资产、工单、证据与模拟业务闭环。

    调用前须已处于外层 PostgreSQL 事务且持有 `seed_demo_data` 的事务级咨询锁。
    """
    settings = get_settings()
    resolved_upload_dir = (upload_dir or settings.upload_dir).resolve()
    resolved_assets_dir = resolve_demo_assets_dir(demo_assets_dir)
    base_now = ensure_utc(now or datetime.now(UTC))

    # 预先加载并校验所有引用的真实图片，缺失或损坏时在任何写盘前快速失败
    validated_images: dict[str, ValidatedMediaFile] = {}
    for spec in DEMO_TICKET_SPECS:
        if spec.image_filename is not None and spec.image_filename not in validated_images:
            validated_images[spec.image_filename] = _load_validated_demo_image(
                resolved_assets_dir,
                spec.image_filename,
                max_upload_bytes=settings.max_upload_size_bytes,
            )

    counts = {
        "points": 0,
        "assets": 0,
        "tickets": 0,
        "evidences": 0,
        "dispatches": 0,
        "repairs": 0,
        "acceptances": 0,
        "files_written": 0,
    }
    # 回滚时不删除文件，避免与其他事务或外部引用发生竞态。

    try:
        # 1. 演示补充照明点位与设施资产（幂等按编码查重）
        for pspec in _EXTRA_DEMO_POINTS:
            pt = points.get(pspec.point_code)
            if pt is None:
                pt = await session.scalar(
                    select(LightingPoint).where(LightingPoint.point_code == pspec.point_code)
                )
            if pt is None:
                pt = LightingPoint(
                    point_code=pspec.point_code,
                    region_id=regions[pspec.region_code].id,
                    name=pspec.name,
                    road_name=pspec.road_name,
                    road_level=pspec.road_level,
                    longitude=pspec.longitude,
                    latitude=pspec.latitude,
                    lamp_count=pspec.lamp_count,
                    power_supply_type="GRID",
                    status="IN_SERVICE",
                )
                session.add(pt)
                await session.flush()
                counts["points"] += 1
            points[pspec.point_code] = pt

        for aspec in _EXTRA_DEMO_ASSETS:
            asset = assets.get(aspec.asset_code)
            if asset is None:
                asset = await session.scalar(
                    select(FacilityAsset).where(FacilityAsset.asset_code == aspec.asset_code)
                )
            if asset is None:
                asset = FacilityAsset(
                    asset_code=aspec.asset_code,
                    lighting_point_id=points[aspec.point_code].id,
                    asset_type=aspec.asset_type,
                    name=aspec.name,
                    rated_power_w=aspec.rated_power_w,
                    importance=aspec.importance,
                    status="IN_SERVICE",
                )
                session.add(asset)
                await session.flush()
                counts["assets"] += 1
            assets[aspec.asset_code] = asset

        admin_acc = accounts["admin"]

        # 2. 按真实领域服务流转创建或修复演示工单与证据
        for spec in DEMO_TICKET_SPECS:
            existing_ticket = await session.scalar(
                select(FaultTicket).where(FaultTicket.ticket_no == spec.ticket_no)
            )
            media = (
                validated_images[spec.image_filename] if spec.image_filename is not None else None
            )

            if existing_ticket is not None:
                # 已有工单严禁覆盖或重置状态；仅在对应已提交证据缺失磁盘文件时安全补齐
                if media is not None:
                    existing_ev = await session.scalar(
                        select(FaultEvidence).where(
                            FaultEvidence.ticket_id == existing_ticket.id,
                            FaultEvidence.sha256 == media.sha256,
                        )
                    )
                    if existing_ev is not None:
                        repaired = _repair_existing_evidence_file(
                            existing_ev, media, resolved_upload_dir
                        )
                        if repaired:
                            counts["files_written"] += 1
                continue

            point = points[spec.point_code]
            asset = assets[spec.asset_code]

            # 若用户已在同点位同故障类型手工建有活跃工单，跳过该演示单以避免冲突或覆盖
            # （含最终闭环工单，因建单阶段先经由 PENDING_DISPATCH 活跃状态）
            active_dup = await _find_active_duplicate_ticket(
                session,
                lighting_point_id=point.id,
                fault_type=spec.fault_type,
            )
            if active_dup is not None:
                logger.warning(
                    "Skipping demo ticket %s because active ticket %s already occupies "
                    "point=%s fault_type=%s",
                    spec.ticket_no,
                    active_dup.ticket_no,
                    spec.point_code,
                    spec.fault_type,
                )
                continue

            created_at = base_now - timedelta(hours=spec.created_hours_ago)
            admin_scope = scopes.get(("admin", spec.region_code, "MANAGE"))
            min_ts = ensure_utc(admin_scope.valid_from) if admin_scope is not None else created_at
            if spec.technician_username is not None:
                tech_scope = scopes[(spec.technician_username, spec.region_code, "REPAIR")]
                min_ts = max(min_ts, ensure_utc(tech_scope.valid_from))
            if created_at < min_ts:
                created_at = min_ts
            reporter = accounts[spec.reporter_username]
            grade = await evaluate_ticket_grading(
                session,
                fault_type=spec.fault_type,
                road_level=point.road_level,
                asset_importance=asset.importance,
                safety_flag=False,
            )
            response_deadline_at, repair_deadline_at = await get_ticket_deadlines(
                session, confirmed_at=created_at
            )
            admin_ids = await list_region_admin_ids(session, point.region_id, now=created_at)

            try:
                async with session.begin_nested():
                    ticket, create_audits = await create_ticket_record(
                        session,
                        ticket_no=spec.ticket_no,
                        region_id=point.region_id,
                        lighting_point_id=point.id,
                        facility_asset_id=asset.id,
                        report_source=spec.report_source,
                        fault_type=spec.fault_type,
                        title=spec.title,
                        description=spec.description,
                        reporter_account_id=reporter.id,
                        initial_status="PENDING_DISPATCH",
                        priority=grade.priority,
                        grading_snapshot_json=grade.snapshot_json,
                        confirmed_by_inspector=True,
                        confirmed_by_inspector_id=reporter.id,
                        confirmed_at=created_at,
                        response_deadline_at=response_deadline_at,
                        repair_deadline_at=repair_deadline_at,
                        actor_username=reporter.username,
                        actor_role_code=spec.reporter_role_code,
                        action="TICKET_CREATED",
                        notify=[("TICKET_CONFIRMED", admin_ids)],
                        persist_audit=True,
                        now=created_at,
                    )
            except IntegrityError as exc:
                if not _is_active_duplicate_violation(exc):
                    raise
                logger.warning("Skipping demo ticket %s after concurrent conflict", spec.ticket_no)
                continue
            ticket.created_at = created_at
            _ = create_audits
            session.add(
                build_audit_entry(
                    action="TICKET_GRADED",
                    resource_type="FAULT_TICKET",
                    resource_id=ticket.id,
                    ticket_id=ticket.id,
                    actor_account_id=reporter.id,
                    actor_username=reporter.username,
                    actor_role_code=spec.reporter_role_code,
                    snapshot=grade.snapshot_json,
                )
            )
            counts["tickets"] += 1

            # 落盘并写入真实巡查图片证据（ai_result_json 必须为 SQL NULL，不伪造 AI 推理）
            if media is not None:
                rel_path, created = _save_new_demo_media(media, resolved_upload_dir, now=created_at)
                counts["files_written"] += int(created)

                session.add(
                    FaultEvidence(
                        ticket_id=ticket.id,
                        analysis_id=None,
                        evidence_type="INSPECTION_PHOTO",
                        media_mime=media.mime,
                        storage_path=rel_path,
                        file_size_bytes=media.size_bytes,
                        sha256=media.sha256,
                        image_width=media.width,
                        image_height=media.height,
                        ai_result_json=null(),
                        ai_is_baseline_mode=False,
                        uploaded_by_account_id=reporter.id,
                        captured_at=None,
                    )
                )
                await session.flush()
                counts["evidences"] += 1

            if spec.target_status == "PENDING_DISPATCH":
                continue

            # 3. 模拟派工（通过真实 dispatch_ticket 服务）
            assert spec.technician_username is not None
            assert spec.dispatched_hours_ago is not None
            tech_acc = accounts[spec.technician_username]
            repair_scope = scopes[(spec.technician_username, spec.region_code, "REPAIR")]
            dispatched_at = max(base_now - timedelta(hours=spec.dispatched_hours_ago), created_at)
            dispatch, ticket, dispatch_audits = await dispatch_ticket(
                session,
                ticket=ticket,
                payload=TicketDispatchIn(
                    technician_account_id=tech_acc.id,
                    scope_authorization_id=repair_scope.id,
                    dispatch_mode="MANUAL",
                    remark=spec.dispatch_remark,
                ),
                actor=admin_acc,
                actor_role_code="ADMIN",
                now=dispatched_at,
            )
            session.add_all(dispatch_audits)
            counts["dispatches"] += 1

            if spec.target_status == "DISPATCHED":
                continue

            # 4. 模拟维修员接单（通过真实 accept_dispatch 服务）
            assert spec.accepted_hours_ago is not None
            accepted_at = min(
                max(base_now - timedelta(hours=spec.accepted_hours_ago), dispatched_at),
                ensure_utc(dispatch.accept_deadline_at),
            )
            dispatch, ticket, accept_audits = await accept_dispatch(
                session,
                dispatch=dispatch,
                ticket=ticket,
                actor=tech_acc,
                actor_role_code="TECHNICIAN",
                now=accepted_at,
            )
            session.add_all(accept_audits)

            if spec.target_status == "IN_REPAIR":
                continue

            # 5. 模拟维修完工与电气安全检查六件套（通过真实 complete_dispatch 服务）
            assert spec.completed_hours_ago is not None
            assert spec.safety_note is not None
            assert spec.repair_summary is not None
            completed_at = max(base_now - timedelta(hours=spec.completed_hours_ago), accepted_at)
            arrived_at = min(accepted_at + timedelta(minutes=30), completed_at)
            repair_started_at = min(accepted_at + timedelta(hours=1), completed_at)
            dispatch, ticket, _repair_proc, _mats, complete_audits = await complete_dispatch(
                session,
                dispatch=dispatch,
                ticket=ticket,
                payload=CompleteRepairIn(
                    electrical_safety_checked=True,
                    safety_checklist=_ALL_SAFETY_CHECKED,
                    safety_note=spec.safety_note,
                    arrived_at=arrived_at,
                    root_cause=spec.root_cause,
                    repair_summary=spec.repair_summary,
                    repair_started_at=repair_started_at,
                    repair_finished_at=completed_at,
                    materials=[
                        MaterialItemIn(
                            material_code=m.material_code,
                            material_name=m.material_name,
                            quantity=m.quantity,
                            unit=m.unit,
                            unit_price=m.unit_price,
                        )
                        for m in spec.materials
                    ],
                ),
                actor=tech_acc,
                actor_role_code="TECHNICIAN",
                now=completed_at,
            )
            session.add_all(complete_audits)
            counts["repairs"] += 1

            if spec.target_status == "PENDING_ACCEPTANCE":
                continue

            # 6. 模拟验收通过闭环（通过真实 submit_acceptance 服务）
            assert spec.closed_hours_ago is not None
            assert spec.acceptance_username is not None
            assert spec.acceptance_role_code is not None
            closed_at = max(base_now - timedelta(hours=spec.closed_hours_ago), completed_at)
            acceptor = accounts[spec.acceptance_username]
            _acceptance, ticket, _rework, acceptance_audits = await submit_acceptance(
                session,
                ticket=ticket,
                payload=AcceptanceSubmitIn(
                    decision="APPROVED",
                    comment=spec.acceptance_comment,
                ),
                actor=acceptor,
                actor_role_code=spec.acceptance_role_code,
                now=closed_at,
            )
            session.add_all(acceptance_audits)
            counts["acceptances"] += 1

        await session.flush()
        return counts
    except Exception:
        logger.exception("Demo seed failed; unreferenced demo uploads are retained for retry")
        raise
