import uuid

import pytest
from fastapi import FastAPI, Request
from starlette.testclient import TestClient

from tomori.main import RequestIdMiddleware
from tomori.services.request_identity import (
    audit_snapshot_with_raw_request_id,
    canonical_audit_request_id,
)
from tomori.services.state_machine import build_audit_entry


def test_middleware_preserves_safe_raw_and_replaces_invalid() -> None:
    app = FastAPI()
    app.add_middleware(RequestIdMiddleware)

    @app.get("/")
    async def show_id(request: Request) -> dict[str, str]:
        return {"request_id": str(request.state.request_id)}

    client = TestClient(app)
    for supplied in (
        " trace-id ",
        "X" * 256,
        " ",
        "X" * 257,
        "bad\x00value",
        "bad\x85value",
    ):
        response = client.get(
            "/", headers={b"X-Request-ID": supplied.encode("latin-1")}
        )
        result = response.headers["X-Request-ID"]
        assert response.json()["request_id"] == result
        if supplied in (" trace-id ", "X" * 256):
            assert result == supplied
        else:
            assert uuid.UUID(result).version == 4


def test_request_identity_maps_raw_deterministically() -> None:
    raw = " trace-id "
    first = canonical_audit_request_id(raw)
    assert first.version == 5
    assert first == canonical_audit_request_id(raw)
    assert first != canonical_audit_request_id(raw.strip())
    value = uuid.uuid4()
    assert canonical_audit_request_id(str(value).upper()) == value
    assert canonical_audit_request_id(None).version == 4


def test_snapshot_preserves_raw_and_rejects_conflicts() -> None:
    snapshot = {"reason": "example"}
    result = audit_snapshot_with_raw_request_id(snapshot, " trace ")
    assert result == {"reason": "example", "raw_request_id": " trace "}
    assert snapshot == {"reason": "example"}
    assert audit_snapshot_with_raw_request_id(result, " trace ") == result
    assert audit_snapshot_with_raw_request_id(snapshot, None) == snapshot
    with pytest.raises(ValueError):
        audit_snapshot_with_raw_request_id(result, "other")


def test_state_machine_audits_share_raw_mapping() -> None:
    raw = "trace-A"
    first = build_audit_entry(
        action="UPDATE",
        resource_type="ticket",
        resource_id=1,
        ticket_id=1,
        request_id=raw,
        snapshot={"status": "OPEN"},
    )
    second = build_audit_entry(
        action="UPDATE",
        resource_type="ticket",
        resource_id=1,
        ticket_id=1,
        audit_meta={"request_id": raw},
    )
    assert first.request_id == second.request_id == canonical_audit_request_id(raw)
    assert first.business_snapshot_json == {"status": "OPEN", "raw_request_id": raw}
    assert second.business_snapshot_json == {"raw_request_id": raw}
