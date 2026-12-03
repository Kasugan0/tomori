"""Regression coverage for test environment ownership."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from integration.conftest import _configure_test_env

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
        "PYTHONPATH": os.pathsep.join((str(root / "tests"), str(root / "src" / "backend"))),
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        "TOMORI_CONFIG_DIR": str(tmp_path),
        "TARGET": str(Path(__file__)),
        "APP_ENV": "original",
        "SEED_DEMO": "",
    }
    try:
        completed = subprocess.run(
            [sys.executable, "-c", script], cwd=tmp_path, env=env, capture_output=True, text=True
        )
        assert completed.returncode == 0, completed.stdout + completed.stderr
        assert dict(os.environ) == before
        assert get_settings() is cached
    finally:
        get_settings.cache_clear()
