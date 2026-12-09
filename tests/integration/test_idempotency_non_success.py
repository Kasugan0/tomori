"""真实事务验证幂等处理器对成功、失败响应及异常的提交边界。"""

from __future__ import annotations

import json
import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from starlette.responses import JSONResponse

from integration.conftest import auth_headers_for, new_idem_key
from tomori.api.idempotency import IdempotentOutcome, run_idempotent
from tomori.models.account import Account
from tomori.models.audit_log import AuditLog
from tomori.models.fault_ticket import FaultTicket


@pytest.mark.parametrize("status_code", [400, 409, 500])
async def test_non_success_rolls_back_and_preserves_response(
    asgi_app: object, async_engine: AsyncEngine, status_code: int
) -> None:
    key = f"negative-{status_code}"
    async with AsyncSession(async_engine) as session:
        actor = await session.scalar(select(Account).where(Account.username == "admin"))
        assert actor is not None
        account_id = actor.id
        original_name = actor.full_name

        async def handler(tx: AsyncSession) -> IdempotentOutcome:
            account = await tx.get(Account, account_id)
            assert account is not None
            account.full_name = "should be rolled back"
            await tx.flush()
            return IdempotentOutcome(
                status_code=status_code,
                body={"error": "example"},
                action="TEST_MUTATION",
                resource_type="ACCOUNT",
                location="/example",
            )

        response = await run_idempotent(
            session,
            actor=actor,
            actor_role_code="ADMIN",
            authenticated_token_version=actor.token_version,
            method="POST",
            path="/test/negative",
            idempotency_key=key,
            payload_hash="a" * 64,
            request_id=str(uuid.uuid4()),
            client_ip=None,
            user_agent=None,
            handler=handler,
        )
        assert response.status_code == status_code
        assert json.loads(bytes(response.body)) == {"error": "example"}
        assert response.headers["location"] == "/example"
        assert "x-request-id" in response.headers
        assert not session.in_transaction()
        account = await session.get(Account, account_id)
        assert account is not None and account.full_name == original_name
        assert (
            await session.scalar(
                select(AuditLog).where(AuditLog.idempotency_key == key)
            )
            is None
        )


async def test_success_replays_and_exception_rolls_back(
    api_client: AsyncClient, async_engine: AsyncEngine
) -> None:
    admin_headers = await auth_headers_for(api_client, "admin")
    inspector_headers = await auth_headers_for(api_client, "inspector1")
    points = await api_client.get("/api/v1/lighting-points", headers=admin_headers)
    assert points.status_code == 200, points.text
    point = next(
        p for p in points.json()["items"] if p["point_code"] == "SL-ZZ-JS-0001"
    )
    created = await api_client.post(
        "/api/v1/tickets",
        json={
            "lighting_point_id": point["id"],
            "fault_type": "LAMP_OUT",
            "title": "幂等重放测试",
            "safety_flag": False,
        },
        headers={**inspector_headers, "Idempotency-Key": new_idem_key("replay-ticket")},
    )
    assert created.status_code == 201, created.text
    ticket_id = created.json()["id"]
    calls = 0
    key = "success-replay-check"
    async with AsyncSession(async_engine, expire_on_commit=False) as session:
        actor = await session.scalar(select(Account).where(Account.username == "admin"))
        assert actor is not None
        account_id = actor.id
        replay_actor = actor

        async def handler(tx: AsyncSession) -> IdempotentOutcome:
            nonlocal calls
            calls += 1
            ticket = await tx.get(FaultTicket, ticket_id)
            assert ticket is not None
            ticket.title = "committed once"
            await tx.flush()
            return IdempotentOutcome(
                status_code=200,
                body={"ok": True},
                action="TEST_MUTATION",
                resource_type="FAULT_TICKET",
                resource_id=ticket_id,
                ticket_id=ticket_id,
            )

        async def invoke() -> JSONResponse:
            return await run_idempotent(
                session,
                actor=replay_actor,
                actor_role_code="ADMIN",
                authenticated_token_version=replay_actor.token_version,
                method="POST",
                path="/test/success",
                idempotency_key=key,
                payload_hash="b" * 64,
                request_id=str(uuid.uuid4()),
                client_ip=None,
                user_agent=None,
                handler=handler,
            )

        first = await invoke()
        second = await invoke()
        assert first.status_code == second.status_code == 200
        assert (
            json.loads(bytes(first.body))
            == json.loads(bytes(second.body))
            == {"ok": True}
        )
        assert calls == 1
    async with AsyncSession(async_engine) as session:
        actor = await session.get(Account, account_id)
        assert actor is not None
        ticket = await session.get(FaultTicket, ticket_id)
        assert ticket is not None and ticket.title == "committed once"
        assert (
            len(
                list(
                    (
                        await session.scalars(
                            select(AuditLog).where(AuditLog.idempotency_key == key)
                        )
                    ).all()
                )
            )
            == 1
        )

        async def failing(tx: AsyncSession) -> IdempotentOutcome:
            ticket = await tx.get(FaultTicket, ticket_id)
            assert ticket is not None
            ticket.title = "exception must roll back"
            await tx.flush()
            raise RuntimeError("simulated handler failure")

        with pytest.raises(RuntimeError, match="simulated handler failure"):
            await run_idempotent(
                session,
                actor=actor,
                actor_role_code="ADMIN",
                authenticated_token_version=actor.token_version,
                method="POST",
                path="/test/failure",
                idempotency_key="exception-check",
                payload_hash="c" * 64,
                request_id=str(uuid.uuid4()),
                client_ip=None,
                user_agent=None,
                handler=failing,
            )
        assert not session.in_transaction()
        ticket = await session.get(FaultTicket, ticket_id)
        assert ticket is not None and ticket.title == "committed once"
        assert (
            await session.scalar(
                select(AuditLog).where(AuditLog.idempotency_key == "exception-check")
            )
            is None
        )
