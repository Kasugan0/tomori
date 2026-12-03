"""认证、密码哈希（pwdlib Argon2）、JWT（PyJWT HS256）、授权范围查询与独立审计辅助。

严格遵循 `docs/DESIGN.md` §1.2 / §3.2 与 `docs/API.md` §1.2 / §2.1：
- 无状态 JWT：载荷含 `sub` (str(account_id)), `tv` (token_version), `role`, `exp`。
- 403 / 401 审计 (`FORBIDDEN_ACCESS_DENIED` / `LOGIN_FAILED`) 通过独立短事务提交，
  确保即使业务事务回滚也能真实持久化到 `audit_logs`。
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Collection, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

import jwt
from pwdlib import PasswordHash
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from tomori.db.session import get_async_sessionmaker
from tomori.db.types import ensure_utc
from tomori.models.account import Account
from tomori.models.account_role import AccountRole
from tomori.models.audit_log import AuditLog
from tomori.models.facility_asset import FacilityAsset
from tomori.models.lighting_point import LightingPoint
from tomori.models.maintenance_region import MaintenanceRegion
from tomori.models.role import Role
from tomori.models.scope_authorization import ScopeAuthorization
from tomori.services.exceptions import (
    INVALID_CREDENTIALS,
    TOKEN_EXPIRED,
    TOKEN_INVALID,
    AppError,
)
from tomori.services.media_journal import join_task
from tomori.services.request_identity import (
    audit_snapshot_with_raw_request_id,
    canonical_audit_request_id,
)
from tomori.services.scope_locks import ScopeLocks
from tomori.settings import Settings, get_settings

_PASSWORD_HASHER = PasswordHash.recommended()


def hash_password(plain: str) -> str:
    """使用 pwdlib[argon2] 计算密码哈希。"""
    return _PASSWORD_HASHER.hash(plain)


def verify_password(plain: str, hashed: str) -> bool:
    """校验明文与 Argon2 哈希；格式非法时安全返回 False。"""
    try:
        return _PASSWORD_HASHER.verify(plain, hashed)
    except Exception:
        return False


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
    token = jwt.encode(payload, settings.jwt_secret_key, algorithm=settings.jwt_algorithm)
    return token, int(ttl.total_seconds())


def decode_access_token(token: str) -> dict[str, Any]:
    """解码并验证 JWT 签名、过期时间与必填声明，失败映射为 401 TOKEN_EXPIRED / TOKEN_INVALID。"""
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
        select(ScopeAuthorization, MaintenanceRegion.region_code, MaintenanceRegion.name)
        .join(MaintenanceRegion, MaintenanceRegion.id == ScopeAuthorization.region_id)
        .where(
            ScopeAuthorization.account_id == account_id,
            ScopeAuthorization.is_active.is_(True),
            ScopeAuthorization.valid_from <= now,
            (ScopeAuthorization.valid_to.is_(None)) | (ScopeAuthorization.valid_to > now),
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

    `scope_type` 单类型精确匹配；`scope_types` 多类型任一命中（如 `{"INSPECT","MANAGE"}`）。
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
    """检查账号在指定区域于此刻是否具备对应 scope_type 有效授权，返回授权行或 None。"""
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
    """校验用户名密码，返回 `(Account, role_code)`；失败一律抛 401 INVALID_CREDENTIALS。"""
    account = await session.scalar(
        select(Account)
        .where(Account.username == username)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    )
    if account is None or not verify_password(secret, account.password_hash):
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


_DEMO_SEED_ADVISORY_LOCK_KEY: int = 0x544F4D4F_52495344


def _record_demo_entity(
    session: AsyncSession, resource_type: str, resource_id: int, natural_key: str
) -> None:
    session.add(
        AuditLog(
            request_id=uuid.uuid4(),
            action="DEMO_SEED_ENTITY_CREATED",
            resource_type=resource_type,
            resource_id=resource_id,
            method="POST",
            path="/internal/demo-seed",
            response_status=201,
            business_snapshot_json={"version": 1, "natural_key": natural_key},
        )
    )


async def _is_demo_entity(
    session: AsyncSession, resource_type: str, resource_id: int, natural_key: str
) -> bool:
    marker = await session.scalar(
        select(AuditLog.id)
        .where(
            AuditLog.action == "DEMO_SEED_ENTITY_CREATED",
            AuditLog.resource_type == resource_type,
            AuditLog.resource_id == resource_id,
            AuditLog.method == "POST",
            AuditLog.path == "/internal/demo-seed",
            AuditLog.business_snapshot_json == {"version": 1, "natural_key": natural_key},
        )
        .limit(1)
    )
    return marker is not None


async def _require_demo_entity(
    session: AsyncSession, resource_type: str, resource_id: int, natural_key: str, *, active: bool
) -> None:
    if not active:
        raise RuntimeError(f"演示实体已停用: {natural_key}")
    if not await _is_demo_entity(session, resource_type, resource_id, natural_key):
        raise RuntimeError(f"演示实体来源无法确认，拒绝复用: {natural_key}")


async def _ensure_demo_scope(
    session: AsyncSession,
    *,
    account: Account,
    region: MaintenanceRegion,
    scope_type: str,
    scope_locks: ScopeLocks,
    valid_from: datetime,
    now: datetime,
    admin_id: int,
    remark: str,
    new_account_ids: set[int],
    new_region_ids: set[int],
) -> tuple[ScopeAuthorization, bool]:
    if account.id not in new_account_ids and region.id not in new_region_ids:
        key = (account.id, region.id, scope_type)
        scope_locks.require(key, "exclusive")
        active = await scope_locks.valid_scope(key)
        label = f"{account.username}/{region.region_code}/{scope_type}"
        if active is not None:
            if ensure_utc(active.valid_from) > now or (
                active.valid_to is not None and ensure_utc(active.valid_to) <= now
            ):
                raise RuntimeError(f"演示授权不在有效期内: {label}")
            return active, False
        was_granted = await session.scalar(
            select(ScopeAuthorization.is_active)
            .where(
                ScopeAuthorization.account_id == account.id,
                ScopeAuthorization.region_id == region.id,
                ScopeAuthorization.scope_type == scope_type,
            )
            .order_by(ScopeAuthorization.is_active.desc())
            .limit(1)
        )
        if was_granted is True:
            raise RuntimeError(f"演示授权不在有效期内: {label}")
        if was_granted is False:
            raise RuntimeError(f"演示授权已撤销: {label}")
        raise RuntimeError(f"演示授权缺失，拒绝自动补权: {label}")
    if not await _is_demo_entity(
        session, "ACCOUNT", account.id, account.username
    ) or not await _is_demo_entity(session, "MAINTENANCE_REGION", region.id, region.region_code):
        raise RuntimeError(
            f"演示实体来源无法确认，拒绝授权: {account.username}/{region.region_code}"
        )
    # At least one endpoint was inserted here and remains invisible to other transactions.
    scope = ScopeAuthorization(
        account_id=account.id,
        region_id=region.id,
        scope_type=scope_type,
        valid_from=valid_from,
        is_active=True,
        granted_by_account_id=admin_id,
        remark=remark,
    )
    session.add(scope)
    await session.flush()
    return scope, True


_DemoRoleCode = Literal["ADMIN", "INSPECTOR", "TECHNICIAN"]


def resolve_demo_role_passwords(
    *,
    settings: Settings | None = None,
    required_roles: Sequence[_DemoRoleCode] = ("ADMIN", "INSPECTOR", "TECHNICIAN"),
) -> dict[_DemoRoleCode, str]:
    """读取演示账号角色口令；任一所需口令缺失或空白时立即抛 RuntimeError（Fail-fast）。"""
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
            f"演示种子缺少非空初始口令配置: {joined}（请在 config/application.example.yml、"
            "config/application.yml、src/backend/.env 或环境变量中提供）"
        )
    return resolved


async def seed_demo_data(
    session: AsyncSession,
    *,
    include_scenarios: bool | None = None,
    profile: Literal["basic", "rich"] | None = None,
    upload_dir: Path | None = None,
    demo_assets_dir: Path | None = None,
    now: datetime | None = None,
) -> dict[str, int]:
    """幂等写入本地演示/E2E 初始化账号、角色、区域、授权、照明点位与设施资产。

    - 在同一 PostgreSQL 事务中串行化种子任务，并按账号、容量、范围的顺序加锁。
    - 账号和区域必须具有应用层来源标记，无标记的历史实体不会被自动认领。
      仅为本次新建账号授予角色；仅为本次至少一端新建的账号/区域补授权；撤销或过期授权会拒绝继续。
    - 账号密码均由 pwdlib[argon2] 加密存储。
    - 在非 `production`、非 `test` 环境下默认追加真实图片演示场景（`seed_demo_scenarios`，
      默认遵循 `settings.seed_demo_profile` 即 `rich`）；`APP_ENV=test` 默认保持空工单基线，
      也可由 `include_scenarios=True` 或显式 `profile="basic"|"rich"` 开启。
    """
    from tomori.services.demo_seed import normalize_demo_profile

    settings = get_settings()
    demo_passwords = resolve_demo_role_passwords(settings=settings)
    should_seed_scenarios = include_scenarios is True or (
        include_scenarios is None
        and (profile is not None or settings.app_env.strip().lower() not in {"test", "production"})
    )
    effective_profile = (
        normalize_demo_profile(profile if profile is not None else settings.seed_demo_profile)
        if should_seed_scenarios
        else None
    )
    if session.in_nested_transaction():
        raise RuntimeError("演示种子需要外层事务")

    try:
        timeout_row = await session.execute(
            text(
                "SELECT current_setting('lock_timeout'), setting FROM pg_settings "
                "WHERE name = 'lock_timeout'"
            )
        )
        previous_timeout, timeout_ms = timeout_row.one()
        should_cap_timeout = int(timeout_ms) == 0 or int(timeout_ms) > 5000
        if should_cap_timeout:
            await session.execute(text("SET LOCAL lock_timeout = '5s'"))
        await session.execute(
            text("SELECT pg_advisory_xact_lock(:lock_key)"),
            {"lock_key": _DEMO_SEED_ADVISORY_LOCK_KEY},
        )
        counts = await _seed_demo_data_in_transaction(
            session,
            demo_passwords=demo_passwords,
            profile=effective_profile,
            upload_dir=upload_dir,
            demo_assets_dir=demo_assets_dir,
            now=now,
        )
        if should_cap_timeout:
            await session.execute(
                text("SELECT set_config('lock_timeout', :previous_timeout, true)"),
                {"previous_timeout": previous_timeout},
            )
        return counts
    except BaseException as error:
        if session.in_transaction():
            try:
                await join_task(asyncio.create_task(session.rollback()))
            except BaseException as rollback_error:
                raise error from rollback_error
        raise


async def _seed_demo_data_in_transaction(
    session: AsyncSession,
    *,
    demo_passwords: dict[_DemoRoleCode, str],
    profile: Literal["basic", "rich"] | None,
    upload_dir: Path | None,
    demo_assets_dir: Path | None,
    now: datetime | None,
) -> dict[str, int]:
    from tomori.services.demo_seed import _lock_demo_manifest, seed_demo_scenarios

    base_now = ensure_utc(now or datetime.now(UTC))
    scope_valid_from = base_now - timedelta(days=30)
    demo_accounts: Sequence[tuple[str, str, str, _DemoRoleCode, list[str]]] = (
        ("admin", demo_passwords["ADMIN"], "系统运维管理员", "ADMIN", []),
        ("inspector1", demo_passwords["INSPECTOR"], "巡查员李明", "INSPECTOR", []),
        (
            "tech1",
            demo_passwords["TECHNICIAN"],
            "维修员张伟",
            "TECHNICIAN",
            ["LAMP_OUT", "FIXTURE_DAMAGED", "ELECTRIC_HAZARD"],
        ),
        (
            "tech2",
            demo_passwords["TECHNICIAN"],
            "维修员王强",
            "TECHNICIAN",
            ["OCCLUDED", "FLICKERING", "LAMP_OUT"],
        ),
    )

    scope_specs: tuple[tuple[str, str, str], ...] = (
        ("inspector1", "ZZ-JS-01", "INSPECT"),
        ("tech1", "ZZ-JS-01", "REPAIR"),
        ("tech2", "ZZ-JS-01", "REPAIR"),
        ("tech2", "ZZ-ZD-01", "REPAIR"),
        ("admin", "ZZ-JS-01", "MANAGE"),
        ("admin", "ZZ-ZD-01", "MANAGE"),
    )
    hq_code, jinshui_code, zhengdong_code = "ZZ-HQ-01", "ZZ-JS-01", "ZZ-ZD-01"
    with session.no_autoflush:
        accounts_by_name, regions_by_code, scope_locks = await _lock_demo_manifest(
            session,
            usernames={username for username, *_ in demo_accounts},
            region_codes={hq_code, jinshui_code, zhengdong_code},
            scope_specs=scope_specs,
            profile=profile,
        )
    roles = {r.code: r for r in (await session.scalars(select(Role))).all()}
    created_counts = {
        "regions": 0,
        "accounts": 0,
        "scopes": 0,
        "points": 0,
        "assets": 0,
        "tickets": 0,
        "evidences": 0,
        "dispatches": 0,
        "repairs": 0,
        "acceptances": 0,
        "reworks": 0,
        "files_written": 0,
    }

    new_account_ids: set[int] = set()
    new_region_ids: set[int] = set()

    # 1. 运维区域
    hq = regions_by_code.get(hq_code)
    if hq is None:
        hq = MaintenanceRegion(
            region_code=hq_code,
            name="郑州市城市照明运维中心",
            level=1,
            description="市级总管辖区",
            is_active=True,
        )
        session.add(hq)
        await session.flush()
        new_region_ids.add(hq.id)
        _record_demo_entity(session, "MAINTENANCE_REGION", hq.id, hq.region_code)
        created_counts["regions"] += 1
    await _require_demo_entity(
        session, "MAINTENANCE_REGION", hq.id, hq.region_code, active=hq.is_active
    )

    jinshui = regions_by_code.get(jinshui_code)
    if jinshui is None:
        jinshui = MaintenanceRegion(
            region_code=jinshui_code,
            name="金水区主干道路段",
            parent_region_id=hq.id,
            level=2,
            description="金水区核心照明维护区域",
            is_active=True,
        )
        session.add(jinshui)
        await session.flush()
        new_region_ids.add(jinshui.id)
        _record_demo_entity(session, "MAINTENANCE_REGION", jinshui.id, jinshui.region_code)
        created_counts["regions"] += 1
    await _require_demo_entity(
        session, "MAINTENANCE_REGION", jinshui.id, jinshui.region_code, active=jinshui.is_active
    )

    zhengdong = regions_by_code.get(zhengdong_code)
    if zhengdong is None:
        zhengdong = MaintenanceRegion(
            region_code=zhengdong_code,
            name="郑东新区维护片区",
            parent_region_id=hq.id,
            level=2,
            description="郑东新区公共照明维护区域",
            is_active=True,
        )
        session.add(zhengdong)
        await session.flush()
        new_region_ids.add(zhengdong.id)
        _record_demo_entity(session, "MAINTENANCE_REGION", zhengdong.id, zhengdong.region_code)
        created_counts["regions"] += 1
    await _require_demo_entity(
        session,
        "MAINTENANCE_REGION",
        zhengdong.id,
        zhengdong.region_code,
        active=zhengdong.is_active,
    )

    # 2. 初始三角色演示账号（口令从运行时配置读取，源码零明文硬编码）
    for uname, raw_secret, full_name, role_code, skills in demo_accounts:
        acc = accounts_by_name.get(uname)
        if acc is None:
            acc = Account(
                username=uname,
                full_name=full_name,
                status="ACTIVE",
                skills=skills,
                max_active_dispatch=3,
                token_version=1,
            )
            acc.password_hash = hash_password(raw_secret)
            session.add(acc)
            await session.flush()
            new_account_ids.add(acc.id)
            _record_demo_entity(session, "ACCOUNT", acc.id, acc.username)
            created_counts["accounts"] += 1
        await _require_demo_entity(
            session, "ACCOUNT", acc.id, acc.username, active=acc.status == "ACTIVE"
        )
        if role_code not in roles:
            raise RuntimeError(f"演示角色不存在: {role_code}")
        existing_account_role = await session.scalar(
            select(AccountRole)
            .where(AccountRole.account_id == acc.id)
            .execution_options(populate_existing=True)
        )
        if existing_account_role is None:
            if acc.id not in new_account_ids:
                raise RuntimeError(f"演示账号角色缺失，拒绝自动补权: {uname}")
            session.add(
                AccountRole(
                    account_id=acc.id, role_id=roles[role_code].id, granted_by_account_id=None
                )
            )
        elif existing_account_role.role_id != roles[role_code].id:
            raise RuntimeError(f"演示账号角色不匹配: {uname}")
        accounts_by_name[uname] = acc

    await session.flush()

    # 3. 区域范围授权
    admin_acc = accounts_by_name["admin"]
    regions_by_code.update({hq_code: hq, jinshui_code: jinshui, zhengdong_code: zhengdong})
    scopes_by_key: dict[tuple[str, str, str], ScopeAuthorization] = {}
    for uname, rcode, stype in scope_specs:
        existing_scope, created = await _ensure_demo_scope(
            session,
            account=accounts_by_name[uname],
            region=regions_by_code[rcode],
            scope_type=stype,
            scope_locks=scope_locks,
            valid_from=scope_valid_from,
            now=base_now,
            admin_id=admin_acc.id,
            remark="Initial demo bootstrap",
            new_account_ids=new_account_ids,
            new_region_ids=new_region_ids,
        )
        if created:
            created_counts["scopes"] += 1
        scopes_by_key[(uname, rcode, stype)] = existing_scope

    # 4. 照明点位与设施资产
    point_specs = (
        (
            "SL-ZZ-JS-0001",
            jinshui.id,
            "花园路农业路口西北侧第3杆",
            "花园路",
            "MAIN",
            Decimal("113.6812340"),
            Decimal("34.7891230"),
        ),
        (
            "SL-ZZ-JS-0002",
            jinshui.id,
            "中州大道金水立交北侧匝道第1杆",
            "中州大道",
            "EXPRESS",
            Decimal("113.7112340"),
            Decimal("34.7791230"),
        ),
        (
            "SL-ZZ-ZD-0001",
            zhengdong.id,
            "商务内环路如意湖东侧支路第5杆",
            "商务内环路",
            "BRANCH",
            Decimal("113.7312340"),
            Decimal("34.7721230"),
        ),
    )
    points_by_code: dict[str, LightingPoint] = {}
    for pcode, reg_id, pname, rname, rlvl, lon, lat in point_specs:
        pt = await session.scalar(select(LightingPoint).where(LightingPoint.point_code == pcode))
        if pt is None:
            pt = LightingPoint(
                point_code=pcode,
                region_id=reg_id,
                name=pname,
                road_name=rname,
                road_level=rlvl,
                longitude=lon,
                latitude=lat,
                lamp_count=2,
                power_supply_type="GRID",
                status="IN_SERVICE",
            )
            session.add(pt)
            await session.flush()
            _record_demo_entity(session, "LIGHTING_POINT", pt.id, pt.point_code)
            created_counts["points"] += 1
        await _require_demo_entity(session, "LIGHTING_POINT", pt.id, pt.point_code, active=True)
        if pt.region_id != reg_id:
            raise RuntimeError(f"演示点位所属区域不匹配: {pcode}")
        points_by_code[pcode] = pt

    asset_specs = (
        ("AST-ZZ-JS-0001-L1", "SL-ZZ-JS-0001", "LUMINAIRE", "150W LED 主路灯具", "HIGH"),
        ("AST-ZZ-JS-0002-C1", "SL-ZZ-JS-0002", "CONTROL_BOX", "快速路配电箱 A1", "CRITICAL"),
        ("AST-ZZ-ZD-0001-L1", "SL-ZZ-ZD-0001", "LUMINAIRE", "80W LED 景观支路灯具", "NORMAL"),
    )
    assets_by_code: dict[str, FacilityAsset] = {}
    for acode, pcode, atype, aname, imp in asset_specs:
        asset = await session.scalar(select(FacilityAsset).where(FacilityAsset.asset_code == acode))
        if asset is None:
            asset = FacilityAsset(
                asset_code=acode,
                lighting_point_id=points_by_code[pcode].id,
                asset_type=atype,
                name=aname,
                rated_power_w=Decimal("150.00"),
                importance=imp,
                status="IN_SERVICE",
            )
            session.add(asset)
            await session.flush()
            _record_demo_entity(session, "FACILITY_ASSET", asset.id, asset.asset_code)
            created_counts["assets"] += 1
        await _require_demo_entity(
            session, "FACILITY_ASSET", asset.id, asset.asset_code, active=True
        )
        if asset.lighting_point_id != points_by_code[pcode].id:
            raise RuntimeError(f"演示资产所属点位不匹配: {acode}")
        assets_by_code[acode] = asset

    await session.flush()

    if profile is not None:
        scenario_counts = await seed_demo_scenarios(
            session,
            regions=regions_by_code,
            accounts=accounts_by_name,
            roles=roles,
            scopes=scopes_by_key,
            new_account_ids=new_account_ids,
            new_region_ids=new_region_ids,
            points=points_by_code,
            assets=assets_by_code,
            profile=profile,
            scope_locks=scope_locks,
            upload_dir=upload_dir,
            demo_assets_dir=demo_assets_dir,
            now=base_now,
        )
        for key, value in scenario_counts.items():
            created_counts[key] = created_counts.get(key, 0) + value

    return created_counts
