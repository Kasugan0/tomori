"""Opt-in regressions using three caller-provisioned, marked empty databases.

Set TASK166_OPT_IN=1. For each of TASK166_ACTIVE, TASK166_INACTIVE and
TASK166_SEED set _URL, _DISPOSABLE=1, _CONFIRM_URL and _INSTANCE_TOKEN as
required by verify_disposable_database. Database names must respectively be
 task166_active_<uuid4hex>, task166_inactive_<uuid4hex>, task166_seed_<uuid4hex>.
The caller creates and removes the databases and sets their identity comments.
"""

from __future__ import annotations

import asyncio
import os
import re
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from fastapi import Response
from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from integration.conftest import verify_disposable_database
from tomori.api.deps import CurrentPrincipal, RequestContext
from tomori.api.v1.master_data import create_business_rule
from tomori.models.account import Account
from tomori.models.account_role import AccountRole
from tomori.models.role import Role
from tomori.schemas.master_data import BusinessRuleCreateIn

ROOT = Path(__file__).resolve().parents[2]
REV3 = "0003_circular_fk_scheme_b"
REV4 = "0004_business_rules_seed"
RULE_ROWS = "SELECT to_jsonb(rule) FROM business_rules AS rule ORDER BY id"
REFUSAL = "Cannot downgrade: later business rule versions exist"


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


async def _publish_with_pending_downgrade(
    raw: str, kind: str
) -> list[tuple[object, ...]]:
    engine = create_async_engine(raw, connect_args={"connect_timeout": 5})
    try:
        with ThreadPoolExecutor(max_workers=1) as worker:
            async with (
                engine.begin() as publisher,
                # Hold the publication's writes until PostgreSQL reports the downgrade
                # waiting.
                AsyncSession(
                    bind=publisher, join_transaction_mode="rollback_only"
                ) as session,
            ):
                actor = Account(
                    username="rule-publisher", password_hash="unused", full_name="Admin"
                )
                session.add(actor)
                await session.flush()
                role_id = await session.scalar(
                    select(Role.id).where(Role.code == "ADMIN")
                )
                assert role_id is not None
                session.add(AccountRole(account_id=actor.id, role_id=role_id))
                await session.flush()
                published = await create_business_rule(
                    BusinessRuleCreateIn(
                        rule_code="ai_candidate_ttl_hours", rule_value={"ttl_hours": 48}
                    ),
                    Response(),
                    principal=CurrentPrincipal(actor, "ADMIN", actor.token_version),
                    session=session,
                    ctx=RequestContext(
                        str(uuid.uuid4()), "POST", "/api/v1/business-rules", None, None
                    ),
                )
                assert published.version == 2 and published.is_active
                before = [
                    tuple(row) for row in await publisher.execute(text(RULE_ROWS))
                ]
                assert len(before) == 6
                publisher_pid = await publisher.scalar(text("SELECT pg_backend_pid()"))
                assert isinstance(publisher_pid, int)
                downgrade = worker.submit(_migrate, raw, kind, "downgrade", REV3)
                async with engine.connect() as observer, asyncio.timeout(15):
                    waiter_query = text(
                        """
                        SELECT locks.pid FROM pg_locks AS locks
                        WHERE locks.locktype = 'relation' """
                        """AND locks.mode = 'ExclusiveLock'
                          AND NOT locks.granted AND """
                        """locks.relation = 'business_rules'::regclass
                          AND locks.database = (SELECT oid FROM pg_database
                                                WHERE datname = current_database())
                          AND :publisher_pid = ANY(pg_blocking_pids(locks.pid))
                    """
                    )
                    while True:
                        waiter_pid = await observer.scalar(
                            waiter_query, {"publisher_pid": publisher_pid}
                        )
                        if waiter_pid is not None:
                            break
                        assert not downgrade.done(), (
                            "downgrade finished without the expected wait"
                        )
                        await asyncio.sleep(0.02)
                    assert waiter_pid != publisher_pid
                    assert (
                        await observer.scalar(
                            text("SELECT count(*) FROM business_rules")
                        )
                        == 5
                    )
            with pytest.raises(DBAPIError, match=REFUSAL):
                await asyncio.wait_for(asyncio.wrap_future(downgrade), timeout=15)
    finally:
        await engine.dispose()
    return before


@pytest.mark.parametrize(("kind", "active"), [("active", True), ("inactive", False)])
def test_0004_rejects_later_rule_versions(kind: str, active: bool) -> None:
    raw = _url(kind)
    with _connect(raw, kind) as connection:
        _ensure_empty(connection)
    _migrate(raw, kind, "upgrade", REV4)
    if active:
        rule_code = "ai_candidate_ttl_hours"
        before = asyncio.run(_publish_with_pending_downgrade(raw, kind))
    else:
        rule_code = "grading_rules"
        with _connect(raw, kind) as connection:
            connection.execute(
                "INSERT INTO business_rules (rule_code, version, rule_value, "
                "is_active) "
                "VALUES (%s, 2, '{\"test\": true}'::jsonb, false)",
                (rule_code,),
            )
            before = connection.execute(RULE_ROWS).fetchall()
            assert len(before) == 6
        with pytest.raises(DBAPIError, match=REFUSAL):
            _migrate(raw, kind, "downgrade", REV3)
    with _connect(raw, kind) as connection:
        assert connection.execute(
            "SELECT version_num FROM alembic_version"
        ).fetchone() == (REV4,)
        assert connection.execute(RULE_ROWS).fetchall() == before
        assert connection.execute(
            (
                "SELECT version, is_active FROM business_rules WHERE rule_code=%s "
                "ORDER BY version"
            ),
            (rule_code,),
        ).fetchall() == [(1, not active), (2, active)]
        connection.execute(
            "DELETE FROM business_rules WHERE rule_code=%s AND version=2", (rule_code,)
        )
    _migrate(raw, kind, "downgrade", REV3)
    with _connect(raw, kind) as connection:
        assert connection.execute(
            "SELECT version_num FROM alembic_version"
        ).fetchone() == (REV3,)
        assert connection.execute("SELECT count(*) FROM business_rules").fetchone() == (
            0,
        )
    _migrate(raw, kind, "upgrade", REV4)
    with _connect(raw, kind) as connection:
        assert connection.execute(
            "SELECT version_num FROM alembic_version"
        ).fetchone() == (REV4,)
        assert connection.execute(
            "SELECT count(*), count(*) FILTER (WHERE version=1 AND is_active) FROM "
            "business_rules"
        ).fetchone() == (5, 5)


def _load_schema_sql(path: Path, *, seen: set[Path] | None = None) -> str:
    resolved = path.resolve()
    visited = set() if seen is None else set(seen)
    if resolved in visited:
        raise ValueError(f"Circular \\ir include detected: {resolved}")
    visited.add(resolved)
    parts: list[str] = []
    for line in resolved.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped.startswith("\\ir "):
            include_rel = stripped[4:].strip().strip("'\"")
            parts.append(_load_schema_sql(resolved.parent / include_rel, seen=visited))
        elif stripped.startswith("\\"):
            continue
        else:
            parts.append(line)
    return "\n".join(parts)


def test_schema_then_seed_in_same_session() -> None:
    raw = _url("seed")
    schema = _load_schema_sql(ROOT / "src/database/schema.sql")
    seed = (ROOT / "src/database/seed.sql").read_text(encoding="utf-8")
    tickets_query = "SELECT id, ticket_no FROM public.fault_tickets ORDER BY ticket_no"
    scopes_query = (
        "SELECT s.id, a.username, s.scope_type, r.region_code FROM "
        "public.scope_authorizations s "
        "JOIN public.accounts a ON a.id=s.account_id "
        "JOIN public.maintenance_regions r ON r.id=s.region_id "
        "WHERE s.is_active ORDER BY a.username, s.scope_type, r.region_code"
    )
    with _connect(raw, "seed") as connection:
        _ensure_empty(connection)
        connection.execute(schema)
        assert connection.execute("SHOW search_path").fetchone() == ("",)
        with connection.transaction():
            connection.execute("SET LOCAL tomori.seed_profile = 'basic'")
            connection.execute(seed, prepare=False)
        assert connection.execute("SHOW search_path").fetchone() == ("",)
        assert connection.execute("SELECT count(*) FROM public.roles").fetchone() == (
            3,
        )
        assert connection.execute(
            "SELECT count(*) FROM public.business_rules"
        ).fetchone() == (5,)
        scopes = connection.execute(scopes_query).fetchall()
        assert [row[1:] for row in scopes] == [
            ("admin", "MANAGE", "ZZ-JS-01"),
            ("admin", "MANAGE", "ZZ-ZD-01"),
            ("inspector1", "INSPECT", "ZZ-JS-01"),
            ("inspector2", "INSPECT", "ZZ-ZD-01"),
            ("tech1", "REPAIR", "ZZ-JS-01"),
            ("tech2", "REPAIR", "ZZ-JS-01"),
            ("tech2", "REPAIR", "ZZ-ZD-01"),
        ]
        tickets = connection.execute(tickets_query).fetchall()
        assert [row[1] for row in tickets] == [
            "FT-2026-0001",
            "FT-2026-0002",
            *(f"FT-DEMO-{number:04d}" for number in range(1, 6)),
        ]
        with connection.transaction():
            connection.execute("SET LOCAL tomori.seed_profile = 'basic'")
            connection.execute(seed, prepare=False)
        assert connection.execute("SHOW search_path").fetchone() == ("",)
        assert connection.execute(scopes_query).fetchall() == scopes
        assert connection.execute(tickets_query).fetchall() == tickets
