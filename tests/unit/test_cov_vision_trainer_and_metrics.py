import hashlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from tomori.vision import metrics, trainer
from tomori.vision.metrics import assess_quality, to_hsv
from tomori.vision.trainer import TrainConfig, _write_sha256sums


@pytest.fixture(autouse=True)
def preserve_yolo_autoinstall(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("YOLO_AUTOINSTALL", "original")


def test_sha_manifest_contains_actual_existing_bytes(tmp_path: Path) -> None:
    payload = b"example weights"
    (tmp_path / "best.pt").write_bytes(payload)
    manifest = _write_sha256sums(tmp_path, ["best.pt", "missing.onnx"])
    assert manifest.read_text() == f"{hashlib.sha256(payload).hexdigest()}  best.pt\n"


@pytest.mark.parametrize(
    "kwargs", [{"batch": 0}, {"epochs": 0}, {"patience": -1}, {"lrf": 0}]
)
def test_train_config_rejects_invalid_values(
    tmp_path: Path, kwargs: dict[str, Any]
) -> None:
    with pytest.raises(ValueError):
        TrainConfig(data_yaml=tmp_path / "data.yaml", **kwargs)


def test_black_image_fails_quality_with_underexposure() -> None:
    image = np.zeros((32, 32, 3), dtype=np.uint8)
    quality = assess_quality(image, to_hsv(image))
    assert quality.quality_grade == "fail"
    assert quality.underexposed_ratio == 1.0
    assert quality.overexposed_ratio == 0.0
    assert any("欠曝" in warning for warning in quality.warnings)


def test_training_export_writes_evaluated_heads_and_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    weight = tmp_path / "best.pt"
    weight.write_bytes(b"model")
    calls: list[tuple[str, dict[str, Any]]] = []

    class FakeModel:
        def __init__(self, path: str) -> None:
            self.path = Path(path)
            assert self.path.read_bytes() == b"model"
            assert self.path.name == "best.pt"
            assert self.path.is_relative_to(tmp_path / "runs")

        def val(self, **kwargs: Any) -> object:
            calls.append(("val", kwargs))
            return len(calls)

        def export(self, **kwargs: Any) -> str:
            calls.append(("export", kwargs))
            output = self.path.with_suffix(".onnx")
            output.write_bytes(b"onnx")
            return str(output)

    monkeypatch.setitem(sys.modules, "ultralytics", SimpleNamespace(YOLO=FakeModel))
    monkeypatch.setattr(
        trainer, "validate_data_yaml", lambda _: ({"test": "test"}, ["a"], 2)
    )
    monkeypatch.setattr(
        trainer, "extract_det_metrics", lambda result, _: {"mAP50": result / 10}
    )
    monkeypatch.setattr(
        trainer, "_verify_exported_onnx", lambda *_, **__: {"shape": "ok"}
    )
    cfg = TrainConfig(
        data_yaml=tmp_path / "data.yaml",
        project_dir=tmp_path / "runs",
        export_only=True,
        weights_override=weight,
    )
    result = trainer.run_training_pipeline(cfg)
    published = trainer.resolve_published_artifacts(
        cfg.project_dir / f"{cfg.run_name}.json"
    )
    assert published.best_pt == result.best_pt
    assert weight.read_bytes() == result.best_pt.read_bytes() == b"model"
    assert [(k, v.get("split"), v.get("nms")) for k, v in calls[:4]] == [
        ("val", "val", False),
        ("val", "val", None),
        ("val", "test", None),
        ("val", "test", False),
    ]
    assert calls[4] == (
        "export",
        {
            "format": "onnx",
            "imgsz": 1280,
            "nms": False,
            "dynamic": False,
            "simplify": True,
        },
    )
    assert result.best_e2e_onnx.read_bytes() == b"onnx"
    metrics = json.loads(result.metrics_json.read_text())
    assert metrics["val_mAP50"] == 0.1
    assert metrics["val_metrics_e2e_head"] == {"mAP50": 0.1}
    assert metrics["val_metrics_default_head"] == {"mAP50": 0.2}
    assert metrics["test_metrics_default_head"] == {"mAP50": 0.3}
    assert metrics["test_metrics_e2e_head"] == {"mAP50": 0.4}
    assert metrics["onnx_verification"] == {"shape": "ok"}
    assert (
        f"{hashlib.sha256(b'onnx').hexdigest()}  weights/best_e2e.onnx"
        in published.sha256sums.read_text()
    )
    assert not list(published.best_pt.parent.glob(".export-*"))


@pytest.mark.parametrize("failure", ["missing", "invalid"])
def test_export_failure_never_writes_success_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    weight = tmp_path / "best.pt"
    weight.write_bytes(b"model")

    class FakeModel:
        def __init__(self, path: str) -> None:
            self.path = Path(path)

        def val(self, **kwargs: Any) -> object:
            return object()

        def export(self, **kwargs: Any) -> str:
            output = self.path.with_suffix(".onnx")
            if failure == "invalid":
                output.write_bytes(b"invalid")
            return str(output)

    def fail_verify(*args: Any, **kwargs: Any) -> None:
        raise ValueError("bad model")

    monkeypatch.setitem(sys.modules, "ultralytics", SimpleNamespace(YOLO=FakeModel))
    monkeypatch.setattr(trainer, "validate_data_yaml", lambda _: ({}, ["a"], 1))
    monkeypatch.setattr(trainer, "extract_det_metrics", lambda *_: {})
    monkeypatch.setattr(trainer, "_verify_exported_onnx", fail_verify)
    cfg = TrainConfig(
        data_yaml=tmp_path / "data.yaml",
        project_dir=tmp_path / "runs",
        export_only=True,
        weights_override=weight,
    )
    expected = FileNotFoundError if failure == "missing" else ValueError
    message = "ONNX 导出未生成文件" if failure == "missing" else "bad model"
    with pytest.raises(expected, match=message):
        trainer.run_training_pipeline(cfg)
    assert weight.read_bytes() == b"model"
    assert not (cfg.project_dir / f"{cfg.run_name}.json").exists()
    assert not list(cfg.project_dir.glob(".vision-bundle-*"))


@pytest.mark.parametrize(
    ("polished_score", "expected"),
    [(0.6, b"polished"), (0.4, b"original"), (0.5, b"original")],
)
def test_training_polish_promotes_final_weights(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    polished_score: float,
    expected: bytes,
) -> None:
    model_file = tmp_path / "yolo26s.pt"
    model_file.write_bytes(b"base")
    calls: list[dict[str, Any]] = []

    class FakeModel:
        def __init__(self, path: str) -> None:
            self.path = Path(path)
            self.trainer: Any = None

        def train(self, **kwargs: Any) -> None:
            calls.append(kwargs)
            run = Path(kwargs["project"]) / kwargs["name"]
            weights = run / "weights"
            if len(calls) == 1:
                weights.mkdir(parents=True)
                (weights / "best.pt").write_bytes(b"original")
                (weights / "last.pt").write_bytes(b"last")
                self.trainer = SimpleNamespace(
                    save_dir=run,
                    best=weights / "best.pt",
                    last=weights / "last.pt",
                    epoch=0,
                )
            else:
                weights.mkdir(parents=True)
                polished = weights / "best.pt"
                polished.write_bytes(b"polished")
                self.trainer = SimpleNamespace(best=polished)

        def val(self, **kwargs: Any) -> object:
            score = polished_score if self.path.read_bytes() == b"polished" else 0.5
            return SimpleNamespace(box=SimpleNamespace(map=score))

        def export(self, **kwargs: Any) -> str:
            output = self.path.with_suffix(".onnx")
            output.write_bytes(b"onnx")
            return str(output)

    monkeypatch.setitem(sys.modules, "ultralytics", SimpleNamespace(YOLO=FakeModel))
    monkeypatch.setattr(trainer, "validate_data_yaml", lambda _: ({}, ["a"], 1))
    monkeypatch.setattr(trainer, "extract_det_metrics", lambda *_: {})
    monkeypatch.setattr(trainer, "_verify_exported_onnx", lambda *_, **__: {})
    cfg = TrainConfig(
        data_yaml=tmp_path / "data.yaml",
        base_model=model_file,
        project_dir=tmp_path / "runs",
        epochs=20,
        close_mosaic=5,
        mosaic_polish_epochs=2,
    )
    result = trainer.run_training_pipeline(cfg)
    published = trainer.resolve_published_artifacts(
        cfg.project_dir / f"{cfg.run_name}.json"
    )
    assert published.best_pt == result.best_pt
    assert published.best_pt.read_bytes() == expected
    pre_polish = published.best_pt.parent / "best_pre_polish.pt"
    assert pre_polish.exists() == (expected == b"polished")
    if pre_polish.exists():
        assert pre_polish.read_bytes() == b"original"
        assert "weights/best_pre_polish.pt" in result.sha256sums.read_text()
    assert calls[1]["mosaic"] == calls[1]["mixup"] == calls[1]["copy_paste"] == 0.0
    assert calls[1]["epochs"] == 2


def test_validate_data_yaml_real_files_and_errors(tmp_path: Path) -> None:
    data = tmp_path / "data.yaml"
    with pytest.raises(FileNotFoundError):
        trainer.validate_data_yaml(data)
    data.write_text("- not-a-dict\n")
    with pytest.raises(ValueError, match="顶层必须为字典"):
        trainer.validate_data_yaml(data)
    data.write_text("nc: 1\n")
    with pytest.raises(ValueError, match="names"):
        trainer.validate_data_yaml(data)
    data.write_text("names: [streetlight_off]\nnc: 1\n")
    with pytest.raises(ValueError, match="前缀"):
        trainer.validate_data_yaml(data)
    data.write_text("names: [streetlight_on]\nnc: 2\n")
    with pytest.raises(ValueError, match="nc="):
        trainer.validate_data_yaml(data)
    train = tmp_path / "images"
    train.mkdir()
    (train / "a.JPG").write_bytes(b"image")
    (train / "other.txt").write_text("ignored")
    data.write_text(
        "names: {0: streetlight_on, 1: streetlight_off}\nnc: 2\ntrain: images\n"
    )
    _, names, count = trainer.validate_data_yaml(data)
    assert names == ["streetlight_on", "streetlight_off"]
    assert count == 1


def test_extract_det_metrics_maps_real_class_indices_and_missing_classes() -> None:
    assert trainer.extract_det_metrics(None, ["on"]) == {}
    assert trainer.extract_det_metrics(SimpleNamespace(box=None), ["on"]) == {}
    box = SimpleNamespace(
        ap_class_index=[1, 4],
        p=[0.8],
        r=[0.6],
        f1=[0.7],
        ap50=[0.5],
        ap=[0.4],
        map50=0.5,
        map=0.4,
        map75=0.3,
        mp=0.8,
        mr=0.6,
        fitness=lambda: 0.4,
    )
    result = trainer.extract_det_metrics(
        SimpleNamespace(box=box, speed={"inference": 1.23456}), ["on", "off"]
    )
    assert result["mAP50"] == 0.5
    assert result["speed_ms"] == {"inference": 1.235}
    assert result["per_class"]["on"]["present_in_split"] is False
    assert result["per_class"]["off"] == {
        "class_id": 1,
        "present_in_split": True,
        "precision": 0.8,
        "recall": 0.6,
        "f1": 0.7,
        "ap50": 0.5,
        "ap50_95": 0.4,
    }


def test_training_cli_dry_run_validates_yaml_without_creating_artifacts(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data = tmp_path / "data.yaml"
    data.write_text("names: [streetlight_on]\nnc: 1\n")
    project = tmp_path / "runs"
    status = trainer.main(
        [
            "--data",
            str(data),
            "--model",
            str(tmp_path / "yolo26s.pt"),
            "--project",
            str(project),
            "--batch",
            "2",
            "--dry-run",
        ]
    )
    assert status == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["dry_run"] is True
    assert payload["batch"] == 2
    assert Path(payload["run_dir"]).parent == project
    assert not project.exists()


@pytest.mark.parametrize(
    ("lap", "bright", "dark", "expected", "warnings"),
    [
        (20, 0, 0, "warn", 1),
        (60, 15, 0, "pass", 0),
        (60, 16, 0, "warn", 1),
        (60, 36, 0, "fail", 1),
        (60, 0, 61, "warn", 1),
        (60, 0, 86, "fail", 1),
    ],
)
def test_quality_thresholds_grade_and_exposure(
    monkeypatch: pytest.MonkeyPatch,
    lap: float,
    bright: int,
    dark: int,
    expected: str,
    warnings: int,
) -> None:
    bgr = np.full((10, 10, 3), 100, dtype=np.uint8)
    hsv = np.full((10, 10, 3), 100, dtype=np.uint8)
    values = hsv[:, :, 2].reshape(-1)
    values[:bright] = 255
    values[bright : bright + dark] = 0
    monkeypatch.setattr(metrics, "laplacian_variance", lambda _, *, gray=None: lap)
    quality = metrics.assess_quality(bgr, hsv)
    assert quality.quality_grade == expected
    assert len(quality.warnings) == warnings
    assert quality.overexposed_ratio == bright / 100
    assert quality.underexposed_ratio == dark / 100


def test_exported_onnx_verifier_checks_shapes_and_reads_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, list[str]]] = []
    path = tmp_path / "model.onnx"

    class Session:
        def __init__(self, name: str, providers: list[str]) -> None:
            calls.append((name, providers))

        def get_inputs(self) -> list[SimpleNamespace]:
            return [SimpleNamespace(name="in", shape=[1, 3, 1280, 1280])]

        def get_outputs(self) -> list[SimpleNamespace]:
            return [SimpleNamespace(name="out", shape=[1, 300, 6])]

        def get_modelmeta(self) -> SimpleNamespace:
            return SimpleNamespace(custom_metadata_map={"key": "value"})

    monkeypatch.setitem(
        sys.modules, "onnxruntime", SimpleNamespace(InferenceSession=Session)
    )
    actual = trainer._verify_exported_onnx(path, 1280)
    assert calls == [(str(path), ["CPUExecutionProvider"])]
    assert actual == {
        "input_name": "in",
        "output_name": "out",
        "input_shape": [1, 3, 1280, 1280],
        "output_shape": [1, 300, 6],
        "custom_metadata_map": {"key": "value"},
    }
    with pytest.raises(ValueError, match="静态张量形状不匹配"):
        trainer._verify_exported_onnx(path, 640)
