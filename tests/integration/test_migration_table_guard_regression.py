"""Regression coverage for the 0003 expected-table guard on an isolated container."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from unittest.mock import Mock

import psycopg
import pytest
from sqlalchemy.engine import make_url

from integration.conftest import ALEMBIC_INI_PATH, BACKEND_ROOT, REPO_ROOT


@pytest.fixture(scope="session", autouse=True)
def serialize_integration_pg_session() -> None:
    """This module uses its own container, not the shared integration database."""


def isolated_target() -> str:
    raw = os.environ.get("MIGRATION_GUARD_DSN")
    container_id = os.environ.get("MIGRATION_GUARD_CONTAINER_ID", "")
    token = os.environ.get("MIGRATION_GUARD_TOKEN", "")
    if not raw:
        pytest.skip("MIGRATION_GUARD_DSN explicitly enables isolated PostgreSQL tests")
    if not re.fullmatch(r"[0-9a-f]{32}", token) or not re.fullmatch(
        r"[0-9a-f]{64}", container_id
    ):
        pytest.fail("isolated container ID and token are required")
    url = make_url(raw)
    name = f"migration_guard_{token}"
    if (
        url.drivername != "postgresql+psycopg"
        or url.host != "127.0.0.1"
        or not url.port
        or url.port == 25432
        or url.database != name
        or url.username != name
        or url.password != token
        or url.query
    ):
        pytest.fail("invalid isolated migration guard DSN")
    result = subprocess.run(
        ["docker", "inspect", container_id],
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    )
    container = json.loads(result.stdout)[0]
    bindings = container["NetworkSettings"]["Ports"].get("5432/tcp")
    mounts = container["Mounts"]
    if (
        container["Id"] != container_id
        or container["Config"]["Labels"].get("migration-guard-token") != token
        or bindings != [{"HostIp": "127.0.0.1", "HostPort": str(url.port)}]
        or len(mounts) != 1
        or mounts[0]["Name"] != name
        or mounts[0]["Destination"] != "/var/lib/postgresql/data"
        or not container["State"]["Running"]
    ):
        pytest.fail("container identity, volume, or port mismatch")
    with psycopg.connect(raw.replace("postgresql+psycopg://", "postgresql://")) as conn:
        assert conn.execute("SELECT current_database(), current_user").fetchone() == (
            name,
            name,
        )
    return raw


def migrate(
    revision: str, *, direction: str = "upgrade"
) -> subprocess.CompletedProcess[str]:
    dsn = isolated_target()
    env = os.environ.copy()
    env["DATABASE_URL"] = dsn
    return subprocess.run(
        [
            "uv",
            "run",
            "--no-sync",
            "--project",
            str(BACKEND_ROOT),
            "alembic",
            "-c",
            str(ALEMBIC_INI_PATH),
            direction,
            revision,
        ],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )


def execute(sql: str) -> None:
    dsn = isolated_target().replace("postgresql+psycopg://", "postgresql://")
    with psycopg.connect(dsn) as conn:
        conn.execute(sql)


@pytest.mark.parametrize("direction", ["upgrade", "downgrade"])
def test_migration_timeout_remains_visible(
    monkeypatch: pytest.MonkeyPatch, direction: str
) -> None:
    target = Mock(return_value="isolated-test-dsn")
    monkeypatch.setattr(sys.modules[__name__], "isolated_target", target)
    error = subprocess.TimeoutExpired(
        ["alembic", direction], 120, stderr=b"migration stalled"
    )
    run = Mock(side_effect=error)
    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(subprocess.TimeoutExpired) as exc_info:
        migrate("0002_partial_unique_indexes", direction=direction)
    assert exc_info.value is error
    assert exc_info.value.stderr == b"migration stalled"
    target.assert_called_once_with()
    assert run.call_args.args[0][-2:] == [direction, "0002_partial_unique_indexes"]
    assert run.call_args.kwargs["timeout"] == 120
    assert run.call_args.kwargs["check"] is False


def test_container_inspect_failures_stop_before_database(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    token = "a" * 32
    container_id = "b" * 64
    name = f"migration_guard_{token}"
    monkeypatch.setenv(
        "MIGRATION_GUARD_DSN",
        f"postgresql+psycopg://{name}:{token}@127.0.0.1:35123/{name}",
    )
    monkeypatch.setenv("MIGRATION_GUARD_CONTAINER_ID", container_id)
    monkeypatch.setenv("MIGRATION_GUARD_TOKEN", token)
    timeout_error = subprocess.TimeoutExpired(
        ["docker", "inspect", container_id], 10, stderr="inspect stalled"
    )
    process_error = subprocess.CalledProcessError(
        1, ["docker", "inspect", container_id], stderr="no such container"
    )
    connect = Mock(side_effect=AssertionError("must not connect after inspect failure"))
    monkeypatch.setattr(psycopg, "connect", connect)
    for error, expected_stderr in (
        (timeout_error, "inspect stalled"),
        (process_error, "no such container"),
    ):
        run = Mock(side_effect=error)
        monkeypatch.setattr(subprocess, "run", run)
        with pytest.raises(type(error)) as exc_info:
            isolated_target()
        assert exc_info.value is error
        assert exc_info.value.stderr == expected_stderr
        run.assert_called_once_with(
            ["docker", "inspect", container_id],
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        )
    connect.assert_not_called()


def test_0003_allows_extra_table_but_rejects_missing_expected_table() -> None:
    initial = migrate("0002_partial_unique_indexes")
    assert initial.returncode == 0, initial.stderr
    execute("CREATE TABLE unrelated_extra_table (id integer)")
    upgrade = migrate("0003_circular_fk_scheme_b")
    assert upgrade.returncode == 0, upgrade.stderr
    dsn = isolated_target().replace("postgresql+psycopg://", "postgresql://")
    with psycopg.connect(dsn) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone() == (
            "0003_circular_fk_scheme_b",
        )
        extra_table = conn.execute(
            "SELECT to_regclass('unrelated_extra_table')"
        ).fetchone()
        assert extra_table is not None and extra_table[0]
    downgrade = migrate("0002_partial_unique_indexes", direction="downgrade")
    assert downgrade.returncode == 0, downgrade.stderr
    execute("DROP TABLE notification_tasks")
    fk_catalog_sql = """
        SELECT rel.relname, con.conname, pg_get_constraintdef(con.oid)
        FROM pg_constraint con
        JOIN pg_class rel ON rel.oid = con.conrelid
        JOIN pg_namespace ns ON ns.oid = rel.relnamespace
        WHERE ns.nspname = current_schema()
          AND con.contype = 'f'
          AND rel.relname IN ('acceptance_records', 'rework_orders', 'dispatch_records')
        ORDER BY rel.relname, con.conname
    """
    delayed_fks = {
        "fk_rework_orders_source_acceptance_id_acceptance_records",
        "fk_dispatch_records_rework_order_id_rework_orders",
    }
    with psycopg.connect(dsn) as conn:
        fks_before_failure = conn.execute(fk_catalog_sql).fetchall()
    names_before_failure = {row[1] for row in fks_before_failure}
    assert "fk_acceptance_records_rework_order_id_rework_orders" in names_before_failure
    assert delayed_fks.isdisjoint(names_before_failure)
    failure = migrate("0003_circular_fk_scheme_b")
    assert failure.returncode != 0
    assert (
        "Integrity assertion 5 failed: missing tables ['notification_tasks']"
        in failure.stderr
    )
    with psycopg.connect(
        isolated_target().replace("postgresql+psycopg://", "postgresql://")
    ) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone() == (
            "0002_partial_unique_indexes",
        )
        fks_after_failure = conn.execute(fk_catalog_sql).fetchall()
        assert fks_after_failure == fks_before_failure
        assert delayed_fks.isdisjoint({row[1] for row in fks_after_failure})
