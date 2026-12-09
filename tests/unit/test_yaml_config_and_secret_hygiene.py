"""Isolated contracts for configuration precedence and production secret boundaries."""

from __future__ import annotations

import hashlib
import os
import re
import secrets
import subprocess
import sys
import traceback
from collections.abc import Mapping
from pathlib import Path
from typing import Literal, cast
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

import pytest
import yaml
from pydantic import ValidationError
from sqlalchemy.engine import make_url

from tomori import settings as settings_module
from tomori.services.seeding import seed_demo_data
from tomori.settings import PostgresSettings, Settings

ROOT = Path(__file__).resolve().parents[2]
ENTRYPOINT = ROOT / "src/backend/deploy/postgres/entrypoint-with-config.py"


@pytest.fixture
def clean_settings_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in Settings.model_fields:
        monkeypatch.delenv(key.upper(), raising=False)
    monkeypatch.delenv("TEST_DATABASE_URL", raising=False)
    monkeypatch.setenv("JWT_SECRET_KEY", secrets.token_urlsafe(48))


def write_yaml(directory: Path, name: str, values: Mapping[str, object]) -> None:
    (directory / name).write_text(yaml.safe_dump(values), encoding="utf-8")


def test_yaml_layers_env_dotenv_and_init_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clean_settings_environment: None
) -> None:
    del clean_settings_environment
    for name, value in (
        ("application.example.yml", "example"),
        ("application.yml", "base"),
        ("application.local.yml", "local"),
    ):
        write_yaml(tmp_path, name, {"TOMORI_PG_USER": value})
    env_file = tmp_path / "test.env"
    env_file.write_text("TOMORI_PG_USER=dotenv\n", encoding="utf-8")

    def make() -> Settings:
        return Settings(tomori_config_dir=tmp_path, _env_file=env_file)

    assert make().tomori_pg_user == "dotenv"
    monkeypatch.setenv("TOMORI_PG_USER", "environment")
    assert make().tomori_pg_user == "environment"
    assert (
        Settings(
            tomori_config_dir=tmp_path, _env_file=env_file, tomori_pg_user="init"
        ).tomori_pg_user
        == "init"
    )
    monkeypatch.delenv("TOMORI_PG_USER")
    env_file.write_text("", encoding="utf-8")
    assert make().tomori_pg_user == "local"
    (tmp_path / "application.local.yml").unlink()
    assert make().tomori_pg_user == "base"
    (tmp_path / "application.yml").unlink()
    assert make().tomori_pg_user == "example"


def test_env_file_none_skips_implicit_yaml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clean_settings_environment: None
) -> None:
    del clean_settings_environment
    write_yaml(
        tmp_path, "application.example.yml", {"TOMORI_PG_USER": "should-not-load"}
    )
    monkeypatch.setenv("TOMORI_CONFIG_DIR", str(tmp_path))
    assert Settings(_env_file=None).tomori_pg_user != "should-not-load"
    assert (
        Settings(_env_file=None, tomori_config_dir=tmp_path).tomori_pg_user
        == "should-not-load"
    )


@pytest.mark.parametrize("model", [Settings, PostgresSettings])
def test_malformed_yaml_exception_hides_sensitive_text(
    model: type[Settings] | type[PostgresSettings],
    tmp_path: Path,
    clean_settings_environment: None,
) -> None:
    del clean_settings_environment
    marker = secrets.token_urlsafe(40)
    (tmp_path / "application.local.yml").write_text(
        f'TOMORI_PG_PASSWORD: "{marker}\n', encoding="utf-8"
    )
    with pytest.raises((ValueError, ValidationError)) as error:
        model(_env_file=None, tomori_config_dir=tmp_path)
    message = str(error.value)
    assert "application.local.yml" in message
    assert re.search(r"(?:line|行)\s*\d+", message, re.IGNORECASE)
    assert re.search(r"(?:column|列)\s*\d+", message, re.IGNORECASE)
    assert marker not in message
    assert marker not in str(error.value.__cause__)
    assert marker not in str(error.value.__context__)
    assert marker not in "".join(
        traceback.format_exception(error.type, error.value, error.tb)
    )


def test_production_isolation_does_not_read_any_yaml(
    monkeypatch: pytest.MonkeyPatch,
    clean_settings_environment: None,
) -> None:
    del clean_settings_environment

    def forbid_read(path: Path) -> dict[str, object]:
        raise AssertionError(f"unexpected configuration file read: {path.name}")

    monkeypatch.setattr(settings_module, "_read_yaml_mapping", forbid_read)
    Settings(
        _env_file=None,
        app_env="production",
        jwt_secret_key=secrets.token_urlsafe(48),
        tomori_pg_password=secrets.token_urlsafe(36),
    )
    PostgresSettings(
        _env_file=None,
        app_env="production",
        tomori_pg_password=secrets.token_urlsafe(36),
    )


def test_example_loads_secrets_and_assembles_urls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clean_settings_environment: None
) -> None:
    del clean_settings_environment
    monkeypatch.delenv("JWT_SECRET_KEY")
    db_secret, jwt = secrets.token_urlsafe(36), secrets.token_urlsafe(48)
    passwords = [secrets.token_urlsafe(20) for _ in range(3)]
    write_yaml(
        tmp_path,
        "application.example.yml",
        {
            "TOMORI_PG_PASSWORD": db_secret,
            "JWT_SECRET_KEY": jwt,
            "DEMO_ADMIN_PASSWORD": passwords[0],
            "DEMO_INSPECTOR_PASSWORD": passwords[1],
            "DEMO_TECHNICIAN_PASSWORD": passwords[2],
        },
    )
    settings = Settings(_env_file=None, tomori_config_dir=tmp_path)
    assert settings.jwt_secret_key == jwt
    assert settings.tomori_pg_password == db_secret
    assert [
        settings.demo_admin_password,
        settings.demo_inspector_password,
        settings.demo_technician_password,
    ] == passwords
    for value in (
        settings.database_url,
        settings.test_database_url,
        settings.e2e_database_url,
    ):
        assert urlsplit(value).password == db_secret


def test_default_settings_loads_public_example_in_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clean_settings_environment: None
) -> None:
    del clean_settings_environment
    monkeypatch.delenv("JWT_SECRET_KEY")
    source = ROOT / "config/application.example.yml"
    example = yaml.safe_load(source.read_text(encoding="utf-8"))
    (tmp_path / source.name).write_text(
        source.read_text(encoding="utf-8"), encoding="utf-8"
    )
    monkeypatch.setattr(
        settings_module, "_resolve_default_config_dir", lambda: tmp_path
    )
    monkeypatch.setitem(Settings.model_config, "env_file", tmp_path / "absent.env")
    settings = Settings()
    assert settings.jwt_secret_key == example["JWT_SECRET_KEY"]
    assert settings.tomori_pg_password == example["TOMORI_PG_PASSWORD"]
    assert settings.demo_admin_password == example["DEMO_ADMIN_PASSWORD"]
    assert settings.demo_inspector_password == example["DEMO_INSPECTOR_PASSWORD"]
    assert settings.demo_technician_password == example["DEMO_TECHNICIAN_PASSWORD"]
    for dsn in (
        settings.database_url,
        settings.test_database_url,
        settings.e2e_database_url,
    ):
        assert make_url(dsn).password == example["TOMORI_PG_PASSWORD"]


def test_database_url_special_characters_round_trip(
    clean_settings_environment: None,
) -> None:
    del clean_settings_environment
    user = "fixture user+@/"
    password = "fixture password+@/" + secrets.token_urlsafe(24)
    settings = Settings(
        _env_file=None, tomori_pg_user=user, tomori_pg_password=password
    )
    for dsn in (
        settings.database_url,
        settings.test_database_url,
        settings.e2e_database_url,
    ):
        parsed = make_url(dsn)
        assert parsed.username == user
        assert parsed.password == password


def test_production_cannot_fall_back_to_example_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clean_settings_environment: None
) -> None:
    del clean_settings_environment
    monkeypatch.delenv("JWT_SECRET_KEY")
    write_yaml(
        tmp_path,
        "application.example.yml",
        {
            "JWT_SECRET_KEY": secrets.token_urlsafe(48),
            "TOMORI_PG_PASSWORD": secrets.token_urlsafe(36),
        },
    )
    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,
            tomori_config_dir=tmp_path,
            app_env=cast(
                Literal["development", "test", "e2e", "production"], " Production "
            ),
        )


@pytest.mark.parametrize("copied", ["jwt", "database"])
@pytest.mark.parametrize("source", ["environment", "override"])
def test_production_rejects_copy_of_example_secrets(
    copied: str,
    source: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    clean_settings_environment: None,
) -> None:
    del clean_settings_environment
    jwt, db = secrets.token_urlsafe(48), secrets.token_urlsafe(36)
    write_yaml(
        tmp_path,
        "application.example.yml",
        {"JWT_SECRET_KEY": jwt, "TOMORI_PG_PASSWORD": db},
    )
    values = {
        "JWT_SECRET_KEY": jwt if copied == "jwt" else secrets.token_urlsafe(48),
        "TOMORI_PG_PASSWORD": db if copied == "database" else secrets.token_urlsafe(36),
    }
    if source == "environment":
        for key, value in values.items():
            monkeypatch.setenv(key, value)
    else:
        monkeypatch.delenv("JWT_SECRET_KEY", raising=False)
        write_yaml(tmp_path, "application.local.yml", values)
    with pytest.raises((ValidationError, ValueError)) as error:
        Settings(_env_file=None, tomori_config_dir=tmp_path, app_env="production")
    assert jwt not in str(error.value)
    assert db not in str(error.value)


@pytest.mark.parametrize("field", ["JWT_SECRET_KEY", "TOMORI_PG_PASSWORD"])
def test_secrets_dir_rejects_public_example_and_accepts_independent_values(
    field: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    clean_settings_environment: None,
) -> None:
    del clean_settings_environment
    monkeypatch.delenv("JWT_SECRET_KEY")
    jwt, db = secrets.token_urlsafe(48), secrets.token_urlsafe(36)
    write_yaml(
        tmp_path,
        "application.example.yml",
        {"JWT_SECRET_KEY": jwt, "TOMORI_PG_PASSWORD": db},
    )
    secret_dir = tmp_path / "secrets"
    secret_dir.mkdir()
    current = {
        "JWT_SECRET_KEY": secrets.token_urlsafe(48),
        "TOMORI_PG_PASSWORD": secrets.token_urlsafe(36),
    }
    current[field] = jwt if field == "JWT_SECRET_KEY" else db
    for key, value in current.items():
        (secret_dir / key).write_text(value)
    with pytest.raises((ValidationError, ValueError)) as exc:
        Settings(
            _env_file=None,
            _secrets_dir=secret_dir,
            tomori_config_dir=tmp_path,
            app_env="production",
        )
    assert jwt not in str(exc.value)
    assert db not in str(exc.value)
    (secret_dir / field).write_text(secrets.token_urlsafe(48))
    assert (
        Settings(
            _env_file=None,
            _secrets_dir=secret_dir,
            tomori_config_dir=tmp_path,
            app_env="production",
        ).app_env
        == "production"
    )


@pytest.mark.parametrize("model", [Settings, PostgresSettings])
def test_production_rejects_example_password_inside_database_url(
    model: type[Settings] | type[PostgresSettings],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    clean_settings_environment: None,
) -> None:
    del clean_settings_environment
    password = secrets.token_urlsafe(36)
    write_yaml(tmp_path, "application.example.yml", {"TOMORI_PG_PASSWORD": password})
    monkeypatch.setenv(
        "DATABASE_URL", f"postgresql+psycopg://user:{password}@db/database"
    )
    with pytest.raises((ValidationError, ValueError)) as error:
        model(
            _env_file=None,
            tomori_config_dir=tmp_path,
            app_env="production",
            tomori_pg_password=secrets.token_urlsafe(32),
        )
    assert password not in str(error.value)


def test_production_accepts_independent_secrets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    clean_settings_environment: None,
) -> None:
    del clean_settings_environment
    monkeypatch.delenv("JWT_SECRET_KEY")
    write_yaml(
        tmp_path,
        "application.example.yml",
        {
            "JWT_SECRET_KEY": secrets.token_urlsafe(48),
            "TOMORI_PG_PASSWORD": secrets.token_urlsafe(36),
        },
    )
    write_yaml(
        tmp_path,
        "application.local.yml",
        {
            "JWT_SECRET_KEY": secrets.token_urlsafe(48),
            "TOMORI_PG_PASSWORD": secrets.token_urlsafe(36),
        },
    )
    assert (
        Settings(
            _env_file=None, tomori_config_dir=tmp_path, app_env="production"
        ).app_env
        == "production"
    )


@pytest.mark.parametrize("target", ["jwt", "database", "database_url"])
def test_production_rejects_published_sql_demo_password(
    target: str,
    clean_settings_environment: None,
) -> None:
    del clean_settings_environment
    sql = (ROOT / "src/database/seed.sql").read_text(encoding="utf-8")
    from argon2 import PasswordHasher

    public_secret = "demo-2026-tomori"  # noqa: S105 - published demonstration credential
    hashes = set(re.findall(r"'([$]argon2id[^']+)'", sql))
    assert hashes and all(PasswordHasher().verify(h, public_secret) for h in hashes)
    assert (
        hashlib.sha256(public_secret.encode()).hexdigest()
        in settings_module._KNOWN_DEV_DEFAULT_SHA256
    )
    jwt = public_secret if target == "jwt" else secrets.token_urlsafe(48)
    password = public_secret if target == "database" else secrets.token_urlsafe(36)
    dsn = None
    if target == "database_url":
        from sqlalchemy.engine import URL

        dsn = URL.create(
            "postgresql+psycopg",
            username="fixture",
            password=public_secret,
            host="localhost",
            database="fixture",
        ).render_as_string(hide_password=False)
    with pytest.raises((ValidationError, ValueError)) as error:
        Settings(
            _env_file=None,
            app_env="production",
            jwt_secret_key=jwt,
            tomori_pg_password=password,
            database_url=dsn or "",
        )
    assert public_secret not in str(error.value)


@pytest.mark.parametrize("field", ["jwt_secret_key", "tomori_pg_password"])
def test_production_rejects_weak_explicit_credentials(
    field: str,
    clean_settings_environment: None,
) -> None:
    del clean_settings_environment
    values = {
        "jwt_secret_key": secrets.token_urlsafe(48),
        "tomori_pg_password": secrets.token_urlsafe(36),
    }
    values[field] = "weak"
    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,
            app_env="production",
            jwt_secret_key=values["jwt_secret_key"],
            tomori_pg_password=values["tomori_pg_password"],
        )


def test_production_rejects_missing_database_credentials(
    clean_settings_environment: None,
) -> None:
    del clean_settings_environment
    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,
            app_env="production",
            jwt_secret_key=secrets.token_urlsafe(48),
            tomori_pg_password="",
            database_url="",
        )


@pytest.mark.parametrize("field", ["test_database_url", "e2e_database_url"])
def test_production_does_not_exempt_test_database_url(
    clean_settings_environment: None, field: str
) -> None:
    del clean_settings_environment
    weak_dsn = "postgresql://user:weak@localhost/tomori_test"
    with pytest.raises(ValidationError, match=field):
        Settings(
            _env_file=None,
            app_env="production",
            jwt_secret_key=secrets.token_urlsafe(48),
            database_url=f"postgresql://user:{secrets.token_urlsafe(36)}@localhost/main_db",
            test_database_url=weak_dsn if field == "test_database_url" else "",
            e2e_database_url=weak_dsn if field == "e2e_database_url" else "",
        )


@pytest.mark.parametrize(
    "field",
    ["demo_admin_password", "demo_inspector_password", "demo_technician_password"],
)
@pytest.mark.asyncio
async def test_seed_without_one_password_fails_before_database(
    field: str, clean_settings_environment: None
) -> None:
    del clean_settings_environment
    values = {
        name: secrets.token_urlsafe(20)
        for name in (
            "demo_admin_password",
            "demo_inspector_password",
            "demo_technician_password",
        )
    }
    values[field] = " "
    settings = Settings(
        _env_file=None,
        demo_admin_password=values["demo_admin_password"],
        demo_inspector_password=values["demo_inspector_password"],
        demo_technician_password=values["demo_technician_password"],
    )
    session = AsyncMock()
    with pytest.raises(RuntimeError):
        await seed_demo_data(session, settings=settings)
    session.execute.assert_not_awaited()


def test_backend_compose_rejects_identical_database_names(
    monkeypatch: pytest.MonkeyPatch,
    clean_settings_environment: None,
) -> None:
    del clean_settings_environment
    monkeypatch.setenv("TOMORI_COMPOSE_BUILTIN_DB", "1")
    with pytest.raises((ValidationError, ValueError)):
        Settings(
            _env_file=None,
            tomori_pg_user="fixture",
            tomori_pg_password=secrets.token_urlsafe(32),
            tomori_pg_host="db",
            tomori_pg_port=5432,
            tomori_pg_db="same",
            tomori_pg_test_db="same",
        )


def test_example_secrets_are_not_embedded_in_runtime_or_integration_sources() -> None:
    example = yaml.safe_load((ROOT / "config/application.example.yml").read_text())
    names = (
        "JWT_SECRET_KEY",
        "TOMORI_PG_PASSWORD",
        "DEMO_ADMIN_PASSWORD",
        "DEMO_INSPECTOR_PASSWORD",
        "DEMO_TECHNICIAN_PASSWORD",
    )
    sensitive = [str(example[key]) for key in names if example.get(key)]
    assert len(sensitive) == len(names)
    files = [
        *(ROOT / "src/backend/tomori").rglob("*.py"),
        *(ROOT / "tests/integration").rglob("*.py"),
        ROOT / "src/backend/compose.yaml",
        ROOT / "src/backend/.env.example",
    ]
    for file in files:
        text = file.read_text(encoding="utf-8")
        assert not any(value in text for value in sensitive), (
            f"example credential embedded in {file.relative_to(ROOT)}"
        )


def test_database_entrypoint_priority_and_production_guard(tmp_path: Path) -> None:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    recorder = fake_bin / "docker-entrypoint.sh"
    recorder.write_text(
        '#!/bin/sh\n[ "$POSTGRES_PASSWORD" = "$EXPECTED_PASSWORD" ] && '
        '[ "$POSTGRES_USER" = "$EXPECTED_USER" ]\n',
        encoding="utf-8",
    )
    recorder.chmod(0o755)
    health = fake_bin / "pg_isready"
    health.write_text(
        '#!/bin/sh\n[ "$1" = "-U" ] && [ "$3" = "-d" ] && '
        '[ "$5" = "-h" ] && [ "$6" = "127.0.0.1" ] && '
        '[ "$7" = "-p" ] && [ "$8" = "5432" ]\n',
        encoding="utf-8",
    )
    health.chmod(0o755)
    example, local, env_secret = (secrets.token_urlsafe(20) for _ in range(3))
    local = " punctuation:#+'\\\" " + local
    write_yaml(
        tmp_path,
        "application.example.yml",
        {
            "TOMORI_PG_USER": "example",
            "TOMORI_PG_DB": "db",
            "TOMORI_PG_TEST_DB": "test",
            "TOMORI_PG_PASSWORD": example,
        },
    )
    write_yaml(
        tmp_path,
        "application.local.yml",
        {"TOMORI_PG_USER": "local", "TOMORI_PG_PASSWORD": local},
    )
    env = {
        "PATH": str(fake_bin) + os.pathsep + "/usr/bin:/bin",
        "TOMORI_CONFIG_DIR": str(tmp_path),
        "PYTHONPATH": str(ROOT / "src/backend"),
        "TOMORI_PG_HOST": "db",
        "TOMORI_PG_PORT": "5432",
        "TOMORI_COMPOSE_BUILTIN_DB": "1",
        "EXPECTED_USER": "local",
        "EXPECTED_PASSWORD": local,
    }
    assert (
        subprocess.run(
            [sys.executable, str(ENTRYPOINT)], env=env, capture_output=True, check=False
        ).returncode
        == 0
    )
    env.update(
        {
            "TOMORI_PG_USER": "env-user",
            "TOMORI_PG_PASSWORD": env_secret,
            "EXPECTED_USER": "env-user",
            "EXPECTED_PASSWORD": env_secret,
        }
    )
    assert (
        subprocess.run(
            [sys.executable, str(ENTRYPOINT)], env=env, capture_output=True, check=False
        ).returncode
        == 0
    )
    assert (
        subprocess.run(
            [sys.executable, str(ENTRYPOINT), "--healthcheck"],
            env=env,
            capture_output=True,
            check=False,
        ).returncode
        == 0
    )
    collision = dict(env, TOMORI_PG_DB="same", TOMORI_PG_TEST_DB="same")
    for args in ([], ["--healthcheck"]):
        result = subprocess.run(
            [sys.executable, str(ENTRYPOINT), *args],
            env=collision,
            capture_output=True,
            check=False,
        )
        assert result.returncode != 0
        assert env_secret.encode() not in result.stderr
    for key in ("DATABASE_URL", "TEST_DATABASE_URL", "E2E_DATABASE_URL"):
        mismatch = dict(
            env, **{key: "postgresql+psycopg://other:other@elsewhere/other"}
        )
        result = subprocess.run(
            [sys.executable, str(ENTRYPOINT)],
            env=mismatch,
            capture_output=True,
            check=False,
        )
        assert result.returncode != 0
        assert env_secret.encode() not in result.stderr
    (tmp_path / "application.local.yml").unlink()
    env.pop("TOMORI_PG_PASSWORD")
    env["APP_ENV"] = "production"
    assert (
        subprocess.run(
            [sys.executable, str(ENTRYPOINT)], env=env, capture_output=True, check=False
        ).returncode
        != 0
    )
