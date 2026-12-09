"""通知任务的入队、退避和状态迁移。"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any, Final

from sqlalchemy.ext.asyncio import AsyncSession

from tomori.db.types import ensure_utc
from tomori.models.audit_log import AuditLog
from tomori.models.notification_task import NotificationTask
from tomori.services.exceptions import VALIDATION_ERROR, AppError
from tomori.services.state_machine.support import (
    allowed_from_map,
    assert_transition,
    build_audit_entry,
    json_safe,
)

NOTIFICATION_TERMINAL_STATES: Final[frozenset[str]] = frozenset({"SENT"})
NOTIFICATION_TRANSITIONS: Final[dict[str, frozenset[str]]] = {
    "PENDING": frozenset({"PROCESSING"}),  # D2
    "PROCESSING": frozenset(
        {"SENT", "FAILED", "PENDING", "DEAD_LETTER"}
    ),  # D3, D4, 自愈
    "FAILED": frozenset({"PENDING", "DEAD_LETTER"}),  # D5, D6
    "DEAD_LETTER": frozenset({"PENDING", "SENT"}),  # D7, D8
    "SENT": frozenset(),
}
NOTIFICATION_STATES: Final[frozenset[str]] = frozenset(NOTIFICATION_TRANSITIONS.keys())

NOTIFICATION_EVENT_TYPES: Final[frozenset[str]] = frozenset(
    {
        "AI_CANDIDATE_CREATED",
        "TICKET_CONFIRMED",
        "TICKET_CANCELLED",
        "TICKET_DISPATCHED",
        "DISPATCH_ACCEPTED",
        "DISPATCH_REJECTED",
        "DISPATCH_RESPONSE_TIMEOUT",
        "REPAIR_COMPLETED",
        "REPAIR_SLA_TIMEOUT",
        "TICKET_ESCALATED",
        "DISPATCH_TIMEOUT_REASSIGNED",
        "ACCEPTANCE_APPROVED",
        "ACCEPTANCE_REJECTED",
        "REWORK_CREATED",
        "REWORK_MANUAL_REVIEW_REQUIRED",
        "MANUAL_REVIEW_REQUIRED",
        "TICKET_CLOSED",
        "AI_CANDIDATE_EXPIRED",
        "NOTIFICATION_DEAD_LETTER",
    }
)

_NOTIFICATION_CHANNELS: Final[frozenset[str]] = frozenset({"IN_APP", "SMS", "EMAIL"})
_NOTIFICATION_ALLOWED_FROM: Final = allowed_from_map(NOTIFICATION_TRANSITIONS)
_DEAD_LETTER_ACTIONS: Final = {
    ("DEAD_LETTER", "PENDING"): "NOTIFICATION_RETRIED",
    ("DEAD_LETTER", "SENT"): "NOTIFICATION_ACKNOWLEDGED",
}


def compute_notification_backoff(attempt_count: int) -> timedelta:
    """计算状态机 D 失败退避间隔（`DESIGN.md` §2.4：1m / 5m / 15m）。"""
    if attempt_count <= 1:
        return timedelta(minutes=1)
    if attempt_count == 2:
        return timedelta(minutes=5)
    return timedelta(minutes=15)


def create_notification_task(
    session: AsyncSession,
    *,
    recipient_account_id: int,
    event_type: str,
    title: str,
    body: str,
    related_ticket_id: int | None = None,
    related_dispatch_id: int | None = None,
    payload_json: dict[str, Any] | None = None,
    channel: str = "IN_APP",
    max_attempts: int = 3,
) -> NotificationTask:
    """D1 入口：在业务事务内同步插入 `PENDING` 通知任务（防静默漏发）。"""
    if event_type not in NOTIFICATION_EVENT_TYPES:
        raise AppError(
            VALIDATION_ERROR,
            f"不支持的通知事件类型: {event_type}",
            {"field": "event_type", "event_type": event_type},
        )
    if channel not in _NOTIFICATION_CHANNELS:
        raise AppError(
            VALIDATION_ERROR,
            f"不支持的通知渠道: {channel}",
            {"field": "channel", "channel": channel},
        )
    if max_attempts < 1:
        raise AppError(
            VALIDATION_ERROR,
            "通知最大重试次数必须 >= 1",
            {"field": "max_attempts", "max_attempts": max_attempts},
        )

    task = NotificationTask(
        recipient_account_id=recipient_account_id,
        event_type=event_type,
        channel=channel,
        title=(title.strip() or event_type)[:128],
        body=body,
        payload_json=json_safe(payload_json) if payload_json is not None else None,
        related_ticket_id=related_ticket_id,
        related_dispatch_id=related_dispatch_id,
        status="PENDING",
        attempt_count=0,
        max_attempts=max_attempts,
        next_retry_at=None,
        last_error=None,
        sent_at=None,
        is_read=False,
        read_at=None,
    )
    session.add(task)
    return task


def enqueue_notifications(
    session: AsyncSession,
    recipient_ids: Iterable[int] | None = None,
    event_type: str | None = None,
    title: str = "",
    body: str = "",
    *,
    notify: Iterable[tuple[str, Sequence[int]]] | None = None,
    related_ticket_id: int | None = None,
    related_dispatch_id: int | None = None,
    payload_json: dict[str, Any] | None = None,
    channel: str = "IN_APP",
    max_attempts: int = 3,
) -> list[NotificationTask]:
    batches: list[tuple[str, Iterable[int]]] = []
    if event_type is not None and recipient_ids is not None:
        batches.append((event_type, recipient_ids))
    if notify is not None:
        for ev_type, seq_rids in notify:
            batches.append((ev_type, seq_rids))

    created: list[NotificationTask] = []
    for ev_type, batch_rids in batches:
        seen: set[int] = set()
        for rid in batch_rids:
            if rid in seen:
                continue
            seen.add(rid)
            created.append(
                create_notification_task(
                    session,
                    recipient_account_id=rid,
                    event_type=ev_type,
                    title=title or ev_type,
                    body=body or title or ev_type,
                    related_ticket_id=related_ticket_id,
                    related_dispatch_id=related_dispatch_id,
                    payload_json=payload_json,
                    channel=channel,
                    max_attempts=max_attempts,
                )
            )
    return created


def _set_attempt_count(task: NotificationTask, attempt_count: int) -> None:
    if not 0 <= attempt_count <= task.max_attempts:
        raise AppError(
            VALIDATION_ERROR,
            f"通知重试次数 attempt_count={attempt_count} "
            f"超出合法区间 [0, {task.max_attempts}]",
            {
                "field": "attempt_count",
                "attempt_count": attempt_count,
                "max_attempts": task.max_attempts,
            },
        )
    task.attempt_count = attempt_count


def _retry_at(
    task: NotificationTask,
    next_retry_at: datetime | None,
    ts: datetime,
    *,
    from_status: str,
    to_status: str,
) -> datetime | None:
    if from_status == "FAILED" and next_retry_at is None:
        return None
    if task.attempt_count >= task.max_attempts:
        return None
    if next_retry_at is not None:
        return ensure_utc(next_retry_at)
    if to_status == "FAILED":
        return ts + compute_notification_backoff(max(task.attempt_count, 1))
    if from_status == "PROCESSING":
        return ts
    return None


def _apply_delivery_result(
    task: NotificationTask,
    from_status: str,
    to_status: str,
    ts: datetime,
    *,
    actor_account_id: int | None,
    last_error: str | None,
    next_retry_at: datetime | None,
) -> None:
    if (from_status, to_status) == ("DEAD_LETTER", "PENDING"):
        task.attempt_count = 0
        task.last_error = None
        task.next_retry_at = ts
        task.sent_at = None
        return

    task.sent_at = ts if to_status == "SENT" else None
    if to_status == "SENT":
        task.next_retry_at = None
        if from_status == "DEAD_LETTER":
            task.acknowledged_by_account_id = actor_account_id
            task.acknowledged_at = ts
    elif to_status == "DEAD_LETTER":
        task.next_retry_at = None
        task.last_error = (last_error or task.last_error or "max_attempts_exceeded")[
            :512
        ]
    elif to_status in {"FAILED", "PENDING"}:
        if to_status == "FAILED":
            task.last_error = (last_error or task.last_error or "delivery_failed")[:512]
        elif from_status == "PROCESSING" and last_error is not None:
            task.last_error = last_error[:512]
        task.next_retry_at = _retry_at(
            task, next_retry_at, ts, from_status=from_status, to_status=to_status
        )


async def transition_notification(
    session: AsyncSession,
    task: NotificationTask,
    to_status: str,
    *,
    actor_account_id: int | None = None,
    action: str | None = None,
    attempt_count: int | None = None,
    last_error: str | None = None,
    next_retry_at: datetime | None = None,
    now: datetime | None = None,
    request_id: str | uuid.UUID | None = None,
    audit_meta: Mapping[str, Any] | None = None,
    persist_audit: bool = True,
    write_audit: bool | None = None,
) -> AuditLog:
    """状态机 D 唯一合法转移函数（用于 API retry / acknowledge 及 notifier worker）。"""
    from_status = task.status
    assert_transition(
        entity="notification_tasks",
        from_status=from_status,
        to_status=to_status,
        transitions=NOTIFICATION_TRANSITIONS,
        allowed_from_map=_NOTIFICATION_ALLOWED_FROM,
    )
    if attempt_count is not None:
        _set_attempt_count(task, attempt_count)
    _apply_delivery_result(
        task,
        from_status,
        to_status,
        ensure_utc(now),
        actor_account_id=actor_account_id,
        last_error=last_error,
        next_retry_at=next_retry_at,
    )
    task.status = to_status

    resolved_action = action or _DEAD_LETTER_ACTIONS.get(
        (from_status, to_status), f"NOTIFICATION_{to_status}"
    )
    audit = build_audit_entry(
        action=resolved_action,
        resource_type="NOTIFICATION",
        resource_id=task.id,
        ticket_id=task.related_ticket_id,
        actor_account_id=actor_account_id,
        request_id=request_id,
        snapshot={
            "from_status": from_status,
            "to_status": to_status,
            "attempt_count": task.attempt_count,
        },
        audit_meta=audit_meta,
    )
    should_persist = persist_audit if write_audit is None else write_audit
    if should_persist:
        session.add(audit)
    return audit
