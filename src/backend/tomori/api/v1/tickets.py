"""故障工单、证据、派工与工单操作路由。"""

from __future__ import annotations

from collections.abc import Awaitable
from functools import partial
from pathlib import Path
from typing import Any, Final, Never, Protocol

from fastapi import APIRouter, Body, Depends, Header, Query, Request, Response, status
from fastapi.responses import FileResponse, JSONResponse
from pydantic import AwareDatetime, BaseModel, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.datastructures import UploadFile

from tomori.api.access import (
    audit_manage_denied,
    check_evidence_read_access,
    check_ticket_read_access,
)
from tomori.api.deps import (
    CurrentPrincipal,
    RequestContext,
    audit_forbidden_attempt,
    ensure_region_scope,
    get_current_principal,
    get_request_context,
    require_roles,
)
from tomori.api.errors import error_responses
from tomori.api.idempotency import (
    IdempotentOutcome,
    hash_json_payload,
    run_idempotent_request,
)
from tomori.api.operation_fence import (
    MAX_GENERATION,
    OperationIdentity,
    current_epoch,
    generation,
    lock_ticket_fence,
    operation_result,
    parse_decimal,
    parse_uuid,
    require_ticket_read_access,
    rollback_fence,
    run_fenced,
)
from tomori.api.operation_preflight import (
    NO_STORE,
    NO_STORE_RESPONSE,
    OPERATION_ABANDON_OPENAPI,
    OPERATION_ERRORS,
    OPERATION_QUERY_OPENAPI,
    OPERATION_WRITE_OPENAPI,
    AbandonResult,
    OperationFenceOut,
    OperationQuery,
    OperationRequest,
    QueryResult,
    operation_preflight,
)
from tomori.api.v1._ticket_queries import list_visible_tickets
from tomori.api.v1._ticket_uploads import (
    AI_CANDIDATES_OPENAPI,
    AI_CANDIDATES_RESPONSES,
    ANNOTATED_EVIDENCE_RESPONSES,
    ANNOTATED_IMAGE_MIME,
    CREATED_LOCATION_HEADERS,
    EVIDENCE_IMAGE_CACHE_CONTROL,
    EVIDENCE_UPLOAD_OPENAPI,
    MANUAL_TICKET_OPENAPI,
    RAW_EVIDENCE_RESPONSES,
    AiCandidatesUpload,
    parse_ai_candidates,
    parse_evidence_upload,
    parse_manual_ticket,
)
from tomori.db.session import get_session
from tomori.models.account import Account
from tomori.models.audit_log import AuditLog
from tomori.models.dispatch_record import DispatchRecord
from tomori.models.fault_evidence import FaultEvidence
from tomori.models.fault_ticket import FaultTicket
from tomori.models.lighting_point import LightingPoint
from tomori.models.maintenance_region import MaintenanceRegion
from tomori.schemas.common import (
    FaultType,
    PaginatedResponse,
    PriorityCode,
    TicketStatus,
)
from tomori.schemas.dispatch import (
    DispatchCandidatesResponseOut,
    DispatchRecordOut,
    TicketDispatchIn,
)
from tomori.schemas.ticket import (
    AiCandidatesResponseOut,
    FaultEvidenceOut,
    FaultTicketDetailOut,
    FaultTicketOut,
    TicketCancelIn,
    TicketConfirmIn,
    TicketRegradeIn,
    TicketUpdateDraftIn,
)
from tomori.services.authorization import guard_actor_write
from tomori.services.dispatching.candidates import compute_dispatch_candidates
from tomori.services.dispatching.service import dispatch_ticket
from tomori.services.exceptions import (
    EVIDENCE_NOT_ANNOTATED,
    FORBIDDEN_REGION_SCOPE,
    FORBIDDEN_ROLE,
    IMAGE_SIZE_EXCEEDED,
    OPERATION_IDENTITY_INVALID,
    RESOURCE_NOT_FOUND,
    VALIDATION_ERROR,
    AppError,
)
from tomori.services.media_io.storage import (
    MediaPathTraversalError,
    resolve_evidence_paths,
)
from tomori.services.media_io.streams import reject_stream_fields
from tomori.services.media_journal import FileJournal
from tomori.services.state_machine import build_audit_entry
from tomori.services.tickets.detail import (
    build_ai_evidence_out,
    build_ticket_detail,
    dispatch_record_out,
    evidence_to_out,
    ticket_to_out,
)
from tomori.services.tickets.lifecycle import confirm_ticket_flow, regrade_ticket_flow
from tomori.services.tickets.service import (
    analyze_ai_candidates_flow,
    cancel_ticket_flow,
    create_manual_ticket_flow,
    patch_ticket_draft_flow,
    upload_ticket_evidences_flow,
)
from tomori.settings import MAX_FILES_PER_REQUEST, get_settings

router = APIRouter(tags=["tickets"])

_FORM_OVERHEAD_BYTES: Final[int] = 1024 * 1024  # multipart 边界与字段头余量 1 MiB
_CONFIRM_PREFLIGHT = operation_preflight("confirm", ("INSPECTOR",))
_CANCEL_PREFLIGHT = operation_preflight("cancel", ("INSPECTOR", "ADMIN"))
_REGRADE_PREFLIGHT = operation_preflight("regrade", ("ADMIN",))
_DISPATCH_PREFLIGHT = operation_preflight("dispatch", ("ADMIN",))


def _reject_oversized_body(request: Request, *, max_upload_bytes: int) -> None:
    """multipart 解析前先校验 `Content-Length` 声明总量：超限直接 413 不读体。

    服务层的逐文件大小校验发生在 `request.form()` 全量解析与 `item.read()`
    之后；此处先以声明长度拦截超上限请求体，避免超限流量先占内存/临时盘再被拒。
    """
    declared = request.headers.get("content-length")
    if declared is None:
        return
    try:
        size = int(declared)
    except ValueError:
        return
    limit = max_upload_bytes * MAX_FILES_PER_REQUEST + _FORM_OVERHEAD_BYTES
    if size > limit:
        raise AppError(
            IMAGE_SIZE_EXCEEDED,
            "请求体声明大小超过单次上传总量上限",
            {"declared_bytes": size, "max_bytes": limit},
        )


async def _read_capped_file(item: UploadFile, *, max_upload_bytes: int) -> bytes:
    """按 `max+1` 截断读取单文件内容，超限立即 413 而非读满后才校验。"""
    raw = await item.read(max_upload_bytes + 1)
    if len(raw) > max_upload_bytes:
        raise AppError(
            IMAGE_SIZE_EXCEEDED,
            "单个文件大小超过上传上限",
            {"filename": item.filename, "max_bytes": max_upload_bytes},
        )
    return raw


async def _load_ticket(
    session: AsyncSession,
    ticket_id: int,
    *,
    for_update: bool = False,
    populate_existing: bool = False,
) -> FaultTicket:
    stmt = select(FaultTicket).where(FaultTicket.id == ticket_id)
    if for_update:
        stmt = stmt.with_for_update()
    if populate_existing:
        stmt = stmt.execution_options(populate_existing=True)
    ticket = await session.scalar(stmt)
    if ticket is None:
        raise AppError(
            RESOURCE_NOT_FOUND,
            "故障工单不存在",
            {"resource_type": "FAULT_TICKET", "resource_id": ticket_id},
        )
    return ticket


async def _require_ticket_inspect_scope(
    session: AsyncSession,
    ctx: RequestContext,
    principal: CurrentPrincipal,
    ticket: FaultTicket,
) -> None:
    await ensure_region_scope(
        session,
        ctx=ctx,
        principal=principal,
        region_id=ticket.region_id,
        scope_type="INSPECT",
        allow_admin_bypass=True,
        resource_type="FAULT_TICKET",
        resource_id=ticket.id,
        ticket_id=ticket.id,
    )


async def _enrich_ticket_out(
    session: AsyncSession, ticket: FaultTicket
) -> FaultTicketOut:
    # `fault_tickets.updated_at` 是 `onupdate=func.now()` 的服务端表达式，
    # UPDATE 后该属性处于 expired 状态；异步上下文内必须 flush 后显式 refresh
    # （refresh 会丢弃未 flush 的挂起修改），否则同步序列化会触发隐式 IO 或读到旧状态。
    await session.flush()
    await session.refresh(ticket)
    reg_name = await session.scalar(
        select(MaintenanceRegion.name).where(MaintenanceRegion.id == ticket.region_id)
    )
    pt = await session.scalar(
        select(LightingPoint).where(LightingPoint.id == ticket.lighting_point_id)
    )
    return ticket_to_out(
        ticket,
        region_name=reg_name,
        point_code=pt.point_code if pt else None,
        point_name=pt.name if pt else None,
    )


async def _ticket_outcome(
    session: AsyncSession,
    ticket: FaultTicket,
    audits: list[AuditLog],
    payload: BaseModel,
    *,
    status_code: int,
) -> IdempotentOutcome:
    out = await _enrich_ticket_out(session, ticket)
    primary_audit = audits[0]
    return IdempotentOutcome(
        status_code=status_code,
        body=out.model_dump(mode="json"),
        action=primary_audit.action,
        resource_type=primary_audit.resource_type,
        resource_id=ticket.id,
        ticket_id=ticket.id,
        business_snapshot_json=primary_audit.business_snapshot_json,
        sanitized_request_payload=payload.model_dump(mode="json"),
        location=f"/api/v1/tickets/{ticket.id}" if status_code == 201 else None,
        extra_audits=audits[1:],
    )


async def _deny_report_scope(
    ctx: RequestContext, principal: CurrentPrincipal, target_region_id: int
) -> Never:
    await audit_forbidden_attempt(
        ctx,
        account=principal.account,
        role_code=principal.role_code,
        error_code=FORBIDDEN_REGION_SCOPE,
        resource_type="FAULT_TICKET",
        reason=f"missing INSPECT scope for region_id={target_region_id}",
    )
    raise AppError(
        FORBIDDEN_REGION_SCOPE,
        "您没有该运维区域的对应业务范围授权",
        {"region_id": target_region_id, "required_scope": "INSPECT"},
    )


async def _ai_candidates_outcome(
    tx: AsyncSession,
    ticket: FaultTicket | None,
    evidences: list[FaultEvidence],
    audits: list[AuditLog],
    data: AiCandidatesUpload,
    upload_dir: Path,
) -> IdempotentOutcome:
    ticket_out = await _enrich_ticket_out(tx, ticket) if ticket is not None else None
    evs_out = [build_ai_evidence_out(ev, upload_dir) for ev in evidences]
    resp_model = AiCandidatesResponseOut(ticket=ticket_out, evidences=evs_out)
    primary_audit = audits[0]
    status_code = 201 if ticket is not None else 200
    return IdempotentOutcome(
        status_code=status_code,
        body=resp_model.model_dump(mode="json"),
        action=primary_audit.action,
        resource_type=primary_audit.resource_type,
        resource_id=primary_audit.resource_id,
        ticket_id=primary_audit.ticket_id,
        business_snapshot_json=primary_audit.business_snapshot_json,
        sanitized_request_payload={
            "lighting_point_id": data.lighting_point_id,
            "facility_asset_id": data.facility_asset_id,
            "region_id": data.region_id,
            "scene_lighting_hint": data.scene_hint,
            "file_count": len(data.raw_files),
        },
        location=f"/api/v1/tickets/{ticket.id}" if ticket is not None else None,
        extra_audits=audits[1:],
    )


# 1. POST /tickets/ai-candidates (幂等 #1)
@router.post(
    "/tickets/ai-candidates",
    openapi_extra=AI_CANDIDATES_OPENAPI,
    responses={
        **AI_CANDIDATES_RESPONSES,
        **error_responses(400, 404, 409, 413, 415, 422, 503),
    },
    response_model=AiCandidatesResponseOut,
    summary=(
        "巡查图片上传与 AI 故障候选生成"
        r"（12 步顺序，含 D1–D3 降级与 D-30 参照回传）"
    ),
)
async def create_ai_candidates(
    request: Request,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: CurrentPrincipal = Depends(require_roles("INSPECTOR", "ADMIN")),  # noqa: B008
    session: AsyncSession = Depends(get_session),  # noqa: B008
    ctx: RequestContext = Depends(get_request_context),  # noqa: B008
) -> JSONResponse:
    settings = get_settings()
    data = await parse_ai_candidates(
        request,
        max_upload_bytes=settings.max_upload_size_bytes,
        max_files=MAX_FILES_PER_REQUEST,
        reject_oversized_body=_reject_oversized_body,
        reject_stream_fields=reject_stream_fields,
        read_capped_file=_read_capped_file,
    )

    journal = FileJournal()

    async def _ensure_inspect(target_region_id: int) -> None:
        await ensure_region_scope(
            session,
            ctx=ctx,
            principal=principal,
            region_id=target_region_id,
            scope_type="INSPECT",
            allow_admin_bypass=True,
            resource_type="FAULT_TICKET",
        )

    async def _handler(tx: AsyncSession) -> IdempotentOutcome:
        async def _guard_actor() -> None:
            await guard_actor_write(tx, principal)

        ticket, evidences, audits = await analyze_ai_candidates_flow(
            tx,
            raw_files=data.raw_files,
            validated_files=data.validated_files,
            lighting_point_id=data.lighting_point_id,
            facility_asset_id=data.facility_asset_id,
            region_id=data.region_id,
            scene_lighting_hint=data.scene_hint,
            actor=principal.account,
            actor_role_code=principal.role_code,
            has_inspect_scope_fn=_ensure_inspect,
            deny_inspect_scope_fn=partial(_deny_report_scope, ctx, principal),
            guard_actor_write_fn=_guard_actor,
            upload_dir=settings.upload_dir,
            max_upload_bytes=settings.max_upload_size_bytes,
            journal=journal,
        )
        return await _ai_candidates_outcome(
            tx, ticket, evidences, audits, data, settings.upload_dir
        )

    return await run_idempotent_request(
        session,
        principal,
        ctx,
        idempotency_key=idempotency_key,
        payload_hash=data.payload_hash,
        handler=_handler,
        media_journal=journal,
    )


async def _check_manual_report_scope(
    session: AsyncSession,
    ctx: RequestContext,
    principal: CurrentPrincipal,
    lighting_point_id: int,
) -> None:
    pt_region_id = await session.scalar(
        select(LightingPoint.region_id)
        .where(LightingPoint.id == lighting_point_id)
        .with_for_update()
    )
    if pt_region_id is None:
        raise AppError(
            RESOURCE_NOT_FOUND,
            "照明点位不存在",
            {"resource_type": "LIGHTING_POINT", "resource_id": lighting_point_id},
        )
    await ensure_region_scope(
        session,
        ctx=ctx,
        principal=principal,
        region_id=pt_region_id,
        scope_type="INSPECT",
        allow_admin_bypass=True,
        resource_type="FAULT_TICKET",
    )


# 2. POST /tickets (幂等 #2，支持 JSON 与 multipart/form-data)
@router.post(
    "/tickets",
    openapi_extra=MANUAL_TICKET_OPENAPI,
    responses={
        201: {"headers": CREATED_LOCATION_HEADERS},
        **error_responses(400, 404, 409, 413, 415, 422),
    },
    response_model=FaultTicketOut,
    status_code=status.HTTP_201_CREATED,
    summary="人工报障（D1 永不依赖视觉，支持 JSON 或 multipart 0..10 张照片）",
)
async def create_manual_ticket(
    request: Request,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: CurrentPrincipal = Depends(require_roles("INSPECTOR", "ADMIN")),  # noqa: B008
    session: AsyncSession = Depends(get_session),  # noqa: B008
    ctx: RequestContext = Depends(get_request_context),  # noqa: B008
) -> JSONResponse:
    settings = get_settings()
    data = await parse_manual_ticket(
        request,
        max_upload_bytes=settings.max_upload_size_bytes,
        max_files=MAX_FILES_PER_REQUEST,
        reject_oversized_body=_reject_oversized_body,
        reject_stream_fields=reject_stream_fields,
        read_capped_file=_read_capped_file,
    )
    payload = data.payload

    journal = FileJournal()

    async def _handler(tx: AsyncSession) -> IdempotentOutcome:
        await guard_actor_write(tx, principal)
        await _check_manual_report_scope(tx, ctx, principal, payload.lighting_point_id)
        ticket, audits = await create_manual_ticket_flow(
            tx,
            lighting_point_id=payload.lighting_point_id,
            facility_asset_id=payload.facility_asset_id,
            fault_type=payload.fault_type,
            title=payload.title,
            description=payload.description,
            safety_flag=payload.safety_flag,
            manual_note=payload.manual_note,
            evidence_ids=payload.evidence_ids,
            candidate_decisions=payload.candidate_decisions,
            raw_files=data.raw_files,
            actor=principal.account,
            actor_role_code=principal.role_code,
            upload_dir=settings.upload_dir,
            max_upload_bytes=settings.max_upload_size_bytes,
            journal=journal,
        )
        return await _ticket_outcome(tx, ticket, audits, payload, status_code=201)

    return await run_idempotent_request(
        session,
        principal,
        ctx,
        idempotency_key=idempotency_key,
        payload_hash=data.payload_hash,
        handler=_handler,
        media_journal=journal,
    )


# 3. GET /tickets
@router.get(
    "/tickets",
    response_model=PaginatedResponse[FaultTicketOut],
    summary="故障单列表（按角色与区域权限自动隔离）",
)
async def list_tickets(
    ticket_status: TicketStatus | None = Query(default=None, alias="status"),
    priority: PriorityCode | None = Query(default=None),
    fault_type: FaultType | None = Query(default=None),
    region_id: int | None = Query(default=None, gt=0),
    lighting_point_id: int | None = Query(default=None, gt=0),
    reporter_account_id: int | None = Query(default=None, gt=0),
    technician_account_id: int | None = Query(default=None, gt=0),
    is_sla_overdue: bool | None = Query(default=None),
    keyword: str | None = Query(default=None),
    created_from: AwareDatetime | None = Query(default=None),
    created_to: AwareDatetime | None = Query(default=None),
    sort: str = Query(default="created_at"),
    order: str = Query(default="desc"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    dispatch_snapshot: bool = Query(default=False),
    principal: CurrentPrincipal = Depends(get_current_principal),  # noqa: B008
    session: AsyncSession = Depends(get_session),  # noqa: B008
) -> PaginatedResponse[FaultTicketOut]:
    return await list_visible_tickets(
        session,
        principal,
        ticket_status=ticket_status,
        priority=priority,
        fault_type=fault_type,
        region_id=region_id,
        lighting_point_id=lighting_point_id,
        reporter_account_id=reporter_account_id,
        technician_account_id=technician_account_id,
        is_sla_overdue=is_sla_overdue,
        keyword=keyword,
        created_from=created_from,
        created_to=created_to,
        sort=sort,
        order=order,
        page=page,
        page_size=page_size,
        dispatch_snapshot=dispatch_snapshot,
    )


# 4. GET /tickets/{id}
@router.get(
    "/tickets/{ticket_id}", response_model=FaultTicketDetailOut, summary="工单详情"
)
async def get_ticket_detail(
    ticket_id: int,
    principal: CurrentPrincipal = Depends(get_current_principal),  # noqa: B008
    session: AsyncSession = Depends(get_session),  # noqa: B008
    ctx: RequestContext = Depends(get_request_context),  # noqa: B008
) -> FaultTicketDetailOut:
    ticket = await _load_ticket(session, ticket_id)
    await check_ticket_read_access(session, ctx=ctx, principal=principal, ticket=ticket)
    settings = get_settings()
    return await build_ticket_detail(
        session, ticket_id=ticket.id, upload_dir=settings.upload_dir
    )


def _add_draft_audit(
    session: AsyncSession,
    ctx: RequestContext,
    principal: CurrentPrincipal,
    ticket: FaultTicket,
    payload: TicketUpdateDraftIn,
    previous_fault_type: str,
) -> None:
    session.add(
        build_audit_entry(
            action="TICKET_DRAFT_UPDATED",
            resource_type="FAULT_TICKET",
            resource_id=ticket.id,
            ticket_id=ticket.id,
            actor_account_id=principal.account.id,
            actor_username=principal.account.username,
            actor_role_code=principal.role_code,
            request_id=ctx.request_id,
            method=ctx.method,
            path=ctx.path,
            client_ip=ctx.client_ip,
            user_agent=ctx.user_agent,
            snapshot={
                "previous_fault_type": previous_fault_type,
                "fault_type": ticket.fault_type,
                "changes": payload.model_dump(mode="json", exclude_unset=True),
            },
        )
    )


# 5. PATCH /tickets/{id}
@router.patch(
    "/tickets/{ticket_id}",
    response_model=FaultTicketOut,
    summary="编辑 AI 待确认草稿（仅 AI_CANDIDATE_PENDING）",
)
async def patch_ticket_draft(
    ticket_id: int,
    payload: TicketUpdateDraftIn,
    principal: CurrentPrincipal = Depends(require_roles("INSPECTOR", "ADMIN")),  # noqa: B008
    session: AsyncSession = Depends(get_session),  # noqa: B008
    ctx: RequestContext = Depends(get_request_context),  # noqa: B008
) -> FaultTicketOut:
    await guard_actor_write(session, principal)
    ticket = await _load_ticket(session, ticket_id, for_update=True)
    await _require_ticket_inspect_scope(session, ctx, principal, ticket)
    previous_fault_type = ticket.fault_type
    await patch_ticket_draft_flow(session, ticket=ticket, payload=payload)
    if payload.model_fields_set:
        _add_draft_audit(session, ctx, principal, ticket, payload, previous_fault_type)
    await session.commit()
    return await _enrich_ticket_out(session, ticket)


class _TicketTransition[Payload: BaseModel](Protocol):
    def __call__(
        self,
        session: AsyncSession,
        *,
        ticket: FaultTicket,
        payload: Payload,
        actor: Account,
        actor_role_code: str,
    ) -> Awaitable[tuple[FaultTicket, list[AuditLog]]]: ...


async def _run_ticket_transition[Payload: BaseModel](
    session: AsyncSession,
    ticket_id: int,
    payload: Payload,
    operation: OperationRequest,
    ctx: RequestContext,
    transition: _TicketTransition[Payload],
    *,
    inspect_scope: bool,
) -> JSONResponse:
    principal = operation.principal

    async def handler(tx: AsyncSession) -> IdempotentOutcome:
        ticket = await _load_ticket(tx, ticket_id, for_update=True)
        if inspect_scope:
            await _require_ticket_inspect_scope(tx, ctx, principal, ticket)
        updated, audits = await transition(
            tx,
            ticket=ticket,
            payload=payload,
            actor=principal.account,
            actor_role_code=principal.role_code,
        )
        return await _ticket_outcome(tx, updated, audits, payload, status_code=200)

    return await run_fenced(
        session,
        operation.identity,
        principal,
        ctx,
        payload_hash=hash_json_payload(payload.model_dump(mode="json")),
        allowed_roles=operation.allowed_roles,
        handler=handler,
    )


# 6. POST /tickets/{id}/confirm (幂等 #3)
@router.post(
    "/tickets/{ticket_id}/confirm",
    openapi_extra=OPERATION_WRITE_OPENAPI,
    responses=OPERATION_ERRORS,
    response_model=FaultTicketOut,
    summary="巡查员人工确认 AI 候选并自动分级/写入 48h 时限",
)
async def confirm_ticket(
    ticket_id: int,
    payload: TicketConfirmIn,
    operation: OperationRequest = Depends(_CONFIRM_PREFLIGHT),
    session: AsyncSession = Depends(get_session),  # noqa: B008
    ctx: RequestContext = Depends(get_request_context),  # noqa: B008
) -> JSONResponse:
    return await _run_ticket_transition(
        session,
        ticket_id,
        payload,
        operation,
        ctx,
        confirm_ticket_flow,
        inspect_scope=True,
    )


# 7. POST /tickets/{id}/cancel (幂等 #4)
@router.post(
    "/tickets/{ticket_id}/cancel",
    openapi_extra=OPERATION_WRITE_OPENAPI,
    responses=OPERATION_ERRORS,
    response_model=FaultTicketOut,
    summary="撤销误报/待派工工单（仅 AI_CANDIDATE_PENDING / PENDING_DISPATCH）",
)
async def cancel_ticket(
    ticket_id: int,
    payload: TicketCancelIn,
    operation: OperationRequest = Depends(_CANCEL_PREFLIGHT),
    session: AsyncSession = Depends(get_session),  # noqa: B008
    ctx: RequestContext = Depends(get_request_context),  # noqa: B008
) -> JSONResponse:
    return await _run_ticket_transition(
        session,
        ticket_id,
        payload,
        operation,
        ctx,
        cancel_ticket_flow,
        inspect_scope=True,
    )


# 8. POST /tickets/{id}/regrade (幂等 #5)
@router.post(
    "/tickets/{ticket_id}/regrade",
    openapi_extra=OPERATION_WRITE_OPENAPI,
    responses=OPERATION_ERRORS,
    response_model=FaultTicketOut,
    summary="管理员手工调级（不重置/顺延法定 48h 时限）",
)
async def regrade_ticket(
    ticket_id: int,
    payload: TicketRegradeIn,
    operation: OperationRequest = Depends(_REGRADE_PREFLIGHT),
    session: AsyncSession = Depends(get_session),  # noqa: B008
    ctx: RequestContext = Depends(get_request_context),  # noqa: B008
) -> JSONResponse:
    return await _run_ticket_transition(
        session,
        ticket_id,
        payload,
        operation,
        ctx,
        regrade_ticket_flow,
        inspect_scope=False,
    )


# 9. GET /tickets/{id}/evidences
@router.get(
    "/tickets/{ticket_id}/evidences",
    response_model=list[FaultEvidenceOut],
    summary="查询工单关联全部证据列表",
)
async def list_ticket_evidences(
    ticket_id: int,
    principal: CurrentPrincipal = Depends(get_current_principal),  # noqa: B008
    session: AsyncSession = Depends(get_session),  # noqa: B008
    ctx: RequestContext = Depends(get_request_context),  # noqa: B008
) -> list[FaultEvidenceOut]:
    ticket = await _load_ticket(session, ticket_id)
    await check_ticket_read_access(session, ctx=ctx, principal=principal, ticket=ticket)
    settings = get_settings()
    evs = (
        await session.scalars(
            select(FaultEvidence)
            .where(FaultEvidence.ticket_id == ticket.id)
            .order_by(FaultEvidence.id.asc())
        )
    ).all()
    return [evidence_to_out(ev, settings.upload_dir) for ev in evs]


# 10. POST /tickets/{id}/evidences
async def _check_evidence_write_access(
    session: AsyncSession,
    *,
    ctx: RequestContext,
    principal: CurrentPrincipal,
    ticket: FaultTicket,
    evidence_type: str,
) -> None:
    if principal.role_code == "ADMIN":
        return
    if principal.role_code == "INSPECTOR":
        allowed = (
            evidence_type in {"INSPECTION_PHOTO", "ANNOTATED_PHOTO"}
            and ticket.status in {"AI_CANDIDATE_PENDING", "PENDING_DISPATCH"}
        ) or (
            evidence_type == "ACCEPTANCE_PHOTO"
            and ticket.status == "PENDING_ACCEPTANCE"
        )
        if allowed:
            await ensure_region_scope(
                session,
                ctx=ctx,
                principal=principal,
                region_id=ticket.region_id,
                scope_type="INSPECT",
                resource_type="FAULT_TICKET",
                resource_id=ticket.id,
                ticket_id=ticket.id,
            )
            return
    if (
        principal.role_code == "TECHNICIAN"
        and evidence_type == "REPAIR_PHOTO"
        and ticket.status == "IN_REPAIR"
    ):
        assigned = await session.scalar(
            select(DispatchRecord.id).where(
                DispatchRecord.ticket_id == ticket.id,
                DispatchRecord.technician_account_id == principal.account.id,
                DispatchRecord.status == "ACCEPTED",
            )
        )
        if assigned is not None:
            return
    raise AppError(
        FORBIDDEN_ROLE,
        "当前角色或工单阶段不允许上传此类证据",
        {"evidence_type": evidence_type, "status": ticket.status},
    )


@router.post(
    "/tickets/{ticket_id}/evidences",
    response_model=list[FaultEvidenceOut],
    openapi_extra=EVIDENCE_UPLOAD_OPENAPI,
    responses=error_responses(404, 413, 415, 422),
    status_code=status.HTTP_201_CREATED,
    summary="为工单补传静态照片证据（巡查/维修/验收）",
)
async def upload_ticket_evidences(
    ticket_id: int,
    request: Request,
    principal: CurrentPrincipal = Depends(get_current_principal),  # noqa: B008
    session: AsyncSession = Depends(get_session),  # noqa: B008
    ctx: RequestContext = Depends(get_request_context),  # noqa: B008
) -> JSONResponse:
    settings = get_settings()
    data = await parse_evidence_upload(
        request,
        max_upload_bytes=settings.max_upload_size_bytes,
        max_files=MAX_FILES_PER_REQUEST,
        reject_oversized_body=_reject_oversized_body,
        reject_stream_fields=reject_stream_fields,
        read_capped_file=_read_capped_file,
    )

    await guard_actor_write(session, principal)
    ticket = await _load_ticket(
        session, ticket_id, for_update=True, populate_existing=True
    )
    await _check_evidence_write_access(
        session,
        ctx=ctx,
        principal=principal,
        ticket=ticket,
        evidence_type=data.evidence_type,
    )
    journal = FileJournal()
    try:
        evs = await upload_ticket_evidences_flow(
            session,
            ticket=ticket,
            raw_files=data.raw_files,
            evidence_type=data.evidence_type,
            actor=principal.account,
            upload_dir=settings.upload_dir,
            max_upload_bytes=settings.max_upload_size_bytes,
            journal=journal,
        )
        response = JSONResponse(
            status_code=status.HTTP_201_CREATED,
            content=[
                evidence_to_out(ev, settings.upload_dir).model_dump(mode="json")
                for ev in evs
            ],
        )
        await journal.commit(session)
        return response
    except BaseException as exc:
        try:
            await journal.rollback_and_cleanup(session)
        except BaseException as cleanup_error:
            exc.add_note(f"媒体事务清理失败: {cleanup_error!r}")
        raise


async def _serve_evidence_file(
    *,
    evidence_id: int,
    annotated: bool,
    principal: CurrentPrincipal,
    session: AsyncSession,
    ctx: RequestContext,
) -> FileResponse:
    ev = await session.scalar(
        select(FaultEvidence).where(FaultEvidence.id == evidence_id)
    )
    if ev is None:
        raise AppError(
            RESOURCE_NOT_FOUND,
            "证据图片不存在",
            {"resource_type": "FAULT_EVIDENCE", "resource_id": evidence_id},
        )
    await check_evidence_read_access(session, ctx=ctx, principal=principal, evidence=ev)

    settings = get_settings()
    try:
        raw_path, ann_path = resolve_evidence_paths(
            ev.storage_path, ev.analysis_id, settings.upload_dir
        )
    except MediaPathTraversalError as exc:
        raise AppError(VALIDATION_ERROR, "证据文件路径非法") from exc

    if annotated:
        if ann_path is None or not ann_path.is_file():
            raise AppError(
                EVIDENCE_NOT_ANNOTATED,
                "该证据尚未生成 AI 标注图",
                {"evidence_id": evidence_id},
            )
        return FileResponse(
            path=ann_path,
            media_type=ANNOTATED_IMAGE_MIME,
            headers={"Cache-Control": EVIDENCE_IMAGE_CACHE_CONTROL},
        )

    if not raw_path.is_file():
        raise AppError(
            RESOURCE_NOT_FOUND,
            "原始证据文件缺失",
            {"resource_type": "FAULT_EVIDENCE", "resource_id": evidence_id},
        )
    return FileResponse(
        path=raw_path,
        media_type=ev.media_mime,
        headers={"Cache-Control": EVIDENCE_IMAGE_CACHE_CONTROL},
    )


# 11. GET /evidence/{id}/raw
@router.get(
    "/evidence/{evidence_id}/raw",
    response_class=FileResponse,
    responses=RAW_EVIDENCE_RESPONSES,
    summary="鉴权读取原始静态照片二进制流（供 <AuthImage> 消费）",
)
async def get_evidence_raw_file(
    evidence_id: int,
    principal: CurrentPrincipal = Depends(get_current_principal),  # noqa: B008
    session: AsyncSession = Depends(get_session),  # noqa: B008
    ctx: RequestContext = Depends(get_request_context),  # noqa: B008
) -> FileResponse:
    return await _serve_evidence_file(
        evidence_id=evidence_id,
        annotated=False,
        principal=principal,
        session=session,
        ctx=ctx,
    )


# 12. GET /evidence/{id}/annotated
@router.get(
    "/evidence/{evidence_id}/annotated",
    response_class=FileResponse,
    responses=ANNOTATED_EVIDENCE_RESPONSES,
    summary="鉴权读取 AI 标注图二进制流（未标注返 404 EVIDENCE_NOT_ANNOTATED）",
)
async def get_evidence_annotated_file(
    evidence_id: int,
    principal: CurrentPrincipal = Depends(get_current_principal),  # noqa: B008
    session: AsyncSession = Depends(get_session),  # noqa: B008
    ctx: RequestContext = Depends(get_request_context),  # noqa: B008
) -> FileResponse:
    return await _serve_evidence_file(
        evidence_id=evidence_id,
        annotated=True,
        principal=principal,
        session=session,
        ctx=ctx,
    )


# 13. GET /tickets/{id}/dispatch-candidates
@router.get(
    "/tickets/{ticket_id}/dispatch-candidates",
    response_model=DispatchCandidatesResponseOut,
    summary="获取工单区域合格维修员推荐列表与排除名单（仅 ADMIN）",
)
async def get_dispatch_candidates(
    ticket_id: int,
    principal: CurrentPrincipal = Depends(require_roles("ADMIN")),  # noqa: B008
    session: AsyncSession = Depends(get_session),  # noqa: B008
    ctx: RequestContext = Depends(get_request_context),  # noqa: B008
) -> DispatchCandidatesResponseOut:
    ticket = await _load_ticket(session, ticket_id)
    await ensure_region_scope(
        session,
        ctx=ctx,
        principal=principal,
        region_id=ticket.region_id,
        scope_type="MANAGE",
        resource_type="FAULT_TICKET",
        resource_id=ticket.id,
        ticket_id=ticket.id,
    )
    return await compute_dispatch_candidates(session, ticket)


# 14. POST /tickets/{id}/dispatch (幂等 #6)
@router.post(
    "/tickets/{ticket_id}/dispatch",
    openapi_extra=OPERATION_WRITE_OPENAPI,
    responses={201: {"headers": CREATED_LOCATION_HEADERS}, **OPERATION_ERRORS},
    response_model=DispatchRecordOut,
    status_code=status.HTTP_201_CREATED,
    summary="管理员区域派工（仅 ADMIN）",
)
async def create_dispatch(
    ticket_id: int,
    payload: TicketDispatchIn,
    operation: OperationRequest = Depends(_DISPATCH_PREFLIGHT),
    session: AsyncSession = Depends(get_session),  # noqa: B008
    ctx: RequestContext = Depends(get_request_context),  # noqa: B008
) -> JSONResponse:
    principal = operation.principal

    async def _handler(tx: AsyncSession) -> IdempotentOutcome:
        dispatch, updated_ticket, audits = await dispatch_ticket(
            tx,
            ticket_id=ticket_id,
            payload=payload,
            actor=principal.account,
            actor_role_code=principal.role_code,
            on_manage_denied=partial(audit_manage_denied, ctx, principal),
        )
        d_out = dispatch_record_out(dispatch, ticket=updated_ticket)
        primary_audit = audits[0]
        return IdempotentOutcome(
            status_code=201,
            body=d_out.model_dump(mode="json"),
            action=primary_audit.action,
            resource_type="DISPATCH",
            resource_id=dispatch.id,
            ticket_id=updated_ticket.id,
            business_snapshot_json=primary_audit.business_snapshot_json,
            sanitized_request_payload=payload.model_dump(mode="json"),
            location=f"/api/v1/dispatches/{dispatch.id}",
            extra_audits=audits[1:],
        )

    return await run_fenced(
        session,
        operation.identity,
        principal,
        ctx,
        payload_hash=hash_json_payload(payload.model_dump(mode="json")),
        allowed_roles=operation.allowed_roles,
        handler=_handler,
    )


def _operation_identity(
    ticket_id: int, operation_id: str, data: OperationQuery, principal: CurrentPrincipal
) -> OperationIdentity:
    if data.version != 1:
        raise AppError(OPERATION_IDENTITY_INVALID, "操作版本无效")
    return OperationIdentity(
        epoch=parse_uuid(data.epoch),
        owner_account_id=principal.account.id,
        ticket_id=ticket_id,
        kind=data.kind,
        operation_id=parse_uuid(operation_id),
        base_generation=parse_decimal(data.base_generation, maximum=MAX_GENERATION - 1),
    )


@router.get(
    "/tickets/{ticket_id}/operation-fence",
    response_model=OperationFenceOut,
    responses={**NO_STORE_RESPONSE, **error_responses(400, 404, 409)},
)
async def get_ticket_operation_fence(
    ticket_id: str,
    response: Response,
    principal: CurrentPrincipal = Depends(get_current_principal),  # noqa: B008
    session: AsyncSession = Depends(get_session),  # noqa: B008
    ctx: RequestContext = Depends(get_request_context),  # noqa: B008
) -> dict[str, object]:
    canonical_ticket_id = parse_decimal(ticket_id, maximum=MAX_GENERATION, minimum=1)
    try:
        epoch = await current_epoch(session)
        await lock_ticket_fence(session, epoch, principal, canonical_ticket_id)
        await require_ticket_read_access(session, canonical_ticket_id, principal, ctx)
        current = await generation(
            session, epoch, principal.account.id, canonical_ticket_id
        )
        await session.commit()
        response.headers["Cache-Control"] = NO_STORE
        return {"version": 1, "epoch": str(epoch), "generation": str(current)}
    except BaseException as original:
        await rollback_fence(session, original)
        raise


@router.get(
    "/tickets/{ticket_id}/operations/{operation_id}",
    response_model=QueryResult,
    responses={**NO_STORE_RESPONSE, **error_responses(400, 404, 409)},
    openapi_extra=OPERATION_QUERY_OPENAPI,
)
async def query_ticket_operation(
    ticket_id: str,
    operation_id: str,
    request: Request,
    response: Response,
    principal: CurrentPrincipal = Depends(get_current_principal),  # noqa: B008
    session: AsyncSession = Depends(get_session),  # noqa: B008
    ctx: RequestContext = Depends(get_request_context),  # noqa: B008
) -> dict[str, Any]:
    params = request.query_params
    if (
        set(params) != set(OperationQuery.model_fields)
        or len(params.multi_items()) != 4
    ):
        raise AppError(OPERATION_IDENTITY_INVALID, "操作查询参数无效")
    if params["version"] != "1":
        raise AppError(OPERATION_IDENTITY_INVALID, "操作版本无效")
    data = OperationQuery(
        version=1,
        epoch=params["epoch"],
        kind=params["kind"],
        base_generation=params["base_generation"],
    )
    canonical_ticket_id = parse_decimal(ticket_id, maximum=MAX_GENERATION, minimum=1)
    identity = _operation_identity(canonical_ticket_id, operation_id, data, principal)
    result = await operation_result(session, identity, principal, ctx, abandon=False)
    response.headers["Cache-Control"] = NO_STORE
    return result


@router.post(
    "/tickets/{ticket_id}/operations/{operation_id}/abandon",
    response_model=AbandonResult,
    openapi_extra=OPERATION_ABANDON_OPENAPI,
    responses=error_responses(400, 404, 409),
)
async def abandon_ticket_operation(
    ticket_id: str,
    operation_id: str,
    payload: Any = Body(default=None),
    principal: CurrentPrincipal = Depends(get_current_principal),  # noqa: B008
    session: AsyncSession = Depends(get_session),  # noqa: B008
    ctx: RequestContext = Depends(get_request_context),  # noqa: B008
) -> dict[str, Any]:
    canonical_ticket_id = parse_decimal(ticket_id, maximum=MAX_GENERATION, minimum=1)
    try:
        data = OperationQuery.model_validate(payload)
    except ValidationError as exc:
        raise AppError(OPERATION_IDENTITY_INVALID, "操作弃用参数无效") from exc
    identity = _operation_identity(canonical_ticket_id, operation_id, data, principal)
    return await operation_result(session, identity, principal, ctx, abandon=True)
