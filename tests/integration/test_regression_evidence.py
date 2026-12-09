(
    """Regression evidence tests (task-23 / task-27): audit & deployment fixes must"""
    """ stay green.

Exact-code assertions (never just `status_code`), real `tomori_test` + ASGI / CLI only:

- Orphan AI evidence cross-uploader binding (audits/v0.1.0-independent-audit.md P1):
  `inspector1` binding an orphan evidence uploaded by `admin` -> `422 VALIDATION_ERROR`,
  the evidence stays `ticket_id IS NULL`; binding one's own orphan still works `201`.
- Pure Web `lifespan` (`main.py`): `create_app()` lifespan performs zero account writes
  under any `APP_ENV` / `SEED_DEMO` combination.
- One-off initialization CLI (`tomori init-db`): the base, basic and rich seeds
  preserve existing rows on replay. Production refuses `SEED_DEMO=true` and permits
  migration with seeding disabled. A real database connection error exits non-zero.
- Upload `Content-Length` precheck (`tickets.py:_reject_oversized_body`): declared body
  > `15 MiB * 10 + 1 MiB` overhead -> `413 IMAGE_SIZE_EXCEEDED` before form parsing;
  lying `Content-Length` (under-declared) does not bypass the per-file cap -> `413`.
"""
)

from __future__ import annotations

import asyncio
import logging
import sys
from pathlib import Path
from secrets import token_urlsafe
from typing import Any
from unittest.mock import AsyncMock

import pytest
from asgi_lifespan import LifespanManager
from fastapi import FastAPI
from httpx import AsyncClient, Response
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from starlette.types import Scope

from integration.conftest import (
    auth_headers_for,
    make_night_normal_lit_png,
    new_idem_key,
    reset_to_post_migration_baseline,
)
from tomori import cli as tomori_cli
from tomori.db import session as db_session_mod
from tomori.models.acceptance_record import AcceptanceRecord
from tomori.models.account import Account
from tomori.models.account_role import AccountRole
from tomori.models.dispatch_record import DispatchRecord
from tomori.models.fault_evidence import FaultEvidence
from tomori.models.fault_ticket import FaultTicket
from tomori.models.repair_process import RepairProcess
from tomori.models.rework_order import ReworkOrder
from tomori.models.scope_authorization import ScopeAuthorization
from tomori.settings import MAX_FILES_PER_REQUEST, get_settings


def _err(resp: Any) -> dict[str, Any]:
    err: dict[str, Any] = resp.json()["error"]
    return err


@pytest.fixture
def demo_seed_lifespan(monkeypatch: pytest.MonkeyPatch) -> None:
    """Enable `SEED_DEMO` before `asgi_app` seeds demo baseline for integration tests.

    Must be listed before `api_client` in test signatures: pytest resolves
    same-scope fixtures left-to-right, so the env var is set before `asgi_app`
    reads `settings.seed_demo`.
    """
    monkeypatch.setenv("SEED_DEMO", "true")
    get_settings.cache_clear()


async def test_orphan_evidence_cross_uploader_bind_rejected_and_own_bind_ok(
    demo_seed_lifespan: None,
    api_client: AsyncClient,
    async_engine: AsyncEngine,
) -> None:
    """audits/v0.1.0 P1 回归：他人上传的孤儿证据不得被绑定（非 ADMIN 上传者过滤）。"""
    _ = demo_seed_lifespan
    admin_hdr = await auth_headers_for(api_client, "admin")
    insp_hdr = await auth_headers_for(api_client, "inspector1")

    pts = (await api_client.get("/api/v1/lighting-points", headers=admin_hdr)).json()[
        "items"
    ]
    point = next(p for p in pts if p["point_code"] == "SL-ZZ-JS-0001")
    form = {"lighting_point_id": str(point["id"]), "scene_lighting_hint": "night"}

    async def _zero_candidate_evidence(hdr: dict[str, str], prefix: str) -> int:
        resp = await api_client.post(
            "/api/v1/tickets/ai-candidates",
            data=form,
            files={"files": ("normal.png", make_night_normal_lit_png(), "image/png")},
            headers={**hdr, "Idempotency-Key": new_idem_key(prefix)},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["ticket"] is None
        evidences = body["evidences"]
        assert len(evidences) == 1
        assert evidences[0]["ticket_id"] is None
        return int(evidences[0]["id"])

    # 1) admin 上传的孤儿证据，inspector1（有本区 INSPECT 授权但非上传者）绑定 -> 422
    admin_evidence_id = await _zero_candidate_evidence(admin_hdr, "reg-or-admin")
    create = await api_client.post(
        "/api/v1/tickets",
        json={
            "lighting_point_id": point["id"],
            "fault_type": "LAMP_OUT",
            "title": "regression orphan bind",
            "description": "cross-uploader orphan evidence bind must fail",
            "evidence_ids": [admin_evidence_id],
        },
        headers={**insp_hdr, "Idempotency-Key": new_idem_key("reg-ti")},
    )
    assert create.status_code == 422, create.text
    assert _err(create)["code"] == "VALIDATION_ERROR"
    assert _err(create)["details"]["field"] == "evidence_ids"

    # 2) 同一上传者的孤儿证据仍可正常绑定 -> 201，且 DB 中 ticket_id 已回填
    own_evidence_id = await _zero_candidate_evidence(insp_hdr, "reg-or-own")
    create_own = await api_client.post(
        "/api/v1/tickets",
        json={
            "lighting_point_id": point["id"],
            "fault_type": "OCCLUDED",
            "title": "regression own orphan bind",
            "description": "same-uploader orphan evidence bind must succeed",
            "evidence_ids": [own_evidence_id],
        },
        headers={**insp_hdr, "Idempotency-Key": new_idem_key("reg-ti-own")},
    )
    assert create_own.status_code == 201, create_own.text
    own_ticket_id = int(create_own.json()["id"])

    # 3) 边界断言：ADMIN 不受上传者过滤（修复代码显式保留 admin bypass），
    #    admin 可绑定 inspector1 刚上传的另一条孤儿证据 -> 201
    admin_bound_evidence_id = await _zero_candidate_evidence(
        insp_hdr, "reg-or-adm-bind"
    )
    create_admin = await api_client.post(
        "/api/v1/tickets",
        json={
            "lighting_point_id": point["id"],
            "fault_type": "FIXTURE_DAMAGED",
            "title": "regression admin orphan bind",
            "description": "admin bypass must still bind cross-uploader orphans",
            "evidence_ids": [admin_bound_evidence_id],
        },
        headers={**admin_hdr, "Idempotency-Key": new_idem_key("reg-ti-adm")},
    )
    assert create_admin.status_code == 201, create_admin.text
    admin_ticket_id = int(create_admin.json()["id"])

    async with AsyncSession(async_engine) as session:
        stolen = await session.scalar(
            select(FaultEvidence).where(FaultEvidence.id == admin_evidence_id)
        )
        own = await session.scalar(
            select(FaultEvidence).where(FaultEvidence.id == own_evidence_id)
        )
        admin_bound = await session.scalar(
            select(FaultEvidence).where(FaultEvidence.id == admin_bound_evidence_id)
        )
    assert stolen is not None and stolen.ticket_id is None
    assert own is not None and own.ticket_id == own_ticket_id
    assert admin_bound is not None and admin_bound.ticket_id == admin_ticket_id


async def test_lifespan_never_seeds_accounts_across_envs_and_flags(
    async_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    (
        """`main.create_app()` `lifespan` 解耦灌库，任意 `APP_ENV`/`SEED_DEMO`"""
        """ 下零账号写入。"""
    )
    from tomori.main import create_app

    async def _run_lifespan(*, app_env: str, seed_demo: bool) -> tuple[int, int]:
        monkeypatch.setenv("APP_ENV", app_env)
        monkeypatch.setenv("SEED_DEMO", "true" if seed_demo else "false")
        monkeypatch.setenv(
            "JWT_SECRET_KEY", "prod-random-key-7d8f9a0b1c2e3f4a5b6c7d8e9f0a1b2c"
        )
        monkeypatch.setenv(
            "UPLOAD_DIR", str(tmp_path / f"uploads-{app_env}-{seed_demo}")
        )
        get_settings.cache_clear()
        db_session_mod.get_engine.cache_clear()
        db_session_mod.get_async_sessionmaker.cache_clear()
        await reset_to_post_migration_baseline(async_engine)
        try:
            app = create_app()
            async with LifespanManager(app):
                pass
        finally:
            await db_session_mod.get_engine().dispose()
            db_session_mod.get_engine.cache_clear()
            db_session_mod.get_async_sessionmaker.cache_clear()
            get_settings.cache_clear()
        async with AsyncSession(async_engine) as session:
            accounts = int(
                await session.scalar(select(func.count()).select_from(Account)) or 0
            )
            account_roles = int(
                await session.scalar(select(func.count()).select_from(AccountRole)) or 0
            )
        return accounts, account_roles

    try:
        for env_name, seed_flag in (
            ("production", True),
            ("production", False),
            ("development", True),
            ("test", True),
        ):
            accounts, account_roles = await _run_lifespan(
                app_env=env_name, seed_demo=seed_flag
            )
            assert (accounts, account_roles) == (0, 0), (
                f"env={env_name}, seed_demo={seed_flag}"
            )
    finally:
        await reset_to_post_migration_baseline(async_engine)


async def test_cli_init_db_idempotency_production_guard_and_db_failure(
    migrated_test_db: str,
    async_engine: AsyncEngine,
    isolated_upload_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """`tomori init-db` 幂等灌库、生产防呆与 DB 异常非零退出验证。"""
    _ = isolated_upload_dir
    id_columns = {
        "accounts": Account.id,
        "roles": AccountRole.id,
        "scopes": ScopeAuthorization.id,
        "tickets": FaultTicket.id,
        "evidences": FaultEvidence.id,
        "dispatches": DispatchRecord.id,
        "repairs": RepairProcess.id,
        "acceptances": AcceptanceRecord.id,
        "reworks": ReworkOrder.id,
    }

    async def _row_ids() -> dict[str, set[int]]:
        async with AsyncSession(async_engine) as session:
            return {
                table: set(await session.scalars(select(id_column)))
                for table, id_column in id_columns.items()
            }

    async def _run(*options: str) -> int:
        caplog.clear()
        get_settings.cache_clear()
        return await asyncio.to_thread(tomori_cli.main, ["init-db", *options])

    logger = tomori_cli.logger
    # Alembic reconfigures the root handlers on every migration.
    logger.addHandler(caplog.handler)
    monkeypatch.setattr(logger, "propagate", False)
    caplog.set_level(logging.INFO, logger=logger.name)
    try:
        await reset_to_post_migration_baseline(async_engine)
        monkeypatch.setenv("DATABASE_URL", migrated_test_db)
        monkeypatch.setenv("TEST_DATABASE_URL", migrated_test_db)
        monkeypatch.setenv("JWT_SECRET_KEY", token_urlsafe(32))
        empty = await _row_ids()
        assert not any(empty.values())

        monkeypatch.setenv("APP_ENV", "production")
        monkeypatch.setenv("SEED_DEMO", "true")
        assert await _run() == 1
        assert "Refusing to seed demo accounts in production" in caplog.text
        assert await _row_ids() == empty

        monkeypatch.setenv("SEED_DEMO", "false")
        assert await _run() == 0
        assert "Database schema upgraded to Alembic head" in caplog.text
        assert "SEED_DEMO is false; skipping demo data seeding" in caplog.text
        assert await _row_ids() == empty

        monkeypatch.setenv("APP_ENV", "test")
        monkeypatch.setenv("SEED_DEMO", "true")
        assert await _run() == 0
        base = await _row_ids()
        assert {table: len(ids) for table, ids in base.items()} == dict.fromkeys(
            id_columns, 0
        ) | {"accounts": 4, "roles": 4, "scopes": 6}
        assert await _run() == 0
        assert await _row_ids() == base

        monkeypatch.setenv("APP_ENV", "development")
        monkeypatch.setenv("SEED_DEMO_PROFILE", "basic")
        assert await _run() == 0
        basic = await _row_ids()
        assert len(basic["accounts"]) == len(basic["roles"]) == 5
        assert len(basic["scopes"]) == len(basic["tickets"]) == 7
        assert not basic["reworks"]
        assert all(base[table] <= ids for table, ids in basic.items())
        assert await _run() == 0
        assert await _row_ids() == basic

        previous = basic
        for expected_reworks in (5, 0):
            assert await _run("--profile", "rich") == 0
            seeded = [
                record.args
                for record in caplog.records
                if record.msg == "Demo data seeded successfully: %s"
            ]
            assert len(seeded) == 1
            counts = seeded[0]
            assert isinstance(counts, dict)
            rich = await _row_ids()
            assert {table: len(ids) for table, ids in rich.items()} == {
                "accounts": 7,
                "roles": 7,
                "scopes": 16,
                "tickets": 14,
                "evidences": 15,
                "dispatches": 12,
                "repairs": 8,
                "acceptances": 7,
                "reworks": 5,
            }
            assert all(previous[table] <= ids for table, ids in rich.items())
            assert counts["reworks"] == len(rich["reworks"] - previous["reworks"])
            assert counts["reworks"] == expected_reworks
            previous = rich

        monkeypatch.setenv(
            "DATABASE_URL",
            "postgresql+psycopg://tomori@127.0.0.1:1/tomori_test?connect_timeout=1",
        )
        assert await _run() == 1
        assert "Command 'init-db' failed (OperationalError)" in caplog.text
        monkeypatch.setattr(sys, "argv", ["tomori", "init-db"])
        with pytest.raises(SystemExit) as exc_exit:
            await asyncio.to_thread(tomori_cli.main)
        assert exc_exit.value.code == 1
        assert await _row_ids() == rich
    finally:
        logger.removeHandler(caplog.handler)
        get_settings.cache_clear()
        db_session_mod.get_engine.cache_clear()
        db_session_mod.get_async_sessionmaker.cache_clear()
        await reset_to_post_migration_baseline(async_engine)


async def test_content_length_precheck_rejects_oversized_declared_body(
    demo_seed_lifespan: None,
    api_client: AsyncClient,
    asgi_app: FastAPI,
) -> None:
    """`Content-Length` 预检：声明总量超限 -> 413，发生在 `request.form()` 解析之前。

    上限 = `max_upload_size_bytes * MAX_FILES_PER_REQUEST + _FORM_OVERHEAD_BYTES`
    = 15 MiB * 10 + 1 MiB。超限请求经真实 ASGI 应用且 receive 一旦调用就抛错，
    验证声明值即足以触发 413 并且零读体；再验证谎报小 Content-Length
    不能绕过逐文件 `max+1` 截断读取的第二道闸门。
    """
    _ = demo_seed_lifespan
    insp_hdr = await auth_headers_for(api_client, "inspector1")
    admin_hdr = await auth_headers_for(api_client, "admin")
    pts = (await api_client.get("/api/v1/lighting-points", headers=admin_hdr)).json()[
        "items"
    ]
    point = next(p for p in pts if p["point_code"] == "SL-ZZ-JS-0001")

    settings = get_settings()
    declared_limit = (
        settings.max_upload_size_bytes * MAX_FILES_PER_REQUEST + 1024 * 1024
    )
    declared = declared_limit + 1
    body = b'--b\r\nContent-Disposition: form-data; name="x"\r\n\r\n1\r\n--b--\r\n'

    headers = {
        **insp_hdr,
        "Content-Type": "multipart/form-data; boundary=b",
        "Content-Length": str(declared),
        "Idempotency-Key": new_idem_key("reg-cl"),
    }
    scope: Scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/api/v1/tickets/ai-candidates",
        "raw_path": b"/api/v1/tickets/ai-candidates",
        "query_string": b"",
        "root_path": "",
        "headers": [
            (name.lower().encode(), value.encode()) for name, value in headers.items()
        ],
        "client": ("127.0.0.1", 12345),
        "server": ("test", 80),
    }
    receive = AsyncMock(
        side_effect=AssertionError("oversized Content-Length must not read body")
    )
    send = AsyncMock()
    await asgi_app(scope, receive, send)
    receive.assert_not_awaited()
    messages = [call.args[0] for call in send.await_args_list]
    starts = [
        message for message in messages if message["type"] == "http.response.start"
    ]
    assert len(starts) == 1
    r_big = Response(
        starts[0]["status"],
        content=b"".join(
            message.get("body", b"")
            for message in messages
            if message["type"] == "http.response.body"
        ),
    )
    assert r_big.status_code == 413, r_big.text
    err = _err(r_big)
    assert err["code"] == "IMAGE_SIZE_EXCEEDED"
    assert err["details"]["declared_bytes"] == declared
    assert err["details"]["max_bytes"] == declared_limit

    # 对照：声明值恰在上限 -> 不因预检 413（后续校验照常执行）
    r_edge = await api_client.post(
        "/api/v1/tickets/ai-candidates",
        content=body,
        headers={
            **insp_hdr,
            "Content-Type": "multipart/form-data; boundary=b",
            "Content-Length": str(declared_limit),
            "Idempotency-Key": new_idem_key("reg-cl-edge"),
        },
    )
    assert r_edge.status_code == 422, r_edge.text
    assert _err(r_edge)["code"] == "NO_FILES"

    # 对照：谎报小 Content-Length + 真实单文件超限 -> 逐文件截断闸门仍 413
    over_file = b"\xab" * (settings.max_upload_size_bytes + 1)
    r_lie = await api_client.post(
        "/api/v1/tickets/ai-candidates",
        data={
            "lighting_point_id": str(point["id"]),
            "scene_lighting_hint": "night",
        },
        files=[("files", ("big.bin", over_file, "application/octet-stream"))],
        headers={
            **insp_hdr,
            "Content-Length": "1",
            "Idempotency-Key": new_idem_key("reg-cl-lie"),
        },
    )
    assert r_lie.status_code == 413, r_lie.text
    assert _err(r_lie)["code"] == "IMAGE_SIZE_EXCEEDED"
