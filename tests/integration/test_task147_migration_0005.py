"""Opt-in migration test. Supply an empty, disposable local PostgreSQL database.

Set TASK147_MIGRATION_OPT_IN=1 and TASK147_MIGRATION_DATABASE_URL to an
psycopg URL whose database name is task147_migration_<32 lowercase UUID4 hex>.
The caller owns provisioning and removal; this test never creates or drops a database.
"""

from __future__ import annotations

import asyncio
import ipaddress
import os
import re
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine
from sqlalchemy.pool import NullPool

from integration.conftest import verify_disposable_database

BACKEND = Path(__file__).resolve().parents[2] / "src" / "backend"
REV4 = "0004_business_rules_seed"
REV5 = "0005_confirmation_actor"
CHECK = "ck_fault_tickets_inspector_confirmation_serialized"
FKS = (
    "fk_fault_tickets_cancelled_by_account_id_accounts",
    "fk_rework_orders_manual_review_decided_by_account_id_accounts",
)


def _url() -> str:
    if os.environ.get("TASK147_MIGRATION_OPT_IN") != "1":
        pytest.skip("set TASK147_MIGRATION_OPT_IN=1 for the disposable migration database")
    raw = os.environ.get("TASK147_MIGRATION_DATABASE_URL")
    if not raw:
        raise RuntimeError("TASK147_MIGRATION_DATABASE_URL is required")
    if "?" in raw or "#" in raw:
        raise ValueError("expected a clean psycopg TCP URL without query or fragment")
    url = make_url(raw)
    if url.drivername != "postgresql+psycopg" or url.query or not url.host:
        raise ValueError("expected an psycopg TCP URL without query parameters")
    try:
        host = ipaddress.ip_address(url.host)
    except ValueError as exc:
        raise ValueError("database host must be a literal loopback IP") from exc
    if not host.is_loopback:
        raise ValueError("database host must be loopback")
    match = re.fullmatch(r"task147_migration_([0-9a-f]{32})", url.database or "")
    if not match or uuid.UUID(hex=match.group(1)).version != 4:
        raise ValueError("database name must contain a random UUID4 hex suffix")
    return raw


def _migrate(url: str, direction: str, revision: str) -> None:
    verify_disposable_database(url, "TASK147_MIGRATION")
    config = Config(str(BACKEND / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    getattr(command, direction)(config, revision)


async def _run[T](url: str, operation: Callable[[AsyncConnection], Awaitable[T]]) -> T:
    verify_disposable_database(url, "TASK147_MIGRATION")
    engine = create_async_engine(url, poolclass=NullPool)
    try:
        async with engine.begin() as connection:
            return await operation(connection)
    finally:
        await engine.dispose()


async def _ensure_empty(connection: AsyncConnection, expected_db: str | None) -> None:
    row = (
        await connection.execute(text("SELECT current_database(), inet_server_addr()::text"))
    ).one()
    if row[0] != expected_db or not row[1]:
        raise RuntimeError("connected database or server address does not match the safety guard")
    objects = (
        await connection.execute(
            text("""
        SELECT n.nspname, c.relname FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
        UNION ALL
        SELECT nspname, '<schema>' FROM pg_namespace
        WHERE nspname !~ '^pg_' AND nspname NOT IN ('information_schema', 'public')
        UNION ALL
        SELECT n.nspname, p.proname FROM pg_proc p
        JOIN pg_namespace n ON n.oid = p.pronamespace
        WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
        UNION ALL
        SELECT n.nspname, t.typname FROM pg_type t
        JOIN pg_namespace n ON n.oid = t.typnamespace
        WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
    """)
        )
    ).all()
    if objects:
        raise RuntimeError("migration database is not empty")


async def _seed(connection: AsyncConnection) -> None:
    await connection.execute(
        text("""
        INSERT INTO accounts (id, username, password_hash, full_name)
        VALUES (1, 'task147_actor', 'unused', 'Actor')
    """)
    )
    await connection.execute(
        text("""
        INSERT INTO maintenance_regions (id, region_code, name)
        VALUES (1, 'task147', 'Region')
    """)
    )
    await connection.execute(
        text("""
        INSERT INTO lighting_points
            (id, point_code, region_id, name, road_name, longitude, latitude)
        VALUES (1, 'task147', 1, 'Point', 'Road', 0, 0)
    """)
    )
    for ticket_id in range(1, 4):
        await connection.execute(
            text("""
            INSERT INTO fault_tickets
                (id, ticket_no, region_id, lighting_point_id, report_source,
                 fault_type, title, status, reporter_account_id,
                 confirmed_by_inspector, confirmed_by_inspector_id, confirmed_at,
                 cancel_reason, cancelled_by_account_id, cancelled_at)
            VALUES (:id, :ticket_no, 1, 1, 'AI_CANDIDATE', 'LAMP_OUT', 'Test',
                    'CANCELLED', 1, true, 1, '2026-01-01T00:00:00Z',
                    'cancelled', 1, '2026-01-01T00:00:00Z')
        """),
            {"id": ticket_id, "ticket_no": f"task147-{ticket_id}"},
        )
    for ticket_id, destination in (
        (1, "CANCELLED"),
        (3, "CANCELLED"),
        (3, "PENDING_DISPATCH"),
    ):
        await connection.execute(
            text("""
            INSERT INTO audit_logs
                (request_id, action, resource_type, resource_id, ticket_id,
                 method, path, response_status, business_snapshot_json)
            VALUES (CAST(:request_id AS uuid), 'TRANSITION', 'FAULT_TICKET', :id, :id,
                    'PATCH', '/test', 200,
                    jsonb_build_object('from_status', 'AI_CANDIDATE_PENDING',
                                       'to_status', CAST(:destination AS text)))
        """),
            {
                "request_id": str(uuid.uuid4()),
                "id": ticket_id,
                "destination": destination,
            },
        )


async def _state(connection: AsyncConnection) -> tuple[str, dict[str, str]]:
    revision = (
        await connection.execute(text("SELECT version_num FROM alembic_version"))
    ).scalar_one()
    constraints = {
        row[0]: row[1]
        for row in (
            await connection.execute(
                text("""
        SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint
        WHERE connamespace = 'public'::regnamespace AND conname IN (:check, :fk1, :fk2)
    """),
                {"check": CHECK, "fk1": FKS[0], "fk2": FKS[1]},
            )
        ).all()
    }
    assert set(constraints) == {CHECK, *FKS}
    return revision, constraints


async def _verify_upgrade_and_add_ticket(connection: AsyncConnection) -> None:
    rows = (
        await connection.execute(
            text("""
        SELECT id, confirmed_by_inspector, confirmed_by_inspector_id,
               confirmed_at, cancelled_at FROM fault_tickets ORDER BY id
    """)
        )
    ).all()
    assert len(rows) == 3
    assert rows[0][1:4] == (False, None, None)
    for row in rows[1:]:
        assert row[1] is True and row[2] == 1 and row[3] == row[4]
    repairs = (
        await connection.execute(
            text("""
        SELECT ticket_id, business_snapshot_json FROM audit_logs
        WHERE action = 'CONFIRMATION_FACT_CORRECTED' ORDER BY ticket_id
    """)
        )
    ).all()
    assert len(repairs) == 1 and repairs[0][0] == 1
    snapshot = repairs[0][1]
    assert snapshot["migration"] == REV5
    assert snapshot["reason"] == "audited_unconfirmed_candidate_cancellation"
    assert snapshot["previous_confirmed_by_inspector"] is True
    assert snapshot["previous_confirmed_by_inspector_id"] == 1
    assert snapshot["previous_confirmed_at"].startswith("2026-01-01T00:00:00")
    assert snapshot["confirmed_by_inspector"] is False
    await connection.execute(
        text("""
        UPDATE fault_tickets SET status = 'AI_CANDIDATE_PENDING',
            cancel_reason = NULL, cancelled_by_account_id = NULL, cancelled_at = NULL
        WHERE id = 1
    """)
    )
    await connection.execute(
        text("""
        INSERT INTO fault_tickets
            (id, ticket_no, region_id, lighting_point_id, report_source, fault_type,
             title, status, reporter_account_id, confirmed_by_inspector,
             cancel_reason, cancelled_by_account_id, cancelled_at)
        VALUES (4, 'task147-4', 1, 1, 'AI_CANDIDATE', 'LAMP_OUT', 'Test',
                'CANCELLED', 1, false, 'cancelled', 1, now())
    """)
    )


async def _make_downgrade_acceptable(connection: AsyncConnection) -> None:
    await connection.execute(text("DELETE FROM fault_tickets WHERE id = 4"))


def test_migration_0005_confirmation_repair_and_round_trip() -> None:
    url = _url()
    verify_disposable_database(url, "TASK147_MIGRATION")
    asyncio.run(_run(url, lambda connection: _ensure_empty(connection, make_url(url).database)))
    _migrate(url, "upgrade", "0001_initial_schema")
    _migrate(url, "upgrade", REV4)
    old_revision, old_constraints = asyncio.run(_run(url, _state))
    assert old_revision == REV4
    assert all("ON DELETE SET NULL" in old_constraints[fk] for fk in FKS)
    asyncio.run(_run(url, _seed))
    _migrate(url, "upgrade", REV5)
    asyncio.run(_run(url, _verify_upgrade_and_add_ticket))
    revision, upgraded_constraints = asyncio.run(_run(url, _state))
    assert revision == REV5
    assert all("ON DELETE RESTRICT" in upgraded_constraints[fk] for fk in FKS)
    assert upgraded_constraints[CHECK] != old_constraints[CHECK]
    with pytest.raises(Exception, match="Cannot downgrade: cancelled unconfirmed tickets exist"):
        _migrate(url, "downgrade", REV4)
    assert asyncio.run(_run(url, _state)) == (revision, upgraded_constraints)
    asyncio.run(_run(url, _make_downgrade_acceptable))
    _migrate(url, "downgrade", REV4)
    assert asyncio.run(_run(url, _state)) == (REV4, old_constraints)
    _migrate(url, "upgrade", REV5)
    assert asyncio.run(_run(url, _state)) == (REV5, upgraded_constraints)
