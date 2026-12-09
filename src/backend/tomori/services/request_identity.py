"""Canonicalize request IDs for audit storage and retain raw IDs in audit metadata."""

from __future__ import annotations

import uuid
from typing import Any

_REQUEST_ID_NAMESPACE = uuid.UUID("fa6fd9d7-6d17-5748-958b-1a0d1f329873")


def canonical_audit_request_id(raw: str | None) -> uuid.UUID:
    if not raw or not raw.strip():
        return uuid.uuid4()
    try:
        return uuid.UUID(raw)
    except ValueError:
        return uuid.uuid5(_REQUEST_ID_NAMESPACE, raw)


def audit_snapshot_with_raw_request_id(
    snapshot: dict[str, Any] | None, raw: str | None
) -> dict[str, Any]:
    result = dict(snapshot or {})
    if raw is None:
        return result
    if "raw_request_id" in result and result["raw_request_id"] != raw:
        raise ValueError("raw_request_id conflicts with audit metadata")
    result["raw_request_id"] = raw
    return result
