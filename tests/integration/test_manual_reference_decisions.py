"""Manual reports preserve optional decisions on orphan reference evidence."""

import asyncio
import hashlib
import io
import json
from pathlib import Path
from typing import Any

import pytest
from httpx import AsyncClient
from PIL import Image
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from integration.conftest import (
    auth_headers_for,
    make_night_normal_lit_png,
    new_idem_key,
)
from integration.test_candidate_persistence_regression import _audit_rows, _point_id
from tomori.models.audit_log import AuditLog
from tomori.models.fault_evidence import FaultEvidence
from tomori.models.fault_ticket import FaultTicket


async def _orphan(
    client: AsyncClient, headers: dict[str, str], point: int, *, variant: bool = False
) -> tuple[int, str]:
    image = make_night_normal_lit_png()
    if variant:
        with Image.open(io.BytesIO(image)) as original:
            original.putpixel((0, 0), (255, 0, 0))
            output = io.BytesIO()
            original.save(output, format="PNG")
            image = output.getvalue()
    response = await client.post(
        "/api/v1/tickets/ai-candidates",
        data={"lighting_point_id": str(point), "scene_lighting_hint": "night"},
        files={"files": ("normal.png", image, "image/png")},
        headers={**headers, "Idempotency-Key": new_idem_key("ref-orphan")},
    )
    assert response.status_code == 200, response.text
    assert response.json()["ticket"] is None
    evidence = response.json()["evidences"][0]
    candidate = next(
        c
        for c in evidence["ai_result_json"]["candidates"]
        if not c["is_fault_candidate"]
    )
    return evidence["id"], candidate["candidate_id"]


async def test_manual_decision_validation_audit_idempotency_and_rollback(
    api_client: AsyncClient, async_engine: AsyncEngine, isolated_upload_dir: Path
) -> None:
    admin = await auth_headers_for(api_client, "admin")
    inspector = await auth_headers_for(api_client, "inspector1")
    point = await _point_id(api_client, admin, "SL-ZZ-JS-0001")
    evidence, candidate = await _orphan(api_client, inspector, point)
    second_evidence, second_candidate = await _orphan(
        api_client, inspector, point, variant=True
    )
    assert second_evidence != evidence
    async with AsyncSession(async_engine) as session:
        hashes = (
            await session.scalars(
                select(FaultEvidence.sha256).where(
                    FaultEvidence.id.in_([evidence, second_evidence])
                )
            )
        ).all()
        assert len(hashes) == 2 and len(set(hashes)) == 2
    other_evidence, other_candidate = await _orphan(api_client, admin, point)
    decision = {
        "evidence_id": evidence,
        "candidate_id": candidate,
        "decision": "rejected",
    }
    second_decision = {
        "evidence_id": second_evidence,
        "candidate_id": second_candidate,
        "decision": "confirmed",
    }
    payload = {
        "lighting_point_id": point,
        "fault_type": "OTHER",
        "title": "reference manual",
        "evidence_ids": [evidence, second_evidence],
        "candidate_decisions": [decision, second_decision],
    }
    key = new_idem_key("ref-manual")

    async def persisted_state() -> tuple[
        list[dict[str, Any]],
        list[dict[str, Any]],
        list[dict[str, Any]],
        dict[str, bytes],
    ]:
        async with AsyncSession(async_engine) as session:
            evidence_rows = [
                dict(row)
                for row in (
                    await session.execute(
                        select(FaultEvidence.__table__).order_by(FaultEvidence.id)
                    )
                ).mappings()
            ]
            tickets = [
                dict(row)
                for row in (
                    await session.execute(
                        select(FaultTicket.__table__).order_by(FaultTicket.id)
                    )
                ).mappings()
            ]
            success_audits = [
                dict(row)
                for row in (
                    await session.execute(
                        select(AuditLog.__table__)
                        .where(
                            AuditLog.response_status >= 200,
                            AuditLog.response_status < 300,
                        )
                        .order_by(AuditLog.id)
                    )
                ).mappings()
            ]
        files = await asyncio.to_thread(
            lambda: {
                str(path.relative_to(isolated_upload_dir)): path.read_bytes()
                for path in isolated_upload_dir.rglob("*")
                if path.is_file()
            }
        )
        return evidence_rows, tickets, success_audits, files

    before = await persisted_state()
    evidence_rows, _, _, before_files = before
    assert {row["id"] for row in evidence_rows} == {
        evidence,
        second_evidence,
        other_evidence,
    }
    expected_paths: set[str] = set()
    for row in evidence_rows:
        assert row["ticket_id"] is None
        assert row["analysis_id"] is not None
        raw_path = row["storage_path"]
        annotated_path = f"vision/{row['analysis_id']}_annotated.jpg"
        expected_paths.update((raw_path, annotated_path))

        raw_bytes = before_files[raw_path]
        assert hashlib.sha256(raw_bytes).hexdigest() == row["sha256"]
        assert len(raw_bytes) == row["file_size_bytes"]
        size = (row["image_width"], row["image_height"])
        with Image.open(io.BytesIO(raw_bytes)) as raw:
            assert raw.format == "PNG" and raw.size == size
            expected_pixel = (
                (255, 0, 0) if row["id"] == second_evidence else (10, 10, 15)
            )
            assert raw.getpixel((0, 0)) == expected_pixel
        with Image.open(io.BytesIO(before_files[annotated_path])) as annotated:
            assert annotated.format == "JPEG" and annotated.size == size
            annotated.load()

    assert len(expected_paths) == 6
    assert before_files.keys() == expected_paths
    for invalid in (
        [decision, decision],
        [{**decision, "candidate_id": "unknown"}],
        [
            {
                "evidence_id": other_evidence,
                "candidate_id": other_candidate,
                "decision": "rejected",
            }
        ],
    ):
        response = await api_client.post(
            "/api/v1/tickets",
            json={**payload, "candidate_decisions": invalid},
            headers={**inspector, "Idempotency-Key": key},
        )
        assert response.status_code == 422, response.text
        assert await persisted_state() == before
    foreign = await api_client.post(
        "/api/v1/tickets",
        json={
            **payload,
            "evidence_ids": [other_evidence],
            "candidate_decisions": [
                {
                    "evidence_id": other_evidence,
                    "candidate_id": other_candidate,
                    "decision": "rejected",
                }
            ],
        },
        headers={**inspector, "Idempotency-Key": key},
    )
    assert foreign.status_code == 422, foreign.text
    assert await persisted_state() == before
    created = await api_client.post(
        "/api/v1/tickets", json=payload, headers={**inspector, "Idempotency-Key": key}
    )
    assert created.status_code == 201, created.text
    assert created.json()["fault_type"] == "OTHER"
    after_create = await persisted_state()
    assert after_create[3] == before_files
    replay = await api_client.post(
        "/api/v1/tickets", json=payload, headers={**inspector, "Idempotency-Key": key}
    )
    assert replay.status_code == 201 and replay.json() == created.json()
    assert replay.headers.get("x-idempotent-replay") == "true"
    assert await persisted_state() == after_create
    mismatch = await api_client.post(
        "/api/v1/tickets",
        json={
            **payload,
            "candidate_decisions": [{**decision, "decision": "confirmed"}],
        },
        headers={**inspector, "Idempotency-Key": key},
    )
    assert (
        mismatch.status_code == 422
        and mismatch.json()["error"]["code"] == "IDEMPOTENCY_PAYLOAD_MISMATCH"
    )
    assert await persisted_state() == after_create
    audits = await _audit_rows(async_engine, created.json()["id"])
    snapshot = next(
        a.business_snapshot_json for a in audits if a.action == "TICKET_CREATED"
    )
    assert snapshot is not None
    assert {
        (entry["evidence_id"], entry["candidate_id"], entry["decision"])
        for entry in snapshot["candidate_decisions"]
    } == {
        (evidence, candidate, "rejected"),
        (second_evidence, second_candidate, "confirmed"),
    }
    assert sum(a.action == "TICKET_CREATED" for a in audits) == 1
    async with AsyncSession(async_engine) as session:
        ticket = await session.get(FaultTicket, created.json()["id"])
        assert ticket is not None and ticket.fault_type == "OTHER"
        rows = (
            await session.scalars(
                select(FaultEvidence).where(
                    FaultEvidence.id.in_([evidence, second_evidence])
                )
            )
        ).all()
        assert len(rows) == 2
        assert all(row.ticket_id == ticket.id for row in rows)
        assert await session.scalar(select(func.count(FaultTicket.id))) == 1


@pytest.mark.parametrize("id_format", ["array", "comma"])
async def test_manual_multipart_decisions_and_omitted_compatibility(
    api_client: AsyncClient, async_engine: AsyncEngine, id_format: str
) -> None:
    admin = await auth_headers_for(api_client, "admin")
    inspector = await auth_headers_for(api_client, "inspector1")
    point = await _point_id(api_client, admin, "SL-ZZ-JS-0002")
    evidence, candidate = await _orphan(api_client, inspector, point)
    second_evidence, _ = await _orphan(api_client, inspector, point, variant=True)
    assert evidence != second_evidence
    evidence_ids = [evidence, second_evidence]
    decision = {
        "evidence_id": evidence,
        "candidate_id": candidate,
        "decision": "modified",
        "fault_type": "LAMP_OUT",
    }
    response = await api_client.post(
        "/api/v1/tickets",
        files={
            "lighting_point_id": (None, str(point)),
            "fault_type": (None, "OTHER"),
            "title": (None, "multipart reference"),
            "evidence_ids": (
                None,
                json.dumps(evidence_ids)
                if id_format == "array"
                else ",".join(map(str, evidence_ids)),
            ),
            "candidate_decisions": (None, json.dumps([decision])),
        },
        headers={**inspector, "Idempotency-Key": new_idem_key("ref-multi")},
    )
    assert response.status_code == 201, response.text
    assert response.json()["fault_type"] == "OTHER"
    audit = next(
        a
        for a in await _audit_rows(async_engine, response.json()["id"])
        if a.action == "TICKET_CREATED"
    )
    assert audit.business_snapshot_json is not None
    assert (
        audit.business_snapshot_json["candidate_decisions"][0]["fault_type"]
        == "LAMP_OUT"
    )
    async with AsyncSession(async_engine) as session:
        bound_ids = (
            await session.scalars(
                select(FaultEvidence.id).where(
                    FaultEvidence.ticket_id == response.json()["id"]
                )
            )
        ).all()
        assert set(bound_ids) == set(evidence_ids)
    another_point = await _point_id(api_client, admin, "SL-ZZ-JS-0001")
    plain = await api_client.post(
        "/api/v1/tickets",
        json={
            "lighting_point_id": another_point,
            "fault_type": "LAMP_OUT",
            "title": "without decisions",
        },
        headers={**inspector, "Idempotency-Key": new_idem_key("ref-plain")},
    )
    assert plain.status_code == 201, plain.text


async def test_invalid_decisions_without_evidence_and_malformed_multipart(
    api_client: AsyncClient, async_engine: AsyncEngine
) -> None:
    admin = await auth_headers_for(api_client, "admin")
    inspector = await auth_headers_for(api_client, "inspector1")
    point = await _point_id(api_client, admin, "SL-ZZ-JS-0001")
    key = new_idem_key("manual-invalid")
    decision = {
        "evidence_id": 999999,
        "candidate_id": "unknown",
        "decision": "rejected",
    }
    payload = {
        "lighting_point_id": point,
        "fault_type": "OTHER",
        "title": "invalid decisions",
    }
    invalid = await api_client.post(
        "/api/v1/tickets",
        json={**payload, "candidate_decisions": [decision]},
        headers={**inspector, "Idempotency-Key": key},
    )
    assert invalid.status_code == 422, invalid.text
    malformed = await api_client.post(
        "/api/v1/tickets",
        files={
            "lighting_point_id": (None, str(point)),
            "fault_type": (None, "OTHER"),
            "title": (None, "invalid multipart"),
            "candidate_decisions": (None, "[bad"),
        },
        headers={**inspector, "Idempotency-Key": key},
    )
    assert malformed.status_code == 422, malformed.text
    for invalid_ids in (
        "[bad",
        "abc",
        '[1,"x"]',
        "[1e309]",
        "[1.5]",
        "[true]",
        "[0]",
        "[-1]",
        "1,abc",
    ):
        malformed_ids = await api_client.post(
            "/api/v1/tickets",
            files={
                "lighting_point_id": (None, str(point)),
                "fault_type": (None, "OTHER"),
                "title": (None, "invalid evidence IDs"),
                "evidence_ids": (None, invalid_ids),
            },
            headers={**inspector, "Idempotency-Key": key},
        )
        assert malformed_ids.status_code == 422, malformed_ids.text
    for invalid_value in (True, 0, -1, 1.0, "1", None):
        invalid_json = await api_client.post(
            "/api/v1/tickets",
            json={**payload, "evidence_ids": [invalid_value]},
            headers={**inspector, "Idempotency-Key": key},
        )
        assert invalid_json.status_code == 422, invalid_json.text
        invalid_decision = await api_client.post(
            "/api/v1/tickets",
            json={
                **payload,
                "candidate_decisions": [{**decision, "evidence_id": invalid_value}],
            },
            headers={**inspector, "Idempotency-Key": key},
        )
        assert invalid_decision.status_code == 422, invalid_decision.text
    async with AsyncSession(async_engine) as session:
        assert await session.scalar(select(func.count(FaultTicket.id))) == 0
    valid = await api_client.post(
        "/api/v1/tickets", json=payload, headers={**inspector, "Idempotency-Key": key}
    )
    assert valid.status_code == 201, valid.text
