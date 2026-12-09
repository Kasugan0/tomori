from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import cast
from unittest.mock import AsyncMock, Mock, create_autospec, patch

import pytest
from sqlalchemy import Connection, ScalarResult
from sqlalchemy.engine import RootTransaction
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession, create_async_engine

from tomori.models.scope_authorization import ScopeAuthorization
from tomori.services.scope_locks import ScopeKey, acquire_scope_locks

KEY: ScopeKey = (1, 1, "x")


@asynccontextmanager
async def offline_session() -> AsyncIterator[tuple[AsyncSession, Mock, AsyncMock]]:
    engine = create_async_engine("postgresql+psycopg://localhost/test")
    connection = create_autospec(AsyncConnection, instance=True)
    connection.in_transaction.return_value = True
    connection.in_nested_transaction.return_value = False
    connection.sync_connection = create_autospec(Connection, instance=True)
    root = create_autospec(RootTransaction, instance=True)
    root.is_active = True
    connection.sync_connection.get_transaction.return_value = root
    execute = AsyncMock()
    async with AsyncSession(engine) as session:

        async def connect() -> AsyncConnection:
            if not session.in_transaction():
                await session.begin()
            return cast(AsyncConnection, connection)

        with (
            patch.object(session, "connection", AsyncMock(side_effect=connect)),
            patch.object(session, "execute", execute),
        ):
            yield session, connection, execute
    await engine.dispose()


def test_batch_order_merge_empty_scope_and_transaction_lifecycle() -> None:
    async def run() -> None:
        async with offline_session() as (session, _, execute):
            locks = await acquire_scope_locks(
                session,
                [((2, 1, ""), "shared"), (KEY, "shared"), (KEY, "exclusive")],
            )
            calls = execute.call_args_list
            assert [call.args[1]["lock_name"] for call in calls] == [
                "tomori:scope:1:1:x",
                "tomori:scope:2:1:",
            ]
            assert "pg_advisory_xact_lock(" in str(calls[0].args[0])
            assert "pg_advisory_xact_lock_shared(" in str(calls[1].args[0])
            locks.require(KEY, "exclusive")
            with pytest.raises(RuntimeError):
                locks.require((2, 1, ""), "exclusive")
            with pytest.raises(RuntimeError):
                await acquire_scope_locks(session, [])
            async with session.begin_nested():
                with pytest.raises(RuntimeError):
                    locks.require(KEY)
                with pytest.raises(RuntimeError):
                    await acquire_scope_locks(session, [])
            with pytest.raises(RuntimeError):
                await acquire_scope_locks(session, [])
            await session.commit()
            with pytest.raises(RuntimeError):
                locks.require(KEY)
            await session.begin()
            with pytest.raises(RuntimeError):
                locks.require(KEY)
            await acquire_scope_locks(session, [])
            await session.rollback()
            await acquire_scope_locks(session, [])

    asyncio.run(run())


def test_validation_precedes_connection_and_sql() -> None:
    async def run() -> None:
        async with offline_session() as (session, _, execute):
            with pytest.raises(ValueError):
                await acquire_scope_locks(
                    session, [(KEY, "shared"), ((True, 1, "bad"), "shared")]
                )
            assert not session.in_transaction()
            execute.assert_not_awaited()

    asyncio.run(run())


def test_connection_savepoint_rejected_during_acquisition_and_coverage() -> None:
    async def run() -> None:
        async with offline_session() as (session, connection, execute):
            connection.in_nested_transaction.return_value = True
            with pytest.raises(RuntimeError, match="connection savepoints"):
                await acquire_scope_locks(session, [(KEY, "shared")])
            execute.assert_not_awaited()
            assert not session.in_transaction()
            connection.in_nested_transaction.return_value = False
            locks = await acquire_scope_locks(session, [(KEY, "shared")])
            connection.in_nested_transaction.return_value = True
            with pytest.raises(RuntimeError, match="connection outer"):
                locks.require(KEY)

    asyncio.run(run())


def test_partial_failure_rolls_back_and_preserves_error() -> None:
    async def run() -> None:
        async with offline_session() as (session, _, execute):
            error = ValueError("second lock failed")
            execute.side_effect = [None, error]
            with pytest.raises(ValueError) as captured:
                await acquire_scope_locks(
                    session, [(KEY, "shared"), ((2, 1, ""), "exclusive")]
                )
            assert captured.value is error
            assert not session.in_transaction()
            execute.side_effect = None
            await acquire_scope_locks(session, [(KEY, "shared")])

    asyncio.run(run())


def test_repeated_cancellation_waits_for_rollback() -> None:
    async def run() -> None:
        async with offline_session() as (session, _, execute):
            acquired = asyncio.Event()
            rollback_started = asyncio.Event()
            release_rollback = asyncio.Event()
            original_rollback = session.rollback

            async def block_lock(*args: object, **kwargs: object) -> None:
                acquired.set()
                await asyncio.Event().wait()

            async def delayed_rollback() -> None:
                rollback_started.set()
                await release_rollback.wait()
                await original_rollback()

            execute.side_effect = block_lock
            with patch.object(
                session, "rollback", AsyncMock(side_effect=delayed_rollback)
            ):
                task = asyncio.create_task(
                    acquire_scope_locks(session, [(KEY, "shared")])
                )
                await asyncio.wait_for(acquired.wait(), timeout=2)
                task.cancel("original")
                await asyncio.wait_for(rollback_started.wait(), timeout=2)
                task.cancel("again")
                await asyncio.sleep(0)
                assert not task.done()
                release_rollback.set()
                with pytest.raises(asyncio.CancelledError, match="original"):
                    await task
                assert not session.in_transaction()

    asyncio.run(run())


def test_scope_refresh_uses_database_clock_and_rechecks_transaction() -> None:
    async def run() -> None:
        async with offline_session() as (session, _, _):
            locks = await acquire_scope_locks(session, [(KEY, "shared")])
            scalar = AsyncMock(return_value=datetime(2026, 1, 1, tzinfo=UTC))
            rows = create_autospec(ScalarResult, instance=True)
            row = ScopeAuthorization()
            rows.first.return_value = row
            scalars = AsyncMock(return_value=rows)
            with (
                patch.object(session, "scalar", scalar),
                patch.object(session, "scalars", scalars),
            ):
                assert await locks.valid_scope(KEY) is row
                assert "clock_timestamp()" in str(scalar.call_args.args[0])
                statement = scalars.call_args.args[0]
                assert statement.get_execution_options()["populate_existing"] is True
                assert (
                    datetime(2026, 1, 1, tzinfo=UTC)
                    in statement.compile().params.values()
                )
                await session.rollback()
                with pytest.raises(RuntimeError):
                    await locks.valid_scope(KEY)
                assert scalar.await_count == 1

    asyncio.run(run())


def test_external_connection_rejected_before_acquisition() -> None:
    async def run() -> None:
        async with offline_session() as (session, _, execute):
            external = create_autospec(Connection, instance=True)
            with (
                patch.object(session, "get_bind", Mock(return_value=external)),
                pytest.raises(RuntimeError, match="engine-bound"),
            ):
                await acquire_scope_locks(session, [(KEY, "shared")])
            execute.assert_not_awaited()
            assert not session.in_transaction()

    asyncio.run(run())


def test_transaction_ends_during_clock_read_prevents_scope_select() -> None:
    async def run() -> None:
        async with offline_session() as (session, _, _):
            locks = await acquire_scope_locks(session, [(KEY, "shared")])

            async def end_transaction(*args: object, **kwargs: object) -> datetime:
                await session.rollback()
                return datetime(2026, 1, 1, tzinfo=UTC)

            scalars = AsyncMock()
            with (
                patch.object(session, "scalar", AsyncMock(side_effect=end_transaction)),
                patch.object(session, "scalars", scalars),
            ):
                with pytest.raises(RuntimeError):
                    await locks.valid_scope(KEY)
                scalars.assert_not_awaited()

    asyncio.run(run())


def test_rollback_failure_is_visible_without_replacing_original_error() -> None:
    async def run() -> None:
        async with offline_session() as (session, _, execute):
            error = ValueError("lock failure")
            rollback_error = RuntimeError("rollback failure")
            execute.side_effect = error
            with patch.object(
                session, "rollback", AsyncMock(side_effect=rollback_error)
            ):
                with pytest.raises(ValueError) as captured:
                    await acquire_scope_locks(session, [(KEY, "shared")])
                assert captured.value is error
                assert captured.value.__cause__ is rollback_error

    asyncio.run(run())


def test_connection_root_identity_and_active_state_are_required() -> None:
    async def run() -> None:
        async with offline_session() as (session, connection, _):
            locks = await acquire_scope_locks(session, [(KEY, "shared")])
            original = connection.sync_connection.get_transaction.return_value
            original.is_active = False
            with pytest.raises(RuntimeError, match="connection outer"):
                locks.require(KEY)
            original.is_active = True
            replacement = create_autospec(RootTransaction, instance=True)
            replacement.is_active = True
            connection.sync_connection.get_transaction.return_value = replacement
            with pytest.raises(RuntimeError, match="connection outer"):
                locks.require(KEY)

    asyncio.run(run())
