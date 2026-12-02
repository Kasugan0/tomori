"""Opt-in regressions using three caller-provisioned, marked empty databases.

Set TASK166_OPT_IN=1. For each of TASK166_ACTIVE, TASK166_INACTIVE and
TASK166_SEED set _URL, _DISPOSABLE=1, _CONFIRM_URL and _INSTANCE_TOKEN as
required by verify_disposable_database. Database names must respectively be
 task166_active_<uuid4hex>, task166_inactive_<uuid4hex>, task166_seed_<uuid4hex>.
The caller creates and removes the databases and sets their identity comments.
"""

from __future__ import annotations

import os
import re
import uuid
from pathlib import Path

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy.engine import make_url

from integration.conftest import verify_disposable_database

ROOT = Path(__file__).resolve().parents[2]
REV3 = "0003_circular_fk_scheme_b"
REV4 = "0004_business_rules_seed"


def _url(kind: str) -> str:
    if os.environ.get("TASK166_OPT_IN") != "1":
        pytest.skip("set TASK166_OPT_IN=1 for caller-provisioned disposable databases")
    prefix = f"TASK166_{kind.upper()}"
    raw = os.environ.get(f"{prefix}_URL")
    if not raw:
        raise RuntimeError(f"{prefix}_URL is required")
    url = make_url(raw)
    match = re.fullmatch(rf"task166_{kind}_([0-9a-f]{{32}})", url.database or "")
    if (
        url.drivername != "postgresql+psycopg"
        or not match
        or uuid.UUID(hex=match.group(1)).version != 4
    ):
        raise ValueError(f"{prefix} requires its own UUID4-named psycopg database")
    verify_disposable_database(raw, prefix)
    return raw


def _connect(raw: str, kind: str) -> psycopg.Connection:
    verify_disposable_database(raw, f"TASK166_{kind.upper()}")
    url = make_url(raw)
    dsn = url.set(drivername="postgresql").render_as_string(hide_password=False)
    connection = psycopg.connect(dsn, autocommit=True, connect_timeout=5)
    identity = connection.execute(
        "SELECT pg_catalog.current_database(), current_user, "
        "pg_catalog.inet_server_addr()::text, "
        "pg_catalog.shobj_description(oid, 'pg_database') "
        "FROM pg_catalog.pg_database WHERE datname = pg_catalog.current_database()"
    ).fetchone()
    if (
        not identity
        or identity[0] != url.database
        or identity[1] != url.username
        or not identity[2]
        or identity[3] != os.environ[f"TASK166_{kind.upper()}_INSTANCE_TOKEN"]
    ):
        connection.close()
        raise RuntimeError("database identity marker mismatch")
    return connection


def _ensure_empty(connection: psycopg.Connection) -> None:
    objects = connection.execute("""
        SELECT n.nspname FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
        UNION ALL
        SELECT nspname FROM pg_namespace
        WHERE nspname !~ '^pg_' AND nspname NOT IN ('information_schema', 'public')
        UNION ALL
        SELECT n.nspname FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
        WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
        UNION ALL
        SELECT n.nspname FROM pg_type t JOIN pg_namespace n ON n.oid = t.typnamespace
        WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
        UNION ALL SELECT extname FROM pg_extension WHERE extname <> 'plpgsql'
    """).fetchall()
    if objects:
        raise RuntimeError("database is not empty")


def _migrate(raw: str, kind: str, direction: str, revision: str) -> None:
    verify_disposable_database(raw, f"TASK166_{kind.upper()}")
    config = Config(str(ROOT / "src/backend/alembic.ini"))
    config.set_main_option("sqlalchemy.url", raw.replace("%", "%%"))
    getattr(command, direction)(config, revision)


@pytest.mark.parametrize(("kind", "active"), [("active", True), ("inactive", False)])
def test_0004_rejects_later_rule_versions(kind: str, active: bool) -> None:
    raw = _url(kind)
    with _connect(raw, kind) as connection:
        _ensure_empty(connection)
    _migrate(raw, kind, "upgrade", REV4)
    with _connect(raw, kind) as connection:
        if active:
            connection.execute(
                "UPDATE business_rules SET is_active=false WHERE rule_code='grading_rules'"
            )
        connection.execute(
            "INSERT INTO business_rules (rule_code, version, rule_value, is_active) "
            "VALUES ('grading_rules', 2, '{\"test\": true}'::jsonb, %s)",
            (active,),
        )
        before = connection.execute(
            "SELECT id, rule_code, version, rule_value, is_active FROM business_rules ORDER BY id"
        ).fetchall()
        assert len(before) == 6
    with pytest.raises(Exception, match="Cannot downgrade: later business rule versions exist"):
        _migrate(raw, kind, "downgrade", REV3)
    with _connect(raw, kind) as connection:
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == (REV4,)
        assert (
            connection.execute(
                "SELECT id, rule_code, version, rule_value, is_active "
                "FROM business_rules ORDER BY id"
            ).fetchall()
            == before
        )
        connection.execute(
            "DELETE FROM business_rules WHERE rule_code='grading_rules' AND version=2"
        )
    _migrate(raw, kind, "downgrade", REV3)
    with _connect(raw, kind) as connection:
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == (REV3,)
        assert connection.execute("SELECT count(*) FROM business_rules").fetchone() == (0,)
    _migrate(raw, kind, "upgrade", REV4)
    with _connect(raw, kind) as connection:
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == (REV4,)
        assert connection.execute(
            "SELECT count(*), count(*) FILTER (WHERE version=1 AND is_active) FROM business_rules"
        ).fetchone() == (5, 5)


def test_schema_then_seed_in_same_session() -> None:
    raw = _url("seed")
    schema = (ROOT / "src/database/schema.sql").read_text(encoding="utf-8")
    schema = "\n".join(line for line in schema.splitlines() if not line.startswith("\\"))
    seed = (ROOT / "src/database/seed.sql").read_text(encoding="utf-8")
    with _connect(raw, "seed") as connection:
        _ensure_empty(connection)
        connection.execute(schema)
        assert connection.execute("SHOW search_path").fetchone() == ("",)
        connection.execute(seed)
        assert connection.execute("SHOW search_path").fetchone() == ("",)
        assert connection.execute("SELECT count(*) FROM public.roles").fetchone() == (3,)
        assert connection.execute("SELECT count(*) FROM public.business_rules").fetchone() == (5,)
        assert connection.execute(
            "SELECT a.username, s.scope_type, r.region_code FROM public.scope_authorizations s "
            "JOIN public.accounts a ON a.id=s.account_id "
            "JOIN public.maintenance_regions r ON r.id=s.region_id "
            "WHERE s.is_active ORDER BY a.username, s.scope_type, r.region_code"
        ).fetchall() == [
            ("admin", "MANAGE", "ZZ-JS-01"),
            ("admin", "MANAGE", "ZZ-ZD-01"),
            ("inspector1", "INSPECT", "ZZ-JS-01"),
            ("tech1", "REPAIR", "ZZ-JS-01"),
            ("tech2", "REPAIR", "ZZ-JS-01"),
            ("tech2", "REPAIR", "ZZ-ZD-01"),
        ]
