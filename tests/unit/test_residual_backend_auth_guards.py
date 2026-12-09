import uuid
from collections.abc import Awaitable, Callable, Iterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi import FastAPI, Request, Response
from fastapi.testclient import TestClient
from httpx2 import Response as HTTPXResponse
from sqlalchemy.ext.asyncio import AsyncSession

from tomori.api import deps, errors
from tomori.api.deps import CurrentPrincipal, RequestContext
from tomori.api.operation_fence import OperationIdentity
from tomori.api.v1 import api_router, auth, health
from tomori.api.v1 import auth as auth_api
from tomori.db.session import get_session
from tomori.main import RequestIdMiddleware
from tomori.models.account import Account
from tomori.models.audit_log import AuditLog
from tomori.services import auth as auth_service
from tomori.services.authorization import lock_actor_accounts
from tomori.services.exceptions import TOKEN_INVALID, AppError
from tomori.services.request_identity import canonical_audit_request_id
from tomori.settings import Settings


async def test_auth_locks_are_sorted_deduplicated_and_precede_row_locks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[tuple[str, object]] = []
    actor = SimpleNamespace(id=9, status="ACTIVE", token_version=3)
    target = SimpleNamespace(id=2)
    session = AsyncMock(spec=AsyncSession)

    async def execute(statement: object, params: dict[str, str]) -> None:
        events.append(("advisory", params["lock_name"]))
        assert "pg_advisory_xact_lock(" in str(statement)

    async def scalar(statement: object) -> object:
        events.append(("row", str(statement)))
        return (
            target
            if len([event for event in events if event[0] == "row"]) == 1
            else actor
        )

    session.execute.side_effect = execute
    session.scalar.side_effect = scalar
    monkeypatch.setattr(
        auth_api, "get_account_role_code", AsyncMock(return_value="ADMIN")
    )
    principal = cast(
        CurrentPrincipal,
        SimpleNamespace(
            account=actor, authenticated_token_version=3, role_code="ADMIN"
        ),
    )
    result = await auth_api._lock_accounts(session, principal, 2)
    assert result is cast(Account, target)
    assert events[:2] == [
        ("advisory", "tomori:actor-auth:2"),
        ("advisory", "tomori:actor-auth:9"),
    ]
    assert [kind for kind, _ in events] == ["advisory", "advisory", "row", "row"]
    assert all("FOR UPDATE" in str(statement) for _, statement in events[2:])


async def test_auth_rejects_refreshed_actor_with_changed_token_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    actor = SimpleNamespace(id=9, status="ACTIVE", token_version=3)
    principal = cast(
        CurrentPrincipal,
        SimpleNamespace(
            account=actor, authenticated_token_version=3, role_code="ADMIN"
        ),
    )
    session = AsyncMock(spec=AsyncSession)

    async def refresh(statement: object) -> object:
        actor.token_version = 4
        return actor

    session.scalar.side_effect = refresh
    monkeypatch.setattr(
        auth_api, "get_account_role_code", AsyncMock(return_value="ADMIN")
    )
    with pytest.raises(AppError) as error:
        await auth_api._lock_accounts(session, principal, 9)
    assert actor.token_version == 4
    assert error.value.code == TOKEN_INVALID
    session.execute.assert_awaited_once()
    session.scalar.assert_awaited_once()


@pytest.mark.parametrize(
    "endpoint", ["create_account", "create_scope", "deactivate_scope"]
)
async def test_auth_write_guard_rejection_precedes_business_access(
    endpoint: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = AsyncMock(spec=AsyncSession)
    principal = cast(CurrentPrincipal, SimpleNamespace())
    ctx = RequestContext("request", "POST", "/auth", None, None)
    rejection = AppError(TOKEN_INVALID, "invalid")
    guard = AsyncMock(side_effect=rejection)
    monkeypatch.setattr(auth_api, "guard_actor_write", guard)

    with pytest.raises(AppError) as error:
        if endpoint == "create_account":
            await auth_api.create_account(
                MagicMock(), Response(), principal, session, ctx
            )
        elif endpoint == "create_scope":
            await auth_api.create_scope_authorization(
                MagicMock(), Response(), principal, session, ctx
            )
        else:
            await auth_api.deactivate_scope_authorization(1, principal, session, ctx)

    assert error.value is rejection
    guard.assert_awaited_once_with(session, principal)
    assert not session.method_calls


async def test_auth_lock_deduplicates_shared_account_ids() -> None:
    session = AsyncMock(spec=AsyncSession)
    await lock_actor_accounts(session, [7, 2, 7], exclusive=False)
    assert [call.args[1]["lock_name"] for call in session.execute.await_args_list] == [
        "tomori:actor-auth:2",
        "tomori:actor-auth:7",
    ]
    assert all(
        "pg_advisory_xact_lock_shared(" in str(call.args[0])
        for call in session.execute.await_args_list
    )


async def test_audit_paths_share_request_id_mapping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw = "external-request-id"
    ctx = RequestContext(raw, "POST", "/auth", None, None)
    session = MagicMock(spec=AsyncSession)
    deps.add_request_audit(
        session,
        ctx,
        actor=None,
        role_code=None,
        action="LOGIN",
        resource_type="ACCOUNT",
        resource_id=None,
        response_status=401,
        snapshot={"detail": "test"},
    )
    direct = cast(AuditLog, session.add.call_args.args[0])

    independent_session = MagicMock(spec=AsyncSession)
    factory = MagicMock()
    factory.return_value.__aenter__ = AsyncMock(return_value=independent_session)
    factory.return_value.__aexit__ = AsyncMock(return_value=False)
    independent_session.begin.return_value.__aenter__ = AsyncMock()
    independent_session.begin.return_value.__aexit__ = AsyncMock(return_value=False)
    monkeypatch.setattr(auth_service, "get_async_sessionmaker", lambda: factory)
    await auth_service.record_audit_independently(
        request_id=raw,
        actor_account_id=None,
        actor_username=None,
        actor_role_code=None,
        action="LOGIN",
        resource_type="ACCOUNT",
        method="post",
        path="/auth",
        response_status=401,
        business_snapshot_json={"detail": "test"},
    )
    independent = cast(AuditLog, independent_session.add.call_args.args[0])
    assert direct.request_id == independent.request_id
    assert direct.request_id == canonical_audit_request_id(raw)
    assert (
        direct.business_snapshot_json
        == independent.business_snapshot_json
        == {
            "detail": "test",
            "raw_request_id": raw,
        }
    )


@pytest.mark.parametrize(
    ("incoming", "accepted"),
    [
        (b"client-request-123", True),
        (b"x" * 256, True),
        (b"x" * 257, False),
        (b"   ", False),
        (b"bad\x00id", False),
        (b"bad\x7fid", False),
    ],
)
async def test_request_id_guard_and_single_response_header(
    incoming: bytes, accepted: bool
) -> None:
    scope: dict[str, object] = {
        "type": "http",
        "headers": [(b"x-request-id", incoming)],
    }
    sent: list[dict[str, object]] = []

    async def app(
        inner_scope: dict[str, object],
        receive: Callable[..., Awaitable[dict[str, object]]],
        send: Callable[..., Awaitable[None]],
    ) -> None:
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [
                    (b"X-Request-ID", b"old"),
                    (b"content-type", b"text/plain"),
                ],
            }
        )

    async def receive() -> dict[str, object]:
        return {"type": "http.request", "body": b""}

    async def send(message: dict[str, object]) -> None:
        sent.append(message)

    await RequestIdMiddleware(app)(scope, receive, send)
    state = cast(dict[str, object], scope["state"])
    request_id = cast(str, state["request_id"])
    if accepted:
        assert request_id == incoming.decode("latin-1")
    else:
        assert str(uuid.UUID(request_id, version=4)) == request_id
    headers = cast(list[tuple[bytes, bytes]], sent[0]["headers"])
    assert [value for name, value in headers if name.lower() == b"x-request-id"] == [
        request_id.encode("latin-1")
    ]
    assert (b"content-type", b"text/plain") in headers


API = "/api/v1"
LOGIN = f"{API}/auth/login"
HEALTH = f"{API}/health"
ME = f"{API}/auth/me"
ERROR_REF = "#/components/schemas/ErrorEnvelope"
HTTP_METHODS = {"get", "put", "post", "delete", "options", "head", "patch", "trace"}
LOGIN_PAYLOAD = {"username": "contract-user", "password": "contract-test-input"}


@pytest.fixture
def app() -> FastAPI:
    app = FastAPI()
    errors.register_exception_handlers(app)
    errors.register_openapi(app)
    app.include_router(api_router, prefix=API)
    return app


@pytest.fixture
def session() -> AsyncMock:
    return AsyncMock(spec=AsyncSession)


@pytest.fixture
def test_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = Settings(
        _env_file=None,
        app_env="test",
        jwt_secret_key="api-contract-test-signing-key-012345",
    )
    monkeypatch.setattr(auth_service, "get_settings", lambda: settings)
    monkeypatch.setattr(health, "get_settings", lambda: settings)


@pytest.fixture
def client(
    app: FastAPI,
    session: AsyncMock,
    test_settings: None,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[TestClient]:
    monkeypatch.setattr(auth, "record_audit_independently", AsyncMock())
    monkeypatch.setattr(deps, "record_audit_independently", AsyncMock())

    async def test_session() -> AsyncMock:
        return session

    app.dependency_overrides[get_session] = test_session
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def account(session: AsyncMock) -> Account:
    account = Account(
        id=17,
        username=LOGIN_PAYLOAD["username"],
        password_hash=auth_service.hash_password(LOGIN_PAYLOAD["password"]),
        full_name="Contract Test",
        status="ACTIVE",
        skills=[],
        max_active_dispatch=3,
        token_version=2,
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    session.scalar.return_value = account
    session.scalars.return_value = MagicMock(first=MagicMock(return_value="ADMIN"))
    session.execute.return_value = MagicMock(all=MagicMock(return_value=[]))
    return account


def assert_openapi_error(operation: dict[str, Any], status: int, label: str) -> None:
    response = operation["responses"].get(str(status), {})
    schema = response.get("content", {}).get("application/json", {}).get("schema")
    assert schema == {"$ref": ERROR_REF}, (label, status, response)


def assert_runtime_error(
    response: HTTPXResponse, status: int, code: str
) -> errors.ErrorBody:
    assert response.status_code == status, response.text
    assert response.headers["content-type"] == "application/json"
    envelope = response.json()
    assert set(envelope) == {"error"}
    error = errors.ErrorEnvelope.model_validate(envelope).error
    assert error.code == code
    assert error.message_key == f"error.{code.lower()}"
    return error


def test_error_responses_accepts_variadic_statuses() -> None:
    assert errors.error_responses() == {}
    responses = errors.error_responses(401, 404, 503)
    assert set(responses) == {401, 404, 503}
    assert all(
        response["model"] is errors.ErrorEnvelope for response in responses.values()
    )


def test_openapi_security_and_error_envelopes_cover_all_operations(
    app: FastAPI,
) -> None:
    schema = app.openapi()
    assert not schema.get("security")
    assert schema["components"]["securitySchemes"]["HTTPBearer"] == {
        "type": "http",
        "scheme": "bearer",
        "bearerFormat": "JWT",
    }
    assert "ErrorEnvelope" in schema["components"]["schemas"]
    public_statuses = {("post", LOGIN): (401, 403, 422), ("get", HEALTH): (503,)}
    for path, methods in schema["paths"].items():
        for method in HTTP_METHODS.intersection(methods):
            operation = methods[method]
            label = f"{method.upper()} {path}"
            if (method, path) in public_statuses:
                assert not operation.get("security"), label
                statuses = public_statuses[method, path]
            else:
                assert operation.get("security") == [{"HTTPBearer": []}], label
                statuses = (401, 403)
            for status in statuses:
                assert_openapi_error(operation, status, label)
            if operation.get("parameters") or operation.get("requestBody"):
                assert_openapi_error(operation, 422, label)
            if any(
                parameter["in"] == "header" and parameter["name"] == "Idempotency-Key"
                for parameter in operation.get("parameters", [])
            ):
                assert_replay_header(operation, label)

    paths = schema["paths"]
    assert LOGIN in paths and HEALTH in paths
    assert "422" not in paths[f"{API}/roles"]["get"]["responses"]
    for method, path in (
        ("post", "/accounts"),
        ("patch", "/accounts/{account_id}"),
        ("post", "/accounts/{account_id}/reset-password"),
        ("post", "/scope-authorizations"),
        ("delete", "/scope-authorizations/{scope_id}"),
    ):
        assert_openapi_error(paths[f"{API}{path}"][method], 404, f"{method} {path}")


def assert_replay_header(operation: dict[str, Any], label: str) -> None:
    for status, response in operation["responses"].items():
        if status.startswith("2"):
            header = response.get("headers", {}).get("X-Idempotent-Replay", {})
            assert header.get("required", False) is False, label
            assert header.get("schema") == {"type": "string", "enum": ["true"]}, label


def test_openapi_idempotency_headers_and_binary_response(app: FastAPI) -> None:
    paths = app.openapi()["paths"]
    create_ticket = paths[f"{API}/tickets"]["post"]
    assert_replay_header(create_ticket, "POST /tickets")
    header = idempotency_header(create_ticket)
    assert header["required"] is True
    assert header["schema"] == {
        "type": "string",
        "minLength": 8,
        "maxLength": 128,
        "pattern": "^[A-Za-z0-9_-]{8,128}$",
    }
    login = paths[LOGIN]["post"]
    assert not any(p["name"] == "Idempotency-Key" for p in login.get("parameters", []))
    assert "X-Idempotent-Replay" not in login["responses"]["200"].get("headers", {})

    for action in (
        "acceptance",
        "cancel",
        "confirm",
        "dispatch",
        "reassign",
        "regrade",
        "review-resolve",
    ):
        path = f"{API}/tickets/{{ticket_id}}/{action}"
        header = idempotency_header(paths[path]["post"])
        assert header["required"] is True, path
        assert header["schema"]["pattern"] == "^[0-9a-f]{64}$", path

    evidence = paths[f"{API}/evidence/{{evidence_id}}/raw"]["get"]
    assert_openapi_error(evidence, 401, "GET raw evidence")
    assert evidence["responses"]["200"]["content"]["image/jpeg"]["schema"] == {
        "type": "string",
        "format": "binary",
    }


def idempotency_header(operation: dict[str, Any]) -> dict[str, Any]:
    parameters: list[dict[str, Any]] = operation["parameters"]
    (header,) = (
        parameter
        for parameter in parameters
        if parameter["in"] == "header" and parameter["name"] == "Idempotency-Key"
    )
    return header


def test_login_without_bearer_issues_token_for_protected_endpoint(
    client: TestClient, account: Account
) -> None:
    login = client.post(LOGIN, json=LOGIN_PAYLOAD)
    assert login.status_code == 200, login.text
    assert login.json()["token_type"] == "bearer"
    token = login.json()["access_token"]
    me = client.get(ME, headers={"Authorization": f"Bearer {token}"})
    assert me.status_code == 200, me.text
    assert me.json()["account"]["id"] == account.id
    assert me.json()["role_code"] == "ADMIN"


def test_disabled_account_login_returns_forbidden(
    client: TestClient, account: Account
) -> None:
    account.status = "DISABLED"
    assert_runtime_error(
        client.post(LOGIN, json=LOGIN_PAYLOAD), 403, "ACCOUNT_DISABLED"
    )


def test_invalid_login_returns_error_envelopes(
    client: TestClient, session: AsyncMock
) -> None:
    session.scalar.return_value = None
    assert_runtime_error(
        client.post(LOGIN, json=LOGIN_PAYLOAD), 401, "INVALID_CREDENTIALS"
    )
    error = assert_runtime_error(client.post(LOGIN, json={}), 422, "VALIDATION_ERROR")
    assert error.details is not None
    assert {tuple(item["loc"]) for item in error.details["errors"]} == {
        ("body", "username"),
        ("body", "password"),
    }
    session.scalar.assert_awaited_once()


def test_health_without_bearer(
    client: TestClient, session: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    session.scalar.return_value = 1
    monkeypatch.setattr(
        health, "_probe_vision", lambda: {"ready": False, "mode": None, "detail": None}
    )
    response = client.get(HEALTH)
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "ok"
    session.scalar.side_effect = RuntimeError("simulated database failure")
    assert_runtime_error(client.get(HEALTH), 503, "SERVICE_UNAVAILABLE")


@pytest.mark.parametrize(
    ("authorization", "code"),
    [
        (None, "TOKEN_MISSING"),
        ("Basic abc", "TOKEN_INVALID"),
        ("Bearer", "TOKEN_INVALID"),
        ("Bearer not-a-jwt", "TOKEN_INVALID"),
    ],
)
def test_bearer_errors_precede_request_validation_and_business_access(
    client: TestClient, session: AsyncMock, authorization: str | None, code: str
) -> None:
    headers = {"Authorization": authorization} if authorization is not None else {}
    assert_runtime_error(client.get(ME, headers=headers), 401, code)
    assert_runtime_error(
        client.post(f"{API}/tickets/1/regrade", json={}, headers=headers), 401, code
    )
    session.scalar.assert_not_awaited()
    session.execute.assert_not_awaited()


def test_operation_preflight_precedes_body_validation(
    client: TestClient, session: AsyncMock, account: Account
) -> None:
    token, _ = auth_service.create_access_token(
        account_id=account.id, token_version=account.token_version, role_code="ADMIN"
    )
    identity = OperationIdentity(uuid4(), account.id, 1, "regrade", uuid4(), 0)
    headers = {"Authorization": f"Bearer {token}"}
    response = client.post(identity.path, json={}, headers=headers)
    assert_runtime_error(response, 400, "OPERATION_IDENTITY_INVALID")

    headers.update(
        {
            "X-Operation-Version": "1",
            "X-Operation-Epoch": str(identity.epoch),
            "X-Operation-Id": str(identity.operation_id),
            "X-Operation-Generation": str(identity.base_generation),
            "Idempotency-Key": identity.key,
        }
    )
    response = client.post(identity.path, json={}, headers=headers)
    assert_runtime_error(response, 422, "VALIDATION_ERROR")
    session.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_principal_can_still_be_called_directly(
    test_settings: None, session: AsyncMock, account: Account
) -> None:
    token, _ = auth_service.create_access_token(
        account_id=account.id, token_version=account.token_version, role_code="ADMIN"
    )
    request = Request(
        {"type": "http", "headers": [(b"authorization", f"Bearer {token}".encode())]}
    )
    ctx = deps.RequestContext("direct-1", "GET", ME, None, None)
    principal = await deps.get_current_principal(request, session, ctx)
    assert principal.account is account
    assert principal.role_code == "ADMIN"
    assert principal.authenticated_token_version == account.token_version

    missing = Request({"type": "http", "headers": []})
    with pytest.raises(AppError) as exc_info:
        await deps.get_current_principal(missing, session, ctx)
    assert exc_info.value.code == "TOKEN_MISSING"
    session.scalar.assert_awaited_once()
