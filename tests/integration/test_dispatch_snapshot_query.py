"""Dispatch snapshot bounds and query shape."""

from datetime import datetime
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.dialects import registry
from sqlalchemy.ext.asyncio import AsyncSession

from tomori.api.deps import CurrentPrincipal
from tomori.api.v1._ticket_queries import list_visible_tickets
from tomori.schemas.common import (
    FaultType,
    PaginatedResponse,
    PriorityCode,
    TicketStatus,
)
from tomori.schemas.ticket import FaultTicketOut
from tomori.services.exceptions import AppError


async def snapshot(
    session: AsyncSession,
    principal: CurrentPrincipal,
    *,
    ticket_status: TicketStatus | None = None,
    priority: PriorityCode | None = None,
    fault_type: FaultType | None = None,
    region_id: int | None = None,
    lighting_point_id: int | None = None,
    reporter_account_id: int | None = None,
    technician_account_id: int | None = None,
    is_sla_overdue: bool | None = None,
    keyword: str | None = None,
    created_from: datetime | None = None,
    created_to: datetime | None = None,
    sort: str = "created_at",
    order: str = "desc",
    page: int = 1,
    page_size: int = 20,
) -> PaginatedResponse[FaultTicketOut]:
    return await list_visible_tickets(
        session,
        principal,
        ticket_status=ticket_status,
        priority=priority,
        fault_type=fault_type,
        region_id=region_id,
        lighting_point_id=lighting_point_id,
        reporter_account_id=reporter_account_id,
        technician_account_id=technician_account_id,
        is_sla_overdue=is_sla_overdue,
        keyword=keyword,
        created_from=created_from,
        created_to=created_to,
        sort=sort,
        order=order,
        page=page,
        page_size=page_size,
        dispatch_snapshot=True,
    )


@pytest.mark.asyncio
async def test_dispatch_snapshot_is_one_bounded_query_and_rejects_overflow() -> None:
    session = MagicMock()
    result = MagicMock()
    result.all.return_value = [object()] * 1001
    session.execute = AsyncMock(return_value=result)
    principal = MagicMock(role_code="ADMIN")

    with pytest.raises(AppError, match="1000"):
        await snapshot(session, principal)

    session.execute.assert_awaited_once()
    dialect = registry.load("postgresql")()
    compiled = session.execute.await_args.args[0].compile(dialect=dialect)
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
async def test_dispatch_snapshot_preserves_inspector_scope_and_filters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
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
    dialect = registry.load("postgresql")()
    compiled = session.execute.await_args.args[0].compile(dialect=dialect)
    assert [12] in compiled.params.values()
    assert "PENDING_DISPATCH" in compiled.params.values()
    assert "%lamp%" in compiled.params.values()
