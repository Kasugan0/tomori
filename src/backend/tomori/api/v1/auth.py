"""认证、账号、角色与业务范围授权路由（12 个端点，docs/API.md §2.1）。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Request, Response, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from tomori.api.deps import (
    CurrentPrincipal,
    RequestContext,
    add_request_audit,
    get_current_principal,
    get_request_context,
    require_roles,
)
from tomori.api.errors import ErrorEnvelope, build_error_response, error_responses
from tomori.api.v1._auth_accounts import (
    build_new_account,
    list_account_rows,
    profile_changes,
)
from tomori.api.v1._auth_scopes import list_scope_rows
from tomori.db.session import get_session
from tomori.models.account import Account
from tomori.models.role import Role
from tomori.models.scope_authorization import ScopeAuthorization
from tomori.schemas.auth import (
    AccountCreateIn,
    AccountOut,
    AccountUpdateIn,
    AuthMeOut,
    ChangePasswordIn,
    LoginIn,
    LoginOut,
    ResetPasswordIn,
    RoleOut,
    ScopeAuthorizationCreateIn,
    ScopeAuthorizationOut,
)
from tomori.schemas.common import (
    AccountStatus,
    PaginatedResponse,
    RoleCode,
    ScopeType,
    StatusOut,
)
from tomori.services.account_admin import apply_account_update, insert_account
from tomori.services.auth import (
    authenticate_account,
    create_access_token,
    get_account_role_code,
    hash_password,
    list_active_scopes,
    record_audit_independently,
    verify_password,
)
from tomori.services.authorization import guard_actor_write, lock_actor_accounts
from tomori.services.exceptions import (
    INVALID_CREDENTIALS,
    RESOURCE_NOT_FOUND,
    TOKEN_INVALID,
    VALIDATION_ERROR,
    AppError,
)
from tomori.services.login_limit import LoginLimiter
from tomori.services.scope_admin import (
    deactivate_scope,
    load_grant_region,
    replace_scope,
)
from tomori.services.scope_locks import acquire_scope_locks

router = APIRouter(tags=["auth"])


def _to_scope_out(
    scope: ScopeAuthorization,
    region_code: str | None = None,
    region_name: str | None = None,
) -> ScopeAuthorizationOut:
    out = ScopeAuthorizationOut.model_validate(scope)
    out.region_code = region_code
    out.region_name = region_name
    return out


async def _build_account_out(
    session: AsyncSession,
    account: Account,
    *,
    role_code: str | None = None,
    include_scopes: bool = False,
) -> AccountOut:
    resolved_role = role_code or await get_account_role_code(session, account.id)
    if resolved_role is None:
        resolved_role = "TECHNICIAN"
    scopes_out: list[ScopeAuthorizationOut] | None = None
    if include_scopes:
        rows = await list_active_scopes(session, account.id)
        scopes_out = [_to_scope_out(s, rc, rn) for s, rc, rn in rows]
    return AccountOut(
        id=account.id,
        username=account.username,
        full_name=account.full_name,
        employee_no=account.employee_no,
        phone=account.phone,
        email=account.email,
        status=account.status,  # type: ignore[arg-type]
        role_code=resolved_role,  # type: ignore[arg-type]
        skills=list(account.skills or []),
        max_active_dispatch=account.max_active_dispatch,
        token_version=account.token_version,
        manager_account_id=account.manager_account_id,
        last_login_at=account.last_login_at,
        created_at=account.created_at,
        scope_authorizations=scopes_out,
    )


async def _lock_accounts(
    session: AsyncSession, principal: CurrentPrincipal, target_id: int
) -> Account | None:
    actor_id = principal.account.id
    token_version = principal.authenticated_token_version
    await lock_actor_accounts(session, [actor_id, target_id], exclusive=True)
    accounts: dict[int, Account | None] = {}
    for account_id in sorted({actor_id, target_id}):
        accounts[account_id] = await session.scalar(
            select(Account)
            .where(Account.id == account_id)
            .with_for_update(key_share=True)
            .execution_options(populate_existing=True)
        )
    actor = accounts[actor_id]
    if (
        actor is None
        or actor.status != "ACTIVE"
        or actor.token_version != token_version
        or await get_account_role_code(session, actor_id) != principal.role_code
    ):
        raise AppError(TOKEN_INVALID, "登录凭证已失效或被吊销，请重新登录")
    return accounts[target_id]


# 1. POST /auth/login
@router.post(
    "/auth/login",
    response_model=LoginOut,
    responses={
        401: {
            "model": ErrorEnvelope,
            "description": "用户名或密码无效（INVALID_CREDENTIALS）",
        },
        403: {
            "model": ErrorEnvelope,
            "description": "账号停用或锁定（ACCOUNT_DISABLED）",
        },
        422: {
            "model": ErrorEnvelope,
            "description": "请求参数校验失败（VALIDATION_ERROR）",
        },
        429: {"model": ErrorEnvelope, "description": "登录请求过于频繁"},
    },
    summary="账号密码登录签发 JWT",
)
async def login(
    payload: LoginIn,
    request: Request,
    session: AsyncSession = Depends(get_session),  # noqa: B008
    ctx: RequestContext = Depends(get_request_context),  # noqa: B008
) -> LoginOut | Response:
    limiter = getattr(request.app.state, "login_limiter", None)
    if limiter is None:
        limiter = request.app.state.login_limiter = LoginLimiter()
    retry_after = limiter.check(ctx.client_ip or "unknown")
    if retry_after:
        response = build_error_response(
            code="RATE_LIMITED",
            message="登录请求过于频繁，请稍后重试",
            message_key="error.rate_limited",
            request_id=ctx.request_id,
        )
        response.status_code = status.HTTP_429_TOO_MANY_REQUESTS
        response.headers["Retry-After"] = str(retry_after)
        return response
    try:
        account, role_code = await authenticate_account(
            session,
            username=payload.username,
            secret=payload.password,
        )
    except AppError as err:
        await record_audit_independently(
            request_id=ctx.request_id,
            actor_account_id=None,
            actor_username=payload.username,
            actor_role_code=None,
            action="LOGIN_FAILED",
            resource_type="AUTH",
            method=ctx.method,
            path=ctx.path,
            response_status=err.http_status,
            error_code=err.code,
            business_snapshot_json={"username": payload.username},
            client_ip=ctx.client_ip,
            user_agent=ctx.user_agent,
        )
        raise

    token, expires_in = create_access_token(
        account_id=account.id,
        token_version=account.token_version,
        role_code=role_code,
    )
    add_request_audit(
        session,
        ctx,
        actor=account,
        role_code=role_code,
        action="LOGIN_SUCCEEDED",
        resource_type="AUTH",
        resource_id=account.id,
        response_status=200,
    )
    account_out = await _build_account_out(
        session,
        account,
        role_code=role_code,
        include_scopes=True,
    )
    await session.commit()
    return LoginOut(
        access_token=token,
        token_type="bearer",
        expires_in=expires_in,
        account=account_out,
    )


# 2. POST /auth/logout
@router.post(
    "/auth/logout", response_model=StatusOut, summary="退出登录（token_version 吊销）"
)
async def logout(
    principal: CurrentPrincipal = Depends(get_current_principal),  # noqa: B008
    session: AsyncSession = Depends(get_session),  # noqa: B008
    ctx: RequestContext = Depends(get_request_context),  # noqa: B008
) -> StatusOut:
    account = await _lock_accounts(session, principal, principal.account.id)
    if account is None:
        raise AppError(INVALID_CREDENTIALS, "账号不存在")
    account.token_version += 1
    add_request_audit(
        session,
        ctx,
        actor=account,
        role_code=principal.role_code,
        action="LOGOUT",
        resource_type="AUTH",
        resource_id=principal.account.id,
        response_status=200,
        snapshot={"token_version": principal.account.token_version},
    )
    await session.commit()
    return StatusOut(status="ok")


# 3. GET /auth/me
@router.get("/auth/me", response_model=AuthMeOut, summary="获取当前登录账号与授权范围")
async def get_me(
    principal: CurrentPrincipal = Depends(get_current_principal),  # noqa: B008
    session: AsyncSession = Depends(get_session),  # noqa: B008
) -> AuthMeOut:
    scopes_rows = await list_active_scopes(session, principal.account.id)
    scopes_out = [_to_scope_out(s, rc, rn) for s, rc, rn in scopes_rows]
    account_out = await _build_account_out(
        session,
        principal.account,
        role_code=principal.role_code,
        include_scopes=False,
    )
    account_out.scope_authorizations = scopes_out
    return AuthMeOut(
        account=account_out,
        role_code=principal.role_code,  # type: ignore[arg-type]
        scope_authorizations=scopes_out,
    )


# 4. POST /auth/change-password
@router.post(
    "/auth/change-password",
    response_model=StatusOut,
    responses={
        401: {"model": ErrorEnvelope, "description": "Bearer 凭证或原密码无效"},
    },
    summary="当前用户修改密码并吊销旧凭证",
)
async def change_password(
    payload: ChangePasswordIn,
    principal: CurrentPrincipal = Depends(get_current_principal),  # noqa: B008
    session: AsyncSession = Depends(get_session),  # noqa: B008
    ctx: RequestContext = Depends(get_request_context),  # noqa: B008
) -> StatusOut:
    account = await _lock_accounts(session, principal, principal.account.id)
    if account is None or not verify_password(
        payload.old_password, account.password_hash
    ):
        raise AppError(INVALID_CREDENTIALS, "原密码错误")

    account.password_hash = hash_password(payload.new_password)
    account.token_version += 1
    add_request_audit(
        session,
        ctx,
        actor=principal.account,
        role_code=principal.role_code,
        action="PASSWORD_CHANGED",
        resource_type="ACCOUNT",
        resource_id=principal.account.id,
        response_status=200,
    )
    await session.commit()
    return StatusOut(status="ok")


# 5. GET /accounts
@router.get(
    "/accounts",
    response_model=PaginatedResponse[AccountOut],
    summary="查询账号列表（仅 ADMIN）",
)
async def list_accounts(
    role_code: RoleCode | None = Query(default=None),
    region_id: int | None = Query(default=None, gt=0),
    account_status: AccountStatus | None = Query(default=None, alias="status"),
    keyword: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    _principal: CurrentPrincipal = Depends(require_roles("ADMIN")),  # noqa: B008
    session: AsyncSession = Depends(get_session),  # noqa: B008
) -> PaginatedResponse[AccountOut]:
    rows, total = await list_account_rows(
        session,
        role_code=role_code,
        region_id=region_id,
        account_status=account_status,
        keyword=keyword,
        page=page,
        page_size=page_size,
    )
    items = [await _build_account_out(session, acc, role_code=rc) for acc, rc in rows]
    return PaginatedResponse[AccountOut](
        items=items,
        total=int(total),
        page=page,
        page_size=page_size,
    )


# 6. POST /accounts
@router.post(
    "/accounts",
    response_model=AccountOut,
    status_code=status.HTTP_201_CREATED,
    responses=error_responses(404, 422),
    summary="创建账号并绑定单一角色（仅 ADMIN）",
)
async def create_account(
    payload: AccountCreateIn,
    response: Response,
    principal: CurrentPrincipal = Depends(require_roles("ADMIN")),  # noqa: B008
    session: AsyncSession = Depends(get_session),  # noqa: B008
    ctx: RequestContext = Depends(get_request_context),  # noqa: B008
) -> AccountOut:
    await guard_actor_write(session, principal)
    role = await session.scalar(select(Role).where(Role.code == payload.role_code))
    if role is None:
        raise AppError(RESOURCE_NOT_FOUND, "角色不存在", {"resource_type": "ROLE"})

    acc = await insert_account(
        session,
        build_new_account(payload),
        password=payload.password,
        role=role,
        actor=principal.account,
    )
    add_request_audit(
        session,
        ctx,
        actor=principal.account,
        role_code=principal.role_code,
        action="ACCOUNT_CREATED",
        resource_type="ACCOUNT",
        resource_id=acc.id,
        response_status=201,
        snapshot={"username": acc.username, "role_code": payload.role_code},
    )
    add_request_audit(
        session,
        ctx,
        actor=principal.account,
        role_code=principal.role_code,
        action="ACCOUNT_ROLE_GRANTED",
        resource_type="ACCOUNT",
        resource_id=acc.id,
        response_status=201,
        snapshot={"role_code": payload.role_code},
    )
    await session.commit()
    await session.refresh(acc)
    response.headers["Location"] = f"/api/v1/accounts/{acc.id}"
    return await _build_account_out(session, acc, role_code=payload.role_code)


# 7. PATCH /accounts/{id}
@router.patch(
    "/accounts/{account_id}",
    response_model=AccountOut,
    responses=error_responses(404, 422),
    summary="编辑账号（仅 ADMIN）",
)
async def update_account(
    account_id: int,
    payload: AccountUpdateIn,
    principal: CurrentPrincipal = Depends(require_roles("ADMIN")),  # noqa: B008
    session: AsyncSession = Depends(get_session),  # noqa: B008
    ctx: RequestContext = Depends(get_request_context),  # noqa: B008
) -> AccountOut:
    acc = await _lock_accounts(session, principal, account_id)
    if acc is None:
        raise AppError(
            RESOURCE_NOT_FOUND,
            "账号不存在",
            {"resource_type": "ACCOUNT", "resource_id": account_id},
        )

    prev_status, disabled_now = apply_account_update(
        acc,
        profile_changes(payload),
        status=payload.status,
        updating_self=account_id == principal.account.id,
    )
    add_request_audit(
        session,
        ctx,
        actor=principal.account,
        role_code=principal.role_code,
        action="ACCOUNT_DISABLED" if disabled_now else "ACCOUNT_UPDATED",
        resource_type="ACCOUNT",
        resource_id=acc.id,
        response_status=200,
        snapshot={"from_status": prev_status, "to_status": acc.status},
    )
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise AppError(VALIDATION_ERROR, "账号更新触发唯一性约束冲突") from exc
    await session.refresh(acc)
    return await _build_account_out(session, acc)


# 8. POST /accounts/{id}/reset-password
@router.post(
    "/accounts/{account_id}/reset-password",
    response_model=StatusOut,
    responses=error_responses(404),
    summary="管理员重置账号密码（仅 ADMIN）",
)
async def reset_account_password(
    account_id: int,
    payload: ResetPasswordIn,
    principal: CurrentPrincipal = Depends(require_roles("ADMIN")),  # noqa: B008
    session: AsyncSession = Depends(get_session),  # noqa: B008
    ctx: RequestContext = Depends(get_request_context),  # noqa: B008
) -> StatusOut:
    acc = await _lock_accounts(session, principal, account_id)
    if acc is None:
        raise AppError(
            RESOURCE_NOT_FOUND,
            "账号不存在",
            {"resource_type": "ACCOUNT", "resource_id": account_id},
        )
    acc.password_hash = hash_password(payload.new_password)
    acc.token_version += 1
    add_request_audit(
        session,
        ctx,
        actor=principal.account,
        role_code=principal.role_code,
        action="PASSWORD_CHANGED",
        resource_type="ACCOUNT",
        resource_id=acc.id,
        response_status=200,
        snapshot={"reset_by": principal.account.username},
    )
    await session.commit()
    return StatusOut(status="ok")


# 9. GET /roles
@router.get(
    "/roles", response_model=list[RoleOut], summary="角色字典只读列表（仅 ADMIN）"
)
async def list_roles(
    _principal: CurrentPrincipal = Depends(require_roles("ADMIN")),  # noqa: B008
    session: AsyncSession = Depends(get_session),  # noqa: B008
) -> list[RoleOut]:
    roles = (await session.scalars(select(Role).order_by(Role.id.asc()))).all()
    return [RoleOut.model_validate(r) for r in roles]


# 10. GET /scope-authorizations
@router.get(
    "/scope-authorizations",
    response_model=PaginatedResponse[ScopeAuthorizationOut],
    summary="查询业务范围授权列表（仅 ADMIN）",
)
async def list_scope_authorizations(
    account_id: int | None = Query(default=None, gt=0),
    region_id: int | None = Query(default=None, gt=0),
    scope_type: ScopeType | None = Query(default=None),
    is_active: bool | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    _principal: CurrentPrincipal = Depends(require_roles("ADMIN")),  # noqa: B008
    session: AsyncSession = Depends(get_session),  # noqa: B008
) -> PaginatedResponse[ScopeAuthorizationOut]:
    rows, total = await list_scope_rows(
        session,
        account_id=account_id,
        region_id=region_id,
        scope_type=scope_type,
        is_active=is_active,
        page=page,
        page_size=page_size,
    )
    items = [_to_scope_out(s, rc, rn) for s, rc, rn in rows]
    return PaginatedResponse[ScopeAuthorizationOut](
        items=items,
        total=int(total),
        page=page,
        page_size=page_size,
    )


# 11. POST /scope-authorizations
@router.post(
    "/scope-authorizations",
    response_model=ScopeAuthorizationOut,
    status_code=status.HTTP_201_CREATED,
    responses=error_responses(404, 422),
    summary="授予业务范围授权（仅 ADMIN；同人同区同类型先停旧再授新）",
)
async def create_scope_authorization(
    payload: ScopeAuthorizationCreateIn,
    response: Response,
    principal: CurrentPrincipal = Depends(require_roles("ADMIN")),  # noqa: B008
    session: AsyncSession = Depends(get_session),  # noqa: B008
    ctx: RequestContext = Depends(get_request_context),  # noqa: B008
) -> ScopeAuthorizationOut:
    await guard_actor_write(session, principal)
    region = await load_grant_region(
        session,
        account_id=payload.account_id,
        region_id=payload.region_id,
        scope_type=payload.scope_type,
        get_role_code=get_account_role_code,
    )
    new_scope = await replace_scope(
        session,
        account_id=payload.account_id,
        region_id=payload.region_id,
        scope_type=payload.scope_type,
        valid_from=payload.valid_from,
        valid_to=payload.valid_to,
        remark=payload.remark,
        actor=principal.account,
        acquire_locks=acquire_scope_locks,
    )
    add_request_audit(
        session,
        ctx,
        actor=principal.account,
        role_code=principal.role_code,
        action="SCOPE_AUTHORIZATION_GRANTED",
        resource_type="SCOPE_AUTHORIZATION",
        resource_id=new_scope.id,
        response_status=201,
        snapshot={
            "account_id": payload.account_id,
            "region_id": payload.region_id,
            "scope_type": payload.scope_type,
        },
    )
    region_code = region.region_code
    region_name = region.name
    await session.commit()
    await session.refresh(new_scope)
    response.headers["Location"] = f"/api/v1/scope-authorizations/{new_scope.id}"
    return _to_scope_out(new_scope, region_code, region_name)


# 12. DELETE /scope-authorizations/{id}
@router.delete(
    "/scope-authorizations/{scope_id}",
    response_model=ScopeAuthorizationOut,
    responses=error_responses(404),
    summary="软停用业务范围授权（不物理删除）",
)
async def deactivate_scope_authorization(
    scope_id: int,
    principal: CurrentPrincipal = Depends(require_roles("ADMIN")),  # noqa: B008
    session: AsyncSession = Depends(get_session),  # noqa: B008
    ctx: RequestContext = Depends(get_request_context),  # noqa: B008
) -> ScopeAuthorizationOut:
    await guard_actor_write(session, principal)
    scope, rcode, rname = await deactivate_scope(
        session, scope_id, acquire_locks=acquire_scope_locks
    )
    add_request_audit(
        session,
        ctx,
        actor=principal.account,
        role_code=principal.role_code,
        action="SCOPE_AUTHORIZATION_REVOKED",
        resource_type="SCOPE_AUTHORIZATION",
        resource_id=scope.id,
        response_status=200,
        snapshot={"account_id": scope.account_id, "region_id": scope.region_id},
    )
    await session.commit()
    await session.refresh(scope)
    return _to_scope_out(scope, rcode, rname)
