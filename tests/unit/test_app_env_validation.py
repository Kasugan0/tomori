"""Runtime environment names must not bypass production security checks."""

import pytest
from pydantic import ValidationError

from tomori.settings import Settings


@pytest.mark.parametrize("value", ["prod", "staging", "", "producton"])
def test_unknown_app_env_is_rejected(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("APP_ENV", value)
    with pytest.raises(ValidationError, match="app_env"):
        Settings(_env_file=None)


@pytest.mark.parametrize("value", ["development", "test", "e2e"])
def test_known_app_env_is_normalized(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("APP_ENV", f" {value.upper()} ")
    assert Settings(_env_file=None).app_env == value
