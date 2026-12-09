import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

from httpx import AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from integration.conftest import auth_headers_for
from integration.test_api_state_machine import _create_manual_ticket, _dispatch_to_tech1
from tomori.models.dispatch_record import DispatchRecord
from tomori.models.fault_ticket import FaultTicket
from tomori.services.sla import run_sla_scan


async def test_two_scanners_release_cross_stage_locks_without_deadlock(
    api_client: AsyncClient, async_engine: AsyncEngine
) -> None:
    inspector = await auth_headers_for(api_client, "inspector1")
    admin = await auth_headers_for(api_client, "admin")
    tickets = []
    dispatches = []
    for fault_type in ("LAMP_OUT", "OCCLUDED"):
        ticket = await _create_manual_ticket(
            api_client, inspector, fault_type=fault_type
        )
        tickets.append(int(ticket["id"]))
        dispatch = await _dispatch_to_tech1(api_client, admin, tickets[-1])
        dispatches.append(int(dispatch["id"]))
    now = datetime.now(UTC)
    async with AsyncSession(async_engine) as session, session.begin():
        await session.execute(
            update(FaultTicket)
            .where(FaultTicket.id == tickets[0])
            .values(
                response_deadline_at=now - timedelta(hours=1),
                repair_deadline_at=now + timedelta(hours=1),
            )
        )
        await session.execute(
            update(FaultTicket)
            .where(FaultTicket.id == tickets[1])
            .values(
                response_deadline_at=None, repair_deadline_at=now - timedelta(hours=1)
            )
        )
        await session.execute(
            update(DispatchRecord)
            .where(DispatchRecord.id.in_(dispatches))
            .values(accept_deadline_at=now - timedelta(minutes=1))
        )

    first_locked = asyncio.Event()
    second_locked = asyncio.Event()
    proceed = asyncio.Event()
    async with (
        AsyncSession(async_engine) as first,
        AsyncSession(async_engine) as second,
    ):
        first_scalars = first.scalars
        second_scalars = second.scalars
        first_calls = 0
        second_calls = 0

        async def hold_first(statement: Any, *args: Any, **kwargs: Any) -> Any:
            nonlocal first_calls
            result = await first_scalars(statement, *args, **kwargs)
            first_calls += 1
            if first_calls == 1:
                first_locked.set()
                await asyncio.wait_for(proceed.wait(), timeout=10)
            return result

        async def hold_second(statement: Any, *args: Any, **kwargs: Any) -> Any:
            nonlocal second_calls
            result = await second_scalars(statement, *args, **kwargs)
            second_calls += 1
            if second_calls == 2:
                second_locked.set()
                await asyncio.wait_for(proceed.wait(), timeout=10)
            return result

        first.scalars = hold_first  # type: ignore[method-assign]
        second.scalars = hold_second  # type: ignore[method-assign]

        async def scan(session: AsyncSession) -> dict[str, int]:
            async with session.begin():
                return await run_sla_scan(session, now=now)

        first_task = asyncio.create_task(scan(first))
        second_task: asyncio.Task[dict[str, int]] | None = None
        try:
            await asyncio.wait_for(first_locked.wait(), timeout=10)
            second_task = asyncio.create_task(scan(second))
            await asyncio.wait_for(second_locked.wait(), timeout=10)
            proceed.set()
            results = await asyncio.wait_for(
                asyncio.gather(first_task, second_task), timeout=10
            )
        finally:
            proceed.set()
            tasks = [task for task in (first_task, second_task) if task is not None]
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async with AsyncSession(async_engine) as session, session.begin():
        retry = await run_sla_scan(session, now=now)
        records = list(
            (
                await session.scalars(
                    select(DispatchRecord).where(DispatchRecord.id.in_(dispatches))
                )
            ).all()
        )
        stored_tickets = list(
            (
                await session.scalars(
                    select(FaultTicket).where(FaultTicket.id.in_(tickets))
                )
            ).all()
        )
        assert len(records) == len(stored_tickets) == 2
        assert all(record.status == "TIMEOUT_REASSIGNED" for record in records)
        assert all(ticket.status == "PENDING_DISPATCH" for ticket in stored_tickets)
        assert (
            sum(result["timeout_reassigned"] for result in results)
            + retry["timeout_reassigned"]
            == 2
        )
