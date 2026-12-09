"""工单写入流程与面向 API 的公共服务入口。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Never
from zoneinfo import ZoneInfo

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from tomori.db.types import ensure_utc
from tomori.models.account import Account
from tomori.models.audit_log import AuditLog
from tomori.models.fault_evidence import FaultEvidence
from tomori.models.fault_ticket import FaultTicket
from tomori.models.lighting_point import LightingPoint
from tomori.models.rework_order import ReworkOrder
from tomori.schemas.ticket import (
    CandidateDecisionIn,
    TicketCancelIn,
    TicketUpdateDraftIn,
)
from tomori.services.auth import (
    get_authorized_region_ids,
    has_valid_region_scope,
)
from tomori.services.exceptions import (
    FORBIDDEN_REGION_SCOPE,
    FORBIDDEN_ROLE,
    INVALID_STATE_TRANSITION,
    VALIDATION_ERROR,
    AppError,
)
from tomori.services.grading import GradingOutcome, evaluate_ticket_grading
from tomori.services.media_io.images import (
    ValidatedMediaFile,
    async_validate_and_normalize_image,
)
from tomori.services.media_io.storage import validate_upload_count
from tomori.services.media_journal import FileJournal
from tomori.services.scope_locks import ScopeKey, acquire_scope_locks
from tomori.services.sla import get_ticket_deadlines
from tomori.services.state_machine import (
    build_audit_entry,
    create_ticket_record,
    list_region_admin_ids,
    transition_ticket,
)
from tomori.services.tickets import lifecycle
from tomori.services.tickets.ai import (
    _pick_primary_candidate,
    _run_vision_on_file,
    build_zero_candidate_audit,
)
from tomori.services.tickets.conflicts import (
    _duplicate_error,
    _find_active_duplicate_ticket,
    active_ticket_savepoint,
)
from tomori.services.tickets.evidence import (
    _lock_upload_files,
    _persist_evidences,
    _save_batch,
    bind_orphan_evidences,
    check_evidence_hashes,
    validate_evidence_upload,
    validate_manual_candidate_decisions,
)
from tomori.services.tickets.location import (
    lock_inspection_point,
    require_inspection_region,
    resolve_asset_point_id,
    resolve_inspection_point,
    resolve_manual_report_target,
)
from tomori.settings import MAX_FILES_PER_REQUEST

__all__ = [
    "analyze_ai_candidates_flow",
    "cancel_ticket_flow",
    "create_manual_ticket_flow",
    "next_ticket_no",
    "patch_ticket_draft_flow",
    "upload_ticket_evidences_flow",
]

_SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")


async def next_ticket_no(session: AsyncSession, *, now: datetime | None = None) -> str:
    """生成 `FT-YYYYMMDD-NNNN`（上海时区日期 + 当日已用最大序号 + 1）。

    以「当日最大序号」而非 `count()` 递推：撤销或删除过的单号不会被重复占用。
    同一天的编号分配使用事务级咨询锁串行化。
    """
    day_str = ensure_utc(now).astimezone(_SHANGHAI_TZ).strftime("%Y%m%d")
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:lock_name, 0))"),
        {"lock_name": f"tomori:ticket-number:{day_str}"},
    )
    prefix = f"FT-{day_str}-"
    used: set[int] = set()
    rows = await session.scalars(
        select(FaultTicket.ticket_no).where(FaultTicket.ticket_no.like(f"{prefix}%"))
    )
    for ticket_no in rows:
        suffix = ticket_no.rsplit("-", 1)[-1]
        if suffix.isdigit():
            used.add(int(suffix))
    return f"{prefix}{max(used, default=0) + 1:04d}"


async def _validate_media_batch(
    raw_files: list[tuple[bytes, str | None, str | None]],
    *,
    min_count: int,
    max_upload_bytes: int,
    validated_files: list[ValidatedMediaFile] | None = None,
) -> list[ValidatedMediaFile]:
    """数量 + 逐图 4 层白名单/EXIF 归一化，全部通过才返回（落盘在调用方之后执行）。

    同批次内内容完全相同的图片会被显式拒绝：`uq_fault_evidences_sha256_per_ticket`
    不允许同一工单重复挂同一张图，静默丢弃会让「每张图一行证据」变成不可验证的承诺。
    """
    validate_upload_count(
        len(raw_files), min_count=min_count, max_count=MAX_FILES_PER_REQUEST
    )
    if validated_files is not None and len(validated_files) != len(raw_files):
        raise ValueError("validated_files must match raw_files")
    validated: list[ValidatedMediaFile] = []
    seen: set[str] = set()
    for idx, (raw, filename, content_type) in enumerate(raw_files):
        media = (
            validated_files[idx]
            if validated_files is not None
            else await async_validate_and_normalize_image(
                raw,
                filename=filename,
                content_type=content_type,
                file_index=idx,
                max_bytes=max_upload_bytes,
            )
        )
        if media.sha256 in seen:
            raise AppError(
                VALIDATION_ERROR,
                f"第 {idx + 1} 个文件与同批次其他文件内容完全相同",
                {
                    "file_index": idx,
                    "sha256": media.sha256,
                    "reason": "DUPLICATE_EVIDENCE",
                },
            )
        seen.add(media.sha256)
        validated.append(media)
    return validated


async def _resolve_target_region(
    session: AsyncSession,
    *,
    lighting_point_id: int | None,
    region_id: int | None,
    actor: Account,
    has_inspect_scope_fn: Callable[[int], Awaitable[None]],
) -> tuple[int, LightingPoint | None]:
    """解析目标区域并完成区域 `INSPECT` 授权校验（第 1 步）。"""
    if lighting_point_id is not None:
        point = await resolve_inspection_point(
            session, lighting_point_id=lighting_point_id, region_id=region_id
        )
        await has_inspect_scope_fn(point.region_id)
        return point.region_id, point

    if region_id is not None:
        await require_inspection_region(session, region_id)
        await has_inspect_scope_fn(region_id)
        return region_id, None

    authorized = await get_authorized_region_ids(
        session, actor.id, scope_type="INSPECT"
    )
    if not authorized:
        raise AppError(
            FORBIDDEN_REGION_SCOPE,
            "您尚未获得任何区域的巡查授权",
            {"required_scope": "INSPECT"},
        )
    target = sorted(authorized)[0]
    await has_inspect_scope_fn(target)
    return target, None


async def _analyze_saved_files(
    raw_files: list[tuple[bytes, str | None, str | None]],
    rel_paths: list[str],
    upload_dir: Path,
    scene_lighting_hint: str,
    journal: FileJournal,
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for rel_path, original in zip(rel_paths, raw_files, strict=True):
        payload, analysis_id, baseline, _ = await _run_vision_on_file(
            upload_dir / rel_path,
            upload_dir=upload_dir,
            original_image_url=original[1] or Path(rel_path).name,
            scene_lighting_hint=scene_lighting_hint,
            journal=journal,
        )
        results.append(
            {
                "result": payload,
                "analysis_id": analysis_id,
                "baseline": baseline,
            }
        )
    return results


async def _create_candidate_ticket(
    session: AsyncSession,
    *,
    primary: dict[str, Any],
    point: LightingPoint,
    facility_asset_id: int | None,
    actor: Account,
    actor_role_code: str,
    now: datetime,
) -> tuple[FaultTicket, list[AuditLog]]:
    fault_type = str(primary["candidate_fault_type"])
    max_confidence = Decimal(
        str(round(float(primary.get("fused_confidence") or 0.0), 3))
    )

    existing = await _find_active_duplicate_ticket(
        session, lighting_point_id=point.id, fault_type=fault_type
    )
    if existing is not None:
        raise _duplicate_error(existing)

    async with active_ticket_savepoint(
        session,
        lighting_point_id=point.id,
        fault_type=fault_type,
        find_duplicate=_find_active_duplicate_ticket,
    ):
        return await create_ticket_record(
            session,
            ticket_no=await next_ticket_no(session, now=now),
            region_id=point.region_id,
            lighting_point_id=point.id,
            facility_asset_id=facility_asset_id,
            report_source="AI_CANDIDATE",
            fault_type=fault_type,
            title=f"[AI候选] {point.name} {fault_type}"[:128],
            description=primary.get("diagnostic_summary"),
            reporter_account_id=actor.id,
            initial_status="AI_CANDIDATE_PENDING",
            priority=None,
            grading_snapshot_json=None,
            confirmed_by_inspector=False,
            confirmed_by_inspector_id=None,
            confirmed_at=None,
            ai_suggestion_json={
                "primary_fault_type": fault_type,
                "max_fused_confidence": float(max_confidence),
                "requires_inspector_confirmation": True,
            },
            ai_max_confidence=max_confidence,
            response_deadline_at=None,
            repair_deadline_at=None,
            actor_username=actor.username,
            actor_role_code=actor_role_code,
            action="AI_CANDIDATE_GENERATED",
            notify=[("AI_CANDIDATE_CREATED", [actor.id])],
            persist_audit=False,
        )


async def analyze_ai_candidates_flow(
    session: AsyncSession,
    *,
    raw_files: list[tuple[bytes, str | None, str | None]],
    lighting_point_id: int | None,
    facility_asset_id: int | None,
    region_id: int | None,
    scene_lighting_hint: str,
    actor: Account,
    actor_role_code: str,
    has_inspect_scope_fn: Callable[[int], Awaitable[None]],
    deny_inspect_scope_fn: Callable[[int], Awaitable[Never]],
    guard_actor_write_fn: Callable[[], Awaitable[None]],
    upload_dir: Path,
    max_upload_bytes: int,
    journal: FileJournal,
    validated_files: list[ValidatedMediaFile] | None = None,
) -> tuple[FaultTicket | None, list[FaultEvidence], list[AuditLog]]:
    """分析图片；预校验结果仅供内部传入，必须与原始文件同源且同序。"""
    now = ensure_utc()
    lighting_point_id = await resolve_asset_point_id(
        session, lighting_point_id, facility_asset_id, has_inspect_scope_fn
    )
    target_region_id, point = await _resolve_target_region(
        session,
        lighting_point_id=lighting_point_id,
        region_id=region_id,
        actor=actor,
        has_inspect_scope_fn=has_inspect_scope_fn,
    )

    # 2–7. 数量 + 4 层白名单 + EXIF 归一化（全部通过才进入写盘）
    validated = await _validate_media_batch(
        raw_files,
        min_count=1,
        max_upload_bytes=max_upload_bytes,
        validated_files=validated_files,
    )

    # 8–9. 落盘 + 逐图视觉推理（D2：任一步失败删除全部已写文件）
    await _lock_upload_files(session)
    rel_paths = _save_batch(validated, upload_dir=upload_dir, now=now, journal=journal)
    results = await _analyze_saved_files(
        raw_files, rel_paths, upload_dir, scene_lighting_hint, journal
    )
    primary = _pick_primary_candidate(entry["result"] for entry in results)
    await guard_actor_write_fn()

    scope_key: ScopeKey = (actor.id, target_region_id, "INSPECT")
    scope_locks = (
        await acquire_scope_locks(session, [(scope_key, "shared")])
        if actor_role_code != "ADMIN"
        else None
    )

    if point is not None:
        point = await lock_inspection_point(
            session,
            point=point,
            target_region_id=target_region_id,
            facility_asset_id=facility_asset_id,
        )
    if scope_locks is not None and await scope_locks.valid_scope(scope_key) is None:
        await deny_inspect_scope_fn(target_region_id)

    ticket: FaultTicket | None = None
    audits: list[AuditLog] = []
    if primary is not None:
        if point is None:
            raise AppError(
                VALIDATION_ERROR,
                "存在故障候选，请显式指定照明点位或设施资产",
                {"field": "lighting_point_id", "region_id": target_region_id},
            )
        ticket, audits = await _create_candidate_ticket(
            session,
            primary=primary,
            point=point,
            facility_asset_id=facility_asset_id,
            actor=actor,
            actor_role_code=actor_role_code,
            now=now,
        )
    evidences = _persist_evidences(
        session,
        validated,
        rel_paths,
        ticket_id=ticket.id if ticket is not None else None,
        evidence_type="INSPECTION_PHOTO",
        actor_id=actor.id,
        now=now,
        ai_results=results,
    )
    await session.flush()
    if primary is None:
        audits.append(
            build_zero_candidate_audit(
                actor, actor_role_code, target_region_id, len(evidences)
            )
        )
    return ticket, evidences, audits


async def _create_graded_ticket(
    session: AsyncSession,
    *,
    point: LightingPoint,
    facility_asset_id: int | None,
    fault_type: str,
    title: str,
    description: str | None,
    grade: GradingOutcome,
    actor: Account,
    actor_role_code: str,
    ts: datetime,
) -> tuple[FaultTicket, list[AuditLog]]:
    response_deadline_at, repair_deadline_at = await get_ticket_deadlines(
        session, confirmed_at=ts
    )
    admin_ids = await list_region_admin_ids(session, point.region_id)

    await _lock_upload_files(session)
    async with active_ticket_savepoint(
        session,
        lighting_point_id=point.id,
        fault_type=fault_type,
        find_duplicate=_find_active_duplicate_ticket,
    ):
        ticket, audits = await create_ticket_record(
            session,
            ticket_no=await next_ticket_no(session, now=ts),
            region_id=point.region_id,
            lighting_point_id=point.id,
            facility_asset_id=facility_asset_id,
            report_source=(
                "MANUAL_ADMIN" if actor_role_code == "ADMIN" else "MANUAL_INSPECT"
            ),
            fault_type=fault_type,
            title=title,
            description=description,
            reporter_account_id=actor.id,
            initial_status="PENDING_DISPATCH",
            priority=grade.priority,
            grading_snapshot_json=grade.snapshot_json,
            confirmed_by_inspector=True,
            confirmed_by_inspector_id=actor.id,
            confirmed_at=ts,
            response_deadline_at=response_deadline_at,
            repair_deadline_at=repair_deadline_at,
            actor_username=actor.username,
            actor_role_code=actor_role_code,
            action="TICKET_CREATED",
            notify=[("TICKET_CONFIRMED", admin_ids)],
            persist_audit=False,
        )

    audits.append(
        build_audit_entry(
            action="TICKET_GRADED",
            resource_type="FAULT_TICKET",
            resource_id=ticket.id,
            ticket_id=ticket.id,
            actor_account_id=actor.id,
            actor_username=actor.username,
            actor_role_code=actor_role_code,
            snapshot=grade.snapshot_json,
        )
    )
    return ticket, audits


async def create_manual_ticket_flow(
    session: AsyncSession,
    *,
    lighting_point_id: int,
    facility_asset_id: int | None,
    fault_type: str,
    title: str,
    description: str | None,
    safety_flag: bool,
    manual_note: str | None,
    evidence_ids: list[int],
    candidate_decisions: list[CandidateDecisionIn] | None,
    raw_files: list[tuple[bytes, str | None, str | None]],
    actor: Account,
    actor_role_code: str,
    upload_dir: Path,
    max_upload_bytes: int,
    journal: FileJournal,
    now: datetime | None = None,
) -> tuple[FaultTicket, list[AuditLog]]:
    """纯人工报障：直接 `PENDING_DISPATCH` + 分级 + 48h 暂不写入的响应/修复截止时间。

    本函数绝不导入 `tomori.vision`（D1），视觉不可用时仍返回 `201`。
    """
    ts = ensure_utc(now)
    point, asset_importance = await resolve_manual_report_target(
        session,
        lighting_point_id=lighting_point_id,
        facility_asset_id=facility_asset_id,
    )
    validated = await _validate_media_batch(
        raw_files, min_count=0, max_upload_bytes=max_upload_bytes
    )

    existing = await _find_active_duplicate_ticket(
        session, lighting_point_id=point.id, fault_type=fault_type
    )
    if existing is not None:
        raise _duplicate_error(existing)

    grade = await evaluate_ticket_grading(
        session,
        fault_type=fault_type,
        road_level=point.road_level,
        asset_importance=asset_importance,
        safety_flag=safety_flag,
    )
    ticket, audits = await _create_graded_ticket(
        session,
        point=point,
        facility_asset_id=facility_asset_id,
        fault_type=fault_type,
        title=title,
        description=description,
        grade=grade,
        actor=actor,
        actor_role_code=actor_role_code,
        ts=ts,
    )
    _persist_evidences(
        session,
        validated,
        _save_batch(validated, upload_dir=upload_dir, now=ts, journal=journal),
        ticket_id=ticket.id,
        evidence_type="INSPECTION_PHOTO",
        actor_id=actor.id,
        now=ts,
    )
    orphans = await bind_orphan_evidences(
        session,
        evidence_ids=evidence_ids,
        validated=validated,
        actor_id=actor.id,
        actor_role_code=actor_role_code,
        ticket_id=ticket.id,
    )
    if candidate_decisions:
        validate_manual_candidate_decisions(orphans, candidate_decisions)
        audits[0].business_snapshot_json = {
            **(audits[0].business_snapshot_json or {}),
            "candidate_decisions": [
                entry.model_dump(mode="json") for entry in candidate_decisions
            ],
        }

    await session.flush()
    return ticket, audits


async def patch_ticket_draft_flow(
    session: AsyncSession,
    *,
    ticket: FaultTicket,
    payload: TicketUpdateDraftIn,
) -> FaultTicket:
    """编辑 AI 待确认草稿（仅 `AI_CANDIDATE_PENDING`）。"""
    return await lifecycle.patch_ticket_draft_flow(
        session,
        ticket=ticket,
        payload=payload,
        find_duplicate=_find_active_duplicate_ticket,
    )


async def cancel_ticket_flow(
    session: AsyncSession,
    *,
    ticket: FaultTicket,
    payload: TicketCancelIn,
    actor: Account,
    actor_role_code: str,
    now: datetime | None = None,
) -> tuple[FaultTicket, list[AuditLog]]:
    """撤销工单（A4 / A5）：仅 `AI_CANDIDATE_PENDING` 与 `PENDING_DISPATCH` 可撤。"""
    ts = ensure_utc(now)
    if ticket.status not in {"AI_CANDIDATE_PENDING", "PENDING_DISPATCH"}:
        raise AppError(
            INVALID_STATE_TRANSITION,
            f"当前状态 {ticket.status} 不允许撤销（返修单须走 /review-resolve）",
            {
                "entity": "fault_tickets",
                "from_status": ticket.status,
                "to_status": "CANCELLED",
                "allowed_from": ["AI_CANDIDATE_PENDING", "PENDING_DISPATCH"],
            },
        )

    if actor_role_code == "INSPECTOR" and ticket.reporter_account_id != actor.id:
        # 草稿单允许同区域巡查员撤销；已确认待派工单只允许报障人本人。
        scope = None
        if ticket.status == "AI_CANDIDATE_PENDING":
            scope = await has_valid_region_scope(
                session,
                account_id=actor.id,
                region_id=ticket.region_id,
                scope_type="INSPECT",
            )
        if scope is None:
            raise AppError(
                FORBIDDEN_ROLE,
                "仅报障人本人或持有该区域巡查授权的巡查员可撤销此工单",
                {"ticket_id": ticket.id, "required_scope": "INSPECT"},
            )

    active_rework_id = await session.scalar(
        select(ReworkOrder.id)
        .where(
            ReworkOrder.ticket_id == ticket.id,
            ReworkOrder.status.notin_(("PASSED", "CLOSED_BY_REVIEW", "CANCELLED")),
        )
        .with_for_update()
    )
    if active_rework_id is not None:
        raise AppError(
            INVALID_STATE_TRANSITION,
            "存在活跃返修单，不能普通撤销；请继续改派，进入人工复核后按复核流程处理",
            {"ticket_id": ticket.id, "rework_order_id": active_rework_id},
        )

    admin_ids = await list_region_admin_ids(session, ticket.region_id)
    audit = await transition_ticket(
        session,
        ticket,
        to_status="CANCELLED",
        actor_account_id=actor.id,
        actor_username=actor.username,
        actor_role_code=actor_role_code,
        action="TICKET_CANCELLED",
        cancel_reason=payload.cancel_reason,
        now=ts,
        notify=[("TICKET_CANCELLED", admin_ids)],
        persist_audit=False,
    )
    return ticket, [audit]


async def upload_ticket_evidences_flow(
    session: AsyncSession,
    *,
    ticket: FaultTicket,
    raw_files: list[tuple[bytes, str | None, str | None]],
    evidence_type: str,
    actor: Account,
    upload_dir: Path,
    max_upload_bytes: int,
    journal: FileJournal,
    now: datetime | None = None,
) -> list[FaultEvidence]:
    """为既有工单补传静态图片证据（1..10 张，同票 sha256 去重由 DB 兜底）。"""
    validate_evidence_upload(ticket, evidence_type)
    ts = ensure_utc(now)
    validated = await _validate_media_batch(
        raw_files, min_count=1, max_upload_bytes=max_upload_bytes
    )

    await check_evidence_hashes(session, ticket.id, validated)

    await _lock_upload_files(session)
    created = _persist_evidences(
        session,
        validated,
        _save_batch(validated, upload_dir=upload_dir, now=ts, journal=journal),
        ticket_id=ticket.id,
        evidence_type=evidence_type,
        actor_id=actor.id,
        now=ts,
    )
    await session.flush()
    # `_persist_evidences` 对无 AI 载荷写入了 SQL `null()` 表达式，flush 后需显式
    # refresh 才能把 `ai_result_json=None` 与服务端时间落回 Python 实例，
    # 防 `MissingGreenlet`。
    for ev in created:
        await session.refresh(ev)
    return created
