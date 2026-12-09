"""认证、密码哈希（pwdlib Argon2）、JWT（PyJWT HS256）、授权范围查询与独立审计辅助。

严格遵循 `docs/DESIGN.md` §1.2 / §3.2 与 `docs/API.md` §1.2 / §2.1：
- 无状态 JWT：载荷含 `sub` (str(account_id)), `tv` (token_version), `role`, `exp`。
- 403 / 401 审计 (`FORBIDDEN_ACCESS_DENIED` / `LOGIN_FAILED`) 通过独立短事务提交，
  确保即使业务事务回滚也能真实持久化到 `audit_logs`。
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import jwt
from pwdlib import PasswordHash
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tomori.db.session import get_async_sessionmaker
from tomori.models.account import Account
from tomori.models.account_role import AccountRole
from tomori.models.audit_log import AuditLog
from tomori.models.maintenance_region import MaintenanceRegion
from tomori.models.role import Role
from tomori.models.scope_authorization import ScopeAuthorization
from tomori.services.exceptions import (
    INVALID_CREDENTIALS,
    TOKEN_EXPIRED,
    TOKEN_INVALID,
    AppError,
)
from tomori.services.request_identity import (
    audit_snapshot_with_raw_request_id,
    canonical_audit_request_id,
)
from tomori.settings import Settings, get_settings

_PASSWORD_HASHER = PasswordHash.recommended()
_DUMMY_PASSWORD_HASH = _PASSWORD_HASHER.hash("tomori-login-dummy")
_DemoRoleCode = Literal["ADMIN", "INSPECTOR", "TECHNICIAN"]


def hash_password(plain: str) -> str:
    """使用 pwdlib[argon2] 计算密码哈希。"""
    return _PASSWORD_HASHER.hash(plain)


def verify_password(plain: str, hashed: str) -> bool:
    """校验明文与 Argon2 哈希；格式非法时安全返回 False。"""
    try:
        return _PASSWORD_HASHER.verify(plain, hashed)
    except Exception:
        return False


def resolve_demo_role_passwords(
    *,
    settings: Settings | None = None,
    required_roles: Sequence[_DemoRoleCode] = ("ADMIN", "INSPECTOR", "TECHNICIAN"),
) -> dict[_DemoRoleCode, str]:
    cfg = settings if settings is not None else get_settings()
    role_sources: dict[_DemoRoleCode, tuple[str, str]] = {
        "ADMIN": ("DEMO_ADMIN_PASSWORD", cfg.demo_admin_password),
        "INSPECTOR": ("DEMO_INSPECTOR_PASSWORD", cfg.demo_inspector_password),
        "TECHNICIAN": ("DEMO_TECHNICIAN_PASSWORD", cfg.demo_technician_password),
    }
    missing_keys: list[str] = []
    resolved: dict[_DemoRoleCode, str] = {}
    for role_code in required_roles:
        cfg_key, raw_secret = role_sources[role_code]
        if not raw_secret or not raw_secret.strip():
            missing_keys.append(cfg_key)
        else:
            resolved[role_code] = raw_secret
    if missing_keys:
        joined = ", ".join(missing_keys)
        raise RuntimeError(
            f"演示种子缺少非空初始口令配置: {joined}"
            "（请在 config/application.example.yml、"
            "config/application.yml、src/backend/.env 或环境变量中提供）"
        )
    return resolved


async def get_account_role_code(session: AsyncSession, account_id: int) -> str | None:
    """读取账号唯一角色编码 (`ADMIN` / `INSPECTOR` / `TECHNICIAN`)。"""
    stmt = (
        select(Role.code)
        .join(AccountRole, AccountRole.role_id == Role.id)
        .where(AccountRole.account_id == account_id)
    )
    return (await session.scalars(stmt)).first()


async def list_active_scopes(
    session: AsyncSession,
    account_id: int,
    *,
    at: datetime | None = None,
) -> list[tuple[ScopeAuthorization, str, str]]:
    """返回账号当前有效的全部区域授权及对应区域 code/name。"""
    now = at or datetime.now(UTC)
    stmt = (
        select(
            ScopeAuthorization, MaintenanceRegion.region_code, MaintenanceRegion.name
        )
        .join(MaintenanceRegion, MaintenanceRegion.id == ScopeAuthorization.region_id)
        .where(
            ScopeAuthorization.account_id == account_id,
            ScopeAuthorization.is_active.is_(True),
            ScopeAuthorization.valid_from <= now,
            (ScopeAuthorization.valid_to.is_(None))
            | (ScopeAuthorization.valid_to > now),
        )
        .order_by(ScopeAuthorization.id.asc())
    )
    rows = (await session.execute(stmt)).all()
    return [(row[0], row[1], row[2]) for row in rows]


async def get_authorized_region_ids(
    session: AsyncSession,
    account_id: int,
    *,
    scope_type: str | None = None,
    scope_types: Collection[str] | None = None,
    at: datetime | None = None,
) -> set[int]:
    """查询操作人当前有效授权的全部 region_id 集合。

    `scope_type` 单类型精确匹配；`scope_types` 多类型任一命中
    （如 `{"INSPECT","MANAGE"}`）。
    """
    now = at or datetime.now(UTC)
    stmt = select(ScopeAuthorization.region_id).where(
        ScopeAuthorization.account_id == account_id,
        ScopeAuthorization.is_active.is_(True),
        ScopeAuthorization.valid_from <= now,
        (ScopeAuthorization.valid_to.is_(None)) | (ScopeAuthorization.valid_to > now),
    )
    if scope_type is not None:
        stmt = stmt.where(ScopeAuthorization.scope_type == scope_type)
    if scope_types is not None:
        stmt = stmt.where(ScopeAuthorization.scope_type.in_(tuple(scope_types)))
    ids = (await session.scalars(stmt)).all()
    return set(ids)


async def has_valid_region_scope(
    session: AsyncSession,
    *,
    account_id: int,
    region_id: int,
    scope_type: str,
    at: datetime | None = None,
) -> ScopeAuthorization | None:
    """检查指定区域的有效授权，返回授权行或 None。"""
    now = at or datetime.now(UTC)
    stmt = select(ScopeAuthorization).where(
        ScopeAuthorization.account_id == account_id,
        ScopeAuthorization.region_id == region_id,
        ScopeAuthorization.scope_type == scope_type,
        ScopeAuthorization.is_active.is_(True),
        ScopeAuthorization.valid_from <= now,
        (ScopeAuthorization.valid_to.is_(None)) | (ScopeAuthorization.valid_to > now),
    )
    return (await session.scalars(stmt)).first()


def create_access_token(
    *,
    account_id: int,
    token_version: int,
    role_code: str,
    expires_delta: timedelta | None = None,
) -> tuple[str, int]:
    """签发 HS256 JWT，返回 `(access_token, expires_in_seconds)`。"""
    settings = get_settings()
    ttl = expires_delta or timedelta(minutes=settings.jwt_access_token_expire_minutes)
    now = datetime.now(UTC)
    exp = now + ttl
    payload: dict[str, Any] = {
        "sub": str(account_id),  # RFC 7519 + PyJWT 2.x 强制 sub 为字符串
        "tv": token_version,
        "role": role_code,
        "iat": int(now.timestamp()),
        "exp": int(exp.timestamp()),
    }
    token = jwt.encode(
        payload, settings.jwt_secret_key, algorithm=settings.jwt_algorithm
    )
    return token, int(ttl.total_seconds())


def decode_access_token(token: str) -> dict[str, Any]:
    settings = get_settings()
    try:
        decoded = jwt.decode(
            token,
            settings.jwt_secret_key,
            algorithms=[settings.jwt_algorithm],
            options={"require": ["sub", "tv", "role", "exp"]},
        )
    except jwt.ExpiredSignatureError as exc:
        raise AppError(TOKEN_EXPIRED, "登录凭证已过期，请重新登录") from exc
    except jwt.InvalidTokenError as exc:
        raise AppError(TOKEN_INVALID, "登录凭证无效或已损坏") from exc

    if not isinstance(decoded.get("sub"), str) or not decoded["sub"].isdigit():
        raise AppError(TOKEN_INVALID, "登录凭证主体标识格式无效")
    if not isinstance(decoded.get("tv"), int):
        raise AppError(TOKEN_INVALID, "登录凭证版本声明无效")
    return dict(decoded)


async def record_audit_independently(
    *,
    request_id: str,
    actor_account_id: int | None,
    actor_username: str | None,
    actor_role_code: str | None,
    action: str,
    resource_type: str,
    resource_id: int | None = None,
    ticket_id: int | None = None,
    method: str,
    path: str,
    response_status: int,
    error_code: str | None = None,
    request_payload: dict[str, Any] | None = None,
    business_snapshot_json: dict[str, Any] | None = None,
    client_ip: str | None = None,
    user_agent: str | None = None,
) -> None:
    """使用独立短事务写入审计记录，保证外层业务事务回滚或抛出 401/403 时审计不丢失。"""
    factory = get_async_sessionmaker()
    async with factory() as audit_session, audit_session.begin():
        row = AuditLog(
            request_id=canonical_audit_request_id(request_id),
            actor_account_id=actor_account_id,
            actor_username=actor_username,
            actor_role_code=actor_role_code,
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            ticket_id=ticket_id,
            method=method.upper(),
            path=path[:256],
            request_payload=request_payload,
            request_payload_hash=None,
            idempotency_key=None,
            response_status=response_status,
            error_code=error_code,
            business_snapshot_json=audit_snapshot_with_raw_request_id(
                business_snapshot_json, request_id
            ),
            response_body_json=None,
            client_ip=client_ip,
            user_agent=user_agent[:256] if user_agent else None,
        )
        audit_session.add(row)


async def authenticate_account(
    session: AsyncSession,
    *,
    username: str,
    secret: str,
) -> tuple[Account, str]:
    account = await session.scalar(
        select(Account)
        .where(Account.username == username)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    )
    password_hash = (
        account.password_hash if account is not None else _DUMMY_PASSWORD_HASH
    )
    valid = verify_password(secret, password_hash)
    if account is None or not valid:
        raise AppError(INVALID_CREDENTIALS, "用户名或密码错误")

    if account.status != "ACTIVE":
        from tomori.services.exceptions import ACCOUNT_DISABLED

        raise AppError(ACCOUNT_DISABLED, "当前账号已停用或锁定，请联系运维管理员")

    role_code = await get_account_role_code(session, account.id)
    if role_code is None:
        raise AppError(INVALID_CREDENTIALS, "用户名或密码错误")

    account.last_login_at = datetime.now(UTC)
    await session.flush()
    return account, role_code
