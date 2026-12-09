"""FR24: zero-quantity materials survive API, audit, and migration round trips."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import psycopg
import pytest
from httpx import AsyncClient
from pydantic import BaseModel, ValidationError
from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession

from integration.conftest import auth_headers_for, new_idem_key
from integration.test_dispatch_boundaries import SAFETY_OK, _create_ticket_and_dispatch
from integration.test_task147_migration_0005 import (
    _ensure_empty,
    _migrate,
    _run,
    _seed,
    _url,
)
from tomori.models.audit_log import AuditLog
from tomori.models.dispatch_record import DispatchRecord
from tomori.models.material_usage import MaterialUsage
from tomori.models.repair_process import RepairProcess
from tomori.schemas.dispatch import CompleteRepairIn, RepairProcessPatchIn

MATERIALS: list[dict[str, Any]] = [
    {
        "material_code": "ZERO",
        "material_name": "零数量",
        "quantity": "0.000",
        "unit": "PCS",
        "unit_price": "3.25",
    },
    {
        "material_code": "POSITIVE",
        "material_name": "正常数量",
        "quantity": "2.500",
        "unit": "M",
        "unit_price": None,
    },
]


def _assert_materials(rows: list[dict[str, Any]]) -> None:
    assert len(rows) == 2
    by_code = {row["material_code"]: row for row in rows}
    assert set(by_code) == {"ZERO", "POSITIVE"}
    for expected in MATERIALS:
        actual = by_code[expected["material_code"]]
        assert actual["material_name"] == expected["material_name"]
        assert Decimal(str(actual["quantity"])) == Decimal(expected["quantity"])
        assert actual["unit"] == expected["unit"]
        assert (
            None if actual["unit_price"] is None else Decimal(str(actual["unit_price"]))
        ) == (
            None if expected["unit_price"] is None else Decimal(expected["unit_price"])
        )


@pytest.mark.parametrize("quantity", [None, "-0.001", "0.0001", "NaN"])
@pytest.mark.parametrize("schema", [CompleteRepairIn, RepairProcessPatchIn])
def test_material_quantity_invalid_contract(
    schema: type[BaseModel], quantity: object
) -> None:
    material = {**MATERIALS[0], "quantity": quantity}
    data: dict[str, Any] = {"materials": [material]}
    if schema is CompleteRepairIn:
        data.update(
            {**SAFETY_OK, "arrived_at": datetime.now(UTC), "repair_summary": "完成"}
        )
    with pytest.raises(ValidationError) as error:
        schema.model_validate(data)
    assert any(e["loc"] == ("materials", 0, "quantity") for e in error.value.errors())


async def _accepted(api_client: AsyncClient) -> tuple[int, int, dict[str, str]]:
    tech = await auth_headers_for(api_client, "tech1")
    ticket_id, dispatch_id = await _create_ticket_and_dispatch(
        api_client, title="FR24 零数量"
    )
    response = await api_client.post(
        f"/api/v1/dispatches/{dispatch_id}/accept",
        headers={**tech, "Idempotency-Key": new_idem_key("zero-accept")},
    )
    assert response.status_code == 200, response.text
    return ticket_id, dispatch_id, tech


async def test_complete_preserves_zero_and_audits_row_count(
    api_client: AsyncClient, async_engine: AsyncEngine
) -> None:
    ticket_id, dispatch_id, tech = await _accepted(api_client)
    response = await api_client.post(
        f"/api/v1/dispatches/{dispatch_id}/complete",
        json={
            **SAFETY_OK,
            "arrived_at": datetime.now(UTC).isoformat(),
            "repair_summary": "完成",
            "materials": MATERIALS,
        },
        headers={**tech, "Idempotency-Key": new_idem_key("zero-complete")},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert len(body["material_usage_ids"]) == 2
    repair_id = body["repair_process_id"]
    detail = await api_client.get(f"/api/v1/repair-processes/{repair_id}", headers=tech)
    assert detail.status_code == 200, detail.text
    _assert_materials(detail.json()["materials"])
    assert {row["id"] for row in detail.json()["materials"]} == set(
        body["material_usage_ids"]
    )
    async with AsyncSession(async_engine) as session:
        rows = (
            await session.scalars(
                select(MaterialUsage).where(
                    MaterialUsage.repair_process_id == repair_id
                )
            )
        ).all()
        assert len(rows) == 2
        assert {row.material_code: row.quantity for row in rows} == {
            "ZERO": Decimal("0.000"),
            "POSITIVE": Decimal("2.500"),
        }
        audits = (
            await session.scalars(
                select(AuditLog).where(
                    AuditLog.ticket_id == ticket_id,
                    AuditLog.action == "REPAIR_COMPLETED",
                )
            )
        ).all()
        snapshots = [
            row.business_snapshot_json
            for row in audits
            if row.business_snapshot_json is not None
            and row.business_snapshot_json.get("repair_process_id") == repair_id
        ]
        assert len(snapshots) == 1
        assert snapshots[0]["material_count"] == 2


async def test_patch_preserves_zero_in_readback_and_audit(
    api_client: AsyncClient, async_engine: AsyncEngine
) -> None:
    ticket_id, dispatch_id, tech = await _accepted(api_client)
    async with AsyncSession(async_engine) as session:
        dispatch = await session.get(DispatchRecord, dispatch_id)
        assert dispatch is not None
        repair = RepairProcess(
            dispatch_record_id=dispatch_id,
            ticket_id=ticket_id,
            technician_account_id=dispatch.technician_account_id,
            arrived_at=datetime.now(UTC),
            electrical_safety_checked=False,
            safety_checklist_json={
                "power_isolated": False,
                "voltage_verified_zero": False,
                "insulation_intact": False,
                "grounding_connected": False,
                "ppe_worn": False,
            },
            safety_note="安全",
            repair_summary="维修中",
        )
        session.add(repair)
        await session.flush()
        repair_id = repair.id
        await session.commit()
    response = await api_client.patch(
        f"/api/v1/repair-processes/{repair_id}",
        json={"materials": MATERIALS},
        headers=tech,
    )
    assert response.status_code == 200, response.text
    _assert_materials(response.json()["materials"])
    detail = await api_client.get(f"/api/v1/repair-processes/{repair_id}", headers=tech)
    assert detail.status_code == 200, detail.text
    _assert_materials(detail.json()["materials"])
    async with AsyncSession(async_engine) as session:
        audits = (
            await session.scalars(
                select(AuditLog).where(
                    AuditLog.resource_type == "REPAIR",
                    AuditLog.resource_id == repair_id,
                    AuditLog.method == "PATCH",
                )
            )
        ).all()
        assert len(audits) == 1
        snapshot = audits[0].business_snapshot_json
        assert snapshot is not None
        assert snapshot["before"]["materials"] == []
        _assert_materials(snapshot["after"]["materials"])


async def _material_state(
    connection: AsyncConnection,
) -> tuple[str, dict[str, str], list[tuple[Any, ...]]]:
    revision = (
        await connection.execute(text("SELECT version_num FROM alembic_version"))
    ).scalar_one()
    constraint_rows = (
        await connection.execute(
            text("""
        SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint
        WHERE conrelid = 'public.material_usages'::regclass
        AND conname IN ('ck_material_usages_quantity_positive',
                        'ck_material_usages_quantity_non_negative')
    """)
        )
    ).all()
    constraints: dict[str, str] = {row[0]: row[1] for row in constraint_rows}
    rows = [
        tuple(row)
        for row in (
            await connection.execute(
                text("""
        SELECT id, repair_process_id, ticket_id, material_code, material_name,
               quantity, unit, unit_price, created_at FROM material_usages ORDER BY id
    """)
            )
        ).all()
    ]
    return revision, constraints, rows


async def _seed_material(connection: AsyncConnection) -> None:
    await connection.execute(
        text("""
        INSERT INTO scope_authorizations (id, account_id, region_id, scope_type)
        VALUES (1, 1, 1, 'REPAIR')
    """)
    )
    await connection.execute(
        text("""
        INSERT INTO dispatch_records
            (id, ticket_id, region_id, technician_account_id, scope_authorization_id,
             dispatched_by_account_id, dispatch_mode, accept_deadline_at)
        VALUES (1, 2, 1, 1, 1, 1, 'MANUAL', now())
    """)
    )
    await connection.execute(
        text("""
        INSERT INTO repair_processes
            (id, dispatch_record_id, ticket_id, technician_account_id, arrived_at,
             safety_checklist_json, safety_note, repair_summary)
        VALUES (1, 1, 2, 1, now(), '{}'::jsonb, 'test', 'test')
    """)
    )
    await connection.execute(
        text(
            """
        INSERT INTO material_usages
            (id, repair_process_id, ticket_id, material_code, """
            """material_name, quantity, unit)
        VALUES (1, 1, 2, 'positive', 'Positive', 1, 'PCS')
    """
        )
    )


async def _reject_quantity(
    connection: AsyncConnection, quantity: int, constraint: str
) -> None:
    with pytest.raises(IntegrityError) as error:
        async with connection.begin_nested():
            await connection.execute(
                text("UPDATE material_usages SET quantity = :q WHERE id = 1"),
                {"q": quantity},
            )
    assert isinstance(error.value.orig, psycopg.Error)
    assert error.value.orig.diag.constraint_name == constraint


async def _insert_zero(connection: AsyncConnection) -> None:
    await connection.execute(
        text(
            """
        INSERT INTO material_usages
            (id, repair_process_id, ticket_id, material_code, """
            """material_name, quantity, unit)
        VALUES (2, 1, 2, 'zero', 'Zero', 0, 'PCS')
    """
        )
    )


async def _delete_zero(connection: AsyncConnection) -> None:
    result = await connection.execute(
        text("DELETE FROM material_usages WHERE id = 2 AND quantity = 0")
    )
    assert result.rowcount == 1


def test_migration_zero_quantity_round_trip() -> None:
    url = _url()
    asyncio.run(_run(url, lambda c: _ensure_empty(c, make_url(url).database)))
    _migrate(url, "upgrade", "0004_business_rules_seed")
    asyncio.run(_run(url, _seed))
    _migrate(url, "upgrade", "0006_point_pole_number")
    asyncio.run(_run(url, _seed_material))
    old = asyncio.run(_run(url, _material_state))
    assert old[0] == "0006_point_pole_number"
    assert set(old[1]) == {"ck_material_usages_quantity_positive"}
    assert len(old[2]) == 1 and old[2][0][5] == 1
    asyncio.run(
        _run(
            url,
            lambda c: _reject_quantity(c, 0, "ck_material_usages_quantity_positive"),
        )
    )
    _migrate(url, "upgrade", "0007_material_nonnegative")
    upgraded = asyncio.run(_run(url, _material_state))
    assert upgraded[0] == "0007_material_nonnegative"
    assert set(upgraded[1]) == {"ck_material_usages_quantity_non_negative"}
    assert upgraded[2] == old[2]
    asyncio.run(
        _run(
            url,
            lambda c: _reject_quantity(
                c, -1, "ck_material_usages_quantity_non_negative"
            ),
        )
    )
    asyncio.run(_run(url, _insert_zero))
    before_failure = asyncio.run(_run(url, _material_state))
    assert len(before_failure[2]) == 2 and before_failure[2][1][5] == 0
    with pytest.raises(
        Exception, match="Cannot downgrade: material_usages contains zero quantities"
    ):
        _migrate(url, "downgrade", "0006_point_pole_number")
    assert asyncio.run(_run(url, _material_state)) == before_failure
    asyncio.run(_run(url, _delete_zero))
    _migrate(url, "downgrade", "0006_point_pole_number")
    assert asyncio.run(_run(url, _material_state)) == old
    _migrate(url, "upgrade", "0007_material_nonnegative")
    assert asyncio.run(_run(url, _material_state)) == upgraded
    asyncio.run(_run(url, _insert_zero))
    asyncio.run(
        _run(
            url,
            lambda c: _reject_quantity(
                c, -1, "ck_material_usages_quantity_non_negative"
            ),
        )
    )
