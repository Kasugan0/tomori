from __future__ import annotations

import asyncio
import hashlib
import logging
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from email import policy
from email.parser import BytesParser
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any, get_args
from unittest.mock import AsyncMock, MagicMock, Mock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from PIL import Image
from sqlalchemy.ext.asyncio import AsyncSession

from tomori.api import idempotency
from tomori.api.deps import CurrentPrincipal, get_current_principal
from tomori.api.errors import register_exception_handlers
from tomori.api.v1 import tickets
from tomori.db.session import get_session
from tomori.models.account import Account
from tomori.models.audit_log import AuditLog
from tomori.models.fault_evidence import FaultEvidence
from tomori.models.fault_ticket import FaultTicket
from tomori.schemas.common import EvidenceType, SceneLightingHint
from tomori.schemas.ticket import AiCandidatesResponseOut, FaultTicketOut
from tomori.services.exceptions import FORBIDDEN_REGION_SCOPE, AppError
from tomori.services.media_io.images import ALLOWED_IMAGE_MIMES
from tomori.services.media_io.storage import cleanup_files
from tomori.services.seeding import publish_demo_media
from tomori.settings import MAX_FILES_PER_REQUEST


def test_cleanup_logs_failure_and_continues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    blocked = tmp_path / "blocked"
    other = tmp_path / "other"
    blocked.write_bytes(b"one")
    other.write_bytes(b"two")
    original = Path.unlink

    def unlink(path: Path, *, missing_ok: bool = False) -> None:
        if path == blocked:
            raise PermissionError("denied")
        original(path, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", unlink)
    with caplog.at_level(logging.ERROR):
        cleanup_files([blocked, other])
    assert blocked.exists()
    assert not other.exists()
    assert str(blocked) in caplog.text
    assert "PermissionError: denied" in caplog.text


def test_changed_source_fails_before_repairing_historical_evidence(
    tmp_path: Path,
) -> None:
    assets_dir = tmp_path / "assets"
    assets_dir.mkdir()
    upload_dir = tmp_path / "uploads"
    matching = b"matching source"
    historical = b"historical source"
    changed = b"changed source"
    (assets_dir / "matching.png").write_bytes(matching)
    source = assets_dir / "source.png"
    source.write_bytes(changed)
    historical_sha256 = hashlib.sha256(historical).hexdigest()
    assert hashlib.sha256(source.read_bytes()).hexdigest() != historical_sha256
    matching_sha256 = hashlib.sha256(matching).hexdigest()
    result = Mock()
    result.tuples.return_value = (
        ("matching.png", matching_sha256),
        (source.name, historical_sha256),
    )
    session = AsyncMock(spec=AsyncSession)
    session.execute.return_value = result

    with pytest.raises(
        RuntimeError, match=r"Demo asset checksum mismatch: source\.png"
    ):
        asyncio.run(
            publish_demo_media(
                session, upload_dir=upload_dir, demo_assets_dir=assets_dir
            )
        )

    assert not (upload_dir / "demo" / f"{matching_sha256}.jpg").exists()
    assert not (upload_dir / "demo" / f"{historical_sha256}.jpg").exists()
    assert source.read_bytes() == changed


def test_matching_historical_source_repairs_and_existing_conflict_is_preserved(
    tmp_path: Path,
) -> None:
    assets_dir = tmp_path / "assets"
    assets_dir.mkdir()
    upload_dir = tmp_path / "uploads"
    historical = b"historical source"
    historical_sha256 = hashlib.sha256(historical).hexdigest()
    source = assets_dir / "source.png"
    source.write_bytes(historical)
    result = Mock()
    result.tuples.return_value = ((source.name, historical_sha256),)
    session = AsyncMock(spec=AsyncSession)
    session.execute.return_value = result

    assert (
        asyncio.run(
            publish_demo_media(
                session, upload_dir=upload_dir, demo_assets_dir=assets_dir
            )
        )
        == 1
    )
    path = upload_dir / "demo" / f"{historical_sha256}.jpg"
    repaired = path.read_bytes()
    assert repaired == historical
    assert hashlib.sha256(repaired).hexdigest() == historical_sha256

    conflict = b"conflicting evidence"
    path.write_bytes(conflict)
    conflict_sha256 = hashlib.sha256(conflict).hexdigest()
    assert conflict_sha256 != historical_sha256
    with pytest.raises(
        RuntimeError, match="Existing demo media file checksum mismatch"
    ):
        asyncio.run(
            publish_demo_media(
                session, upload_dir=upload_dir, demo_assets_dir=assets_dir
            )
        )

    preserved = path.read_bytes()
    assert preserved == conflict
    assert hashlib.sha256(preserved).hexdigest() == conflict_sha256
    assert source.read_bytes() == historical


_TICKETS = "/api/v1/tickets"
_AI = f"{_TICKETS}/ai-candidates"
_APPEND = f"{_TICKETS}/123/evidences"
_EVIDENCE = "/api/v1/evidence/42"
_CACHE_CONTROL = "private, max-age=3600"
_NOW = datetime(2026, 1, 1, tzinfo=UTC)
_HEADERS = {"Idempotency-Key": "test-media-key"}


@pytest.fixture
def session() -> MagicMock:
    return MagicMock(spec=AsyncSession)


@pytest.fixture
async def client(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, session: MagicMock
) -> AsyncIterator[AsyncClient]:
    app = FastAPI()
    app.include_router(tickets.router, prefix="/api/v1")
    register_exception_handlers(app)
    principal = CurrentPrincipal(Account(id=7, username="inspector"), "INSPECTOR", 0)
    app.dependency_overrides[get_current_principal] = lambda: principal
    app.dependency_overrides[get_session] = lambda: session
    settings = SimpleNamespace(upload_dir=tmp_path, max_upload_size_bytes=2048)
    monkeypatch.setattr(tickets, "get_settings", lambda: settings)
    monkeypatch.setattr(
        idempotency, "_find_replay_record", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(tickets, "guard_actor_write", AsyncMock())
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as http:
        yield http


def _resolve_reference(document: dict[str, Any], node: Any) -> Any:
    while isinstance(node, dict) and "$ref" in node:
        ref = node["$ref"]
        assert ref.startswith("#/")
        node = document
        for part in ref[2:].split("/"):
            node = node[part.replace("~1", "/").replace("~0", "~")]
    return node


def _assert_files(schema: dict[str, Any], *, minimum: int) -> None:
    files = schema["properties"]["files"]
    assert files["type"] == "array"
    assert files["items"] == {"type": "string", "format": "binary"}
    assert files["minItems"] == minimum
    assert files["maxItems"] == MAX_FILES_PER_REQUEST
    assert ("files" in schema["required"]) == (minimum > 0)


async def test_upload_and_image_openapi_contract(client: AsyncClient) -> None:
    response = await client.get("/openapi.json")
    assert response.status_code == 200
    document = response.json()
    paths = document["paths"]

    manual = paths[_TICKETS]["post"]["requestBody"]
    assert manual["required"] is True
    assert set(manual["content"]) == {"application/json", "multipart/form-data"}
    manual_form = manual["content"]["multipart/form-data"]["schema"]
    _assert_files(manual_form, minimum=0)
    assert set(manual_form["required"]) == {"lighting_point_id", "fault_type", "title"}
    assert manual_form["properties"]["candidate_decisions"]["type"] == "string"
    manual_json = _resolve_reference(
        document, manual["content"]["application/json"]["schema"]
    )
    assert manual_json["required"] == manual_form["required"]
    fields = manual_json["properties"]
    assert "files" not in fields
    assert fields["title"]["maxLength"] == 128
    assert fields["evidence_ids"]["items"]["exclusiveMinimum"] == 0
    candidate_array = next(
        option
        for option in fields["candidate_decisions"]["anyOf"]
        if option.get("type") == "array"
    )
    candidate = _resolve_reference(document, candidate_array["items"])
    assert set(candidate["required"]) == {"evidence_id", "candidate_id", "decision"}
    assert candidate["properties"]["decision"]["enum"] == [
        "confirmed",
        "modified",
        "rejected",
    ]

    ai = paths[_AI]["post"]
    for operation, field, values, default in (
        (ai, "scene_lighting_hint", get_args(SceneLightingHint), "auto"),
        (
            paths[f"{_TICKETS}/{{ticket_id}}/evidences"]["post"],
            "evidence_type",
            get_args(EvidenceType),
            "REPAIR_PHOTO",
        ),
    ):
        request_body = operation["requestBody"]
        assert request_body["required"] is True
        assert set(request_body["content"]) == {"multipart/form-data"}
        form = request_body["content"]["multipart/form-data"]["schema"]
        _assert_files(form, minimum=1)
        assert form["properties"][field]["enum"] == list(values)
        assert form["properties"][field]["default"] == default

    ok, created = (ai["responses"][str(code)] for code in (200, 201))
    assert "Location" not in ok.get("headers", {})
    assert created["headers"]["Location"]["schema"]["type"] == "string"
    ok_schema, created_schema = (
        _resolve_reference(document, result["content"]["application/json"]["schema"])
        for result in (ok, created)
    )
    assert ok_schema == created_schema
    assert set(ok_schema["properties"]) == {"ticket", "evidences"}

    for suffix, mimes in (("raw", ALLOWED_IMAGE_MIMES), ("annotated", {"image/jpeg"})):
        responses = paths[f"/api/v1/evidence/{{evidence_id}}/{suffix}"]["get"][
            "responses"
        ]
        for code, content_types in (
            ("200", mimes),
            ("206", mimes | {"multipart/byteranges"}),
        ):
            result = responses[code]
            assert set(result["content"]) == content_types
            assert all(
                media["schema"] == {"type": "string", "format": "binary"}
                for media in result["content"].values()
            )
            assert result["headers"]["Cache-Control"]["example"] == _CACHE_CONTROL
            assert result["headers"]["Accept-Ranges"]["example"] == "bytes"
        for code in ("206", "416"):
            assert (
                responses[code]["headers"]["Content-Range"]["schema"]["type"]
                == "string"
            )
        for code in ("400", "416"):
            assert set(responses[code]["content"]) == {"text/plain"}
        for code in ("401", "403", "404", "422"):
            content = responses[code]["content"]
            assert set(content) == {"application/json"}
            error_schema = _resolve_reference(
                document, content["application/json"]["schema"]
            )
            assert error_schema["required"] == ["error"]


def _image_bytes(format: str = "PNG") -> bytes:
    output = BytesIO()
    Image.new("RGB", (8, 8), "green").save(output, format=format)
    return output.getvalue()


@pytest.fixture
def draft(monkeypatch: pytest.MonkeyPatch) -> FaultTicket:
    out = FaultTicketOut(
        id=123,
        ticket_no="TEST-123",
        region_id=8,
        lighting_point_id=9,
        report_source="AI_CANDIDATE",
        fault_type="LAMP_OUT",
        title="路灯不亮",
        status="AI_CANDIDATE_PENDING",
        reporter_account_id=7,
        confirmed_by_inspector=False,
        is_sla_overdue=False,
        rework_count=0,
        dispatch_reject_count=0,
        created_at=_NOW,
        updated_at=_NOW,
    )
    monkeypatch.setattr(tickets, "_enrich_ticket_out", AsyncMock(return_value=out))
    return FaultTicket(id=out.id)


def _audit(ticket_id: int | None) -> AuditLog:
    return AuditLog(
        action="TEST_MEDIA",
        resource_type="FAULT_TICKET" if ticket_id is not None else "FAULT_EVIDENCE",
        resource_id=ticket_id if ticket_id is not None else 42,
        ticket_id=ticket_id,
    )


def _evidence(content: bytes, *, ticket_id: int | None, kind: str) -> FaultEvidence:
    return FaultEvidence(
        id=42,
        ticket_id=ticket_id,
        evidence_type=kind,
        media_mime="image/png",
        storage_path="evidence.png",
        file_size_bytes=len(content),
        sha256=sha256(content).hexdigest(),
        image_width=8,
        image_height=8,
        ai_is_baseline_mode=False,
        uploaded_by_account_id=7,
        created_at=_NOW,
    )


@pytest.mark.parametrize("mode", ["json", "multipart", "multipart-with-photo"])
async def test_manual_ticket_upload(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, draft: FaultTicket, mode: str
) -> None:
    write = AsyncMock(return_value=(draft, [_audit(draft.id)]))
    monkeypatch.setattr(tickets, "create_manual_ticket_flow", write)
    monkeypatch.setattr(tickets, "_check_manual_report_scope", AsyncMock())
    payload = {
        "lighting_point_id": 9,
        "fault_type": "LAMP_OUT",
        "title": "路灯不亮",
        "evidence_ids": [1, 2, 3, 4],
        "candidate_decisions": [
            {"evidence_id": 1, "candidate_id": "c1", "decision": "confirmed"}
        ],
    }
    photo = _image_bytes()
    expected_files = []
    if mode == "json":
        response = await client.post(_TICKETS, json=payload, headers=_HEADERS)
    else:
        form: list[tuple[str, tuple[None, str] | tuple[str, bytes, str]]] = [
            ("lighting_point_id", (None, "9")),
            ("fault_type", (None, "LAMP_OUT")),
            ("title", (None, "路灯不亮")),
            ("evidence_ids", (None, "1,2")),
            ("evidence_ids", (None, "[3,4]")),
            (
                "candidate_decisions",
                (
                    None,
                    '[{"evidence_id":1,"candidate_id":"c1","decision":"confirmed"}]',
                ),
            ),
        ]
        if mode == "multipart-with-photo":
            form.append(("files", ("photo.png", photo, "image/png")))
            expected_files.append((photo, "photo.png", "image/png"))
        response = await client.post(_TICKETS, files=form, headers=_HEADERS)

    assert response.status_code == 201, response.text
    assert response.headers["Location"] == f"{_TICKETS}/{draft.id}"
    write.assert_awaited_once()
    args = write.await_args_list[0].kwargs
    assert args["evidence_ids"] == [1, 2, 3, 4]
    assert args["candidate_decisions"][0].decision == "confirmed"
    assert args["raw_files"] == expected_files


@pytest.mark.parametrize("with_draft", [False, True])
async def test_ai_candidates_upload_status_and_location(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    draft: FaultTicket,
    with_draft: bool,
) -> None:
    photo = _image_bytes()
    ticket = draft if with_draft else None
    ticket_id = ticket.id if ticket is not None else None
    evidence = _evidence(photo, ticket_id=ticket_id, kind="INSPECTION_PHOTO")
    analyze = AsyncMock(return_value=(ticket, [evidence], [_audit(ticket_id)]))
    monkeypatch.setattr(tickets, "analyze_ai_candidates_flow", analyze)
    response = await client.post(
        _AI,
        data={"scene_lighting_hint": "night", "region_id": "8"},
        files={"files": ("photo.png", photo, "image/png")},
        headers=_HEADERS,
    )
    assert response.status_code == (201 if with_draft else 200), response.text
    assert response.headers.get("Location") == (
        f"{_TICKETS}/{draft.id}" if with_draft else None
    )
    body = AiCandidatesResponseOut.model_validate(response.json())
    assert (body.ticket.id if body.ticket else None) == ticket_id
    assert [item.id for item in body.evidences] == [evidence.id]
    analyze.assert_awaited_once()
    assert analyze.await_args_list[0].kwargs["raw_files"] == [
        (photo, "photo.png", "image/png")
    ]
    assert analyze.await_args_list[0].kwargs["scene_lighting_hint"] == "night"
    assert analyze.await_args_list[0].kwargs["region_id"] == 8


async def test_append_and_serve_ticket_evidence(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    session: MagicMock,
) -> None:
    photo = _image_bytes()
    evidence = _evidence(photo, ticket_id=123, kind="REPAIR_PHOTO")
    upload = AsyncMock(return_value=[evidence])
    monkeypatch.setattr(tickets, "upload_ticket_evidences_flow", upload)
    monkeypatch.setattr(tickets, "_check_evidence_write_access", AsyncMock())
    monkeypatch.setattr(tickets, "check_evidence_read_access", AsyncMock())
    session.scalar.return_value = FaultTicket(id=123)
    response = await client.post(
        _APPEND, files={"files": ("photo.png", photo, "image/png")}
    )
    assert response.status_code == 201, response.text
    assert response.json()[0]["raw_url"] == f"{_EVIDENCE}/raw"
    upload.assert_awaited_once()
    assert upload.await_args_list[0].kwargs["evidence_type"] == "REPAIR_PHOTO"
    assert upload.await_args_list[0].kwargs["raw_files"] == [
        (photo, "photo.png", "image/png")
    ]

    (tmp_path / evidence.storage_path).write_bytes(photo)
    session.scalar.return_value = evidence
    raw = await client.get(f"{_EVIDENCE}/raw")
    assert raw.status_code == 200
    assert raw.content == photo
    assert raw.headers["Content-Type"] == "image/png"
    assert raw.headers["Cache-Control"] == _CACHE_CONTROL

    missing = await client.get(f"{_EVIDENCE}/annotated")
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "EVIDENCE_NOT_ANNOTATED"

    vision = tmp_path / "vision"
    vision.mkdir()
    evidence.analysis_id = uuid4()
    annotated = _image_bytes("JPEG")
    (vision / f"{evidence.analysis_id}_annotated.jpg").write_bytes(annotated)
    result = await client.get(f"{_EVIDENCE}/annotated")
    assert result.status_code == 200
    assert result.content == annotated
    assert result.headers["Content-Type"] == "image/jpeg"
    assert result.headers["Cache-Control"] == _CACHE_CONTROL

    for suffix, content, mime in (
        ("raw", photo, "image/png"),
        ("annotated", annotated, "image/jpeg"),
    ):
        path = f"{_EVIDENCE}/{suffix}"
        partial = await client.get(path, headers={"Range": "bytes=0-3"})
        assert partial.status_code == 206
        assert partial.content == content[:4]
        assert partial.headers["Content-Type"] == mime
        assert partial.headers["Content-Range"] == f"bytes 0-3/{len(content)}"
        assert partial.headers["Accept-Ranges"] == "bytes"
        assert partial.headers["Cache-Control"] == _CACHE_CONTROL

        ranges = await client.get(path, headers={"Range": "bytes=0-1,5-6"})
        assert ranges.status_code == 206
        multipart = BytesParser(policy=policy.default).parsebytes(
            f"Content-Type: {ranges.headers['Content-Type']}\r\n\r\n".encode()
            + ranges.content
        )
        assert multipart.get_content_type() == "multipart/byteranges"
        parts = list(multipart.iter_parts())
        assert len(parts) == 2
        for part, (start, end) in zip(parts, ((0, 1), (5, 6)), strict=True):
            assert part.get_content_type() == mime
            assert part["Content-Range"] == f"bytes {start}-{end}/{len(content)}"
            assert part.get_payload(decode=True) == content[start : end + 1]

        malformed = await client.get(path, headers={"Range": "items=0-3"})
        assert malformed.status_code == 400
        assert malformed.headers["Content-Type"].startswith("text/plain")
        assert malformed.content

        unsatisfied = await client.get(
            path, headers={"Range": f"bytes={len(content)}-"}
        )
        assert unsatisfied.status_code == 416
        assert unsatisfied.headers["Content-Type"].startswith("text/plain")
        assert unsatisfied.headers["Content-Range"] == f"bytes */{len(content)}"
        assert unsatisfied.content == b""

    denied = AsyncMock(side_effect=AppError(FORBIDDEN_REGION_SCOPE, "无权读取证据图片"))
    monkeypatch.setattr(tickets, "check_evidence_read_access", denied)
    for suffix in ("raw", "annotated"):
        forbidden = await client.get(
            f"{_EVIDENCE}/{suffix}", headers={"Range": "items=0-3"}
        )
        assert forbidden.status_code == 403
        assert forbidden.headers["Content-Type"] == "application/json"
        assert forbidden.json()["error"]["code"] == FORBIDDEN_REGION_SCOPE


@pytest.mark.parametrize("path", [_TICKETS, _AI, _APPEND])
async def test_upload_limits_reject_declared_body_and_file_size(
    client: AsyncClient, path: str
) -> None:
    file = ("photo.png", b"x" * 2049, "image/png")
    for declared_size in (None, "2097152"):
        headers = dict(_HEADERS)
        if declared_size is not None:
            headers["Content-Length"] = declared_size
        response = await client.post(path, files={"files": file}, headers=headers)
        assert response.status_code == 413, response.text
        error = response.json()["error"]
        assert error["code"] == "IMAGE_SIZE_EXCEEDED"
        if declared_size is not None:
            assert error["details"]["declared_bytes"] == int(declared_size)
        else:
            assert error["details"]["max_bytes"] == 2048


@pytest.mark.parametrize("path", [_AI, _APPEND])
async def test_multipart_upload_file_count_limits(
    client: AsyncClient, path: str
) -> None:
    empty = await client.post(path, files={"unused_field": (None, "value")})
    assert empty.status_code == 422
    assert empty.json()["error"]["code"] == "NO_FILES"

    file = ("photo.png", _image_bytes(), "image/png")
    too_many = await client.post(
        path, files=[("files", file)] * (MAX_FILES_PER_REQUEST + 1)
    )
    assert too_many.status_code == 422
    assert too_many.json()["error"]["code"] == "TOO_MANY_FILES"
