"""Create orphan-cleanup indexes concurrently and resume interrupted builds.

Revision ID: 0012_evidence_cleanup_indexes
Revises: 0011_ticket_operation_fences

Every same-named pre-existing index is verified against the full catalog
definition — owning table, uniqueness/primary/exclusion/predicate flags,
attribute counts, access method, and a server-rendered probe of the key —
before it is trusted, rebuilt, or dropped. Any mismatch aborts the
migration; nothing is mutated before every present index is verified.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, NamedTuple

import sqlalchemy as sa
from alembic import op
from sqlalchemy.engine import RowMapping

revision: str = "0012_evidence_cleanup_indexes"
down_revision: str | Sequence[str] | None = "0011_ticket_operation_fences"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "fault_evidences"
_PROBE_TABLE = "_m0012_probe_fault_evidences"


class _Index(NamedTuple):
    name: str
    expression: str  # CREATE INDEX key: plain column name or expression


_INDEXES: tuple[_Index, ...] = (
    _Index("ix_fault_evidences_analysis_id", "analysis_id"),
    _Index(
        "ix_fault_evidences_storage_path_md5",
        "md5(ltrim(regexp_replace(replace(storage_path, chr(92), '/'), "
        "'(/[.]?)+/', '/', 'g'), './'))",
    ),
    _Index(
        "ix_fault_evidences_annotated_image_url_md5",
        "md5(ltrim(regexp_replace(replace(ai_result_json->>'annotated_image_url', "
        "chr(92), '/'), '(/[.]?)+/', '/', 'g'), './'))",
    ),
)

# Throwaway pg_temp indexes let the running server itself deparse each
# expected key into canonical catalog form. pg_get_indexdef output differs
# from hand-written SQL (literals gain casts, operators gain parentheses),
# so probe comparison is version-proof where substring or hand-normalized
# matching would misidentify same-named indexes with different definitions.
_PROBE_INDEXES = {index.name: f"_m0012_probe_{i}" for i, index in enumerate(_INDEXES)}

_CATALOG_SQL = """
SELECT c.relname AS name,
       i.indisvalid AS is_valid,
       i.indrelid = (
           SELECT t.oid
           FROM pg_class t
           JOIN pg_namespace tn ON tn.oid = t.relnamespace
           WHERE tn.nspname = current_schema() AND t.relname = :table
       ) AS correct_table,
       i.indisunique AS is_unique,
       i.indisprimary AS is_primary,
       i.indisexclusion AS is_exclusion,
       i.indpred IS NULL AS no_predicate,
       i.indnatts AS natts,
       i.indnkeyatts AS nkeyatts,
       am.amname AS method,
       (i.indexprs IS NOT NULL) AS is_expression,
       pg_get_indexdef(i.indexrelid, 1, true) AS key_def,
       i.indclass AS indclass,
       i.indcollation AS indcollation,
       i.indoption AS indoption,
       pg_get_indexdef(i.indexrelid) AS full_def
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
JOIN pg_index i ON i.indexrelid = c.oid
JOIN pg_am am ON am.oid = c.relam
WHERE n.nspname = current_schema()
  AND c.relkind = 'i'
  AND c.relname IN (:name0, :name1, :name2)
"""

_PROBE_SQL = (
    "SELECT c.relname AS probe, (i.indexprs IS NOT NULL) AS is_expression, "
    "pg_get_indexdef(i.indexrelid, 1, true) AS key_def, "
    "i.indclass AS indclass, "
    "i.indcollation AS indcollation, i.indoption AS indoption "
    "FROM pg_class c JOIN pg_index i ON i.indexrelid = c.oid "
    "WHERE i.indexrelid IN ("
    + ", ".join(
        f"to_regclass('pg_temp.{_PROBE_INDEXES[index.name]}')"
        for index in _INDEXES
    )
    + ")"
)


def _signature(row: RowMapping) -> tuple[Any, ...]:
    """The catalog-level identity of a single-key index definition.

    indkey's physical attnum is deliberately absent: a LIKE-cloned probe
    table collapses dropped-column attnum holes, so the same logical column
    can carry different attnums across the two tables. The de-parsed key_def
    (attname or expression) plus is_expression covers the key reference
    semantically without depending on physical layout.
    """
    return (
        row["is_expression"],
        row["key_def"],
        row["indclass"],
        row["indcollation"],
        row["indoption"],
    )


def _catalog_rows() -> dict[str, RowMapping]:
    rows = (
        op.get_bind()
        .execute(
            sa.text(_CATALOG_SQL),
            {
                "table": _TABLE,
                "name0": _INDEXES[0].name,
                "name1": _INDEXES[1].name,
                "name2": _INDEXES[2].name,
            },
        )
        .mappings()
        .all()
    )
    return {row["name"]: row for row in rows}


def _probe_signatures() -> dict[str, tuple[Any, ...]]:
    """Render every expected key on a throwaway temp clone of the table.

    All probe DDL is pg_temp-qualified: an unqualified DROP could resolve to
    a same-named *permanent* table through search_path, and autocommit makes
    such a drop irreversible.
    """
    bind = op.get_bind()
    bind.execute(sa.text(f"DROP TABLE IF EXISTS pg_temp.{_PROBE_TABLE}"))
    bind.execute(
        sa.text(f"CREATE TEMP TABLE pg_temp.{_PROBE_TABLE} (LIKE {_TABLE})")
    )
    try:
        for index in _INDEXES:
            bind.execute(
                sa.text(
                    f"CREATE INDEX {_PROBE_INDEXES[index.name]} "
                    f"ON pg_temp.{_PROBE_TABLE} ({index.expression})"
                )
            )
        rows = bind.execute(sa.text(_PROBE_SQL)).mappings().all()
    finally:
        bind.execute(sa.text(f"DROP TABLE IF EXISTS pg_temp.{_PROBE_TABLE}"))
    probes = {row["probe"]: _signature(row) for row in rows}
    return {index.name: probes[_PROBE_INDEXES[index.name]] for index in _INDEXES}


def _index_states() -> dict[str, str]:
    """Return "missing" | "invalid" | "valid" per expected index.

    Raises RuntimeError when a same-named index fails verification — wrong
    table, wrong flags or shape, or a different key definition. Indexes are
    never silently dropped or rebuilt: only a fully verified definition may
    be treated as ours.
    """
    rows = _catalog_rows()
    states: dict[str, str] = {}
    pending: list[RowMapping] = []
    for index in _INDEXES:
        row = rows.get(index.name)
        if row is None:
            states[index.name] = "missing"
            continue
        if not row["correct_table"]:
            raise RuntimeError(
                f"Index {index.name} belongs to another table: {row['full_def']}"
            )
        if (
            row["is_unique"]
            or row["is_primary"]
            or row["is_exclusion"]
            or not row["no_predicate"]
            or row["natts"] != 1
            or row["nkeyatts"] != 1
            or row["method"] != "btree"
        ):
            raise RuntimeError(
                f"Index {index.name} has an unexpected definition: "
                f"{row['full_def']}"
            )
        pending.append(row)
    if pending:
        probes = _probe_signatures()
        for row in pending:
            if _signature(row) != probes[row["name"]]:
                raise RuntimeError(
                    f"Index {row['name']} has an unexpected definition: "
                    f"{row['full_def']}"
                )
            states[row["name"]] = "valid" if row["is_valid"] else "invalid"
    return states


def _create_index(index: _Index) -> None:
    op.create_index(
        index.name,
        _TABLE,
        [sa.text(index.expression)],
        postgresql_concurrently=True,
    )


def _drop_index(name: str) -> None:
    op.drop_index(
        name,
        table_name=_TABLE,
        if_exists=True,
        postgresql_concurrently=True,
    )


def upgrade() -> None:
    context = op.get_context()
    with context.autocommit_block():
        if context.as_sql:
            # Offline scripts cannot verify pre-existing indexes; emit
            # CREATE only so a same-name collision fails loudly for the
            # operator instead of silently dropping an unknown index.
            for index in _INDEXES:
                _create_index(index)
            return
        states = _index_states()
        for index in _INDEXES:
            state = states[index.name]
            if state == "valid":
                continue
            if state == "invalid":
                # A leftover INVALID build with a verified definition may
                # be safely dropped and rebuilt.
                _drop_index(index.name)
            _create_index(index)


def downgrade() -> None:
    context = op.get_context()
    if context.as_sql:
        raise RuntimeError(
            "Offline downgrade cannot verify pre-existing indexes; refusing "
            "to emit unverified DROP INDEX statements. Run the downgrade "
            "online or drop the indexes manually after verification."
        )
    with context.autocommit_block():
        states = _index_states()
        for index in reversed(_INDEXES):
            if states[index.name] != "missing":
                _drop_index(index.name)
