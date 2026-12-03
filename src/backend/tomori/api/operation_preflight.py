"""FastAPI preflight for the seven fenced ticket writes."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from fastapi import Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from tomori.api.deps import (
    CurrentPrincipal,
    RequestContext,
    get_current_principal,
    get_request_context,
)
from tomori.api.operation_fence import (
    MAX_GENERATION,
    OperationIdentity,
    current_epoch,
    find_success,
    parse_decimal,
    parse_uuid,
    require_operation_role,
)
from tomori.db.session import get_session
from tomori.services.exceptions import OPERATION_IDENTITY_INVALID, AppError


@dataclass(frozen=True)
class OperationRequest:
    principal: CurrentPrincipal
    identity: OperationIdentity
    allowed_roles: tuple[str, ...]


def parse_operation_request(
    request: Request, principal: CurrentPrincipal, kind: str
) -> OperationIdentity:
    headers = request.headers
    if headers.get("X-Operation-Version") != "1":
        raise AppError(OPERATION_IDENTITY_INVALID, "操作版本无效")
    epoch = parse_uuid(headers.get("X-Operation-Epoch", ""))
    operation_id = parse_uuid(headers.get("X-Operation-Id", ""))
    base = parse_decimal(headers.get("X-Operation-Generation", ""), maximum=MAX_GENERATION - 1)
    ticket = parse_decimal(
        str(request.path_params.get("ticket_id", "")), minimum=1, maximum=MAX_GENERATION
    )
    identity = OperationIdentity(epoch, principal.account.id, ticket, kind, operation_id, base)
    if headers.get("Idempotency-Key") != identity.key:
        raise AppError(OPERATION_IDENTITY_INVALID, "操作标识无效")
    return identity


def operation_preflight(
    kind: str, roles: tuple[str, ...]
) -> Callable[..., Awaitable[OperationRequest]]:
    async def check(
        request: Request,
        principal: CurrentPrincipal = Depends(get_current_principal),  # noqa: B008
        session: AsyncSession = Depends(get_session),  # noqa: B008
        ctx: RequestContext = Depends(get_request_context),  # noqa: B008
    ) -> OperationRequest:
        try:
            identity = parse_operation_request(request, principal, kind)
        except AppError:
            await require_operation_role(principal, ctx, roles)
            raise
        if principal.role_code not in roles:
            epoch = await current_epoch(session)
            candidate = await find_success(session, identity) if epoch == identity.epoch else None
            if candidate is None:
                await require_operation_role(principal, ctx, roles)
        return OperationRequest(principal, identity, roles)

    return check
