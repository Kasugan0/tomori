"""Shared read authorization for ticket and evidence resources."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tomori.api.deps import (
    CurrentPrincipal,
    RequestContext,
    audit_forbidden_attempt,
    ensure_region_scope,
)
from tomori.models.dispatch_record import DispatchRecord
from tomori.models.fault_evidence import FaultEvidence
from tomori.models.fault_ticket import FaultTicket
from tomori.services.exceptions import (
    FORBIDDEN_REGION_SCOPE,
    RESOURCE_NOT_FOUND,
    AppError,
)


async def check_ticket_read_access(
    session: AsyncSession,
    *,
    ctx: RequestContext,
    principal: CurrentPrincipal,
    ticket: FaultTicket,
) -> None:
    """校验工单读取权限，拒绝时记录独立审计并抛出 AppError。

    巡查员需要区域巡查授权。维修人员可凭历史派工记录或区域维修授权读取。
    """
    if principal.role_code == "ADMIN":
        return
    scope_type = "INSPECT"
    if principal.role_code != "INSPECTOR":
        assigned = await session.scalar(
            select(DispatchRecord.id).where(
                DispatchRecord.ticket_id == ticket.id,
                DispatchRecord.technician_account_id == principal.account.id,
            )
        )
        if assigned is not None:
            return
        scope_type = "REPAIR"
    await ensure_region_scope(
        session,
        ctx=ctx,
        principal=principal,
        region_id=ticket.region_id,
        scope_type=scope_type,
        resource_type="FAULT_TICKET",
        resource_id=ticket.id,
        ticket_id=ticket.id,
    )


async def check_evidence_read_access(
    session: AsyncSession,
    *,
    ctx: RequestContext,
    principal: CurrentPrincipal,
    evidence: FaultEvidence,
) -> None:
    if evidence.ticket_id is not None:
        ticket = await session.scalar(
            select(FaultTicket).where(FaultTicket.id == evidence.ticket_id)
        )
        if ticket is None:
            raise AppError(RESOURCE_NOT_FOUND, "关联故障工单不存在")
        await check_ticket_read_access(
            session, ctx=ctx, principal=principal, ticket=ticket
        )
    elif (
        principal.role_code != "ADMIN"
        and evidence.uploaded_by_account_id != principal.account.id
    ):
        await ensure_region_scope(
            session,
            ctx=ctx,
            principal=principal,
            region_id=0,
            scope_type="INSPECT",
            resource_type="FAULT_EVIDENCE",
            resource_id=evidence.id,
        )


async def audit_manage_denied(
    ctx: RequestContext, principal: CurrentPrincipal, ticket: FaultTicket
) -> None:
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
