"""Allow zero material quantities.

Revision ID: 0007_material_nonnegative
Revises: 0006_point_pole_number
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0007_material_nonnegative"
down_revision: str | Sequence[str] | None = "0006_point_pole_number"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_constraint(
        op.f("ck_material_usages_quantity_positive"), "material_usages", type_="check"
    )
    op.create_check_constraint(
        op.f("ck_material_usages_quantity_non_negative"),
        "material_usages",
        "quantity >= 0",
    )


def downgrade() -> None:
    op.execute("LOCK TABLE material_usages IN ACCESS EXCLUSIVE MODE")
    op.execute(
        """
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM material_usages WHERE quantity = 0) THEN
        """
        "        RAISE EXCEPTION 'Cannot downgrade: "
        "material_usages contains zero quantities';"
        """
            END IF;
        END $$
        """
    )
    op.drop_constraint(
        op.f("ck_material_usages_quantity_non_negative"),
        "material_usages",
        type_="check",
    )
    op.create_check_constraint(
        op.f("ck_material_usages_quantity_positive"), "material_usages", "quantity > 0"
    )
