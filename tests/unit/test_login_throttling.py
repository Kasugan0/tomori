from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI, Request

from tomori.api.deps import RequestContext
from tomori.api.v1 import auth as auth_api
from tomori.schemas.auth import LoginIn
from tomori.services import auth
from tomori.services.exceptions import INVALID_CREDENTIALS, AppError
from tomori.services.login_limit import LoginLimiter


def test_limiter_is_per_source_bounded_and_expires(monkeypatch):
    now = [100.0]
    monkeypatch.setattr("tomori.services.login_limit.monotonic", lambda: now[0])
    limiter = LoginLimiter(limit=2, window=10, capacity=2)
    assert limiter.check("a") == 0
    assert limiter.check("a") == 0
    assert limiter.check("a") == 10
    assert limiter.check("b") == 0
    assert limiter.check("c") == 10
    now[0] += 10
    assert limiter.check("c") == 0
    assert len(limiter._clients) == 1


@pytest.mark.asyncio
async def test_missing_account_runs_password_verification(monkeypatch):
    seen = []
    monkeypatch.setattr(
        auth,
        "verify_password",
        lambda plain, hashed: seen.append((plain, hashed)) or False,
    )
    session = SimpleNamespace(scalar=AsyncMock(return_value=None))
    with pytest.raises(AppError) as exc:
        await auth.authenticate_account(session, username="missing", secret="wrong")
    assert exc.value.code == INVALID_CREDENTIALS
    assert seen == [("wrong", auth._DUMMY_PASSWORD_HASH)]


@pytest.mark.asyncio
async def test_login_throttles_by_source_and_app(monkeypatch):
    monkeypatch.setattr(
        auth_api,
        "authenticate_account",
        AsyncMock(side_effect=AppError(INVALID_CREDENTIALS, "bad")),
    )
    monkeypatch.setattr(auth_api, "record_audit_independently", AsyncMock())
    app = FastAPI()
    app.state.login_limiter = LoginLimiter(limit=1)
    request = Request(
        {
            "type": "http",
            "app": app,
            "method": "POST",
            "path": "/auth/login",
            "headers": [],
        }
    )
    payload = LoginIn(username="someone", password="incorrect")
    ctx = RequestContext("id", "POST", "/auth/login", "192.0.2.1", None)
    with pytest.raises(AppError):
        await auth_api.login(payload, request, None, ctx)
    response = await auth_api.login(payload, request, None, ctx)
    assert response.status_code == 429
    assert int(response.headers["retry-after"]) > 0
    other = RequestContext("id", "POST", "/auth/login", "192.0.2.2", None)
    with pytest.raises(AppError):
        await auth_api.login(payload, request, None, other)
    assert auth_api.authenticate_account.await_count == 2


def test_create_app_uses_configured_login_limits(monkeypatch):
    from tomori import main

    settings = SimpleNamespace(
        login_rate_limit_attempts=7,
        login_rate_limit_window_seconds=11,
        max_upload_size_bytes=1,
        cors_origin_list=[],
    )
    monkeypatch.setattr(main, "get_settings", lambda: settings)
    app = main.create_app()
    limiter = app.state.login_limiter
    assert limiter.limit == 7
    assert limiter.window == 11
