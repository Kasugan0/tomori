"""工单证据落盘、持久化与人工报障的候选绑定。"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy import null, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from tomori.models.fault_evidence import FaultEvidence
from tomori.models.fault_ticket import FaultTicket
from tomori.schemas.ticket import CandidateDecisionIn
from tomori.services.exceptions import (
    INVALID_STATE_TRANSITION,
    VALIDATION_ERROR,
    AppError,
)
from tomori.services.media_io.images import ValidatedMediaFile
from tomori.services.media_io.storage import save_upload_file
from tomori.services.media_journal import FileJournal

# 终态工单不可复活；证据上传的角色和阶段权限由 API 层校验。
_TERMINAL_TICKET_STATUSES: frozenset[str] = frozenset({"CLOSED", "CANCELLED"})

_EVIDENCE_TYPES: frozenset[str] = frozenset(
    {"INSPECTION_PHOTO", "ANNOTATED_PHOTO", "REPAIR_PHOTO", "ACCEPTANCE_PHOTO"}
)


async def _lock_upload_files(session: AsyncSession) -> None:
    await session.execute(
        text(
            "SELECT pg_advisory_xact_lock_shared("
            "hashtextextended('tomori:upload-files', 0))"
        )
    )


def _save_batch(
    validated: list[ValidatedMediaFile],
    *,
    upload_dir: Path,
    now: datetime,
    journal: FileJournal,
) -> list[str]:
    """保存已校验图片并登记新建文件。"""
    rel_paths: list[str] = []
    for media in validated:
        rel_path, _ = save_upload_file(
            media, upload_dir, now=now, on_created=journal.track_created
        )
        rel_paths.append(rel_path)
    return rel_paths


def _persist_evidences(
    session: AsyncSession,
    validated: list[ValidatedMediaFile],
    rel_paths: list[str],
    *,
    ticket_id: int | None,
    evidence_type: str,
    actor_id: int,
    now: datetime,
    ai_results: list[dict[str, Any]] | None = None,
) -> list[FaultEvidence]:
    """以已落盘文件构造证据行（不再重复写盘）。

    `ai_result_json` 为空时必须写 SQL `NULL` 而非 JSON 字面量 `'null'`：
    `ck_fault_evidences_ai_safety_flags_required` 的 `ai_result_json IS NULL` 分支
    只认 SQL `NULL`，而 SQLAlchemy 对 `JSONB` 列绑定 Python `None`
    默认渲染成 `'null'::jsonb`。
    """
    evidences: list[FaultEvidence] = []
    for idx, (media, rel_path) in enumerate(zip(validated, rel_paths, strict=True)):
        ai_payload = ai_results[idx] if ai_results is not None else None
        evidence = FaultEvidence(
            ticket_id=ticket_id,
            analysis_id=uuid.UUID(ai_payload["analysis_id"]) if ai_payload else None,
            evidence_type=evidence_type,
            media_mime=media.mime,
            storage_path=rel_path,
            file_size_bytes=media.size_bytes,
            sha256=media.sha256,
            image_width=media.width,
            image_height=media.height,
            ai_result_json=ai_payload["result"] if ai_payload else null(),
            ai_is_baseline_mode=bool(ai_payload["baseline"]) if ai_payload else False,
            uploaded_by_account_id=actor_id,
            captured_at=now,
        )
        session.add(evidence)
        evidences.append(evidence)
    return evidences


async def bind_orphan_evidences(
    session: AsyncSession,
    *,
    evidence_ids: list[int],
    validated: list[ValidatedMediaFile],
    actor_id: int,
    actor_role_code: str,
    ticket_id: int,
) -> list[FaultEvidence]:
    """锁住并绑定本次人工报障选中的未归属证据。"""
    if not evidence_ids:
        return []
    orphan_stmt = select(FaultEvidence).where(
        FaultEvidence.id.in_(evidence_ids),
        FaultEvidence.ticket_id.is_(None),
    )
    if actor_role_code != "ADMIN":
        orphan_stmt = orphan_stmt.where(
            FaultEvidence.uploaded_by_account_id == actor_id
        )
    orphans = list((await session.scalars(orphan_stmt.with_for_update())).all())
    if len(orphans) != len(set(evidence_ids)):
        raise AppError(
            VALIDATION_ERROR,
            "证据不存在、已绑定或无权使用",
            {"field": "evidence_ids"},
        )
    taken = {media.sha256 for media in validated} | {ev.sha256 for ev in orphans}
    if len(taken) != len(validated) + len(orphans):
        raise AppError(
            VALIDATION_ERROR,
            "evidence_ids 中存在与本次上传内容重复的证据",
            {"reason": "DUPLICATE_EVIDENCE", "evidence_ids": evidence_ids},
        )
    for evidence in orphans:
        evidence.ticket_id = ticket_id
    return orphans


def iter_evidence_candidates(
    evidences: Iterable[FaultEvidence],
) -> Iterator[tuple[tuple[int, str], dict[str, Any]]]:
    """按证据与候选的复合键遍历已保存的视觉结果。"""
    for evidence in evidences:
        if evidence.ai_result_json is not None:
            for candidate in evidence.ai_result_json["candidates"]:
                yield (evidence.id, candidate["candidate_id"]), candidate


def validate_manual_candidate_decisions(
    orphans: list[FaultEvidence], decisions: list[CandidateDecisionIn]
) -> None:
    """有决定必须落在本次绑入证据的真实候选上。"""
    bound_candidates = {key for key, _ in iter_evidence_candidates(orphans)}
    submitted = {(entry.evidence_id, entry.candidate_id) for entry in decisions}
    if len(submitted) != len(decisions) or not submitted <= bound_candidates:
        raise AppError(
            VALIDATION_ERROR,
            "候选处置必须唯一且属于本次绑定证据的 AI 候选",
            {"field": "candidate_decisions"},
        )


def validate_evidence_upload(ticket: FaultTicket, evidence_type: str) -> None:
    """在媒体校验前拒绝无效证据类型或终态工单。"""
    if evidence_type not in _EVIDENCE_TYPES:
        raise AppError(
            VALIDATION_ERROR,
            f"不支持的证据类型 {evidence_type}",
            {"field": "evidence_type", "expected": sorted(_EVIDENCE_TYPES)},
        )
    # 状态机 A 终态守卫（`docs/DESIGN.md` §2.1：`CLOSED`/`CANCELLED` 不可复活）。
    # 必须先于媒体校验与 sha256 去重，避免对已终态工单做无意义解码/写盘再落库。
    if ticket.status in _TERMINAL_TICKET_STATUSES:
        raise AppError(
            INVALID_STATE_TRANSITION,
            f"工单 {ticket.ticket_no} 已处于终态 {ticket.status}，禁止继续追加证据",
            {
                "ticket_id": ticket.id,
                "status": ticket.status,
                "evidence_type": evidence_type,
            },
        )


async def check_evidence_hashes(
    session: AsyncSession, ticket_id: int, validated: list[ValidatedMediaFile]
) -> None:
    """追加证据前查重，数据库唯一约束处理并发写入。"""
    existing_hashes = set(
        (
            await session.scalars(
                select(FaultEvidence.sha256).where(FaultEvidence.ticket_id == ticket_id)
            )
        ).all()
    )
    duplicated = [
        media.sha256 for media in validated if media.sha256 in existing_hashes
    ]
    if duplicated:
        raise AppError(
            VALIDATION_ERROR,
            "该工单已存在内容完全相同的证据图片",
            {"reason": "DUPLICATE_EVIDENCE", "sha256": duplicated[0]},
        )
