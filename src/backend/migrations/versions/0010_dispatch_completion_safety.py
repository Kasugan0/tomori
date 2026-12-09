"""Bind completed dispatches to their matching safe repair.

Revision ID: 0010_dispatch_completion_safety
Revises: 0007_material_nonnegative
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0010_dispatch_completion_safety"
down_revision: str | Sequence[str] | None = "0007_material_nonnegative"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _lock_tables() -> None:
    op.execute("LOCK TABLE dispatch_records IN ACCESS EXCLUSIVE MODE")
    op.execute("LOCK TABLE repair_processes IN ACCESS EXCLUSIVE MODE")


def upgrade() -> None:
    _lock_tables()
    op.execute(
        """
        DO $$
        DECLARE
            invalid_id bigint;
            candidate_count bigint;
        BEGIN
            SELECT r.id INTO invalid_id
            FROM repair_processes r
            WHERE r.electrical_safety_checked IS TRUE AND NOT (
                (r.safety_checklist_json->>'power_isolated')::boolean IS TRUE
                AND (r.safety_checklist_json->>'voltage_verified_zero')::boolean IS TRUE
                AND (r.safety_checklist_json->>'insulation_intact')::boolean IS TRUE
                AND (r.safety_checklist_json->>'grounding_connected')::boolean IS TRUE
                AND (r.safety_checklist_json->>'ppe_worn')::boolean IS TRUE
                AND r.safety_note IS NOT NULL AND length(btrim(r.safety_note)) > 0
            )
            ORDER BY r.id LIMIT 1;
            IF FOUND THEN
        """
        "        RAISE EXCEPTION 'Cannot upgrade FR24: unsafe checked repair %', "
        "invalid_id;"
        """
            END IF;

            SELECT d.id, count(r.id) INTO invalid_id, candidate_count
            FROM dispatch_records d
            LEFT JOIN repair_processes r
                ON r.dispatch_record_id = d.id
                AND r.ticket_id = d.ticket_id
                AND r.technician_account_id = d.technician_account_id
                AND r.electrical_safety_checked IS TRUE
            WHERE d.status = 'COMPLETED'
            GROUP BY d.id HAVING count(r.id) <> 1
            ORDER BY d.id LIMIT 1;
            IF FOUND THEN
                RAISE EXCEPTION
        """
        "            'Cannot upgrade FR24: completed dispatch % "
        "has % matching safe repairs',"
        """
                    invalid_id, candidate_count;
            END IF;
        END $$
        """
    )
    op.add_column("dispatch_records", sa.Column("completed_repair_id", sa.BigInteger()))
    op.add_column(
        "dispatch_records",
        sa.Column(
            "completion_marker", sa.Boolean(), nullable=False, server_default=sa.true()
        ),
    )
    op.create_unique_constraint(
        "uq_repair_processes_completion_identity",
        "repair_processes",
        [
            "id",
            "dispatch_record_id",
            "ticket_id",
            "technician_account_id",
            "electrical_safety_checked",
        ],
    )
    op.execute(
        """
        UPDATE dispatch_records d SET completed_repair_id = r.id
        FROM repair_processes r
        WHERE d.status = 'COMPLETED'
            AND r.dispatch_record_id = d.id
            AND r.ticket_id = d.ticket_id
            AND r.technician_account_id = d.technician_account_id
            AND r.electrical_safety_checked IS TRUE
        """
    )
    op.create_check_constraint(
        op.f("ck_dispatch_records_completion_marker_true"),
        "dispatch_records",
        "completion_marker IS TRUE",
    )
    op.create_check_constraint(
        op.f("ck_dispatch_records_completed_repair_required"),
        "dispatch_records",
        "(status = 'COMPLETED') = (completed_repair_id IS NOT NULL)",
    )
    op.create_foreign_key(
        "fk_dispatch_records_completed_repair_identity",
        "dispatch_records",
        "repair_processes",
        [
            "completed_repair_id",
            "id",
            "ticket_id",
            "technician_account_id",
            "completion_marker",
        ],
        [
            "id",
            "dispatch_record_id",
            "ticket_id",
            "technician_account_id",
            "electrical_safety_checked",
        ],
        onupdate="NO ACTION",
        ondelete="NO ACTION",
        deferrable=True,
        initially="DEFERRED",
    )
    op.create_index(
        "ix_dispatch_records_completed_repair_id",
        "dispatch_records",
        ["completed_repair_id"],
        postgresql_where=sa.text("completed_repair_id IS NOT NULL"),
    )


def downgrade() -> None:
    _lock_tables()
    op.execute(
        """
        DO $$
        DECLARE
            invalid_id bigint;
        BEGIN
            SELECT d.id INTO invalid_id
            FROM dispatch_records d
            LEFT JOIN repair_processes r ON r.id = d.completed_repair_id
            WHERE d.completion_marker IS DISTINCT FROM TRUE
                OR ((d.status = 'COMPLETED') <> (d.completed_repair_id IS NOT NULL))
                OR (d.completed_repair_id IS NOT NULL AND (
                    r.id IS NULL
                    OR r.dispatch_record_id IS DISTINCT FROM d.id
                    OR r.ticket_id IS DISTINCT FROM d.ticket_id
                    OR r.technician_account_id IS DISTINCT FROM d.technician_account_id
                    OR r.electrical_safety_checked IS DISTINCT FROM TRUE
                ))
            ORDER BY d.id LIMIT 1;
            IF FOUND THEN
        """
        "        RAISE EXCEPTION 'Cannot downgrade FR24: "
        "inconsistent completion reference %',"
        """
                    invalid_id;
            END IF;
        END $$
        """
    )
    op.drop_constraint(
        "fk_dispatch_records_completed_repair_identity",
        "dispatch_records",
        type_="foreignkey",
    )
    op.drop_constraint(
        op.f("ck_dispatch_records_completed_repair_required"),
        "dispatch_records",
        type_="check",
    )
    op.drop_constraint(
        op.f("ck_dispatch_records_completion_marker_true"),
        "dispatch_records",
        type_="check",
    )
    op.drop_index(
        "ix_dispatch_records_completed_repair_id", table_name="dispatch_records"
    )
    op.drop_column("dispatch_records", "completed_repair_id")
    op.drop_column("dispatch_records", "completion_marker")
    op.drop_constraint(
        "uq_repair_processes_completion_identity", "repair_processes", type_="unique"
    )
