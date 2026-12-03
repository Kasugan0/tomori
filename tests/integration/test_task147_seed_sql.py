"""SQL seed replay regressions; opt in only with a freshly created isolated database."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import psycopg
import pytest
from psycopg import sql
from psycopg.rows import TupleRow
from sqlalchemy.engine import make_url

from integration.conftest import verify_disposable_database

ROOT = Path(__file__).resolve().parents[2]
SEEDED_TABLES = (
    "roles",
    "maintenance_regions",
    "accounts",
    "account_roles",
    "scope_authorizations",
    "business_rules",
    "lighting_points",
    "facility_assets",
    "fault_tickets",
)


def _seeded_rows(connection: psycopg.Connection) -> dict[str, list[TupleRow]]:
    return {
        table: connection.execute(
            sql.SQL("SELECT to_jsonb(seeded) FROM public.{} AS seeded ORDER BY id").format(
                sql.Identifier(table)
            )
        ).fetchall()
        for table in SEEDED_TABLES
    }


def test_sql_seed_preserves_revocation_and_sequence() -> None:
    raw = os.environ.get("TASK147_SEED_DSN")
    if not raw:
        pytest.skip("requires an explicitly provisioned throwaway seed database")
    if "?" in raw or "#" in raw:
        pytest.fail("seed test requires a clean URL without query or fragment")
    url = make_url(raw)
    if not (
        url.host == "127.0.0.1"
        and url.port
        and url.port != 25432
        and url.database
        and re.fullmatch(r"task147_seed_[0-9a-f]{32}", url.database)
    ):
        pytest.fail("seed test requires its own randomly named isolated database")
    verify_disposable_database(raw, "TASK147_SEED")
    seed = (ROOT / "src/database/seed.sql").read_text(encoding="utf-8")
    dsn = url.set(drivername="postgresql").render_as_string(hide_password=False)
    with psycopg.connect(dsn, autocommit=True, connect_timeout=5) as connection:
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
            or identity[3] != os.environ["TASK147_SEED_INSTANCE_TOKEN"]
        ):
            raise RuntimeError("seed database identity marker mismatch")
        objects = connection.execute("""
            SELECT n.nspname FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
            UNION ALL
            SELECT nspname FROM pg_namespace
            WHERE nspname !~ '^pg_' AND nspname NOT IN ('information_schema', 'public')
            UNION ALL
            SELECT n.nspname FROM pg_proc p
            JOIN pg_namespace n ON n.oid = p.pronamespace
            WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
            UNION ALL
            SELECT n.nspname FROM pg_type t
            JOIN pg_namespace n ON n.oid = t.typnamespace
            WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
            UNION ALL
            SELECT extname FROM pg_extension WHERE extname <> 'plpgsql'
        """).fetchall()
        if objects:
            raise RuntimeError("seed database is not empty")
        guard = (
            sql.SQL("""
            DO $guard$ BEGIN
                IF current_database() <> {database} OR current_user <> {username}
                   OR pg_catalog.inet_server_addr() IS NULL
                   OR (SELECT pg_catalog.shobj_description(oid, 'pg_database')
                       FROM pg_catalog.pg_database WHERE datname = current_database())
                      IS DISTINCT FROM {token} THEN
                    RAISE EXCEPTION 'seed database identity marker mismatch';
                END IF;
            END $guard$;
        """)
            .format(
                database=sql.Literal(url.database),
                username=sql.Literal(url.username),
                token=sql.Literal(os.environ["TASK147_SEED_INSTANCE_TOKEN"]),
            )
            .as_string(connection)
        )

        def run_psql(script: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                ["psql", "-X", "-v", "ON_ERROR_STOP=1", "--dbname", dsn],
                input=f"{guard}\n\\i '{ROOT / 'src/database' / script}'\n",
                text=True,
                capture_output=True,
                env={"PATH": os.environ.get("PATH", "")},
                timeout=60,
                check=False,
            )

        schema_result = run_psql("schema.sql")
        assert schema_result.returncode == 0, schema_result.stderr
        connection.execute("SET search_path TO public")
        connection.execute("INSERT INTO roles(id,code,name) VALUES (1,'INSPECTOR','fixture')")
        before = _seeded_rows(connection)
        connection.execute(
            "ALTER TABLE fault_tickets ADD CONSTRAINT task147_fail_first_seed_ticket "
            "CHECK (ticket_no <> 'FT-2026-0001')"
        )
        failed_seed = run_psql("seed.sql")
        assert failed_seed.returncode == 3, failed_seed.stderr
        assert 'violates check constraint "task147_fail_first_seed_ticket"' in failed_seed.stderr
        with psycopg.connect(dsn, autocommit=True, connect_timeout=5) as observer:
            observer.execute(guard)
            # Sequence state can advance even though all business rows roll back.
            assert _seeded_rows(observer) == before
        connection.execute(
            "ALTER TABLE fault_tickets DROP CONSTRAINT task147_fail_first_seed_ticket"
        )
        connection.execute(seed)
        roles: dict[str, int] = dict(connection.execute("SELECT code,id FROM roles").fetchall())
        assert len(roles) == 3 and roles["INSPECTOR"] == 1 and roles["ADMIN"] != 1
        connection.execute(
            "UPDATE scope_authorizations SET is_active=false WHERE id=("
            "SELECT s.id FROM scope_authorizations s JOIN accounts a ON a.id=s.account_id "
            "WHERE a.username='inspector1' LIMIT 1)"
        )
        query = (
            "SELECT count(*) FILTER (WHERE is_active),count(*) FROM scope_authorizations s "
            "JOIN accounts a ON a.id=s.account_id WHERE a.username='inspector1'"
        )
        assert connection.execute(query).fetchone() == (0, 1)
        connection.execute(
            "UPDATE scope_authorizations SET valid_from=now()-interval '3 days', "
            "valid_to=now()-interval '1 day' WHERE id=("
            "SELECT s.id FROM scope_authorizations s JOIN accounts a ON a.id=s.account_id "
            "WHERE a.username='tech1' LIMIT 1)"
        )
        connection.execute("SELECT setval(pg_get_serial_sequence('roles','id'), 1000, true)")
        connection.execute(
            "INSERT INTO maintenance_regions(id, region_code, name) "
            "VALUES (1000, 'TASK147-EXPLICIT', 'Explicit ID')"
        )
        replay = run_psql("seed.sql")
        assert replay.returncode == 0, replay.stderr
        max_id = connection.execute("SELECT max(id) FROM maintenance_regions").fetchone()
        inserted = connection.execute(
            "INSERT INTO maintenance_regions(region_code, name) "
            "VALUES ('TASK147-NEXT', 'Next ID') RETURNING id"
        ).fetchone()
        assert max_id is not None and inserted is not None
        assert inserted[0] > 1000 and inserted[0] > max_id[0]
        assert connection.execute(query).fetchone() == (0, 1)
        expired = connection.execute(
            "SELECT count(*), count(*) FILTER (WHERE valid_to < now()) "
            "FROM scope_authorizations s JOIN accounts a ON a.id=s.account_id "
            "WHERE a.username='tech1'"
        ).fetchone()
        assert expired == (1, 1)
        sequence = connection.execute("SELECT last_value FROM roles_id_seq").fetchone()
        assert sequence is not None and sequence[0] >= 1000
