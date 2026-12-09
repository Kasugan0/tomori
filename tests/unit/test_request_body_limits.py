from collections.abc import Awaitable, Callable

import pytest
from fastapi.testclient import TestClient

from tomori.main import RequestBodyLimitError, RequestBodyLimitMiddleware, create_app


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "content_type", "limit"),
    [
        ("/api/v1/auth/login", "application/json", 16 * 1024),
        ("/api/v1/tickets", "application/json", 1024 * 1024),
        ("/api/v1/other", "multipart/form-data", 1024 * 1024),
        ("/api/v1/tickets", "multipart/form-data; boundary=x", 2 * 1024 * 1024),
        ("/api/v1/tickets/ai-candidates", "multipart/form-data", 2 * 1024 * 1024),
        ("/api/v1/tickets/42/evidences", "multipart/form-data", 2 * 1024 * 1024),
    ],
)
async def test_streamed_body_limits(path: str, content_type: str, limit: int) -> None:
    async def consume(
        scope: dict[str, object],
        receive: Callable[..., Awaitable[dict[str, object]]],
        send: Callable[..., Awaitable[None]],
    ) -> None:
        while (await receive()).get("more_body"):
            pass

    middleware = RequestBodyLimitMiddleware(consume, max_bytes=2 * 1024 * 1024)
    scope: dict[str, object] = {
        "type": "http",
        "method": "POST",
        "path": path,
        "headers": [(b"content-type", content_type.encode())],
    }

    async def run(size: int) -> None:
        chunks = iter(
            [
                {"type": "http.request", "body": b"x" * size, "more_body": True},
                {"type": "http.request", "body": b"y", "more_body": False},
            ]
        )

        async def receive() -> dict[str, object]:
            return next(chunks)

        async def send(message: dict[str, object]) -> None:
            pass

        await middleware(scope, receive, send)

    await run(limit - 1)
    with pytest.raises(RequestBodyLimitError) as exc:
        await run(limit)
    assert exc.value.details == {"max_bytes": limit}


def test_login_large_body_returns_413() -> None:
    client = TestClient(create_app())
    response = client.post(
        "/api/v1/auth/login",
        content=b'{"username":"' + b"x" * (16 * 1024) + b'"}',
        headers={"content-type": "application/json"},
    )
    assert response.status_code == 413
    assert response.json()["error"]["details"]["max_bytes"] == 16 * 1024
