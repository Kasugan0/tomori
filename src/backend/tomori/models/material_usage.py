"""映射维修过程中使用的材料明细。

每次维修按材料编码唯一记录用量和单位，单位限于 PCS、M、KG 和 SET。用量必须大于
或等于零，单价可留空且填写时同样须大于或等于零。删除所属维修过程会级联清理明细，
所属故障单受外键保护。
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    ForeignKey,
    Index,
    Numeric,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from tomori.db.base import Base
from tomori.db.types import TZDateTime


class MaterialUsage(Base):
    """⑮ 材料使用表 ORM 模型（单次维修消耗的材料明细）。"""

    __tablename__ = "material_usages"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    repair_process_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("repair_processes.id", ondelete="CASCADE"),
        nullable=False,
    )
    ticket_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("fault_tickets.id", ondelete="RESTRICT"),
        nullable=False,
    )
    material_code: Mapped[str] = mapped_column(String(64), nullable=False)
    material_name: Mapped[str] = mapped_column(String(128), nullable=False)
    quantity: Mapped[Decimal] = mapped_column(Numeric(10, 3), nullable=False)
    unit: Mapped[str] = mapped_column(String(16), nullable=False)
    unit_price: Mapped[Decimal | None] = mapped_column(Numeric(12, 2), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TZDateTime,
        nullable=False,
        server_default=text("now()"),
    )

    __table_args__ = (
        CheckConstraint("quantity >= 0", name="quantity_non_negative"),
        CheckConstraint("unit IN ('PCS','M','KG','SET')", name="unit_enum"),
        CheckConstraint(
            "unit_price IS NULL OR unit_price >= 0",
            name="unit_price_non_negative",
        ),
        UniqueConstraint(
            "repair_process_id",
            "material_code",
            name="uq_material_usages_repair_code",
        ),
        Index("ix_material_usages_ticket_id", "ticket_id"),
    )
