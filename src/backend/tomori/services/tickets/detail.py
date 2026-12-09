"""序列化工单和证据，并显式加载工单详情。"""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tomori.models.acceptance_record import AcceptanceRecord
from tomori.models.account import Account
from tomori.models.audit_log import AuditLog
from tomori.models.dispatch_record import DispatchRecord
from tomori.models.fault_evidence import FaultEvidence
from tomori.models.fault_ticket import FaultTicket
from tomori.models.lighting_point import LightingPoint
from tomori.models.maintenance_region import MaintenanceRegion
from tomori.models.material_usage import MaterialUsage
from tomori.models.repair_process import RepairProcess
from tomori.models.rework_order import ReworkOrder
from tomori.schemas.common import FaultType, PriorityCode, TicketStatus
from tomori.schemas.dispatch import (
    DispatchRecordOut,
    MaterialUsageOut,
    RepairProcessOut,
)
from tomori.schemas.operations import AcceptanceRecordOut, ReworkOrderOut
from tomori.schemas.ticket import (
    AiCandidateEvidenceOut,
    FaultEvidenceOut,
    FaultTicketDetailOut,
    FaultTicketOut,
    TimelineEntryOut,
)
from tomori.services.exceptions import RESOURCE_NOT_FOUND, AppError
from tomori.services.media_io.storage import resolve_evidence_paths


def ticket_to_out(
    ticket: FaultTicket,
    *,
    region_name: str | None = None,
    point_code: str | None = None,
    point_name: str | None = None,
) -> FaultTicketOut:
    """把 ORM 工单转换为响应模型（可选带区域/点位展示名）。"""
    out = FaultTicketOut.model_validate(ticket)
    out.region_name = region_name
    out.point_code = point_code
    out.point_name = point_name
    return out


def _annotated_path(ev: FaultEvidence, upload_dir: Path) -> Path | None:
    """解析标注图路径；无 analysis_id、越界或不存在时返回 `None`。"""
    if ev.analysis_id is None:
        return None
    try:
        _, annotated = resolve_evidence_paths(
            ev.storage_path, ev.analysis_id, upload_dir
        )
    except Exception:
        return None
    return annotated if annotated is not None and annotated.is_file() else None


def _sanitized_ai_result(
    ev: FaultEvidence,
    *,
    raw_url: str,
    annotated_url: str | None,
) -> dict[str, Any] | None:
    """把 `ai_result_json` 内的本地路径替换为 API 相对 URL，并补 `evidence_id`。"""
    if ev.ai_result_json is None:
        return None
    return {
        **ev.ai_result_json,
        "evidence_id": ev.id,
        "original_image_url": raw_url,
        "annotated_image_url": annotated_url,
    }


def evidence_to_out(ev: FaultEvidence, upload_dir: Path) -> FaultEvidenceOut:
    """序列化单条证据，并注入 `raw_url` / `annotated_url`（无标注图时为 `None`）。"""
    raw_url = f"/api/v1/evidence/{ev.id}/raw"
    annotated_url = (
        f"/api/v1/evidence/{ev.id}/annotated"
        if _annotated_path(ev, upload_dir) is not None
        else None
    )
    return FaultEvidenceOut.model_validate(
        vars(ev)
        | {
            "ai_result_json": _sanitized_ai_result(
                ev, raw_url=raw_url, annotated_url=annotated_url
            ),
            "url": raw_url,
            "raw_url": raw_url,
            "annotated_url": annotated_url,
        }
    )


def build_ai_evidence_out(
    ev: FaultEvidence, upload_dir: Path
) -> AiCandidateEvidenceOut:
    """在 `evidence_to_out` 之上摊平 `ai_result_json` 摘要字段，供巡查台直接消费。"""
    base = evidence_to_out(ev, upload_dir)
    ai = base.ai_result_json
    if ai is None:
        return AiCandidateEvidenceOut(**base.model_dump())
    return AiCandidateEvidenceOut(
        **base.model_dump(),
        evidence_id=ev.id,
        inference_mode=ai.inference_mode,
        model_version=ai.model_version,
        original_image_url=ai.original_image_url,
        annotated_image_url=ai.annotated_image_url,
        image_quality=ai.image_quality,
        primary_fault_type_suggestion=ai.primary_fault_type_suggestion,
        max_fused_confidence=ai.max_fused_confidence,
        candidates=ai.candidates,
        requires_inspector_confirmation=ai.requires_inspector_confirmation,
        replaces_electrical_safety_check=ai.replaces_electrical_safety_check,
        disclaimer=ai.disclaimer,
    )


def dispatch_record_out(
    dispatch: DispatchRecord,
    *,
    ticket: FaultTicket | None,
    region_name: str | None = None,
    point: tuple[str, str] | None = None,
    technician: tuple[str, str] | None = None,
) -> DispatchRecordOut:
    """使用调用方已加载的派工记录和关联字段构造响应。"""
    out = DispatchRecordOut.model_validate(dispatch)
    if ticket is not None:
        out.ticket_no = ticket.ticket_no
        out.ticket_status = cast(TicketStatus, ticket.status)
        out.ticket_priority = cast("PriorityCode | None", ticket.priority)
        out.ticket_fault_type = cast(FaultType, ticket.fault_type)
        out.ticket_title = ticket.title
        out.repair_deadline_at = ticket.repair_deadline_at
    if point is not None:
        out.point_code, out.point_name = point
    out.region_name = region_name
    if technician is not None:
        out.technician_username, out.technician_full_name = technician
    return out


async def _load_dispatches(
    session: AsyncSession,
    ticket: FaultTicket,
    *,
    point: LightingPoint | None,
    region_name: str | None,
) -> list[DispatchRecordOut]:
    """查询派工记录及维修人员，再补充工单展示字段。"""
    dispatch_rows = (
        await session.execute(
            select(DispatchRecord, Account.username, Account.full_name)
            .join(Account, Account.id == DispatchRecord.technician_account_id)
            .where(DispatchRecord.ticket_id == ticket.id)
            .order_by(DispatchRecord.id.asc())
        )
    ).all()
    point_fields = (point.point_code, point.name) if point is not None else None
    return [
        dispatch_record_out(
            record,
            ticket=ticket,
            region_name=region_name,
            point=point_fields,
            technician=(username, full_name),
        )
        for record, username, full_name in dispatch_rows
    ]


async def _load_repair_processes(
    session: AsyncSession, ticket_id: int
) -> list[RepairProcessOut]:
    """显式查询维修过程和耗材，按维修过程归组耗材。"""
    repair_rows = (
        await session.scalars(
            select(RepairProcess)
            .where(RepairProcess.ticket_id == ticket_id)
            .order_by(RepairProcess.id.asc())
        )
    ).all()
    material_rows = (
        await session.scalars(
            select(MaterialUsage)
            .where(MaterialUsage.ticket_id == ticket_id)
            .order_by(MaterialUsage.id.asc())
        )
    ).all()
    materials_by_repair: dict[int, list[MaterialUsageOut]] = {}
    for material in material_rows:
        materials_by_repair.setdefault(material.repair_process_id, []).append(
            MaterialUsageOut.model_validate(material)
        )
    repair_processes = []
    for process in repair_rows:
        process_out = RepairProcessOut.model_validate(process)
        process_out.materials = materials_by_repair.get(process.id, [])
        repair_processes.append(process_out)
    return repair_processes


async def build_ticket_detail(
    session: AsyncSession,
    ticket_id: int,
    upload_dir: Path,
) -> FaultTicketDetailOut:
    """组装工单完整详情：票 + 证据 + 派工 + 维修/耗材 + 验收 + 返修 + 审计时间线。"""
    ticket = await session.scalar(
        select(FaultTicket).where(FaultTicket.id == ticket_id)
    )
    if ticket is None:
        raise AppError(
            RESOURCE_NOT_FOUND,
            "故障工单不存在",
            {"resource_type": "FAULT_TICKET", "resource_id": ticket_id},
        )

    region_name = await session.scalar(
        select(MaintenanceRegion.name).where(MaintenanceRegion.id == ticket.region_id)
    )
    point = await session.scalar(
        select(LightingPoint).where(LightingPoint.id == ticket.lighting_point_id)
    )
    base = ticket_to_out(
        ticket,
        region_name=region_name,
        point_code=point.point_code if point is not None else None,
        point_name=point.name if point is not None else None,
    )

    evidence_rows = (
        await session.scalars(
            select(FaultEvidence)
            .where(FaultEvidence.ticket_id == ticket.id)
            .order_by(FaultEvidence.id.asc())
        )
    ).all()
    dispatches = await _load_dispatches(
        session, ticket, point=point, region_name=region_name
    )
    repair_processes = await _load_repair_processes(session, ticket.id)
    acceptance_rows = (
        await session.scalars(
            select(AcceptanceRecord)
            .where(AcceptanceRecord.ticket_id == ticket.id)
            .order_by(AcceptanceRecord.id.asc())
        )
    ).all()
    rework_rows = (
        await session.scalars(
            select(ReworkOrder)
            .where(ReworkOrder.ticket_id == ticket.id)
            .order_by(ReworkOrder.round_no.asc(), ReworkOrder.id.asc())
        )
    ).all()
    audit_rows = (
        await session.scalars(
            select(AuditLog)
            .where(AuditLog.ticket_id == ticket.id)
            .order_by(AuditLog.created_at.asc(), AuditLog.id.asc())
        )
    ).all()

    return FaultTicketDetailOut(
        **base.model_dump(),
        evidences=[evidence_to_out(row, upload_dir) for row in evidence_rows],
        dispatches=dispatches,
        repair_processes=repair_processes,
        acceptances=[
            AcceptanceRecordOut.model_validate(row) for row in acceptance_rows
        ],
        rework_orders=[ReworkOrderOut.model_validate(row) for row in rework_rows],
        timeline=[TimelineEntryOut.model_validate(row) for row in audit_rows],
    )
