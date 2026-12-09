from __future__ import annotations

import secrets

import pytest
from pydantic import ValidationError

from tomori.settings import Settings

_IDENTIFIER_63_BYTES = "界" * 21
_IDENTIFIER_64_BYTES = _IDENTIFIER_63_BYTES + "x"


@pytest.fixture
def builtin_db_env(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    monkeypatch.setenv("TOMORI_PG_USER", "fixture_user")
    monkeypatch.setenv("TOMORI_PG_DB", "fixture_db")
    monkeypatch.setenv("TOMORI_PG_TEST_DB", "fixture_test_db")
    return monkeypatch


def _builtin_settings() -> Settings:
    return Settings(
        _env_file=None,
        app_env="development",
        jwt_secret_key=secrets.token_urlsafe(48),
        tomori_compose_builtin_db=True,
        tomori_pg_host="db",
        tomori_pg_port=5432,
        tomori_pg_password=secrets.token_urlsafe(32),
        database_url="",
        test_database_url="",
        e2e_database_url="",
    )


@pytest.mark.parametrize(
    "field", ["tomori_pg_user", "tomori_pg_db", "tomori_pg_test_db"]
)
def test_builtin_identifier_limit_counts_utf8_bytes(
    field: str, builtin_db_env: pytest.MonkeyPatch
) -> None:
    assert len(_IDENTIFIER_63_BYTES.encode("utf-8")) == 63
    assert len(_IDENTIFIER_64_BYTES.encode("utf-8")) == 64
    assert len(_IDENTIFIER_64_BYTES) < 63

    builtin_db_env.setenv(field.upper(), _IDENTIFIER_63_BYTES)
    assert getattr(_builtin_settings(), field) == _IDENTIFIER_63_BYTES

    builtin_db_env.setenv(field.upper(), _IDENTIFIER_64_BYTES)
    with pytest.raises(
        ValidationError, match=rf"{field} must not exceed 63 UTF-8 bytes"
    ):
        _builtin_settings()


@pytest.mark.parametrize(
    ("short_field", "long_field"),
    [("tomori_pg_db", "tomori_pg_test_db"), ("tomori_pg_test_db", "tomori_pg_db")],
)
def test_builtin_database_names_cannot_collide_after_truncation(
    short_field: str, long_field: str, builtin_db_env: pytest.MonkeyPatch
) -> None:
    assert _IDENTIFIER_63_BYTES != _IDENTIFIER_64_BYTES
    assert (
        _IDENTIFIER_63_BYTES.encode("utf-8")
        == _IDENTIFIER_64_BYTES.encode("utf-8")[:63]
    )

    builtin_db_env.setenv(short_field.upper(), _IDENTIFIER_63_BYTES)
    assert getattr(_builtin_settings(), short_field) == _IDENTIFIER_63_BYTES

    builtin_db_env.setenv(long_field.upper(), _IDENTIFIER_64_BYTES)
    with pytest.raises(
        ValidationError, match=rf"{long_field} must not exceed 63 UTF-8 bytes"
    ):
        _builtin_settings()
