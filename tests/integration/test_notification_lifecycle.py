(
    """P0-2 notification lifecycle gap tests: DEAD_LETTER -> retry -> re-deliver SENT"""
    """ + acknowledge.

All state transitions go through the real worker (`process_due_notifications_once`)"""
    """ and the
real API (`POST /notifications/{id}/retry|acknowledge`). No raw SQL status forging; the
`dispatcher` parameter of the worker is used to choose a succeeding delivery channel.
"""
)

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from integration.conftest import auth_headers_for
from tomori.models.account import Account
from tomori.models.audit_log import AuditLog
from tomori.models.notification_task import NotificationTask
from tomori.services.state_machine import (
    create_notification_task,
    transition_notification,
)
from tomori.workers.notifier import (
    WORKER_PROCESSING_TIMEOUT_ERROR,
    process_due_notifications_once,
    recover_stuck_processing_tasks,
)


def _err(resp: Any) -> dict[str, Any]:
    err: dict[str, Any] = resp.json()["error"]
    return err


async def _create_email_dead_letter(
    async_engine: AsyncEngine, *, t0: datetime
) -> tuple[int, int]:
    """Drive an EMAIL task through 3 real worker failures into DEAD_LETTER."""
    async with AsyncSession(async_engine, expire_on_commit=False) as s, s.begin():
        inspector = await s.scalar(
            select(Account).where(Account.username == "inspector1")
        )
        assert inspector is not None
        task = create_notification_task(
            s,
            recipient_account_id=inspector.id,
            event_type="REPAIR_SLA_TIMEOUT",
            channel="EMAIL",
            title="P0-2 死信重试源",
            body="验证 DEAD_LETTER→retry→SENT 全程",
            payload_json={"deep_link": "/notifications"},
            max_attempts=3,
        )
        await s.flush()
        nid = task.id
        recipient_id = inspector.id

    for offset in (0, 60, 360):
        async with AsyncSession(async_engine, expire_on_commit=False) as s:
            await process_due_notifications_once(s, now=t0 + timedelta(seconds=offset))

    async with AsyncSession(async_engine, expire_on_commit=False) as s:
        row = await s.scalar(select(NotificationTask).where(NotificationTask.id == nid))
        assert row is not None and row.status == "DEAD_LETTER", row and row.status
        assert row.attempt_count == 3
    return nid, recipient_id


async def test_dead_letter_retry_resets_attempt_count_then_requeues_and_delivers_sent(
    api_client: AsyncClient,
    async_engine: AsyncEngine,
) -> None:
    (
        """P0-2 core: retry resets attempt_count=0/next_retry_at=now/sent_at"""
        """ NULL, then re-delivers."""
    )
    admin_hdr = await auth_headers_for(api_client, "admin")
    insp_hdr = await auth_headers_for(api_client, "inspector1")
    t0 = datetime.now(UTC)

    nid, _ = await _create_email_dead_letter(async_engine, t0=t0)

    # 403: inspector cannot retry someone else's dead-letter (ADMIN only)
    r_403 = await api_client.post(
        f"/api/v1/notifications/{nid}/retry", headers=insp_hdr
    )
    assert r_403.status_code == 403
    assert _err(r_403)["code"] == "FORBIDDEN_ROLE"

    # 404: missing notification
    r_404 = await api_client.post(
        "/api/v1/notifications/999999/retry", headers=admin_hdr
    )
    assert r_404.status_code == 404
    assert _err(r_404)["code"] == "RESOURCE_NOT_FOUND"

    # POST /retry -> PENDING with attempt_count=0, next_retry_at≈now, sent_at NULL,
    # last_error NULL
    t_retry = datetime.now(UTC)
    r_retry = await api_client.post(
        f"/api/v1/notifications/{nid}/retry", headers=admin_hdr
    )
    t_retry_end = datetime.now(UTC)
    assert r_retry.status_code == 200, r_retry.text
    body = r_retry.json()
    assert body["status"] == "PENDING"
    assert body["attempt_count"] == 0
    assert body["sent_at"] is None
    assert body["last_error"] is None
    assert body["next_retry_at"] is not None

    # DB verification (committed row, not just response)
    async with AsyncSession(async_engine, expire_on_commit=False) as s:
        row = await s.scalar(select(NotificationTask).where(NotificationTask.id == nid))
        assert row is not None
        assert row.status == "PENDING"
        assert row.attempt_count == 0
        assert row.sent_at is None
        assert row.last_error is None
        assert row.next_retry_at is not None
        assert t_retry <= row.next_retry_at <= t_retry_end
        retry_at = row.next_retry_at
        audits = (
            await s.scalars(
                select(AuditLog).where(
                    AuditLog.resource_id == nid,
                    AuditLog.action == "NOTIFICATION_RETRIED",
                )
            )
        ).all()
        assert len(audits) == 1

    async with AsyncSession(async_engine, expire_on_commit=False) as s:
        await process_due_notifications_once(
            s, dispatcher=lambda _task: True, now=retry_at - timedelta(microseconds=1)
        )
    async with AsyncSession(async_engine, expire_on_commit=False) as s:
        row = await s.get(NotificationTask, nid)
        assert row is not None
        assert (row.status, row.attempt_count, row.next_retry_at) == (
            "PENDING",
            0,
            retry_at,
        )

    # Re-deliver at the persisted threshold.
    async with AsyncSession(async_engine, expire_on_commit=False) as s:
        summary = await process_due_notifications_once(
            s, dispatcher=lambda _task: True, now=retry_at
        )
    # >=1: retried task + previously created IN_APP admin dead-letter alerts all get
    # sent
    assert summary["sent"] >= 1

    async with AsyncSession(async_engine, expire_on_commit=False) as s:
        row2 = await s.scalar(
            select(NotificationTask).where(NotificationTask.id == nid)
        )
        assert row2 is not None
        assert row2.status == "SENT"
        assert row2.sent_at == retry_at
        assert row2.next_retry_at is None


async def test_acknowledge_dead_letter_records_actor_and_time_and_rejects_retry(
    api_client: AsyncClient,
    async_engine: AsyncEngine,
) -> None:
    (
        """P0-2 acknowledge: DEAD_LETTER -> SENT with acknowledged_by/at + sent_at;"""
        """ repeat -> 422."""
    )
    admin_hdr = await auth_headers_for(api_client, "admin")
    insp_hdr = await auth_headers_for(api_client, "inspector1")
    t0 = datetime.now(UTC)

    nid, _ = await _create_email_dead_letter(async_engine, t0=t0)

    # 403 non-admin
    r_403 = await api_client.post(
        f"/api/v1/notifications/{nid}/acknowledge", headers=insp_hdr
    )
    assert r_403.status_code == 403
    assert _err(r_403)["code"] == "FORBIDDEN_ROLE"

    # 404 missing
    r_404 = await api_client.post(
        "/api/v1/notifications/999999/acknowledge", headers=admin_hdr
    )
    assert r_404.status_code == 404
    assert _err(r_404)["code"] == "RESOURCE_NOT_FOUND"

    # POST /acknowledge -> SENT + acknowledged_by=admin + acknowledged_at + sent_at
    r_ack = await api_client.post(
        f"/api/v1/notifications/{nid}/acknowledge", headers=admin_hdr
    )
    assert r_ack.status_code == 200, r_ack.text
    body = r_ack.json()
    assert body["status"] == "SENT"
    assert body["sent_at"] is not None
    assert body["acknowledged_at"] is not None

    async with AsyncSession(async_engine, expire_on_commit=False) as s:
        row = await s.scalar(select(NotificationTask).where(NotificationTask.id == nid))
        assert row is not None
        assert row.status == "SENT"
        assert row.sent_at is not None
        assert row.acknowledged_at is not None
        admin = await s.scalar(select(Account).where(Account.username == "admin"))
        assert admin is not None
        assert row.acknowledged_by_account_id == admin.id
        audits = (
            await s.scalars(
                select(AuditLog).where(
                    AuditLog.resource_id == nid,
                    AuditLog.action == "NOTIFICATION_ACKNOWLEDGED",
                )
            )
        ).all()
        assert len(audits) == 1

    # Repeat acknowledge on terminal SENT -> 422 INVALID_STATE_TRANSITION
    r_repeat = await api_client.post(
        f"/api/v1/notifications/{nid}/acknowledge", headers=admin_hdr
    )
    assert r_repeat.status_code == 422
    assert _err(r_repeat)["code"] == "INVALID_STATE_TRANSITION"


async def test_retry_on_non_dead_letter_returns_422_and_illegal_transitions(
    api_client: AsyncClient,
    async_engine: AsyncEngine,
) -> None:
    (
        """retry on PENDING/PROCESSING tasks is INVALID_STATE_TRANSITION; on SENT"""
        """ likewise."""
    )
    admin_hdr = await auth_headers_for(api_client, "admin")
    t0 = datetime.now(UTC)

    async with AsyncSession(async_engine, expire_on_commit=False) as s, s.begin():
        inspector = await s.scalar(
            select(Account).where(Account.username == "inspector1")
        )
        assert inspector is not None
        pending = create_notification_task(
            s,
            recipient_account_id=inspector.id,
            event_type="AI_CANDIDATE_CREATED",
            channel="IN_APP",
            title="P0-2 非法重试源",
            body="未死信不可重试",
        )
        processing = create_notification_task(
            s,
            recipient_account_id=inspector.id,
            event_type="AI_CANDIDATE_CREATED",
            channel="IN_APP",
            title="P0-2 卡死自愈源",
            body="PROCESSING 滞留应由 worker 回收",
        )
        await s.flush()
        pending_id = pending.id
        processing_id = processing.id
        # Drive the second task to real PROCESSING through the state machine.
        await transition_notification(s, processing, "PROCESSING", now=t0)

    # PENDING -> retry must be 422 INVALID_STATE_TRANSITION (D7 only allows DEAD_LETTER)
    r_bad = await api_client.post(
        f"/api/v1/notifications/{pending_id}/retry", headers=admin_hdr
    )
    assert r_bad.status_code == 422
    assert _err(r_bad)["code"] == "INVALID_STATE_TRANSITION"

    # PROCESSING -> retry must also be 422 INVALID_STATE_TRANSITION
    r_processing = await api_client.post(
        f"/api/v1/notifications/{processing_id}/retry", headers=admin_hdr
    )
    assert r_processing.status_code == 422
    assert _err(r_processing)["code"] == "INVALID_STATE_TRANSITION"

    # PROCESSING 卡死超 10 分钟后被 worker 自愈回 PENDING（attempt_count+1、last_error
    # 留痕）
    stale_at = t0 + timedelta(minutes=11)
    async with AsyncSession(async_engine, expire_on_commit=False) as s:
        stuck = await s.scalar(
            select(NotificationTask).where(NotificationTask.id == processing_id)
        )
        assert stuck is not None
        stuck.updated_at = t0 - timedelta(minutes=11)
        recovered = await recover_stuck_processing_tasks(s, now=stale_at)
        assert recovered == 1
        await s.commit()
    async with AsyncSession(async_engine, expire_on_commit=False) as s:
        row = await s.scalar(
            select(NotificationTask).where(NotificationTask.id == processing_id)
        )
        assert row is not None
        assert row.status == "PENDING"
        assert row.attempt_count == 1
        assert row.last_error == WORKER_PROCESSING_TIMEOUT_ERROR

    # Deliver pending via worker to reach SENT, then retry must also be 422
    async with AsyncSession(async_engine, expire_on_commit=False) as s:
        await process_due_notifications_once(
            s, dispatcher=lambda _t: True, now=stale_at
        )
    async with AsyncSession(async_engine, expire_on_commit=False) as s:
        sent = await s.get(NotificationTask, pending_id)
        assert sent is not None
        assert sent.status == "SENT"
    r_sent = await api_client.post(
        f"/api/v1/notifications/{pending_id}/retry", headers=admin_hdr
    )
    assert r_sent.status_code == 422
    assert _err(r_sent)["code"] == "INVALID_STATE_TRANSITION"


async def test_notifications_isolate_three_recipients_and_reject_cross_user_read(
    api_client: AsyncClient, async_engine: AsyncEngine
) -> None:
    headers = {
        key: await auth_headers_for(api_client, key)
        for key in ("admin", "inspector1", "tech1")
    }
    ids: dict[str, int] = {}
    async with (
        AsyncSession(async_engine, expire_on_commit=False) as session,
        session.begin(),
    ):
        for key in headers:
            account = await session.scalar(
                select(Account).where(Account.username == key)
            )
            assert account is not None
            task = create_notification_task(
                session,
                recipient_account_id=account.id,
                event_type="AI_CANDIDATE_CREATED",
                channel="IN_APP",
                title=f"scope-{key}",
                body="scope test",
            )
            await session.flush()
            ids[key] = task.id
    for key, auth in headers.items():
        result = await api_client.get(
            "/api/v1/notifications?page_size=100", headers=auth
        )
        assert result.status_code == 200, result.text
        seen = {item["id"] for item in result.json()["items"]}
        assert ids[key] in seen
        assert not (seen & (set(ids.values()) - {ids[key]}))
    forbidden = await api_client.post(
        f"/api/v1/notifications/{ids['tech1']}/read", headers=headers["inspector1"]
    )
    assert forbidden.status_code == 403
    assert _err(forbidden)["code"] == "FORBIDDEN_ROLE"
    async with AsyncSession(async_engine) as session:
        target = await session.get(NotificationTask, ids["tech1"])
        assert target is not None
        assert target.is_read is False and target.read_at is None
