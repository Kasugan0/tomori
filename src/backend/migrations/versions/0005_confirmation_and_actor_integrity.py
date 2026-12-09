"""Preserve confirmation facts and restrict deletion of recorded decision actors.

Revision ID: 0005_confirmation_actor
Revises: 0004_business_rules_seed
Create Date: 2026-12-02
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0005_confirmation_actor"
down_revision: str | Sequence[str] | None = "0004_business_rules_seed"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CONFIRMATION_CHECK = "ck_fault_tickets_inspector_confirmation_serialized"
_ACTOR_FKS = (
    ("fault_tickets", "cancelled_by_account_id"),
    ("rework_orders", "manual_review_decided_by_account_id"),
)


def _replace_actor_fks(ondelete: str) -> None:
    for table, column in _ACTOR_FKS:
        name = f"fk_{table}_{column}_accounts"
        op.drop_constraint(name, table, type_="foreignkey")
        op.create_foreign_key(
            name, table, "accounts", [column], ["id"], ondelete=ondelete
        )


def upgrade() -> None:
    op.drop_constraint(op.f(_CONFIRMATION_CHECK), "fault_tickets", type_="check")
    op.create_check_constraint(
        op.f(_CONFIRMATION_CHECK),
        "fault_tickets",
        "(confirmed_by_inspector = false AND confirmed_by_inspector_id IS NULL "
        "AND confirmed_at IS NULL AND status IN ('AI_CANDIDATE_PENDING', 'CANCELLED')) "
        "OR (confirmed_by_inspector = true AND confirmed_by_inspector_id IS NOT NULL "
        "AND confirmed_at IS NOT NULL AND status <> 'AI_CANDIDATE_PENDING')",
    )
    # Only an explicit successful transition can establish that cancellation
    # skipped confirmation. Keep ambiguous rows unchanged and preserve the
    # original fields in an append-only repair audit.
    op.execute(
        """
        WITH proven AS (
            SELECT t.id, t.confirmed_by_inspector_id, t.confirmed_at
            FROM fault_tickets t
            WHERE t.status = 'CANCELLED'
              AND t.confirmed_by_inspector = true
              AND t.confirmed_at = t.cancelled_at
              AND EXISTS (
                  SELECT 1 FROM audit_logs a
                  WHERE a.ticket_id = t.id AND a.resource_type = 'FAULT_TICKET'
                    AND a.response_status >= 200 AND a.response_status < 300
        """
        "            AND a.business_snapshot_json->>'from_status' "
        "= 'AI_CANDIDATE_PENDING'"
        """
                    AND a.business_snapshot_json->>'to_status' = 'CANCELLED'
              )
              AND NOT EXISTS (
                  SELECT 1 FROM audit_logs a
                  WHERE a.ticket_id = t.id AND a.resource_type = 'FAULT_TICKET'
                    AND a.response_status >= 200 AND a.response_status < 300
        """
        "            AND a.business_snapshot_json->>'from_status' "
        "= 'AI_CANDIDATE_PENDING'"
        """
                    AND a.business_snapshot_json->>'to_status' <> 'CANCELLED'
              )
        ), corrected AS (
            UPDATE fault_tickets t
            SET confirmed_by_inspector = false,
                confirmed_by_inspector_id = NULL,
                confirmed_at = NULL
            FROM proven p WHERE t.id = p.id
            RETURNING t.id, p.confirmed_by_inspector_id, p.confirmed_at
        )
        INSERT INTO audit_logs (
            request_id, action, resource_type, resource_id, ticket_id,
            method, path, response_status, business_snapshot_json
        )
        SELECT '9ab26ab8-84bd-4cb5-a8c8-052bb689b80d'::uuid,
               'CONFIRMATION_FACT_CORRECTED', 'FAULT_TICKET', id, id,
               'PATCH', '/migrations/0005_confirmation_actor', 200,
               jsonb_build_object(
                   'migration', '0005_confirmation_actor',
                   'reason', 'audited_unconfirmed_candidate_cancellation',
                   'previous_confirmed_by_inspector', true,
                   'previous_confirmed_by_inspector_id', confirmed_by_inspector_id,
                   'previous_confirmed_at', confirmed_at,
                   'confirmed_by_inspector', false
               )
        FROM corrected
        """
    )
    _replace_actor_fks("RESTRICT")


def downgrade() -> None:
    # Restoring the former CHECK would require inventing a confirmation for these rows.
    op.execute(
        """
        DO $$ BEGIN
            IF EXISTS (
                SELECT 1 FROM fault_tickets
                WHERE status = 'CANCELLED' AND confirmed_by_inspector = false
            ) THEN
                RAISE EXCEPTION 'Cannot downgrade: cancelled unconfirmed tickets exist';
            END IF;
        END $$
        """
    )
    _replace_actor_fks("SET NULL")
    op.drop_constraint(op.f(_CONFIRMATION_CHECK), "fault_tickets", type_="check")
    op.create_check_constraint(
        op.f(_CONFIRMATION_CHECK),
        "fault_tickets",
        "(confirmed_by_inspector = false AND confirmed_by_inspector_id IS NULL "
        "AND confirmed_at IS NULL AND status = 'AI_CANDIDATE_PENDING') "
        "OR (confirmed_by_inspector = true AND confirmed_by_inspector_id IS NOT NULL "
        "AND confirmed_at IS NOT NULL AND status <> 'AI_CANDIDATE_PENDING')",
    )
