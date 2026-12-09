import asyncio
from collections.abc import Coroutine
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, Mock, call
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from tomori.api import idempotency
from tomori.api.v1 import tickets
from tomori.models.account import Account
from tomori.services.exceptions import (
    FORBIDDEN_REGION_SCOPE,
    TOO_MANY_FILES,
    VALIDATION_ERROR,
    AppError,
)
from tomori.services.media_journal import FileJournal, JournalState
from tomori.services.tickets import service as ticket_service


class Session:
    begin_nested: MagicMock
    execute: AsyncMock
    commit: AsyncMock
    rollback: AsyncMock

    def __init__(self) -> None:
        self.scalar = AsyncMock(return_value=7)
        self.guard_actor = AsyncMock()
        self.valid_scope = AsyncMock(return_value=object())
        self.acquire_scope_locks = AsyncMock(
            return_value=SimpleNamespace(valid_scope=self.valid_scope)
        )
        self.deny_scope = AsyncMock(
            side_effect=AppError(FORBIDDEN_REGION_SCOPE, "无区域权限")
        )
        self.flush = AsyncMock()
        self.added: list[Any] = []

    def add(self, value: Any) -> None:
        self.added.append(value)


def setup_flow(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    candidates: list[dict[str, Any]],
    *,
    asset_id: int | None = None,
    region_id: int | None = 7,
    scope: AsyncMock | None = None,
) -> tuple[
    Session,
    Coroutine[Any, Any, Any],
    AsyncMock,
    FileJournal,
    AsyncMock,
    Path,
    dict[str, Any],
]:
    session = Session()
    monkeypatch.setattr(
        ticket_service, "acquire_scope_locks", session.acquire_scope_locks
    )
    journal = FileJournal()
    media = SimpleNamespace(
        mime="image/jpeg", size_bytes=4, sha256="a" * 64, width=1, height=1
    )
    saved = tmp_path / "inspection.jpg"
    payload = {"candidates": candidates}
    analysis_id = str(uuid4())
    monkeypatch.setattr(
        ticket_service, "_validate_media_batch", AsyncMock(return_value=[media])
    )
    monkeypatch.setattr(ticket_service, "_lock_upload_files", AsyncMock())

    def save_batch(
        validated: Any, *, upload_dir: Any, now: Any, journal: FileJournal
    ) -> list[str]:
        saved.write_bytes(b"test media")
        journal.track_created(saved, saved.stat())
        return [saved.name]

    monkeypatch.setattr(ticket_service, "_save_batch", save_batch)
    monkeypatch.setattr(
        ticket_service,
        "_run_vision_on_file",
        AsyncMock(return_value=(payload, analysis_id, False, None)),
    )
    create_ticket = AsyncMock()
    monkeypatch.setattr(ticket_service, "create_ticket_record", create_ticket)
    if scope is None:
        scope = AsyncMock()
    operation = ticket_service.analyze_ai_candidates_flow(
        cast(AsyncSession, session),
        raw_files=[(b"jpeg", "inspection.jpg", "image/jpeg")],
        lighting_point_id=None,
        facility_asset_id=asset_id,
        region_id=region_id,
        scene_lighting_hint="night",
        actor=cast(Account, SimpleNamespace(id=42, username="inspector")),
        actor_role_code="INSPECTOR",
        has_inspect_scope_fn=scope,
        deny_inspect_scope_fn=session.deny_scope,
        guard_actor_write_fn=session.guard_actor,
        upload_dir=Path(tmp_path),
        max_upload_bytes=1024,
        journal=journal,
    )
    return session, operation, create_ticket, journal, scope, saved, payload


def test_fault_candidate_without_point_is_rejected(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    candidate = {
        "is_fault_candidate": True,
        "candidate_fault_type": "LAMP_OUT",
        "fused_confidence": 0.9,
    }
    session, operation, create_ticket, journal, scope, saved, _ = setup_flow(
        monkeypatch, tmp_path, [candidate]
    )

    with pytest.raises(AppError) as caught:
        asyncio.run(operation)

    assert caught.value.code == VALIDATION_ERROR
    assert caught.value.details == {"field": "lighting_point_id", "region_id": 7}
    scope.assert_awaited_once_with(7)
    session.valid_scope.assert_awaited_once_with((42, 7, "INSPECT"))
    session.guard_actor.assert_awaited_once()
    session.scalar.assert_awaited_once()
    assert (
        cast(Any, session.scalar.await_args).args[0].get_final_froms()[0].name
        == "maintenance_regions"
    )
    create_ticket.assert_not_awaited()
    session.flush.assert_not_awaited()
    assert session.added == []
    assert journal.state is JournalState.OPEN
    assert journal.owned_paths == {saved}
    assert saved.exists()
    session.rollback = AsyncMock()
    asyncio.run(journal.rollback_and_cleanup(cast(AsyncSession, session)))
    session.rollback.assert_awaited_once()
    assert not saved.exists()
    assert journal.owned_paths == set()


@pytest.mark.parametrize("candidates", [[], [{"is_fault_candidate": False}]])
def test_zero_fault_candidates_preserve_evidence_without_ticket(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, candidates: list[dict[str, Any]]
) -> None:
    session, operation, create_ticket, journal, scope, saved, payload = setup_flow(
        monkeypatch, tmp_path, candidates
    )

    ticket, evidences, audits = asyncio.run(operation)

    assert ticket is None
    assert len(evidences) == 1
    evidence = evidences[0]
    assert session.added == [evidence]
    assert evidence.ticket_id is None
    assert evidence.evidence_type == "INSPECTION_PHOTO"
    assert evidence.ai_result_json == payload
    assert evidence.uploaded_by_account_id == 42
    assert len(audits) == 1
    assert audits[0].business_snapshot_json == {
        "zero_candidate": True,
        "evidence_count": 1,
        "target_region_id": 7,
    }
    assert audits[0].ticket_id is None
    scope.assert_awaited_once_with(7)
    session.valid_scope.assert_awaited_once_with((42, 7, "INSPECT"))
    session.guard_actor.assert_awaited_once()
    session.scalar.assert_awaited_once()
    create_ticket.assert_not_awaited()
    session.flush.assert_awaited_once()
    assert journal.state is JournalState.OPEN
    assert journal.owned_paths == {saved}
    assert saved.exists()


def test_asset_only_uses_its_point_and_region_with_two_authorized_regions(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    candidate = {
        "is_fault_candidate": True,
        "candidate_fault_type": "LAMP_OUT",
        "fused_confidence": 0.9,
    }
    session, operation, create_ticket, _, scope, _, _ = setup_flow(
        monkeypatch, tmp_path, [candidate], asset_id=50, region_id=None
    )
    asset = SimpleNamespace(lighting_point_id=101)
    point = SimpleNamespace(id=101, region_id=9, name="现场点")
    session.scalar.side_effect = [asset, point, point, point, asset]
    session.begin_nested = MagicMock()
    transaction = session.begin_nested.return_value
    transaction.__aenter__ = AsyncMock()
    transaction.__aexit__ = AsyncMock(return_value=False)
    authorized = AsyncMock(return_value=[7, 9])
    monkeypatch.setattr(ticket_service, "get_authorized_region_ids", authorized)
    monkeypatch.setattr(
        ticket_service, "_find_active_duplicate_ticket", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(ticket_service, "next_ticket_no", AsyncMock(return_value="T-1"))
    created = SimpleNamespace(id=123)
    create_ticket.return_value = (created, [])

    ticket, evidences, _ = asyncio.run(operation)

    assert ticket is created
    assert evidences[0].ticket_id == 123
    assert cast(Any, create_ticket.await_args).kwargs["region_id"] == 9
    assert cast(Any, create_ticket.await_args).kwargs["lighting_point_id"] == 101
    assert cast(Any, create_ticket.await_args).kwargs["facility_asset_id"] == 50
    assert scope.await_args_list == [call(9), call(9)]
    session.valid_scope.assert_awaited_once_with((42, 9, "INSPECT"))
    session.guard_actor.assert_awaited_once()
    authorized.assert_not_awaited()


def test_asset_region_conflict_is_rejected(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    session, operation, create_ticket, _, scope, _, _ = setup_flow(
        monkeypatch, tmp_path, [], asset_id=50, region_id=7
    )
    session.scalar.side_effect = [
        SimpleNamespace(lighting_point_id=101),
        SimpleNamespace(id=101, region_id=9),
        SimpleNamespace(id=101, region_id=9),
    ]

    with pytest.raises(AppError) as caught:
        asyncio.run(operation)

    assert caught.value.code == VALIDATION_ERROR
    assert caught.value.details == {"point_region_id": 9, "region_id": 7}
    scope.assert_awaited_once_with(9)
    create_ticket.assert_not_awaited()
    session.flush.assert_not_awaited()


def test_unauthorized_asset_rejected_before_region_conflict(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    denied = AppError(FORBIDDEN_REGION_SCOPE, "无区域权限")
    scope = AsyncMock(side_effect=denied)
    session, operation, create_ticket, _, _, _, _ = setup_flow(
        monkeypatch, tmp_path, [], asset_id=50, region_id=7, scope=scope
    )
    session.scalar.side_effect = [
        SimpleNamespace(lighting_point_id=101),
        SimpleNamespace(id=101, region_id=9),
    ]

    with pytest.raises(AppError) as caught:
        asyncio.run(operation)

    assert caught.value is denied
    assert caught.value.code == FORBIDDEN_REGION_SCOPE
    assert caught.value.http_status == 403
    assert caught.value.details is None
    scope.assert_awaited_once_with(9)
    assert session.scalar.await_count == 2
    create_ticket.assert_not_awaited()
    session.flush.assert_not_awaited()


@pytest.mark.parametrize("asset_id,expected_region", [(50, 9), (None, 7)])
def test_zero_candidate_audit_uses_resolved_region(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    asset_id: int | None,
    expected_region: int,
) -> None:
    session, operation, create_ticket, _, scope, _, _ = setup_flow(
        monkeypatch, tmp_path, [], asset_id=asset_id, region_id=None
    )
    authorized = AsyncMock(return_value=[9, 7])
    monkeypatch.setattr(ticket_service, "get_authorized_region_ids", authorized)
    if asset_id is not None:
        point = SimpleNamespace(id=101, region_id=9)
        asset = SimpleNamespace(lighting_point_id=101)
        session.scalar.side_effect = [asset, point, point, point, asset]

    ticket, evidences, audits = asyncio.run(operation)

    assert ticket is None
    assert session.added == evidences
    assert audits[0].business_snapshot_json == {
        "zero_candidate": True,
        "evidence_count": 1,
        "target_region_id": expected_region,
    }
    assert all(item.args == (expected_region,) for item in scope.await_args_list)
    assert scope.await_count == (2 if asset_id else 1)
    session.valid_scope.assert_awaited_once_with((42, expected_region, "INSPECT"))
    session.guard_actor.assert_awaited_once()
    if asset_id:
        authorized.assert_not_awaited()
    else:
        authorized.assert_awaited_once()
    create_ticket.assert_not_awaited()


@pytest.mark.parametrize("granted", [True, False])
def test_zero_candidate_rechecks_scope_after_actor_guard(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, granted: bool
) -> None:
    session, operation, create_ticket, _, scope, _, _ = setup_flow(
        monkeypatch, tmp_path, []
    )
    key = (42, 7, "INSPECT")
    order = Mock()
    order.attach_mock(scope, "scope")
    order.attach_mock(session.guard_actor, "actor")
    order.attach_mock(session.acquire_scope_locks, "acquire")
    order.attach_mock(session.valid_scope, "valid")
    order.attach_mock(session.deny_scope, "deny")
    session.valid_scope.return_value = object() if granted else None
    expected_order = [
        call.scope(7),
        call.actor(),
        call.acquire(session, [(key, "shared")]),
        call.valid(key),
    ]

    if granted:
        asyncio.run(operation)
        session.deny_scope.assert_not_awaited()
    else:
        with pytest.raises(AppError) as caught:
            asyncio.run(operation)
        assert caught.value.code == FORBIDDEN_REGION_SCOPE
        expected_order.append(call.deny(7))
        session.flush.assert_not_awaited()
        assert session.added == []

    assert order.mock_calls == expected_order
    create_ticket.assert_not_awaited()


def test_zero_candidate_mock_session_adds_audit_and_evidence_before_commit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Verify session calls only; PostgreSQL transaction atomicity is not exercised."""
    session, operation, _, journal, _, saved, _ = setup_flow(monkeypatch, tmp_path, [])
    session.scalar.side_effect = [True, 7]
    session.execute = AsyncMock(side_effect=AssertionError("unexpected execute call"))

    async def commit() -> None:
        assert len(session.added) == 2
        assert session.added[1].business_snapshot_json["target_region_id"] == 7

    session.commit = AsyncMock(side_effect=commit)
    session.rollback = AsyncMock()
    lookup = AsyncMock(return_value=None)
    monkeypatch.setattr(idempotency, "_find_completed_2xx_record", lookup)

    async def handler(tx: AsyncSession) -> idempotency.IdempotentOutcome:
        assert tx is cast(Any, session)
        _, evidences, audits = await operation
        assert session.added == evidences
        audit = audits[0]
        return idempotency.IdempotentOutcome(
            status_code=200,
            body={},
            action=audit.action,
            resource_type=audit.resource_type,
            business_snapshot_json=audit.business_snapshot_json,
        )

    response = asyncio.run(
        idempotency.run_idempotent(
            cast(AsyncSession, session),
            actor=cast(Account, SimpleNamespace(id=42, username="inspector")),
            actor_role_code="INSPECTOR",
            authenticated_token_version=1,
            method="POST",
            path="/api/v1/tickets/ai-candidates",
            idempotency_key=str(uuid4()),
            payload_hash="a" * 64,
            request_id=str(uuid4()),
            client_ip=None,
            user_agent=None,
            handler=handler,
            media_journal=journal,
        )
    )

    assert response.status_code == 200
    assert len(session.added) == 2
    assert session.added[0].ticket_id is None
    assert session.added[1].business_snapshot_json["target_region_id"] == 7
    assert session.flush.await_count == 2
    assert session.scalar.await_count == 2
    assert "pg_try_advisory_xact_lock" in str(session.scalar.await_args_list[0].args[0])
    assert (
        session.scalar.await_args_list[1].args[0].get_final_froms()[0].name
        == "maintenance_regions"
    )
    assert lookup.await_count == 2
    assert all(item.args[0] is session for item in lookup.await_args_list)
    session.execute.assert_not_awaited()
    session.commit.assert_awaited_once()
    session.rollback.assert_not_awaited()
    assert journal.state is JournalState.COMMITTED
    assert saved.exists()
    assert journal.owned_paths == {saved}


def test_ai_service_enforces_configured_file_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ticket_service, "MAX_FILES_PER_REQUEST", 2)
    monkeypatch.setattr(
        ticket_service,
        "async_validate_and_normalize_image",
        AsyncMock(
            side_effect=[SimpleNamespace(sha256="a"), SimpleNamespace(sha256="b")]
        ),
    )
    files: list[tuple[bytes, str | None, str | None]] = [
        (b"data", "a.jpg", "image/jpeg")
    ] * 2
    assert (
        len(
            asyncio.run(
                ticket_service._validate_media_batch(
                    files, min_count=1, max_upload_bytes=1024
                )
            )
        )
        == 2
    )
    with pytest.raises(AppError) as caught:
        asyncio.run(
            ticket_service._validate_media_batch(
                files + files[:1], min_count=1, max_upload_bytes=1024
            )
        )
    assert caught.value.code == TOO_MANY_FILES


def test_prevalidated_media_count_must_match_raw_files() -> None:
    with pytest.raises(ValueError, match="validated_files must match raw_files"):
        asyncio.run(
            ticket_service._validate_media_batch(
                [(b"data", "a.jpg", "image/jpeg")],
                min_count=1,
                max_upload_bytes=1024,
                validated_files=[],
            )
        )


def test_ai_endpoint_enforces_configured_file_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Form:
        def __init__(self, count: int) -> None:
            self.count = count

        def getlist(self, key: str) -> list[object]:
            assert key == "files"
            return [object()] * self.count

    class AcceptedCount(Exception):
        pass

    monkeypatch.setattr(tickets, "MAX_FILES_PER_REQUEST", 2)
    monkeypatch.setattr(
        tickets,
        "get_settings",
        Mock(return_value=SimpleNamespace(max_upload_size_bytes=1024)),
    )
    monkeypatch.setattr(tickets, "_reject_oversized_body", Mock())
    monkeypatch.setattr(tickets, "reject_stream_fields", Mock())
    monkeypatch.setattr(
        tickets, "_read_capped_file", AsyncMock(side_effect=AcceptedCount)
    )

    def request(count: int) -> Any:
        context = MagicMock()
        context.__aenter__ = AsyncMock(return_value=Form(count))
        context.__aexit__ = AsyncMock(return_value=False)
        return SimpleNamespace(form=Mock(return_value=context))

    with pytest.raises(AcceptedCount):
        asyncio.run(
            tickets.create_ai_candidates(
                request(2), None, cast(Any, None), cast(Any, None), cast(Any, None)
            )
        )
    with pytest.raises(AppError) as caught:
        asyncio.run(
            tickets.create_ai_candidates(
                request(3), None, cast(Any, None), cast(Any, None), cast(Any, None)
            )
        )
    assert caught.value.code == TOO_MANY_FILES
