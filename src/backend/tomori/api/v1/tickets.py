"""故障单、AI 候选识别、静态证据读取与派工触发路由（14 个端点，docs/API.md §2.3）。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from typing import Any, Final, Never

from fastapi import APIRouter, Body, Depends, Header, Query, Request, Response, status
from fastapi.responses import FileResponse, JSONResponse
from pydantic import AwareDatetime, BaseModel, ConfigDict, ValidationError
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.datastructures import UploadFile

from tomori.api.access import check_evidence_read_access
from tomori.api.access import check_ticket_read_access as _check_ticket_read_access
from tomori.api.deps import (
    CurrentPrincipal,
    RequestContext,
    audit_forbidden_attempt,
    ensure_region_scope,
    get_current_principal,
    get_request_context,
    require_roles,
)
from tomori.api.idempotency import (
    IdempotentOutcome,
    _await_rollback,
    hash_json_payload,
    hash_multipart_payload,
    run_idempotent,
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
    run_fenced,
)
from tomori.api.operation_preflight import OperationRequest, operation_preflight
from tomori.db.session import get_session
from tomori.models.dispatch_record import DispatchRecord
from tomori.models.fault_evidence import FaultEvidence
from tomori.models.fault_ticket import FaultTicket
from tomori.models.lighting_point import LightingPoint
from tomori.models.maintenance_region import MaintenanceRegion
from tomori.schemas.common import FaultType, PaginatedResponse, PriorityCode, TicketStatus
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
    TicketCreateJsonIn,
    TicketRegradeIn,
    TicketUpdateDraftIn,
)
from tomori.services.auth import get_authorized_region_ids
from tomori.services.authorization import guard_actor_write
from tomori.services.dispatch import compute_dispatch_candidates, dispatch_ticket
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
from tomori.services.media import (
    MediaPathTraversalError,
    reject_stream_fields,
    resolve_evidence_paths,
    validate_and_normalize_image,
    validate_upload_count,
)
from tomori.services.media_journal import FileJournal
from tomori.services.state_machine import build_audit_entry
from tomori.services.ticket_service import (
    analyze_ai_candidates_flow,
    build_ai_evidence_out,
    build_ticket_detail,
    cancel_ticket_flow,
    confirm_ticket_flow,
    create_manual_ticket_flow,
    evidence_to_out,
    patch_ticket_draft_flow,
    regrade_ticket_flow,
    ticket_to_out,
    upload_ticket_evidences_flow,
)
from tomori.settings import MAX_FILES_PER_REQUEST, get_settings

router = APIRouter(tags=["tickets"])

_FORM_OVERHEAD_BYTES: Final[int] = 1024 * 1024  # multipart 边界与字段头余量 1 MiB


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


async def _parse_optional_int(raw: Any, field_name: str) -> int | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, int):
        return raw
    try:
        return int(str(raw).strip())
    except ValueError as exc:
        raise AppError(
            VALIDATION_ERROR, f"字段 {field_name} 必须为整数", {"field": field_name}
        ) from exc


async def _enrich_ticket_out(session: AsyncSession, ticket: FaultTicket) -> FaultTicketOut:
    # `fault_tickets.updated_at` 是 `onupdate=func.now()` 的服务端表达式，UPDATE 后该属性
    # 处于 expired 状态；异步上下文内必须 flush 后显式 refresh（refresh 会丢弃未 flush 的
    # 挂起修改），否则同步序列化会触发隐式 IO 或读到旧状态。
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


# 1. POST /tickets/ai-candidates (幂等 #1)
@router.post(
    "/tickets/ai-candidates",
    response_model=AiCandidatesResponseOut,
    summary="巡查图片上传与 AI 故障候选生成（12 步顺序，含 D1–D3 降级与 D-30 参照回传）",
)
async def create_ai_candidates(
    request: Request,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: CurrentPrincipal = Depends(require_roles("INSPECTOR", "ADMIN")),  # noqa: B008
    session: AsyncSession = Depends(get_session),  # noqa: B008
    ctx: RequestContext = Depends(get_request_context),  # noqa: B008
) -> JSONResponse:
    settings = get_settings()
    _reject_oversized_body(request, max_upload_bytes=settings.max_upload_size_bytes)
    async with request.form() as form:
        reject_stream_fields(form)

        file_items = form.getlist("files")
        validate_upload_count(len(file_items), min_count=1, max_count=MAX_FILES_PER_REQUEST)
        raw_files: list[tuple[bytes, str | None, str | None]] = []
        file_digests: list[tuple[str, str, int]] = []
        for item in file_items:
            if isinstance(item, str):
                reject_stream_fields({"files": item})
                raise AppError(VALIDATION_ERROR, "files 字段必须为文件上传项")
            raw = await _read_capped_file(item, max_upload_bytes=settings.max_upload_size_bytes)
            fname = item.filename
            ctype = item.content_type
            raw_files.append((raw, fname, ctype))
            file_digests.append((fname or "upload", hashlib.sha256(raw).hexdigest(), len(raw)))

        # 先执行 Step 2–6 纯内存白名单校验（不落盘、不依赖视觉），再进咨询锁与推理
        for idx, (raw, fname, ctype) in enumerate(raw_files):
            validate_and_normalize_image(
                raw,
                filename=fname,
                content_type=ctype,
                file_index=idx,
                max_bytes=settings.max_upload_size_bytes,
            )

        lighting_point_id = await _parse_optional_int(
            form.get("lighting_point_id"), "lighting_point_id"
        )
        facility_asset_id = await _parse_optional_int(
            form.get("facility_asset_id"), "facility_asset_id"
        )
        region_id = await _parse_optional_int(form.get("region_id"), "region_id")
        scene_hint = str(form.get("scene_lighting_hint") or "auto").strip() or "auto"
    if scene_hint not in {"auto", "day", "night", "twilight"}:
        raise AppError(
            VALIDATION_ERROR,
            "scene_lighting_hint 仅支持 auto/day/night/twilight",
            {"field": "scene_lighting_hint"},
        )

    payload_hash = hash_multipart_payload(
        fields={
            "lighting_point_id": lighting_point_id,
            "facility_asset_id": facility_asset_id,
            "region_id": region_id,
            "scene_lighting_hint": scene_hint,
        },
        file_digests=file_digests,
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

    async def _deny_inspect(target_region_id: int) -> Never:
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

    async def _handler(tx: AsyncSession) -> IdempotentOutcome:
        async def _guard_actor() -> None:
            await guard_actor_write(tx, principal)

        ticket, evidences, audits = await analyze_ai_candidates_flow(
            tx,
            raw_files=raw_files,
            lighting_point_id=lighting_point_id,
            facility_asset_id=facility_asset_id,
            region_id=region_id,
            scene_lighting_hint=scene_hint,
            actor=principal.account,
            actor_role_code=principal.role_code,
            has_inspect_scope_fn=_ensure_inspect,
            deny_inspect_scope_fn=_deny_inspect,
            guard_actor_write_fn=_guard_actor,
            upload_dir=settings.upload_dir,
            max_upload_bytes=settings.max_upload_size_bytes,
            journal=journal,
        )
        ticket_out = await _enrich_ticket_out(tx, ticket) if ticket is not None else None
        evs_out = [build_ai_evidence_out(ev, settings.upload_dir) for ev in evidences]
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
                "lighting_point_id": lighting_point_id,
                "facility_asset_id": facility_asset_id,
                "region_id": region_id,
                "scene_lighting_hint": scene_hint,
                "file_count": len(raw_files),
            },
            location=f"/api/v1/tickets/{ticket.id}" if ticket is not None else None,
            extra_audits=audits[1:],
        )

    return await run_idempotent(
        session,
        actor=principal.account,
        actor_role_code=principal.role_code,
        authenticated_token_version=principal.authenticated_token_version,
        method=ctx.method,
        path=ctx.path,
        idempotency_key=idempotency_key,
        payload_hash=payload_hash,
        request_id=ctx.request_id,
        client_ip=ctx.client_ip,
        user_agent=ctx.user_agent,
        handler=_handler,
        media_journal=journal,
    )


# 2. POST /tickets (幂等 #2，支持 JSON 与 multipart/form-data)
@router.post(
    "/tickets",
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
    ctype = (request.headers.get("content-type") or "").lower()
    raw_files: list[tuple[bytes, str | None, str | None]] = []
    file_digests: list[tuple[str, str, int]] = []

    if "multipart/form-data" in ctype:
        _reject_oversized_body(request, max_upload_bytes=settings.max_upload_size_bytes)
        async with request.form() as form:
            reject_stream_fields(form)
            file_items = form.getlist("files")
            validate_upload_count(len(file_items), min_count=0, max_count=MAX_FILES_PER_REQUEST)
            for item in file_items:
                if isinstance(item, str):
                    reject_stream_fields({"files": item})
                    raise AppError(VALIDATION_ERROR, "files 字段必须为文件上传项")
                raw = await _read_capped_file(item, max_upload_bytes=settings.max_upload_size_bytes)
                raw_files.append((raw, item.filename, item.content_type))
                file_digests.append(
                    (item.filename or "upload", hashlib.sha256(raw).hexdigest(), len(raw))
                )

            def _strict_evidence_id(value: object) -> int:
                if isinstance(value, bool):
                    raise ValueError("bool")
                if isinstance(value, int):
                    item = value
                elif isinstance(value, str) and value.strip().isdigit():
                    item = int(value.strip())
                else:
                    raise ValueError("not int")
                if item <= 0:
                    raise ValueError("not positive")
                return item

            ev_ids_raw = form.getlist("evidence_ids")
            parsed_ev_ids: list[int] = []
            try:
                for entry in ev_ids_raw:
                    s = str(entry).strip()
                    if not s:
                        continue
                    if s.startswith("["):
                        loaded = json.loads(s)
                        if not isinstance(loaded, list):
                            raise ValueError("not a list")
                        parsed_ev_ids.extend(_strict_evidence_id(x) for x in loaded)
                    else:
                        parsed_ev_ids.extend(
                            _strict_evidence_id(part) for part in s.split(",") if part.strip()
                        )
            except (json.JSONDecodeError, TypeError, ValueError, OverflowError) as exc:
                raise AppError(
                    VALIDATION_ERROR,
                    "evidence_ids 必须为正整数或正整数数组",
                    {"field": "evidence_ids"},
                ) from exc

            decisions_raw = form.get("candidate_decisions")
            parsed_decisions: Any = None
            if decisions_raw:
                try:
                    parsed_decisions = json.loads(str(decisions_raw))
                except (json.JSONDecodeError, TypeError) as exc:
                    raise AppError(
                        VALIDATION_ERROR,
                        "candidate_decisions 必须为合法 JSON 数组",
                        {"field": "candidate_decisions"},
                    ) from exc

            raw_body: dict[str, Any] = {
                "lighting_point_id": await _parse_optional_int(
                    form.get("lighting_point_id"), "lighting_point_id"
                ),
                "facility_asset_id": await _parse_optional_int(
                    form.get("facility_asset_id"), "facility_asset_id"
                ),
                "fault_type": form.get("fault_type"),
                "title": form.get("title"),
                "description": form.get("description"),
                "safety_flag": str(form.get("safety_flag") or "false").lower() == "true",
                "manual_note": form.get("manual_note"),
                "evidence_ids": parsed_ev_ids,
                "candidate_decisions": parsed_decisions,
            }
            try:
                payload = TicketCreateJsonIn.model_validate(raw_body)
            except ValidationError as exc:
                raise AppError(
                    VALIDATION_ERROR,
                    "人工报障参数校验失败",
                    {
                        "errors": [
                            {
                                "loc": [str(p) for p in e.get("loc", ())],
                                "msg": str(e.get("msg", "")),
                            }
                            for e in exc.errors()
                        ]
                    },
                ) from exc
            payload_hash = hash_multipart_payload(
                fields=payload.model_dump(mode="json"),
                file_digests=file_digests,
            )
    else:
        try:
            body_json = await request.json()
        except AppError:
            raise
        except Exception as exc:
            raise AppError(VALIDATION_ERROR, "请求体必须为合法 JSON") from exc
        if isinstance(body_json, dict):
            reject_stream_fields(body_json)
        try:
            payload = TicketCreateJsonIn.model_validate(body_json)
        except ValidationError as exc:
            raise AppError(
                VALIDATION_ERROR,
                "人工报障参数校验失败",
                {
                    "errors": [
                        {"loc": [str(p) for p in e.get("loc", ())], "msg": str(e.get("msg", ""))}
                        for e in exc.errors()
                    ]
                },
            ) from exc
        payload_hash = hash_json_payload(payload.model_dump(mode="json"))

    journal = FileJournal()

    async def _handler(tx: AsyncSession) -> IdempotentOutcome:
        await guard_actor_write(tx, principal)
        pt_region_id = await tx.scalar(
            select(LightingPoint.region_id)
            .where(LightingPoint.id == payload.lighting_point_id)
            .with_for_update()
        )
        if pt_region_id is None:
            raise AppError(
                RESOURCE_NOT_FOUND,
                "照明点位不存在",
                {"resource_type": "LIGHTING_POINT", "resource_id": payload.lighting_point_id},
            )
        await ensure_region_scope(
            tx,
            ctx=ctx,
            principal=principal,
            region_id=pt_region_id,
            scope_type="INSPECT",
            allow_admin_bypass=True,
            resource_type="FAULT_TICKET",
        )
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
            raw_files=raw_files,
            actor=principal.account,
            actor_role_code=principal.role_code,
            upload_dir=settings.upload_dir,
            max_upload_bytes=settings.max_upload_size_bytes,
            journal=journal,
        )
        out = await _enrich_ticket_out(tx, ticket)
        primary_audit = audits[0]
        return IdempotentOutcome(
            status_code=201,
            body=out.model_dump(mode="json"),
            action=primary_audit.action,
            resource_type=primary_audit.resource_type,
            resource_id=ticket.id,
            ticket_id=ticket.id,
            business_snapshot_json=primary_audit.business_snapshot_json,
            sanitized_request_payload=payload.model_dump(mode="json"),
            location=f"/api/v1/tickets/{ticket.id}",
            extra_audits=audits[1:],
        )

    return await run_idempotent(
        session,
        actor=principal.account,
        actor_role_code=principal.role_code,
        authenticated_token_version=principal.authenticated_token_version,
        method=ctx.method,
        path=ctx.path,
        idempotency_key=idempotency_key,
        payload_hash=payload_hash,
        request_id=ctx.request_id,
        client_ip=ctx.client_ip,
        user_agent=ctx.user_agent,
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
    principal: CurrentPrincipal = Depends(get_current_principal),  # noqa: B008
    session: AsyncSession = Depends(get_session),  # noqa: B008
) -> PaginatedResponse[FaultTicketOut]:
    stmt = (
        select(
            FaultTicket,
            MaintenanceRegion.name,
            LightingPoint.point_code,
            LightingPoint.name,
        )
        .join(MaintenanceRegion, MaintenanceRegion.id == FaultTicket.region_id)
        .join(LightingPoint, LightingPoint.id == FaultTicket.lighting_point_id)
    )
    if principal.role_code != "ADMIN":
        scope_type = "INSPECT" if principal.role_code == "INSPECTOR" else "REPAIR"
        allowed_regions = await get_authorized_region_ids(
            session, principal.account.id, scope_type=scope_type
        )
        if principal.role_code == "TECHNICIAN":
            assigned_tickets = select(DispatchRecord.ticket_id).where(
                DispatchRecord.technician_account_id == principal.account.id
            )
            if allowed_regions:
                stmt = stmt.where(
                    or_(
                        FaultTicket.region_id.in_(allowed_regions),
                        FaultTicket.id.in_(assigned_tickets),
                    )
                )
            else:
                stmt = stmt.where(FaultTicket.id.in_(assigned_tickets))
        else:
            if not allowed_regions:
                return PaginatedResponse[FaultTicketOut](
                    items=[], total=0, page=page, page_size=page_size
                )
            stmt = stmt.where(FaultTicket.region_id.in_(allowed_regions))

    if ticket_status is not None:
        stmt = stmt.where(FaultTicket.status == ticket_status)
    if priority is not None:
        stmt = stmt.where(FaultTicket.priority == priority)
    if fault_type is not None:
        stmt = stmt.where(FaultTicket.fault_type == fault_type)
    if region_id is not None:
        stmt = stmt.where(FaultTicket.region_id == region_id)
    if lighting_point_id is not None:
        stmt = stmt.where(FaultTicket.lighting_point_id == lighting_point_id)
    if reporter_account_id is not None:
        stmt = stmt.where(FaultTicket.reporter_account_id == reporter_account_id)
    if technician_account_id is not None:
        tech_tickets = select(DispatchRecord.ticket_id).where(
            DispatchRecord.technician_account_id == technician_account_id
        )
        stmt = stmt.where(FaultTicket.id.in_(tech_tickets))
    if is_sla_overdue is not None:
        stmt = stmt.where(FaultTicket.is_sla_overdue.is_(is_sla_overdue))
    if created_from is not None:
        stmt = stmt.where(FaultTicket.created_at >= created_from)
    if created_to is not None:
        stmt = stmt.where(FaultTicket.created_at <= created_to)
    if keyword and keyword.strip():
        kw = f"%{keyword.strip()}%"
        stmt = stmt.where(
            or_(
                FaultTicket.ticket_no.ilike(kw),
                FaultTicket.title.ilike(kw),
                LightingPoint.point_code.ilike(kw),
                LightingPoint.name.ilike(kw),
            )
        )

    total = (await session.scalar(select(func.count()).select_from(stmt.subquery()))) or 0
    sort_col = {
        "created_at": FaultTicket.created_at,
        "updated_at": FaultTicket.updated_at,
        "repair_deadline_at": FaultTicket.repair_deadline_at,
        "priority": FaultTicket.priority,
        "id": FaultTicket.id,
    }.get(sort, FaultTicket.created_at)
    order_expr = sort_col.asc() if order.lower() == "asc" else sort_col.desc()
    rows = (
        await session.execute(
            stmt.order_by(order_expr, FaultTicket.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    ).all()
    items = [
        ticket_to_out(t, region_name=rname, point_code=pcode, point_name=pname)
        for t, rname, pcode, pname in rows
    ]
    return PaginatedResponse[FaultTicketOut](
        items=items, total=int(total), page=page, page_size=page_size
    )


# 4. GET /tickets/{id}
@router.get("/tickets/{ticket_id}", response_model=FaultTicketDetailOut, summary="工单详情")
async def get_ticket_detail(
    ticket_id: int,
    principal: CurrentPrincipal = Depends(get_current_principal),  # noqa: B008
    session: AsyncSession = Depends(get_session),  # noqa: B008
    ctx: RequestContext = Depends(get_request_context),  # noqa: B008
) -> FaultTicketDetailOut:
    ticket = await session.scalar(select(FaultTicket).where(FaultTicket.id == ticket_id))
    if ticket is None:
        raise AppError(
            RESOURCE_NOT_FOUND,
            "故障工单不存在",
            {"resource_type": "FAULT_TICKET", "resource_id": ticket_id},
        )
    await _check_ticket_read_access(session, ctx=ctx, principal=principal, ticket=ticket)
    settings = get_settings()
    return await build_ticket_detail(session, ticket_id=ticket.id, upload_dir=settings.upload_dir)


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
    ticket = await session.scalar(
        select(FaultTicket).where(FaultTicket.id == ticket_id).with_for_update()
    )
    if ticket is None:
        raise AppError(
            RESOURCE_NOT_FOUND,
            "故障工单不存在",
            {"resource_type": "FAULT_TICKET", "resource_id": ticket_id},
        )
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
    previous_fault_type = ticket.fault_type
    await patch_ticket_draft_flow(session, ticket=ticket, payload=payload)
    if payload.model_fields_set:
        try:
            request_id = uuid.UUID(ctx.request_id)
        except ValueError:
            request_id = uuid.uuid4()
        session.add(
            build_audit_entry(
                action="TICKET_DRAFT_UPDATED",
                resource_type="FAULT_TICKET",
                resource_id=ticket.id,
                ticket_id=ticket.id,
                actor_account_id=principal.account.id,
                actor_username=principal.account.username,
                actor_role_code=principal.role_code,
                request_id=request_id,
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
    await session.commit()
    await session.refresh(ticket)
    return await _enrich_ticket_out(session, ticket)


# 6. POST /tickets/{id}/confirm (幂等 #3)
@router.post(
    "/tickets/{ticket_id}/confirm",
    response_model=FaultTicketOut,
    summary="巡查员人工确认 AI 候选并自动分级/写入 48h 时限",
)
async def confirm_ticket(
    ticket_id: int,
    payload: TicketConfirmIn,
    operation: OperationRequest = Depends(operation_preflight("confirm", ("INSPECTOR",))),  # noqa: B008
    session: AsyncSession = Depends(get_session),  # noqa: B008
    ctx: RequestContext = Depends(get_request_context),  # noqa: B008
) -> JSONResponse:
    principal = operation.principal

    async def _handler(tx: AsyncSession) -> IdempotentOutcome:
        ticket = await tx.scalar(
            select(FaultTicket).where(FaultTicket.id == ticket_id).with_for_update()
        )
        if ticket is None:
            raise AppError(
                RESOURCE_NOT_FOUND,
                "故障工单不存在",
                {"resource_type": "FAULT_TICKET", "resource_id": ticket_id},
            )
        await ensure_region_scope(
            tx,
            ctx=ctx,
            principal=principal,
            region_id=ticket.region_id,
            scope_type="INSPECT",
            allow_admin_bypass=True,
            resource_type="FAULT_TICKET",
            resource_id=ticket.id,
            ticket_id=ticket.id,
        )
        updated, audits = await confirm_ticket_flow(
            tx,
            ticket=ticket,
            payload=payload,
            actor=principal.account,
            actor_role_code=principal.role_code,
        )
        out = await _enrich_ticket_out(tx, updated)
        primary_audit = audits[0]
        return IdempotentOutcome(
            status_code=200,
            body=out.model_dump(mode="json"),
            action=primary_audit.action,
            resource_type=primary_audit.resource_type,
            resource_id=updated.id,
            ticket_id=updated.id,
            business_snapshot_json=primary_audit.business_snapshot_json,
            sanitized_request_payload=payload.model_dump(mode="json"),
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


# 7. POST /tickets/{id}/cancel (幂等 #4)
@router.post(
    "/tickets/{ticket_id}/cancel",
    response_model=FaultTicketOut,
    summary="撤销误报/待派工工单（仅 AI_CANDIDATE_PENDING / PENDING_DISPATCH）",
)
async def cancel_ticket(
    ticket_id: int,
    payload: TicketCancelIn,
    operation: OperationRequest = Depends(operation_preflight("cancel", ("INSPECTOR", "ADMIN"))),  # noqa: B008
    session: AsyncSession = Depends(get_session),  # noqa: B008
    ctx: RequestContext = Depends(get_request_context),  # noqa: B008
) -> JSONResponse:
    principal = operation.principal

    async def _handler(tx: AsyncSession) -> IdempotentOutcome:
        ticket = await tx.scalar(
            select(FaultTicket).where(FaultTicket.id == ticket_id).with_for_update()
        )
        if ticket is None:
            raise AppError(
                RESOURCE_NOT_FOUND,
                "故障工单不存在",
                {"resource_type": "FAULT_TICKET", "resource_id": ticket_id},
            )
        await ensure_region_scope(
            tx,
            ctx=ctx,
            principal=principal,
            region_id=ticket.region_id,
            scope_type="INSPECT",
            allow_admin_bypass=True,
            resource_type="FAULT_TICKET",
            resource_id=ticket.id,
            ticket_id=ticket.id,
        )
        updated, audits = await cancel_ticket_flow(
            tx,
            ticket=ticket,
            payload=payload,
            actor=principal.account,
            actor_role_code=principal.role_code,
        )
        out = await _enrich_ticket_out(tx, updated)
        primary_audit = audits[0]
        return IdempotentOutcome(
            status_code=200,
            body=out.model_dump(mode="json"),
            action=primary_audit.action,
            resource_type=primary_audit.resource_type,
            resource_id=updated.id,
            ticket_id=updated.id,
            business_snapshot_json=primary_audit.business_snapshot_json,
            sanitized_request_payload=payload.model_dump(mode="json"),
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


# 8. POST /tickets/{id}/regrade (幂等 #5)
@router.post(
    "/tickets/{ticket_id}/regrade",
    response_model=FaultTicketOut,
    summary="管理员手工调级（不重置/顺延法定 48h 时限）",
)
async def regrade_ticket(
    ticket_id: int,
    payload: TicketRegradeIn,
    operation: OperationRequest = Depends(operation_preflight("regrade", ("ADMIN",))),  # noqa: B008
    session: AsyncSession = Depends(get_session),  # noqa: B008
    ctx: RequestContext = Depends(get_request_context),  # noqa: B008
) -> JSONResponse:
    principal = operation.principal

    async def _handler(tx: AsyncSession) -> IdempotentOutcome:
        ticket = await tx.scalar(
            select(FaultTicket).where(FaultTicket.id == ticket_id).with_for_update()
        )
        if ticket is None:
            raise AppError(
                RESOURCE_NOT_FOUND,
                "故障工单不存在",
                {"resource_type": "FAULT_TICKET", "resource_id": ticket_id},
            )
        updated, audits = await regrade_ticket_flow(
            tx,
            ticket=ticket,
            payload=payload,
            actor=principal.account,
            actor_role_code=principal.role_code,
        )
        out = await _enrich_ticket_out(tx, updated)
        primary_audit = audits[0]
        return IdempotentOutcome(
            status_code=200,
            body=out.model_dump(mode="json"),
            action=primary_audit.action,
            resource_type=primary_audit.resource_type,
            resource_id=updated.id,
            ticket_id=updated.id,
            business_snapshot_json=primary_audit.business_snapshot_json,
            sanitized_request_payload=payload.model_dump(mode="json"),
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
    ticket = await session.scalar(select(FaultTicket).where(FaultTicket.id == ticket_id))
    if ticket is None:
        raise AppError(
            RESOURCE_NOT_FOUND,
            "故障工单不存在",
            {"resource_type": "FAULT_TICKET", "resource_id": ticket_id},
        )
    await _check_ticket_read_access(session, ctx=ctx, principal=principal, ticket=ticket)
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
        ) or (evidence_type == "ACCEPTANCE_PHOTO" and ticket.status == "PENDING_ACCEPTANCE")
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
    _reject_oversized_body(request, max_upload_bytes=settings.max_upload_size_bytes)
    raw_files: list[tuple[bytes, str | None, str | None]] = []
    async with request.form() as form:
        reject_stream_fields(form)
        ev_type = str(form.get("evidence_type") or "REPAIR_PHOTO").strip()
        if ev_type not in {
            "INSPECTION_PHOTO",
            "ANNOTATED_PHOTO",
            "REPAIR_PHOTO",
            "ACCEPTANCE_PHOTO",
        }:
            raise AppError(VALIDATION_ERROR, "evidence_type 不合法", {"field": "evidence_type"})
        file_items = form.getlist("files")
        validate_upload_count(len(file_items), min_count=1, max_count=MAX_FILES_PER_REQUEST)
        for item in file_items:
            if isinstance(item, str):
                reject_stream_fields({"files": item})
                raise AppError(VALIDATION_ERROR, "files 字段必须为文件上传项")
            raw = await _read_capped_file(item, max_upload_bytes=settings.max_upload_size_bytes)
            raw_files.append((raw, item.filename, item.content_type))

    await guard_actor_write(session, principal)
    ticket = await session.scalar(
        select(FaultTicket)
        .where(FaultTicket.id == ticket_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if ticket is None:
        raise AppError(
            RESOURCE_NOT_FOUND,
            "故障工单不存在",
            {"resource_type": "FAULT_TICKET", "resource_id": ticket_id},
        )
    await _check_evidence_write_access(
        session, ctx=ctx, principal=principal, ticket=ticket, evidence_type=ev_type
    )
    journal = FileJournal()
    try:
        evs = await upload_ticket_evidences_flow(
            session,
            ticket=ticket,
            raw_files=raw_files,
            evidence_type=ev_type,
            actor=principal.account,
            upload_dir=settings.upload_dir,
            max_upload_bytes=settings.max_upload_size_bytes,
            journal=journal,
        )
        response = JSONResponse(
            status_code=status.HTTP_201_CREATED,
            content=[
                evidence_to_out(ev, settings.upload_dir).model_dump(mode="json") for ev in evs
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
    ev = await session.scalar(select(FaultEvidence).where(FaultEvidence.id == evidence_id))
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
            media_type="image/jpeg",
            headers={"Cache-Control": "private, max-age=3600"},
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
        headers={"Cache-Control": "private, max-age=3600"},
    )


# 11. GET /evidence/{id}/raw
@router.get(
    "/evidence/{evidence_id}/raw",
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
    ticket = await session.scalar(select(FaultTicket).where(FaultTicket.id == ticket_id))
    if ticket is None:
        raise AppError(
            RESOURCE_NOT_FOUND,
            "故障工单不存在",
            {"resource_type": "FAULT_TICKET", "resource_id": ticket_id},
        )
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
    response_model=DispatchRecordOut,
    status_code=status.HTTP_201_CREATED,
    summary="管理员区域派工（仅 ADMIN）",
)
async def create_dispatch(
    ticket_id: int,
    payload: TicketDispatchIn,
    operation: OperationRequest = Depends(operation_preflight("dispatch", ("ADMIN",))),  # noqa: B008
    session: AsyncSession = Depends(get_session),  # noqa: B008
    ctx: RequestContext = Depends(get_request_context),  # noqa: B008
) -> JSONResponse:
    principal = operation.principal

    async def on_manage_denied(ticket: FaultTicket) -> None:
        await audit_forbidden_attempt(
            ctx,
            account=principal.account,
            role_code=principal.role_code,
            error_code=FORBIDDEN_REGION_SCOPE,
            resource_type="FAULT_TICKET",
            resource_id=ticket.id,
            ticket_id=ticket.id,
            reason=f"missing MANAGE scope for region_id={ticket.region_id}",
        )

    async def _handler(tx: AsyncSession) -> IdempotentOutcome:
        dispatch, updated_ticket, audits = await dispatch_ticket(
            tx,
            ticket_id=ticket_id,
            payload=payload,
            actor=principal.account,
            actor_role_code=principal.role_code,
            on_manage_denied=on_manage_denied,
        )
        d_out = DispatchRecordOut.model_validate(dispatch)
        d_out.ticket_no = updated_ticket.ticket_no
        d_out.ticket_status = updated_ticket.status  # type: ignore[assignment]
        d_out.ticket_priority = updated_ticket.priority  # type: ignore[assignment]
        d_out.ticket_fault_type = updated_ticket.fault_type  # type: ignore[assignment]
        d_out.ticket_title = updated_ticket.title
        d_out.repair_deadline_at = updated_ticket.repair_deadline_at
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


class OperationQuery(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    version: int
    epoch: str
    kind: str
    base_generation: str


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


@router.get("/tickets/{ticket_id}/operation-fence")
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
        ticket = await session.scalar(
            select(FaultTicket).where(FaultTicket.id == canonical_ticket_id)
        )
        if ticket is None:
            raise AppError(RESOURCE_NOT_FOUND, "故障工单不存在")
        await _check_ticket_read_access(session, ctx=ctx, principal=principal, ticket=ticket)
        current = await generation(session, epoch, principal.account.id, canonical_ticket_id)
        await session.commit()
        response.headers["Cache-Control"] = "no-store"
        return {"version": 1, "epoch": str(epoch), "generation": str(current)}
    except BaseException as original:
        try:
            await _await_rollback(asyncio.create_task(session.rollback()))
        except BaseException as rollback_error:
            original.add_note(f"rollback failed: {rollback_error!r}")
        raise


@router.get("/tickets/{ticket_id}/operations/{operation_id}")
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
    if set(params) != set(OperationQuery.model_fields) or len(params.multi_items()) != 4:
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
    response.headers["Cache-Control"] = "no-store"
    return result


@router.post("/tickets/{ticket_id}/operations/{operation_id}/abandon")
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
