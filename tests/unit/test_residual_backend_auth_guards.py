import uuid
from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import Response
from sqlalchemy.ext.asyncio import AsyncSession

from tomori.api.deps import CurrentPrincipal, RequestContext
from tomori.api.v1 import auth as auth_api
from tomori.main import RequestIdMiddleware
from tomori.models.account import Account
from tomori.models.audit_log import AuditLog
from tomori.services import auth as auth_service
from tomori.services.authorization import lock_actor_accounts
from tomori.services.exceptions import TOKEN_INVALID, AppError
from tomori.services.request_identity import canonical_audit_request_id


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
        return target if len([event for event in events if event[0] == "row"]) == 1 else actor

    session.execute.side_effect = execute
    session.scalar.side_effect = scalar
    monkeypatch.setattr(auth_api, "get_account_role_code", AsyncMock(return_value="ADMIN"))
    principal = cast(
        CurrentPrincipal,
        SimpleNamespace(account=actor, authenticated_token_version=3, role_code="ADMIN"),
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
        SimpleNamespace(account=actor, authenticated_token_version=3, role_code="ADMIN"),
    )
    session = AsyncMock(spec=AsyncSession)

    async def refresh(statement: object) -> object:
        actor.token_version = 4
        return actor

    session.scalar.side_effect = refresh
    monkeypatch.setattr(auth_api, "get_account_role_code", AsyncMock(return_value="ADMIN"))
    with pytest.raises(AppError) as error:
        await auth_api._lock_accounts(session, principal, 9)
    assert actor.token_version == 4
    assert error.value.code == TOKEN_INVALID
    session.execute.assert_awaited_once()
    session.scalar.assert_awaited_once()


@pytest.mark.parametrize("endpoint", ["create_account", "create_scope", "deactivate_scope"])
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
            await auth_api.create_account(MagicMock(), Response(), principal, session, ctx)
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


async def test_audit_paths_share_request_id_mapping(monkeypatch: pytest.MonkeyPatch) -> None:
    raw = "external-request-id"
    ctx = RequestContext(raw, "POST", "/auth", None, None)
    session = MagicMock(spec=AsyncSession)
    auth_api._add_audit(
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
async def test_request_id_guard_and_single_response_header(incoming: bytes, accepted: bool) -> None:
    scope: dict[str, object] = {"type": "http", "headers": [(b"x-request-id", incoming)]}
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
                "headers": [(b"X-Request-ID", b"old"), (b"content-type", b"text/plain")],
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
