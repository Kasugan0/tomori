"""Opt-in 0012 cleanup-index migration tests on a disposable PostgreSQL database.

Set EVIDENCE_INDEX_MIGRATION_OPT_IN=1 and EVIDENCE_INDEX_MIGRATION_DATABASE_URL
to a postgresql+psycopg URL for evidence_index_migration_<32 lowercase UUID4
hex>. The disposable-instance marker and confirmation required by
verify_disposable_database also apply. The caller owns provisioning and
removal of the database.
"""

from __future__ import annotations

import asyncio
import importlib.util
import ipaddress
import os
import re
import threading
import time
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path
from types import ModuleType
from typing import Any

import psycopg
import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine
from sqlalchemy.pool import NullPool

from integration.conftest import verify_disposable_database
from integration.test_task147_migration_0005 import _ensure_empty

BACKEND = Path(__file__).resolve().parents[2] / "src" / "backend"
MIGRATION_FILE = (
    BACKEND / "migrations" / "versions" / "0012_evidence_cleanup_indexes.py"
)
PREV = "0011_ticket_operation_fences"
REV = "0012_evidence_cleanup_indexes"
PREFIX = "EVIDENCE_INDEX_MIGRATION"

INDEXES = {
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

_INDEX_SQL = (
    "SELECT i.indisvalid AS is_valid, i.indisready AS is_ready, "
    "i.indisunique AS is_unique, i.indisprimary AS is_primary, "
    "i.indpred IS NULL AS no_predicate, i.indnatts AS natts, "
    "i.indnkeyatts AS nkeyatts, am.amname AS method, "
    "pg_get_indexdef(i.indexrelid) AS full_def "
    "FROM pg_index i "
    "JOIN pg_class c ON c.oid = i.indexrelid "
    "JOIN pg_namespace n ON n.oid = c.relnamespace "
    "JOIN pg_am am ON am.oid = c.relam "
    "WHERE n.nspname = 'public' AND c.relkind = 'i' AND c.relname = :name"
)


def _url() -> str:
    if os.environ.get(f"{PREFIX}_OPT_IN") != "1":
        pytest.skip(f"set {PREFIX}_OPT_IN=1 for the disposable migration database")
    raw = os.environ.get(f"{PREFIX}_DATABASE_URL")
    if not raw:
        raise RuntimeError(f"{PREFIX}_DATABASE_URL is required")
    if "?" in raw or "#" in raw:
        raise ValueError("expected a clean psycopg TCP URL without query or fragment")
    url = make_url(raw)
    if url.drivername != "postgresql+psycopg" or url.query or not url.host:
        raise ValueError("expected a psycopg TCP URL without query parameters")
    try:
        host = ipaddress.ip_address(url.host)
    except ValueError as exc:
        raise ValueError("database host must be a literal loopback IP") from exc
    if not host.is_loopback:
        raise ValueError("database host must be loopback")
    match = re.fullmatch(
        r"evidence_index_migration_([0-9a-f]{32})", url.database or ""
    )
    if not match or uuid.UUID(hex=match.group(1)).version != 4:
        raise ValueError("database name must contain a random UUID4 hex suffix")
    return raw


def _migrate(url: str, direction: str, revision: str, *, sql: bool = False) -> None:
    verify_disposable_database(url, PREFIX)
    config = Config(str(BACKEND / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    getattr(command, direction)(config, revision, sql=sql)


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("m0012_integration", MIGRATION_FILE)
    assert spec and spec.loader
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    return migration


def _invoke(url: str, entrypoint: str) -> None:
    """Run upgrade()/downgrade() bound to a real connection (no version stamping)."""
    verify_disposable_database(url, PREFIX)
    migration = _load()
    engine = sa.create_engine(url, poolclass=NullPool)
    try:
        with engine.connect() as connection:
            context = MigrationContext.configure(connection=connection)
            setattr(migration, "op", Operations(context))
            getattr(migration, entrypoint)()
    finally:
        engine.dispose()


async def _run[T](
    url: str, operation: Callable[[AsyncConnection], Awaitable[T]]
) -> T:
    verify_disposable_database(url, PREFIX)
    engine = create_async_engine(url, poolclass=NullPool)
    try:
        async with engine.begin() as connection:
            return await operation(connection)
    finally:
        await engine.dispose()


def _dsn(url: str) -> str:
    return make_url(url).set(drivername="postgresql").render_as_string(
        hide_password=False
    )


@pytest.fixture(scope="module", autouse=True)
def _initial_empty_database() -> None:
    url = _url()
    verify_disposable_database(url, PREFIX)
    asyncio.run(_run(url, lambda c: _ensure_empty(c, make_url(url).database)))


async def _reset_database(connection: AsyncConnection) -> None:
    """Reset only the disposable database verified empty before this test module."""
    await connection.execute(text("DROP SCHEMA public CASCADE"))
    await connection.execute(text("CREATE SCHEMA public"))


async def _index_row(connection: AsyncConnection, name: str) -> Any:
    return (
        await connection.execute(text(_INDEX_SQL), {"name": name})
    ).mappings().first()


async def _assert_index_semantics(
    connection: AsyncConnection, name: str, expression: str
) -> None:
    """The migration's index must equal a fresh build of the expected key.

    A same-session reference index supplies this server's own deparse, so the
    comparison is exact without hardcoding canonical rendering details.
    """
    row = await _index_row(connection, name)
    assert row is not None, f"missing index {name}"
    assert (
        row["is_valid"],
        row["is_ready"],
        row["is_unique"],
        row["is_primary"],
        row["no_predicate"],
        row["natts"],
        row["nkeyatts"],
        row["method"],
    ) == (True, True, False, False, True, 1, 1, "btree")
    ref = f"_ref_{uuid.uuid4().hex[:20]}"
    await connection.execute(
        text(f"CREATE INDEX {ref} ON fault_evidences ({expression})")
    )
    try:
        ref_row = await _index_row(connection, ref)
        assert ref_row is not None
        assert row["full_def"] == ref_row["full_def"].replace(
            f"INDEX {ref} ON", f"INDEX {name} ON"
        )
    finally:
        await connection.execute(text(f"DROP INDEX {ref}"))


async def _assert_all_valid(connection: AsyncConnection) -> None:
    for name, expression in INDEXES.items():
        await _assert_index_semantics(connection, name, expression)


async def _assert_all_absent(connection: AsyncConnection) -> None:
    for name in INDEXES:
        assert await _index_row(connection, name) is None


async def _assert_index_usable(connection: AsyncConnection) -> None:
    """The orphan-cleanup WHERE clause must resolve via the new indexes."""
    await connection.execute(text("SET enable_seqscan = off"))
    plan = await connection.scalars(
        text(
            "EXPLAIN SELECT 1 FROM fault_evidences WHERE "
            "md5(ltrim(regexp_replace(replace(storage_path, chr(92), '/'), "
            "'(/[.]?)+/', '/', 'g'), './')) = md5('x')"
        )
    )
    assert any(
        "ix_fault_evidences_storage_path_md5" in line for line in plan.all()
    )


async def _drop_index(connection: AsyncConnection, name: str) -> None:
    await connection.execute(text(f"DROP INDEX {name}"))


async def _create_index(
    connection: AsyncConnection, name: str, table: str, key: str
) -> None:
    await connection.execute(text(f"CREATE INDEX {name} ON {table} ({key})"))


def _interruptible_build(url: str, name: str, expression: str) -> None:
    """Leave an INVALID `name` index behind, like a killed CONCURRENTLY build.

    An uncommitted writer transaction forces the builder to wait for old
    snapshots; cancelling it at that point reproduces a real interrupted
    CREATE INDEX CONCURRENTLY (indisready = true, indisvalid = false).
    """
    dsn = _dsn(url)
    blocker = psycopg.connect(dsn)
    watcher = psycopg.connect(dsn, autocommit=True)
    errors: list[BaseException] = []
    thread: threading.Thread | None = None
    builder = psycopg.connect(dsn, autocommit=True)
    builder_pid = builder.info.backend_pid

    def build() -> None:
        try:
            builder.execute(
                f"CREATE INDEX CONCURRENTLY {name} "
                f"ON fault_evidences ({expression})"
            )
        except psycopg.Error as exc:
            errors.append(exc)

    try:
        pid_row = blocker.execute("SELECT pg_backend_pid()").fetchone()
        assert pid_row is not None
        blocker_pid = pid_row[0]
        account = blocker.execute(
            "INSERT INTO accounts (username, password_hash, full_name) "
            "VALUES ('m0012_blocker', 'unused', 'Blocker') RETURNING id"
        ).fetchone()
        assert account is not None
        blocker.execute(
            "INSERT INTO fault_evidences "
            "(analysis_id, evidence_type, media_mime, storage_path, "
            " file_size_bytes, sha256, image_width, image_height, "
            " ai_result_json, uploaded_by_account_id) "
            "VALUES (gen_random_uuid(), 'INSPECTION_PHOTO', 'image/jpeg', "
            " 'm0012/blocker.jpg', 10, '" + "0" * 64 + "', 1, 1, NULL, "
            f"{account[0]})"
        )
        thread = threading.Thread(target=build, daemon=True)
        thread.start()
        # The index catalog row commits before the first snapshot wait; the
        # builder then blocks specifically on our uncommitted transaction.
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            row = watcher.execute(
                "SELECT %s = ANY (pg_blocking_pids(%s))",
                (blocker_pid, builder_pid),
            ).fetchone()
            if row and row[0]:
                break
            time.sleep(0.05)
        else:
            raise RuntimeError(
                "concurrent build never blocked on the blocker transaction"
            )
        cancelled = watcher.execute(
            "SELECT pg_cancel_backend(%s)", (builder_pid,)
        ).fetchone()
        assert cancelled and cancelled[0]
        thread.join(timeout=30)
        if thread.is_alive():
            raise RuntimeError("cancelled concurrent build did not exit")
        assert errors, "concurrent build was not interrupted"
        assert getattr(errors[0], "sqlstate", "") == "57014"
    finally:
        if thread is not None and thread.is_alive():
            watcher.execute("SELECT pg_cancel_backend(%s)", (builder_pid,))
            thread.join(timeout=10)
        blocker.rollback()
        blocker.close()
        if thread is not None and thread.is_alive():
            thread.join(timeout=10)
        builder.close()
        watcher.close()
        if thread is not None and thread.is_alive():
            raise RuntimeError("concurrent build thread failed to exit")


def test_0012_round_trip_and_offline_rules() -> None:
    url = _url()
    verify_disposable_database(url, PREFIX)
    asyncio.run(_run(url, _reset_database))
    asyncio.run(
        _run(url, lambda c: _ensure_empty(c, make_url(url).database))
    )
    _migrate(url, "upgrade", PREV)
    _migrate(url, "upgrade", REV)
    asyncio.run(_run(url, _assert_all_valid))
    asyncio.run(_run(url, _assert_index_usable))
    # A stamped head is a no-op; nothing is recreated.
    _migrate(url, "upgrade", REV)
    asyncio.run(_run(url, _assert_all_valid))
    # Online downgrade removes only the verified indexes.
    _migrate(url, "downgrade", PREV)
    asyncio.run(_run(url, _assert_all_absent))
    # Re-upgrade after downgrade recreates them (re-entrant path).
    _migrate(url, "upgrade", REV)
    asyncio.run(_run(url, _assert_all_valid))
    # Offline upgrade may emit CREATE statements; offline downgrade is refused.
    _migrate(url, "upgrade", f"{PREV}:{REV}", sql=True)
    with pytest.raises(RuntimeError, match="cannot verify"):
        _migrate(url, "downgrade", f"{REV}:{PREV}", sql=True)


def test_0012_rebuilds_interrupted_build() -> None:
    url = _url()
    verify_disposable_database(url, PREFIX)
    asyncio.run(_run(url, _reset_database))
    asyncio.run(
        _run(url, lambda c: _ensure_empty(c, make_url(url).database))
    )
    _migrate(url, "upgrade", PREV)
    _migrate(url, "upgrade", REV)
    name = "ix_fault_evidences_storage_path_md5"
    asyncio.run(_run(url, lambda c: _drop_index(c, name)))
    _interruptible_build(url, name, INDEXES[name])
    leftover = asyncio.run(_run(url, lambda c: _index_row(c, name)))
    assert leftover is not None and leftover["is_valid"] is False
    # Verified INVALID leftovers are dropped and rebuilt, then rerun is a no-op.
    _invoke(url, "upgrade")
    asyncio.run(_run(url, _assert_all_valid))
    _invoke(url, "upgrade")
    asyncio.run(_run(url, _assert_all_valid))


def test_0012_refuses_foreign_index_definitions() -> None:
    url = _url()
    verify_disposable_database(url, PREFIX)
    asyncio.run(_run(url, _reset_database))
    asyncio.run(
        _run(url, lambda c: _ensure_empty(c, make_url(url).database))
    )
    _migrate(url, "upgrade", PREV)
    _migrate(url, "upgrade", REV)

    # (a) Same name, valid index, wrong expression sharing the old
    # required-substring signature (md5 + storage_path): must be rejected,
    # never silently dropped.
    name = "ix_fault_evidences_storage_path_md5"
    asyncio.run(_run(url, lambda c: _drop_index(c, name)))
    asyncio.run(
        _run(
            url,
            lambda c: _create_index(
                c, name, "fault_evidences", "md5(storage_path)"
            ),
        )
    )
    with pytest.raises(RuntimeError, match="unexpected definition"):
        _invoke(url, "upgrade")

    async def assert_foreign_intact(connection: AsyncConnection) -> None:
        row = await _index_row(connection, name)
        assert row is not None
        # Compare against a same-session reference of the foreign key, so the
        # check is exact without assuming a specific deparse rendering.
        ref = f"_ref_{uuid.uuid4().hex[:20]}"
        await connection.execute(
            text(f"CREATE INDEX {ref} ON fault_evidences (md5(storage_path))")
        )
        try:
            ref_row = await _index_row(connection, ref)
            assert ref_row is not None
            assert row["full_def"] == ref_row["full_def"].replace(
                f"INDEX {ref} ON", f"INDEX {name} ON"
            )
        finally:
            await connection.execute(text(f"DROP INDEX {ref}"))

    asyncio.run(_run(url, assert_foreign_intact))
    # The same foreign index also blocks downgrade before any DROP.
    with pytest.raises(RuntimeError, match="unexpected definition"):
        _migrate(url, "downgrade", PREV)
    remaining = asyncio.run(_run(url, lambda c: _index_row(c, name)))
    assert remaining is not None
    asyncio.run(_run(url, lambda c: _drop_index(c, name)))
    _invoke(url, "upgrade")
    asyncio.run(_run(url, _assert_all_valid))

    # (b) Same name on a different table.
    name_b = "ix_fault_evidences_annotated_image_url_md5"
    asyncio.run(_run(url, lambda c: _drop_index(c, name_b)))
    asyncio.run(
        _run(url, lambda c: _create_index(c, name_b, "fault_tickets", "id"))
    )
    with pytest.raises(RuntimeError, match="another table"):
        _invoke(url, "upgrade")
    asyncio.run(_run(url, lambda c: _drop_index(c, name_b)))

    # (c) INVALID index with a foreign expression must not be dropped either.
    name_c = "ix_fault_evidences_analysis_id"
    asyncio.run(_run(url, lambda c: _drop_index(c, name_c)))
    _interruptible_build(url, name_c, "md5(analysis_id::text)")
    leftover = asyncio.run(_run(url, lambda c: _index_row(c, name_c)))
    assert leftover is not None and leftover["is_valid"] is False
    with pytest.raises(RuntimeError, match="unexpected definition"):
        _invoke(url, "upgrade")
    still = asyncio.run(_run(url, lambda c: _index_row(c, name_c)))
    assert still is not None and still["is_valid"] is False
    asyncio.run(_run(url, lambda c: _drop_index(c, name_c)))

    # Everything is restored to a fully verified state.
    _invoke(url, "upgrade")
    asyncio.run(_run(url, _assert_all_valid))


async def _probe_namesakes(connection: AsyncConnection) -> None:
    """Plant permanent objects sharing the migration's probe names."""
    await connection.execute(
        text("CREATE TABLE _m0012_probe_fault_evidences (id int)")
    )
    await connection.execute(
        text("INSERT INTO _m0012_probe_fault_evidences VALUES (1)")
    )
    await connection.execute(
        text(
            "CREATE INDEX _m0012_probe_0 "
            "ON _m0012_probe_fault_evidences (id)"
        )
    )


def test_0012_probe_ddl_preserves_permanent_namesakes() -> None:
    """pg_temp-qualified probe DDL must never touch permanent same-name objects."""
    url = _url()
    verify_disposable_database(url, PREFIX)
    asyncio.run(_run(url, _reset_database))
    asyncio.run(
        _run(url, lambda c: _ensure_empty(c, make_url(url).database))
    )
    _migrate(url, "upgrade", PREV)
    _migrate(url, "upgrade", REV)
    asyncio.run(_run(url, _probe_namesakes))
    # Verified indexes present -> _probe_signatures() runs its temp DDL.
    _invoke(url, "upgrade")
    _invoke(url, "downgrade")
    _invoke(url, "upgrade")

    async def check(connection: AsyncConnection) -> None:
        count = await connection.scalar(
            text("SELECT count(*) FROM _m0012_probe_fault_evidences")
        )
        assert count == 1
        assert await _index_row(connection, "_m0012_probe_0") is not None
        # No probe residue may leak into the permanent schema.
        leaked = await connection.scalar(
            text(
                "SELECT count(*) FROM pg_class c "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = 'public' "
                "AND c.relname LIKE '\\_m0012\\_probe\\_%' "
                "AND c.relname <> '_m0012_probe_fault_evidences' "
                "AND c.relname <> '_m0012_probe_0'"
            )
        )
        assert leaked == 0

    asyncio.run(_run(url, check))
    asyncio.run(_run(url, _assert_all_valid))


def test_0012_signature_ignores_attnum_holes() -> None:
    """A dropped-column attnum hole must not falsify the signature compare.

    LIKE clones collapse dropped-column attnum holes, so a probe-built index
    can carry a different physical indkey attnum for the *same* logical
    column; the signature compares the de-parsed key instead.
    """
    url = _url()
    verify_disposable_database(url, PREFIX)
    asyncio.run(_run(url, _reset_database))
    asyncio.run(
        _run(url, lambda c: _ensure_empty(c, make_url(url).database))
    )
    _migrate(url, "upgrade", "0001_initial_schema")

    async def scenario(connection: AsyncConnection) -> dict[str, Any]:
        await connection.execute(
            text("CREATE TABLE hole_src (removed int, analysis_id uuid)")
        )
        await connection.execute(
            text("ALTER TABLE hole_src DROP COLUMN removed")
        )
        await connection.execute(
            text("CREATE INDEX hole_real ON hole_src (analysis_id)")
        )
        await connection.execute(
            text("CREATE TABLE hole_probe (LIKE hole_src)")
        )
        await connection.execute(
            text("CREATE INDEX hole_probe_i ON hole_probe (analysis_id)")
        )
        rows = (
            await connection.execute(
                text(
                    "SELECT c.relname AS name, "
                    "(i.indexprs IS NOT NULL) AS is_expression, "
                    "pg_get_indexdef(i.indexrelid, 1, true) AS key_def, "
                    "i.indkey, i.indclass, i.indcollation, i.indoption "
                    "FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
                    "WHERE c.relname IN ('hole_real', 'hole_probe_i')"
                )
            )
        ).mappings().all()
        return {row["name"]: row for row in rows}

    migration = _load()

    async def compare(connection: AsyncConnection) -> None:
        by_name = await scenario(connection)
        real, probe = by_name["hole_real"], by_name["hole_probe_i"]
        # Physical attnums do differ across the hole — that is the hazard.
        assert real["indkey"] != probe["indkey"]
        # The migration signature must compare them equal regardless.
        assert migration._signature(real) == migration._signature(probe)

    asyncio.run(_run(url, compare))
