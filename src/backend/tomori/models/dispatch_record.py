"""映射故障单的历次派工、接单和完工记录。

每张故障单最多有一条待接单或已接单的派工记录，已接单或完工须记录接单时间，
拒单须提供原因和拒单时间。状态为 COMPLETED 当且仅当 `completed_at` 和
`completed_repair_id` 非空，且所关联维修过程须同属该派工、故障单与维修人员并
通过电气安全检查。
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Numeric,
    String,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from tomori.db.base import Base
from tomori.db.types import TZDateTime


class DispatchRecord(Base):
    """⑬ 派工记录表 ORM 模型（完整派工/改派历史，同票同时最多一条活跃派工）。"""

    __tablename__ = "dispatch_records"

    id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, autoincrement="ignore_fk"
    )
    ticket_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("fault_tickets.id", ondelete="RESTRICT"),
        nullable=False,
    )
    rework_order_id: Mapped[int | None] = mapped_column(
        BigInteger,
        ForeignKey("rework_orders.id"),
        nullable=True,
    )
    region_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    technician_account_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("accounts.id", ondelete="RESTRICT"),
        nullable=False,
    )
    scope_authorization_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("scope_authorizations.id", ondelete="RESTRICT"),
        nullable=False,
    )
    dispatched_by_account_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("accounts.id", ondelete="RESTRICT"),
        nullable=False,
    )
    dispatch_mode: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(
        String(24),
        nullable=False,
        default="PENDING_ACCEPT",
        server_default=text("'PENDING_ACCEPT'"),
    )
    recommend_score: Mapped[Decimal | None] = mapped_column(
        Numeric(6, 4), nullable=True
    )
    candidate_snapshot_json: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB,
        nullable=True,
    )
    dispatched_at: Mapped[datetime] = mapped_column(
        TZDateTime,
        nullable=False,
        server_default=text("now()"),
    )
    accept_deadline_at: Mapped[datetime] = mapped_column(TZDateTime, nullable=False)
    accepted_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    rejected_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    reject_reason: Mapped[str | None] = mapped_column(String(256), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    completed_repair_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    completion_marker: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    escalated_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    escalate_reason: Mapped[str | None] = mapped_column(String(256), nullable=True)
    cancelled_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TZDateTime,
        nullable=False,
        server_default=text("now()"),
    )

    __table_args__ = (
        ForeignKeyConstraint(
            [
                "completed_repair_id",
                "id",
                "ticket_id",
                "technician_account_id",
                "completion_marker",
            ],
            [
                "repair_processes.id",
                "repair_processes.dispatch_record_id",
                "repair_processes.ticket_id",
                "repair_processes.technician_account_id",
                "repair_processes.electrical_safety_checked",
            ],
            name="fk_dispatch_records_completed_repair_identity",
            onupdate="NO ACTION",
            ondelete="NO ACTION",
            deferrable=True,
            initially="DEFERRED",
            use_alter=True,
        ),
        CheckConstraint("completion_marker IS TRUE", name="completion_marker_true"),
        CheckConstraint(
            "(status = 'COMPLETED') = (completed_repair_id IS NOT NULL)",
            name="completed_repair_required",
        ),
        Index(
            "ix_dispatch_records_completed_repair_id",
            "completed_repair_id",
            postgresql_where=text("completed_repair_id IS NOT NULL"),
        ),
        CheckConstraint(
            "status IN ('PENDING_ACCEPT','ACCEPTED','REJECTED','TIMEOUT_REASSIGNED',"
            "'COMPLETED','ESCALATED','CANCELLED')",
            name="status_enum",
        ),
        CheckConstraint(
            "dispatch_mode IN ('MANUAL','AUTO_RECOMMENDED','REASSIGN')",
            name="dispatch_mode_enum",
        ),
        CheckConstraint(
            "recommend_score IS NULL OR recommend_score >= 0",
            name="recommend_score_range",
        ),
        CheckConstraint(
            "status <> 'REJECTED' OR (reject_reason IS NOT NULL "
            "AND rejected_at IS NOT NULL)",
            name="reject_reason_required",
        ),
        CheckConstraint(
            "status NOT IN ('ESCALATED','TIMEOUT_REASSIGNED') "
            "OR escalated_at IS NOT NULL",
            name="escalate_reason_required",
        ),
        CheckConstraint(
            "(status = 'COMPLETED') = (completed_at IS NOT NULL)",
            name="completed_at_required",
        ),
        CheckConstraint(
            "(status IN ('ACCEPTED','COMPLETED')) = (accepted_at IS NOT NULL)",
            name="accepted_at_required",
        ),
        Index(
            "uq_dispatch_records_active_ticket",
            "ticket_id",
            unique=True,
            postgresql_where=text("status IN ('PENDING_ACCEPT','ACCEPTED')"),
        ),
        Index(
            "ix_dispatch_records_technician_active",
            "technician_account_id",
            "status",
            "accept_deadline_at",
            postgresql_where=text("status IN ('PENDING_ACCEPT','ACCEPTED')"),
        ),
        Index(
            "ix_dispatch_records_ticket_id",
            "ticket_id",
            dispatched_at.desc(),
        ),
        Index(
            "ix_dispatch_records_region_id",
            "region_id",
            dispatched_at.desc(),
        ),
    )
