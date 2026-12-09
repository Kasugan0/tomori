from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, Mock

import pytest

from tomori.api import idempotency
from tomori.api.deps import CurrentPrincipal, RequestContext
from tomori.models.account import Account
from tomori.models.audit_log import AuditLog
from tomori.services.exceptions import (
    FORBIDDEN_REGION_SCOPE,
    RESOURCE_NOT_FOUND,
    AppError,
)


@pytest.fixture
def replay_actor() -> tuple[AsyncMock, CurrentPrincipal]:
    account = Account(id=1, username="inspector", status="ACTIVE", token_version=1)
    principal = CurrentPrincipal(
        account=account,
        role_code="INSPECTOR",
        authenticated_token_version=account.token_version,
    )
    session = AsyncMock()
    session.scalar.return_value = account
    session.scalars.return_value = Mock(all=Mock(return_value=[principal.role_code]))
    return session, principal


def _context() -> RequestContext:
    return RequestContext(
        request_id="test",
        method="POST",
        path="/api/v1/tickets/ai-candidates",
        client_ip=None,
        user_agent=None,
    )


@pytest.mark.asyncio
async def test_replay_rechecks_current_ticket_read_permission(
    monkeypatch: pytest.MonkeyPatch,
    replay_actor: tuple[AsyncMock, CurrentPrincipal],
) -> None:
    session, principal = replay_actor
    ticket = SimpleNamespace(id=42, region_id=9)
    session.scalar.side_effect = [principal.account, ticket]
    check = AsyncMock(side_effect=AppError(FORBIDDEN_REGION_SCOPE, "denied"))
    monkeypatch.setattr(idempotency, "check_ticket_read_access", check)
    existing = SimpleNamespace(ticket_id=42, response_body_json={})

    with pytest.raises(AppError) as exc_info:
        await idempotency._authorize_replay(
            session, cast(AuditLog, existing), principal=principal, ctx=_context()
        )
    assert exc_info.value.code == FORBIDDEN_REGION_SCOPE
    assert check.await_count == 1


@pytest.mark.asyncio
async def test_orphan_replay_rechecks_each_current_evidence(
    monkeypatch: pytest.MonkeyPatch,
    replay_actor: tuple[AsyncMock, CurrentPrincipal],
) -> None:
    session, principal = replay_actor
    session.scalar.side_effect = [
        principal.account,
        SimpleNamespace(id=1),
        SimpleNamespace(id=2),
    ]
    check = AsyncMock()
    monkeypatch.setattr(idempotency, "check_evidence_read_access", check)
    existing = SimpleNamespace(
        ticket_id=None, response_body_json={"evidences": [{"id": 1}, {"id": 2}]}
    )

    await idempotency._authorize_replay(
        session, cast(AuditLog, existing), principal=principal, ctx=_context()
    )
    assert check.await_count == 2


@pytest.mark.asyncio
async def test_unverifiable_orphan_replay_fails_closed(
    replay_actor: tuple[AsyncMock, CurrentPrincipal],
) -> None:
    session, principal = replay_actor
    existing = SimpleNamespace(ticket_id=None, response_body_json={"evidences": []})
    with pytest.raises(AppError) as exc_info:
        await idempotency._authorize_replay(
            session, cast(AuditLog, existing), principal=principal, ctx=_context()
        )
    assert exc_info.value.code == RESOURCE_NOT_FOUND
