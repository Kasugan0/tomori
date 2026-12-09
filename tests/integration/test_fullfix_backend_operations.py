"""Regression coverage for operations audit and notification endpoints."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from integration.conftest import auth_headers_for
from tomori.models.account import Account
from tomori.models.audit_log import AuditLog
from tomori.services.state_machine import (
    create_notification_task,
    transition_notification,
)
from tomori.workers.notifier import process_due_notifications_once


async def _task(
    engine: AsyncEngine, *, dead_letter: bool = False, processing: bool = False
) -> int:
    async with AsyncSession(engine, expire_on_commit=False) as session, session.begin():
        recipient = await session.scalar(
            select(Account).where(Account.username == "inspector1")
        )
        assert recipient is not None
        task = create_notification_task(
            session,
            recipient_account_id=recipient.id,
            event_type="REPAIR_SLA_TIMEOUT",
            channel="EMAIL",
            title="audit regression",
            body="audit regression",
            max_attempts=3,
        )
        await session.flush()
        task_id = task.id
        if processing:
            await transition_notification(session, task, to_status="PROCESSING")
    if dead_letter:
        now = datetime.now(UTC)
        for seconds in (0, 60, 360):
            async with AsyncSession(engine, expire_on_commit=False) as session:
                await process_due_notifications_once(
                    session, now=now + timedelta(seconds=seconds)
                )
    return task_id


@pytest.mark.parametrize("field", ["created_from", "created_to"])
async def test_audit_rejects_naive_datetime(
    api_client: AsyncClient, field: str
) -> None:
    headers = await auth_headers_for(api_client, "admin")
    response = await api_client.get(
        "/api/v1/audit-logs", headers=headers, params={field: "2026-01-01T00:00:00"}
    )
    assert response.status_code == 422
    response = await api_client.get(
        "/api/v1/audit-logs", headers=headers, params={field: "2026-01-01T00:00:00Z"}
    )
    assert response.status_code == 200, response.text


@pytest.mark.parametrize(
    "endpoint,action",
    [("retry", "NOTIFICATION_RETRIED"), ("acknowledge", "NOTIFICATION_ACKNOWLEDGED")],
)
async def test_notification_transition_audit_http_context(
    api_client: AsyncClient, async_engine: AsyncEngine, endpoint: str, action: str
) -> None:
    headers = await auth_headers_for(api_client, "admin")
    request_id = str(uuid4())
    headers.update({"X-Request-ID": request_id, "User-Agent": "operations-regression"})
    task_id = await _task(async_engine, dead_letter=True)
    path = f"/api/v1/notifications/{task_id}/{endpoint}"
    response = await api_client.post(path, headers=headers)
    assert response.status_code == 200, response.text
    async with AsyncSession(async_engine) as session:
        audits = (
            await session.scalars(
                select(AuditLog).where(
                    AuditLog.action == action, AuditLog.resource_id == task_id
                )
            )
        ).all()
        assert len(audits) == 1
        audit = audits[0]
        assert str(audit.request_id) == request_id
        assert (audit.method, audit.path, audit.response_status) == ("POST", path, 200)
        assert (audit.actor_username, audit.actor_role_code) == ("admin", "ADMIN")
        assert audit.client_ip is not None
        assert audit.user_agent == "operations-regression"


async def test_notification_read_forbidden_is_audited(
    api_client: AsyncClient, async_engine: AsyncEngine
) -> None:
    headers = await auth_headers_for(api_client, "tech1")
    request_id = str(uuid4())
    headers["X-Request-ID"] = request_id
    task_id = await _task(async_engine)
    path = f"/api/v1/notifications/{task_id}/read"
    response = await api_client.post(path, headers=headers)
    assert response.status_code == 403, response.text
    async with AsyncSession(async_engine) as session:
        audit = await session.scalar(
            select(AuditLog).where(
                AuditLog.action == "FORBIDDEN_ACCESS_DENIED",
                AuditLog.resource_id == task_id,
                AuditLog.resource_type == "NOTIFICATION",
            )
        )
        assert audit is not None
        assert str(audit.request_id) == request_id
        assert (audit.path, audit.method, audit.response_status, audit.error_code) == (
            path,
            "POST",
            403,
            "FORBIDDEN_ROLE",
        )
        assert audit.actor_username == "tech1"


async def test_acknowledge_processing_is_rejected(
    api_client: AsyncClient, async_engine: AsyncEngine
) -> None:
    headers = await auth_headers_for(api_client, "admin")
    task_id = await _task(async_engine, processing=True)
    response = await api_client.post(
        f"/api/v1/notifications/{task_id}/acknowledge", headers=headers
    )
    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "INVALID_STATE_TRANSITION"
