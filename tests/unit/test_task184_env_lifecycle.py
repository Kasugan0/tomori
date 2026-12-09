"""Regression coverage for test environment ownership."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from io import StringIO
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from alembic import command
from alembic.config import Config
from integration.conftest import _configure_test_env
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import (
    AsyncConnection,
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
)
from sqlalchemy.pool import NullPool

from tomori import settings as settings_module
from tomori.db import session as db_session
from tomori.db import session as db_session_mod
from tomori.settings import Settings, get_settings

DB_KEY = "DATA" + "BASE_URL"
KEYS = ("APP_ENV", "TEST_" + DB_KEY, DB_KEY, "SEED_DEMO", "JWT_SECRET_KEY")


def test_configure_restores_values_and_clears_caches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    monkeypatch.setenv("TOMORI_CONFIG_DIR", str(tmp_path))
    for key in KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("APP_ENV", "")
    monkeypatch.setenv("SEED_DEMO", "false")
    before = {key: os.environ.get(key) for key in KEYS}
    restore = _configure_test_env("postgresql://example/test")
    try:
        assert os.environ["APP_ENV"] == "test"
        assert os.environ[DB_KEY] == "postgresql://example/test"
        assert os.environ["SEED_DEMO"] == "false"
        get_settings()
        assert get_settings.cache_info().currsize == 1
    finally:
        restore()
    assert {key: os.environ.get(key) for key in KEYS} == before
    assert get_settings.cache_info().currsize == 0
    assert db_session_mod.get_engine.cache_info().currsize == 0
    assert db_session_mod.get_async_sessionmaker.cache_info().currsize == 0


def test_collection_subprocess_does_not_change_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    monkeypatch.setenv("JWT_SECRET_KEY", "test-collection-key")
    monkeypatch.setenv("TOMORI_CONFIG_DIR", str(tmp_path))
    get_settings.cache_clear()
    cached = get_settings()
    before = dict(os.environ)
    root = Path(__file__).resolve().parents[2]
    script = """
import os
import pytest
from tomori.settings import Settings, get_settings
from tomori.db import session
Settings.model_config['env_file'] = None
db_key = 'DATA' + 'BASE_URL'
keys = ('APP_ENV', 'TEST_' + db_key, db_key, 'SEED_DEMO', 'JWT_SECRET_KEY')
before = {key: os.environ.get(key) for key in keys}
result = pytest.main(['--collect-only', '-q', '-c', os.devnull, os.environ['TARGET']])
assert result == 0, result
assert {key: os.environ.get(key) for key in keys} == before
assert get_settings.cache_info().currsize == 0
assert session.get_engine.cache_info().currsize == 0
assert session.get_async_sessionmaker.cache_info().currsize == 0
"""
    env = {
        "PATH": os.environ.get("PATH", ""),
        "PYTHONPATH": os.pathsep.join(
            (str(root / "tests"), str(root / "src" / "backend"))
        ),
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        "TOMORI_CONFIG_DIR": str(tmp_path),
        "TARGET": str(Path(__file__)),
        "APP_ENV": "original",
        "SEED_DEMO": "",
    }
    try:
        completed = subprocess.run(
            [sys.executable, "-c", script],
            check=False,
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
        )
        assert completed.returncode == 0, completed.stdout + completed.stderr
        assert dict(os.environ) == before
        assert get_settings() is cached
    finally:
        get_settings.cache_clear()


_SHORT_DSN = (
    "postgresql://fixture-user:unit%25%40pass@db.invalid:5432/fixture_db"
    "?application_name=foundation%20test&options=-c%20statement_timeout%3D2500"
)
_EXPLICIT_DSN = _SHORT_DSN.replace("postgresql://", "postgresql+psycopg://", 1)
_MIGRATIONS_DIR = Path(__file__).resolve().parents[2] / "src/backend/migrations"


def _settings(database_url: str) -> Settings:
    return Settings(
        _env_file=None,
        app_env="production",
        seed_demo=False,
        jwt_secret_key="offline-fixture-jwt-key-6f343fe9b62f849ae8d24e42",
        database_url=database_url,
        test_database_url="",
        e2e_database_url="",
    )


def _migration_config() -> Config:
    config = Config(output_buffer=StringIO())
    config.set_main_option("script_location", str(_MIGRATIONS_DIR))
    return config


@pytest.mark.parametrize(
    "database_url", [_SHORT_DSN, _EXPLICIT_DSN], ids=["short", "explicit"]
)
async def test_application_engine_uses_psycopg_and_preserves_settings(
    database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(database_url)
    monkeypatch.setattr(db_session, "get_settings", lambda: settings)
    db_session.get_engine.cache_clear()

    engine = db_session.get_engine()
    try:
        assert engine.url == make_url(_EXPLICIT_DSN)
        assert engine.dialect.is_async
        assert settings.database_url == database_url
    finally:
        await engine.dispose()
        db_session.get_engine.cache_clear()


@pytest.mark.parametrize(
    "database_url",
    [
        "postgres://db.invalid/fixture_db",
        "postgresql+asyncpg://db.invalid/fixture_db",
        "postgresql+psycopg2://db.invalid/fixture_db",
        "sqlite+aiosqlite:///:memory:",
        "other://db.invalid/path?next=postgresql://another.invalid/fixture_db",
    ],
)
def test_other_url_schemes_pass_through(database_url: str) -> None:
    assert db_session.async_engine_url(database_url) == database_url


def _unexpected_settings_call() -> Settings:
    pytest.fail("Unexpected Settings lookup")


@pytest.mark.parametrize("source", ["config", "environment", "settings"])
def test_online_migration_uses_psycopg_without_rewriting_config(
    source: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    class ConnectionBlocked(Exception):
        pass

    connect_attempts: list[AsyncEngine] = []
    disposed_engines: list[AsyncEngine] = []
    dispose = AsyncEngine.dispose

    def block_connect(engine: AsyncEngine) -> AsyncConnection:
        connect_attempts.append(engine)
        assert engine.dialect.is_async
        assert isinstance(engine.pool, NullPool)
        raise ConnectionBlocked

    async def track_dispose(engine: AsyncEngine) -> None:
        await dispose(engine)
        disposed_engines.append(engine)

    config = _migration_config()
    monkeypatch.setattr(AsyncEngine, "connect", block_connect)
    monkeypatch.setattr(AsyncEngine, "dispose", track_dispose)
    monkeypatch.setattr(settings_module, "get_settings", _unexpected_settings_call)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    if source == "config":
        config.set_main_option("sqlalchemy.url", _SHORT_DSN.replace("%", "%%"))
        monkeypatch.setenv("DATABASE_URL", "postgresql://environment.invalid/other")
    elif source == "environment":
        monkeypatch.setenv("DATABASE_URL", _SHORT_DSN)
    else:
        settings = _settings(_SHORT_DSN)
        monkeypatch.setattr(settings_module, "get_settings", lambda: settings)

    with pytest.raises(ConnectionBlocked):
        command.upgrade(config, "head")

    assert len(connect_attempts) == 1
    assert connect_attempts[0].url == make_url(_EXPLICIT_DSN)
    assert disposed_engines == connect_attempts
    assert config.get_main_option("sqlalchemy.url") == _SHORT_DSN


def test_offline_migration_keeps_the_raw_url(monkeypatch: pytest.MonkeyPatch) -> None:
    config = _migration_config()
    monkeypatch.setenv("DATABASE_URL", _SHORT_DSN)
    monkeypatch.setattr(settings_module, "get_settings", _unexpected_settings_call)

    command.upgrade(config, "0001_initial_schema", sql=True)

    assert isinstance(config.output_buffer, StringIO)
    assert "CREATE TABLE accounts" in config.output_buffer.getvalue()
    assert config.get_main_option("sqlalchemy.url") == _SHORT_DSN


async def test_dispose_engine_skips_uninitialized_engine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_session.get_engine.cache_clear()
    monkeypatch.setattr(db_session, "get_settings", _unexpected_settings_call)

    await db_session.dispose_engine()

    assert db_session.get_engine.cache_info().currsize == 0


async def test_dispose_engine_keeps_caches_for_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _settings(_EXPLICIT_DSN)
    monkeypatch.setattr(db_session, "get_settings", lambda: settings)
    mock_dispose = AsyncMock(
        side_effect=[RuntimeError("offline dispose failure"), None]
    )
    monkeypatch.setattr(AsyncEngine, "dispose", mock_dispose)
    db_session.get_engine.cache_clear()
    db_session.get_async_sessionmaker.cache_clear()
    engine = db_session.get_engine()
    sessionmaker = db_session.get_async_sessionmaker()

    try:
        with pytest.raises(RuntimeError, match="offline dispose failure"):
            await db_session.dispose_engine()
        assert db_session.get_engine() is engine
        assert db_session.get_async_sessionmaker() is sessionmaker

        await db_session.dispose_engine()
        assert mock_dispose.await_count == 2
        assert db_session.get_engine.cache_info().currsize == 0
        assert db_session.get_async_sessionmaker.cache_info().currsize == 0
    finally:
        db_session.get_async_sessionmaker.cache_clear()
        db_session.get_engine.cache_clear()


async def test_worker_factory_failure_prevents_readiness(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tomori import main

    monkeypatch.setattr(
        main, "get_settings", Mock(return_value=Mock(app_env="production"))
    )
    monkeypatch.setattr(
        db_session,
        "get_async_sessionmaker",
        Mock(side_effect=ValueError("invalid driver")),
    )
    close = AsyncMock()
    monkeypatch.setattr(db_session, "dispose_engine", close)
    with pytest.raises(ValueError, match="invalid driver"):
        async with main.lifespan(main.app):
            pytest.fail("application announced readiness after factory failure")
    close.assert_awaited_once_with()


@pytest.mark.parametrize("fail_during_shutdown", [False, True])
async def test_worker_sessions_finish_before_pool_disposal(
    monkeypatch: pytest.MonkeyPatch, fail_during_shutdown: bool
) -> None:
    from tomori import main

    monkeypatch.setattr(
        main, "get_settings", Mock(return_value=Mock(app_env="development"))
    )
    factory = async_sessionmaker()
    monkeypatch.setattr(db_session, "get_async_sessionmaker", lambda: factory)
    started = asyncio.Event()
    running: set[str] = set()
    finished: set[str] = set()

    async def run(
        stop: asyncio.Event,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        include_orphan_cleanup: bool = False,
    ) -> None:
        assert session_factory is factory
        name = "scanner" if include_orphan_cleanup else "notifier"
        running.add(name)
        if len(running) == 2:
            started.set()
        try:
            await stop.wait()
        finally:
            await asyncio.sleep(0)
            assert stop.is_set()
            finished.add(name)
            if fail_during_shutdown and name == "scanner":
                raise RuntimeError("synthetic cleanup failure")

    async def dispose() -> None:
        assert finished == {"scanner", "notifier"}

    close = AsyncMock(side_effect=dispose)
    monkeypatch.setattr(db_session, "dispose_engine", close)
    monkeypatch.setattr(main, "sla_scanner_loop", run)
    monkeypatch.setattr(main, "notifier_loop", run)

    async def serve() -> None:
        async with main.lifespan(main.app):
            await asyncio.wait_for(started.wait(), timeout=2)

    if fail_during_shutdown:
        with pytest.RaisesGroup(
            pytest.RaisesExc(RuntimeError, match="synthetic cleanup failure")
        ):
            await serve()
    else:
        await serve()
    close.assert_awaited_once_with()


async def test_test_lifespan_keeps_unused_database_lazy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tomori import main

    monkeypatch.setattr(main, "get_settings", Mock(return_value=Mock(app_env="test")))
    factory = Mock(side_effect=AssertionError("unexpected worker initialization"))
    monkeypatch.setattr(db_session, "get_async_sessionmaker", factory)
    async with main.lifespan(main.app):
        pass
    factory.assert_not_called()
