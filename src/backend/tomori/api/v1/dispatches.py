"""派工记录、流转、维修过程与耗材使用路由。"""

from __future__ import annotations

from functools import partial

from fastapi import APIRouter, Depends, Header, Path, Query
from fastapi.responses import JSONResponse
from sqlalchemy import Row, Select, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from tomori.api.access import audit_manage_denied
from tomori.api.deps import (
    CurrentPrincipal,
    RequestContext,
    get_request_context,
    require_roles,
)
from tomori.api.errors import error_responses
from tomori.api.idempotency import (
    IdempotentOutcome,
    hash_json_payload,
    run_idempotent_request,
)
from tomori.api.operation_fence import run_fenced
from tomori.api.operation_preflight import (
    OPERATION_ERRORS,
    OPERATION_WRITE_OPENAPI,
    OperationRequest,
    operation_preflight,
)
from tomori.api.v1._dispatch_responses import (
    build_repair_process_out,
    enrich_dispatch_out,
)
from tomori.db.session import get_session
from tomori.models.account import Account
from tomori.models.audit_log import AuditLog
from tomori.models.dispatch_record import DispatchRecord
from tomori.models.fault_ticket import FaultTicket
from tomori.models.lighting_point import LightingPoint
from tomori.models.maintenance_region import MaintenanceRegion
from tomori.models.material_usage import MaterialUsage
from tomori.models.repair_process import RepairProcess
from tomori.schemas.common import DispatchStatus, PaginatedResponse
from tomori.schemas.dispatch import (
    CompleteRepairIn,
    CompleteRepairResponseOut,
    DispatchEscalateIn,
    DispatchRecordOut,
    DispatchRejectIn,
    MaterialUsageOut,
    RepairProcessOut,
    RepairProcessPatchIn,
    TicketReassignIn,
)
from tomori.services.authorization import guard_actor_write
from tomori.services.dispatching.repair import patch_repair_process
from tomori.services.dispatching.service import (
    accept_dispatch,
    complete_dispatch,
    escalate_dispatch,
    reassign_ticket,
    reject_dispatch,
)
from tomori.services.exceptions import (
    FORBIDDEN_ROLE,
    RESOURCE_NOT_FOUND,
    AppError,
)
from tomori.services.request_identity import (
    audit_snapshot_with_raw_request_id,
    canonical_audit_request_id,
)
from tomori.services.tickets.detail import dispatch_record_out, ticket_to_out

router = APIRouter(tags=["dispatches"])

_REASSIGN_PREFLIGHT = operation_preflight("reassign", ("ADMIN",))


def _dispatch_outcome(
    *,
    body: dict[str, object],
    resource_type: str,
    resource_id: int,
    ticket_id: int,
    request_payload: dict[str, object],
    audits: list[AuditLog],
) -> IdempotentOutcome:
    """用首条审计填充主审计字段，其余条目交给幂等执行器一并持久化。"""
    primary_audit = audits[0]
    return IdempotentOutcome(
        status_code=200,
        body=body,
        action=primary_audit.action,
        resource_type=resource_type,
        resource_id=resource_id,
        ticket_id=ticket_id,
        business_snapshot_json=primary_audit.business_snapshot_json,
        sanitized_request_payload=request_payload,
        extra_audits=audits[1:],
    )


# 1. POST /tickets/{id}/reassign (幂等 #7)
@router.post(
    "/tickets/{ticket_id}/reassign",
    openapi_extra=OPERATION_WRITE_OPENAPI,
    responses=OPERATION_ERRORS,
    response_model=DispatchRecordOut,
    summary="管理员改派 / 升级改派（仅 ADMIN）",
)
async def reassign_ticket_route(
    ticket_id: int,
    payload: TicketReassignIn,
    operation: OperationRequest = Depends(_REASSIGN_PREFLIGHT),
    session: AsyncSession = Depends(get_session),  # noqa: B008
    ctx: RequestContext = Depends(get_request_context),  # noqa: B008
) -> JSONResponse:
    principal = operation.principal

    async def _handler(tx: AsyncSession) -> IdempotentOutcome:
        new_disp, updated_ticket, audits = await reassign_ticket(
            tx,
            ticket_id=ticket_id,
            payload=payload,
            actor=principal.account,
            actor_role_code=principal.role_code,
            on_manage_denied=partial(audit_manage_denied, ctx, principal),
        )
        d_out = await enrich_dispatch_out(tx, new_disp, ticket=updated_ticket)
        return _dispatch_outcome(
            body=d_out.model_dump(mode="json"),
            resource_type="DISPATCH",
            resource_id=new_disp.id,
            ticket_id=updated_ticket.id,
            request_payload=payload.model_dump(mode="json"),
            audits=audits,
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


type _DispatchFields = tuple[DispatchRecord, FaultTicket, str, str, str, str, str]


def _visible_dispatches(
    principal: CurrentPrincipal, technician_account_id: int | None = None
) -> Select[_DispatchFields]:
    stmt = (
        select(
            DispatchRecord,
            FaultTicket,
            MaintenanceRegion.name,
            LightingPoint.point_code,
            LightingPoint.name,
            Account.username,
            Account.full_name,
        )
        .join(FaultTicket, FaultTicket.id == DispatchRecord.ticket_id)
        .join(MaintenanceRegion, MaintenanceRegion.id == DispatchRecord.region_id)
        .join(LightingPoint, LightingPoint.id == FaultTicket.lighting_point_id)
        .join(Account, Account.id == DispatchRecord.technician_account_id)
    )
    if principal.role_code == "TECHNICIAN":
        technician_account_id = principal.account.id
    if technician_account_id is not None:
        stmt = stmt.where(DispatchRecord.technician_account_id == technician_account_id)

    return stmt


def _dispatch_row_out(row: Row[_DispatchFields]) -> DispatchRecordOut:
    dispatch, ticket, region, point_code, point_name, username, full_name = row._tuple()
    return dispatch_record_out(
        dispatch,
        ticket=ticket,
        region_name=region,
        point=(point_code, point_name),
        technician=(username, full_name),
    )


# 2. GET /dispatches
@router.get(
    "/dispatches",
    response_model=PaginatedResponse[DispatchRecordOut],
    summary="查询派工记录（维修员看自己，管理员看全量或筛选）",
)
async def list_dispatches(
    dispatch_status: DispatchStatus | None = Query(default=None, alias="status"),
    ticket_id: int | None = Query(default=None, gt=0),
    technician_account_id: int | None = Query(default=None, gt=0),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    principal: CurrentPrincipal = Depends(require_roles("ADMIN", "TECHNICIAN")),  # noqa: B008
    session: AsyncSession = Depends(get_session),  # noqa: B008
) -> PaginatedResponse[DispatchRecordOut]:
    stmt = _visible_dispatches(principal, technician_account_id)
    if dispatch_status is not None:
        stmt = stmt.where(DispatchRecord.status == dispatch_status)
    if ticket_id is not None:
        stmt = stmt.where(DispatchRecord.ticket_id == ticket_id)

    total = (
        await session.scalar(select(func.count()).select_from(stmt.subquery()))
    ) or 0
    rows = (
        await session.execute(
            stmt.order_by(DispatchRecord.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    ).all()
    items = [_dispatch_row_out(row) for row in rows]
    return PaginatedResponse[DispatchRecordOut](
        items=items, total=int(total), page=page, page_size=page_size
    )


@router.get(
    "/dispatches/{dispatch_id}",
    response_model=DispatchRecordOut,
    responses=error_responses(404),
    summary="查询单条派工记录（维修员仅可查看本人记录）",
)
async def get_dispatch(
    dispatch_id: int = Path(ge=1, le=2**63 - 1),
    principal: CurrentPrincipal = Depends(require_roles("ADMIN", "TECHNICIAN")),  # noqa: B008
    session: AsyncSession = Depends(get_session),  # noqa: B008
) -> DispatchRecordOut:
    stmt = _visible_dispatches(principal).where(DispatchRecord.id == dispatch_id)
    row = (await session.execute(stmt)).one_or_none()
    if row is None:
        raise AppError(
            RESOURCE_NOT_FOUND,
            "派工记录不存在",
            {"resource_type": "DISPATCH", "resource_id": dispatch_id},
        )
    return _dispatch_row_out(row)


# 3. POST /dispatches/{id}/accept (幂等 #8)
@router.post(
    "/dispatches/{dispatch_id}/accept",
    response_model=DispatchRecordOut,
    summary="维修员接单（二次校验有效 REPAIR 授权）",
)
async def accept_dispatch_route(
    dispatch_id: int,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: CurrentPrincipal = Depends(require_roles("TECHNICIAN")),  # noqa: B008
    session: AsyncSession = Depends(get_session),  # noqa: B008
    ctx: RequestContext = Depends(get_request_context),  # noqa: B008
) -> JSONResponse:
    async def _handler(tx: AsyncSession) -> IdempotentOutcome:
        await guard_actor_write(tx, principal)
        # 锁序统一由服务层保证（ticket -> dispatch），路由不再先行加锁
        updated_disp, updated_ticket, audits = await accept_dispatch(
            tx,
            dispatch_id=dispatch_id,
            actor=principal.account,
            actor_role_code=principal.role_code,
        )
        out = await enrich_dispatch_out(tx, updated_disp, ticket=updated_ticket)
        return _dispatch_outcome(
            body=out.model_dump(mode="json"),
            resource_type="DISPATCH",
            resource_id=updated_disp.id,
            ticket_id=updated_ticket.id,
            request_payload={},
            audits=audits,
        )

    return await run_idempotent_request(
        session,
        principal,
        ctx,
        idempotency_key=idempotency_key,
        payload_hash=hash_json_payload(
            {"dispatch_id": dispatch_id, "action": "accept"}
        ),
        handler=_handler,
    )


# 4. POST /dispatches/{id}/reject (幂等 #9)
@router.post(
    "/dispatches/{dispatch_id}/reject",
    response_model=DispatchRecordOut,
    summary="维修员拒单（累计 >= 3 次自动进 MANUAL_REVIEW）",
)
async def reject_dispatch_route(
    dispatch_id: int,
    payload: DispatchRejectIn,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: CurrentPrincipal = Depends(require_roles("TECHNICIAN")),  # noqa: B008
    session: AsyncSession = Depends(get_session),  # noqa: B008
    ctx: RequestContext = Depends(get_request_context),  # noqa: B008
) -> JSONResponse:
    async def _handler(tx: AsyncSession) -> IdempotentOutcome:
        await guard_actor_write(tx, principal)
        updated_disp, updated_ticket, audits = await reject_dispatch(
            tx,
            dispatch_id=dispatch_id,
            payload=payload,
            actor=principal.account,
            actor_role_code=principal.role_code,
        )
        out = await enrich_dispatch_out(tx, updated_disp, ticket=updated_ticket)
        return _dispatch_outcome(
            body=out.model_dump(mode="json"),
            resource_type="DISPATCH",
            resource_id=updated_disp.id,
            ticket_id=updated_ticket.id,
            request_payload=payload.model_dump(mode="json"),
            audits=audits,
        )

    return await run_idempotent_request(
        session,
        principal,
        ctx,
        idempotency_key=idempotency_key,
        payload_hash=hash_json_payload(payload.model_dump(mode="json")),
        handler=_handler,
    )


# 5. POST /dispatches/{id}/escalate
@router.post(
    "/dispatches/{dispatch_id}/escalate",
    response_model=DispatchRecordOut,
    summary="维修员在修中异常升级退回人工复核（防死路）",
)
async def escalate_dispatch_route(
    dispatch_id: int,
    payload: DispatchEscalateIn,
    principal: CurrentPrincipal = Depends(require_roles("TECHNICIAN")),  # noqa: B008
    session: AsyncSession = Depends(get_session),  # noqa: B008
    ctx: RequestContext = Depends(get_request_context),  # noqa: B008
) -> DispatchRecordOut:
    await guard_actor_write(session, principal)
    updated_disp, updated_ticket = await escalate_dispatch(
        session,
        dispatch_id=dispatch_id,
        escalate_reason=payload.escalate_reason,
        actor=principal.account,
        actor_role_code=principal.role_code,
        request_id=ctx.request_id,
    )
    out = await enrich_dispatch_out(session, updated_disp, ticket=updated_ticket)
    await session.commit()
    return out


# 6. POST /dispatches/{id}/complete (幂等 #10)
@router.post(
    "/dispatches/{dispatch_id}/complete",
    response_model=CompleteRepairResponseOut,
    summary="维修员提交完工（强制六件套电气安全检查 + 写维修过程与耗材）",
)
async def complete_dispatch_route(
    dispatch_id: int,
    payload: CompleteRepairIn,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: CurrentPrincipal = Depends(require_roles("TECHNICIAN")),  # noqa: B008
    session: AsyncSession = Depends(get_session),  # noqa: B008
    ctx: RequestContext = Depends(get_request_context),  # noqa: B008
) -> JSONResponse:
    async def _handler(tx: AsyncSession) -> IdempotentOutcome:
        await guard_actor_write(tx, principal)
        updated_disp, updated_ticket, repair, mats, audits = await complete_dispatch(
            tx,
            dispatch_id=dispatch_id,
            payload=payload,
            actor=principal.account,
            actor_role_code=principal.role_code,
        )
        await tx.flush()
        await tx.refresh(updated_ticket)
        d_out = await enrich_dispatch_out(tx, updated_disp, ticket=updated_ticket)
        t_out = ticket_to_out(updated_ticket)
        resp_body = CompleteRepairResponseOut(
            dispatch=d_out,
            ticket=t_out,
            repair_process_id=repair.id,
            material_usage_ids=[m.id for m in mats],
        ).model_dump(mode="json")
        # 兼容 stage1-backend-spec-api.md:266 中的历史别名字段
        resp_body["dispatcher"] = resp_body["dispatch"]
        return _dispatch_outcome(
            body=resp_body,
            resource_type="REPAIR",
            resource_id=repair.id,
            ticket_id=updated_ticket.id,
            request_payload=payload.model_dump(mode="json"),
            audits=audits,
        )

    return await run_idempotent_request(
        session,
        principal,
        ctx,
        idempotency_key=idempotency_key,
        payload_hash=hash_json_payload(payload.model_dump(mode="json")),
        handler=_handler,
    )


# 7. GET /repair-processes
@router.get(
    "/repair-processes",
    response_model=PaginatedResponse[RepairProcessOut],
    summary="查询维修过程记录列表（ADMIN 或本人 TECHNICIAN）",
)
async def list_repair_processes(
    ticket_id: int | None = Query(default=None, gt=0),
    technician_account_id: int | None = Query(default=None, gt=0),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    principal: CurrentPrincipal = Depends(require_roles("ADMIN", "TECHNICIAN")),  # noqa: B008
    session: AsyncSession = Depends(get_session),  # noqa: B008
) -> PaginatedResponse[RepairProcessOut]:
    stmt = select(RepairProcess)
    if principal.role_code == "TECHNICIAN":
        stmt = stmt.where(RepairProcess.technician_account_id == principal.account.id)
    elif technician_account_id is not None:
        stmt = stmt.where(RepairProcess.technician_account_id == technician_account_id)
    if ticket_id is not None:
        stmt = stmt.where(RepairProcess.ticket_id == ticket_id)

    total = (
        await session.scalar(select(func.count()).select_from(stmt.subquery()))
    ) or 0
    rows = (
        await session.scalars(
            stmt.order_by(RepairProcess.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    ).all()
    items = [await build_repair_process_out(session, rp) for rp in rows]
    return PaginatedResponse[RepairProcessOut](
        items=items, total=int(total), page=page, page_size=page_size
    )


# 8. GET /repair-processes/{id}
@router.get(
    "/repair-processes/{repair_process_id}",
    response_model=RepairProcessOut,
    summary="获取维修过程详情（含材料清单）",
)
async def get_repair_process(
    repair_process_id: int,
    principal: CurrentPrincipal = Depends(require_roles("ADMIN", "TECHNICIAN")),  # noqa: B008
    session: AsyncSession = Depends(get_session),  # noqa: B008
) -> RepairProcessOut:
    rp = await session.scalar(
        select(RepairProcess).where(RepairProcess.id == repair_process_id)
    )
    if rp is None:
        raise AppError(
            RESOURCE_NOT_FOUND,
            "维修过程记录不存在",
            {"resource_type": "REPAIR", "resource_id": repair_process_id},
        )
    if (
        principal.role_code != "ADMIN"
        and rp.technician_account_id != principal.account.id
    ):
        raise AppError(FORBIDDEN_ROLE, "仅 ADMIN 或本人维修人员可查看此维修过程")
    return await build_repair_process_out(session, rp)


# 9. PATCH /repair-processes/{id}
@router.patch(
    "/repair-processes/{repair_process_id}",
    response_model=RepairProcessOut,
    summary="在修期间更新维修过程与全量覆盖式材料清单",
)
async def patch_repair_process_route(
    repair_process_id: int,
    payload: RepairProcessPatchIn,
    principal: CurrentPrincipal = Depends(require_roles("ADMIN", "TECHNICIAN")),  # noqa: B008
    session: AsyncSession = Depends(get_session),  # noqa: B008
    ctx: RequestContext = Depends(get_request_context),  # noqa: B008
) -> RepairProcessOut:
    await guard_actor_write(session, principal)
    before: dict[str, object] = {}

    async def capture_before(repair: RepairProcess) -> None:
        before.update(
            (await build_repair_process_out(session, repair)).model_dump(mode="json")
        )

    updated = await patch_repair_process(
        session,
        repair_process_id=repair_process_id,
        payload=payload,
        actor=principal.account,
        actor_role_code=principal.role_code,
        before_update=capture_before,
    )
    after = await build_repair_process_out(session, updated)
    req_uuid = canonical_audit_request_id(ctx.request_id)
    session.add(
        AuditLog(
            request_id=req_uuid,
            actor_account_id=principal.account.id,
            actor_username=principal.account.username,
            actor_role_code=principal.role_code,
            action="REPAIR_COMPLETED",
            resource_type="REPAIR",
            resource_id=updated.id,
            ticket_id=updated.ticket_id,
            method=ctx.method,
            path=ctx.path[:256],
            response_status=200,
            business_snapshot_json=audit_snapshot_with_raw_request_id(
                {"before": before, "after": after.model_dump(mode="json")},
                ctx.request_id,
            ),
            client_ip=ctx.client_ip,
            user_agent=ctx.user_agent[:256] if ctx.user_agent else None,
        )
    )
    await session.commit()
    return after


# 10. GET /material-usages
@router.get(
    "/material-usages",
    response_model=PaginatedResponse[MaterialUsageOut],
    summary="查询维修材料耗材明细（ADMIN 或本人 TECHNICIAN）",
)
async def list_material_usages(
    ticket_id: int | None = Query(default=None, gt=0),
    repair_process_id: int | None = Query(default=None, gt=0),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    principal: CurrentPrincipal = Depends(require_roles("ADMIN", "TECHNICIAN")),  # noqa: B008
    session: AsyncSession = Depends(get_session),  # noqa: B008
) -> PaginatedResponse[MaterialUsageOut]:
    stmt = select(MaterialUsage).join(
        RepairProcess, RepairProcess.id == MaterialUsage.repair_process_id
    )
    if principal.role_code == "TECHNICIAN":
        stmt = stmt.where(RepairProcess.technician_account_id == principal.account.id)
    if ticket_id is not None:
        stmt = stmt.where(MaterialUsage.ticket_id == ticket_id)
    if repair_process_id is not None:
        stmt = stmt.where(MaterialUsage.repair_process_id == repair_process_id)

    total = (
        await session.scalar(select(func.count()).select_from(stmt.subquery()))
    ) or 0
    rows = (
        await session.scalars(
            stmt.order_by(MaterialUsage.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    ).all()
    items = [MaterialUsageOut.model_validate(material) for material in rows]
    return PaginatedResponse[MaterialUsageOut](
        items=items, total=int(total), page=page, page_size=page_size
    )
