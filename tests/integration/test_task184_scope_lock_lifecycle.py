import asyncio
from collections.abc import AsyncIterator
from typing import Literal

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine

from tomori.services.scope_locks import acquire_scope_locks

KEY = (18401, 18402, "")


@pytest_asyncio.fixture
async def pooled_engine(migrated_test_db: str) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(
        migrated_test_db, pool_size=3, max_overflow=0, pool_timeout=5
    )
    try:
        yield engine
    finally:
        await engine.dispose()


async def _pid(session: AsyncSession) -> int:
    pid = await session.scalar(text("SELECT pg_backend_pid()"))
    assert isinstance(pid, int)
    return pid


async def _wait_blocked(observer: AsyncSession, holder: int, waiter: int) -> None:
    assert holder != waiter
    async with asyncio.timeout(10):
        while not await observer.scalar(  # noqa: ASYNC110
            text("SELECT :holder = ANY(pg_blocking_pids(:waiter))"),
            {"holder": holder, "waiter": waiter},
        ):
            await asyncio.sleep(0.02)


@pytest.mark.parametrize("end", ["commit", "rollback"])
async def test_token_expires_and_pool_connection_is_reused(
    pooled_engine: AsyncEngine, end: str
) -> None:
    async with AsyncSession(pooled_engine) as session:
        locks = await acquire_scope_locks(session, [(KEY, "exclusive")])
        pid = await _pid(session)
        locks.require(KEY, "exclusive")
        assert await locks.valid_scope(KEY) is None
        await getattr(session, end)()
        with pytest.raises(RuntimeError):
            locks.require(KEY)
        with pytest.raises(RuntimeError):
            await locks.valid_scope(KEY)
        assert await _pid(session) == pid
        with pytest.raises(RuntimeError):
            locks.require(KEY)
        replacement = await acquire_scope_locks(session, [(KEY, "exclusive")])
        replacement.require(KEY, "exclusive")
        await session.rollback()
        with pytest.raises(RuntimeError):
            replacement.require(KEY)


async def test_savepoints_are_rejected(pooled_engine: AsyncEngine) -> None:
    async with AsyncSession(pooled_engine) as session:
        locks = await acquire_scope_locks(session, [(KEY, "shared")])
        async with session.begin_nested():
            with pytest.raises(RuntimeError):
                locks.require(KEY)
            with pytest.raises(RuntimeError):
                await acquire_scope_locks(session, [(KEY, "shared")])
        locks.require(KEY)
        connection = await session.connection()
        async with connection.begin_nested():
            with pytest.raises(RuntimeError):
                locks.require(KEY)
        locks.require(KEY)
        await session.rollback()

    async with AsyncSession(pooled_engine) as session:
        connection = await session.connection()
        await connection.begin_nested()
        with pytest.raises(RuntimeError, match="savepoints"):
            await acquire_scope_locks(session, [(KEY, "shared")])
        assert not session.in_transaction()


@pytest.mark.parametrize(
    "holder_mode,waiter_mode", [("shared", "exclusive"), ("exclusive", "shared")]
)
async def test_empty_scope_lock_waits_until_outer_transaction_ends(
    pooled_engine: AsyncEngine,
    holder_mode: Literal["shared", "exclusive"],
    waiter_mode: Literal["shared", "exclusive"],
) -> None:
    async with (
        AsyncSession(pooled_engine) as holder,
        AsyncSession(pooled_engine) as waiter,
        AsyncSession(pooled_engine) as observer,
    ):
        holder_pid = await _pid(holder)
        waiter_pid = await _pid(waiter)
        assert await _pid(observer) not in {holder_pid, waiter_pid}
        await acquire_scope_locks(holder, [(KEY, holder_mode)])
        task = asyncio.create_task(acquire_scope_locks(waiter, [(KEY, waiter_mode)]))
        try:
            await _wait_blocked(observer, holder_pid, waiter_pid)
            assert not task.done()
            await holder.commit()
            locks = await asyncio.wait_for(task, 10)
            locks.require(KEY)
        finally:
            await holder.rollback()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await waiter.rollback()


async def test_repeated_cancellation_rolls_back_partial_batch(
    pooled_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = (18401, 18401, "")
    async with (
        AsyncSession(pooled_engine) as holder,
        AsyncSession(pooled_engine) as waiter,
        AsyncSession(pooled_engine) as observer,
    ):
        holder_pid = await _pid(holder)
        waiter_pid = await _pid(waiter)
        assert await _pid(observer) not in {holder_pid, waiter_pid}
        await acquire_scope_locks(holder, [(KEY, "exclusive")])
        rollback_started = asyncio.Event()
        release_rollback = asyncio.Event()
        original_rollback = waiter.rollback

        async def delayed_rollback() -> None:
            rollback_started.set()
            await release_rollback.wait()
            await original_rollback()

        monkeypatch.setattr(waiter, "rollback", delayed_rollback)
        task = asyncio.create_task(
            acquire_scope_locks(waiter, [(first, "exclusive"), (KEY, "exclusive")])
        )
        try:
            await _wait_blocked(observer, holder_pid, waiter_pid)
            task.cancel()
            await asyncio.wait_for(rollback_started.wait(), 10)
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
            release_rollback.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 10)
            assert not waiter.in_transaction()
            probe = await asyncio.wait_for(
                acquire_scope_locks(observer, [(first, "exclusive")]), 10
            )
            probe.require(first, "exclusive")
            await observer.rollback()
            await holder.rollback()
            await asyncio.wait_for(_pid(waiter), 10)
            fresh = await asyncio.wait_for(
                acquire_scope_locks(waiter, [(KEY, "exclusive")]), 10
            )
            fresh.require(KEY, "exclusive")
        finally:
            release_rollback.set()
            await holder.rollback()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await original_rollback()
            await observer.rollback()
