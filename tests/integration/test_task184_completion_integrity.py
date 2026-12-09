"""Real FR24 migration/commit/API contracts; never provision a database here.

The migration lifecycle requires the same caller-owned, empty UUID4 database and
TASK184_MIGRATION opt-in/instance marker as test_task184_pole_migration. Run this
file alone on that database: it intentionally leaves the production schema at
0010. API cases use the existing separately guarded TEST_DATABASE fixtures.
No prototype DDL, disabled constraints, create_all, or migration stamping is used.
"""

from __future__ import annotations

import asyncio
import multiprocessing
import queue
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psycopg
import pytest
from httpx import AsyncClient
from psycopg import sql
from sqlalchemy import event, text
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from integration.conftest import (
    auth_headers_for,
    new_idem_key,
    ticket_operation_headers,
    verify_disposable_database,
)
from integration.test_api_state_machine import (
    SAFETY_OK,
    _create_manual_ticket,
    _dispatch_to_tech1,
)
from integration.test_task147_migration_0005 import _ensure_empty
from integration.test_task184_pole_migration import PREFIX, _migrate, _run, _url
from tomori.models.repair_process import RepairProcess
from tomori.services.seeding import seed_demo_data

OLD = "0007_material_nonnegative"
NEW = "0010_dispatch_completion_safety"
IDENTITY_FK = "fk_dispatch_records_completed_repair_identity"
SAFE_JSON = (
    '{"power_isolated":true,"voltage_verified_zero":true,'
    '"insulation_intact":true,"grounding_connected":true,"ppe_worn":true}'
)


def _connect(url: str, *, autocommit: bool = False) -> psycopg.Connection[Any]:
    verify_disposable_database(url, PREFIX)
    return psycopg.connect(
        url.replace("postgresql+psycopg://", "postgresql://", 1),
        connect_timeout=5,
        autocommit=autocommit,
        options="-c lock_timeout=2000 -c statement_timeout=8000",
    )


def _snapshot(url: str) -> dict[str, Any]:
    with _connect(url) as conn:
        columns = conn.execute(
            "SELECT table_name, column_name, data_type, udt_name, is_nullable, "
            "column_default, character_maximum_length, numeric_precision, "
            "numeric_scale "
            "FROM information_schema.columns WHERE table_schema='public' "
            "ORDER BY table_name, ordinal_position"
        ).fetchall()
        constraints = conn.execute(
            "SELECT c.relname, p.conname, pg_get_constraintdef(p.oid), "
            "p.condeferrable, p.condeferred, p.convalidated "
            "FROM pg_constraint p JOIN pg_class c ON c.oid=p.conrelid "
            "JOIN pg_namespace n ON n.oid=c.relnamespace "
            "WHERE n.nspname='public' ORDER BY c.relname,p.conname"
        ).fetchall()
        indexes = conn.execute(
            "SELECT tablename,indexname,indexdef FROM pg_indexes "
            "WHERE schemaname='public' ORDER BY tablename,indexname"
        ).fetchall()
        tables = conn.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname='public' ORDER BY "
            "tablename"
        ).fetchall()
        data = {
            name: conn.execute(
                sql.SQL(
                    "SELECT to_jsonb(t) FROM {} t ORDER BY to_jsonb(t)::text"
                ).format(sql.Identifier(name))
            ).fetchall()
            for (name,) in tables
        }
        return {
            "columns": columns,
            "constraints": constraints,
            "indexes": indexes,
            "data": data,
        }


def _revision(state: dict[str, Any]) -> str:
    rows = state["data"]["alembic_version"]
    assert len(rows) == 1
    return str(rows[0][0]["version_num"])


def _seed_old_history(url: str) -> None:
    with _connect(url) as conn:
        conn.execute(
            "INSERT INTO accounts (id,username,password_hash,full_name) "
            "VALUES (1,'completion-tech','unused','Technician'),"
            "(2,'completion-other','unused','Other technician')"
        )
        conn.execute(
            "INSERT INTO maintenance_regions (id,region_code,name) "
            "VALUES (1,'completion-history','Region')"
        )
        conn.execute(
            "INSERT INTO lighting_points "
            "(id,point_code,region_id,name,road_name,longitude,latitude) "
            "VALUES (1,'completion-history-1',1,'Point 1','Road',0,0),"
            "(2,'completion-history-2',1,'Point 2','Road',0,0),"
            "(3,'completion-history-3',1,'Point 3','Road',0,0)"
        )
        conn.execute(
            "INSERT INTO scope_authorizations (id,account_id,region_id,scope_type) "
            "VALUES (1,1,1,'REPAIR')"
        )
        for identifier in (1, 2, 3):
            conn.execute(
                "INSERT INTO fault_tickets "
                "(id,ticket_no,region_id,lighting_point_id,report_source,fault_type,title,"
                "status,reporter_account_id,confirmed_by_inspector,"
                "confirmed_by_inspector_id,confirmed_at,priority) "
                "VALUES (%s,%s,1,%s,'MANUAL_INSPECT','LAMP_OUT','Historical repair',"
                "'IN_REPAIR',1,true,1,'2026-01-01T00:00:00Z','P3')",
                (identifier, f"completion-{identifier}", identifier),
            )
            conn.execute(
                "INSERT INTO dispatch_records "
                "(id,ticket_id,region_id,technician_account_id,scope_authorization_id,"
                "dispatched_by_account_id,dispatch_mode,status,dispatched_at,"
                "accept_deadline_at,accepted_at,completed_at) "
                "VALUES (%s,%s,1,1,1,1,'MANUAL',%s,'2026-01-01T01:00:00Z',"
                "'2026-01-01T02:00:00Z','2026-01-01T01:05:00Z',%s)",
                (
                    identifier,
                    identifier,
                    "COMPLETED" if identifier == 1 else "ACCEPTED",
                    "2026-01-01T03:00:00Z" if identifier == 1 else None,
                ),
            )
            _insert_repair(conn, identifier)
        conn.execute("UPDATE fault_tickets SET status='PENDING_ACCEPTANCE' WHERE id=1")


def _insert_repair(conn: psycopg.Connection[Any], identifier: int) -> None:
    conn.execute(
        "INSERT INTO repair_processes "
        "(id,dispatch_record_id,ticket_id,technician_account_id,arrived_at,"
        "electrical_safety_checked,safety_checklist_json,safety_note,repair_summary,"
        "repair_started_at,repair_finished_at) "
        "VALUES (%s,%s,%s,1,'2026-01-01T01:10:00Z',true,%s::jsonb,'Isolated and "
        "tested',"
        "'Historical safe repair','2026-01-01T01:20:00Z','2026-01-01T02:00:00Z')",
        (identifier, identifier, identifier, SAFE_JSON),
    )


def _assert_single_bad_history(url: str, fault: str) -> None:
    with _connect(url) as conn:
        row = conn.execute(
            "SELECT d.status,d.accepted_at IS NOT NULL,d.completed_at IS NOT NULL,"
            "r.id,r.dispatch_record_id=d.id,r.ticket_id=d.ticket_id,"
            "r.technician_account_id=d.technician_account_id,"
            "r.electrical_safety_checked "
            "FROM dispatch_records d LEFT JOIN repair_processes r "
            "ON r.dispatch_record_id=d.id WHERE d.id=1"
        ).fetchone()
        expected = {
            "missing": ("COMPLETED", True, True, None, None, None, None, None),
            "ticket": ("COMPLETED", True, True, 1, True, False, True, True),
            "technician": ("COMPLETED", True, True, 1, True, True, False, True),
            "false": ("COMPLETED", True, True, 1, True, True, True, False),
        }
        assert row == expected[fault]
        assert conn.execute(
            "SELECT count(*) FROM repair_processes WHERE electrical_safety_checked "
            "AND NOT ((safety_checklist_json->>'power_isolated')::boolean IS TRUE "
            "AND (safety_checklist_json->>'voltage_verified_zero')::boolean IS TRUE "
            "AND (safety_checklist_json->>'insulation_intact')::boolean IS TRUE "
            "AND (safety_checklist_json->>'grounding_connected')::boolean IS TRUE "
            "AND (safety_checklist_json->>'ppe_worn')::boolean IS TRUE "
            "AND length(btrim(safety_note))>0)"
        ).fetchone() == (0,)


def _assert_commit_rejected(url: str, statement: str) -> None:
    before = _snapshot(url)
    with _connect(url) as conn:
        conn.execute(statement)
        # An execute-time exception is deliberately outside this assertion.
        with pytest.raises(psycopg.errors.ForeignKeyViolation) as failure:
            conn.commit()
        assert failure.value.diag.constraint_name == IDENTITY_FK
        assert failure.value.sqlstate == "23503"
        conn.rollback()
        assert conn.execute("SELECT 1").fetchone() == (1,)
    assert _snapshot(url) == before


def _wait_for_block(
    observer: psycopg.Connection[Any], holder: int, waiter: int, fragment: str
) -> None:
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        row = observer.execute(
            "SELECT wait_event_type,pg_blocking_pids(pid),query FROM pg_stat_activity "
            "WHERE pid=%s AND datname=current_database()",
            (waiter,),
        ).fetchone()
        if row and row[0] == "Lock" and holder in row[1] and fragment in row[2]:
            assert holder != waiter
            return
        time.sleep(0.02)
    pytest.fail(f"no observed PostgreSQL lock: holder={holder}, waiter={waiter}")


def _complete_waiter(url: str, pids: queue.Queue[int]) -> tuple[str | None, str | None]:
    with _connect(url) as conn:
        conn.execute("SET lock_timeout='3000ms'")
        pid_row = conn.execute("SELECT pg_backend_pid()").fetchone()
        assert pid_row is not None
        pids.put(pid_row[0])
        conn.execute(
            "UPDATE dispatch_records SET status='COMPLETED',"
            "completed_at='2026-01-01T03:00:00Z',completed_repair_id=3 WHERE id=3"
        )
        try:
            conn.commit()
        except (
            psycopg.errors.LockNotAvailable,
            psycopg.errors.ForeignKeyViolation,
        ) as exc:
            conn.rollback()
            assert conn.execute("SELECT 1").fetchone() == (1,)
            return exc.sqlstate, exc.diag.constraint_name or exc.diag.message_primary
        pytest.fail("completion commit unexpectedly escaped the locked repair identity")


def _assert_completion_commit_blocks_and_rolls_back(url: str) -> None:
    before = _snapshot(url)
    pids: queue.Queue[int] = queue.Queue()
    with _connect(url) as holder, _connect(url, autocommit=True) as observer:
        holder_pid_row = holder.execute("SELECT pg_backend_pid()").fetchone()
        assert holder_pid_row is not None
        holder_pid = holder_pid_row[0]
        holder.execute(
            "UPDATE repair_processes SET electrical_safety_checked=false WHERE id=3"
        )
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(_complete_waiter, url, pids)
            try:
                waiter_pid = pids.get(timeout=8)
                _wait_for_block(observer, holder_pid, waiter_pid, "COMMIT")
                state, message = future.result(timeout=8)
                assert state == "55P03" and "lock timeout" in (message or "")
            finally:
                holder.rollback()
    assert _snapshot(url) == before


def _assert_committed_unsafe_repair_rejects_completion(url: str) -> None:
    before = _snapshot(url)
    pids: queue.Queue[int] = queue.Queue()
    with _connect(url) as holder, _connect(url, autocommit=True) as observer:
        holder_pid_row = holder.execute("SELECT pg_backend_pid()").fetchone()
        assert holder_pid_row is not None
        holder.execute(
            "UPDATE repair_processes SET electrical_safety_checked=false WHERE id=3"
        )
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(_complete_waiter, url, pids)
            try:
                waiter_pid = pids.get(timeout=8)
                _wait_for_block(observer, holder_pid_row[0], waiter_pid, "COMMIT")
                holder.commit()
                state, constraint = future.result(timeout=8)
                assert (state, constraint) == ("23503", IDENTITY_FK)
            finally:
                holder.rollback()

    with _connect(url) as conn:
        assert conn.execute(
            "SELECT d.status,d.completed_at,d.completed_repair_id,"
            "r.electrical_safety_checked FROM dispatch_records d "
            "JOIN repair_processes r ON r.dispatch_record_id=d.id WHERE d.id=3"
        ).fetchone() == ("ACCEPTED", None, None, False)
    committed = _snapshot(url)
    _assert_commit_rejected(
        url,
        "UPDATE dispatch_records SET status='COMPLETED',"
        "completed_at='2026-01-01T03:00:00Z',completed_repair_id=3 WHERE id=3",
    )
    assert _snapshot(url) == committed
    with _connect(url) as conn:
        conn.execute(
            "UPDATE repair_processes SET electrical_safety_checked=true WHERE id=3"
        )
    assert _snapshot(url) == before


def _migration_worker(url: str, direction: str, revision: str, messages: Any) -> None:
    """Run real Alembic with caller-supplied timeouts and PID observation.

    The test/deployment caller owns timeout policy. The production migration does
    not supply an internal timeout or retry; this observer replaces neither DDL
    nor Alembic's revision runner.
    """
    owner_thread = threading.get_ident()

    def configure(
        dialect: Any, connection_record: Any, cargs: Any, cparams: dict[str, Any]
    ) -> None:
        del dialect, connection_record, cargs
        if threading.get_ident() == owner_thread:
            cparams["connect_timeout"] = 5
            cparams["options"] = "-c lock_timeout=3000 -c statement_timeout=8000"

    def observe(
        dbapi_connection: Any, connection_record: Any, connection_proxy: Any
    ) -> None:
        del connection_record, connection_proxy
        if threading.get_ident() != owner_thread:
            return
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute(
                "SELECT pg_backend_pid(),current_setting('lock_timeout'),"
                "current_setting('statement_timeout')"
            )
            observed = cursor.fetchone()
        finally:
            cursor.close()
            dbapi_connection.rollback()
        messages.put(("pid", *observed))

    event.listen(Engine, "do_connect", configure)
    event.listen(Engine, "checkout", observe)
    try:
        _migrate(url, direction, revision)
    except DBAPIError as exc:
        original = exc.orig
        messages.put(("error", getattr(original, "sqlstate", None), str(original)))
    else:
        messages.put(("success",))
    finally:
        event.remove(Engine, "checkout", observe)
        event.remove(Engine, "do_connect", configure)


def _assert_migration_lock_timeout(
    url: str, table: str, direction: str, revision: str
) -> None:
    before = _snapshot(url)
    context = multiprocessing.get_context("spawn")
    messages = context.Queue()
    process = context.Process(
        target=_migration_worker, args=(url, direction, revision, messages)
    )
    try:
        with _connect(url) as holder, _connect(url, autocommit=True) as observer:
            holder_pid_row = holder.execute("SELECT pg_backend_pid()").fetchone()
            assert holder_pid_row is not None
            holder_pid = holder_pid_row[0]
            holder.execute(
                sql.SQL("SELECT 1 FROM {} LIMIT 0").format(sql.Identifier(table))
            )
            process.start()
            try:
                start = messages.get(timeout=15)
                assert start[0] == "pid", start
                assert start[2:] == ("3s", "8s")
                _wait_for_block(observer, holder_pid, start[1], f"LOCK TABLE {table}")
                # Prove the requested mode, in addition to pg_blocking_pids.
                assert observer.execute(
                    "SELECT mode,granted FROM pg_locks WHERE pid=%s "
                    "AND relation=%s::regclass AND mode='AccessExclusiveLock'",
                    (start[1], table),
                ).fetchone() == ("AccessExclusiveLock", False)
                outcome = messages.get(timeout=10)
                assert outcome[0:2] == ("error", "55P03"), outcome
                assert "lock timeout" in outcome[2]
                process.join(timeout=10)
                assert process.exitcode == 0
            finally:
                if process.is_alive():
                    process.terminate()
                    process.join(timeout=5)
                    assert not process.is_alive(), (
                        "migration subprocess did not terminate"
                    )
                holder.rollback()
        assert _snapshot(url) == before
    finally:
        if process.pid is not None and process.is_alive():
            process.terminate()
            process.join(timeout=5)
            assert not process.is_alive(), "migration subprocess did not terminate"
        messages.close()
        messages.join_thread()


def test_production_0010_history_roundtrip_constraints_and_lock_rollback() -> None:
    url = _url()
    verify_disposable_database(url, PREFIX)
    asyncio.run(_run(url, lambda conn: _ensure_empty(conn, make_url(url).database)))
    _migrate(url, "upgrade", OLD)
    _seed_old_history(url)
    legal_old = _snapshot(url)
    assert _revision(legal_old) == OLD
    assert not any(row[1] == "completed_repair_id" for row in legal_old["columns"])

    faults = {
        "missing": "DELETE FROM repair_processes WHERE id=1",
        "ticket": "UPDATE repair_processes SET ticket_id=2 WHERE id=1",
        "technician": "UPDATE repair_processes SET technician_account_id=2 WHERE id=1",
        "false": (
            "UPDATE repair_processes SET electrical_safety_checked=false WHERE id=1"
        ),
    }
    for fault, statement in faults.items():
        with _connect(url) as conn:
            conn.execute(statement)
        _assert_single_bad_history(url, fault)
        bad_old = _snapshot(url)
        with pytest.raises(
            DBAPIError, match="completed dispatch 1 has 0 matching safe repairs"
        ):
            _migrate(url, "upgrade", NEW)
        assert _snapshot(url) == bad_old
        assert _revision(bad_old) == OLD
        with _connect(url) as conn:
            if fault == "missing":
                _insert_repair(conn, 1)
            else:
                conn.execute(
                    "UPDATE repair_processes SET ticket_id=1,technician_account_id=1,"
                    "electrical_safety_checked=true WHERE id=1"
                )
        # Re-inserting the missing row has a fresh created_at/updated_at default.
        legal_old = _snapshot(url)

    for table in ("dispatch_records", "repair_processes"):
        _assert_migration_lock_timeout(url, table, "upgrade", NEW)
    _migrate(url, "upgrade", NEW)
    upgraded = _snapshot(url)
    assert _revision(upgraded) == NEW
    identity = next(row for row in upgraded["constraints"] if row[1] == IDENTITY_FK)
    assert identity[3:] == (True, True, True)
    assert (
        "completed_repair_id, id, ticket_id, technician_account_id, completion_marker"
        in identity[2]
    )
    with _connect(url) as conn:
        assert conn.execute(
            "SELECT id,completed_repair_id,completion_marker FROM dispatch_records "
            "ORDER BY id"
        ).fetchall() == [(1, 1, True), (2, None, True), (3, None, True)]
    _migrate(url, "downgrade", OLD)
    assert _snapshot(url) == legal_old
    _migrate(url, "upgrade", NEW)
    assert _snapshot(url) == upgraded

    for statement in (
        "UPDATE dispatch_records SET completed_repair_id=2 WHERE id=1",
        "UPDATE repair_processes SET ticket_id=2 WHERE id=1",
        "UPDATE repair_processes SET technician_account_id=2 WHERE id=1",
        "UPDATE repair_processes SET electrical_safety_checked=false WHERE id=1",
        "DELETE FROM repair_processes WHERE id=1",
    ):
        _assert_commit_rejected(url, statement)
    for statement, constraint in (
        (
            "UPDATE dispatch_records SET completion_marker=false WHERE id=1",
            "ck_dispatch_records_completion_marker_true",
        ),
        (
            "UPDATE dispatch_records SET completed_repair_id=NULL WHERE id=1",
            "ck_dispatch_records_completed_repair_required",
        ),
    ):
        before = _snapshot(url)
        with _connect(url) as conn:
            with pytest.raises(psycopg.errors.CheckViolation) as failure:
                conn.execute(statement)
            assert failure.value.diag.constraint_name == constraint
            conn.rollback()
        assert _snapshot(url) == before
    _assert_completion_commit_blocks_and_rolls_back(url)
    _assert_committed_unsafe_repair_rejects_completion(url)
    for table in ("dispatch_records", "repair_processes"):
        _assert_migration_lock_timeout(url, table, "downgrade", OLD)
    _migrate(url, "downgrade", OLD)
    assert _snapshot(url) == legal_old
    _migrate(url, "upgrade", NEW)
    assert _snapshot(url) == upgraded


async def _ticket_state(engine: AsyncEngine, ticket_id: int) -> list[Any]:
    queries = (
        "SELECT to_jsonb(t) FROM fault_tickets t WHERE id=:id ORDER BY id",
        "SELECT to_jsonb(t) FROM dispatch_records t WHERE ticket_id=:id ORDER BY id",
        "SELECT to_jsonb(t) FROM repair_processes t WHERE ticket_id=:id ORDER BY id",
        "SELECT to_jsonb(t) FROM material_usages t WHERE ticket_id=:id ORDER BY id",
        "SELECT to_jsonb(t) FROM acceptance_records t WHERE ticket_id=:id ORDER BY id",
        "SELECT to_jsonb(t) FROM rework_orders t WHERE ticket_id=:id ORDER BY id",
        "SELECT to_jsonb(t) FROM audit_logs t WHERE ticket_id=:id ORDER BY id",
        (
            "SELECT to_jsonb(t) FROM notification_tasks t WHERE related_ticket_id=:id "
            "ORDER BY id"
        ),
    )
    async with engine.connect() as conn:
        return [
            (await conn.execute(text(query), {"id": ticket_id})).all()
            for query in queries
        ]


async def _assert_completion_links(
    engine: AsyncEngine, ticket_id: int | None = None, *, seeded: bool = False
) -> None:
    async with engine.connect() as conn:
        result = (
            await conn.execute(
                text(
                    "SELECT d.id,d.completed_repair_id,d.ticket_id,"
                    "d.technician_account_id,"
                    "d.completion_marker,r.id,r.dispatch_record_id,r.ticket_id,"
                    "r.technician_account_id,r.electrical_safety_checked,"
                    "d.dispatched_at,d.accepted_at,d.completed_at,r.arrived_at,"
                    "r.repair_started_at,r.repair_finished_at "
                    "FROM dispatch_records d "
                    "LEFT JOIN repair_processes r ON r.id=d.completed_repair_id "
                    "WHERE d.status='COMPLETED' "
                    "AND (CAST(:id AS bigint) IS NULL OR d.ticket_id=:id) "
                    "ORDER BY d.id"
                ),
                {"id": ticket_id},
            )
        ).all()
        assert result, "no real completed dispatch was checked"
        for row in result:
            assert row[1] == row[5] and row[0] == row[6]
            assert row[2:4] == row[7:9] and row[4] is True and row[9] is True
            assert row[10] <= row[11] <= row[12]
            if row[14] is not None and row[15] is not None:
                assert row[14] <= row[15]
            if seeded:
                assert row[11] <= row[13] <= row[14] <= row[15] == row[12]
        if seeded:
            rounds = (
                await conn.execute(
                    text(
                        "SELECT d.completed_at,a.accepted_at,"
                        "lead(d.dispatched_at) OVER (PARTITION BY d.ticket_id "
                        "ORDER BY d.dispatched_at,d.id) FROM dispatch_records d "
                        "LEFT JOIN acceptance_records a "
                        "ON a.repair_process_id=d.completed_repair_id "
                        "WHERE d.status='COMPLETED'"
                    )
                )
            ).all()
            assert any(reviewed is not None for _, reviewed, _ in rounds)
            assert any(
                reviewed is not None and next_dispatch is not None
                for _, reviewed, next_dispatch in rounds
            )
            for completed, reviewed, next_dispatch in rounds:
                if reviewed is not None:
                    assert completed <= reviewed
                if next_dispatch is not None:
                    assert (reviewed or completed) <= next_dispatch


async def _prepare_patchable_draft(
    engine: AsyncEngine, dispatch: dict[str, Any]
) -> int:
    (
        """Supply the draft row absent from the public API, without changing """
        """lifecycle state."""
    )
    async with AsyncSession(engine) as session, session.begin():
        state = (
            await session.execute(
                text(
                    "SELECT d.status,t.status,d.completed_repair_id FROM "
                    "dispatch_records d "
                    "JOIN fault_tickets t ON t.id=d.ticket_id WHERE d.id=:id"
                ),
                {"id": int(dispatch["id"])},
            )
        ).one()
        assert state == ("ACCEPTED", "IN_REPAIR", None)
        draft = RepairProcess(
            dispatch_record_id=int(dispatch["id"]),
            ticket_id=int(dispatch["ticket_id"]),
            technician_account_id=int(dispatch["technician_account_id"]),
            arrived_at=datetime.now(UTC),
            electrical_safety_checked=False,
            safety_checklist_json=dict.fromkeys(
                (
                    "power_isolated",
                    "voltage_verified_zero",
                    "insulation_intact",
                    "grounding_connected",
                    "ppe_worn",
                ),
                False,
            ),
            safety_note="现场检查进行中",
            repair_summary="维修诊断进行中",
        )
        session.add(draft)
        await session.flush()
        return draft.id


async def test_real_api_completion_patch_rework_seed_and_existing_time_contract(
    api_client: AsyncClient, async_engine: AsyncEngine, isolated_upload_dir: Path
) -> None:
    # APP_ENV=test seeds master data only; explicitly request production scenarios.
    async with AsyncSession(async_engine) as session, session.begin():
        counts = await seed_demo_data(
            session,
            include_scenarios=True,
            profile="rich",
            upload_dir=isolated_upload_dir,
        )
        assert counts["repairs"] > 0
    await _assert_completion_links(async_engine, seeded=True)
    admin = await auth_headers_for(api_client, "admin")
    inspector = await auth_headers_for(api_client, "inspector1")
    technician = await auth_headers_for(api_client, "tech1")
    ticket = await _create_manual_ticket(
        api_client, inspector, fault_type="FIXTURE_DAMAGED"
    )
    ticket_id = int(ticket["id"])
    previous_repair_id: int | None = None
    first_completed_state: list[Any] | None = None
    for cycle in (0, 1):
        dispatch = await _dispatch_to_tech1(api_client, admin, ticket_id)
        dispatch_id = int(dispatch["id"])
        accepted = await api_client.post(
            f"/api/v1/dispatches/{dispatch_id}/accept",
            headers={**technician, "Idempotency-Key": new_idem_key("integrity-accept")},
        )
        assert accepted.status_code == 200, accepted.text
        if previous_repair_id is not None:
            old_patch = await api_client.patch(
                f"/api/v1/repair-processes/{previous_repair_id}",
                json={"electrical_safety_checked": False},
                headers=technician,
            )
            assert old_patch.status_code == 422, old_patch.text
            assert old_patch.json()["error"]["code"] == "INVALID_STATE_TRANSITION"
            assert (
                old_patch.json()["error"]["message"] == "已有验收记录的维修过程不可修改"
            )
        draft_id: int | None = None
        if cycle == 0:
            draft_id = await _prepare_patchable_draft(async_engine, dispatch)
            patch_url = f"/api/v1/repair-processes/{draft_id}"
            updated = await api_client.patch(
                patch_url,
                json={
                    **SAFETY_OK,
                    "repair_summary": "PATCH 已提交的维修诊断",
                    "materials": [
                        {
                            "material_code": "PATCH-MAT",
                            "material_name": "Connector",
                            "quantity": 1,
                            "unit": "PCS",
                        }
                    ],
                },
                headers=technician,
            )
            assert updated.status_code == 200, updated.text
            assert updated.json()["id"] == draft_id
            assert updated.json()["electrical_safety_checked"] is True
            assert updated.json()["repair_summary"] == "PATCH 已提交的维修诊断"
            assert [item["material_code"] for item in updated.json()["materials"]] == [
                "PATCH-MAT"
            ]
            async with async_engine.connect() as conn:
                stored_draft = (
                    await conn.execute(
                        text(
                            "SELECT electrical_safety_checked,repair_summary "
                            "FROM repair_processes WHERE id=:id"
                        ),
                        {"id": draft_id},
                    )
                ).one()
                assert stored_draft == (True, "PATCH 已提交的维修诊断")
                material_rows = (
                    await conn.execute(
                        text(
                            "SELECT material_code,quantity FROM material_usages "
                            "WHERE repair_process_id=:id"
                        ),
                        {"id": draft_id},
                    )
                ).all()
                assert [tuple(row) for row in material_rows] == [("PATCH-MAT", 1)]
            invalid_before = await _ticket_state(async_engine, ticket_id)
            invalid_patch = await api_client.patch(
                patch_url,
                json={
                    "repair_started_at": "2026-01-01T00:03:00Z",
                    "repair_finished_at": "2026-01-01T00:02:00Z",
                    "materials": [],
                },
                headers=technician,
            )
            assert invalid_patch.status_code == 422, invalid_patch.text
            assert await _ticket_state(async_engine, ticket_id) == invalid_before
            cleared = await api_client.patch(
                patch_url, json={"materials": []}, headers=technician
            )
            assert cleared.status_code == 200, cleared.text
            assert cleared.json()["materials"] == []
            assert cleared.json()["repair_summary"] == "PATCH 已提交的维修诊断"
            async with async_engine.connect() as conn:
                assert (
                    await conn.execute(
                        text(
                            "SELECT count(*) FROM material_usages WHERE "
                            "repair_process_id=:id"
                        ),
                        {"id": draft_id},
                    )
                ).scalar_one() == 0
        else:
            async with async_engine.connect() as conn:
                assert (
                    await conn.execute(
                        text(
                            "SELECT count(*) FROM repair_processes WHERE "
                            "dispatch_record_id=:id"
                        ),
                        {"id": dispatch_id},
                    )
                ).scalar_one() == 0
        # Preserve the existing API contract: arrived_at is not compared with
        # accepted_at.
        payload = {
            **SAFETY_OK,
            "arrived_at": "2026-01-01T00:00:00Z",
            "repair_started_at": "2026-01-01T00:02:00Z",
            "repair_finished_at": "2026-01-01T00:03:00Z",
            "repair_summary": f"Safe repair round {cycle}",
            "materials": [
                {
                    "material_code": "INTEGRITY",
                    "material_name": "Driver",
                    "quantity": 0,
                    "unit": "PCS",
                }
            ],
        }
        url = f"/api/v1/dispatches/{dispatch_id}/complete"
        headers = {**technician, "Idempotency-Key": new_idem_key("integrity-complete")}
        before = await _ticket_state(async_engine, ticket_id)
        unsafe = await api_client.post(
            url,
            json={**payload, "electrical_safety_checked": False},
            headers={**technician, "Idempotency-Key": new_idem_key("integrity-unsafe")},
        )
        assert unsafe.status_code == 422, unsafe.text
        assert unsafe.json()["error"]["code"] == "ELECTRICAL_SAFETY_CHECK_REQUIRED"
        assert await _ticket_state(async_engine, ticket_id) == before
        completed = await api_client.post(url, json=payload, headers=headers)
        assert completed.status_code == 200, completed.text
        response = completed.json()
        assert response["dispatch"]["status"] == "COMPLETED"
        assert response["ticket"]["status"] == "PENDING_ACCEPTANCE"
        repair_id = int(response["repair_process_id"])
        if cycle == 0:
            assert repair_id == draft_id
        else:
            assert draft_id is None
        assert repair_id != previous_repair_id
        assert len(response["material_usage_ids"]) == 1
        saved = await _ticket_state(async_engine, ticket_id)
        replay = await api_client.post(url, json=payload, headers=headers)
        assert replay.status_code == 200 and replay.json() == response
        assert await _ticket_state(async_engine, ticket_id) == saved
        duplicate = await api_client.post(
            url,
            json=payload,
            headers={**technician, "Idempotency-Key": new_idem_key("integrity-again")},
        )
        assert duplicate.status_code == 422, duplicate.text
        assert duplicate.json()["error"]["code"] == "INVALID_STATE_TRANSITION"
        patch = await api_client.patch(
            f"/api/v1/repair-processes/{repair_id}",
            json={"electrical_safety_checked": False, "materials": []},
            headers=technician,
        )
        assert patch.status_code == 422, patch.text
        assert patch.json()["error"]["code"] == "INVALID_STATE_TRANSITION"
        assert patch.json()["error"]["message"] == "历史派工的维修过程不可修改"
        assert await _ticket_state(async_engine, ticket_id) == saved
        await _assert_completion_links(async_engine, ticket_id)
        repair = await api_client.get(
            f"/api/v1/repair-processes/{repair_id}", headers=technician
        )
        assert repair.status_code == 200, repair.text
        assert repair.json()["arrived_at"].startswith("2026-01-01T00:00:00")
        decision = "REJECTED" if cycle == 0 else "APPROVED"
        acceptance = await api_client.post(
            f"/api/v1/tickets/{ticket_id}/acceptance",
            json={"decision": decision, "comment": "Production acceptance round"},
            headers=await ticket_operation_headers(
                api_client, inspector, ticket_id, "acceptance"
            ),
        )
        assert acceptance.status_code == 200, acceptance.text
        if cycle == 0:
            assert acceptance.json()["ticket"]["status"] == "REWORK_PENDING_DISPATCH"
            assert acceptance.json()["rework_order"]["status"] == "PENDING_DISPATCH"
            first_completed_state = saved[1:4]
        else:
            assert acceptance.json()["ticket"]["status"] == "CLOSED"
            final = await _ticket_state(async_engine, ticket_id)
            assert len(final[1]) == len(final[2]) == len(final[3]) == len(final[4]) == 2
            assert first_completed_state is not None
            assert [rows[0] for rows in final[1:4]] == [
                rows[0] for rows in first_completed_state
            ]
            assert final[5][0][0]["status"] == "PASSED"
        previous_repair_id = repair_id
    async with async_engine.connect() as conn:
        times = (
            await conn.execute(
                text(
                    "SELECT d.completed_at,a.accepted_at FROM dispatch_records d "
                    "JOIN acceptance_records a ON "
                    "a.repair_process_id=d.completed_repair_id "
                    "WHERE d.ticket_id=:id ORDER BY d.dispatched_at"
                ),
                {"id": ticket_id},
            )
        ).all()
        assert len(times) == 2
        assert all(completed_at <= accepted_at for completed_at, accepted_at in times)
