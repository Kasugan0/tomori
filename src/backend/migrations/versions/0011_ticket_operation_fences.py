"""Add persistent ticket operation fencing.

Revision ID: 0011_ticket_operation_fences
Revises: 0010_dispatch_completion_safety
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0011_ticket_operation_fences"
down_revision: str | Sequence[str] | None = "0010_dispatch_completion_safety"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "operation_epoch",
        sa.Column("id", sa.SmallInteger(), primary_key=True, autoincrement=False),
        sa.Column("epoch", sa.Uuid(), nullable=False),
        sa.CheckConstraint("id = 1", name=op.f("ck_operation_epoch_singleton")),
    )
    op.create_table(
        "ticket_operation_fences",
        sa.Column("epoch", sa.Uuid(), primary_key=True),
        sa.Column("owner_account_id", sa.BigInteger(), primary_key=True),
        sa.Column("ticket_id", sa.BigInteger(), primary_key=True),
        sa.Column("generation", sa.BigInteger(), nullable=False),
        sa.CheckConstraint(
            "generation >= 0", name=op.f("ck_ticket_operation_fences_generation")
        ),
    )
    op.execute("INSERT INTO operation_epoch (id, epoch) VALUES (1, gen_random_uuid())")


def downgrade() -> None:
    op.drop_table("ticket_operation_fences")
    op.drop_table("operation_epoch")
