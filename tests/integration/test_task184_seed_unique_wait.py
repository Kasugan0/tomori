import asyncio
from pathlib import Path

import pytest
from psycopg.errors import RaiseException
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from integration.conftest import reset_to_post_migration_baseline
from tomori.models.account import Account
from tomori.models.audit_log import AuditLog
from tomori.models.maintenance_region import MaintenanceRegion
from tomori.services.seeding import _DEMO_SEED_ADVISORY_LOCK_KEY, seed_demo_data

_USERNAME = "inspector2"
_ROOT_CODE = "ZZ-HQ-01"
_REGION_CODE = "ZZ-ZD-01"


async def _backend_pid(session: AsyncSession) -> int:
    await session.execute(text("SET TRANSACTION ISOLATION LEVEL READ COMMITTED"))
    pid = await session.scalar(text("SELECT pg_backend_pid()"))
    assert isinstance(pid, int)
    return pid


async def _source_markers(
    session: AsyncSession, username: str, region_code: str
) -> list[tuple[str, int | None]]:
    natural_key = AuditLog.business_snapshot_json["natural_key"].as_string()
    rows = await session.execute(
        select(AuditLog.resource_type, AuditLog.resource_id).where(
            AuditLog.action == "DEMO_SEED_ENTITY_CREATED",
            AuditLog.path == "/internal/demo-seed",
            natural_key.in_((username, region_code)),
        )
    )
    return [
        (resource_type, resource_id) for resource_type, resource_id in rows.tuples()
    ]


async def _run_scenario(session: AsyncSession, upload_dir: Path) -> None:
    session.add(
        Account(username="seed-operator", full_name="Caller", password_hash="unused")
    )
    await session.flush()
    counts = await seed_demo_data(session, profile="basic", upload_dir=upload_dir)
    assert counts["accounts"] == 5 and counts["regions"] == 3
    assert counts["tickets"] == 7 and counts["files_written"] == 3
    account = (
        await session.scalars(select(Account).where(Account.username == _USERNAME))
    ).one()
    child = (
        await session.scalars(
            select(MaintenanceRegion).where(
                MaintenanceRegion.region_code == _REGION_CODE
            )
        )
    ).one()
    root_id = await session.scalar(
        select(MaintenanceRegion.id).where(MaintenanceRegion.region_code == _ROOT_CODE)
    )
    assert root_id is not None and child.parent_region_id == root_id
    assert account.full_name == "巡查员赵敏"
    assert sorted(await _source_markers(session, _USERNAME, _REGION_CODE)) == [
        ("ACCOUNT", account.id),
        ("MAINTENANCE_REGION", child.id),
    ]
    await session.rollback()


async def _wait_for_unique_insert(
    observer: AsyncSession, holder_pid: int, seed_pid: int, seed: asyncio.Task[None]
) -> None:
    async with asyncio.timeout(4):
        while True:
            if seed.done():
                seed.result()
                pytest.fail(
                    "Scenario completed without waiting on the uncommitted username"
                )
            await observer.execute(text("SELECT pg_stat_clear_snapshot()"))
            blocked = await observer.scalar(
                text(
                    "SELECT :holder = ANY(pg_blocking_pids(:seed)) AND EXISTS ("
                    "SELECT 1 FROM pg_stat_activity "
                    "WHERE pid = :seed AND wait_event = 'transactionid') "
                    "AND EXISTS ("
                    "SELECT 1 FROM pg_locks waiter JOIN pg_locks holder "
                    "ON holder.transactionid = waiter.transactionid "
                    "WHERE waiter.pid = :seed AND waiter.locktype = 'transactionid' "
                    "AND waiter.mode = 'ShareLock' AND NOT waiter.granted "
                    "AND holder.pid = :holder AND holder.locktype = 'transactionid' "
                    "AND holder.mode = 'ExclusiveLock' AND holder.granted)"
                ),
                {"holder": holder_pid, "seed": seed_pid},
            )
            if blocked:
                return
            await asyncio.sleep(0.02)


@pytest.mark.parametrize(
    "commit_user", [True, False], ids=["user-commits", "user-rolls-back"]
)
async def test_seed_waits_for_uncommitted_username(
    async_engine: AsyncEngine,
    tmp_path: Path,
    commit_user: bool,
) -> None:
    await reset_to_post_migration_baseline(async_engine)
    username = _USERNAME
    region_code, root_code = _REGION_CODE, _ROOT_CODE
    async with (
        AsyncSession(async_engine, expire_on_commit=False) as user,
        AsyncSession(async_engine) as scenario,
        AsyncSession(async_engine) as observer,
    ):
        await observer.execute(text("SET TRANSACTION READ ONLY"))
        observer_pid = await _backend_pid(observer)
        user_pid = await _backend_pid(user)
        seed_pid = await _backend_pid(scenario)
        assert len({observer_pid, user_pid, seed_pid}) == 3

        blocker = Account(
            username=username,
            full_name="Synthetic concurrent account",
            password_hash="unused",
        )
        user.add(blocker)
        await user.flush()
        blocker_id = blocker.id
        seed = asyncio.create_task(_run_scenario(scenario, tmp_path))
        try:
            await _wait_for_unique_insert(observer, user_pid, seed_pid, seed)
            assert await observer.scalar(
                text(
                    "SELECT EXISTS (SELECT 1 FROM pg_locks "
                    "WHERE pid = :pid AND locktype = 'advisory' AND granted "
                    "AND classid = :high AND objid = :low AND objsubid = 1)"
                ),
                {
                    "pid": seed_pid,
                    "high": _DEMO_SEED_ADVISORY_LOCK_KEY >> 32,
                    "low": _DEMO_SEED_ADVISORY_LOCK_KEY & 0xFFFFFFFF,
                },
            )
            if commit_user:
                await user.commit()
                with pytest.raises(
                    RuntimeError, match="演示实体来源无法确认.*inspector2"
                ) as error:
                    await seed
                origin = error.value.__cause__
                assert isinstance(origin, RaiseException) and origin.sqlstate == "P0001"
            else:
                await user.rollback()
                await seed

            assert not scenario.in_transaction()
            account_ids = await observer.scalars(
                select(Account.id).where(Account.username == username)
            )
            assert account_ids.all() == ([blocker_id] if commit_user else [])
            assert not (
                await observer.scalars(
                    select(Account.id).where(Account.username == "seed-operator")
                )
            ).all()
            assert not (
                await observer.scalars(
                    select(MaintenanceRegion.id).where(
                        MaintenanceRegion.region_code.in_((root_code, region_code))
                    )
                )
            ).all()
            assert await _source_markers(observer, username, region_code) == []
            assert not await observer.scalar(
                text(
                    "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE pid IN (:user, :seed) "
                    "AND locktype IN ('advisory', 'transactionid'))"
                ),
                {"user": user_pid, "seed": seed_pid},
            )
        finally:
            await user.rollback()
            await asyncio.gather(seed, return_exceptions=True)
            await scenario.rollback()
            await user.execute(
                delete(Account).where(
                    Account.id == blocker_id, Account.username == username
                )
            )
            await user.commit()
