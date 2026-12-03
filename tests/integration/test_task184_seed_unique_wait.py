import asyncio
from pathlib import Path
from uuid import uuid4

import pytest
from psycopg.errors import UniqueViolation
from sqlalchemy import delete, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from tomori.models.account import Account
from tomori.models.audit_log import AuditLog
from tomori.models.maintenance_region import MaintenanceRegion
from tomori.services import demo_seed
from tomori.services.auth import _DEMO_SEED_ADVISORY_LOCK_KEY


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
    return [(resource_type, resource_id) for resource_type, resource_id in rows.tuples()]


async def _run_scenario(
    session: AsyncSession, username: str, region_code: str, root_code: str, assets_dir: Path
) -> None:
    operator_name = f"{username}-operator"
    async with asyncio.timeout(15):
        try:
            await session.execute(text("SET LOCAL lock_timeout = '5s'"))
            await session.execute(
                text("SELECT pg_advisory_xact_lock(:key)"),
                {"key": _DEMO_SEED_ADVISORY_LOCK_KEY},
            )
            session.add_all(
                [
                    Account(
                        username=operator_name,
                        full_name="Synthetic scenario operator",
                        password_hash="unused-by-this-test",
                    ),
                    MaintenanceRegion(region_code=root_code, name="Synthetic root", level=1),
                ]
            )
            await session.flush()
            accounts, regions, scope_locks = await demo_seed._lock_demo_manifest(
                session,
                usernames={operator_name},
                region_codes={root_code},
                scope_specs=(),
                profile="basic",
            )
            # The scenario's logical admin refers to the synthetic operator in this transaction.
            accounts["admin"] = accounts[operator_name]
            counts = await demo_seed.seed_demo_scenarios(
                session,
                regions=regions,
                accounts=accounts,
                scopes={},
                points={},
                assets={},
                scope_locks=scope_locks,
                profile="basic",
                upload_dir=assets_dir,
                demo_assets_dir=assets_dir,
            )
            assert counts["regions"] == counts["accounts"] == 1
            assert counts["files_written"] == 0
            assert regions[region_code].parent_region_id == regions[root_code].id
            assert accounts[username].full_name == "Synthetic seed account"
            assert sorted(await _source_markers(session, username, region_code)) == [
                ("ACCOUNT", accounts[username].id),
                ("MAINTENANCE_REGION", regions[region_code].id),
            ]
        finally:
            await session.rollback()


async def _wait_for_unique_insert(
    observer: AsyncSession, holder_pid: int, seed_pid: int, seed: asyncio.Task[None]
) -> None:
    async with asyncio.timeout(4):
        while True:
            if seed.done():
                seed.result()
                pytest.fail("Scenario completed without waiting on the uncommitted username")
            await observer.execute(text("SELECT pg_stat_clear_snapshot()"))
            blocked = await observer.scalar(
                text(
                    "SELECT :holder = ANY(pg_blocking_pids(:seed)) AND EXISTS ("
                    "SELECT 1 FROM pg_stat_activity "
                    "WHERE pid = :seed AND query LIKE 'INSERT INTO accounts (%') AND EXISTS ("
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


@pytest.mark.parametrize("commit_user", [True, False], ids=["user-commits", "user-rolls-back"])
async def test_seed_waits_for_uncommitted_username(
    async_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    commit_user: bool,
) -> None:
    suffix = uuid4().hex[:20]
    username = f"task184-{suffix}"
    region_code = f"T184-{suffix}"
    root_code = f"ROOT-{suffix}"
    monkeypatch.setattr(
        demo_seed,
        "_get_scenario_identity_specs",
        lambda _: (
            (demo_seed._DemoRegionSpec(region_code, "Synthetic region", root_code, 2, "test"),),
            (demo_seed._DemoAccountSpec(username, "Synthetic seed account", "INSPECTOR"),),
            (),
        ),
    )
    monkeypatch.setattr(demo_seed, "_BASIC_EXTRA_POINTS", ())
    monkeypatch.setattr(demo_seed, "_BASIC_EXTRA_ASSETS", ())
    monkeypatch.setattr(demo_seed, "get_demo_ticket_specs", lambda _: ())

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
            username=username, full_name="Synthetic concurrent account", password_hash="unused"
        )
        user.add(blocker)
        await user.flush()
        blocker_id = blocker.id
        seed = asyncio.create_task(
            _run_scenario(scenario, username, region_code, root_code, tmp_path)
        )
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
                with pytest.raises(IntegrityError) as error:
                    await seed
                origin = error.value.orig
                assert isinstance(origin, UniqueViolation)
                assert origin.sqlstate == "23505"
                assert origin.diag.constraint_name == "uq_accounts_username"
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
                    select(Account.id).where(Account.username == f"{username}-operator")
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
            await user.execute(
                delete(Account).where(Account.id == blocker_id, Account.username == username)
            )
            await user.commit()
