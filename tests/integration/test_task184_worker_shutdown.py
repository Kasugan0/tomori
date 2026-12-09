"""Integration coverage for stopping a running notification worker."""

import asyncio

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from tomori.models.account import Account
from tomori.models.notification_task import NotificationTask
from tomori.services.seeding import seed_demo_data
from tomori.services.state_machine import create_notification_task
from tomori.workers.notifier import notifier_loop


async def test_notifier_stops_after_inflight_delivery_and_restarts_without_duplicates(
    real_commit_session: AsyncSession, async_engine: AsyncEngine
) -> None:
    await seed_demo_data(real_commit_session, include_scenarios=False)
    recipient = await real_commit_session.scalar(
        select(Account).where(Account.username == "inspector1")
    )
    assert recipient is not None
    tasks = [
        create_notification_task(
            real_commit_session,
            recipient_account_id=recipient.id,
            event_type="AI_CANDIDATE_CREATED",
            channel="IN_APP",
            title=f"shutdown {index}",
            body="worker shutdown test",
        )
        for index in range(2)
    ]
    await real_commit_session.flush()
    task_ids = {task.id for task in tasks}
    await real_commit_session.commit()

    factory = async_sessionmaker(async_engine, expire_on_commit=False)
    entered = asyncio.Event()
    release = asyncio.Event()
    stop = asyncio.Event()
    delivered: list[int] = []

    async def blocked_dispatch(task: NotificationTask) -> bool:
        delivered.append(task.id)
        entered.set()
        await release.wait()
        return True

    worker = asyncio.create_task(
        notifier_loop(
            stop,
            interval_seconds=0.05,
            batch_size=1,
            session_factory=factory,
            dispatcher=blocked_dispatch,
        )
    )
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        stop.set()
        assert not worker.done()
        release.set()
        await asyncio.wait_for(asyncio.shield(worker), timeout=5)
    finally:
        release.set()
        if not worker.done():
            worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)

    assert len(delivered) == 1
    async with factory() as session:
        rows = (
            await session.scalars(
                select(NotificationTask).where(NotificationTask.id.in_(task_ids))
            )
        ).all()
        assert sorted(row.status for row in rows) == ["PENDING", "SENT"]

    restart_stop = asyncio.Event()

    async def restart_dispatch(task: NotificationTask) -> bool:
        delivered.append(task.id)
        restart_stop.set()
        return True

    restarted = asyncio.create_task(
        notifier_loop(
            restart_stop,
            interval_seconds=0.05,
            batch_size=1,
            session_factory=factory,
            dispatcher=restart_dispatch,
        )
    )
    try:
        await asyncio.wait_for(asyncio.shield(restarted), timeout=5)
    finally:
        if not restarted.done():
            restarted.cancel()
        await asyncio.gather(restarted, return_exceptions=True)

    assert len(delivered) == 2
    assert set(delivered) == task_ids
    async with factory() as session:
        rows = (
            await session.scalars(
                select(NotificationTask).where(NotificationTask.id.in_(task_ids))
            )
        ).all()
        assert len(rows) == 2
        assert all(row.status == "SENT" for row in rows)
