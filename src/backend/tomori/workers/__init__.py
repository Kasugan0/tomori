"""按需导出通知投递、SLA 扫描与上传清理的工作协程。"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from tomori.workers.notifier import (
        DEFAULT_NOTIFIER_BATCH_SIZE,
        DEFAULT_NOTIFIER_INTERVAL_SECONDS,
        PROCESSING_TIMEOUT_MINUTES,
        WORKER_PROCESSING_TIMEOUT_ERROR,
        ChannelDispatcher,
        DeliveryResult,
        compute_backoff_seconds,
        default_channel_dispatcher,
        notifier_loop,
        process_due_notifications_once,
        recover_stuck_processing_tasks,
    )
    from tomori.workers.sla_scanner import (
        DEFAULT_AI_CANDIDATE_TTL_HOURS,
        DEFAULT_ORPHAN_CLEANUP_AGE_HOURS,
        DEFAULT_ORPHAN_CLEANUP_BATCH_SIZE,
        cleanup_orphan_uploads_once,
        expire_stale_ai_candidates_once,
        run_sla_scan_once,
        sla_scanner_loop,
    )

__all__ = [
    "DEFAULT_AI_CANDIDATE_TTL_HOURS",
    "DEFAULT_NOTIFIER_BATCH_SIZE",
    "DEFAULT_NOTIFIER_INTERVAL_SECONDS",
    "DEFAULT_ORPHAN_CLEANUP_AGE_HOURS",
    "DEFAULT_ORPHAN_CLEANUP_BATCH_SIZE",
    "PROCESSING_TIMEOUT_MINUTES",
    "WORKER_PROCESSING_TIMEOUT_ERROR",
    "ChannelDispatcher",
    "DeliveryResult",
    "cleanup_orphan_uploads_once",
    "compute_backoff_seconds",
    "default_channel_dispatcher",
    "expire_stale_ai_candidates_once",
    "notifier_loop",
    "process_due_notifications_once",
    "recover_stuck_processing_tasks",
    "run_sla_scan_once",
    "sla_scanner_loop",
]

_SLA_SCANNER_EXPORTS = frozenset(
    {
        "DEFAULT_AI_CANDIDATE_TTL_HOURS",
        "DEFAULT_ORPHAN_CLEANUP_AGE_HOURS",
        "DEFAULT_ORPHAN_CLEANUP_BATCH_SIZE",
        "cleanup_orphan_uploads_once",
        "expire_stale_ai_candidates_once",
        "run_sla_scan_once",
        "sla_scanner_loop",
    }
)


def __getattr__(name: str) -> Any:
    if name not in __all__:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    if name in _SLA_SCANNER_EXPORTS:
        from tomori.workers import sla_scanner

        return getattr(sla_scanner, name)
    from tomori.workers import notifier

    return getattr(notifier, name)
