"""Shared transition guards and audit entry construction."""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from datetime import datetime
from typing import Any, Final

from tomori.models.audit_log import AuditLog
from tomori.models.fault_ticket import FaultTicket
from tomori.services.exceptions import INVALID_STATE_TRANSITION, AppError
from tomori.services.request_identity import (
    audit_snapshot_with_raw_request_id,
    canonical_audit_request_id,
)

_AUDIT_METHODS: Final[frozenset[str]] = frozenset(
    {"GET", "POST", "PUT", "PATCH", "DELETE"}
)


def allowed_from_map(transitions: Mapping[str, frozenset[str]]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for src, targets in transitions.items():
        for dst in targets:
            out.setdefault(dst, []).append(src)
    for vals in out.values():
        vals.sort()
    return out


def assert_transition(
    *,
    entity: str,
    from_status: str,
    to_status: str,
    transitions: Mapping[str, frozenset[str]],
    allowed_from_map: Mapping[str, list[str]],
) -> None:
    allowed_targets = transitions.get(from_status, frozenset())
    if to_status not in allowed_targets:
        raise AppError(
            INVALID_STATE_TRANSITION,
            f"{entity} 不允许从 {from_status} 转移至 {to_status}",
            {
                "entity": entity,
                "from_status": from_status,
                "to_status": to_status,
                "allowed_to": sorted(allowed_targets),
                "allowed_from": list(allowed_from_map.get(to_status, [])),
            },
        )


def get_ticket_location(
    ticket: FaultTicket | None,
    ticket_id: int | None,
    region_id: int | None,
) -> tuple[int, int]:
    """Resolve the ticket and region for a child record."""
    if ticket is not None:
        ticket_id, region_id = ticket.id, ticket.region_id
    if ticket_id is None or region_id is None:
        raise ValueError("ticket or (ticket_id and region_id) must be provided")
    return ticket_id, region_id


def json_safe(value: Any) -> Any:
    """把审计快照中的 `datetime` / `Decimal` / `UUID` / 嵌套容器

    递归转为 JSONB 可序列化值。

    `audit_logs.business_snapshot_json` 是 PG `JSONB`，psycopg 用标准 `json.dumps`
    序列化参数；直接塞入 `datetime` 会在 flush 瞬间抛 `TypeError`，因此统一在审计唯一
    入口做净化，避免每个业务调用点各自记得转字符串。
    """
    if isinstance(value, dict):
        return {str(k): json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [json_safe(v) for v in value]
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def build_audit_entry(
    *,
    action: str,
    resource_type: str,
    resource_id: int | None,
    ticket_id: int | None,
    actor_account_id: int | None = None,
    actor_username: str | None = None,
    actor_role_code: str | None = None,
    method: str = "POST",
    path: str = "/internal",
    response_status: int = 200,
    request_id: str | uuid.UUID | None = None,
    idempotency_key: str | None = None,
    request_payload: dict[str, Any] | None = None,
    request_payload_hash: str | None = None,
    response_body_json: dict[str, Any] | None = None,
    error_code: str | None = None,
    client_ip: str | None = None,
    user_agent: str | None = None,
    snapshot: dict[str, Any] | None = None,
    audit_meta: Mapping[str, Any] | None = None,
) -> AuditLog:
    """构造待写审计对象（严格 append-only，支持幂等包装器在 flush 前绑定幂等列）。"""
    meta = audit_meta or {}
    meta_request_id = meta.get("request_id")
    raw_request_id = meta_request_id if isinstance(meta_request_id, str) else None
    if isinstance(request_id, str):
        raw_request_id = request_id

    if raw_request_id is not None:
        resolved_req_id = canonical_audit_request_id(raw_request_id)
    elif isinstance(request_id, uuid.UUID):
        resolved_req_id = request_id
    else:
        resolved_req_id = uuid.uuid4()

    raw_method = str(meta.get("method", method)).upper()
    resolved_method = raw_method if raw_method in _AUDIT_METHODS else "POST"
    resolved_path = str(meta.get("path", path))[:256]
    resolved_status = int(meta.get("response_status", response_status))
    resolved_error_code = error_code or meta.get("error_code")
    if resolved_status >= 400 and not resolved_error_code:
        resolved_error_code = "ERROR"
    raw_ua = user_agent if user_agent is not None else meta.get("user_agent")
    eff_payload = (
        request_payload if request_payload is not None else meta.get("request_payload")
    )
    eff_resp_body = (
        response_body_json
        if response_body_json is not None
        else meta.get("response_body_json")
    )

    return AuditLog(
        request_id=resolved_req_id,
        actor_account_id=(
            actor_account_id
            if actor_account_id is not None
            else meta.get("actor_account_id")
        ),
        actor_username=(
            actor_username if actor_username is not None else meta.get("actor_username")
        ),
        actor_role_code=(
            actor_role_code
            if actor_role_code is not None
            else meta.get("actor_role_code")
        ),
        action=action,
        resource_type=resource_type,
        resource_id=resource_id,
        ticket_id=ticket_id,
        method=resolved_method,
        path=resolved_path,
        request_payload=json_safe(eff_payload) if eff_payload is not None else None,
        request_payload_hash=(
            request_payload_hash
            if request_payload_hash is not None
            else meta.get("request_payload_hash")
        ),
        idempotency_key=(
            idempotency_key
            if idempotency_key is not None
            else meta.get("idempotency_key")
        ),
        response_status=resolved_status,
        error_code=resolved_error_code,
        business_snapshot_json=(
            json_safe(audit_snapshot_with_raw_request_id(snapshot, raw_request_id))
            if snapshot is not None or raw_request_id is not None
            else None
        ),
        response_body_json=json_safe(eff_resp_body)
        if eff_resp_body is not None
        else None,
        client_ip=client_ip if client_ip is not None else meta.get("client_ip"),
        user_agent=str(raw_ua)[:256] if raw_ua else None,
    )
