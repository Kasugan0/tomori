"""Unit tests for Wave 1/2 deployment guards and lightweight `vision-runtime` fallback.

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
   - Sibling `best_e2e.onnx` alongside `.pt` -> selects `("yolo26_onnx_e2e", sibling_onnx)`
     even without `ultralytics`.
"""

from __future__ import annotations

import dataclasses
import importlib.util
import io
import logging
import secrets
import sys
import types
from pathlib import Path
from typing import Any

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
        match="jwt_secret_key must not use development placeholder or weak default in production",
    ):
        Settings(
            _env_file=None,
            app_env=prod_env,
            jwt_secret_key=weak_secret,
        )


def test_settings_accepts_strong_secret_in_production_and_placeholder_outside_production(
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
    """Simulate the `vision-runtime` environment where `ultralytics` is not installed."""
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


def test_vision_client_prefers_sibling_onnx_without_ultralytics_and_uses_pt_when_present(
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


def test_settings_env_file_resolves_backend_dir_across_cwds_and_env_precedence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`Settings` reads `<backend>/.env` regardless of cwd, and process env wins (task-72)."""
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

    # 3) Non-editable site-packages-style layout (no adjacent `.env`): process env still works
    site_pkg = tmp_path / "site-packages" / "tomori"
    site_pkg.mkdir(parents=True)
    wheel_settings = site_pkg / "settings.py"
    wheel_settings.write_text(source_file.read_text(encoding="utf-8"), encoding="utf-8")
    wheel_mod = _load_isolated_settings_module(
        wheel_settings, "_test_settings_wheel_copy"
    )
    monkeypatch.chdir(other_cwd)
    monkeypatch.setenv("JWT_SECRET_KEY", "{{SECRET_19118011}}")
    monkeypatch.setenv("BACKEND_PORT", "18141")
    cfg_wheel = wheel_mod.Settings()
    assert cfg_wheel.jwt_secret_key == "{{SECRET_19118011}}"
    assert cfg_wheel.backend_port == 18141
