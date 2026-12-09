"""Verify the cleanup indexes emitted by the migration and model metadata."""

from __future__ import annotations

import importlib.util
from io import StringIO
from pathlib import Path
from types import ModuleType
from typing import Any, cast
from unittest.mock import MagicMock

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import Table
from sqlalchemy.dialects import registry
from sqlalchemy.schema import CreateIndex
from tomori.models.fault_evidence import FaultEvidence

MIGRATION = (
    Path(__file__).resolve().parents[2]
    / "src/backend/migrations/versions/0012_evidence_cleanup_indexes.py"
)
EXPECTED = {
    "ix_fault_evidences_analysis_id": "analysis_id",
    "ix_fault_evidences_storage_path_md5": (
        "md5(ltrim(regexp_replace(replace(storage_path, chr(92), '/'), "
        "'(/[.]?)+/', '/', 'g'), './'))"
    ),
    "ix_fault_evidences_annotated_image_url_md5": (
        "md5(ltrim(regexp_replace(replace(ai_result_json->>'annotated_image_url', "
        "chr(92), '/'), '(/[.]?)+/', '/', 'g'), './'))"
    ),
}

# Probe signatures as _probe_signatures() would collect them from a live
# server. The deparsed key text only needs to be self-consistent here; the
# migration never compares it against hand-written SQL.
PROBE_SIGS = {
    "ix_fault_evidences_analysis_id": (
        False,
        "analysis_id",
        "2974",
        "0",
        "0",
    ),
    "ix_fault_evidences_storage_path_md5": (
        True,
        (
            "md5(ltrim(regexp_replace(replace(storage_path, chr(92), '/'::text), "
            "'(/[.]?)+/'::text, '/'::text, 'g'::text), './'::text))"
        ),
        "1979",
        "0",
        "0",
    ),
    "ix_fault_evidences_annotated_image_url_md5": (
        True,
        (
            "md5(ltrim(regexp_replace(replace((ai_result_json ->> "
            "'annotated_image_url'::text), chr(92), '/'::text), "
            "'(/[.]?)+/'::text, '/'::text, 'g'::text), './'::text))"
        ),
        "1979",
        "0",
        "0",
    ),
}


def _load_migration(name: str = "cleanup_index_migration") -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, MIGRATION)
    assert spec and spec.loader
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    return migration


def _result(rows: list[dict[str, Any]]) -> MagicMock:
    result = MagicMock()
    result.mappings.return_value.all.return_value = rows
    return result


def _catalog_row(
    name: str, signature: tuple[Any, ...], **overrides: Any
) -> dict[str, Any]:
    row = {
        "name": name,
        "is_valid": True,
        "correct_table": True,
        "is_unique": False,
        "is_primary": False,
        "is_exclusion": False,
        "no_predicate": True,
        "natts": 1,
        "nkeyatts": 1,
        "method": "btree",
        "is_expression": signature[0],
        "key_def": signature[1],
        "indclass": signature[2],
        "indcollation": signature[3],
        "indoption": signature[4],
        "full_def": (
            f"CREATE INDEX {name} ON public.fault_evidences "
            f"USING btree ({signature[1]})"
        ),
    }
    row.update(overrides)
    return row


def _probe_row(migration: Any, spec_name: str) -> dict[str, Any]:
    signature = PROBE_SIGS[spec_name]
    return {
        "probe": migration._PROBE_INDEXES[spec_name],
        "is_expression": signature[0],
        "key_def": signature[1],
        "indclass": signature[2],
        "indcollation": signature[3],
        "indoption": signature[4],
    }


def _bind(migration: Any, catalog_rows: list[dict[str, Any]]) -> MagicMock:
    """Mock migration.op online and queue execute() results for one run."""
    mock_op = MagicMock()
    mock_op.get_context.return_value.as_sql = False
    migration.op = mock_op
    mock_op.get_bind.return_value.execute.side_effect = [
        _result(catalog_rows),  # _CATALOG_SQL
        _result([]),  # probe DROP TABLE IF EXISTS
        _result([]),  # probe CREATE TEMP TABLE
        *(_result([]) for _ in EXPECTED),  # probe CREATE INDEX per spec
        _result([_probe_row(migration, name) for name in EXPECTED]),
        _result([]),  # probe DROP TABLE IF EXISTS (finally)
    ]
    return mock_op


def _matching_row(name: str, **overrides: Any) -> dict[str, Any]:
    return _catalog_row(name, PROBE_SIGS[name], **overrides)


def test_cleanup_index_migration_and_model_match() -> None:
    migration = _load_migration()
    assert migration.down_revision == "0011_ticket_operation_fences"
    output = StringIO()
    context = MigrationContext.configure(
        dialect_name="postgresql", opts={"as_sql": True, "output_buffer": output}
    )
    setattr(migration, "op", Operations(context))
    assert context.autocommit_block is not None
    migration.upgrade()
    upgrade = output.getvalue()
    table = cast(Table, FaultEvidence.__table__)
    indexes = {str(index.name): index for index in table.indexes}
    for name, expression in EXPECTED.items():
        statement = (
            f"CREATE INDEX CONCURRENTLY {name} ON fault_evidences ({expression})"
        )
        assert statement in upgrade
        dialect = registry.load("postgresql")()
        compiled = str(CreateIndex(indexes[name]).compile(dialect=dialect))
        assert compiled == statement.replace(" CONCURRENTLY", "")
    # Offline upgrade must never emit destructive statements it cannot verify.
    assert "DROP INDEX" not in upgrade


def test_offline_downgrade_is_refused() -> None:
    migration = _load_migration("cleanup_index_offline_downgrade")
    output = StringIO()
    context = MigrationContext.configure(
        dialect_name="postgresql", opts={"as_sql": True, "output_buffer": output}
    )
    setattr(migration, "op", Operations(context))
    with pytest.raises(RuntimeError, match="cannot verify"):
        migration.downgrade()
    assert "DROP INDEX" not in output.getvalue()


def test_index_states_all_missing() -> None:
    migration = _load_migration("cleanup_index_missing")
    _bind(migration, [])
    assert migration._index_states() == {
        name: "missing" for name in EXPECTED
    }


def test_index_states_valid_and_invalid() -> None:
    migration = _load_migration("cleanup_index_states")
    _bind(
        migration,
        [
            _matching_row("ix_fault_evidences_analysis_id"),
            _matching_row("ix_fault_evidences_storage_path_md5", is_valid=False),
        ],
    )
    assert migration._index_states() == {
        "ix_fault_evidences_analysis_id": "valid",
        "ix_fault_evidences_storage_path_md5": "invalid",
        "ix_fault_evidences_annotated_image_url_md5": "missing",
    }


@pytest.mark.parametrize(
    "overrides",
    [
        {"is_unique": True},
        {"is_primary": True},
        {"is_exclusion": True},
        {"no_predicate": False},
        {"natts": 2},  # INCLUDE column
        {"nkeyatts": 2},  # multi-key
        {"method": "gin"},
        {"method": "hash"},
    ],
)
def test_index_states_rejects_structural_mismatch(overrides: dict[str, Any]) -> None:
    migration = _load_migration("cleanup_index_structure")
    _bind(migration, [_matching_row("ix_fault_evidences_analysis_id", **overrides)])
    with pytest.raises(RuntimeError, match="unexpected definition"):
        migration._index_states()


def test_index_states_rejects_index_on_another_table() -> None:
    migration = _load_migration("cleanup_index_wrong_table")
    _bind(
        migration,
        [_matching_row("ix_fault_evidences_analysis_id", correct_table=False)],
    )
    with pytest.raises(RuntimeError, match="another table"):
        migration._index_states()


@pytest.mark.parametrize(
    "field,value",
    [
        # A plain column where the expression is expected.
        ("is_expression", False),
        # Same md5+storage_path substrings as our index, different expression.
        ("key_def", "md5(storage_path)"),
        ("key_def", "md5(upper(storage_path))"),
        ("key_def", "lower(storage_path)"),
        ("key_def", "md5(ai_result_json ->> 'annotated_image_url'::text)"),
        ("indclass", "1978"),  # same expression text, text_pattern_ops
        ("indcollation", "100"),
        ("indoption", "1"),  # DESC
    ],
)
def test_index_states_rejects_signature_drift(field: str, value: Any) -> None:
    migration = _load_migration("cleanup_index_signature")
    _bind(
        migration,
        [
            _matching_row(
                "ix_fault_evidences_storage_path_md5", **{field: value}
            )
        ],
    )
    with pytest.raises(RuntimeError, match="unexpected definition"):
        migration._index_states()


def test_upgrade_creates_only_missing_indexes() -> None:
    migration = _load_migration("cleanup_index_upgrade_create")
    mock_op = _bind(migration, [])
    migration.upgrade()
    mock_op.drop_index.assert_not_called()
    assert [call.args[0] for call in mock_op.create_index.call_args_list] == list(
        EXPECTED
    )
    for call in mock_op.create_index.call_args_list:
        assert call.args[1] == "fault_evidences"
        assert str(call.args[2][0]) == EXPECTED[call.args[0]]
        assert call.kwargs["postgresql_concurrently"] is True


def test_upgrade_rebuilds_verified_invalid_index() -> None:
    migration = _load_migration("cleanup_index_upgrade_rebuild")
    name = "ix_fault_evidences_storage_path_md5"
    mock_op = _bind(
        migration,
        [
            _matching_row("ix_fault_evidences_analysis_id"),
            _matching_row(name, is_valid=False),
        ],
    )
    migration.upgrade()
    mock_op.drop_index.assert_called_once_with(
        name,
        table_name="fault_evidences",
        if_exists=True,
        postgresql_concurrently=True,
    )
    created = [call.args[0] for call in mock_op.create_index.call_args_list]
    assert created == [name, "ix_fault_evidences_annotated_image_url_md5"]


def test_upgrade_never_drops_invalid_foreign_index() -> None:
    migration = _load_migration("cleanup_index_invalid_foreign")
    mock_op = _bind(
        migration,
        [
            # An INVALID leftover that merely shares the signature substrings
            # is NOT ours: it must be rejected, never dropped and rebuilt.
            _matching_row(
                "ix_fault_evidences_storage_path_md5",
                is_valid=False,
                key_def="md5(storage_path)",
            )
        ],
    )
    with pytest.raises(RuntimeError, match="unexpected definition"):
        migration.upgrade()
    mock_op.drop_index.assert_not_called()
    mock_op.create_index.assert_not_called()


def test_upgrade_rejects_foreign_index_before_mutating() -> None:
    migration = _load_migration("cleanup_index_upgrade_foreign")
    mock_op = _bind(
        migration,
        [_matching_row("ix_fault_evidences_analysis_id", is_unique=True)],
    )
    with pytest.raises(RuntimeError, match="unexpected definition"):
        migration.upgrade()
    mock_op.drop_index.assert_not_called()
    mock_op.create_index.assert_not_called()


def test_upgrade_keeps_verified_indexes_on_rerun() -> None:
    migration = _load_migration("cleanup_index_upgrade_rerun")
    mock_op = _bind(migration, [])
    migration.upgrade()
    assert mock_op.create_index.call_count == 3
    mock_op = _bind(migration, [_matching_row(name) for name in EXPECTED])
    migration.upgrade()
    mock_op.drop_index.assert_not_called()
    mock_op.create_index.assert_not_called()


def test_downgrade_drops_only_verified_indexes() -> None:
    migration = _load_migration("cleanup_index_downgrade")
    mock_op = _bind(
        migration,
        [
            _matching_row("ix_fault_evidences_analysis_id"),
            _matching_row("ix_fault_evidences_annotated_image_url_md5"),
        ],
    )
    migration.downgrade()
    dropped = [call.args[0] for call in mock_op.drop_index.call_args_list]
    assert dropped == [
        "ix_fault_evidences_annotated_image_url_md5",
        "ix_fault_evidences_analysis_id",
    ]
    for call in mock_op.drop_index.call_args_list:
        assert call.kwargs["table_name"] == "fault_evidences"
        assert call.kwargs["if_exists"] is True
        assert call.kwargs["postgresql_concurrently"] is True
    mock_op.create_index.assert_not_called()


def test_downgrade_rejects_foreign_index_before_dropping() -> None:
    migration = _load_migration("cleanup_index_downgrade_foreign")
    mock_op = _bind(
        migration,
        [_matching_row("ix_fault_evidences_analysis_id", is_unique=True)],
    )
    with pytest.raises(RuntimeError, match="unexpected definition"):
        migration.downgrade()
    mock_op.drop_index.assert_not_called()
