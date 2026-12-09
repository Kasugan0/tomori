"""定义运维台账和版本化业务规则的接口模式。

运维区域、照明点位与设施资产的更新模型均排除创建后不可变的编码及资产所属点位、
安装日期字段；点位输入约束经纬度与高度范围，并自动裁剪杆号首尾空白。

规则创建请求以字典接收载荷，由服务层按规则编码校验。规则更新请求可接收
rule_value 字段，规则响应包含版本和生效时间。
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Any

from pydantic import BaseModel, Field, StringConstraints

from tomori.schemas.common import (
    AssetImportance,
    AssetStatus,
    AssetType,
    LightingPointStatus,
    ORMModel,
    PowerSupplyType,
    RoadLevel,
    RuleCode,
)


class RegionCreateIn(BaseModel):
    """创建运维区域请求体。"""

    region_code: str = Field(min_length=1, max_length=32)
    name: str = Field(min_length=1, max_length=128)
    parent_region_id: int | None = Field(default=None, gt=0)
    level: int = Field(default=3, ge=1, le=3)
    boundary_geojson: dict[str, Any] | None = None
    description: str | None = Field(default=None, max_length=512)


class RegionUpdateIn(BaseModel):
    """更新运维区域请求体。"""

    name: str | None = Field(default=None, min_length=1, max_length=128)
    parent_region_id: int | None = Field(default=None, gt=0)
    level: int | None = Field(default=None, ge=1, le=3)
    boundary_geojson: dict[str, Any] | None = None
    description: str | None = Field(default=None, max_length=512)
    is_active: bool | None = None


class MaintenanceRegionOut(ORMModel):
    """运维区域响应模型。"""

    id: int
    region_code: str
    name: str
    parent_region_id: int | None = None
    level: int
    boundary_geojson: dict[str, Any] | None = None
    description: str | None = None
    is_active: bool
    created_at: datetime
    updated_at: datetime | None = None


PoleNumber = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)
]


class LightingPointCreateIn(BaseModel):
    """创建照明点位请求体。"""

    point_code: str = Field(min_length=1, max_length=64)
    pole_number: PoleNumber | None = None
    region_id: int = Field(gt=0)
    name: str = Field(min_length=1, max_length=128)
    road_name: str = Field(min_length=1, max_length=128)
    road_level: RoadLevel
    longitude: Decimal = Field(ge=Decimal("-180"), le=Decimal("180"))
    latitude: Decimal = Field(ge=Decimal("-90"), le=Decimal("90"))
    install_height_m: Decimal | None = Field(
        default=None, gt=Decimal("0"), le=Decimal("999.99")
    )
    lamp_count: int = Field(default=1, ge=1, le=32767)
    power_supply_type: PowerSupplyType = "GRID"
    description: str | None = Field(default=None, max_length=512)


class LightingPointUpdateIn(BaseModel):
    """更新照明点位请求体。"""

    region_id: int | None = Field(default=None, gt=0)
    pole_number: PoleNumber | None = None
    name: str | None = Field(default=None, min_length=1, max_length=128)
    road_name: str | None = Field(default=None, min_length=1, max_length=128)
    road_level: RoadLevel | None = None
    longitude: Decimal | None = Field(
        default=None, ge=Decimal("-180"), le=Decimal("180")
    )
    latitude: Decimal | None = Field(default=None, ge=Decimal("-90"), le=Decimal("90"))
    install_height_m: Decimal | None = Field(
        default=None, gt=Decimal("0"), le=Decimal("999.99")
    )
    lamp_count: int | None = Field(default=None, ge=1, le=32767)
    power_supply_type: PowerSupplyType | None = None
    status: LightingPointStatus | None = None
    description: str | None = Field(default=None, max_length=512)


class LightingPointOut(ORMModel):
    """照明点位响应模型。"""

    id: int
    point_code: str
    pole_number: str | None = None
    region_id: int
    region_name: str | None = None
    name: str
    road_name: str
    road_level: RoadLevel
    longitude: Decimal
    latitude: Decimal
    install_height_m: Decimal | None = None
    lamp_count: int
    power_supply_type: PowerSupplyType
    status: LightingPointStatus
    description: str | None = None
    created_at: datetime


class FacilityAssetCreateIn(BaseModel):
    """创建设施资产请求体。"""

    asset_code: str = Field(min_length=1, max_length=64)
    lighting_point_id: int = Field(gt=0)
    asset_type: AssetType
    name: str = Field(min_length=1, max_length=128)
    model_spec: str | None = Field(default=None, max_length=128)
    rated_power_w: Decimal | None = Field(
        default=None, ge=Decimal("0"), max_digits=8, decimal_places=2
    )
    importance: AssetImportance = "NORMAL"
    installed_at: date | None = None
    description: str | None = Field(default=None, max_length=512)


class FacilityAssetUpdateIn(BaseModel):
    """更新设施资产请求体。"""

    name: str | None = Field(default=None, min_length=1, max_length=128)
    asset_type: AssetType | None = None
    model_spec: str | None = Field(default=None, max_length=128)
    rated_power_w: Decimal | None = Field(
        default=None, ge=Decimal("0"), max_digits=8, decimal_places=2
    )
    importance: AssetImportance | None = None
    status: AssetStatus | None = None
    description: str | None = Field(default=None, max_length=512)


class FacilityAssetOut(ORMModel):
    """设施资产响应模型。"""

    id: int
    asset_code: str
    lighting_point_id: int
    point_code: str | None = None
    asset_type: AssetType
    name: str
    model_spec: str | None = None
    rated_power_w: Decimal | None = None
    importance: AssetImportance
    installed_at: date | None = None
    status: AssetStatus
    description: str | None = None
    created_at: datetime


class BusinessRuleCreateIn(BaseModel):
    """发布新版本业务规则请求体（POST /business-rules）。"""

    rule_code: RuleCode
    rule_value: dict[str, Any]
    description: str | None = Field(default=None, max_length=512)


class BusinessRulePatchIn(BaseModel):
    (
        "更新规则元信息请求体（显式接住 rule_value 供服务层抛出 "
        r"422 RULE_VALUE_IMMUTABLE）。"
    )

    is_active: bool | None = None
    description: str | None = Field(default=None, max_length=512)
    rule_value: Any = None


class BusinessRuleOut(ORMModel):
    """业务规则响应模型。"""

    id: int
    rule_code: RuleCode
    version: int
    rule_value: dict[str, Any]
    description: str | None = None
    is_active: bool
    effective_from: datetime
    created_by_account_id: int | None = None
    created_at: datetime


__all__ = [
    "BusinessRuleCreateIn",
    "BusinessRuleOut",
    "BusinessRulePatchIn",
    "FacilityAssetCreateIn",
    "FacilityAssetOut",
    "FacilityAssetUpdateIn",
    "LightingPointCreateIn",
    "LightingPointOut",
    "LightingPointUpdateIn",
    "MaintenanceRegionOut",
    "RegionCreateIn",
    "RegionUpdateIn",
]
