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
    "fault_evidences",
    "dispatch_records",
    "repair_processes",
    "material_usages",
    "acceptance_records",
    "rework_orders",
    "notification_tasks",
    "audit_logs",
)


def _seeded_rows(connection: psycopg.Connection) -> dict[str, list[TupleRow]]:
    return {
        table: connection.execute(
            sql.SQL(
                "SELECT to_jsonb(seeded) FROM public.{} AS seeded ORDER BY id"
            ).format(sql.Identifier(table))
        ).fetchall()
        for table in SEEDED_TABLES
    }


def test_sql_seed_preserves_revocation_and_sequence() -> None:
    raw = os.environ.get("TASK147_SEED_DSN", "")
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
    schema = str(ROOT / "src/database/schema.sql")
    seed = str(ROOT / "src/database/seed.sql")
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

        def run_psql(*options: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                [
                    "psql",
                    "-X",
                    "-v",
                    "ON_ERROR_STOP=1",
                    "-v",
                    "VERBOSITY=verbose",
                    "--single-transaction",
                    "--dbname",
                    dsn,
                    "-c",
                    guard,
                    *options,
                ],
                encoding="utf-8",
                capture_output=True,
                env={"PATH": os.environ.get("PATH", ""), "PGCLIENTENCODING": "UTF8"},
                timeout=60,
                check=False,
            )

        base = run_psql(
            "-f",
            schema,
            "-c",
            """
            DO $$ BEGIN
                IF current_setting('search_path') <> '' THEN
                    RAISE EXCEPTION 'schema import did not leave search_path empty';
                END IF;
            END $$;
            INSERT INTO public.roles (id, code, name)
            VALUES (1, 'INSPECTOR', 'fixture');
            SET LOCAL tomori.seed_profile = 'base';
            """,
            "-f",
            seed,
        )
        assert base.returncode == 0, base.stderr
        connection.execute("SET search_path TO public")
        roles: dict[str, int] = dict(
            connection.execute("SELECT code, id FROM roles").fetchall()
        )
        assert set(roles) == {"ADMIN", "INSPECTOR", "TECHNICIAN"}
        assert roles["INSPECTOR"] == 1 and roles["ADMIN"] != 1
        assert connection.execute("SELECT name FROM roles WHERE id = 1").fetchone() == (
            "fixture",
        )
        before = _seeded_rows(connection)
        assert len(before["accounts"]) == 4
        assert before["fault_tickets"] == before["dispatch_records"] == []
        connection.execute(
            "ALTER TABLE notification_tasks ADD CONSTRAINT task147_fail_seed_notice "
            "CHECK (event_type <> 'REWORK_MANUAL_REVIEW_REQUIRED')"
        )
        rich_options = (
            "-c",
            (
                "SELECT pg_catalog.set_config('search_path', '', false); "
                "SET LOCAL tomori.seed_profile = 'rich'"
            ),
            "-f",
            seed,
        )
        failed_seed = run_psql(*rich_options)
        assert failed_seed.returncode == 3, failed_seed.stderr
        assert "23514:" in failed_seed.stderr
        assert "task147_fail_seed_notice" in failed_seed.stderr
        with psycopg.connect(dsn, autocommit=True, connect_timeout=5) as observer:
            observer.execute(guard)
            assert _seeded_rows(observer) == before
            # The failed import had already allocated dispatch IDs before the notice.
            assert observer.execute(
                "SELECT last_value > 1 AND is_called "
                "FROM public.dispatch_records_id_seq"
            ).fetchone() == (True,)
        connection.execute(
            "ALTER TABLE notification_tasks DROP CONSTRAINT task147_fail_seed_notice"
        )
        rich = run_psql(*rich_options)
        assert rich.returncode == 0, rich.stderr
        assert connection.execute("""
            SELECT t.status, t.rework_count, r.round_no, r.status,
                   r.requires_manual_review, a.decision, a.rework_order_id = r.id
            FROM fault_tickets t
            JOIN rework_orders r ON r.ticket_id = t.id
            JOIN acceptance_records a ON a.id = r.source_acceptance_id
            WHERE t.ticket_no = 'FT-DEMO-0008'
            ORDER BY r.round_no
        """).fetchall() == [
            ("MANUAL_REVIEW", 3, 1, "CANCELLED", False, "REJECTED", True),
            ("MANUAL_REVIEW", 3, 2, "CANCELLED", False, "REJECTED", True),
            ("MANUAL_REVIEW", 3, 3, "IN_MANUAL_REVIEW", True, "REJECTED", True),
        ]
        assert connection.execute(
            "UPDATE fault_tickets SET title = 'Edited after import' "
            "WHERE ticket_no = 'FT-2026-0001' RETURNING title"
        ).fetchone() == ("Edited after import",)
        connection.execute("SELECT setval('roles_id_seq', 1000, true)")
        connection.execute(
            "INSERT INTO maintenance_regions(id, region_code, name) "
            "VALUES (1000, 'TASK147-EXPLICIT', 'Explicit ID')"
        )
        before_replay = _seeded_rows(connection)
        replay = run_psql(*rich_options)
        assert replay.returncode == 0, replay.stderr
        assert _seeded_rows(connection) == before_replay
        max_id = connection.execute(
            "SELECT max(id) FROM maintenance_regions"
        ).fetchone()
        assert max_id == (1000,)
        inserted = connection.execute(
            "INSERT INTO maintenance_regions(region_code, name) "
            "VALUES ('TASK147-NEXT', 'Next ID') RETURNING id"
        ).fetchone()
        assert inserted is not None and inserted[0] > max_id[0]
        assert connection.execute(
            "SELECT last_value >= 1000 FROM roles_id_seq"
        ).fetchone() == (True,)

        scope_id = """
            SELECT s.id FROM scope_authorizations s
            JOIN accounts a ON a.id = s.account_id
            JOIN maintenance_regions r ON r.id = s.region_id
            WHERE a.username = %s AND r.region_code = 'ZZ-JS-01' AND s.scope_type = %s
        """
        (inspector_scope,) = connection.execute(
            scope_id, ("inspector1", "INSPECT")
        ).fetchall()
        assert connection.execute(
            "UPDATE scope_authorizations SET is_active = false WHERE id = %s "
            "RETURNING is_active",
            inspector_scope,
        ).fetchone() == (False,)
        before_revoked = _seeded_rows(connection)
        revoked = run_psql(*rich_options)
        assert revoked.returncode == 3, revoked.stderr
        assert (
            "演示授权缺失、已撤销或不在有效期: inspector1/ZZ-JS-01/INSPECT"
            in revoked.stderr
        )
        assert _seeded_rows(connection) == before_revoked
        connection.execute(
            "UPDATE scope_authorizations SET is_active = true WHERE id = %s",
            inspector_scope,
        )

        (technician_scope,) = connection.execute(
            scope_id, ("tech1", "REPAIR")
        ).fetchall()
        assert connection.execute(
            "UPDATE scope_authorizations "
            "SET valid_from = now() - interval '3 days', "
            "valid_to = now() - interval '1 day' WHERE id = %s "
            "RETURNING is_active, valid_to < now()",
            technician_scope,
        ).fetchone() == (True, True)
        before_expired = _seeded_rows(connection)
        expired = run_psql(*rich_options)
        assert expired.returncode == 3, expired.stderr
        assert (
            "演示授权缺失、已撤销或不在有效期: tech1/ZZ-JS-01/REPAIR" in expired.stderr
        )
        assert _seeded_rows(connection) == before_expired
