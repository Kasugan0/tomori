"""Exercise the public demo seed's PostgreSQL lock and transaction behavior."""

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from uuid import uuid4

import pytest
from psycopg.errors import LockNotAvailable
from sqlalchemy import event, select, text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession
from sqlalchemy.sql import Executable

from integration.conftest import reset_to_post_migration_baseline
from tomori.models.maintenance_region import MaintenanceRegion
from tomori.services.seeding import _DEMO_SEED_ADVISORY_LOCK_KEY, seed_demo_data

_BACKEND_PID = text("SELECT pg_backend_pid()")
_LOCK_TIMEOUT = text("SHOW lock_timeout")
_ADVISORY_LOCK = text("SELECT pg_advisory_xact_lock(CAST(:key AS bigint))")


@contextmanager
def _observe_seed_lock_timeout(connection: Connection | None) -> Iterator[list[str]]:
    assert connection is not None
    observed: list[str] = []

    def observe(
        conn: Connection,
        statement: Executable,
        _multiparams: object,
        params: dict[str, object],
        _execution_options: object,
    ) -> None:
        if (
            _DEMO_SEED_ADVISORY_LOCK_KEY in params.values()
            and "pg_advisory_xact_lock(" in str(statement)
        ):
            # exec_driver_sql skips before_execute and reads the GUC on this
            # transaction.
            observed.append(conn.exec_driver_sql("SHOW lock_timeout").scalar_one())

    event.listen(connection, "before_execute", observe)
    try:
        yield observed
    finally:
        event.remove(connection, "before_execute", observe)


async def _holds_seed_lock(observer: AsyncConnection, pid: int) -> bool:
    return bool(
        await observer.scalar(
            text(
                "SELECT EXISTS (SELECT 1 FROM pg_locks "
                "WHERE pid = :pid AND locktype = 'advisory' AND mode = 'ExclusiveLock' "
                "AND granted AND classid = :high AND objid = :low AND objsubid = 1)"
            ),
            {
                "pid": pid,
                "high": _DEMO_SEED_ADVISORY_LOCK_KEY >> 32,
                "low": _DEMO_SEED_ADVISORY_LOCK_KEY & 0xFFFFFFFF,
            },
        )
    )


async def test_seed_lock_timeout_rolls_back_callers_transaction(
    async_engine: AsyncEngine,
) -> None:
    async with (
        async_engine.connect() as contender,
        async_engine.connect() as holder,
        async_engine.connect() as observer,
        AsyncSession(bind=contender) as session,
    ):
        # Persist the caller setting across rollback while keeping the same backend
        # checked out.
        await contender.execute(text("SET SESSION lock_timeout = '750ms'"))
        await contender.execute(text("SET SESSION statement_timeout = '0'"))
        await contender.commit()

        contender_pid = (await session.execute(_BACKEND_PID)).scalar_one()
        holder_pid = (await holder.execute(_BACKEND_PID)).scalar_one()
        observer_pid = (await observer.execute(_BACKEND_PID)).scalar_one()
        assert len({contender_pid, holder_pid, observer_pid}) == 3
        assert await session.scalar(_LOCK_TIMEOUT) == "750ms"

        marker = MaintenanceRegion(
            region_code=f"T184-{uuid4().hex[:20]}", name="Seed rollback marker", level=1
        )
        session.add(marker)
        await session.flush()
        marker_query = select(MaintenanceRegion.id).where(
            MaintenanceRegion.region_code == marker.region_code
        )
        assert await session.scalar(marker_query) == marker.id
        assert await observer.scalar(marker_query) is None

        await session.execute(_ADVISORY_LOCK, {"key": -int(uuid4().hex[:15], 16) - 1})
        contender_has_advisory_lock = text(
            "SELECT EXISTS (SELECT 1 FROM pg_locks "
            "WHERE pid = :pid AND locktype = 'advisory' AND granted)"
        ).bindparams(pid=contender_pid)
        assert await observer.scalar(contender_has_advisory_lock) is True

        await holder.execute(_ADVISORY_LOCK, {"key": _DEMO_SEED_ADVISORY_LOCK_KEY})
        assert await _holds_seed_lock(observer, holder_pid)
        with _observe_seed_lock_timeout(contender.sync_connection) as observed:
            async with asyncio.timeout(10):
                with pytest.raises(OperationalError) as error:
                    await seed_demo_data(session, include_scenarios=False)

        origin = error.value.orig
        assert isinstance(origin, LockNotAvailable)
        assert origin.sqlstate == "55P03"
        assert error.value.statement is not None
        assert "pg_advisory_xact_lock(" in error.value.statement
        assert observed == ["750ms"]
        assert await _holds_seed_lock(observer, holder_pid)
        assert not session.in_transaction()
        assert not contender.in_transaction()
        assert await observer.scalar(marker_query) is None
        assert await observer.scalar(contender_has_advisory_lock) is False
        assert await contender.scalar(_BACKEND_PID) == contender_pid
        assert await contender.scalar(_LOCK_TIMEOUT) == "750ms"


@pytest.mark.parametrize(
    ("caller_timeout", "seed_timeout"),
    [("0", "5s"), ("12s", "5s"), ("750ms", "750ms")],
    ids=["disabled", "above-cap", "below-cap"],
)
async def test_seed_success_restores_lock_timeout_in_callers_transaction(
    async_engine: AsyncEngine, caller_timeout: str, seed_timeout: str
) -> None:
    await reset_to_post_migration_baseline(async_engine)
    async with (
        async_engine.connect() as observer,
        AsyncSession(async_engine) as session,
    ):
        await session.execute(
            text("SELECT set_config('lock_timeout', :timeout, true)"),
            {"timeout": caller_timeout},
        )
        assert await session.scalar(_LOCK_TIMEOUT) == caller_timeout
        contender_pid = (await session.execute(_BACKEND_PID)).scalar_one()
        assert await observer.scalar(_BACKEND_PID) != contender_pid
        transaction_id = text("SELECT CAST(pg_current_xact_id() AS text)")
        xid = (await session.execute(transaction_id)).scalar_one()
        assert not await _holds_seed_lock(observer, contender_pid)

        connection = await session.connection()
        with _observe_seed_lock_timeout(connection.sync_connection) as observed:
            counts = await seed_demo_data(session, include_scenarios=False)

        assert counts["regions"] > 0
        assert counts["accounts"] > 0
        assert observed == [seed_timeout]
        assert session.in_transaction()
        assert await session.scalar(transaction_id) == xid
        assert await session.scalar(_LOCK_TIMEOUT) == caller_timeout
        assert await _holds_seed_lock(observer, contender_pid)

        await session.rollback()
        assert not await _holds_seed_lock(observer, contender_pid)
