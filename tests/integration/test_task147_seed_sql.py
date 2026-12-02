"""SQL seed replay regressions; opt in only with a freshly created isolated database."""

from __future__ import annotations

import os
import re
from pathlib import Path

import psycopg
import pytest
from sqlalchemy.engine import make_url

ROOT = Path(__file__).resolve().parents[2]


def test_sql_seed_preserves_revocation_and_sequence() -> None:
    raw = os.environ.get("TASK147_SEED_DSN")
    if not raw:
        pytest.skip("requires an explicitly provisioned throwaway seed database")
    url = make_url(raw)
    if not (
        url.host == "127.0.0.1"
        and url.port
        and url.port != 25432
        and url.database
        and re.fullmatch(r"task147_seed_[0-9a-f]{32}", url.database)
    ):
        pytest.fail("seed test requires its own randomly named isolated database")
    schema = (ROOT / "src/database/schema.sql").read_text(encoding="utf-8")
    schema = "\n".join(
        line for line in schema.splitlines() if not line.startswith("\\")
    )
    seed = (ROOT / "src/database/seed.sql").read_text(encoding="utf-8")
    dsn = url.set(drivername="postgresql").render_as_string(hide_password=False)
    with psycopg.connect(dsn, autocommit=True) as connection:
        assert connection.execute("SELECT current_database()").fetchone() == (
            url.database,
        )
        assert connection.execute("SELECT to_regclass('public.roles')").fetchone() == (
            None,
        )
        connection.execute(schema)
        connection.execute("SET search_path TO public")
        connection.execute(
            "INSERT INTO roles(id,code,name) VALUES (1,'INSPECTOR','fixture')"
        )
        connection.execute(seed)
        roles: dict[str, int] = dict(
            connection.execute("SELECT code,id FROM roles").fetchall()
        )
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
        connection.execute(
            "SELECT setval(pg_get_serial_sequence('roles','id'), 1000, true)"
        )
        connection.execute(seed)
        assert connection.execute(query).fetchone() == (0, 1)
        expired = connection.execute(
            "SELECT count(*), count(*) FILTER (WHERE valid_to < now()) "
            "FROM scope_authorizations s JOIN accounts a ON a.id=s.account_id "
            "WHERE a.username='tech1'"
        ).fetchone()
        assert expired == (1, 1)
        sequence = connection.execute("SELECT last_value FROM roles_id_seq").fetchone()
        assert sequence is not None and sequence[0] >= 1000
