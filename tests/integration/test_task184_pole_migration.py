"""Opt-in round trip against a caller-provisioned, empty local PostgreSQL database.

Set TASK184_MIGRATION_OPT_IN=1 and TASK184_MIGRATION_DATABASE_URL to a
postgresql+psycopg URL for task184_migration_<UUID4 hex>. The disposable
instance marker and confirmation required by verify_disposable_database also apply.
The caller owns provisioning and removal of the database.
"""

from __future__ import annotations

import asyncio
import ipaddress
import os
import re
import uuid
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.engine import Row, make_url
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine
from sqlalchemy.pool import NullPool

from integration.conftest import verify_disposable_database
from integration.test_task147_migration_0005 import _ensure_empty

BACKEND = Path(__file__).resolve().parents[2] / "src" / "backend"
REV5 = "0005_confirmation_actor"
REV6 = "0006_point_pole_number"
PREFIX = "TASK184_MIGRATION"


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
    match = re.fullmatch(r"task184_migration_([0-9a-f]{32})", url.database or "")
    if not match or uuid.UUID(hex=match.group(1)).version != 4:
        raise ValueError("database name must contain a random UUID4 hex suffix")
    return raw


def _migrate(url: str, direction: str, revision: str) -> None:
    verify_disposable_database(url, PREFIX)
    config = Config(str(BACKEND / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    getattr(command, direction)(config, revision)


async def _run[T](url: str, operation: Callable[[AsyncConnection], Awaitable[T]]) -> T:
    verify_disposable_database(url, PREFIX)
    engine = create_async_engine(url, poolclass=NullPool)
    try:
        async with engine.begin() as connection:
            return await operation(connection)
    finally:
        await engine.dispose()


async def _seed(connection: AsyncConnection, code: str) -> None:
    region_id = (
        await connection.execute(
            text(
                "INSERT INTO maintenance_regions (region_code, name) "
                "VALUES (:code, 'Task 184 region') RETURNING id"
            ),
            {"code": code},
        )
    ).scalar_one()
    await connection.execute(
        text(
            "INSERT INTO lighting_points "
            "(point_code, region_id, name, road_name, longitude, latitude) "
            "VALUES (:code, :region_id, 'Historical point', 'Road', 0, 0)"
        ),
        {"code": code, "region_id": region_id},
    )


async def _state(
    connection: AsyncConnection,
) -> tuple[
    str, Sequence[Row[Any]], Sequence[Row[Any]], Sequence[Row[Any]], Sequence[Row[Any]]
]:
    revision = (
        await connection.execute(text("SELECT version_num FROM alembic_version"))
    ).scalar_one()
    columns = (
        await connection.execute(
            text(
                """
        SELECT column_name, data_type, character_maximum_length, """
                """is_nullable, column_default
        FROM information_schema.columns WHERE table_schema = 'public'
        AND table_name = 'lighting_points' ORDER BY ordinal_position
    """
            )
        )
    ).all()
    constraints = (
        await connection.execute(
            text("""
        SELECT c.relname, p.conname, pg_get_constraintdef(p.oid)
        FROM pg_constraint p JOIN pg_class c ON c.oid = p.conrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public' ORDER BY c.relname, p.conname
    """)
        )
    ).all()
    points = (
        await connection.execute(text("SELECT * FROM lighting_points ORDER BY id"))
    ).all()
    regions = (
        await connection.execute(text("SELECT * FROM maintenance_regions ORDER BY id"))
    ).all()
    return revision, columns, constraints, points, regions


async def _set_pole(connection: AsyncConnection, code: str, pole: str | None) -> None:
    result = await connection.execute(
        text("UPDATE lighting_points SET pole_number = :pole WHERE point_code = :code"),
        {"pole": pole, "code": code},
    )
    assert result.rowcount == 1


async def _delete_point(connection: AsyncConnection, code: str) -> None:
    await connection.execute(
        text("DELETE FROM lighting_points WHERE point_code = :code"), {"code": code}
    )


async def _cleanup(connection: AsyncConnection, code: str) -> None:
    await _delete_point(connection, code)
    await connection.execute(
        text("DELETE FROM maintenance_regions WHERE region_code = :code"),
        {"code": code},
    )


def test_pole_migration_round_trip() -> None:
    url = _url()
    verify_disposable_database(url, PREFIX)
    asyncio.run(
        _run(url, lambda connection: _ensure_empty(connection, make_url(url).database))
    )
    _migrate(url, "upgrade", REV5)
    code = f"t184-{uuid.uuid4().hex[:24]}"
    try:
        asyncio.run(_run(url, lambda connection: _seed(connection, code)))
        before = asyncio.run(_run(url, _state))
        assert before[0] == REV5
        _migrate(url, "upgrade", REV6)
        upgraded = asyncio.run(_run(url, _state))
        assert upgraded[0] == REV6
        assert upgraded[1][-1][:4] == ("pole_number", "character varying", 64, "YES")
        assert upgraded[2] == before[2]
        assert upgraded[3][0][:-1] == before[3][0]
        assert upgraded[3][0][-1] is None
        assert upgraded[4] == before[4]
        asyncio.run(_run(url, lambda connection: _set_pole(connection, code, "P-184")))
        populated = asyncio.run(_run(url, _state))
        with pytest.raises(
            Exception,
            match="Cannot downgrade: lighting_points.pole_number contains data",
        ):
            _migrate(url, "downgrade", REV5)
        assert asyncio.run(_run(url, _state)) == populated
        asyncio.run(_run(url, lambda connection: _set_pole(connection, code, None)))
        _migrate(url, "downgrade", REV5)
        assert asyncio.run(_run(url, _state)) == before
        _migrate(url, "upgrade", REV6)
        assert asyncio.run(_run(url, _state)) == upgraded
        asyncio.run(_run(url, lambda connection: _delete_point(connection, code)))
        empty = asyncio.run(_run(url, _state))
        assert not empty[3]
        _migrate(url, "downgrade", REV5)
        downgraded_empty = asyncio.run(_run(url, _state))
        assert downgraded_empty == (REV5, before[1], before[2], [], before[4])
        _migrate(url, "upgrade", REV6)
        assert asyncio.run(_run(url, _state)) == empty
    finally:
        asyncio.run(_run(url, lambda connection: _cleanup(connection, code)))
