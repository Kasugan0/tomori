from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock

import pytest

from tomori.api import idempotency
from tomori.api.deps import CurrentPrincipal, RequestContext
from tomori.models.account import Account
from tomori.models.audit_log import AuditLog
from tomori.services.exceptions import AppError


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
) -> None:
    session = AsyncMock()
    ticket = SimpleNamespace(id=42, region_id=9)
    session.scalar.return_value = ticket
    check = AsyncMock(side_effect=AppError("FORBIDDEN_REGION_SCOPE", "denied"))
    monkeypatch.setattr(idempotency, "check_ticket_read_access", check)
    existing = SimpleNamespace(ticket_id=42, response_body_json={})
    principal = CurrentPrincipal(
        account=cast(Account, SimpleNamespace(id=1)), role_code="INSPECTOR"
    )

    with pytest.raises(AppError):
        await idempotency._authorize_replay(
            session, cast(AuditLog, existing), principal=principal, ctx=_context()
        )
    assert check.await_count == 1


@pytest.mark.asyncio
async def test_orphan_replay_rechecks_each_current_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = AsyncMock()
    session.scalar.side_effect = [SimpleNamespace(id=1), SimpleNamespace(id=2)]
    check = AsyncMock()
    monkeypatch.setattr(idempotency, "check_evidence_read_access", check)
    existing = SimpleNamespace(
        ticket_id=None, response_body_json={"evidences": [{"id": 1}, {"id": 2}]}
    )
    principal = CurrentPrincipal(
        account=cast(Account, SimpleNamespace(id=1)), role_code="INSPECTOR"
    )

    await idempotency._authorize_replay(
        session, cast(AuditLog, existing), principal=principal, ctx=_context()
    )
    assert check.await_count == 2


@pytest.mark.asyncio
async def test_unverifiable_orphan_replay_fails_closed() -> None:
    existing = SimpleNamespace(ticket_id=None, response_body_json={"evidences": []})
    principal = CurrentPrincipal(
        account=cast(Account, SimpleNamespace(id=1)), role_code="INSPECTOR"
    )
    with pytest.raises(AppError):
        await idempotency._authorize_replay(
            AsyncMock(), cast(AuditLog, existing), principal=principal, ctx=_context()
        )
