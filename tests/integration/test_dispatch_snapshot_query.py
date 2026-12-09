"""Dispatch snapshot bounds and query shape."""

from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.dialects import postgresql

from tomori.api.v1._ticket_queries import list_visible_tickets
from tomori.services.exceptions import AppError


async def snapshot(session, principal, **overrides):
    params = {
        "ticket_status": None,
        "priority": None,
        "fault_type": None,
        "region_id": None,
        "lighting_point_id": None,
        "reporter_account_id": None,
        "technician_account_id": None,
        "is_sla_overdue": None,
        "keyword": None,
        "created_from": None,
        "created_to": None,
        "sort": "created_at",
        "order": "desc",
        "page": 1,
        "page_size": 20,
        "dispatch_snapshot": True,
    }
    params.update(overrides)
    return await list_visible_tickets(session, principal, **params)


@pytest.mark.asyncio
async def test_dispatch_snapshot_is_one_bounded_query_and_rejects_overflow():
    session = MagicMock()
    result = MagicMock()
    result.all.return_value = [object()] * 1001
    session.execute = AsyncMock(return_value=result)
    principal = MagicMock(role_code="ADMIN")

    with pytest.raises(AppError, match="1000"):
        await snapshot(session, principal)

    session.execute.assert_awaited_once()
    compiled = session.execute.await_args.args[0].compile(dialect=postgresql.dialect())
    assert set(compiled.params["status_1"]) == {
        "PENDING_DISPATCH",
        "REWORK_PENDING_DISPATCH",
        "DISPATCHED",
        "IN_REPAIR",
        "MANUAL_REVIEW",
    }
    assert compiled.params["param_1"] == 1001
    assert "OFFSET" not in str(compiled)


@pytest.mark.asyncio
async def test_dispatch_snapshot_preserves_inspector_scope_and_filters(monkeypatch):
    scope = AsyncMock(return_value=[12])
    monkeypatch.setattr(
        "tomori.api.v1._ticket_queries.get_authorized_region_ids", scope
    )
    session = MagicMock()
    result = MagicMock()
    result.all.return_value = []
    session.execute = AsyncMock(return_value=result)
    principal = MagicMock(role_code="INSPECTOR")
    principal.account.id = 42
    response = await snapshot(
        session,
        principal,
        region_id=12,
        ticket_status="PENDING_DISPATCH",
        keyword="lamp",
    )
    scope.assert_awaited_once_with(session, 42, scope_type="INSPECT")
    assert response.items == [] and response.total == 0
    compiled = session.execute.await_args.args[0].compile(dialect=postgresql.dialect())
    assert [12] in compiled.params.values()
    assert "PENDING_DISPATCH" in compiled.params.values()
    assert "%lamp%" in compiled.params.values()
