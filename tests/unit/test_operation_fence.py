from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, QueryParams, Response

from tomori.api import deps, operation_fence, operation_preflight
from tomori.api import operation_fence as fence
from tomori.api.idempotency import IdempotentOutcome
from tomori.api.operation_fence import OperationIdentity
from tomori.api.v1 import tickets
from tomori.db import session as db_session
from tomori.models.account import Account
from tomori.models.operation_fence import TicketOperationFence
from tomori.services.exceptions import OPERATION_FUTURE_GENERATION, AppError
from tomori.settings import Settings, get_settings


def identity(base: int = 0) -> fence.OperationIdentity:
    return fence.OperationIdentity(
        epoch=UUID("00000000-0000-0000-0000-000000000001"),
        owner_account_id=1,
        ticket_id=2,
        kind="confirm",
        operation_id=UUID("00000000-0000-0000-0000-000000000002"),
        base_generation=base,
    )


def test_operation_key_vector_and_integer_bounds() -> None:
    assert (
        identity().key
        == "77ff1aa3930344f69b98609ffd1b6b314e7d149e38a1ea72ccb7646ac0d7db79"
    )
    assert (
        fence.parse_decimal("9223372036854775806", maximum=fence.MAX_GENERATION - 1)
        == 2**63 - 2
    )
    for value in ("01", "-1", "+1", "1e2", "9223372036854775807", "9" * 5000):
        with pytest.raises(AppError):
            fence.parse_decimal(value, maximum=fence.MAX_GENERATION - 1)
    with pytest.raises(AppError):
        fence.parse_uuid("00000000-0000-0000-0000-00000000000A")


@pytest.mark.asyncio
async def test_abandon_receipt_requires_successful_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = Mock(
        scalar=AsyncMock(return_value=object()),
        commit=AsyncMock(),
        rollback=AsyncMock(),
    )
    monkeypatch.setattr(fence, "lock_operation", AsyncMock())
    monkeypatch.setattr(fence, "find_success", AsyncMock(return_value=None))
    monkeypatch.setattr(fence, "check_ticket_read_access", AsyncMock())
    monkeypatch.setattr(fence, "generation", AsyncMock(return_value=0))
    advance = AsyncMock()
    monkeypatch.setattr(fence, "advance_generation", advance)
    principal = Mock()
    ctx = Mock()
    result = await fence.operation_result(
        session, identity(), principal, ctx, abandon=True
    )
    assert result == {"status": "ABANDONED_SAFE"}
    advance.assert_awaited_once()
    session.commit.assert_awaited_once()
    session.commit.side_effect = RuntimeError("commit failed")
    with pytest.raises(RuntimeError, match="commit failed"):
        await fence.operation_result(session, identity(), principal, ctx, abandon=True)
    session.rollback.assert_awaited_once()


@pytest.mark.asyncio
async def test_missing_audit_after_advance_is_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = Mock(
        scalar=AsyncMock(return_value=object()),
        commit=AsyncMock(),
        rollback=AsyncMock(),
    )
    monkeypatch.setattr(fence, "lock_operation", AsyncMock())
    monkeypatch.setattr(fence, "find_success", AsyncMock(return_value=None))
    monkeypatch.setattr(fence, "check_ticket_read_access", AsyncMock())
    monkeypatch.setattr(fence, "generation", AsyncMock(return_value=1))
    advance = AsyncMock()
    monkeypatch.setattr(fence, "advance_generation", advance)
    result = await fence.operation_result(
        session,
        identity(),
        Mock(),
        Mock(),
        abandon=True,
    )
    assert result == {"status": "FENCED_RESULT_UNKNOWN"}
    advance.assert_not_awaited()


@pytest.mark.asyncio
async def test_success_audit_and_generation_share_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = Mock(
        add=AsyncMock(), flush=AsyncMock(), commit=AsyncMock(), rollback=AsyncMock()
    )
    session.add = Mock()
    monkeypatch.setattr(fence, "lock_operation", AsyncMock())
    monkeypatch.setattr(fence, "find_success", AsyncMock(return_value=None))
    monkeypatch.setattr(fence, "require_operation_role", AsyncMock())
    monkeypatch.setattr(fence, "generation", AsyncMock(return_value=0))
    advance = AsyncMock()
    monkeypatch.setattr(fence, "advance_generation", advance)
    principal = Mock(account=Mock(id=1, username="u"), role_code="INSPECTOR")
    ctx = Mock(
        request_id="00000000-0000-0000-0000-000000000003",
        client_ip=None,
        user_agent=None,
    )
    handler = AsyncMock(
        return_value=IdempotentOutcome(
            status_code=200,
            body={"id": 2},
            action="CONFIRM",
            resource_type="FAULT_TICKET",
            ticket_id=2,
        )
    )
    result = await fence.run_fenced(
        session,
        identity(),
        principal,
        ctx,
        payload_hash="a" * 64,
        allowed_roles=("INSPECTOR",),
        handler=handler,
    )
    assert result.status_code == 200
    assert session.add.call_count == 1
    advance.assert_awaited_once()
    session.flush.assert_awaited_once()
    session.commit.assert_awaited_once()
    session.rollback.assert_not_awaited()


@pytest.mark.asyncio
async def test_future_generation_does_not_run_handler(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = Mock(commit=AsyncMock(), rollback=AsyncMock())
    monkeypatch.setattr(fence, "lock_operation", AsyncMock())
    monkeypatch.setattr(fence, "find_success", AsyncMock(return_value=None))
    monkeypatch.setattr(fence, "require_operation_role", AsyncMock())
    monkeypatch.setattr(fence, "generation", AsyncMock(return_value=0))
    handler = AsyncMock()
    with pytest.raises(AppError) as exc:
        await fence.run_fenced(
            session,
            identity(base=1),
            Mock(),
            Mock(),
            payload_hash="a" * 64,
            allowed_roles=("INSPECTOR",),
            handler=handler,
        )
    assert exc.value.code == OPERATION_FUTURE_GENERATION
    assert exc.value.details is None
    handler.assert_not_awaited()
    session.commit.assert_not_awaited()
    session.rollback.assert_awaited_once()


@pytest.mark.asyncio
async def test_generation_advance_refreshes_cached_fence() -> None:
    row = Mock(generation=1)
    session = Mock(get=AsyncMock(return_value=row))
    operation = identity(base=1)
    await fence.advance_generation(session, operation)
    session.get.assert_awaited_once_with(
        TicketOperationFence,
        (operation.epoch, operation.owner_account_id, operation.ticket_id),
        populate_existing=True,
    )
    assert row.generation == 2


TICKET_PATH = "/api/v1/tickets/{ticket_id}"
FENCE_PATH = TICKET_PATH + "/operation-fence"
RESULT_PATH = TICKET_PATH + "/operations/{operation_id}"
ABANDON_PATH = RESULT_PATH + "/abandon"
TICKET_ID = 21
EPOCH = UUID("12345678-abcd-4000-8000-123456789abc")
OPERATION_ID = UUID("12345678-dcba-4000-8000-123456789abc")
QUERY = {
    "version": "1",
    "epoch": str(EPOCH),
    "kind": "dispatch",
    "base_generation": "0",
}
ABANDON_BODY = {**QUERY, "version": 1}
WRITE_HEADERS = (
    "X-Operation-Version",
    "X-Operation-Epoch",
    "X-Operation-Id",
    "X-Operation-Generation",
    "Idempotency-Key",
)
WRITES = (
    ("confirm", "confirm", "INSPECTOR"),
    ("cancel", "cancel", "INSPECTOR"),
    ("regrade", "regrade", "ADMIN"),
    ("dispatch", "dispatch", "ADMIN"),
    ("reassign", "reassign", "ADMIN"),
    ("acceptance", "acceptance", "INSPECTOR"),
    ("review-resolve", "review_resolve", "ADMIN"),
)


@pytest.fixture
def app(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> FastAPI:
    with monkeypatch.context() as config:
        config.setitem(Settings.model_config, "env_file", None)
        config.setenv("APP_ENV", "test")
        config.setenv("TOMORI_CONFIG_DIR", str(tmp_path))
        config.setenv("JWT_SECRET_KEY", "unit-test-operation-fence-key")
        config.setenv("TOMORI_PG_PASSWORD", "unused-unit-test-placeholder")
        get_settings.cache_clear()
        try:
            from tomori.main import create_app

            app = create_app()
        finally:
            get_settings.cache_clear()

    def unexpected_sessionmaker() -> None:
        pytest.fail("Operation contract tests must not open a database session")

    monkeypatch.setattr(db_session, "get_async_sessionmaker", unexpected_sessionmaker)
    return app


@pytest.fixture
def session(app: FastAPI) -> SimpleNamespace:
    session = SimpleNamespace(commit=AsyncMock())

    async def session_override() -> AsyncIterator[SimpleNamespace]:
        yield session

    app.dependency_overrides[db_session.get_session] = session_override
    return session


@pytest.fixture
def principal(app: FastAPI) -> deps.CurrentPrincipal:
    account = Account(
        id=42, username="operation-user", status="ACTIVE", token_version=1
    )
    principal = deps.CurrentPrincipal(
        account=account, role_code="ADMIN", authenticated_token_version=1
    )
    app.dependency_overrides[deps.get_current_principal] = lambda: principal
    return principal


@pytest.fixture
async def client(
    app: FastAPI, session: SimpleNamespace, principal: deps.CurrentPrincipal
) -> AsyncIterator[AsyncClient]:
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as http:
        yield http


def _ref(document: dict[str, Any], schema: dict[str, Any]) -> dict[str, Any]:
    if "$ref" in schema:
        return dict(document["components"]["schemas"][schema["$ref"].rsplit("/", 1)[1]])
    return schema


def _json_schema(document: dict[str, Any], content: dict[str, Any]) -> dict[str, Any]:
    return _ref(document, content["content"]["application/json"]["schema"])


def _required_parameters(operation: dict[str, Any], location: str) -> set[str]:
    params = [
        parameter
        for parameter in operation["parameters"]
        if parameter["in"] == location
    ]
    assert all(parameter["required"] is True for parameter in params)
    names = {parameter["name"] for parameter in params}
    assert len(names) == len(params)
    return names


def _literal(schema: dict[str, Any], value: str | int) -> None:
    if "const" in schema:
        assert schema["const"] == value
    else:
        assert schema["enum"] == [value]


@pytest.mark.parametrize("suffix", [suffix for suffix, _, _ in WRITES])
def test_fenced_writes_document_five_required_headers(
    app: FastAPI, suffix: str
) -> None:
    operation = app.openapi()["paths"][f"{TICKET_PATH}/{suffix}"]["post"]
    assert _required_parameters(operation, "header") == set(WRITE_HEADERS)


def test_result_documents_four_required_query_parameters(app: FastAPI) -> None:
    document = app.openapi()
    operation = document["paths"][RESULT_PATH]["get"]
    assert _required_parameters(operation, "query") == set(QUERY)
    fields = {
        parameter["name"]: _ref(document, parameter["schema"])
        for parameter in operation["parameters"]
        if parameter["in"] == "query"
    }
    _literal(fields["version"], "1")
    assert fields["base_generation"]["type"] == "string"
    assert fields["epoch"]["format"] == "uuid"
    assert set(fields["kind"]["enum"]) == {kind for _, kind, _ in WRITES}


def test_abandon_documents_required_strict_json_body(app: FastAPI) -> None:
    document = app.openapi()
    body = document["paths"][ABANDON_PATH]["post"]["requestBody"]
    assert body["required"] is True
    schema = _json_schema(document, body)
    assert schema["type"] == "object"
    assert schema["additionalProperties"] is False
    assert set(schema["required"]) == set(ABANDON_BODY)
    fields = {name: _ref(document, prop) for name, prop in schema["properties"].items()}
    assert set(fields) == set(ABANDON_BODY)
    assert fields["version"]["type"] == "integer"
    _literal(fields["version"], 1)
    for name in ("epoch", "kind", "base_generation"):
        assert fields[name]["type"] == "string"


@pytest.mark.parametrize(
    ("method", "path", "only_status"),
    [("get", RESULT_PATH, "UNKNOWN"), ("post", ABANDON_PATH, "ABANDONED_SAFE")],
)
def test_operation_receipt_documents_success_variants(
    app: FastAPI, method: str, path: str, only_status: str
) -> None:
    document = app.openapi()
    response = document["paths"][path][method]["responses"]["200"]
    schema = _json_schema(document, response)
    choices = schema.get("oneOf", schema.get("anyOf", []))
    assert len(choices) == 3
    variants = {}
    for choice in choices:
        variant = _ref(document, choice)
        status = _ref(document, variant["properties"]["status"])
        value = status["const"] if "const" in status else status["enum"][0]
        _literal(status, value)
        variants[value] = variant
    assert set(variants) == {"COMMITTED", "FENCED_RESULT_UNKNOWN", only_status}
    committed_fields = {"status", "response_status", "response_body"}
    assert set(variants["COMMITTED"]["required"]) == committed_fields
    assert set(variants["COMMITTED"]["properties"]) == committed_fields
    assert variants["COMMITTED"]["properties"]["response_status"]["type"] == "integer"
    for simple_status in ("FENCED_RESULT_UNKNOWN", only_status):
        assert set(variants[simple_status]["required"]) == {"status"}
        assert set(variants[simple_status]["properties"]) == {"status"}


def test_fence_documents_epoch_and_decimal_generation(app: FastAPI) -> None:
    document = app.openapi()
    response = document["paths"][FENCE_PATH]["get"]["responses"]["200"]
    schema = _json_schema(document, response)
    assert set(schema["required"]) == {"version", "epoch", "generation"}
    fields = schema["properties"]
    _literal(fields["version"], 1)
    assert fields["epoch"]["type"] == fields["generation"]["type"] == "string"


@pytest.mark.parametrize("path", [FENCE_PATH, RESULT_PATH])
def test_operation_reads_document_no_store(app: FastAPI, path: str) -> None:
    document = app.openapi()
    response = document["paths"][path]["get"]["responses"]["200"]
    _literal(_ref(document, response["headers"]["Cache-Control"]["schema"]), "no-store")


def _error(response: Response, status: int, code: str) -> None:
    assert response.status_code == status, response.text
    error = response.json()["error"]
    assert error["code"] == code
    assert response.headers.get_list("X-Request-Id") == [error["request_id"]]


def _headers(identity: OperationIdentity) -> dict[str, str]:
    return dict(
        zip(
            WRITE_HEADERS,
            ("1", str(EPOCH), str(OPERATION_ID), "0", identity.key),
            strict=True,
        )
    )


@pytest.mark.parametrize(("suffix", "kind", "role"), WRITES)
async def test_fenced_write_error_priority(
    app: FastAPI,
    client: AsyncClient,
    principal: deps.CurrentPrincipal,
    monkeypatch: pytest.MonkeyPatch,
    suffix: str,
    kind: str,
    role: str,
) -> None:
    path = f"{TICKET_PATH.format(ticket_id=TICKET_ID)}/{suffix}"
    identity = OperationIdentity(
        EPOCH, principal.account.id, TICKET_ID, kind, OPERATION_ID, 0
    )
    headers = _headers(identity)
    audit = AsyncMock()
    monkeypatch.setattr(deps, "record_audit_independently", audit)

    app.dependency_overrides[deps.get_current_principal] = lambda: replace(
        principal, role_code="TECHNICIAN"
    )
    _error(await client.post(path, json=[]), 403, "FORBIDDEN_ROLE")
    audit.assert_awaited_once()

    epoch = AsyncMock(return_value=EPOCH)
    find_success = AsyncMock(return_value=None)
    monkeypatch.setattr(operation_preflight, "current_epoch", epoch)
    monkeypatch.setattr(operation_preflight, "find_success", find_success)
    _error(await client.post(path, headers=headers, json=[]), 403, "FORBIDDEN_ROLE")
    find_success.assert_awaited_once()

    app.dependency_overrides[deps.get_current_principal] = lambda: replace(
        principal, role_code=role
    )
    for header in headers:
        incomplete = {name: value for name, value in headers.items() if name != header}
        response = await client.post(path, headers=incomplete, json=[])
        assert response.status_code == 400, (header, response.text)
        _error(response, 400, "OPERATION_IDENTITY_INVALID")
    _error(await client.post(path, headers=headers, json=[]), 422, "VALIDATION_ERROR")

    response = await client.post(
        path, headers={"content-type": "application/json"}, content=b"{"
    )
    _error(response, 422, "VALIDATION_ERROR")
    assert response.json()["error"]["details"]["errors"][0]["type"] == "json_invalid"


@pytest.mark.parametrize("name", QUERY)
async def test_result_rejects_missing_or_duplicate_query(
    client: AsyncClient, name: str
) -> None:
    path = RESULT_PATH.format(ticket_id=TICKET_ID, operation_id=OPERATION_ID)
    missing = {key: value for key, value in QUERY.items() if key != name}
    duplicate = QueryParams(QUERY).add(name, QUERY[name])
    for params in (missing, duplicate):
        _error(await client.get(path, params=params), 400, "OPERATION_IDENTITY_INVALID")


@pytest.mark.parametrize(
    "changes",
    [
        {"extra": "value"},
        {"version": "01"},
        {"base_generation": "00"},
        {"kind": "other"},
    ],
)
async def test_result_rejects_invalid_query(
    client: AsyncClient, changes: dict[str, str]
) -> None:
    path = RESULT_PATH.format(ticket_id=TICKET_ID, operation_id=OPERATION_ID)
    _error(
        await client.get(path, params={**QUERY, **changes}),
        400,
        "OPERATION_IDENTITY_INVALID",
    )


@pytest.mark.parametrize("name", ABANDON_BODY)
async def test_abandon_rejects_missing_body_field(
    client: AsyncClient, name: str
) -> None:
    path = ABANDON_PATH.format(ticket_id=TICKET_ID, operation_id=OPERATION_ID)
    body = {key: value for key, value in ABANDON_BODY.items() if key != name}
    _error(await client.post(path, json=body), 400, "OPERATION_IDENTITY_INVALID")


@pytest.mark.parametrize(
    "body",
    [
        None,
        [],
        {**ABANDON_BODY, "unexpected": True},
        {**ABANDON_BODY, "version": "1"},
        {**ABANDON_BODY, "version": True},
        {**ABANDON_BODY, "version": 2},
        {**ABANDON_BODY, "base_generation": 0},
    ],
)
async def test_abandon_rejects_invalid_body(client: AsyncClient, body: object) -> None:
    path = ABANDON_PATH.format(ticket_id=TICKET_ID, operation_id=OPERATION_ID)
    _error(await client.post(path, json=body), 400, "OPERATION_IDENTITY_INVALID")


async def test_abandon_keeps_malformed_json_as_validation_error(
    client: AsyncClient,
) -> None:
    path = ABANDON_PATH.format(ticket_id=TICKET_ID, operation_id=OPERATION_ID)
    response = await client.post(
        path, headers={"content-type": "application/json"}, content=b"{"
    )
    _error(response, 422, "VALIDATION_ERROR")
    assert response.json()["error"]["details"]["errors"][0]["type"] == "json_invalid"


async def test_get_fence_returns_epoch_generation_and_no_store(
    client: AsyncClient, session: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tickets, "current_epoch", AsyncMock(return_value=EPOCH))
    monkeypatch.setattr(tickets, "lock_ticket_fence", AsyncMock())
    monkeypatch.setattr(tickets, "require_ticket_read_access", AsyncMock())
    monkeypatch.setattr(tickets, "generation", AsyncMock(return_value=5))
    response = await client.get(FENCE_PATH.format(ticket_id=TICKET_ID))
    assert response.status_code == 200, response.text
    assert response.json() == {"version": 1, "epoch": str(EPOCH), "generation": "5"}
    assert response.headers.get_list("Cache-Control") == ["no-store"]
    session.commit.assert_awaited_once()


@pytest.mark.parametrize("abandon", [False, True], ids=["query", "abandon"])
@pytest.mark.parametrize("outcome", ["committed", "advanced", "current"])
async def test_operation_receipt_returns_success_variants(
    client: AsyncClient,
    session: SimpleNamespace,
    principal: deps.CurrentPrincipal,
    monkeypatch: pytest.MonkeyPatch,
    abandon: bool,
    outcome: str,
) -> None:
    original_body = {
        "id": 17,
        "ticket_id": TICKET_ID,
        "retired_snapshot_field": {"items": [None, {"old_code": "A"}], "memo": None},
    }
    audit = SimpleNamespace(response_status=201, response_body_json=original_body)
    lock = AsyncMock()
    advance = AsyncMock()
    monkeypatch.setattr(operation_fence, "lock_operation", lock)
    monkeypatch.setattr(operation_fence, "require_ticket_read_access", AsyncMock())
    monkeypatch.setattr(
        operation_fence,
        "find_success",
        AsyncMock(return_value=audit if outcome == "committed" else None),
    )
    monkeypatch.setattr(
        operation_fence,
        "generation",
        AsyncMock(return_value=int(outcome == "advanced")),
    )
    monkeypatch.setattr(operation_fence, "advance_generation", advance)

    if abandon:
        path = ABANDON_PATH.format(ticket_id=TICKET_ID, operation_id=OPERATION_ID)
        response = await client.post(path, json=ABANDON_BODY)
    else:
        path = RESULT_PATH.format(ticket_id=TICKET_ID, operation_id=OPERATION_ID)
        response = await client.get(path, params=QUERY)
        assert response.headers.get_list("Cache-Control") == ["no-store"], response.text
    assert response.status_code == 200, response.text
    if outcome == "committed":
        assert response.json() == {
            "status": "COMMITTED",
            "response_status": 201,
            "response_body": original_body,
        }
    elif outcome == "advanced":
        assert response.json() == {"status": "FENCED_RESULT_UNKNOWN"}
    else:
        assert response.json() == {"status": "ABANDONED_SAFE" if abandon else "UNKNOWN"}
    identity = OperationIdentity(
        EPOCH, principal.account.id, TICKET_ID, "dispatch", OPERATION_ID, 0
    )
    lock.assert_awaited_once_with(session, identity, principal)
    if abandon and outcome == "current":
        advance.assert_awaited_once_with(session, identity)
    else:
        advance.assert_not_awaited()
    session.commit.assert_awaited_once()
