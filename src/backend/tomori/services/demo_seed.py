"""非生产环境真实图片演示场景播种（基础 `basic` 与丰富 `rich` 两档配置）。

设计边界：
- 仅在非生产、非 `APP_ENV=test` 环境默认执行（默认 `settings.seed_demo_profile = "rich"`）；
  `APP_ENV=test` 默认保持空工单基线以确保既有集成/E2E 回归不破，也可由 `include_scenarios=True`
  或显式 `profile="basic"|"rich"` 开启联调。
- 实景图片源自 `src/backend/assets/demo/`（远端 `merged_v8/images/test/` 精选样例），全部经
  `validate_and_normalize_image()` 校验与 EXIF 转正重编码后落盘，数据库 `sha256`/尺寸/大小
  严格对应归一化后的最终字节；绝不伪造模型推理结果（`ai_result_json = SQL NULL`），
  绝不把不同实景图伪称为同杆维修前后实拍，也不把正常亮灯样例硬标为故障。
- 新建证据采用内容摘要路径；失败保留文件供重试复用，默认不会自动清理。
- 已存在演示工单保留当前业务状态与用户修改，不覆盖重写；若已提交证据的磁盘文件缺失，
  以原子无覆盖方式补齐至其 `storage_path` 并校验 SHA256。
"""

from __future__ import annotations

import hashlib
import logging
import os
import stat
import uuid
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
from tomori.models.account_role import AccountRole
from tomori.models.facility_asset import FacilityAsset
from tomori.models.fault_evidence import FaultEvidence
from tomori.models.fault_ticket import FaultTicket
from tomori.models.lighting_point import LightingPoint
from tomori.models.maintenance_region import MaintenanceRegion
from tomori.models.role import Role
from tomori.models.scope_authorization import ScopeAuthorization
from tomori.schemas.common import AcceptanceDecision, FaultType, MaterialUnit, ReportSource
from tomori.schemas.dispatch import (
    CompleteRepairIn,
    MaterialItemIn,
    SafetyChecklistIn,
    TicketDispatchIn,
)
from tomori.schemas.operations import AcceptanceSubmitIn
from tomori.schemas.ticket import TicketCancelIn
from tomori.services.authorization import lock_actor_accounts
from tomori.services.dispatch import (
    SeedDispatchLocks,
    accept_dispatch,
    complete_dispatch,
    dispatch_ticket,
)
from tomori.services.grading import evaluate_ticket_grading
from tomori.services.media import (
    ValidatedMediaFile,
    cleanup_files,
    resolve_evidence_paths,
    validate_and_normalize_image,
)
from tomori.services.rework import submit_acceptance
from tomori.services.scope_locks import ScopeLocks, acquire_scope_locks
from tomori.services.sla import get_ticket_deadlines
from tomori.services.state_machine import (
    build_audit_entry,
    create_ticket_record,
    list_region_admin_ids,
)
from tomori.services.ticket_service import (
    _is_active_duplicate_violation,
    _lock_upload_files,
    cancel_ticket_flow,
)
from tomori.settings import get_settings

logger = logging.getLogger(__name__)

DemoSeedProfile = Literal["basic", "rich"]
_DemoEvidenceType = Literal["INSPECTION_PHOTO", "REPAIR_PHOTO", "ACCEPTANCE_PHOTO"]
_DemoTargetStage = Literal[
    "PENDING_DISPATCH",
    "DISPATCHED",
    "IN_REPAIR",
    "PENDING_ACCEPTANCE",
    "REWORK_PENDING_DISPATCH",
    "MANUAL_REVIEW",
    "CLOSED",
    "CANCELLED",
]

__all__ = [
    "BASIC_DEMO_TICKET_SPECS",
    "DEMO_TICKET_SPECS",
    "RICH_DEMO_TICKET_SPECS",
    "DemoSeedProfile",
    "DemoTicketSpec",
    "get_demo_ticket_specs",
    "normalize_demo_profile",
    "resolve_demo_assets_dir",
    "seed_demo_scenarios",
]


@dataclass(frozen=True, slots=True)
class _DemoRegionSpec:
    region_code: str
    name: str
    parent_region_code: str
    level: int
    description: str


@dataclass(frozen=True, slots=True)
class _DemoAccountSpec:
    username: str
    full_name: str
    role_code: Literal["ADMIN", "INSPECTOR", "TECHNICIAN"]
    skills: tuple[str, ...] = ()
    max_active_dispatch: int = 3


@dataclass(frozen=True, slots=True)
class _DemoScopeSpec:
    username: str
    region_code: str
    scope_type: Literal["INSPECT", "REPAIR", "MANAGE"]
    remark: str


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
class _DemoEvidenceSpec:
    filename: str
    evidence_type: _DemoEvidenceType = "INSPECTION_PHOTO"
    uploader_username: str | None = None


@dataclass(frozen=True, slots=True)
class _DemoOpenDispatchSpec:
    technician_username: str
    dispatched_hours_ago: int
    accepted_hours_ago: int | None = None
    dispatch_remark: str | None = None


@dataclass(frozen=True, slots=True)
class _DemoRepairRoundSpec:
    technician_username: str
    dispatched_hours_ago: int
    accepted_hours_ago: int
    completed_hours_ago: int
    dispatch_remark: str
    safety_note: str
    root_cause: str
    repair_summary: str
    materials: tuple[_DemoMaterialSpec, ...] = ()
    acceptance_decision: AcceptanceDecision | None = None
    acceptance_hours_ago: int | None = None
    acceptance_username: str | None = None
    acceptance_role_code: Literal["INSPECTOR"] | None = None
    acceptance_comment: str | None = None
    attach_acceptance_evidences: bool = False


@dataclass(frozen=True, slots=True)
class DemoTicketSpec:
    """单条演示工单定义（严格区分实景图片客观事实与模拟业务流）。"""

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
    safety_flag: bool = False
    evidences: tuple[_DemoEvidenceSpec, ...] = ()
    open_dispatch: _DemoOpenDispatchSpec | None = None
    completed_rounds: tuple[_DemoRepairRoundSpec, ...] = ()
    cancel_hours_ago: int | None = None
    cancel_reason: str | None = None
    expect_sla_overdue: bool = False


_RICH_EXTRA_REGIONS: tuple[_DemoRegionSpec, ...] = (
    _DemoRegionSpec(
        region_code="ZZ-GX-01",
        name="高新区维护片区",
        parent_region_code="ZZ-HQ-01",
        level=2,
        description="科学大道及高新产业园主支路公共照明片区",
    ),
    _DemoRegionSpec(
        region_code="ZZ-EQ-01",
        name="二七区维护片区",
        parent_region_code="ZZ-HQ-01",
        level=2,
        description="大学路及商圈主次干道公共照明维护片区",
    ),
)

_BASIC_EXTRA_ACCOUNTS: tuple[_DemoAccountSpec, ...] = (
    _DemoAccountSpec(
        username="inspector2",
        full_name="巡查员赵敏",
        role_code="INSPECTOR",
    ),
)

_RICH_EXTRA_ACCOUNTS: tuple[_DemoAccountSpec, ...] = (
    _DemoAccountSpec(
        username="inspector3",
        full_name="巡查员孙涛",
        role_code="INSPECTOR",
    ),
    _DemoAccountSpec(
        username="tech3",
        full_name="维修员刘洋",
        role_code="TECHNICIAN",
        skills=("LAMP_OUT", "FIXTURE_DAMAGED", "ELECTRIC_HAZARD", "OCCLUDED"),
        max_active_dispatch=4,
    ),
)

_BASIC_EXTRA_SCOPES: tuple[_DemoScopeSpec, ...] = (
    _DemoScopeSpec("inspector2", "ZZ-ZD-01", "INSPECT", "Demo acceptance inspect scope"),
)

_RICH_EXTRA_SCOPES: tuple[_DemoScopeSpec, ...] = (
    _DemoScopeSpec("admin", "ZZ-GX-01", "MANAGE", "Rich demo region manage scope"),
    _DemoScopeSpec("admin", "ZZ-EQ-01", "MANAGE", "Rich demo region manage scope"),
    _DemoScopeSpec("inspector2", "ZZ-GX-01", "INSPECT", "Rich demo inspect scope"),
    _DemoScopeSpec("inspector3", "ZZ-EQ-01", "INSPECT", "Rich demo inspect scope"),
    _DemoScopeSpec("inspector3", "ZZ-JS-01", "INSPECT", "Rich demo inspect scope"),
    _DemoScopeSpec("tech1", "ZZ-EQ-01", "REPAIR", "Rich demo repair scope"),
    _DemoScopeSpec("tech3", "ZZ-GX-01", "REPAIR", "Rich demo repair scope"),
    _DemoScopeSpec("tech3", "ZZ-EQ-01", "REPAIR", "Rich demo repair scope"),
    _DemoScopeSpec("tech3", "ZZ-ZD-01", "REPAIR", "Rich demo repair scope"),
)

_BASIC_EXTRA_POINTS: tuple[_DemoPointSpec, ...] = (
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

_RICH_EXTRA_POINTS: tuple[_DemoPointSpec, ...] = (
    _DemoPointSpec(
        point_code="SL-ZZ-ZD-0002",
        region_code="ZZ-ZD-01",
        name="金水东路东风南路东侧主路第12杆",
        road_name="金水东路",
        road_level="MAIN",
        longitude=Decimal("113.7582100"),
        latitude=Decimal("34.7704300"),
        lamp_count=2,
    ),
    _DemoPointSpec(
        point_code="SL-ZZ-ZD-0003",
        region_code="ZZ-ZD-01",
        name="农业东路如意西路支路第6杆",
        road_name="农业东路",
        road_level="BRANCH",
        longitude=Decimal("113.7426500"),
        latitude=Decimal("34.7831200"),
        lamp_count=1,
    ),
    _DemoPointSpec(
        point_code="SL-ZZ-GX-0001",
        region_code="ZZ-GX-01",
        name="科学大道瑞达路东侧快速路第4杆",
        road_name="科学大道",
        road_level="EXPRESS",
        longitude=Decimal("113.5512400"),
        latitude=Decimal("34.8194500"),
        lamp_count=2,
    ),
    _DemoPointSpec(
        point_code="SL-ZZ-GX-0002",
        region_code="ZZ-GX-01",
        name="瑞达路高新产业园主路第9杆",
        road_name="瑞达路",
        road_level="MAIN",
        longitude=Decimal("113.5638100"),
        latitude=Decimal("34.8110200"),
        lamp_count=2,
    ),
    _DemoPointSpec(
        point_code="SL-ZZ-GX-0003",
        region_code="ZZ-GX-01",
        name="莲花街西段园区支路第11杆",
        road_name="莲花街",
        road_level="BRANCH",
        longitude=Decimal("113.5419300"),
        latitude=Decimal("34.8256100"),
        lamp_count=1,
    ),
    _DemoPointSpec(
        point_code="SL-ZZ-EQ-0001",
        region_code="ZZ-EQ-01",
        name="大学南路政通路北侧主路第3杆",
        road_name="大学南路",
        road_level="MAIN",
        longitude=Decimal("113.6431200"),
        latitude=Decimal("34.7248800"),
        lamp_count=2,
    ),
    _DemoPointSpec(
        point_code="SL-ZZ-EQ-0002",
        region_code="ZZ-EQ-01",
        name="航海中路商圈支路第7杆",
        road_name="航海中路",
        road_level="BRANCH",
        longitude=Decimal("113.6518900"),
        latitude=Decimal("34.7185400"),
        lamp_count=2,
    ),
)

_BASIC_EXTRA_ASSETS: tuple[_DemoAssetSpec, ...] = (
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

_RICH_EXTRA_ASSETS: tuple[_DemoAssetSpec, ...] = (
    _DemoAssetSpec(
        asset_code="AST-ZZ-ZD-0002-P1",
        point_code="SL-ZZ-ZD-0002",
        asset_type="POLE",
        name="10m 热镀锌主路双臂灯杆",
        rated_power_w=Decimal("0.00"),
        importance="HIGH",
    ),
    _DemoAssetSpec(
        asset_code="AST-ZZ-ZD-0003-P1",
        point_code="SL-ZZ-ZD-0003",
        asset_type="POLE",
        name="8m 支路锥形照明灯杆",
        rated_power_w=Decimal("0.00"),
        importance="NORMAL",
    ),
    _DemoAssetSpec(
        asset_code="AST-ZZ-GX-0001-L1",
        point_code="SL-ZZ-GX-0001",
        asset_type="LUMINAIRE",
        name="200W LED 快速路高杆灯具",
        rated_power_w=Decimal("200.00"),
        importance="CRITICAL",
    ),
    _DemoAssetSpec(
        asset_code="AST-ZZ-GX-0002-P1",
        point_code="SL-ZZ-GX-0002",
        asset_type="POLE",
        name="10m 产业园主路灯杆及基座检修门",
        rated_power_w=Decimal("0.00"),
        importance="HIGH",
    ),
    _DemoAssetSpec(
        asset_code="AST-ZZ-GX-0003-L1",
        point_code="SL-ZZ-GX-0003",
        asset_type="LUMINAIRE",
        name="100W LED 园区支路灯具",
        rated_power_w=Decimal("100.00"),
        importance="NORMAL",
    ),
    _DemoAssetSpec(
        asset_code="AST-ZZ-EQ-0001-P1",
        point_code="SL-ZZ-EQ-0001",
        asset_type="POLE",
        name="10m 商圈主路照明灯杆基座与杆体",
        rated_power_w=Decimal("0.00"),
        importance="HIGH",
    ),
    _DemoAssetSpec(
        asset_code="AST-ZZ-EQ-0002-L1",
        point_code="SL-ZZ-EQ-0002",
        asset_type="LUMINAIRE",
        name="120W LED 商圈支路双头灯具",
        rated_power_w=Decimal("120.00"),
        importance="NORMAL",
    ),
)

BASIC_DEMO_TICKET_SPECS: tuple[DemoTicketSpec, ...] = (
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
        evidences=(_DemoEvidenceSpec(filename="unlit-02.jpg"),),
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
        evidences=(_DemoEvidenceSpec(filename="damaged-01.jpg"),),
        open_dispatch=_DemoOpenDispatchSpec(
            technician_username="tech1",
            dispatched_hours_ago=0,
            dispatch_remark="[演示模拟] 按金水区灯具破损技能匹配指派维修员 tech1 到场复核处置",
        ),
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
            "（原始数据集同时标注亮灯与灭灯目标，未经模型推理）："
            "画面左侧灯具正常亮灯（仅作正常照明参照，非故障），"
            "右侧臂灯看似未亮且画面较模糊，已按本地演示模拟流程派单并由维修员接单到场核查。"
        ),
        target_status="IN_REPAIR",
        created_hours_ago=6,
        evidences=(_DemoEvidenceSpec(filename="lit-02.jpg"),),
        open_dispatch=_DemoOpenDispatchSpec(
            technician_username="tech2",
            dispatched_hours_ago=5,
            accepted_hours_ago=4,
            dispatch_remark="[演示模拟] 快速路双臂杆单侧疑似灭灯特急工单指派维修员 tech2",
        ),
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
        completed_rounds=(
            _DemoRepairRoundSpec(
                technician_username="tech1",
                dispatched_hours_ago=9,
                accepted_hours_ago=8,
                completed_hours_ago=5,
                dispatch_remark="[演示模拟] 支路灯具外观紧固维护派工",
                safety_note="[演示模拟] 现场断电挂牌、验电为零、绝缘与接地复核合格并规范佩戴护具。",
                root_cause="[演示模拟] 灯壳防松螺栓老化松动",
                repair_summary="[演示模拟] 更换灯壳紧固件并重新密封，待巡查员验收。",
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
        completed_rounds=(
            _DemoRepairRoundSpec(
                technician_username="tech2",
                dispatched_hours_ago=17,
                accepted_hours_ago=16,
                completed_hours_ago=13,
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
                acceptance_decision="APPROVED",
                acceptance_hours_ago=11,
                acceptance_username="inspector2",
                acceptance_role_code="INSPECTOR",
                acceptance_comment="[演示模拟] 验收通过并归档，无同杆实拍图。",
            ),
        ),
    ),
)

_RICH_EXTRA_TICKET_SPECS: tuple[DemoTicketSpec, ...] = (
    DemoTicketSpec(
        ticket_no="FT-DEMO-0006",
        region_code="ZZ-GX-01",
        point_code="SL-ZZ-GX-0001",
        asset_code="AST-ZZ-GX-0001-L1",
        fault_type="LAMP_OUT",
        report_source="MANUAL_INSPECT",
        reporter_username="inspector2",
        reporter_role_code="INSPECTOR",
        title="[演示] 科学大道多灯路段局部疑似未亮临期SLA待派",
        description=(
            "[演示数据] 临期 SLA（剩余约 6 小时）与多图证据演示，点位关联均为模拟（未经模型推理）："
            "图 1 street-01.jpg 为夜间多灯路段远景与局部遮挡人工核验样例；"
            "图 2 lit-01.jpg 为夜间多灯正常亮灯参照样例（正常照明参照，不得标为故障）。"
        ),
        target_status="PENDING_DISPATCH",
        created_hours_ago=42,
        evidences=(
            _DemoEvidenceSpec(filename="street-01.jpg", evidence_type="INSPECTION_PHOTO"),
            _DemoEvidenceSpec(filename="lit-01.jpg", evidence_type="INSPECTION_PHOTO"),
        ),
    ),
    DemoTicketSpec(
        ticket_no="FT-DEMO-0007",
        region_code="ZZ-EQ-01",
        point_code="SL-ZZ-EQ-0001",
        asset_code="AST-ZZ-EQ-0001-P1",
        fault_type="FIXTURE_DAMAGED",
        report_source="MANUAL_INSPECT",
        reporter_username="inspector3",
        reporter_role_code="INSPECTOR",
        title="[演示] 大学南路灯杆基座外层破损与漆层剥落返修待派",
        description=(
            "[演示数据] 多图杆体缺陷与验收驳回演示，点位与流程均为模拟（未经模型推理）："
            "damaged-02.jpg 为日间杆基外层破损近景（不含灯头），"
            "damaged-03.jpg 为日间杆体表面漆层剥落近景（不代表电气故障）；"
            "首轮修复后巡查员驳回进入第 1 轮返修待派。"
        ),
        target_status="REWORK_PENDING_DISPATCH",
        created_hours_ago=26,
        evidences=(
            _DemoEvidenceSpec(filename="damaged-02.jpg", evidence_type="INSPECTION_PHOTO"),
            _DemoEvidenceSpec(filename="damaged-03.jpg", evidence_type="INSPECTION_PHOTO"),
        ),
        completed_rounds=(
            _DemoRepairRoundSpec(
                technician_username="tech3",
                dispatched_hours_ago=25,
                accepted_hours_ago=24,
                completed_hours_ago=20,
                dispatch_remark="[演示模拟] 二七区主路灯杆基座及表面漆层防腐修复派工",
                safety_note="[演示模拟] 已执行断电确认、验电为零、接地复核与现场围挡防护。",
                root_cause="[演示模拟] 杆基外层受潮磕碰破损伴随杆体表层漆面风化剥落",
                repair_summary="[演示模拟] 清理杆基涂层并涂漆，完成表观修复提交复验。",
                materials=(
                    _DemoMaterialSpec(
                        material_code="MAT-DEMO-COAT-01",
                        material_name="[演示] 户外金属防腐氟碳漆",
                        quantity=Decimal("2.50"),
                        unit="KG",
                        unit_price=Decimal("42.00"),
                    ),
                ),
                acceptance_decision="REJECTED",
                acceptance_hours_ago=16,
                acceptance_username="inspector3",
                acceptance_role_code="INSPECTOR",
                acceptance_comment=(
                    "[演示模拟] 现场复核发现杆基边缘密封压条仍有起皮且补漆覆盖不均，驳回进入返修。"
                ),
            ),
        ),
    ),
    DemoTicketSpec(
        ticket_no="FT-DEMO-0008",
        region_code="ZZ-ZD-01",
        point_code="SL-ZZ-ZD-0002",
        asset_code="AST-ZZ-ZD-0002-P1",
        fault_type="FIXTURE_DAMAGED",
        report_source="MANUAL_INSPECT",
        reporter_username="inspector2",
        reporter_role_code="INSPECTOR",
        title="[演示] 金水东路灯杆杆体大面积锈蚀超返修阈值人工复核",
        description=(
            "[演示数据] 超返修阈值（3 轮验收驳回 > 2 轮上限）强制人工复核演示，点位与流程均为模拟"
            "（未经模型推理）：使用日间杆体大面积锈蚀样例 damaged-06.jpg"
            "（画面标牌仅属原数据集采集环境，不代表本系统真实资产）。"
        ),
        target_status="MANUAL_REVIEW",
        created_hours_ago=38,
        evidences=(_DemoEvidenceSpec(filename="damaged-06.jpg", evidence_type="INSPECTION_PHOTO"),),
        completed_rounds=(
            _DemoRepairRoundSpec(
                technician_username="tech2",
                dispatched_hours_ago=37,
                accepted_hours_ago=36,
                completed_hours_ago=33,
                dispatch_remark="[演示模拟] 首轮派工处置杆体大面积锈蚀",
                safety_note="[演示模拟] 第 1 轮维修前已完成断电、验电为零与绝缘接地核查。",
                root_cause="[演示模拟] 杆体焊缝与表面防腐镀层大面积老化锈蚀",
                repair_summary="[演示模拟] 第 1 轮除锈打磨并补涂防锈底漆后提交验收。",
                materials=(
                    _DemoMaterialSpec(
                        material_code="MAT-DEMO-RUST-01",
                        material_name="[演示] 环氧富锌防锈底漆",
                        quantity=Decimal("1.50"),
                        unit="KG",
                        unit_price=Decimal("36.00"),
                    ),
                ),
                acceptance_decision="REJECTED",
                acceptance_hours_ago=31,
                acceptance_username="inspector2",
                acceptance_role_code="INSPECTOR",
                acceptance_comment="[演示模拟] 第 1 轮验收不合格：焊缝凹槽残锈未清净，退回返修。",
            ),
            _DemoRepairRoundSpec(
                technician_username="tech3",
                dispatched_hours_ago=30,
                accepted_hours_ago=29,
                completed_hours_ago=26,
                dispatch_remark="[演示模拟] 第 1 轮返修改派 tech3 深度除锈复涂",
                safety_note="[演示模拟] 第 2 轮维修前已完成断电、验电为零、绝缘与接地安全复核。",
                root_cause="[演示模拟] 杆体锈蚀渗透至夹层，表层补漆附着力不足",
                repair_summary="[演示模拟] 第 2 轮机械抛光除锈并加涂两道防腐面漆，申请复验。",
                materials=(
                    _DemoMaterialSpec(
                        material_code="MAT-DEMO-COAT-02",
                        material_name="[演示] 金属重防腐面漆",
                        quantity=Decimal("2.00"),
                        unit="KG",
                        unit_price=Decimal("48.00"),
                    ),
                ),
                acceptance_decision="REJECTED",
                acceptance_hours_ago=24,
                acceptance_username="inspector2",
                acceptance_role_code="INSPECTOR",
                acceptance_comment="[演示模拟] 第 2 轮验收不合格：检修门框仍有鼓包剥落，退回返修。",
            ),
            _DemoRepairRoundSpec(
                technician_username="tech2",
                dispatched_hours_ago=23,
                accepted_hours_ago=22,
                completed_hours_ago=19,
                dispatch_remark="[演示模拟] 第 2 轮返修再次派工检修门框与杆体接口",
                safety_note="[演示模拟] 第 3 轮维修前已完成断电挂牌、验电为零及护具穿戴核验。",
                root_cause="[演示模拟] 杆体局部腐蚀穿孔疑需评估整杆更换",
                repair_summary="[演示模拟] 第 3 轮完成检修门框加固与临时防腐封堵，提交验收。",
                materials=(
                    _DemoMaterialSpec(
                        material_code="MAT-DEMO-SEAL-01",
                        material_name="[演示] 户外耐候密封胶条",
                        quantity=Decimal("3.00"),
                        unit="M",
                        unit_price=Decimal("12.00"),
                    ),
                ),
                acceptance_decision="REJECTED",
                acceptance_hours_ago=17,
                acceptance_username="inspector2",
                acceptance_role_code="INSPECTOR",
                acceptance_comment=(
                    "[演示模拟] 第 3 轮复验不合格，需评估整杆更新，超阈值转人工复核。"
                ),
            ),
        ),
    ),
    DemoTicketSpec(
        ticket_no="FT-DEMO-0009",
        region_code="ZZ-GX-01",
        point_code="SL-ZZ-GX-0002",
        asset_code="AST-ZZ-GX-0002-P1",
        fault_type="ELECTRIC_HAZARD",
        report_source="MANUAL_INSPECT",
        reporter_username="inspector2",
        reporter_role_code="INSPECTOR",
        title="[演示] 瑞达路杆基外层破损伴电气隐患逾期SLA维修中",
        description=(
            "[演示数据] 逾期 48 小时法定 SLA 与 P1 特急电气隐患演示，点位、时序与 SLA 状态均为模拟"
            "（未经模型推理）：使用日间杆基外层破损近景样例 damaged-02.jpg（不含灯头），"
            "照片仅作外观演示参照，绝不替代现场断电验电与绝缘检测。"
        ),
        target_status="IN_REPAIR",
        created_hours_ago=60,
        safety_flag=True,
        evidences=(_DemoEvidenceSpec(filename="damaged-02.jpg", evidence_type="INSPECTION_PHOTO"),),
        open_dispatch=_DemoOpenDispatchSpec(
            technician_username="tech3",
            dispatched_hours_ago=58,
            accepted_hours_ago=56,
            dispatch_remark="[演示模拟] P1 电气隐患工单指派持电工资质维修员 tech3 紧急排查",
        ),
        expect_sla_overdue=True,
    ),
    DemoTicketSpec(
        ticket_no="FT-DEMO-0010",
        region_code="ZZ-EQ-01",
        point_code="SL-ZZ-EQ-0002",
        asset_code="AST-ZZ-EQ-0002-L1",
        fault_type="LAMP_OUT",
        report_source="MANUAL_INSPECT",
        reporter_username="inspector3",
        reporter_role_code="INSPECTOR",
        title="[演示] 航海中路支路灭灯经返修复验通过已闭环",
        description=(
            "[演示数据] 完整返修后复验闭环与多图（巡检照 + 模拟验收参照照）演示，点位与流程均为模拟"
            "（未经模型推理）：巡检照 unlit-02.jpg 为夜间未见发光模糊样例；"
            "验收参照照 lit-01.jpg 为正常亮灯参照，非同杆实拍，不得标为故障。"
        ),
        target_status="CLOSED",
        created_hours_ago=34,
        evidences=(
            _DemoEvidenceSpec(filename="unlit-02.jpg", evidence_type="INSPECTION_PHOTO"),
            _DemoEvidenceSpec(
                filename="lit-01.jpg",
                evidence_type="ACCEPTANCE_PHOTO",
                uploader_username="inspector3",
            ),
        ),
        completed_rounds=(
            _DemoRepairRoundSpec(
                technician_username="tech1",
                dispatched_hours_ago=33,
                accepted_hours_ago=32,
                completed_hours_ago=29,
                dispatch_remark="[演示模拟] 首轮派工排查航海中路支路灭灯",
                safety_note="[演示模拟] 首轮作业已完成断电、验电为零、绝缘与接地检查及护具穿戴。",
                root_cause="[演示模拟] 端子接线氧化虚接导致间歇熄灭",
                repair_summary="[演示模拟] 重新紧固灯杆接线盒端子并通电测试后提交验收。",
                materials=(
                    _DemoMaterialSpec(
                        material_code="MAT-DEMO-TERM-01",
                        material_name="[演示] 防水压线端子套装",
                        quantity=Decimal("2.00"),
                        unit="SET",
                        unit_price=Decimal("15.00"),
                    ),
                ),
                acceptance_decision="REJECTED",
                acceptance_hours_ago=27,
                acceptance_username="inspector3",
                acceptance_role_code="INSPECTOR",
                acceptance_comment="[演示模拟] 夜间巡查复测仍有频闪熄灭，驳回并要求更换驱动电源。",
            ),
            _DemoRepairRoundSpec(
                technician_username="tech3",
                dispatched_hours_ago=25,
                accepted_hours_ago=24,
                completed_hours_ago=20,
                dispatch_remark="[演示模拟] 返修派工 tech3 更换 120W 恒流驱动电源",
                safety_note="[演示模拟] 返修已完成断电挂牌、验电、绝缘接地复核与护具检查。",
                root_cause="[演示模拟] 恒流驱动电源电容鼓包导致带载保护",
                repair_summary="[演示模拟] 更换 120W 防水恒流驱动模块并持续通电监测 30 分钟稳定。",
                materials=(
                    _DemoMaterialSpec(
                        material_code="MAT-DEMO-DRV-120W",
                        material_name="[演示] 120W LED 恒流防水驱动电源",
                        quantity=Decimal("1.00"),
                        unit="PCS",
                        unit_price=Decimal("118.00"),
                    ),
                ),
                acceptance_decision="APPROVED",
                acceptance_hours_ago=18,
                acceptance_username="inspector3",
                acceptance_role_code="INSPECTOR",
                acceptance_comment=("[演示模拟] 复验通过（lit-01.jpg 为亮灯参照，非同杆实拍）。"),
                attach_acceptance_evidences=True,
            ),
        ),
    ),
    DemoTicketSpec(
        ticket_no="FT-DEMO-0011",
        region_code="ZZ-ZD-01",
        point_code="SL-ZZ-ZD-0003",
        asset_code="AST-ZZ-ZD-0003-P1",
        fault_type="OCCLUDED",
        report_source="MANUAL_INSPECT",
        reporter_username="inspector2",
        reporter_role_code="INSPECTOR",
        title="[演示] 农业东路远景遮挡误报已撤销",
        description=(
            "[演示数据] 巡查员现场核验撤销工单演示，点位关联为模拟（未经模型推理）："
            "使用远景多灯局部遮挡样例 street-01.jpg，经现场人工核验非照明设施故障后撤销。"
        ),
        target_status="CANCELLED",
        created_hours_ago=14,
        evidences=(_DemoEvidenceSpec(filename="street-01.jpg", evidence_type="INSPECTION_PHOTO"),),
        cancel_hours_ago=12,
        cancel_reason="[演示模拟] 现场复核确认为树影与视角遮挡，非设施故障，撤销。",
    ),
    DemoTicketSpec(
        ticket_no="FT-DEMO-0012",
        region_code="ZZ-GX-01",
        point_code="SL-ZZ-GX-0003",
        asset_code="AST-ZZ-GX-0003-L1",
        fault_type="LAMP_OUT",
        report_source="MANUAL_INSPECT",
        reporter_username="inspector2",
        reporter_role_code="INSPECTOR",
        title="[演示] 莲花街园区支路夜间局部疑似灭灯待接单",
        description=(
            "[演示数据] 高新区维修员待接单演示工单，点位与流程均为模拟（未经模型推理）："
            "使用夜间多灯局部疑似未亮远景样例 street-01.jpg，已由管理员指派 tech3 到场核查。"
        ),
        target_status="DISPATCHED",
        created_hours_ago=8,
        evidences=(_DemoEvidenceSpec(filename="street-01.jpg", evidence_type="INSPECTION_PHOTO"),),
        open_dispatch=_DemoOpenDispatchSpec(
            technician_username="tech3",
            dispatched_hours_ago=0,
            dispatch_remark="[演示模拟] 高新区支路夜间疑似灭灯指派 tech3 接单核查",
        ),
    ),
)

DEMO_TICKET_SPECS: tuple[DemoTicketSpec, ...] = BASIC_DEMO_TICKET_SPECS
RICH_DEMO_TICKET_SPECS: tuple[DemoTicketSpec, ...] = (
    *BASIC_DEMO_TICKET_SPECS,
    *_RICH_EXTRA_TICKET_SPECS,
)

_ALL_SAFETY_CHECKED = SafetyChecklistIn(
    power_isolated=True,
    voltage_verified_zero=True,
    insulation_intact=True,
    grounding_connected=True,
    ppe_worn=True,
)


def normalize_demo_profile(profile: str) -> DemoSeedProfile:
    """校验并规范化演示播种档位（仅允许 `basic` 或 `rich`）。"""
    normalized = profile.strip().lower()
    if normalized == "basic":
        return "basic"
    if normalized == "rich":
        return "rich"
    raise ValueError(f"Unsupported demo seed profile: {profile!r} (expected 'basic' or 'rich')")


def get_demo_ticket_specs(profile: DemoSeedProfile) -> tuple[DemoTicketSpec, ...]:
    """按档位返回对应演示工单规格元组。"""
    return RICH_DEMO_TICKET_SPECS if profile == "rich" else BASIC_DEMO_TICKET_SPECS


def resolve_demo_assets_dir(explicit_dir: Path | None = None) -> Path:
    """解析图片目录：显式参数、环境变量、当前目录、后端目录、容器目录。"""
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
    candidates.append(file_parents[2] / "assets" / "demo")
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
    """从 `assets_dir` 严格读取真实图片并经 `validate_and_normalize_image()` 规范化。"""
    src_path = (assets_dir / filename).resolve()
    if not src_path.is_relative_to(assets_dir.resolve()) or not src_path.is_file():
        raise FileNotFoundError(f"Demo asset image not found: {src_path}")
    raw_bytes = src_path.read_bytes()
    return validate_and_normalize_image(
        raw_bytes,
        filename=filename,
        max_bytes=max_upload_bytes,
    )


def _write_atomic_exclusive(target: Path, content: bytes, *, expected_sha256: str) -> bool:
    """无覆盖原子写盘：同摘要跳过，否则校验冲突。返回 True 仅表示本次新建了文件。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        candidate = target.parent / f".demo-tmp-{uuid.uuid4().hex}.tmp"

        def open_temporary(path: str, flags: int) -> int:
            nonlocal tmp_path
            fd = os.open(path, flags, 0o600)
            tmp_path = candidate
            return fd

        # Close explicitly so a close failure cannot replace an earlier write error.
        handle = open(candidate, "xb", opener=open_temporary)  # noqa: SIM115
        try:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
            written_stat = os.fstat(handle.fileno())
        except BaseException:
            try:
                handle.close()
            except BaseException:
                logger.exception("Failed to close demo temporary file %s", tmp_path)
            raise
        handle.close()
        try:
            os.link(candidate, target)
            created = True
        except FileExistsError:
            actual_sha = hashlib.sha256(target.read_bytes()).hexdigest()
            if actual_sha != expected_sha256:
                raise RuntimeError(
                    f"Existing demo media file checksum mismatch at {target}: "
                    f"expected {expected_sha256}, got {actual_sha}"
                ) from None
            created = False
    except BaseException:
        if tmp_path is not None:
            cleanup_files([tmp_path])
        raise
    try:
        candidate.unlink(missing_ok=True)
    except OSError:
        logger.exception("Failed to remove demo temporary file %s", candidate)
        if created:
            try:
                target_stat = target.lstat()
            except OSError:
                logger.exception("Cannot verify demo target for cleanup: %s", target)
            else:
                if stat.S_ISREG(target_stat.st_mode) and os.path.samestat(
                    written_stat, target_stat
                ):
                    cleanup_files([target])
                else:
                    logger.error("Demo target was replaced; retained during cleanup: %s", target)
        raise
    return created


def _save_new_demo_media(
    validated: ValidatedMediaFile,
    upload_dir: Path,
    *,
    now: datetime,
) -> tuple[str, bool]:
    """按归一化内容摘要生成路径，返回路径及是否新建文件。"""
    _ = now
    ext = validated.ext.lstrip(".").lower()
    rel_path = f"demo/{validated.sha256}.{ext}"
    target, _ = resolve_evidence_paths(rel_path, None, upload_dir)
    created = _write_atomic_exclusive(target, validated.content, expected_sha256=validated.sha256)
    return rel_path, created


def _repair_existing_evidence_file(
    ev: FaultEvidence,
    validated: ValidatedMediaFile | None,
    upload_dir: Path,
) -> bool:
    """已存在文件校验 SHA256，缺失时仅用摘要一致的素材补齐。"""
    raw_path, _ = resolve_evidence_paths(ev.storage_path, None, upload_dir)
    if raw_path.is_file():
        actual_sha = hashlib.sha256(raw_path.read_bytes()).hexdigest()
        if actual_sha != ev.sha256:
            raise RuntimeError(
                f"Existing demo evidence file checksum mismatch at {raw_path}: "
                f"expected {ev.sha256}, got {actual_sha}"
            )
        return False
    if validated is None or hashlib.sha256(validated.content).hexdigest() != ev.sha256:
        raise RuntimeError(
            f"Missing demo evidence cannot be repaired at {raw_path}: "
            f"no source matches historical SHA256 {ev.sha256}"
        )
    return _write_atomic_exclusive(raw_path, validated.content, expected_sha256=ev.sha256)


async def _repair_ticket_evidences(
    session: AsyncSession,
    ticket_id: int,
    images: Mapping[str, ValidatedMediaFile],
    upload_dir: Path,
) -> int:
    validated_by_sha = {media.sha256: media for media in images.values()}
    evidences = (
        await session.scalars(
            select(FaultEvidence)
            .where(FaultEvidence.ticket_id == ticket_id)
            .order_by(FaultEvidence.id)
        )
    ).all()
    return sum(
        _repair_existing_evidence_file(ev, validated_by_sha.get(ev.sha256), upload_dir)
        for ev in evidences
    )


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


def _get_scenario_identity_specs(
    profile: DemoSeedProfile,
) -> tuple[
    tuple[_DemoRegionSpec, ...],
    tuple[_DemoAccountSpec, ...],
    tuple[_DemoScopeSpec, ...],
]:
    if profile == "rich":
        return (
            _RICH_EXTRA_REGIONS,
            (*_BASIC_EXTRA_ACCOUNTS, *_RICH_EXTRA_ACCOUNTS),
            (*_BASIC_EXTRA_SCOPES, *_RICH_EXTRA_SCOPES),
        )
    return (), _BASIC_EXTRA_ACCOUNTS, _BASIC_EXTRA_SCOPES


async def _lock_demo_manifest(
    session: AsyncSession,
    *,
    usernames: set[str],
    region_codes: set[str],
    scope_specs: tuple[tuple[str, str, str], ...],
    profile: DemoSeedProfile | None,
) -> tuple[dict[str, Account], dict[str, MaintenanceRegion], ScopeLocks]:
    if profile is not None:
        extra_regions, extra_accounts, extra_scopes = _get_scenario_identity_specs(profile)
        usernames = usernames.union(spec.username for spec in extra_accounts)
        region_codes = region_codes.union(spec.region_code for spec in extra_regions)
        scope_specs += tuple(
            (spec.username, spec.region_code, spec.scope_type) for spec in extra_scopes
        )
        required_scopes = {
            key for ticket in get_demo_ticket_specs(profile) for key in _ticket_scope_keys(ticket)
        }
        if missing := required_scopes.difference(scope_specs):
            raise RuntimeError(f"演示场景缺少授权规格: {sorted(missing)}")

    account_rows = await session.execute(
        select(Account.username, Account.id).where(Account.username.in_(usernames))
    )
    account_ids = {name: account_id for name, account_id in account_rows.tuples()}
    region_rows = await session.execute(
        select(MaintenanceRegion.region_code, MaintenanceRegion.id).where(
            MaintenanceRegion.region_code.in_(region_codes)
        )
    )
    region_ids = {code: region_id for code, region_id in region_rows.tuples()}

    if profile is not None:
        await _lock_upload_files(session)
    await lock_actor_accounts(session, account_ids.values(), exclusive=False)
    existing_accounts = await session.scalars(
        select(Account)
        .where(Account.id.in_(account_ids.values()))
        .order_by(Account.id)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    )
    accounts = {account.username: account for account in existing_accounts}
    locks = await acquire_scope_locks(
        session,
        (
            ((account_ids[name], region_ids[code], scope_type), "exclusive")
            for name, code, scope_type in scope_specs
            if name in account_ids and code in region_ids
        ),
    )
    existing_regions = await session.scalars(
        select(MaintenanceRegion)
        .where(MaintenanceRegion.id.in_(region_ids.values()))
        .execution_options(populate_existing=True)
    )
    regions = {region.region_code: region for region in existing_regions}
    if account_ids != {name: account.id for name, account in accounts.items()}:
        raise RuntimeError("演示账号自然键在加锁期间变化")
    if region_ids != {code: region.id for code, region in regions.items()}:
        raise RuntimeError("演示区域自然键在加锁期间变化")
    return accounts, regions, locks


async def _ensure_scenario_identity_and_regions(
    session: AsyncSession,
    *,
    profile: DemoSeedProfile,
    regions: dict[str, MaintenanceRegion],
    accounts: dict[str, Account],
    roles: Mapping[str, Role],
    scopes: dict[tuple[str, str, str], ScopeAuthorization],
    scope_locks: ScopeLocks,
    scope_valid_from: datetime,
    now: datetime,
    counts: dict[str, int],
    new_account_ids: set[int],
    new_region_ids: set[int],
) -> None:
    from tomori.services.auth import (
        _ensure_demo_scope,
        _record_demo_entity,
        _require_demo_entity,
        hash_password,
        resolve_demo_role_passwords,
    )

    extra_regions, extra_accounts, extra_scopes = _get_scenario_identity_specs(profile)
    required_roles = tuple(dict.fromkeys(aspec.role_code for aspec in extra_accounts))
    demo_passwords = resolve_demo_role_passwords(required_roles=required_roles)

    for rspec in extra_regions:
        region = regions.get(rspec.region_code)
        if region is None:
            region = MaintenanceRegion(
                region_code=rspec.region_code,
                name=rspec.name,
                parent_region_id=regions[rspec.parent_region_code].id,
                level=rspec.level,
                description=rspec.description,
                is_active=True,
            )
            session.add(region)
            await session.flush()
            new_region_ids.add(region.id)
            _record_demo_entity(session, "MAINTENANCE_REGION", region.id, region.region_code)
            counts["regions"] += 1
        await _require_demo_entity(
            session, "MAINTENANCE_REGION", region.id, region.region_code, active=region.is_active
        )
        regions[rspec.region_code] = region

    for aspec in extra_accounts:
        acc = accounts.get(aspec.username)
        if acc is None:
            acc = Account(
                username=aspec.username,
                full_name=aspec.full_name,
                status="ACTIVE",
                skills=list(aspec.skills),
                max_active_dispatch=aspec.max_active_dispatch,
                token_version=1,
            )
            acc.password_hash = hash_password(demo_passwords[aspec.role_code])
            session.add(acc)
            await session.flush()
            new_account_ids.add(acc.id)
            _record_demo_entity(session, "ACCOUNT", acc.id, acc.username)
            counts["accounts"] += 1
        await _require_demo_entity(
            session, "ACCOUNT", acc.id, acc.username, active=acc.status == "ACTIVE"
        )
        if aspec.role_code not in roles:
            raise RuntimeError(f"演示角色不存在: {aspec.role_code}")
        existing_role = await session.scalar(
            select(AccountRole)
            .where(AccountRole.account_id == acc.id)
            .execution_options(populate_existing=True)
        )
        if existing_role is None:
            if acc.id not in new_account_ids:
                raise RuntimeError(f"演示账号角色缺失，拒绝自动补权: {aspec.username}")
            session.add(
                AccountRole(
                    account_id=acc.id, role_id=roles[aspec.role_code].id, granted_by_account_id=None
                )
            )
        elif existing_role.role_id != roles[aspec.role_code].id:
            raise RuntimeError(f"演示账号角色不匹配: {aspec.username}")
        accounts[aspec.username] = acc
    await session.flush()

    admin_acc = accounts["admin"]
    for sspec in extra_scopes:
        existing_scope, created = await _ensure_demo_scope(
            session,
            account=accounts[sspec.username],
            region=regions[sspec.region_code],
            scope_type=sspec.scope_type,
            scope_locks=scope_locks,
            valid_from=scope_valid_from,
            now=now,
            admin_id=admin_acc.id,
            remark=sspec.remark,
            new_account_ids=new_account_ids,
            new_region_ids=new_region_ids,
        )
        if created:
            counts["scopes"] += 1
        scopes[(sspec.username, sspec.region_code, sspec.scope_type)] = existing_scope


def _ticket_scope_keys(spec: DemoTicketSpec) -> list[tuple[str, str, str]]:
    scope_keys = [("admin", spec.region_code, "MANAGE")]
    if spec.reporter_role_code == "INSPECTOR":
        scope_keys.append((spec.reporter_username, spec.region_code, "INSPECT"))
    if spec.open_dispatch is not None:
        scope_keys.append((spec.open_dispatch.technician_username, spec.region_code, "REPAIR"))
    for rnd in spec.completed_rounds:
        scope_keys.append((rnd.technician_username, spec.region_code, "REPAIR"))
        if rnd.acceptance_username is not None and rnd.acceptance_role_code == "INSPECTOR":
            scope_keys.append((rnd.acceptance_username, spec.region_code, "INSPECT"))
    return scope_keys


async def _persist_demo_evidence(
    session: AsyncSession,
    *,
    ticket: FaultTicket,
    ev_spec: _DemoEvidenceSpec,
    media: ValidatedMediaFile,
    uploader: Account,
    upload_dir: Path,
    now: datetime,
    counts: dict[str, int],
) -> FaultEvidence:
    rel_path, created = _save_new_demo_media(media, upload_dir, now=now)
    counts["files_written"] += int(created)
    ev = FaultEvidence(
        ticket_id=ticket.id,
        analysis_id=None,
        evidence_type=ev_spec.evidence_type,
        media_mime=media.mime,
        storage_path=rel_path,
        file_size_bytes=media.size_bytes,
        sha256=media.sha256,
        image_width=media.width,
        image_height=media.height,
        ai_result_json=null(),
        ai_is_baseline_mode=False,
        uploaded_by_account_id=uploader.id,
        captured_at=None,
    )
    session.add(ev)
    await session.flush()
    counts["evidences"] += 1
    return ev


async def _run_completed_round(
    session: AsyncSession,
    *,
    ticket: FaultTicket,
    spec: DemoTicketSpec,
    rnd: _DemoRepairRoundSpec,
    admin_acc: Account,
    accounts: Mapping[str, Account],
    scopes: Mapping[tuple[str, str, str], ScopeAuthorization],
    acceptance_evidence_ids: list[int],
    dispatch_locks: SeedDispatchLocks,
    base_now: datetime,
    floor_ts: datetime,
    counts: dict[str, int],
) -> tuple[FaultTicket, datetime]:
    tech_acc = accounts[rnd.technician_username]
    repair_scope = scopes[(rnd.technician_username, spec.region_code, "REPAIR")]
    dispatched_at = max(base_now - timedelta(hours=rnd.dispatched_hours_ago), floor_ts)
    dispatch, ticket, dispatch_audits = await dispatch_ticket(
        session,
        ticket=ticket,
        payload=TicketDispatchIn(
            technician_account_id=tech_acc.id,
            scope_authorization_id=repair_scope.id,
            dispatch_mode="MANUAL",
            remark=rnd.dispatch_remark,
        ),
        actor=admin_acc,
        actor_role_code="ADMIN",
        now=dispatched_at,
        seed_locks=dispatch_locks,
    )
    session.add_all(dispatch_audits)
    counts["dispatches"] += 1

    accepted_at = min(
        max(base_now - timedelta(hours=rnd.accepted_hours_ago), dispatched_at),
        ensure_utc(dispatch.accept_deadline_at),
    )
    dispatch, ticket, accept_audits = await accept_dispatch(
        session,
        dispatch=dispatch,
        ticket=ticket,
        actor=tech_acc,
        actor_role_code="TECHNICIAN",
        now=accepted_at,
        seed_locks=dispatch_locks,
    )
    session.add_all(accept_audits)

    completed_at = max(base_now - timedelta(hours=rnd.completed_hours_ago), accepted_at)
    arrived_at = min(accepted_at + timedelta(minutes=30), completed_at)
    repair_started_at = min(accepted_at + timedelta(hours=1), completed_at)
    dispatch, ticket, _repair_proc, _mats, complete_audits = await complete_dispatch(
        session,
        dispatch=dispatch,
        ticket=ticket,
        payload=CompleteRepairIn(
            electrical_safety_checked=True,
            safety_checklist=_ALL_SAFETY_CHECKED,
            safety_note=rnd.safety_note,
            arrived_at=arrived_at,
            root_cause=rnd.root_cause,
            repair_summary=rnd.repair_summary,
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
                for m in rnd.materials
            ],
        ),
        actor=tech_acc,
        actor_role_code="TECHNICIAN",
        now=completed_at,
    )
    session.add_all(complete_audits)
    counts["repairs"] += 1
    next_floor = completed_at

    if rnd.acceptance_decision is not None:
        assert rnd.acceptance_hours_ago is not None
        assert rnd.acceptance_username is not None
        assert rnd.acceptance_role_code is not None
        accepted_review_at = max(base_now - timedelta(hours=rnd.acceptance_hours_ago), completed_at)
        acceptor = accounts[rnd.acceptance_username]
        evidence_ids = list(acceptance_evidence_ids) if rnd.attach_acceptance_evidences else []
        acceptance, ticket, _rework, acceptance_audits = await submit_acceptance(
            session,
            ticket=ticket,
            payload=AcceptanceSubmitIn(
                decision=rnd.acceptance_decision,
                comment=rnd.acceptance_comment,
                evidence_ids=evidence_ids,
            ),
            actor=acceptor,
            actor_role_code=rnd.acceptance_role_code,
            now=accepted_review_at,
        )
        session.add_all(acceptance_audits)
        counts["acceptances"] += 1
        if acceptance.decision == "REJECTED":
            counts["reworks"] += 1
        next_floor = accepted_review_at

    return ticket, next_floor


async def seed_demo_scenarios(
    session: AsyncSession,
    *,
    regions: dict[str, MaintenanceRegion],
    accounts: dict[str, Account],
    scopes: dict[tuple[str, str, str], ScopeAuthorization],
    points: dict[str, LightingPoint],
    assets: dict[str, FacilityAsset],
    scope_locks: ScopeLocks,
    roles: Mapping[str, Role] | None = None,
    new_account_ids: set[int] | None = None,
    new_region_ids: set[int] | None = None,
    profile: DemoSeedProfile = "basic",
    upload_dir: Path | None = None,
    demo_assets_dir: Path | None = None,
    now: datetime | None = None,
) -> dict[str, int]:
    """幂等写入真实图片演示区域、账号、授权、点位、资产、工单、证据与模拟业务闭环。

    由 `seed_demo_data` 在同一外层事务获取整批锁并传入刷新后的账号与区域。
    """
    from tomori.services.auth import _record_demo_entity, _require_demo_entity

    effective_profile = normalize_demo_profile(profile)
    ticket_specs = get_demo_ticket_specs(effective_profile)
    settings = get_settings()
    resolved_upload_dir = (upload_dir or settings.upload_dir).resolve()
    resolved_assets_dir = resolve_demo_assets_dir(demo_assets_dir)
    base_now = ensure_utc(now or datetime.now(UTC))
    scope_valid_from = base_now - timedelta(days=30)

    # 预先加载并校验当前档位引用的所有真实图片，缺失或损坏时在任何写盘前快速失败
    validated_images: dict[str, ValidatedMediaFile] = {}
    for spec in ticket_specs:
        for ev_spec in spec.evidences:
            if ev_spec.filename not in validated_images:
                validated_images[ev_spec.filename] = _load_validated_demo_image(
                    resolved_assets_dir,
                    ev_spec.filename,
                    max_upload_bytes=settings.max_upload_size_bytes,
                )

    counts = {
        "regions": 0,
        "accounts": 0,
        "scopes": 0,
        "points": 0,
        "assets": 0,
        "tickets": 0,
        "evidences": 0,
        "dispatches": 0,
        "repairs": 0,
        "acceptances": 0,
        "reworks": 0,
        "files_written": 0,
    }
    # 回滚时不删除文件，避免与其他事务或外部引用发生竞态。

    created_account_ids = new_account_ids if new_account_ids is not None else set()
    created_region_ids = new_region_ids if new_region_ids is not None else set()
    try:
        resolved_roles: Mapping[str, Role] = (
            roles
            if roles is not None
            else {r.code: r for r in (await session.scalars(select(Role))).all()}
        )
        await _ensure_scenario_identity_and_regions(
            session,
            profile=effective_profile,
            regions=regions,
            accounts=accounts,
            roles=resolved_roles,
            scopes=scopes,
            scope_locks=scope_locks,
            scope_valid_from=scope_valid_from,
            now=base_now,
            new_account_ids=created_account_ids,
            new_region_ids=created_region_ids,
            counts=counts,
        )

        dispatch_locks = SeedDispatchLocks(
            scope_locks=scope_locks,
            account_ids=frozenset(account.id for account in accounts.values()),
            new_scope_ids={
                (scope.account_id, scope.region_id, scope.scope_type): scope.id
                for scope in scopes.values()
                if scope.account_id in created_account_ids or scope.region_id in created_region_ids
            },
        )

        # 2. 演示补充照明点位与设施资产（幂等按编码查重）
        extra_points = (
            (*_BASIC_EXTRA_POINTS, *_RICH_EXTRA_POINTS)
            if effective_profile == "rich"
            else _BASIC_EXTRA_POINTS
        )
        for pspec in extra_points:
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
                _record_demo_entity(session, "LIGHTING_POINT", pt.id, pt.point_code)
                counts["points"] += 1
            await _require_demo_entity(session, "LIGHTING_POINT", pt.id, pt.point_code, active=True)
            if pt.region_id != regions[pspec.region_code].id:
                raise RuntimeError(f"演示点位所属区域不匹配: {pspec.point_code}")
            points[pspec.point_code] = pt

        extra_assets = (
            (*_BASIC_EXTRA_ASSETS, *_RICH_EXTRA_ASSETS)
            if effective_profile == "rich"
            else _BASIC_EXTRA_ASSETS
        )
        for aspec in extra_assets:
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
                _record_demo_entity(session, "FACILITY_ASSET", asset.id, asset.asset_code)
                counts["assets"] += 1
            await _require_demo_entity(
                session, "FACILITY_ASSET", asset.id, asset.asset_code, active=True
            )
            if asset.lighting_point_id != points[aspec.point_code].id:
                raise RuntimeError(f"演示资产所属点位不匹配: {aspec.asset_code}")
            assets[aspec.asset_code] = asset

        admin_acc = accounts["admin"]

        # 3. 按真实领域服务流转创建或修复演示工单与证据
        for spec in ticket_specs:
            existing_ticket = await session.scalar(
                select(FaultTicket).where(FaultTicket.ticket_no == spec.ticket_no)
            )

            if existing_ticket is not None:
                await _require_demo_entity(
                    session,
                    "FAULT_TICKET",
                    existing_ticket.id,
                    existing_ticket.ticket_no,
                    active=True,
                )
                expected_point = points[spec.point_code]
                if (
                    existing_ticket.lighting_point_id != expected_point.id
                    or existing_ticket.region_id != expected_point.region_id
                    or existing_ticket.facility_asset_id != assets[spec.asset_code].id
                    or existing_ticket.reporter_account_id != accounts[spec.reporter_username].id
                ):
                    raise RuntimeError(f"演示工单所属关系不匹配: {spec.ticket_no}")
                counts["files_written"] += await _repair_ticket_evidences(
                    session, existing_ticket.id, validated_images, resolved_upload_dir
                )
                continue

            point = points[spec.point_code]
            asset = assets[spec.asset_code]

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

            created_at = max(
                base_now - timedelta(hours=spec.created_hours_ago),
                *(ensure_utc(scopes[key].valid_from) for key in _ticket_scope_keys(spec)),
            )

            reporter = accounts[spec.reporter_username]
            grade = await evaluate_ticket_grading(
                session,
                fault_type=spec.fault_type,
                road_level=point.road_level,
                asset_importance=asset.importance,
                safety_flag=spec.safety_flag,
            )
            response_deadline_at, repair_deadline_at = await get_ticket_deadlines(
                session, confirmed_at=created_at
            )
            admin_ids = await list_region_admin_ids(session, point.region_id, now=created_at)

            try:
                async with session.begin_nested():
                    ticket, _create_audits = await create_ticket_record(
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
                raise RuntimeError(f"演示工单发生并发冲突: {spec.ticket_no}") from exc

            _record_demo_entity(session, "FAULT_TICKET", ticket.id, ticket.ticket_no)
            ticket.created_at = created_at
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

            # 落盘并写入真实静态图片证据（ai_result_json 严格 SQL NULL，不伪造 AI 推理）
            acceptance_evidence_ids: list[int] = []
            for ev_spec in spec.evidences:
                media = validated_images[ev_spec.filename]
                uploader = accounts[ev_spec.uploader_username or spec.reporter_username]
                ev_row = await _persist_demo_evidence(
                    session,
                    ticket=ticket,
                    ev_spec=ev_spec,
                    media=media,
                    uploader=uploader,
                    upload_dir=resolved_upload_dir,
                    now=created_at,
                    counts=counts,
                )
                if ev_spec.evidence_type == "ACCEPTANCE_PHOTO":
                    acceptance_evidence_ids.append(ev_row.id)

            floor_ts = created_at

            if spec.cancel_hours_ago is not None:
                assert spec.cancel_reason is not None
                cancelled_at = max(base_now - timedelta(hours=spec.cancel_hours_ago), floor_ts)
                ticket, cancel_audits = await cancel_ticket_flow(
                    session,
                    ticket=ticket,
                    payload=TicketCancelIn(cancel_reason=spec.cancel_reason),
                    actor=reporter,
                    actor_role_code=spec.reporter_role_code,
                    now=cancelled_at,
                )
                session.add_all(cancel_audits)
                floor_ts = cancelled_at

            for rnd in spec.completed_rounds:
                ticket, floor_ts = await _run_completed_round(
                    session,
                    ticket=ticket,
                    spec=spec,
                    rnd=rnd,
                    admin_acc=admin_acc,
                    accounts=accounts,
                    scopes=scopes,
                    acceptance_evidence_ids=acceptance_evidence_ids,
                    dispatch_locks=dispatch_locks,
                    base_now=base_now,
                    floor_ts=floor_ts,
                    counts=counts,
                )

            if spec.open_dispatch is not None:
                od = spec.open_dispatch
                tech_acc = accounts[od.technician_username]
                repair_scope = scopes[(od.technician_username, spec.region_code, "REPAIR")]
                dispatched_at = max(base_now - timedelta(hours=od.dispatched_hours_ago), floor_ts)
                dispatch, ticket, dispatch_audits = await dispatch_ticket(
                    session,
                    ticket=ticket,
                    payload=TicketDispatchIn(
                        technician_account_id=tech_acc.id,
                        scope_authorization_id=repair_scope.id,
                        dispatch_mode="MANUAL",
                        remark=od.dispatch_remark,
                    ),
                    actor=admin_acc,
                    actor_role_code="ADMIN",
                    now=dispatched_at,
                    seed_locks=dispatch_locks,
                )
                session.add_all(dispatch_audits)
                counts["dispatches"] += 1

                if od.accepted_hours_ago is not None:
                    accepted_at = min(
                        max(base_now - timedelta(hours=od.accepted_hours_ago), dispatched_at),
                        ensure_utc(dispatch.accept_deadline_at),
                    )
                    dispatch, ticket, accept_audits = await accept_dispatch(
                        session,
                        dispatch=dispatch,
                        ticket=ticket,
                        actor=tech_acc,
                        actor_role_code="TECHNICIAN",
                        now=accepted_at,
                        seed_locks=dispatch_locks,
                    )
                    session.add_all(accept_audits)

            if ticket.status != spec.target_status:
                raise RuntimeError(
                    f"Demo ticket {spec.ticket_no} ended in unexpected status "
                    f"{ticket.status!r} (expected {spec.target_status!r})"
                )

        await session.flush()
        return counts
    except Exception:
        logger.exception("Demo seed failed; unreferenced demo uploads are retained for retry")
        raise
