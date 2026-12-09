"""FastAPI preflight for the seven fenced ticket writes."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal, TypedDict

from fastapi import Depends, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from tomori.api.deps import (
    CurrentPrincipal,
    RequestContext,
    get_current_principal,
    get_request_context,
    require_operation_role,
)
from tomori.api.errors import error_responses
from tomori.api.operation_fence import (
    KIND_PATHS,
    MAX_GENERATION,
    OperationIdentity,
    current_epoch,
    find_success,
    parse_decimal,
    parse_uuid,
)
from tomori.db.session import get_session
from tomori.services.exceptions import OPERATION_IDENTITY_INVALID, AppError

_VERSION_HEADER = "X-Operation-Version"
_EPOCH_HEADER = "X-Operation-Epoch"
_OPERATION_ID_HEADER = "X-Operation-Id"
_GENERATION_HEADER = "X-Operation-Generation"
_KEY_HEADER = "Idempotency-Key"
_UUID_SCHEMA: dict[str, Any] = {
    "type": "string",
    "format": "uuid",
    "pattern": "^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
}
_GENERATION_SCHEMA: dict[str, Any] = {
    "type": "string",
    "pattern": "^(0|[1-9][0-9]*)$",
    "maxLength": 19,
    "description": f"十进制整数，范围 0 至 {MAX_GENERATION - 1}。",
}
_VERSION_SCHEMA = {"type": "string", "const": "1"}


def _parameters(location: str, schemas: dict[str, Any]) -> dict[str, Any]:
    return {
        "parameters": [
            {"in": location, "name": name, "required": True, "schema": schema}
            for name, schema in schemas.items()
        ]
    }


OPERATION_WRITE_OPENAPI = _parameters(
    "header",
    {
        _VERSION_HEADER: _VERSION_SCHEMA,
        _EPOCH_HEADER: _UUID_SCHEMA,
        _OPERATION_ID_HEADER: _UUID_SCHEMA,
        _GENERATION_HEADER: _GENERATION_SCHEMA,
        _KEY_HEADER: {
            "type": "string",
            "pattern": "^[0-9a-f]{64}$",
            "description": (
                "对以下 ASCII 文本计算 SHA-256 小写十六进制摘要："
                "tomori-ticket-operation-v1:{epoch}:{owner_account_id}:{ticket_id}:"
                "{kind}:{operation_id}:{base_generation}"
            ),
        },
    },
)


class OperationQuery(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    version: int = Field(json_schema_extra={"const": 1})
    epoch: str = Field(json_schema_extra=_UUID_SCHEMA)
    kind: str = Field(json_schema_extra={"enum": list(KIND_PATHS)})
    base_generation: str = Field(json_schema_extra=_GENERATION_SCHEMA)


_OPERATION_BODY_SCHEMA = OperationQuery.model_json_schema()
OPERATION_QUERY_OPENAPI = _parameters(
    "query",
    {
        **_OPERATION_BODY_SCHEMA["properties"],
        "version": _VERSION_SCHEMA,
    },
)
OPERATION_ABANDON_OPENAPI = {
    "requestBody": {
        "required": True,
        "content": {"application/json": {"schema": _OPERATION_BODY_SCHEMA}},
    }
}
OPERATION_ERRORS = error_responses(400, 404, 409, 422)
NO_STORE = "no-store"
NO_STORE_RESPONSE: dict[int | str, dict[str, Any]] = {
    200: {
        "headers": {"Cache-Control": {"schema": {"type": "string", "const": NO_STORE}}}
    }
}


class OperationFenceOut(TypedDict):
    version: Literal[1]
    epoch: str
    generation: str


class OperationStatus[Status](TypedDict):
    status: Status


class CommittedOperation(TypedDict):
    status: Literal["COMMITTED"]
    response_status: int
    response_body: dict[str, Any] | None


type QueryResult = (
    CommittedOperation
    | OperationStatus[Literal["FENCED_RESULT_UNKNOWN"]]
    | OperationStatus[Literal["UNKNOWN"]]
)
type AbandonResult = (
    CommittedOperation
    | OperationStatus[Literal["FENCED_RESULT_UNKNOWN"]]
    | OperationStatus[Literal["ABANDONED_SAFE"]]
)


@dataclass(frozen=True)
class OperationRequest:
    principal: CurrentPrincipal
    identity: OperationIdentity
    allowed_roles: tuple[str, ...]


def parse_operation_request(
    request: Request, principal: CurrentPrincipal, kind: str
) -> OperationIdentity:
    headers = request.headers
    if headers.get(_VERSION_HEADER) != "1":
        raise AppError(OPERATION_IDENTITY_INVALID, "操作版本无效")
    epoch = parse_uuid(headers.get(_EPOCH_HEADER, ""))
    operation_id = parse_uuid(headers.get(_OPERATION_ID_HEADER, ""))
    base = parse_decimal(
        headers.get(_GENERATION_HEADER, ""), maximum=MAX_GENERATION - 1
    )
    ticket = parse_decimal(
        str(request.path_params.get("ticket_id", "")), minimum=1, maximum=MAX_GENERATION
    )
    identity = OperationIdentity(
        epoch, principal.account.id, ticket, kind, operation_id, base
    )
    if headers.get(_KEY_HEADER) != identity.key:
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
            candidate = (
                await find_success(session, identity)
                if epoch == identity.epoch
                else None
            )
            if candidate is None:
                await require_operation_role(principal, ctx, roles)
        return OperationRequest(principal, identity, roles)

    return check
