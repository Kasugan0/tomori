"""定期扫描 SLA、取消过期 AI 候选，并按配置清理失去证据引用的上传文件。

各阶段独立提交，清理文件前在 READ COMMITTED 事务中竞争上传锁并重新读取证据引用。
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import stat
import time
from collections import OrderedDict
from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from itertools import islice
from pathlib import Path
from typing import Final

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tomori.db.session import get_async_sessionmaker
from tomori.db.types import ensure_utc
from tomori.models.business_rule import BusinessRule
from tomori.models.fault_ticket import FaultTicket
from tomori.services.sla import run_sla_scan
from tomori.services.state_machine import transition_ticket
from tomori.settings import SLA_SCAN_INTERVAL_SECONDS, get_settings

logger = logging.getLogger(__name__)

DEFAULT_AI_CANDIDATE_TTL_HOURS: Final[int] = 72
DEFAULT_ORPHAN_CLEANUP_AGE_HOURS: Final[int] = 24
DEFAULT_ORPHAN_CLEANUP_BATCH_SIZE: Final[int] = 500

__all__ = [
    "DEFAULT_AI_CANDIDATE_TTL_HOURS",
    "DEFAULT_ORPHAN_CLEANUP_AGE_HOURS",
    "DEFAULT_ORPHAN_CLEANUP_BATCH_SIZE",
    "cleanup_orphan_uploads_once",
    "expire_stale_ai_candidates_once",
    "run_sla_scan_once",
    "sla_scanner_loop",
]


async def _get_ai_candidate_ttl_hours(session: AsyncSession) -> int:
    rule_value = await session.scalar(
        select(BusinessRule.rule_value).where(
            BusinessRule.rule_code == "ai_candidate_ttl_hours",
            BusinessRule.is_active.is_(True),
        )
    )
    if isinstance(rule_value, dict):
        raw_ttl = rule_value.get("ttl_hours")
        if isinstance(raw_ttl, int) and not isinstance(raw_ttl, bool) and raw_ttl > 0:
            return raw_ttl
    return DEFAULT_AI_CANDIDATE_TTL_HOURS


async def run_sla_scan_once(
    session_factory: async_sessionmaker[AsyncSession] | None = None,
) -> dict[str, int]:
    """在单次数据库事务内执行 `tomori.services.sla.run_sla_scan`。"""
    factory = session_factory or get_async_sessionmaker()
    async with factory() as session, session.begin():
        return await run_sla_scan(session)


async def expire_stale_ai_candidates_once(
    session: AsyncSession,
    *,
    now: datetime | None = None,
) -> int:
    "清理超期未确认的 `AI_CANDIDATE_PENDING` 工单并发送 `AI_CANDIDATE_EXPIRED` 通知。"

    async def _run() -> int:
        current_time = ensure_utc(now)
        ttl_hours = await _get_ai_candidate_ttl_hours(session)
        cutoff = current_time - timedelta(hours=ttl_hours)

        stmt = (
            select(FaultTicket)
            .where(
                FaultTicket.status == "AI_CANDIDATE_PENDING",
                FaultTicket.created_at <= cutoff,
            )
            .order_by(FaultTicket.created_at.asc(), FaultTicket.id.asc())
            .with_for_update(skip_locked=True)
        )
        stale_tickets = (await session.scalars(stmt)).all()
        if not stale_tickets:
            return 0

        reason = f"AI candidate expired after {ttl_hours}h TTL"
        for ticket in stale_tickets:
            await transition_ticket(
                session,
                ticket,
                to_status="CANCELLED",
                actor_account_id=None,
                action="TICKET_CANCELLED",
                cancel_reason=reason,
                notify=[("AI_CANDIDATE_EXPIRED", [ticket.reporter_account_id])],
            )

        await session.flush()
        return len(stale_tickets)

    if session.in_transaction():
        return await _run()
    async with session.begin():
        return await _run()


def _normalize_rel_key(raw_path: str) -> str:
    return raw_path.replace("\\", "/").lstrip("./")


_scan_cursors: OrderedDict[Path, Generator[Path]] = OrderedDict()


def _walk_uploads(root: Path) -> Generator[Path]:
    def walk(directory: Path, depth: int) -> Generator[Path]:
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    path = Path(entry.path)
                    yield path
                    name = entry.name
                    descend = (
                        depth == 0
                        and (name in {"demo", "vision"} or re.fullmatch(r"\d{4}", name))
                    ) or (depth == 1 and re.fullmatch(r"\d{2}", name))
                    if not descend:
                        continue
                    try:
                        is_directory = entry.is_dir(follow_symlinks=False)
                    except OSError:
                        logger.warning(
                            "Failed to stat upload directory %s", path, exc_info=True
                        )
                        continue
                    if is_directory:
                        yield from walk(path, depth + 1)
        except OSError:
            logger.warning(
                "Failed to scan upload directory %s", directory, exc_info=True
            )

    yield from walk(root, 0)


def _next_upload_paths(root: Path, batch_size: int) -> list[Path]:
    cursor = _scan_cursors.pop(root, None)
    if cursor is None:
        cursor = _walk_uploads(root)
    try:
        paths = list(islice(cursor, batch_size))
    except BaseException:
        cursor.close()
        raise
    if len(paths) < batch_size:
        cursor.close()
    else:
        _scan_cursors[root] = cursor
        if len(_scan_cursors) > 16:
            _, oldest = _scan_cursors.popitem(last=False)
            oldest.close()
    return paths


async def cleanup_orphan_uploads_once(
    session: AsyncSession,
    *,
    upload_dir: Path | None = None,
    min_age_hours: int = DEFAULT_ORPHAN_CLEANUP_AGE_HOURS,
    batch_size: int = DEFAULT_ORPHAN_CLEANUP_BATCH_SIZE,
    now: datetime | None = None,
) -> int:
    """按批删除超过最小保留时间、无证据引用的托管上传文件。"""
    if min_age_hours < 0:
        raise ValueError("min_age_hours must be >= 0")
    if batch_size < 1:
        raise ValueError("batch_size must be >= 1")

    session.info["orphan_cleanup_pending"] = False
    root = (upload_dir or get_settings().upload_dir).resolve()
    if not root.is_dir():
        return 0
    session.info["orphan_cleanup_pending"] = True

    isolation = await session.scalar(text("SHOW transaction_isolation"))
    if isolation != "read committed":
        raise RuntimeError("Orphan cleanup requires READ COMMITTED isolation")
    acquired = await session.scalar(
        text(
            "SELECT pg_try_advisory_xact_lock("
            "hashtextextended('tomori:upload-files', 0))"
        )
    )
    if not acquired:
        return 0

    current_time = ensure_utc(now)
    cutoff = current_time - timedelta(hours=min_age_hours)

    paths = _next_upload_paths(root, batch_size)
    deleted = 0
    for path in paths:
        try:
            mode = path.lstat().st_mode
        except OSError:
            logger.warning("Failed to stat orphan upload file %s", path, exc_info=True)
            continue
        if not stat.S_ISREG(mode):
            continue
        try:
            resolved = path.resolve()
            rel_posix = resolved.relative_to(root).as_posix()
        except ValueError:
            continue
        except OSError:
            logger.warning(
                "Failed to resolve orphan upload file %s", path, exc_info=True
            )
            continue

        uuid_pattern = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
        if not (
            re.fullmatch(
                rf"\d{{4}}/\d{{2}}/{uuid_pattern}\.(?:jpg|jpeg|png|webp)", rel_posix
            )
            or re.fullmatch(rf"vision/{uuid_pattern}_annotated\.jpg", rel_posix)
            or re.fullmatch(r"demo/[0-9a-f]{64}\.(?:jpg|jpeg|png|webp)", rel_posix)
            or re.fullmatch(r"demo/\.demo-tmp-[0-9a-f]{32}\.tmp", rel_posix)
        ):
            continue

        try:
            mtime = datetime.fromtimestamp(path.stat().st_mtime, tz=UTC)
        except OSError:
            logger.warning("Failed to stat orphan upload file %s", path, exc_info=True)
            continue
        if mtime >= cutoff:
            continue

        keys = {
            "relative": rel_posix,
            "prefixed": _normalize_rel_key(f"{root.name}/{rel_posix}"),
            "absolute": _normalize_rel_key(resolved.as_posix()),
            "analysis": (
                path.name.removesuffix("_annotated.jpg")
                if rel_posix.startswith("vision/")
                else None
            ),
        }
        try:
            referenced = (
                await session.execute(
                    text(
                        "SELECT 1 WHERE EXISTS (SELECT 1 FROM fault_evidences WHERE "
                        "md5(ltrim(regexp_replace(replace(storage_path, chr(92), '/'), "
                        "'(/[.]?)+/', '/', 'g'), './')) "
                        "IN (md5(:relative), md5(:prefixed), md5(:absolute)) AND "
                        "ltrim(regexp_replace(replace(storage_path, chr(92), '/'), "
                        "'(/[.]?)+/', '/', 'g'), './') "
                        "IN (:relative, :prefixed, :absolute)) OR EXISTS "
                        "(SELECT 1 FROM fault_evidences WHERE "
                        "md5(ltrim(regexp_replace(replace("
                        "ai_result_json->>'annotated_image_url', chr(92), '/'), "
                        "'(/[.]?)+/', '/', 'g'), './')) "
                        "IN (md5(:relative), md5(:prefixed), md5(:absolute)) AND "
                        "ltrim(regexp_replace(replace("
                        "ai_result_json->>'annotated_image_url', chr(92), '/'), "
                        "'(/[.]?)+/', '/', 'g'), './') "
                        "IN (:relative, :prefixed, :absolute)) "
                        "OR EXISTS (SELECT 1 FROM fault_evidences WHERE "
                        "analysis_id = CAST(:analysis AS uuid))"
                    ),
                    keys,
                )
            ).all()
        except BaseException:
            cursor = _scan_cursors.pop(root, None)
            if cursor is not None:
                cursor.close()
            raise
        if referenced:
            continue

        try:
            path.unlink(missing_ok=True)
            deleted += 1
        except OSError:
            logger.warning(
                "Failed to remove orphan upload file %s", resolved, exc_info=True
            )

    session.info["orphan_cleanup_pending"] = root in _scan_cursors
    return deleted


async def sla_scanner_loop(
    stop_event: asyncio.Event,
    *,
    interval_seconds: float = SLA_SCAN_INTERVAL_SECONDS,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    include_orphan_cleanup: bool = False,
    orphan_cleanup_interval_seconds: float = 86_400.0,
) -> None:
    (
        "周期性 SLA 扫描与 AI 候选 TTL 清理后台循环，响应 `stop_event` "
        r"/ `CancelledError` 退出。"
    )
    if interval_seconds <= 0:
        raise ValueError("interval_seconds must be > 0")

    factory = session_factory or get_async_sessionmaker()
    last_cleanup_monotonic = time.monotonic()

    while not stop_event.is_set():
        try:
            scan_summary = await run_sla_scan_once(session_factory=factory)
            async with factory() as session, session.begin():
                expired_count = await expire_stale_ai_candidates_once(session)

            cleaned_count = 0
            if (
                include_orphan_cleanup
                and (time.monotonic() - last_cleanup_monotonic)
                >= orphan_cleanup_interval_seconds
            ):
                async with factory() as session, session.begin():
                    cleaned_count = await cleanup_orphan_uploads_once(session)
                    cleanup_pending = session.info.get("orphan_cleanup_pending", False)
                if not cleanup_pending:
                    last_cleanup_monotonic = time.monotonic()

            if any(scan_summary.values()) or expired_count > 0 or cleaned_count > 0:
                logger.info(
                    "SLA scanner tick completed: scan=%s expired=%d orphan_deleted=%d",
                    scan_summary,
                    expired_count,
                    cleaned_count,
                )
        except asyncio.CancelledError:
            logger.info("SLA scanner loop cancelled; shutting down cleanly")
            raise
        except Exception:
            logger.exception("SLA scanner tick failed; will retry on next interval")

        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval_seconds)
        except TimeoutError:
            continue
        except asyncio.CancelledError:
            logger.info(
                "SLA scanner loop cancelled while waiting; shutting down cleanly"
            )
            raise
