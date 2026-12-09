"""Add optional lighting point pole number.

Revision ID: 0006_point_pole_number
Revises: 0005_confirmation_actor
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0006_point_pole_number"
down_revision: str | Sequence[str] | None = "0005_confirmation_actor"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "lighting_points", sa.Column("pole_number", sa.String(64), nullable=True)
    )


def downgrade() -> None:
    op.execute("LOCK TABLE lighting_points IN ACCESS EXCLUSIVE MODE")
    op.execute(
        """
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM lighting_points WHERE pole_number IS NOT NULL) THEN
        """
        "        RAISE EXCEPTION 'Cannot downgrade: "
        "lighting_points.pole_number contains data';"
        """
            END IF;
        END $$
        """
    )
    op.drop_column("lighting_points", "pole_number")
