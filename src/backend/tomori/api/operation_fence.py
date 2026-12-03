"""Identity and transaction primitives for ticket operation fencing."""

from __future__ import annotations

import asyncio
import hashlib
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from fastapi.responses import JSONResponse
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from tomori.api.access import check_ticket_read_access
from tomori.api.deps import CurrentPrincipal, RequestContext, audit_forbidden_attempt
from tomori.api.idempotency import IdempotentOutcome, _await_rollback, _check_or_replay
from tomori.models.audit_log import AuditLog
from tomori.models.fault_ticket import FaultTicket
from tomori.models.operation_fence import OperationEpoch, TicketOperationFence
from tomori.services.authorization import guard_actor_write
from tomori.services.exceptions import (
    FORBIDDEN_ROLE,
    OPERATION_BUSY,
    OPERATION_FENCED,
    OPERATION_FUTURE_GENERATION,
    OPERATION_IDENTITY_INVALID,
    OPERATION_OLD_EPOCH,
    RESOURCE_NOT_FOUND,
    AppError,
)
from tomori.services.request_identity import (
    audit_snapshot_with_raw_request_id,
    canonical_audit_request_id,
)

MAX_GENERATION = 2**63 - 1
KIND_PATHS = {
    "confirm": "confirm",
    "cancel": "cancel",
    "regrade": "regrade",
    "dispatch": "dispatch",
    "reassign": "reassign",
    "acceptance": "acceptance",
    "review_resolve": "review-resolve",
}
_DECIMAL = re.compile(r"(?:0|[1-9][0-9]*)\Z")


def parse_decimal(value: str, *, maximum: int, minimum: int = 0) -> int:
    if len(value) > 19 or not _DECIMAL.fullmatch(value):
        raise AppError(OPERATION_IDENTITY_INVALID, "操作整数格式无效")
    number = int(value)
    if not minimum <= number <= maximum:
        raise AppError(OPERATION_IDENTITY_INVALID, "操作整数超出允许范围")
    return number


def parse_uuid(value: str) -> UUID:
    try:
        result = UUID(value)
    except (ValueError, AttributeError) as exc:
        raise AppError(OPERATION_IDENTITY_INVALID, "操作 UUID 格式无效") from exc
    if str(result) != value:
        raise AppError(OPERATION_IDENTITY_INVALID, "操作 UUID 必须采用规范的小写格式")
    return result


@dataclass(frozen=True)
class OperationIdentity:
    epoch: UUID
    owner_account_id: int
    ticket_id: int
    kind: str
    operation_id: UUID
    base_generation: int

    def __post_init__(self) -> None:
        if (
            self.kind not in KIND_PATHS
            or not 1 <= self.owner_account_id <= MAX_GENERATION
            or not 1 <= self.ticket_id <= MAX_GENERATION
            or not 0 <= self.base_generation < MAX_GENERATION
        ):
            raise AppError(OPERATION_IDENTITY_INVALID, "操作标识无效")

    @property
    def path(self) -> str:
        return f"/api/v1/tickets/{self.ticket_id}/{KIND_PATHS[self.kind]}"

    @property
    def key(self) -> str:
        value = (
            f"tomori-ticket-operation-v1:{self.epoch}:{self.owner_account_id}:"
            f"{self.ticket_id}:{self.kind}:{self.operation_id}:{self.base_generation}"
        )
        return hashlib.sha256(value.encode("ascii")).hexdigest()


async def current_epoch(session: AsyncSession) -> UUID:
    epoch = await session.scalar(select(OperationEpoch.epoch).where(OperationEpoch.id == 1))
    if epoch is None:
        raise RuntimeError("operation epoch singleton missing")
    return epoch


async def lock_ticket_fence(
    session: AsyncSession, epoch: UUID, principal: CurrentPrincipal, ticket_id: int
) -> None:
    scope = f"ticket-operation:{epoch}:{principal.account.id}:{ticket_id}"
    acquired = await session.scalar(
        text("SELECT pg_try_advisory_xact_lock(hashtextextended(:scope, 0))"),
        {"scope": scope},
    )
    if not acquired:
        raise AppError(OPERATION_BUSY, "工单操作正在执行")
    await guard_actor_write(session, principal)
    if await current_epoch(session) != epoch:
        raise AppError(
            OPERATION_OLD_EPOCH,
            "操作所属时期已结束",
            {"operation_status": "OLD_EPOCH_RESULT_UNKNOWN"},
        )


async def lock_operation(
    session: AsyncSession, identity: OperationIdentity, principal: CurrentPrincipal
) -> None:
    if identity.owner_account_id != principal.account.id:
        raise RuntimeError("operation owner differs from authenticated account")
    await lock_ticket_fence(session, identity.epoch, principal, identity.ticket_id)


async def find_success(session: AsyncSession, identity: OperationIdentity) -> AuditLog | None:
    record = await session.scalar(
        select(AuditLog)
        .execution_options(populate_existing=True)
        .where(
            AuditLog.actor_account_id == identity.owner_account_id,
            AuditLog.ticket_id == identity.ticket_id,
            AuditLog.method == "POST",
            AuditLog.path == identity.path,
            AuditLog.idempotency_key == identity.key,
            AuditLog.response_status >= 200,
            AuditLog.response_status < 300,
        )
    )
    return record


async def generation(
    session: AsyncSession, epoch: UUID, owner_account_id: int, ticket_id: int
) -> int:
    value = await session.scalar(
        select(TicketOperationFence.generation).where(
            TicketOperationFence.epoch == epoch,
            TicketOperationFence.owner_account_id == owner_account_id,
            TicketOperationFence.ticket_id == ticket_id,
        )
    )
    return value if value is not None else 0


def _require_current_generation(current: int, base: int) -> None:
    if current < base:
        raise AppError(OPERATION_FUTURE_GENERATION, "操作基准代数超出当前代数")
    if current > base:
        raise AppError(
            OPERATION_FENCED, "操作基准代数已过期", {"operation_status": "FENCED_RESULT_UNKNOWN"}
        )


async def advance_generation(session: AsyncSession, identity: OperationIdentity) -> None:
    fence = await session.get(
        TicketOperationFence,
        (identity.epoch, identity.owner_account_id, identity.ticket_id),
        populate_existing=True,
    )
    current = fence.generation if fence is not None else 0
    _require_current_generation(current, identity.base_generation)
    if fence is None:
        session.add(
            TicketOperationFence(
                epoch=identity.epoch,
                owner_account_id=identity.owner_account_id,
                ticket_id=identity.ticket_id,
                generation=current + 1,
            )
        )
    else:
        fence.generation = current + 1


async def _operation_result(
    session: AsyncSession,
    identity: OperationIdentity,
    principal: CurrentPrincipal,
    ctx: RequestContext,
    *,
    abandon: bool,
) -> dict[str, Any]:
    await lock_operation(session, identity, principal)
    audit = await find_success(session, identity)
    ticket = await session.scalar(select(FaultTicket).where(FaultTicket.id == identity.ticket_id))
    if ticket is None:
        raise AppError(RESOURCE_NOT_FOUND, "故障工单不存在")
    await check_ticket_read_access(session, ctx=ctx, principal=principal, ticket=ticket)
    if audit is not None:
        return {
            "status": "COMMITTED",
            "response_status": audit.response_status,
            "response_body": audit.response_body_json,
        }
    current = await generation(
        session, identity.epoch, identity.owner_account_id, identity.ticket_id
    )
    if current > identity.base_generation:
        return {"status": "FENCED_RESULT_UNKNOWN"}
    if current < identity.base_generation:
        raise AppError(OPERATION_FUTURE_GENERATION, "操作基准代数超出当前代数")
    if not abandon:
        return {"status": "UNKNOWN"}
    await advance_generation(session, identity)
    return {"status": "ABANDONED_SAFE"}


async def operation_result(
    session: AsyncSession,
    identity: OperationIdentity,
    principal: CurrentPrincipal,
    ctx: RequestContext,
    *,
    abandon: bool,
) -> dict[str, Any]:
    try:
        result = await _operation_result(session, identity, principal, ctx, abandon=abandon)
        await session.commit()
        return result
    except BaseException as original:
        try:
            await _await_rollback(asyncio.create_task(session.rollback()))
        except BaseException as rollback_error:
            original.add_note(f"rollback failed: {rollback_error!r}")
        raise


async def require_operation_role(
    principal: CurrentPrincipal, ctx: RequestContext, roles: tuple[str, ...]
) -> None:
    if principal.role_code not in roles:
        await audit_forbidden_attempt(
            ctx,
            account=principal.account,
            role_code=principal.role_code,
            error_code=FORBIDDEN_ROLE,
            reason=f"role {principal.role_code} not in {sorted(roles)}",
        )
        raise AppError(FORBIDDEN_ROLE, "当前角色无权执行此操作")


async def run_fenced(
    session: AsyncSession,
    identity: OperationIdentity,
    principal: CurrentPrincipal,
    ctx: RequestContext,
    *,
    payload_hash: str,
    allowed_roles: tuple[str, ...],
    handler: Callable[[AsyncSession], Awaitable[IdempotentOutcome]],
) -> JSONResponse:
    try:
        await lock_operation(session, identity, principal)
        audit = await find_success(session, identity)
        if audit is not None:
            ticket = await session.scalar(
                select(FaultTicket).where(FaultTicket.id == identity.ticket_id)
            )
            if ticket is None:
                raise AppError(RESOURCE_NOT_FOUND, "故障工单不存在")
            await check_ticket_read_access(session, ctx=ctx, principal=principal, ticket=ticket)
            response = _check_or_replay(audit, current_hash=payload_hash, request_id=ctx.request_id)
            await session.commit()
            return response
        await require_operation_role(principal, ctx, allowed_roles)
        current = await generation(
            session, identity.epoch, identity.owner_account_id, identity.ticket_id
        )
        _require_current_generation(current, identity.base_generation)
        outcome = await handler(session)
        if not 200 <= outcome.status_code < 300 or outcome.ticket_id != identity.ticket_id:
            raise RuntimeError("fenced handler must return a successful matching ticket")
        request_uuid = canonical_audit_request_id(ctx.request_id)
        session.add(
            AuditLog(
                request_id=request_uuid,
                actor_account_id=principal.account.id,
                actor_username=principal.account.username,
                actor_role_code=principal.role_code,
                action=outcome.action,
                resource_type=outcome.resource_type,
                resource_id=outcome.resource_id,
                ticket_id=outcome.ticket_id,
                method="POST",
                path=identity.path,
                request_payload=outcome.sanitized_request_payload,
                request_payload_hash=payload_hash,
                idempotency_key=identity.key,
                response_status=outcome.status_code,
                error_code=None,
                business_snapshot_json=audit_snapshot_with_raw_request_id(
                    outcome.business_snapshot_json, ctx.request_id
                ),
                response_body_json=outcome.body,
                client_ip=ctx.client_ip,
                user_agent=ctx.user_agent[:256] if ctx.user_agent else None,
            )
        )
        for extra in outcome.extra_audits:
            extra.request_id = request_uuid
            extra.business_snapshot_json = audit_snapshot_with_raw_request_id(
                extra.business_snapshot_json, ctx.request_id
            )
            extra.actor_account_id = principal.account.id
            extra.actor_username = principal.account.username
            extra.actor_role_code = principal.role_code
            extra.method = "POST"
            extra.path = identity.path
            extra.idempotency_key = None
            extra.response_status = outcome.status_code
            extra.client_ip = ctx.client_ip
            extra.user_agent = ctx.user_agent[:256] if ctx.user_agent else None
            session.add(extra)
        await advance_generation(session, identity)
        await session.flush()
        headers = {"X-Request-Id": ctx.request_id}
        if outcome.location:
            headers["Location"] = outcome.location
        response = JSONResponse(
            status_code=outcome.status_code, content=outcome.body, headers=headers
        )
        await session.commit()
        return response
    except BaseException as original:
        try:
            await _await_rollback(asyncio.create_task(session.rollback()))
        except BaseException as rollback_error:
            original.add_note(f"rollback failed: {rollback_error!r}")
        raise
