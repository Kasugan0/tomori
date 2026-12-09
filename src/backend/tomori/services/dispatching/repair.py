"""电气安全校验、维修记录保存与耗材登记。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from typing import Final

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from tomori.models.acceptance_record import AcceptanceRecord
from tomori.models.account import Account
from tomori.models.account_role import AccountRole
from tomori.models.dispatch_record import DispatchRecord
from tomori.models.fault_ticket import FaultTicket
from tomori.models.material_usage import MaterialUsage
from tomori.models.repair_process import RepairProcess
from tomori.models.role import Role
from tomori.models.scope_authorization import ScopeAuthorization
from tomori.schemas.dispatch import (
    CompleteRepairIn,
    MaterialItemIn,
    RepairProcessPatchIn,
)
from tomori.services.exceptions import (
    ELECTRICAL_SAFETY_CHECK_REQUIRED,
    FORBIDDEN_ROLE,
    INVALID_STATE_TRANSITION,
    RESOURCE_NOT_FOUND,
    VALIDATION_ERROR,
    AppError,
)

_SAFETY_CHECKLIST_FIELDS: Final[tuple[str, ...]] = (
    "power_isolated",
    "voltage_verified_zero",
    "insulation_intact",
    "grounding_connected",
    "ppe_worn",
)


def collect_missing_safety_items(
    *,
    electrical_safety_checked: bool,
    checklist: Mapping[str, bool],
    safety_note: str | None,
) -> list[str]:
    """收集电气安全检查全部缺失项（总开关 + 5 项清单 + 非空安全备注）。"""
    missing: list[str] = []
    if not electrical_safety_checked:
        missing.append("electrical_safety_checked")
    for key in _SAFETY_CHECKLIST_FIELDS:
        if not bool(checklist.get(key, False)):
            missing.append(key)
    if not safety_note or not safety_note.strip():
        missing.append("safety_note")
    return missing


def _normalize_optional_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise AppError(
            VALIDATION_ERROR,
            "时间字段必须携带明确时区偏移",
            {"reason": "NAIVE_DATETIME_FORBIDDEN"},
        )
    return dt.astimezone(UTC)


def _validate_repair_time_order(
    started_at: datetime | None, finished_at: datetime | None
) -> None:
    if started_at is not None and finished_at is not None and finished_at < started_at:
        raise AppError(
            VALIDATION_ERROR,
            "repair_finished_at 不得早于 repair_started_at",
            {
                "repair_started_at": started_at.isoformat(),
                "repair_finished_at": finished_at.isoformat(),
            },
        )


def _validate_unique_material_codes(items: list[MaterialItemIn]) -> None:
    seen: set[str] = set()
    for item in items:
        code = item.material_code
        if code in seen:
            raise AppError(
                VALIDATION_ERROR,
                f"耗材编码 {code} 在同一维修过程中重复提交",
                {"field": "materials", "material_code": code},
            )
        seen.add(code)


def add_material_usages(
    session: AsyncSession,
    *,
    repair_process_id: int,
    ticket_id: int,
    items: list[MaterialItemIn],
) -> list[MaterialUsage]:
    """登记耗材用量，由调用方在各自的事务阶段 flush。"""
    usages: list[MaterialUsage] = []
    for item in items:
        usage = MaterialUsage(
            repair_process_id=repair_process_id,
            ticket_id=ticket_id,
            material_code=item.material_code,
            material_name=item.material_name,
            quantity=item.quantity,
            unit=item.unit,
            unit_price=item.unit_price,
        )
        session.add(usage)
        usages.append(usage)
    return usages


async def save_completed_repair(
    session: AsyncSession,
    *,
    dispatch_id: int,
    ticket_id: int,
    actor_id: int,
    payload: CompleteRepairIn,
    now: datetime,
) -> RepairProcess:
    """在工单与派工行锁内保存完工记录，覆盖既有记录时先清除旧耗材。"""
    checklist = {
        key: bool(value) for key, value in payload.safety_checklist.model_dump().items()
    }
    missing = collect_missing_safety_items(
        electrical_safety_checked=payload.electrical_safety_checked,
        checklist=checklist,
        safety_note=payload.safety_note,
    )
    if missing:
        raise AppError(
            ELECTRICAL_SAFETY_CHECK_REQUIRED,
            "未完成现场电气安全检查六件套及安全备注，严禁提交完工",
            {"missing_items": missing},
        )

    _validate_unique_material_codes(payload.materials)
    arrived_at = _normalize_optional_utc(payload.arrived_at)
    assert arrived_at is not None
    started_at = _normalize_optional_utc(payload.repair_started_at)
    finished_at = _normalize_optional_utc(payload.repair_finished_at) or now
    _validate_repair_time_order(started_at, finished_at)

    repair = await session.scalar(
        select(RepairProcess)
        .where(RepairProcess.dispatch_record_id == dispatch_id)
        .with_for_update()
    )
    if repair is None:
        repair = RepairProcess(
            dispatch_record_id=dispatch_id,
            ticket_id=ticket_id,
            technician_account_id=actor_id,
            arrived_at=arrived_at,
            electrical_safety_checked=payload.electrical_safety_checked,
            safety_checklist_json=checklist,
            safety_note=payload.safety_note.strip(),
            root_cause=payload.root_cause,
            repair_summary=payload.repair_summary.strip(),
            repair_started_at=started_at,
            repair_finished_at=finished_at,
        )
        session.add(repair)
    else:
        repair.arrived_at = arrived_at
        repair.electrical_safety_checked = payload.electrical_safety_checked
        repair.safety_checklist_json = checklist
        repair.safety_note = payload.safety_note.strip()
        repair.root_cause = payload.root_cause
        repair.repair_summary = payload.repair_summary.strip()
        repair.repair_started_at = started_at
        repair.repair_finished_at = finished_at
        await session.execute(
            delete(MaterialUsage).where(MaterialUsage.repair_process_id == repair.id)
        )
    await session.flush()
    return repair


async def _list_region_inspector_ids(
    session: AsyncSession,
    region_id: int,
    *,
    at: datetime,
) -> list[int]:
    stmt = (
        select(Account.id)
        .join(AccountRole, AccountRole.account_id == Account.id)
        .join(Role, Role.id == AccountRole.role_id)
        .join(ScopeAuthorization, ScopeAuthorization.account_id == Account.id)
        .where(
            Account.status == "ACTIVE",
            Role.code == "INSPECTOR",
            ScopeAuthorization.region_id == region_id,
            ScopeAuthorization.scope_type == "INSPECT",
            ScopeAuthorization.is_active.is_(True),
            ScopeAuthorization.valid_from <= at,
            (ScopeAuthorization.valid_to.is_(None))
            | (ScopeAuthorization.valid_to > at),
        )
        .distinct()
        .order_by(Account.id.asc())
    )
    return list((await session.scalars(stmt)).all())


async def _lock_repair_context(
    session: AsyncSession, repair_process_id: int
) -> tuple[RepairProcess, FaultTicket]:
    identity = (
        await session.execute(
            select(RepairProcess.ticket_id, RepairProcess.dispatch_record_id).where(
                RepairProcess.id == repair_process_id
            )
        )
    ).one_or_none()
    if identity is None:
        raise AppError(
            RESOURCE_NOT_FOUND, "维修过程记录不存在", {"resource_id": repair_process_id}
        )
    ticket_id, dispatch_id = identity
    ticket = await session.scalar(
        select(FaultTicket)
        .where(FaultTicket.id == ticket_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    dispatch = await session.scalar(
        select(DispatchRecord)
        .where(DispatchRecord.id == dispatch_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    repair = await session.scalar(
        select(RepairProcess)
        .where(RepairProcess.id == repair_process_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if (
        ticket is None
        or dispatch is None
        or repair is None
        or repair.ticket_id != ticket_id
        or repair.dispatch_record_id != dispatch_id
        or dispatch.ticket_id != ticket_id
    ):
        raise AppError(RESOURCE_NOT_FOUND, "维修过程关联记录不存在或已变更")
    return repair, ticket


async def _require_editable_repair(
    session: AsyncSession,
    repair: RepairProcess,
    ticket: FaultTicket,
    actor: Account,
    actor_role_code: str,
) -> None:
    if actor_role_code != "ADMIN" and repair.technician_account_id != actor.id:
        raise AppError(
            FORBIDDEN_ROLE,
            "仅运维管理员或该维修单所属维修人员可修改维修过程记录",
            {
                "repair_process_id": repair.id,
                "technician_account_id": repair.technician_account_id,
                "actor_account_id": actor.id,
                "actor_role_code": actor_role_code,
            },
        )

    accepted = await session.scalar(
        select(AcceptanceRecord.id)
        .where(AcceptanceRecord.repair_process_id == repair.id)
        .limit(1)
    )
    if accepted is not None:
        raise AppError(
            INVALID_STATE_TRANSITION,
            "已有验收记录的维修过程不可修改",
            {"entity": "repair_processes", "resource_id": repair.id},
        )

    active_dispatch_id = await session.scalar(
        select(DispatchRecord.id).where(
            DispatchRecord.ticket_id == ticket.id,
            DispatchRecord.status.in_(("PENDING_ACCEPT", "ACCEPTED")),
        )
    )
    if active_dispatch_id != repair.dispatch_record_id:
        raise AppError(
            INVALID_STATE_TRANSITION,
            "历史派工的维修过程不可修改",
            {"entity": "repair_processes", "resource_id": repair.id},
        )

    if ticket.status != "IN_REPAIR":
        raise AppError(
            INVALID_STATE_TRANSITION,
            f"仅在工单处于 IN_REPAIR 时可修改维修过程，当前状态为 {ticket.status}",
            {
                "entity": "fault_tickets",
                "from_status": ticket.status,
                "allowed_statuses": ["IN_REPAIR"],
            },
        )


def _resolve_patch_safety(
    repair: RepairProcess, payload: RepairProcessPatchIn
) -> tuple[bool, dict[str, bool], str]:
    checked = (
        payload.electrical_safety_checked
        if payload.electrical_safety_checked is not None
        else repair.electrical_safety_checked
    )
    checklist = (
        {
            key: bool(value)
            for key, value in payload.safety_checklist.model_dump().items()
        }
        if payload.safety_checklist is not None
        else {
            key: bool(value)
            for key, value in dict(repair.safety_checklist_json).items()
        }
    )
    note = (
        payload.safety_note if payload.safety_note is not None else repair.safety_note
    )
    if checked:
        missing = collect_missing_safety_items(
            electrical_safety_checked=True,
            checklist=checklist,
            safety_note=note,
        )
        if missing:
            raise AppError(
                ELECTRICAL_SAFETY_CHECK_REQUIRED,
                "启用电气安全检查时必须完成全部 6 项安全检查并填写安全备注",
                {"missing_items": missing},
            )
    elif not note or not note.strip():
        raise AppError(
            VALIDATION_ERROR, "safety_note 不能为空白", {"field": "safety_note"}
        )
    return checked, checklist, note


async def patch_repair_process(
    session: AsyncSession,
    *,
    repair_process_id: int | None = None,
    repair: RepairProcess | None = None,
    ticket: FaultTicket | None = None,
    payload: RepairProcessPatchIn,
    actor: Account,
    actor_role_code: str,
    before_update: Callable[[RepairProcess], Awaitable[None]] | None = None,
) -> RepairProcess:
    """IN_REPAIR 期间更新维修过程并全量覆盖耗材明细。"""
    target_id = repair_process_id
    if target_id is None and repair is not None:
        target_id = repair.id
    if target_id is None:
        raise ValueError("Either repair_process_id or repair must be provided")
    repair, ticket = await _lock_repair_context(session, target_id)
    await _require_editable_repair(session, repair, ticket, actor, actor_role_code)

    checked, checklist, note = _resolve_patch_safety(repair, payload)
    started_at = (
        _normalize_optional_utc(payload.repair_started_at)
        if "repair_started_at" in payload.model_fields_set
        else repair.repair_started_at
    )
    finished_at = (
        _normalize_optional_utc(payload.repair_finished_at)
        if "repair_finished_at" in payload.model_fields_set
        else repair.repair_finished_at
    )
    _validate_repair_time_order(started_at, finished_at)
    if payload.materials is not None:
        _validate_unique_material_codes(payload.materials)

    if before_update is not None:
        await before_update(repair)

    if payload.arrived_at is not None:
        arrived_at = _normalize_optional_utc(payload.arrived_at)
        assert arrived_at is not None
        repair.arrived_at = arrived_at
    if "root_cause" in payload.model_fields_set:
        repair.root_cause = payload.root_cause
    if payload.repair_summary is not None:
        summary = payload.repair_summary.strip()
        if not summary:
            raise AppError(
                VALIDATION_ERROR,
                "repair_summary 不能为空白",
                {"field": "repair_summary"},
            )
        repair.repair_summary = summary

    repair.repair_started_at = started_at
    repair.repair_finished_at = finished_at
    repair.electrical_safety_checked = checked
    repair.safety_checklist_json = checklist
    repair.safety_note = note.strip()

    if payload.materials is not None:
        await session.execute(
            delete(MaterialUsage).where(MaterialUsage.repair_process_id == repair.id)
        )
        await session.flush()
        add_material_usages(
            session,
            repair_process_id=repair.id,
            ticket_id=repair.ticket_id,
            items=payload.materials,
        )

    await session.flush()
    return repair
