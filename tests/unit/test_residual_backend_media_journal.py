import asyncio
import os
import threading
from pathlib import Path
from typing import cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from tomori.api import idempotency
from tomori.models.account import Account
from tomori.services.media_journal import FileJournal, JournalState


class FakeSession:
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.rolled_back = False
        self.fail = False

    async def commit(self) -> None:
        self.started.set()
        await self.release.wait()
        if self.fail:
            raise RuntimeError("commit failed")

    async def rollback(self) -> None:
        self.rolled_back = True

    async def scalar(self, *args: object, **kwargs: object) -> bool:
        return True

    def add(self, item: object) -> None:
        raise RuntimeError("audit failed")


@pytest.mark.asyncio
async def test_commit_cancellation_preserves_files_and_joins(tmp_path: Path) -> None:
    journal = FileJournal()
    _, path = journal.reserve_annotation(tmp_path)
    session = FakeSession()
    task = asyncio.create_task(journal.commit(cast(AsyncSession, session)))
    await session.started.wait()
    task.cancel()
    await asyncio.sleep(0)
    task.cancel()
    assert not task.done()
    session.release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert journal.state is JournalState.UNKNOWN
    await journal.rollback_and_cleanup(cast(AsyncSession, session))
    assert session.rolled_back and path.exists()


@pytest.mark.asyncio
async def test_commit_success_and_failure(tmp_path: Path) -> None:
    for failure in (False, True):
        journal = FileJournal()
        _, path = journal.reserve_annotation(tmp_path)
        session = FakeSession()
        session.fail = failure
        session.release.set()
        if failure:
            with pytest.raises(RuntimeError, match="commit failed"):
                await journal.commit(cast(AsyncSession, session))
        else:
            await journal.commit(cast(AsyncSession, session))
        await journal.rollback_and_cleanup(cast(AsyncSession, session))
        assert path.exists()
        assert journal.state is (
            JournalState.UNKNOWN if failure else JournalState.COMMITTED
        )


@pytest.mark.asyncio
async def test_worker_cancel_waits_before_cleanup(tmp_path: Path) -> None:
    journal = FileJournal()
    _, path = journal.reserve_annotation(tmp_path)
    started = threading.Event()
    release = threading.Event()

    def worker() -> None:
        started.set()
        release.wait(timeout=5)
        path.write_text("done")

    task = asyncio.create_task(journal.run_worker(worker))
    assert await asyncio.to_thread(started.wait, 2)
    task.cancel()
    await asyncio.sleep(0)
    task.cancel()
    assert not task.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    session = FakeSession()
    await journal.rollback_and_cleanup(cast(AsyncSession, session))
    assert session.rolled_back and not path.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_audit", [False, True])
async def test_precommit_failure_rolls_back_before_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fail_audit: bool
) -> None:
    journal = FileJournal()
    _, path = journal.reserve_annotation(tmp_path)
    session = FakeSession()

    async def no_record(*args: object, **kwargs: object) -> None:
        return None

    async def handler(session: AsyncSession) -> idempotency.IdempotentOutcome:
        return idempotency.IdempotentOutcome(
            status_code=200,
            body={"value": "valid" if fail_audit else object()},
            action="CREATE",
            resource_type="ticket",
        )

    monkeypatch.setattr(idempotency, "_find_completed_2xx_record", no_record)
    with pytest.raises(RuntimeError if fail_audit else TypeError):
        await idempotency.run_idempotent(
            cast(AsyncSession, session),
            actor=Account(id=1, username="user"),
            actor_role_code="ADMIN",
            authenticated_token_version=0,
            method="POST",
            path="/test",
            idempotency_key="test-key",
            payload_hash="hash",
            request_id="trace",
            client_ip=None,
            user_agent=None,
            handler=handler,
            media_journal=journal,
        )
    assert session.rolled_back and not session.started.is_set() and not path.exists()


def test_annotation_identity_retries_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    journal = FileJournal()
    real_fstat = os.fstat
    calls = 0

    def transient_stat(fd: int) -> os.stat_result:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OSError("transient")
        return real_fstat(fd)

    monkeypatch.setattr("tomori.services.media_journal.os.fstat", transient_stat)
    _, path = journal.reserve_annotation(tmp_path)
    assert calls == 2
    journal.discard_owned(path)
    assert not path.exists()


def test_annotation_identity_failure_records_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    journal = FileJournal()
    failure = OSError("fstat failed")

    def fail_stat(fd: int) -> os.stat_result:
        raise failure

    with monkeypatch.context() as patch:
        patch.setattr("tomori.services.media_journal.os.fstat", fail_stat)
        try:
            journal.reserve_annotation(tmp_path)
        except OSError as caught:
            assert caught is failure
        else:
            pytest.fail("expected fstat failure")
    leftovers = list((tmp_path / "vision").iterdir())
    assert len(leftovers) == 1 and str(leftovers[0]) in caplog.text
    assert not journal.owned_paths


def test_discard_requires_ownership(tmp_path: Path) -> None:
    journal = FileJournal()
    _, path = journal.reserve_annotation(tmp_path)
    assert path.parent == tmp_path / "vision"
    assert path.name.endswith("_annotated.jpg")
    journal.discard_owned(path)
    assert not path.exists()
    with pytest.raises(ValueError):
        journal.discard_owned(path)


def test_replacement_before_registration_keeps_original_identity(
    tmp_path: Path,
) -> None:
    journal = FileJournal()
    path = tmp_path / "created.jpg"
    with path.open("xb") as created:
        original = os.fstat(created.fileno())
        path.rename(tmp_path / "original.jpg")
        path.write_text("replacement")
        journal.track_created(path, original)
    with pytest.raises(RuntimeError, match="identity changed"):
        journal.discard_owned(path)
    assert path.read_text() == "replacement"


def test_replaced_file_is_not_deleted(tmp_path: Path) -> None:
    journal = FileJournal()
    _, path = journal.reserve_annotation(tmp_path)
    path.rename(path.with_suffix(".old"))
    path.write_text("replacement")
    with pytest.raises(RuntimeError, match="identity changed"):
        journal.discard_owned(path)
    assert path.read_text() == "replacement"
