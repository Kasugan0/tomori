import asyncio
from typing import cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from tomori.api import idempotency
from tomori.models.account import Account


class RollbackSession:
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.finished = False
        self.calls = 0
        self.failure: RuntimeError | None = None

    async def scalar(self, *args: object, **kwargs: object) -> bool:
        return True

    async def rollback(self) -> None:
        self.calls += 1
        self.started.set()
        await self.release.wait()
        self.finished = True
        if self.failure is not None:
            raise self.failure


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["non2xx", "exception", "cancel", "rollback-fail"])
async def test_double_cancel_joins_one_rollback(
    monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    session = RollbackSession()
    if mode == "rollback-fail":
        session.failure = RuntimeError("rollback failed")
    original: BaseException = (
        asyncio.CancelledError("first cancel")
        if mode == "cancel"
        else RuntimeError("business")
    )

    async def no_record(*args: object, **kwargs: object) -> None:
        return None

    async def handler(session: AsyncSession) -> idempotency.IdempotentOutcome:
        if mode not in ("non2xx", "rollback-fail"):
            raise original
        return idempotency.IdempotentOutcome(
            status_code=422, body={}, action="CREATE", resource_type="ticket"
        )

    monkeypatch.setattr(idempotency, "_find_completed_2xx_record", no_record)
    task = asyncio.create_task(
        idempotency.run_idempotent(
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
        )
    )
    await session.started.wait()
    if mode != "rollback-fail":
        task.cancel("second")
        await asyncio.sleep(0)
        task.cancel("third")
        await asyncio.sleep(0)
    assert not task.done() and session.calls == 1
    session.release.set()
    with pytest.raises(BaseException) as caught:
        await task
    assert session.finished and session.calls == 1
    if mode == "non2xx":
        assert isinstance(caught.value, asyncio.CancelledError)
        assert caught.value.args == ("second",)
    elif mode == "rollback-fail":
        assert caught.value is session.failure
    else:
        assert caught.value is original
