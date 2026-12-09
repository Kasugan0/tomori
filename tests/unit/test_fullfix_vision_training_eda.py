import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, NoReturn

import pytest
from PIL import Image

from tomori.vision import config, eda, trainer


@pytest.fixture(autouse=True)
def preserve_yolo_autoinstall(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("YOLO_AUTOINSTALL", "test-original")


@pytest.mark.parametrize(
    "names",
    [
        [],
        {},
        {7: config.RAW_CLASSES[0]},
        {0: config.RAW_CLASSES[0], 2: config.RAW_CLASSES[1]},
    ],
)
def test_reject_invalid_class_indices(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, names: object
) -> None:
    monkeypatch.setattr(trainer, "_load_yaml_dict", lambda _: {"names": names})
    with pytest.raises(ValueError):
        trainer.validate_data_yaml(tmp_path / "data.yaml")


def test_valid_class_indices(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "image.png").write_bytes(b"synthetic")
    monkeypatch.setattr(
        trainer,
        "_load_yaml_dict",
        lambda _: {"names": {"0": config.RAW_CLASSES[0]}, "train": "image.png"},
    )
    assert trainer.validate_data_yaml(tmp_path / "data.yaml")[1] == [
        config.RAW_CLASSES[0]
    ]


def test_eda_same_stem_unlabelled_and_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for split, width in (("train", 100), ("val", 200), ("test", 300)):
        image = tmp_path / split / "images" / "same.png"
        image.parent.mkdir(parents=True)
        Image.new("RGB", (width, 100)).save(image)
        if split != "test":
            label = tmp_path / split / "labels" / "same.txt"
            label.parent.mkdir(parents=True)
            label.write_text("0 0.5 0.5 0.5 0.5\n")
    (tmp_path / "prep_manifest.json").write_text(
        json.dumps({"splits": {"train": {}}, "leakage_checks": {"ok": True}})
    )
    monkeypatch.setattr(eda, "_brightness_stats", lambda _: None)
    report = eda.run_eda([("synthetic", tmp_path)], output_dir=tmp_path / "report")
    boxes = report["datasets"][0]["boxes"]
    assert boxes["total_boxes"] == 2
    assert boxes["pixel_width"]["min"] == 50
    assert boxes["pixel_width"]["max"] == 100
    assert boxes["boxes_per_image"]["count"] == 3
    assert boxes["boxes_per_image"]["mean"] == 0.67
    assert report["imgsz_comparison"]["boxes_compared"] == 2
    assert (
        report["datasets"][0]["merged_manifest"]["verification"]
        == "unverified_manifest_claims"
    )
    assert "未复核" in (tmp_path / "report" / "dataset-eda-report.md").read_text()


def test_existing_publication_rejected_before_model_import(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        trainer, "validate_data_yaml", lambda _: ({}, [config.RAW_CLASSES[0]], 1)
    )
    run = tmp_path / "run"
    run.mkdir()
    (run / "metrics.json").write_text("old")
    cfg = trainer.TrainConfig(
        data_yaml=tmp_path / "data.yaml", project_dir=tmp_path, run_name="run"
    )
    with pytest.raises(FileExistsError):
        trainer.run_training_pipeline(cfg)
    assert (run / "metrics.json").read_text() == "old"


def test_failed_export_verification_does_not_publish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    weights = tmp_path / "weights"
    weights.mkdir()
    pt = weights / "best.pt"
    pt.write_bytes(b"synthetic")
    original_onnx = weights / "best.onnx"
    original_onnx.write_bytes(b"existing asset")

    class FakeModel:
        def __init__(self, path: str | Path) -> None:
            self.path = Path(path)

        def val(self, **_kwargs: Any) -> None:
            return None

        def export(self, **_kwargs: Any) -> str:
            exported = self.path.with_suffix(".onnx")
            exported.write_bytes(b"synthetic")
            return str(exported)

    monkeypatch.setitem(sys.modules, "ultralytics", SimpleNamespace(YOLO=FakeModel))
    monkeypatch.setattr(
        trainer, "validate_data_yaml", lambda _: ({}, [config.RAW_CLASSES[0]], 1)
    )

    def fail_verification(*_args: Any, **_kwargs: Any) -> NoReturn:
        raise ValueError("invalid export")

    monkeypatch.setattr(trainer, "_verify_exported_onnx", fail_verification)
    cfg = trainer.TrainConfig(
        data_yaml=tmp_path / "data.yaml",
        project_dir=tmp_path / "runs",
        export_only=True,
        weights_override=pt,
    )
    with pytest.raises(ValueError, match="invalid export"):
        trainer.run_training_pipeline(cfg)
    assert not (weights / "best_e2e.onnx").exists()
    assert not (tmp_path / "metrics.json").exists()
    assert not (tmp_path / "SHA256SUMS").exists()
    assert original_onnx.read_bytes() == b"existing asset"
    assert pt.read_bytes() == b"synthetic"
    assert not list(weights.glob(".export-*"))
    assert not list((tmp_path / "runs").glob(".vision-bundle-*"))


def test_input_hash_failure_prevents_evaluation_and_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pt = tmp_path / "original.pt"
    pt.write_bytes(b"original")
    monkeypatch.setattr(
        trainer, "validate_data_yaml", lambda _: ({}, [config.RAW_CLASSES[0]], 1)
    )
    model_calls: list[object] = []
    monkeypatch.setitem(
        sys.modules,
        "ultralytics",
        SimpleNamespace(YOLO=lambda path: model_calls.append(path)),
    )

    def fail_hash(_path: Path) -> NoReturn:
        raise OSError("input hash failure")

    monkeypatch.setattr(trainer, "_sha256_file", fail_hash)
    cfg = trainer.TrainConfig(
        data_yaml=tmp_path / "data.yaml",
        project_dir=tmp_path / "runs",
        export_only=True,
        weights_override=pt,
    )
    with pytest.raises(OSError, match="input hash failure"):
        trainer.run_training_pipeline(cfg)
    assert model_calls == []
    assert not (cfg.project_dir / "streetlight_v1.json").exists()
    assert not list(cfg.project_dir.glob(".vision-bundle-*"))
    assert pt.read_bytes() == b"original"


@pytest.mark.parametrize("failure", [None, "hash", "manifest", "link"])
def test_staged_export_publishes_last(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str | None
) -> None:
    weights = tmp_path / "weights"
    weights.mkdir()
    pt = weights / "foo.pt"
    pt.write_bytes(b"original pt")
    sibling = weights / "foo.onnx"
    sibling.write_bytes(b"existing onnx")
    final = weights / "best_e2e.onnx"
    eval_splits: list[str] = []

    class FakeModel:
        def __init__(self, path: str | Path) -> None:
            self.path = Path(path)

        def val(self, **kwargs: Any) -> None:
            eval_splits.append(kwargs["split"])

        def export(self, **_kwargs: Any) -> str:
            assert self.path.parent != weights
            exported = self.path.with_suffix(".onnx")
            exported.write_bytes(b"exported onnx")
            return str(exported)

    monkeypatch.setitem(sys.modules, "ultralytics", SimpleNamespace(YOLO=FakeModel))
    monkeypatch.setattr(
        trainer, "validate_data_yaml", lambda _: ({}, [config.RAW_CLASSES[0]], 1)
    )
    monkeypatch.setattr(
        trainer,
        "validate_data_yaml",
        lambda _: ({"test": ["test-a", "test-b"]}, [config.RAW_CLASSES[0]], 1),
    )
    monkeypatch.setattr(trainer, "_verify_exported_onnx", lambda *_args, **_kwargs: {})
    real_hash = trainer._sha256_file
    real_link = os.link

    def checked_hash(path: Path) -> str:
        assert not final.exists()
        if failure == "hash" and path.suffix == ".onnx":
            raise OSError("hash failure")
        return real_hash(path)

    def checked_link(
        source: str | bytes | os.PathLike[str] | os.PathLike[bytes],
        target: str | bytes | os.PathLike[str] | os.PathLike[bytes],
    ) -> None:
        assert not (tmp_path / "runs" / "streetlight_v1.json").exists()
        if failure == "link":
            raise OSError("link unsupported")
        real_link(source, target)

    monkeypatch.setattr(trainer, "_sha256_file", checked_hash)
    monkeypatch.setattr(os, "link", checked_link)
    if failure == "manifest":

        def fail_manifest(*_args: Any, **_kwargs: Any) -> NoReturn:
            raise OSError("manifest failure")

        monkeypatch.setattr(trainer, "_write_sha256sums", fail_manifest)
    cfg = trainer.TrainConfig(
        data_yaml=tmp_path / "data.yaml",
        project_dir=tmp_path / "runs",
        export_only=True,
        weights_override=pt,
    )
    if failure:
        with pytest.raises(OSError):
            trainer.run_training_pipeline(cfg)
        assert not final.exists()
        assert not (tmp_path / "runs" / "streetlight_v1.json").exists()
        assert not list((tmp_path / "runs").glob(".vision-bundle-*"))
    else:
        result = trainer.run_training_pipeline(cfg)
        assert result.best_e2e_onnx.read_bytes() == b"exported onnx"
        assert (
            trainer.resolve_published_artifacts(
                tmp_path / "runs" / "streetlight_v1.json"
            ).best_pt
            == result.best_pt
        )
        for line in result.sha256sums.read_text().splitlines():
            digest, relative = line.split("  ", 1)
            assert real_hash(result.run_dir / relative) == digest
    assert eval_splits == ["val", "val", "test", "test"]
    assert pt.read_bytes() == b"original pt"
    assert sibling.read_bytes() == b"existing onnx"
    assert not list(weights.glob(".export-*"))


@pytest.mark.parametrize("kind", ["directory", "image", "list", "txt"])
def test_nonempty_train_formats(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    images = tmp_path / "images"
    images.mkdir()
    image = images / "one.png"
    image.write_bytes(b"synthetic")
    listing = tmp_path / "train.txt"
    listing.write_text("./images/one.png\n")
    specs = {
        "directory": "images",
        "image": "images/one.png",
        "list": ["images"],
        "txt": "train.txt",
    }
    monkeypatch.setattr(
        trainer,
        "_load_yaml_dict",
        lambda _: {"names": [config.RAW_CLASSES[0]], "train": specs[kind]},
    )
    assert trainer.validate_data_yaml(tmp_path / "data.yaml")[2] == 1


@pytest.mark.parametrize("spec", [None, [], "empty", "missing.txt"])
def test_empty_or_invalid_train_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spec: object
) -> None:
    (tmp_path / "empty").mkdir()
    monkeypatch.setattr(
        trainer,
        "_load_yaml_dict",
        lambda _: {"names": [config.RAW_CLASSES[0]], "train": spec},
    )
    with pytest.raises(ValueError):
        trainer.validate_data_yaml(tmp_path / "data.yaml")


@pytest.mark.parametrize("suffix", ["bmp", "tiff"])
@pytest.mark.parametrize("kind", ["directory", "txt"])
def test_ultralytics_train_formats_include_bmp_tiff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, suffix: str, kind: str
) -> None:
    image = tmp_path / f"one.{suffix}"
    Image.new("RGB", (10, 10)).save(image)
    listing = tmp_path / "train.txt"
    listing.write_text(f"./one.{suffix}\n")
    spec = "." if kind == "directory" else "train.txt"
    monkeypatch.setattr(
        trainer,
        "_load_yaml_dict",
        lambda _: {"names": [config.RAW_CLASSES[0]], "train": spec},
    )
    assert trainer.validate_data_yaml(tmp_path / "data.yaml")[2] == 1


def test_existing_polish_directory_rejected_before_loading(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    polish = tmp_path / "run_polish"
    polish.mkdir()
    asset = polish / "best.pt"
    asset.write_bytes(b"original polish")
    monkeypatch.setattr(
        trainer, "validate_data_yaml", lambda _: ({}, [config.RAW_CLASSES[0]], 1)
    )

    def forbid_loading(*_args: Any, **_kwargs: Any) -> NoReturn:
        pytest.fail("model must not be loaded")

    monkeypatch.setitem(
        sys.modules, "ultralytics", SimpleNamespace(YOLO=forbid_loading)
    )
    cfg = trainer.TrainConfig(
        data_yaml=tmp_path / "data.yaml",
        project_dir=tmp_path,
        run_name="run",
        mosaic_polish_epochs=1,
    )
    with pytest.raises(FileExistsError, match="精修目录"):
        trainer.run_training_pipeline(cfg)
    assert asset.read_bytes() == b"original polish"


@pytest.mark.parametrize("exists", [True, False])
def test_relative_dataset_root_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exists: bool
) -> None:
    monkeypatch.chdir(tmp_path)
    configured = tmp_path / "configured"
    root = tmp_path / "dataset" if exists else configured / "dataset"
    root.mkdir(parents=True)
    Image.new("RGB", (10, 10)).save(root / "image.png")
    monkeypatch.setitem(
        sys.modules, "ultralytics.utils", SimpleNamespace(DATASETS_DIR=configured)
    )
    monkeypatch.setattr(
        trainer,
        "_load_yaml_dict",
        lambda _: {"names": [config.RAW_CLASSES[0]], "path": "dataset", "train": "."},
    )
    assert trainer.validate_data_yaml(tmp_path / "data.yaml")[2] == 1


@pytest.mark.parametrize("has_image", [True, False])
def test_train_text_list_filters_nonimage_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, has_image: bool
) -> None:
    if has_image:
        Image.new("RGB", (10, 10)).save(tmp_path / "image.bmp")
    listing = tmp_path / "paths.txt"
    listing.write_text("not an image\n./notes.csv\n./image.bmp\n")
    monkeypatch.setattr(
        trainer,
        "_load_yaml_dict",
        lambda _: {"names": [config.RAW_CLASSES[0]], "train": "paths.txt"},
    )
    if has_image:
        assert trainer.validate_data_yaml(tmp_path / "data.yaml")[2] == 1
    else:
        with pytest.raises(ValueError, match="训练集"):
            trainer.validate_data_yaml(tmp_path / "data.yaml")


@pytest.mark.parametrize("dry_run", [True, False])
def test_names_only_is_valid_for_dry_run_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dry_run: bool
) -> None:
    monkeypatch.setattr(
        trainer,
        "_load_yaml_dict",
        lambda _: {"names": [config.RAW_CLASSES[0]], "nc": 1},
    )
    monkeypatch.setitem(
        sys.modules,
        "ultralytics",
        SimpleNamespace(YOLO=lambda *_: pytest.fail("model loaded")),
    )
    cfg = trainer.TrainConfig(data_yaml=tmp_path / "data.yaml", dry_run=dry_run)
    if dry_run:
        assert trainer.run_training_pipeline(cfg).dry_run
    else:
        with pytest.raises(ValueError, match="非空训练集"):
            trainer.run_training_pipeline(cfg)


@pytest.mark.parametrize("dry_run", [True, False])
def test_explicit_invalid_train_fails_even_during_dry_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dry_run: bool
) -> None:
    monkeypatch.setattr(
        trainer,
        "_load_yaml_dict",
        lambda _: {"names": [config.RAW_CLASSES[0]], "train": "missing"},
    )
    cfg = trainer.TrainConfig(data_yaml=tmp_path / "data.yaml", dry_run=dry_run)
    with pytest.raises(ValueError, match="train 路径不存在"):
        trainer.run_training_pipeline(cfg)
