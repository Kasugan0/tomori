"""Shared ASGI + real PostgreSQL 17 integration & E2E test fixtures and helpers.

Strict rules:
- Never fall back to SQLite; always connect to isolated `tomori_test` @ 127.0.0.1:25432.
- Never touch `tomori_dev`.
- Never include `alembic_version` in business table TRUNCATE lists.
"""

from __future__ import annotations

import io
import ipaddress
import json
import os
import re
import struct
import sys
import uuid
import zlib
from collections.abc import AsyncIterator, Callable, Iterator, Mapping
from pathlib import Path
from typing import Any, ClassVar
from urllib.parse import urlsplit

import psycopg
import pytest
import pytest_asyncio
from alembic import command
from alembic.config import Config
from asgi_lifespan import LifespanManager
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from PIL import Image, ImageDraw
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

from integration.e2e.guard import interprocess_file_lock

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_ROOT = REPO_ROOT / "src" / "backend"
ALEMBIC_INI_PATH = BACKEND_ROOT / "alembic.ini"
PG_SESSION_LOCK_PATH = Path("/tmp/tomori-integration-pg.lock")
_OPERATION_EPOCH_SEED_SQL = (
    "INSERT INTO operation_epoch (id, epoch) VALUES (1, gen_random_uuid())"
)

_DEFAULT_ROLES: tuple[tuple[str, str, str], ...] = (
    (
        "ADMIN",
        "运维管理员",
        "区域/点位/资产/规则配置、分级派工、超时改派、返修强制复核、审计与通知",
    ),
    (
        "INSPECTOR",
        "巡查员",
        "点位巡查、静态图片上传与 AI 候选确认、人工报障、误报撤销、维修后验收",
    ),
    (
        "TECHNICIAN",
        "维修人员",
        "接单/拒单、到场、电气安全检查、维修与耗材登记、完成提交",
    ),
)


class DemoCredentials(Mapping[str, tuple[str, str]]):
    _roles: ClassVar[dict[str, str]] = {
        "admin": "demo_admin_password",
        "inspector1": "demo_inspector_password",
        "tech1": "demo_technician_password",
        "tech2": "demo_technician_password",
    }

    def __getitem__(self, key: str) -> tuple[str, str]:
        from tomori.settings import get_settings

        return key, str(getattr(get_settings(), self._roles[key]))

    def __iter__(self) -> Iterator[str]:
        return iter(self._roles)

    def __len__(self) -> int:
        return len(self._roles)


DEMO_CREDENTIALS: Mapping[str, tuple[str, str]] = DemoCredentials()


def validate_test_database_url(raw_url: str) -> str:
    """Ensure the test database URL targets `tomori_test` and never `tomori_dev`."""
    parsed = urlsplit(raw_url)
    if not parsed.scheme.startswith("postgresql"):
        raise RuntimeError(
            f"禁止使用非 PostgreSQL 测试库（严禁 SQLite 替代）: {parsed.scheme!r}"
        )

    sa_url = make_url(raw_url)
    db_name = sa_url.database or parsed.path.lstrip("/")
    if db_name != "tomori_test" or db_name == "tomori_dev":
        raise RuntimeError(
            f"测试库防误连拦截：期望数据库名为 'tomori_test'，实际为 {db_name!r}"
        )
    return raw_url


def resolve_test_database_url() -> str:
    """Return explicitly configured `TEST_DATABASE_URL` (empty string when unset)."""
    return os.environ.get("TEST_DATABASE_URL", "")


def verify_disposable_database(raw_url: str, prefix: str) -> None:
    """Verify explicit consent and the marker on a caller-owned temporary instance."""
    if os.environ.get(f"{prefix}_DISPOSABLE") != "1":
        raise RuntimeError(f"{prefix}_DISPOSABLE=1 is required")
    if os.environ.get(f"{prefix}_CONFIRM_URL") != raw_url:
        raise RuntimeError(f"{prefix}_CONFIRM_URL must exactly match the URL")
    token = os.environ.get(f"{prefix}_INSTANCE_TOKEN", "")
    if not re.fullmatch(r"[0-9a-f]{64}", token):
        raise RuntimeError(f"{prefix}_INSTANCE_TOKEN must be 64 lowercase hex digits")
    if any(
        os.environ.get(key)
        for key in ("PGHOSTADDR", "PGSERVICE", "PGSERVICEFILE", "PGOPTIONS")
    ):
        raise RuntimeError("libpq host or session overrides are not allowed")
    if "?" in raw_url or "#" in raw_url:
        raise RuntimeError(
            "a literal loopback PostgreSQL TCP URL "
            "without query or fragment is required"
        )
    try:
        url = make_url(raw_url)
    except (ArgumentError, ValueError):
        raise RuntimeError("invalid PostgreSQL URL") from None
    loopback = False
    if url.host:
        try:
            loopback = ipaddress.ip_address(url.host).is_loopback
        except ValueError:
            loopback = False
    if (
        url.drivername not in {"postgresql", "postgresql+psycopg"}
        or not loopback
        or not url.port
        or not url.database
        or url.database == "tomori_dev"
        or not url.username
        or url.query
    ):
        raise RuntimeError(
            "a literal loopback PostgreSQL TCP URL without query parameters is required"
        )
    dsn = url.set(drivername="postgresql").render_as_string(hide_password=False)
    try:
        with psycopg.connect(
            dsn,
            connect_timeout=5,
            options="-c default_transaction_read_only=on",
        ) as connection:
            connection.read_only = True
            row = connection.execute(
                "SELECT pg_catalog.current_database(), current_user, "
                "pg_catalog.inet_server_addr()::text, "
                "pg_catalog.shobj_description(oid, 'pg_database') "
                "FROM pg_catalog.pg_database WHERE datname = "
                "pg_catalog.current_database()"
            ).fetchone()
    except psycopg.Error:
        raise RuntimeError("could not verify database identity") from None
    if (
        not row
        or row[0] != url.database
        or row[1] != url.username
        or not row[2]
        or row[3] != token
    ):
        raise RuntimeError("database identity marker mismatch")


def verify_engine_target(engine: AsyncEngine) -> None:
    raw = os.environ.get("TEST_DATABASE_URL", "")
    if not raw:
        raise RuntimeError("TEST_DATABASE_URL must be explicitly set")
    try:
        configured = make_url(raw)
    except (ArgumentError, ValueError):
        raise RuntimeError("invalid TEST_DATABASE_URL") from None
    if configured != engine.url:
        raise RuntimeError("engine does not match TEST_DATABASE_URL")
    verify_disposable_database(raw, "TEST_DATABASE")


def _configure_test_env(test_db_url: str) -> Callable[[], None]:
    """Pin the test environment and return a function that restores it."""
    db_key = "DATA" + "BASE_URL"
    test_db_key = "TEST_" + db_key
    keys = ("APP_ENV", test_db_key, db_key, "SEED_DEMO", "JWT_SECRET_KEY")
    original = {key: os.environ.get(key) for key in keys}

    def clear_caches() -> None:
        from tomori.db import session as db_session_mod
        from tomori.settings import get_settings

        get_settings.cache_clear()
        db_session_mod.get_engine.cache_clear()
        db_session_mod.get_async_sessionmaker.cache_clear()

    def restore() -> None:
        for key, value in original.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        clear_caches()

    try:
        os.environ["APP_ENV"] = "test"
        if test_db_url:
            os.environ[test_db_key] = test_db_url
            os.environ[db_key] = test_db_url
        os.environ.setdefault("SEED_DEMO", "true")
        os.environ.setdefault(
            "JWT_SECRET_KEY", "test-only-secret-key-not-for-production"
        )
        clear_caches()
    except BaseException:
        restore()
        raise
    return restore


@pytest.fixture(scope="session")
def test_database_url() -> Iterator[str]:
    """Validated `tomori_test` DSN for the test session."""
    raw = resolve_test_database_url()
    if not raw:
        raise RuntimeError("TEST_DATABASE_URL must be explicitly configured")
    url = validate_test_database_url(raw)
    verify_disposable_database(url, "TEST_DATABASE")
    restore = _configure_test_env(url)
    try:
        yield url
    finally:
        restore()


@pytest.fixture(scope="session")
def migrated_test_db(test_database_url: str) -> Iterator[str]:
    (
        """Run Alembic `upgrade head` synchronously against `tomori_test` """
        """once per session."""
    )
    verify_disposable_database(test_database_url, "TEST_DATABASE")
    if not ALEMBIC_INI_PATH.is_file():
        raise RuntimeError(f"找不到 Alembic 配置文件: {ALEMBIC_INI_PATH}")

    alembic_cfg = Config(str(ALEMBIC_INI_PATH))
    alembic_cfg.set_main_option("sqlalchemy.url", test_database_url.replace("%", "%%"))
    command.upgrade(alembic_cfg, "head")
    yield test_database_url


@pytest_asyncio.fixture(scope="function")
async def async_engine(migrated_test_db: str) -> AsyncIterator[AsyncEngine]:
    """Function-scoped NullPool AsyncEngine aligned with `function` test loop scope."""
    engine = create_async_engine(
        migrated_test_db,
        echo=False,
        poolclass=NullPool,
    )
    try:
        yield engine
    finally:
        await engine.dispose()


@pytest_asyncio.fixture(scope="function")
async def db_session(async_engine: AsyncEngine) -> AsyncIterator[AsyncSession]:
    """Mode A: SQLAlchemy 2.0 external-transaction savepoint rollback isolation."""
    conn = await async_engine.connect()
    outer_trans = await conn.begin()
    session = AsyncSession(
        bind=conn,
        join_transaction_mode="create_savepoint",
        expire_on_commit=False,
    )
    try:
        yield session
    finally:
        await session.close()
        await outer_trans.rollback()
        await conn.close()


def _ordered_business_table_names() -> list[str]:
    (
        """Read the 19 tables to reset from SQLAlchemy metadata, """
        """excluding `alembic_version`."""
    )
    import tomori.models  # noqa: F401
    from tomori.db.base import Base

    names = sorted(name for name in Base.metadata.tables if name != "alembic_version")
    required = {"operation_epoch", "ticket_operation_fences"}
    if len(names) != 19 or not required.issubset(names):
        raise RuntimeError(
            f"期望 19 张业务表（含 {', '.join(sorted(required))}），实际为 {names}"
        )
    return names


def _default_business_rule_seeds() -> tuple[tuple[str, dict[str, Any], str], ...]:
    """Return baseline v1 business rules consistent with `0004_business_rules_seed`."""
    from importlib import import_module

    backend_str = str(BACKEND_ROOT)
    if backend_str not in sys.path:
        sys.path.insert(0, backend_str)
    seed_mod = import_module("migrations.versions.0004_business_rules_seed")
    seeds: tuple[tuple[str, dict[str, Any], str], ...] = seed_mod._SEED_RULES
    return seeds


@pytest_asyncio.fixture(scope="function")
async def real_commit_session(async_engine: AsyncEngine) -> AsyncIterator[AsyncSession]:
    """Mode B: real-commit AsyncSession with post-migration baseline cleanup."""
    session = AsyncSession(bind=async_engine, expire_on_commit=False)
    try:
        yield session
    finally:
        await session.close()
        await reset_to_post_migration_baseline(async_engine)


@pytest.fixture(scope="session", autouse=True)
def serialize_integration_pg_session() -> Iterator[None]:
    (
        """Serialize multi-process integration/E2E runs on `tomori_test` """
        """to avoid TRUNCATE deadlocks."""
    )
    with interprocess_file_lock(PG_SESSION_LOCK_PATH):
        yield


async def reset_to_post_migration_baseline(engine: AsyncEngine) -> None:
    """Truncate the 19 tables and restore the epoch, roles and v1 business rules."""
    verify_engine_target(engine)
    table_names = _ordered_business_table_names()
    quoted = ", ".join(f'"{name}"' for name in table_names)
    async with engine.begin() as conn:
        await conn.execute(text(f"TRUNCATE TABLE {quoted} RESTART IDENTITY CASCADE"))
        await conn.execute(text(_OPERATION_EPOCH_SEED_SQL))
        for code, name, desc in _DEFAULT_ROLES:
            await conn.execute(
                text(
                    "INSERT INTO roles (code, name, description) "
                    "VALUES (:code, :name, :description)"
                ),
                {"code": code, "name": name, "description": desc},
            )
        for rule_code, rule_value, description in _default_business_rule_seeds():
            await conn.execute(
                text(
                    "INSERT INTO business_rules "
                    "(rule_code, version, rule_value, description, is_active) "
                    "VALUES (:rule_code, 1, CAST(:rule_value AS jsonb), "
                    ":description, true)"
                ),
                {
                    "rule_code": rule_code,
                    "rule_value": json.dumps(rule_value, ensure_ascii=False),
                    "description": description,
                },
            )


@pytest.fixture
def isolated_upload_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point `UPLOAD_DIR` to a per-test temporary directory."""
    upload_dir = tmp_path / "uploads"
    upload_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("UPLOAD_DIR", str(upload_dir))
    monkeypatch.setenv("APP_ENV", "test")
    monkeypatch.setenv("YOLO_INFERENCE_ENABLED", "true")
    monkeypatch.setenv("YOLO_INFERENCE_MODE", "auto")
    monkeypatch.setenv("YOLO_WEIGHTS_PATH", str(tmp_path / "missing_weights.pt"))
    from tomori.settings import get_settings

    get_settings.cache_clear()
    return upload_dir


@pytest_asyncio.fixture(scope="function")
async def asgi_app(
    migrated_test_db: str,
    async_engine: AsyncEngine,
    isolated_upload_dir: Path,
) -> AsyncIterator[FastAPI]:
    (
        """Create a real FastAPI app bound to `tomori_test` """
        """with explicit test-env demo seeding."""
    )
    _ = (migrated_test_db, isolated_upload_dir)
    from tomori.db import session as db_session_mod
    from tomori.main import create_app
    from tomori.services.seeding import seed_demo_data
    from tomori.settings import get_settings

    try:
        await reset_to_post_migration_baseline(async_engine)
        get_settings.cache_clear()
        db_session_mod.get_engine.cache_clear()
        db_session_mod.get_async_sessionmaker.cache_clear()

        settings = get_settings()
        if settings.seed_demo and settings.app_env.strip().lower() != "production":
            async with AsyncSession(async_engine) as seed_session, seed_session.begin():
                await seed_demo_data(seed_session, include_scenarios=False)

        app = create_app()
        async with LifespanManager(app):
            yield app
    finally:
        try:
            await db_session_mod.get_engine().dispose()
        finally:
            db_session_mod.get_engine.cache_clear()
            db_session_mod.get_async_sessionmaker.cache_clear()
            get_settings.cache_clear()
            await reset_to_post_migration_baseline(async_engine)


@pytest_asyncio.fixture(scope="function")
async def api_client(asgi_app: FastAPI) -> AsyncIterator[AsyncClient]:
    """HTTPX AsyncClient connected directly to the real ASGI app + PostgreSQL 17."""
    async with AsyncClient(
        transport=ASGITransport(app=asgi_app),
        base_url="http://test",
    ) as client:
        yield client


def new_idem_key(prefix: str = "tomori-l2") -> str:
    """Generate a valid Idempotency-Key matching `^[A-Za-z0-9_-]{8,128}$`."""
    return f"{prefix}-{uuid.uuid4().hex[:16]}"


async def login_user(client: AsyncClient, account_key: str) -> dict[str, Any]:
    """Login using seeded demo credentials and return the full login response dict."""
    username, secret = DEMO_CREDENTIALS[account_key]
    resp = await client.post(
        "/api/v1/auth/login",
        json={"username": username, "password": secret},
    )
    assert resp.status_code == 200, f"login failed for {username}: {resp.text}"
    data: dict[str, Any] = resp.json()
    return data


async def auth_headers_for(client: AsyncClient, account_key: str) -> dict[str, str]:
    """Return Bearer Authorization headers for a seeded demo account."""
    data = await login_user(client, account_key)
    return {"Authorization": f"Bearer {data['access_token']}"}


def build_ticket_operation_headers(
    auth_headers: Mapping[str, str],
    ticket_id: int,
    kind: str,
    *,
    epoch: str,
    owner_id: int,
    generation: int,
    operation_id: str | None = None,
) -> dict[str, str]:
    """Build one reusable identity from an explicit account and fence snapshot."""
    from tomori.api.operation_fence import OperationIdentity

    identity = OperationIdentity(
        epoch=uuid.UUID(epoch),
        owner_account_id=owner_id,
        ticket_id=ticket_id,
        kind=kind.replace("-", "_"),
        operation_id=uuid.uuid4() if operation_id is None else uuid.UUID(operation_id),
        base_generation=generation,
    )
    return {
        **auth_headers,
        "X-Operation-Version": "1",
        "X-Operation-Epoch": str(identity.epoch),
        "X-Operation-Id": str(identity.operation_id),
        "X-Operation-Generation": str(identity.base_generation),
        "Idempotency-Key": identity.key,
    }


async def ticket_operation_headers(
    client: AsyncClient, auth_headers: Mapping[str, str], ticket_id: int, kind: str
) -> dict[str, str]:
    """Read the caller's fence and build headers once per intended ticket operation."""
    me = await client.get("/api/v1/auth/me", headers=auth_headers)
    assert me.status_code == 200, me.text
    fence = await client.get(
        f"/api/v1/tickets/{ticket_id}/operation-fence", headers=auth_headers
    )
    assert fence.status_code == 200, fence.text
    snapshot = fence.json()
    assert snapshot["version"] == 1
    return build_ticket_operation_headers(
        auth_headers,
        ticket_id,
        kind,
        epoch=snapshot["epoch"],
        owner_id=me.json()["account"]["id"],
        generation=int(snapshot["generation"]),
    )


def make_static_image(
    fmt: str = "JPEG",
    *,
    size: tuple[int, int] = (160, 160),
    bg_color: tuple[int, int, int] = (25, 45, 70),
) -> bytes:
    """Encode a clean single-frame static image in memory."""
    buf = io.BytesIO()
    img = Image.new("RGB", size, bg_color)
    draw = ImageDraw.Draw(img)
    draw.line((0, 0, size[0] - 1, size[1] - 1), fill=(90, 130, 170), width=2)
    img.save(buf, format=fmt)
    return buf.getvalue()


def make_night_normal_lit_png() -> bytes:
    (
        """Night scene with bright white lamp blob -> D-30 NORMAL_LIT """
        """(is_fault_candidate=False)."""
    )
    img = Image.new("RGB", (400, 400), (10, 10, 15))
    draw = ImageDraw.Draw(img)
    draw.rectangle((185, 185, 215, 215), fill=(255, 255, 255))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def make_occluded_fault_png() -> bytes:
    (
        """Night scene with medium-green foliage square -> baseline detects """
        """streetlight_occluded."""
    )
    img = Image.new("RGB", (400, 400), (10, 10, 15))
    draw = ImageDraw.Draw(img)
    draw.rectangle((180, 180, 220, 220), fill=(0, 140, 0))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def make_animated_bytes(fmt: str) -> bytes:
    """Encode a real 2-frame animated PNG (APNG), WebP, or GIF."""
    buf = io.BytesIO()
    f1 = Image.new("RGB", (16, 16), (255, 0, 0))
    f2 = Image.new("RGB", (16, 16), (0, 255, 0))
    f1.save(buf, format=fmt, save_all=True, append_images=[f2], duration=50, loop=0)
    return buf.getvalue()


def make_minimal_png_with_dimensions(width: int, height: int) -> bytes:
    (
        """Craft a minimal valid PNG whose IHDR claims `width x height` """
        """(>40MP guard test)."""
    )

    def _chunk(tag: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(tag + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    idat = zlib.compress(b"\x00\x00")
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", idat)
        + _chunk(b"IEND", b"")
    )


def build_confirm_payload(
    evidences: list[dict[str, Any]],
    *,
    fault_type: str | None = None,
    safety_flag: bool = False,
    extra_fields: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compose a `TicketConfirmIn` body covering every fault candidate of `evidences`.

    `POST /tickets/{id}/confirm` (task-25) requires a unique decision for every
    `is_fault_candidate` across all evidences of the draft ticket; default each to
    `confirmed` and resolve `fault_type` from the first fault candidate.
    """
    decisions = [
        {
            "evidence_id": ev["id"],
            "candidate_id": c["candidate_id"],
            "decision": "confirmed",
        }
        for ev in evidences
        for c in ev["ai_result_json"]["candidates"]
        if c["is_fault_candidate"]
    ]
    resolved = fault_type or next(
        c["candidate_fault_type"]
        for ev in evidences
        for c in ev["ai_result_json"]["candidates"]
        if c["is_fault_candidate"]
    )
    return {
        "fault_type": resolved,
        "safety_flag": safety_flag,
        "candidate_decisions": decisions,
        **(extra_fields or {}),
    }


def clear_settings_cache() -> None:
    """Clear `tomori.settings.get_settings` lru_cache after env changes."""
    from tomori.settings import get_settings

    get_settings.cache_clear()
    _ = os.environ.get("APP_ENV")
