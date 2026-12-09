"""Regressions for stale dispatch and ticket identities after a lock wait."""

import asyncio
from typing import TypedDict

import pytest
from httpx import AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from integration.conftest import auth_headers_for
from integration.test_api_state_machine import _create_manual_ticket, _dispatch_to_tech1
from tomori.models.account import Account
from tomori.models.dispatch_record import DispatchRecord
from tomori.models.fault_ticket import FaultTicket
from tomori.schemas.dispatch import DispatchRejectIn
from tomori.services.dispatching.locks import _resolve_locked_dispatch_and_ticket
from tomori.services.dispatching.service import reject_dispatch
from tomori.services.exceptions import AppError
from tomori.services.state_machine import transition_dispatch, transition_ticket


class DispatchArguments(TypedDict):
    dispatch_id: int | None
    dispatch: DispatchRecord | None
    ticket: FaultTicket | None


@pytest.mark.parametrize(
    "dispatch_status,ticket_status",
    [
        ("TIMEOUT_REASSIGNED", "PENDING_DISPATCH"),
        ("CANCELLED", "CANCELLED"),
    ],
)
@pytest.mark.parametrize("use_dispatch_object", [False, True])
@pytest.mark.parametrize("operation", ["resolve", "reject"])
async def test_locked_dispatch_refreshes_preloaded_identities(
    api_client: AsyncClient,
    async_engine: AsyncEngine,
    dispatch_status: str,
    ticket_status: str,
    use_dispatch_object: bool,
    operation: str,
) -> None:
    admin = await auth_headers_for(api_client, "admin")
    inspector = await auth_headers_for(api_client, "inspector1")
    ticket_data = await _create_manual_ticket(api_client, inspector)
    ticket_id = int(ticket_data["id"])
    dispatch_data = await _dispatch_to_tech1(api_client, admin, ticket_id)
    dispatch_id = int(dispatch_data["id"])

    async with AsyncSession(async_engine, expire_on_commit=False) as waiting:
        stale_dispatch = await waiting.get(DispatchRecord, dispatch_id)
        stale_ticket = await waiting.get(FaultTicket, ticket_id)
        actor = await waiting.scalar(select(Account).where(Account.username == "tech1"))
        assert (
            stale_dispatch is not None
            and stale_ticket is not None
            and actor is not None
        )
        assert stale_dispatch.status == "PENDING_ACCEPT"
        assert stale_ticket.status == "DISPATCHED"
        reject_count = stale_ticket.dispatch_reject_count
        waiting_pid = await waiting.scalar(text("SELECT pg_backend_pid()"))

        async with AsyncSession(async_engine) as holder:
            holder_pid = await holder.scalar(text("SELECT pg_backend_pid()"))
            ticket = await holder.scalar(
                select(FaultTicket).where(FaultTicket.id == ticket_id).with_for_update()
            )
            dispatch = await holder.scalar(
                select(DispatchRecord)
                .where(DispatchRecord.id == dispatch_id)
                .with_for_update()
            )
            assert ticket is not None and dispatch is not None
            await transition_dispatch(
                holder, dispatch, dispatch_status, actor_account_id=actor.id
            )
            await transition_ticket(
                holder,
                ticket,
                "PENDING_DISPATCH",
                actor_account_id=actor.id,
                persist_audit=False,
            )
            if ticket_status == "CANCELLED":
                await transition_ticket(
                    holder,
                    ticket,
                    "CANCELLED",
                    actor_account_id=actor.id,
                    cancel_reason="cancelled while waiting",
                    persist_audit=False,
                )
            await holder.flush()

            async def run_waiter() -> None:
                kwargs: DispatchArguments = {
                    "dispatch_id": None if use_dispatch_object else dispatch_id,
                    "dispatch": stale_dispatch if use_dispatch_object else None,
                    "ticket": stale_ticket if use_dispatch_object else None,
                }
                if operation == "resolve":
                    (
                        resolved_dispatch,
                        resolved_ticket,
                    ) = await _resolve_locked_dispatch_and_ticket(waiting, **kwargs)
                    assert resolved_dispatch is stale_dispatch
                    assert resolved_ticket is stale_ticket
                    assert resolved_dispatch.status == dispatch_status
                    assert resolved_ticket.status == ticket_status
                else:
                    with pytest.raises(AppError) as exc_info:
                        await reject_dispatch(
                            waiting,
                            **kwargs,
                            payload=DispatchRejectIn(reject_reason="too late"),
                            actor=actor,
                            actor_role_code="TECHNICIAN",
                        )
                    assert exc_info.value.code == "INVALID_STATE_TRANSITION"
                    assert exc_info.value.details is not None
                    assert exc_info.value.details["from_status"] == dispatch_status
                    assert stale_ticket.status == ticket_status
                await waiting.commit()

            task = asyncio.create_task(run_waiter())
            try:
                async with AsyncSession(async_engine) as observer, asyncio.timeout(10):
                    while True:
                        blocked = await observer.scalar(
                            text("SELECT :holder = ANY(pg_blocking_pids(:waiter))"),
                            {"holder": holder_pid, "waiter": waiting_pid},
                        )
                        if blocked:
                            break
                        assert not task.done(), (
                            "waiter completed before reaching the ticket lock"
                        )
                        await asyncio.sleep(0.02)
                await holder.commit()
                await asyncio.wait_for(task, timeout=10)
            finally:
                await holder.rollback()
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async with AsyncSession(async_engine) as verification:
        saved_dispatch = await verification.get(DispatchRecord, dispatch_id)
        saved_ticket = await verification.get(FaultTicket, ticket_id)
        assert saved_dispatch is not None and saved_ticket is not None
        assert saved_dispatch.status == dispatch_status
        assert saved_dispatch.rejected_at is None
        assert saved_dispatch.reject_reason is None
        assert saved_ticket.status == ticket_status
        assert saved_ticket.dispatch_reject_count == reject_count
