(
    "Unit tests for Wave 1/2 deployment guards and lightweight "
    """`vision-runtime` fallback.

Covers:
1. `Settings` production JWT secret guard (`src/backend/tomori/settings.py`):
   - `APP_ENV=production` rejects placeholder
     `replace-with-local-dev-secret-at-least-32-bytes`
     and weak defaults (`changeme`, `secret`, `password`, `dev`, plus whitespace/case).
   - Non-production environments still accept placeholder secrets for local/test usage.
2. `VisionClient._resolve_backend` & `check_readiness` when `ultralytics` is absent
   (`vision-runtime` container image without PyTorch/Ultralytics):
   - Only `.pt` weights present + `auto` -> logs warning and falls back to
     `("baseline_pretrained_opencv", None)`.
   - Only `.pt` weights present + `strict_custom` (or `require_custom=True`) -> raises
     `503 VISION_DISABLED` with `missing_dependency="ultralytics"` diagnostics.
   - Sibling `best_e2e.onnx` alongside `.pt` -> """
    """selects `("yolo26_onnx_e2e", sibling_onnx)`
     even without `ultralytics`.
"""
)

from __future__ import annotations

import dataclasses
import importlib.util
import io
import logging
import secrets
import sys
import types
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Literal, cast

import pytest
from PIL import Image, ImageDraw
from pydantic import ValidationError

from tomori.settings import Settings
from tomori.vision import config as vision_config
from tomori.vision.client import VisionClient, _is_module_available
from tomori.vision.errors import VISION_DISABLED, VisionError


def _make_night_png_bytes() -> bytes:
    img = Image.new("RGB", (400, 400), (10, 10, 15))
    draw = ImageDraw.Draw(img)
    draw.rectangle((185, 185, 215, 215), fill=(255, 255, 255))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_vision_settings(
    tmp_path: Path,
    *,
    weights_path: Path,
    mode: str,
) -> vision_config.Settings:
    return dataclasses.replace(
        vision_config.load_settings(),
        upload_dir=tmp_path / "uploads",
        max_upload_bytes=15 * 1024 * 1024,
        yolo_weights_path=weights_path,
        yolo_inference_enabled=True,
        yolo_inference_mode=mode,
    )


@pytest.mark.parametrize(
    "weak_secret",
    [
        "replace-with-local-dev-secret-at-least-32-bytes",
        "changeme",
        "secret",
        "password",
        "dev",
        "  replace-with-local-dev-secret-at-least-32-bytes  ",
        "  changeme\n",
    ],
)
@pytest.mark.parametrize("prod_env", ["production", "PRODUCTION", " Production "])
def test_settings_rejects_placeholder_and_weak_jwt_secrets_in_production(
    weak_secret: str,
    prod_env: str,
) -> None:
    with pytest.raises(
        ValidationError,
        match=(
            "jwt_secret_key must not use development placeholder "
            "or weak default in production"
        ),
    ):
        Settings(
            _env_file=None,
            app_env=cast(
                Literal["development", "test", "e2e", "production"], prod_env
            ),
            jwt_secret_key=weak_secret,
        )


def test_settings_accepts_strong_production_secret_and_placeholder_outside_production(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in ("DATABASE_URL", "TEST_DATABASE_URL", "E2E_DATABASE_URL"):
        monkeypatch.delenv(name, raising=False)
    prod_cfg = Settings(
        _env_file=None,
        app_env="production",
        jwt_secret_key=secrets.token_urlsafe(48),
        tomori_pg_password=secrets.token_urlsafe(32),
    )
    assert prod_cfg.app_env == "production"

    for non_prod_env in ("development", "test", "e2e"):
        cfg = Settings(
            _env_file=None,
            app_env=non_prod_env,
            jwt_secret_key="replace-with-local-dev-secret-at-least-32-bytes",
        )
        assert cfg.app_env == non_prod_env

    with pytest.raises(ValidationError):
        Settings(_env_file=None, app_env="development", jwt_secret_key="")


def _simulate_missing_ultralytics(monkeypatch: pytest.MonkeyPatch) -> None:
    """Simulate the `vision-runtime` environment where \
`ultralytics` is not installed."""
    monkeypatch.delitem(sys.modules, "ultralytics", raising=False)
    real_find_spec = importlib.util.find_spec

    def fake_find_spec(name: str, package: str | None = None) -> Any:
        if name == "ultralytics" or name.startswith("ultralytics."):
            return None
        return real_find_spec(name, package)

    monkeypatch.setattr(importlib.util, "find_spec", fake_find_spec)


def test_vision_client_pt_only_without_ultralytics_auto_falls_back_to_baseline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _simulate_missing_ultralytics(monkeypatch)
    assert _is_module_available("ultralytics") is False

    pt_weights = tmp_path / "best.pt"
    pt_weights.write_bytes(b"fake-pt-weights")

    auto_cfg = _make_vision_settings(tmp_path, weights_path=pt_weights, mode="auto")
    client = VisionClient(auto_cfg)

    with caplog.at_level(logging.WARNING, logger="tomori.vision.client"):
        mode, resolved_path = client._resolve_backend()

    assert mode == "baseline_pretrained_opencv"
    assert resolved_path is None
    assert any(
        "baseline_pretrained_opencv" in rec.message and "best_e2e.onnx" in rec.message
        for rec in caplog.records
    )

    readiness = client.check_readiness()
    assert readiness.ready is True
    assert readiness.mode == "baseline_pretrained_opencv"
    assert readiness.weights_path is None

    result = client.analyze_bytes(
        _make_night_png_bytes(),
        filename="night.png",
        scene_lighting_hint="night",
        save_annotated=False,
    )
    assert result.inference_mode == "baseline_pretrained_opencv"
    assert result.ai_is_baseline_mode is True


def test_vision_client_pt_only_without_ultralytics_strict_and_require_custom_raise_503(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _simulate_missing_ultralytics(monkeypatch)
    pt_weights = tmp_path / "best.pt"
    pt_weights.write_bytes(b"fake-pt-weights")

    # 1) strict_custom mode -> 503 VISION_DISABLED with missing_dependency="ultralytics"
    strict_cfg = _make_vision_settings(
        tmp_path, weights_path=pt_weights, mode="strict_custom"
    )
    strict_client = VisionClient(strict_cfg)
    with pytest.raises(VisionError) as exc_strict:
        strict_client._resolve_backend()

    assert exc_strict.value.http_status == 503
    assert exc_strict.value.code == VISION_DISABLED
    assert exc_strict.value.details["analysis_stage"] == "CONFIG_CHECK"
    assert exc_strict.value.details["missing_dependency"] == "ultralytics"
    assert exc_strict.value.details["weights_path"] == str(pt_weights)
    assert exc_strict.value.details["expected_onnx_path"] == str(
        pt_weights.with_name("best_e2e.onnx")
    )

    probe = strict_client.check_readiness()
    assert probe.ready is False
    assert probe.mode is None
    assert "ultralytics" in probe.detail

    with pytest.raises(VisionError) as exc_probe:
        strict_client.check_readiness(raise_on_error=True)
    assert exc_probe.value.code == VISION_DISABLED

    # 2) auto mode + require_custom=True -> also refuses silent baseline fallback
    auto_cfg = _make_vision_settings(tmp_path, weights_path=pt_weights, mode="auto")
    with pytest.raises(VisionError) as exc_req:
        VisionClient(auto_cfg)._resolve_backend(require_custom=True)
    assert exc_req.value.http_status == 503
    assert exc_req.value.code == VISION_DISABLED
    assert exc_req.value.details["require_custom"] is True
    assert exc_req.value.details["missing_dependency"] == "ultralytics"


def test_vision_client_prefers_sibling_onnx_without_ultralytics_and_uses_pt_if_present(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pt_weights = tmp_path / "best.pt"
    pt_weights.write_bytes(b"fake-pt-weights")

    # Control 1: when ultralytics is available and no ONNX sibling exists -> yolo26_pt
    monkeypatch.setitem(sys.modules, "ultralytics", types.ModuleType("ultralytics"))
    cfg = _make_vision_settings(tmp_path, weights_path=pt_weights, mode="strict_custom")
    assert VisionClient(cfg)._resolve_backend() == ("yolo26_pt", pt_weights)

    # Control 2: without ultralytics, sibling best_e2e.onnx wins cleanly
    _simulate_missing_ultralytics(monkeypatch)
    sibling_onnx = tmp_path / "best_e2e.onnx"
    sibling_onnx.write_bytes(b"fake-onnx")
    assert VisionClient(cfg)._resolve_backend() == ("yolo26_onnx_e2e", sibling_onnx)


def _load_isolated_settings_module(module_file: Path, module_name: str) -> Any:
    spec = importlib.util.spec_from_file_location(module_name, module_file)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.Settings.model_rebuild(_types_namespace=vars(mod))
    return mod


@pytest.fixture
def isolated_config_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    import os

    conflict_dir = tmp_path / "conflicting-config"
    conflict_dir.mkdir()
    config_file = conflict_dir / "application.local.yml"
    config_file.write_text("backend_port: 17777\n", encoding="utf-8")
    monkeypatch.setenv("TOMORI_CONFIG_DIR", str(conflict_dir))
    with monkeypatch.context() as isolated_env:
        isolated_env.setenv("TOMORI_CONFIG_DIR", str(tmp_path / "empty-config"))
        yield
    assert os.environ["TOMORI_CONFIG_DIR"] == str(conflict_dir)
    assert config_file.read_text(encoding="utf-8") == "backend_port: 17777\n"


def test_settings_env_file_resolves_backend_dir_across_cwds_and_env_precedence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    isolated_config_dir: None,
) -> None:
    """`Settings` reads `<backend>/.env` regardless of cwd, \
and process env wins (task-72)."""
    import tomori.settings as real_settings_mod

    source_file = Path(real_settings_mod.__file__).resolve()
    assert real_settings_mod.Settings.model_config.get("env_file") == (
        source_file.parents[1] / ".env"
    )

    # 1) Editable/source layout copy in temp dir (never touches real workspace `.env`)
    fake_backend = tmp_path / "src" / "backend"
    fake_pkg = fake_backend / "tomori"
    fake_pkg.mkdir(parents=True)
    copied_settings = fake_pkg / "settings.py"
    copied_settings.write_text(
        source_file.read_text(encoding="utf-8"), encoding="utf-8"
    )
    (fake_backend / ".env").write_text(
        "APP_ENV=development\nJWT_SECRET_KEY={{SECRET_89340929}}\nBACKEND_PORT=19141\n",
        encoding="utf-8",
    )
    other_cwd = tmp_path / "elsewhere"
    other_cwd.mkdir()
    (other_cwd / ".env").write_text(
        "JWT_SECRET_KEY={{SECRET_92643011}}\nBACKEND_PORT=19999\n",
        encoding="utf-8",
    )

    isolated_mod = _load_isolated_settings_module(
        copied_settings, "_test_settings_source_copy"
    )
    monkeypatch.delenv("JWT_SECRET_KEY", raising=False)
    monkeypatch.delenv("BACKEND_PORT", raising=False)
    monkeypatch.delenv("APP_ENV", raising=False)
    with monkeypatch.context() as probe_env:
        probe_env.setenv("JWT_SECRET_KEY", "synthetic-config-isolation-secret")
        with monkeypatch.context() as conflict_env:
            conflict_env.setenv(
                "TOMORI_CONFIG_DIR", str(tmp_path / "conflicting-config")
            )
            assert (
                isolated_mod.Settings(_env_file=tmp_path / "missing.env").backend_port
                == 17777
            )
        assert (
            isolated_mod.Settings(_env_file=tmp_path / "missing.env").backend_port
            != 17777
        )

    for cwd in (tmp_path, fake_backend, other_cwd):
        monkeypatch.chdir(cwd)
        cfg = isolated_mod.Settings()
        assert cfg.jwt_secret_key == "{{SECRET_89340929}}"
        assert cfg.backend_port == 19141

    # 2) Process environment variables always override `.env`
    monkeypatch.chdir(other_cwd)
    monkeypatch.setenv("JWT_SECRET_KEY", "{{SECRET_04523836}}")
    monkeypatch.setenv("BACKEND_PORT", "19222")
    cfg_override = isolated_mod.Settings()
    assert cfg_override.jwt_secret_key == "{{SECRET_04523836}}"
    assert cfg_override.backend_port == 19222

    # 3) Non-editable site-packages-style layout (no adjacent `.env`):
    # Ignore the CWD dotenv and use YAML for the port.
    site_pkg = tmp_path / "site-packages" / "tomori"
    site_pkg.mkdir(parents=True)
    wheel_settings = site_pkg / "settings.py"
    wheel_settings.write_text(source_file.read_text(encoding="utf-8"), encoding="utf-8")
    wheel_mod = _load_isolated_settings_module(
        wheel_settings, "_test_settings_wheel_copy"
    )
    monkeypatch.chdir(other_cwd)
    monkeypatch.setenv("JWT_SECRET_KEY", "{{SECRET_19118011}}")
    monkeypatch.delenv("BACKEND_PORT", raising=False)
    monkeypatch.setenv("TOMORI_CONFIG_DIR", str(tmp_path / "conflicting-config"))
    cfg_wheel = wheel_mod.Settings()
    assert cfg_wheel.jwt_secret_key == "{{SECRET_19118011}}"
    assert cfg_wheel.backend_port == 17777


def test_disposable_database_guard_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import psycopg
    from integration import conftest as integration

    url = "postgresql+psycopg://tester:password@127.0.0.1:35123/testdb"
    token = "a" * 64
    calls: list[str] = []

    def forbidden_connect(*args: Any, **kwargs: Any) -> None:
        calls.append("connect")
        raise AssertionError("must reject before connecting")

    monkeypatch.setattr(psycopg, "connect", forbidden_connect)
    for key in ("PGHOSTADDR", "PGSERVICE", "PGSERVICEFILE", "PGOPTIONS"):
        monkeypatch.delenv(key, raising=False)
    for key in ("DISPOSABLE", "CONFIRM_URL", "INSTANCE_TOKEN"):
        monkeypatch.delenv(f"GUARD_{key}", raising=False)
    with pytest.raises(RuntimeError, match="DISPOSABLE"):
        integration.verify_disposable_database(url, "GUARD")
    monkeypatch.setenv("GUARD_DISPOSABLE", "1")
    with pytest.raises(RuntimeError, match="CONFIRM_URL"):
        integration.verify_disposable_database(url, "GUARD")
    monkeypatch.setenv("GUARD_CONFIRM_URL", url)
    with pytest.raises(RuntimeError, match="INSTANCE_TOKEN"):
        integration.verify_disposable_database(url, "GUARD")
    monkeypatch.setenv("GUARD_INSTANCE_TOKEN", token)
    for unsafe in (
        url + "?",
        url + "#",
        url + "?host=elsewhere",
        url + "#fragment",
        url.replace("127.0.0.1", "example.com"),
        "postgresql+psycopg://tester:password@127.0.0.1:35123/tomori_dev",
    ):
        monkeypatch.setenv("GUARD_CONFIRM_URL", unsafe)
        with pytest.raises(RuntimeError):
            integration.verify_disposable_database(unsafe, "GUARD")
    monkeypatch.setenv("GUARD_CONFIRM_URL", url)
    monkeypatch.setenv("PGHOSTADDR", "192.0.2.1")
    with pytest.raises(RuntimeError, match="overrides"):
        integration.verify_disposable_database(url, "GUARD")
    assert calls == []


def test_disposable_database_guard_verifies_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import MagicMock

    import psycopg
    from integration import conftest as integration

    url = "postgresql+psycopg://tester:p%3Fw%231@127.0.0.1:35123/testdb"
    token = "b" * 64
    monkeypatch.setenv("GUARD_DISPOSABLE", "1")
    monkeypatch.setenv("GUARD_CONFIRM_URL", url)
    monkeypatch.setenv("GUARD_INSTANCE_TOKEN", token)
    for key in ("PGHOSTADDR", "PGSERVICE", "PGSERVICEFILE", "PGOPTIONS"):
        monkeypatch.delenv(key, raising=False)
    connection = MagicMock()
    connect = MagicMock()
    connect.return_value.__enter__.return_value = connection
    monkeypatch.setattr(psycopg, "connect", connect)
    for row in (
        ("testdb", "tester", "172.17.0.2", "c" * 64),
        ("other", "tester", "172.17.0.2", token),
        ("testdb", "other", "172.17.0.2", token),
        ("testdb", "tester", None, token),
        None,
    ):
        connection.execute.return_value.fetchone.return_value = row
        with pytest.raises(RuntimeError, match="identity"):
            integration.verify_disposable_database(url, "GUARD")
    connection.execute.return_value.fetchone.return_value = (
        "testdb",
        "tester",
        "172.17.0.2",
        token,
    )
    integration.verify_disposable_database(url, "GUARD")
    assert connect.call_count == 6
    assert connection.read_only is True
    assert connect.call_args.kwargs == {
        "connect_timeout": 5,
        "options": "-c default_transaction_read_only=on",
    }
    encoded_url = "postgresql+psycopg://tester:p%3Fw%231@127.0.0.1:35123/testdb"
    monkeypatch.setenv("GUARD_CONFIRM_URL", encoded_url)
    integration.verify_disposable_database(encoded_url, "GUARD")
    assert connect.call_count == 7
    connect.side_effect = psycopg.OperationalError("connection failed p?w#1")
    with pytest.raises(RuntimeError, match="identity") as exc_info:
        integration.verify_disposable_database(encoded_url, "GUARD")
    assert "p?w#1" not in str(exc_info.value)


def test_conftest_import_has_no_env_side_effects_or_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import importlib
    import os

    from integration import conftest as integration

    monkeypatch.delenv("TEST_DATABASE_URL", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    reloaded = importlib.reload(integration)
    assert not hasattr(reloaded, "DEFAULT_TEST_DATABASE_URL")
    assert reloaded.resolve_test_database_url() == ""
    assert "TEST_DATABASE_URL" not in os.environ
    assert "DATABASE_URL" not in os.environ
