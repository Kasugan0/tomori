(
    "12 端点并发幂等执行引擎（P1-4 定案：pg_try_advisory_xact_lock"
    """ + audit_logs append-only）。

严格对齐 `docs/DESIGN.md` §3.5 与 `docs/API.md` §6.2–§6.5：
1. 校验 `Idempotency-Key` 缺失 (`400 IDEMPOTENCY_KEY_REQUIRED`) /
   格式 (`400 IDEMPOTENCY_KEY_INVALID`, `^[A-Za-z0-9_-]{8,128}$`)。
2. 计算规范化请求载荷 SHA-256（JSON 按排序键序列化；multipart 按字段+文件摘要计算，
   不因随机 multipart boundary 导致合法重试被误判 payload mismatch）。
3. 事务内快速只读查 `audit_logs` 已提交 2xx 记录 → 未命中则执行非阻塞事务级咨询锁：
   `pg_try_advisory_xact_lock(hashtextextended(actor_account_id::text || ':' || method
   || ':' || path || ':' || idempotency_key, 0))`。
4. 获锁失败立即返回 `409 IDEMPOTENCY_REQUEST_IN_PROGRESS`（不写占位行、不阻塞等待）。
5. 获锁成功后在锁内二次读取 `audit_logs`（消解 TOCTOU 竞态）；仍未命中才执行业务写操作，
   且仅在返回 2xx 时同事务向 `audit_logs` 写入唯一一行（严格 append-only：无 UPDATE）。
6. 重放命中时原样返回原状态码与响应体，并附带 `X-Idempotent-Replay: true`
   （注意：该响应头为**本项目自定义扩展，非 IETF 草案内容**，不可写成标准）。
"""
)

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from typing import Any

from fastapi.responses import JSONResponse
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from tomori.api.access import check_evidence_read_access, check_ticket_read_access
from tomori.api.deps import CurrentPrincipal, RequestContext
from tomori.models.account import Account
from tomori.models.audit_log import AuditLog
from tomori.models.fault_evidence import FaultEvidence
from tomori.models.fault_ticket import FaultTicket
from tomori.services.authorization import guard_actor_write
from tomori.services.exceptions import (
    IDEMPOTENCY_KEY_INVALID,
    IDEMPOTENCY_KEY_REQUIRED,
    IDEMPOTENCY_PAYLOAD_MISMATCH,
    IDEMPOTENCY_REQUEST_IN_PROGRESS,
    RESOURCE_NOT_FOUND,
    AppError,
)
from tomori.services.media_journal import FileJournal, join_task
from tomori.services.request_identity import (
    audit_snapshot_with_raw_request_id,
    canonical_audit_request_id,
)

_KEY_PATTERN = re.compile(r"^[A-Za-z0-9_-]{8,128}$")


@dataclass
class IdempotentOutcome:
    """业务回调执行结果，用于同一事务内一次性组装并 append-only 插入 AuditLog。"""

    status_code: int
    body: dict[str, Any]
    action: str
    resource_type: str
    resource_id: int | None = None
    ticket_id: int | None = None
    business_snapshot_json: dict[str, Any] | None = None
    sanitized_request_payload: dict[str, Any] | None = None
    location: str | None = None
    extra_audits: list[AuditLog] = field(default_factory=list)


def validate_idempotency_key(raw_key: str | None) -> str:
    """校验 `Idempotency-Key` 头存在且符合 `^[A-Za-z0-9_-]{8,128}$`。"""
    if raw_key is None or raw_key.strip() == "":
        raise AppError(
            IDEMPOTENCY_KEY_REQUIRED, "该写操作必须携带 Idempotency-Key 请求头"
        )
    key = raw_key.strip()
    if not _KEY_PATTERN.fullmatch(key):
        raise AppError(
            IDEMPOTENCY_KEY_INVALID,
            "Idempotency-Key 格式不合法（仅允许 8..128 位字母、数字、下划线或连字符）",
            {"pattern": "^[A-Za-z0-9_-]{8,128}$"},
        )
    return key


def hash_json_payload(payload: Any) -> str:
    """计算结构化请求体规范化 SHA-256（64 位小写十六进制）。"""
    canonical = json.dumps(
        payload,
        sort_keys=True,
        ensure_ascii=False,
        default=str,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def hash_multipart_payload(
    *,
    fields: dict[str, Any],
    file_digests: list[tuple[str, str, int]],
) -> str:
    """计算 multipart/form-data 的稳定规范化 SHA-256（脱离随机 HTTP boundary）。

    `file_digests` 元素为 `(filename, sha256_hex, size_bytes)`。
    """
    return hash_json_payload(
        {
            "fields": fields,
            "files": [
                {"filename": fn, "sha256": digest, "size_bytes": sz}
                for fn, digest, sz in file_digests
            ],
        }
    )


async def _find_completed_2xx_record(
    session: AsyncSession,
    *,
    actor_account_id: int,
    method: str,
    path: str,
    idempotency_key: str,
) -> AuditLog | None:
    stmt = select(AuditLog).where(
        AuditLog.actor_account_id == actor_account_id,
        AuditLog.method == method,
        AuditLog.path == path,
        AuditLog.idempotency_key == idempotency_key,
        AuditLog.response_status >= 200,
        AuditLog.response_status < 300,
    )
    return (await session.scalars(stmt)).first()


def _check_or_replay(
    existing: AuditLog,
    *,
    current_hash: str,
    request_id: str,
) -> JSONResponse:
    if existing.request_payload_hash != current_hash:
        raise AppError(
            IDEMPOTENCY_PAYLOAD_MISMATCH,
            "相同 Idempotency-Key 不得复用于不同请求载荷",
            {
                "original_payload_hash": existing.request_payload_hash,
                "current_payload_hash": current_hash,
            },
        )
    # 注意：X-Idempotent-Replay 是本项目自定义扩展响应头，非 IETF 草案标准
    return JSONResponse(
        status_code=existing.response_status,
        content=existing.response_body_json or {},
        headers={
            "X-Idempotent-Replay": "true",
            "X-Request-Id": request_id,
        },
    )


async def _authorize_replay(
    session: AsyncSession,
    existing: AuditLog,
    *,
    principal: CurrentPrincipal,
    ctx: RequestContext,
) -> None:
    """Use the current GET permissions before returning a cached response."""
    await guard_actor_write(session, principal)
    if existing.ticket_id is not None:
        ticket = await session.scalar(
            select(FaultTicket).where(FaultTicket.id == existing.ticket_id)
        )
        if ticket is None:
            raise AppError(RESOURCE_NOT_FOUND, "重放关联的工单不存在")
        await check_ticket_read_access(
            session, ctx=ctx, principal=principal, ticket=ticket
        )
        return

    body = existing.response_body_json
    evidences = body.get("evidences") if isinstance(body, dict) else None
    if not isinstance(evidences, list) or not evidences:
        raise AppError(RESOURCE_NOT_FOUND, "无法确认重放响应关联的证据")
    for item in evidences:
        evidence_id = item.get("id") if isinstance(item, dict) else None
        if (
            not isinstance(evidence_id, int)
            or isinstance(evidence_id, bool)
            or evidence_id <= 0
        ):
            raise AppError(RESOURCE_NOT_FOUND, "无法确认重放响应关联的证据")
        evidence = await session.scalar(
            select(FaultEvidence).where(FaultEvidence.id == evidence_id)
        )
        if evidence is None:
            raise AppError(RESOURCE_NOT_FOUND, "重放关联的证据不存在")
        await check_evidence_read_access(
            session, ctx=ctx, principal=principal, evidence=evidence
        )


async def _await_rollback(task: asyncio.Task[None]) -> None:
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError as cancelled:
        try:
            await join_task(task)
        except BaseException as rollback_error:
            cancelled.add_note(f"rollback failed: {rollback_error!r}")
        raise


async def _find_replay_record(
    session: AsyncSession, actor: Account, ctx: RequestContext, key: str
) -> AuditLog | None:
    existing = await _find_completed_2xx_record(
        session,
        actor_account_id=actor.id,
        method=ctx.method,
        path=ctx.path,
        idempotency_key=key,
    )
    if existing is not None:
        return existing

    acquired = await session.scalar(
        text(
            "SELECT pg_try_advisory_xact_lock("
            "hashtextextended("
            "CAST(:actor_id AS text) || ':' || :method || ':' || :path || ':' || "
            r":ikey, 0"
            ")"
            ")"
        ),
        {"actor_id": actor.id, "method": ctx.method, "path": ctx.path, "ikey": key},
    )
    if not acquired:
        raise AppError(
            IDEMPOTENCY_REQUEST_IN_PROGRESS,
            "相同幂等键的请求正在处理中，请稍后重试",
        )

    # Another transaction may have committed after the first read and before the lock.
    return await _find_completed_2xx_record(
        session,
        actor_account_id=actor.id,
        method=ctx.method,
        path=ctx.path,
        idempotency_key=key,
    )


def _outcome_response(outcome: IdempotentOutcome, request_id: str) -> JSONResponse:
    headers = {"X-Request-Id": request_id}
    if outcome.location:
        headers["Location"] = outcome.location
    return JSONResponse(
        status_code=outcome.status_code, content=outcome.body, headers=headers
    )


def _append_success_audits(
    session: AsyncSession,
    outcome: IdempotentOutcome,
    principal: CurrentPrincipal,
    ctx: RequestContext,
    *,
    method: str,
    path: str,
    key: str,
    payload_hash: str,
) -> None:
    request_uuid = canonical_audit_request_id(ctx.request_id)
    user_agent = ctx.user_agent[:256] if ctx.user_agent else None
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
            method=method,
            path=path,
            request_payload=outcome.sanitized_request_payload,
            request_payload_hash=payload_hash,
            idempotency_key=key,
            response_status=outcome.status_code,
            error_code=None,
            business_snapshot_json=audit_snapshot_with_raw_request_id(
                outcome.business_snapshot_json, ctx.request_id
            ),
            response_body_json=outcome.body,
            client_ip=ctx.client_ip,
            user_agent=user_agent,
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
        extra.method = method
        extra.path = path
        extra.idempotency_key = None  # Only the primary audit owns the replay key.
        extra.response_status = outcome.status_code
        extra.client_ip = ctx.client_ip
        extra.user_agent = user_agent
        session.add(extra)


async def run_idempotent(
    session: AsyncSession,
    *,
    actor: Account,
    actor_role_code: str,
    authenticated_token_version: int,
    method: str,
    path: str,
    idempotency_key: str | None,
    payload_hash: str,
    request_id: str,
    client_ip: str | None,
    user_agent: str | None,
    handler: Callable[[AsyncSession], Awaitable[IdempotentOutcome]],
    media_journal: FileJournal | None = None,
) -> JSONResponse:
    """Replay or execute a write and explicitly finish the current transaction."""
    principal = CurrentPrincipal(
        account=actor,
        role_code=actor_role_code,
        authenticated_token_version=authenticated_token_version,
    )
    ctx = RequestContext(
        request_id=request_id,
        method=method,
        path=path,
        client_ip=client_ip,
        user_agent=user_agent,
    )

    return await run_idempotent_request(
        session,
        principal,
        ctx,
        idempotency_key=idempotency_key,
        payload_hash=payload_hash,
        handler=handler,
        media_journal=media_journal,
    )


async def run_idempotent_request(
    session: AsyncSession,
    principal: CurrentPrincipal,
    ctx: RequestContext,
    *,
    idempotency_key: str | None,
    payload_hash: str,
    handler: Callable[[AsyncSession], Awaitable[IdempotentOutcome]],
    media_journal: FileJournal | None = None,
) -> JSONResponse:
    key = validate_idempotency_key(idempotency_key)
    ctx = replace(ctx, method=ctx.method.upper(), path=ctx.path[:256])
    rollback_task: asyncio.Task[None] | None = None
    try:
        existing = await _find_replay_record(session, principal.account, ctx, key)
        if existing is not None:
            await _authorize_replay(session, existing, principal=principal, ctx=ctx)
            response = _check_or_replay(
                existing, current_hash=payload_hash, request_id=ctx.request_id
            )
            await session.commit()
            return response

        outcome = await handler(session)
        response = _outcome_response(outcome, ctx.request_id)
        if 200 <= outcome.status_code < 300:
            _append_success_audits(
                session,
                outcome,
                principal,
                ctx,
                method=ctx.method,
                path=ctx.path,
                key=key,
                payload_hash=payload_hash,
            )
            await session.flush()
            if media_journal is None:
                await session.commit()
            else:
                await media_journal.commit(session)
        elif media_journal is None:
            rollback_task = asyncio.create_task(session.rollback())
            await _await_rollback(rollback_task)
        else:
            await media_journal.rollback_and_cleanup(session)
        return response
    except BaseException as original:
        try:
            if media_journal is not None:
                await media_journal.rollback_and_cleanup(session)
            elif rollback_task is None:
                await _await_rollback(asyncio.create_task(session.rollback()))
        except BaseException as cleanup_error:
            original.add_note(f"rollback or media cleanup failed: {cleanup_error!r}")
        raise
