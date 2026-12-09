"""Regression tests for dataset publication and image decoding failures."""

import hashlib
import json
import shutil
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import yaml

from tomori.vision.dataset_prep import (
    DatasetPrepConfig,
    DatasetSourceSpec,
    PrepResult,
    manifest_cli,
    prepare_dataset,
)
from tomori.vision.dataset_prep.cleaning import _clean_samples
from tomori.vision.dataset_prep.models import _ImageSample
from tomori.vision.dataset_prep.splits import _assign_group_splits
from tomori.vision.trainer import validate_data_yaml
from unit.test_vision_etl_and_eda import _seed_minimal_source


@pytest.fixture
def dataset_config(tmp_path: Path) -> DatasetPrepConfig:
    source = tmp_path / "source"
    specs = [
        (split, f"sample_{index}", "0 0.5 0.5 0.2 0.3\n")
        for index, split in enumerate(("train", "val", "test"))
    ]
    _seed_minimal_source(source, specs=specs, yaml_names={0: "streetlight_on"})
    return DatasetPrepConfig(
        sources=(DatasetSourceSpec(name="source", root_dir=source),),
        output_dir=tmp_path / "output",
        dedupe_phash=False,
        allow_small_groups=True,
        link_mode="copy",
    )


def test_copy_failure_preserves_existing_assets(
    dataset_config: DatasetPrepConfig,
) -> None:
    output = dataset_config.output_dir
    old = output / "images" / "train" / "old.jpg"
    old.parent.mkdir(parents=True)
    old.write_bytes(b"old image")
    metadata = output / "data.yaml"
    metadata.write_bytes(b"old metadata")
    with (
        patch.object(
            manifest_cli, "_materialize_file", side_effect=OSError("copy failed")
        ),
        pytest.raises(OSError, match="copy failed"),
    ):
        prepare_dataset(dataset_config)
    assert old.read_bytes() == b"old image"
    assert metadata.read_bytes() == b"old metadata"
    assert not list(output.glob(".dataset-*"))


def test_concurrent_publications_and_yaml_paths(
    dataset_config: DatasetPrepConfig,
) -> None:
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(prepare_dataset, (dataset_config, dataset_config)))
    assert results[0].output_dir != results[1].output_dir
    for result in results:
        assert result.output_dir.name == "dataset"
        assert result.data_yaml_path.parent == result.output_dir
        assert result.manifest_path.parent == result.output_dir
        assert "path" not in yaml.safe_load(result.data_yaml_path.read_text())
        assert json.loads(result.manifest_path.read_text())["output_dir"] == str(
            result.output_dir
        )
        assert sum(result.split_image_counts.values()) == result.total_kept_images > 0


def test_output_symlink_does_not_touch_existing_linked_assets(
    dataset_config: DatasetPrepConfig, tmp_path: Path
) -> None:
    target = tmp_path / "target"
    target.mkdir()
    external = tmp_path / "external"
    external.mkdir()
    sentinel = external / "keep"
    sentinel.write_bytes(b"safe")
    (target / "images").symlink_to(external, target_is_directory=True)
    dataset_config.output_dir.symlink_to(target, target_is_directory=True)
    result = prepare_dataset(dataset_config)
    assert result.output_dir.is_relative_to(target)
    assert sentinel.read_bytes() == b"safe"
    assert (target / "images").is_symlink()


def test_clean_read_failure_is_explicit(dataset_config: DatasetPrepConfig) -> None:
    with (
        patch("cv2.imread", return_value=None) as imread,
        pytest.raises(RuntimeError, match="清洗时无法读取图片") as exc,
    ):
        prepare_dataset(dataset_config)
    assert imread.call_args is not None
    assert imread.call_args.args[0] in str(exc.value)
    assert not list(dataset_config.output_dir.glob(".dataset-*"))


@pytest.mark.parametrize(
    "name", ["dataset #1", "dataset: special", 'dataset "quoted"', "dataset\u0085name"]
)
def test_yaml_path_roundtrip(dataset_config: DatasetPrepConfig, name: str) -> None:
    result = prepare_dataset(
        replace(dataset_config, output_dir=dataset_config.output_dir / name)
    )
    _, _, train_count = validate_data_yaml(result.data_yaml_path)
    assert train_count == result.split_image_counts["train"] > 0


@pytest.fixture(params=[True, False], ids=["original-present", "original-missing"])
def copied_dataset(
    dataset_config: DatasetPrepConfig, tmp_path: Path, request: pytest.FixtureRequest
) -> tuple[Path, PrepResult]:
    original_exists = request.param
    result = prepare_dataset(dataset_config)
    copied = shutil.copytree(result.output_dir, tmp_path / "copied dataset")
    if original_exists:
        original_train = result.output_dir / "images" / "train"
        image = next(original_train.iterdir())
        shutil.copyfile(image, original_train / f"old-only{image.suffix}")
    else:
        result.output_dir.rename(tmp_path / "displaced original")
    assert result.output_dir.exists() is original_exists
    return copied, result


def test_copy_dataset_yaml_resolves_from_new_location(
    copied_dataset: tuple[Path, PrepResult],
) -> None:
    copied, result = copied_dataset

    parsed, _, train_count = validate_data_yaml(copied / "data.yaml")

    assert train_count == result.split_image_counts["train"] > 0
    assert "path" not in parsed
    for split in ("train", "val", "test"):
        assert parsed[split] == f"images/{split}"
        assert (
            len(list((copied / parsed[split]).iterdir()))
            == result.split_image_counts[split]
        )


def test_ultralytics_resolves_copied_dataset_from_new_location(
    copied_dataset: tuple[Path, PrepResult],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("YOLO_CONFIG_DIR", str(tmp_path / "yolo-config"))
    monkeypatch.setenv("YOLO_OFFLINE", "true")
    monkeypatch.setenv("MPLCONFIGDIR", str(tmp_path / "mpl-config"))
    dataset_utils = pytest.importorskip("ultralytics.data.utils")
    monkeypatch.setattr(dataset_utils, "check_font", lambda *_: None)
    copied, _ = copied_dataset

    resolved = dataset_utils.check_det_dataset(copied / "data.yaml", autodownload=False)

    assert resolved["path"] == copied
    for split in ("train", "val", "test"):
        assert Path(resolved[split]) == copied / "images" / split


@pytest.mark.parametrize("failure", ["yaml", "manifest"])
def test_metadata_failure_removes_owned_stage(
    dataset_config: DatasetPrepConfig, failure: str
) -> None:
    write_text = Path.write_text
    source_bytes = {
        p: p.read_bytes() for p in dataset_config.sources[0].root_dir.rglob("*.jpg")
    }

    def fail_write(path: Path, data: str, **kwargs: object) -> int:
        target = "data.yaml" if failure == "yaml" else "prep_manifest.json"
        if path.name == target:
            raise OSError("metadata failed")
        return write_text(path, data, **kwargs)  # type: ignore[arg-type]

    with (
        patch.object(Path, "write_text", fail_write),
        pytest.raises(OSError, match="metadata failed"),
    ):
        prepare_dataset(replace(dataset_config, link_mode="symlink"))
    assert not list(dataset_config.output_dir.glob(".dataset-*"))
    assert all(path.read_bytes() == content for path, content in source_bytes.items())


@pytest.mark.parametrize("replacement", ["symlink", "directory", "parent"])
def test_replaced_directory_is_not_cleaned(
    dataset_config: DatasetPrepConfig, tmp_path: Path, replacement: str
) -> None:
    external = tmp_path / "external"
    external.mkdir()
    sentinel = external / "keep"
    sentinel.write_bytes(b"untouched")

    def replace_directory(cfg: DatasetPrepConfig, published: Path) -> None:
        version = cfg.output_dir.parent
        if replacement == "parent":
            root = version.parent
            root.rename(tmp_path / "moved-root")
            root.symlink_to(external, target_is_directory=True)
        else:
            version.rename(tmp_path / "moved-version")
            if replacement == "symlink":
                version.symlink_to(external, target_is_directory=True)
            else:
                version.mkdir()
                (version / "keep").write_bytes(b"replacement")
        raise OSError("injected failure")

    with (
        patch.object(
            manifest_cli, "_prepare_dataset_staged", side_effect=replace_directory
        ),
        pytest.raises(OSError, match="injected failure") as exc,
    ):
        prepare_dataset(dataset_config)
    assert sentinel.read_bytes() == b"untouched"
    assert any(
        "清理失败" in note and ".dataset-" in note for note in exc.value.__notes__
    )
    if replacement == "directory":
        assert (
            next(dataset_config.output_dir.glob(".dataset-*/keep")).read_bytes()
            == b"replacement"
        )


def test_rename_success_then_exception_preserves_published_version(
    dataset_config: DatasetPrepConfig,
) -> None:
    rename = Path.rename

    def ambiguous_rename(path: Path, target: Path) -> Path:
        result = rename(path, target)
        if path.name == "stage":
            raise OSError("ambiguous publication")
        return result

    with (
        patch.object(Path, "rename", ambiguous_rename),
        pytest.raises(OSError, match="ambiguous publication") as exc,
    ):
        prepare_dataset(dataset_config)
    versions = list(dataset_config.output_dir.glob(".dataset-*/dataset"))
    assert len(versions) == 1
    assert (versions[0] / "prep_manifest.json").is_file()
    assert "发布结果未确认" in exc.value.__notes__[0]


def test_cleanup_failure_preserves_original_error(
    dataset_config: DatasetPrepConfig,
) -> None:
    with (
        patch.object(
            manifest_cli, "_materialize_file", side_effect=OSError("copy failed")
        ),
        patch.object(
            manifest_cli,
            "_discard_stage",
            side_effect=PermissionError("cleanup denied"),
        ),
        pytest.raises(OSError, match="copy failed") as exc,
    ):
        prepare_dataset(dataset_config)
    assert "cleanup denied" in exc.value.__notes__[0]
    assert str(dataset_config.output_dir) in exc.value.__notes__[0]
    assert list(dataset_config.output_dir.glob(".dataset-*/stage"))


@pytest.mark.parametrize(
    "budget", [0.0, -1.0, float("nan"), float("inf"), -float("inf")]
)
def test_search_budget_requires_finite_positive(
    dataset_config: DatasetPrepConfig, budget: float
) -> None:
    with pytest.raises(ValueError, match="search_budget_seconds 必须是有限正数"):
        replace(dataset_config, search_budget_seconds=budget)
    assert dataset_config.search_budget_seconds == 30.0


def test_cli_search_budget_reaches_solver_and_manifest(
    dataset_config: DatasetPrepConfig, capsys: pytest.CaptureFixture[str]
) -> None:
    with patch.object(
        manifest_cli, "_assign_group_splits", wraps=_assign_group_splits
    ) as assign:
        assert (
            manifest_cli.main(
                [
                    "--source",
                    f"source={dataset_config.sources[0].root_dir}",
                    "--output-dir",
                    str(dataset_config.output_dir),
                    "--search-budget-seconds",
                    "1.25",
                    "--allow-small-groups",
                    "--no-dedupe",
                    "--link-mode",
                    "copy",
                ]
            )
            == 0
        )
    assert assign.call_args.kwargs["search_budget_seconds"] == 1.25
    summary = json.loads(capsys.readouterr().out)
    manifest = json.loads(Path(summary["manifest"]).read_text())
    assert manifest["config"]["search_budget_seconds"] == 1.25


def _cleaning_sample(cfg: DatasetPrepConfig, class_id: int) -> _ImageSample:
    return _ImageSample(
        sample_id="synthetic",
        source_name="source",
        image_path=next(cfg.sources[0].root_dir.rglob("*.jpg")),
        label_path=None,
        video_id=None,
        rf_orig_stem=None,
        source_split_hint="train",
        is_preaugmented=False,
        val_test_eligible=True,
        group_key="synthetic",
        upright_width=200,
        upright_height=200,
        exif_orientation=1,
        boxes=[(class_id, 0.5, 0.5, 0.2, 0.3)],
    )


@pytest.mark.parametrize(
    "role,class_id", [("clean_occluded_model", 3), ("clean_damaged_lamp_model", 2)]
)
def test_clean_weight_identity_is_observed_once_per_model(
    dataset_config: DatasetPrepConfig,
    tmp_path: Path,
    role: str,
    class_id: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    weights = tmp_path / "synthetic.pt"
    weights.write_bytes(b"synthetic checkpoint")
    cfg = (
        replace(dataset_config, clean_occluded_model=weights)
        if role == "clean_occluded_model"
        else replace(dataset_config, clean_damaged_lamp_model=weights)
    )
    loaded: list[str] = []
    predictions: list[str] = []

    def yolo(path: str) -> SimpleNamespace:
        loaded.append(path)

        def predict(image: str, **kwargs: object) -> list[SimpleNamespace]:
            predictions.append(image)
            return [SimpleNamespace(boxes=None)]

        return SimpleNamespace(predict=predict)

    monkeypatch.setitem(sys.modules, "ultralytics", SimpleNamespace(YOLO=yolo))
    samples = [_cleaning_sample(cfg, class_id), _cleaning_sample(cfg, class_id)]
    _, stats = _clean_samples(samples, cfg=cfg)
    assert loaded == [str(weights)]
    assert len(predictions) == 2
    assert weights.read_bytes() == b"synthetic checkpoint"
    assert stats["weight_inputs"] == [
        {
            "role": role,
            "source_name": "synthetic.pt",
            "sha256": hashlib.sha256(b"synthetic checkpoint").hexdigest(),
            "verification": "unverified",
            "verification_scope": "file_identity_only",
            "identity_observation": "before_and_after_model_load",
        }
    ]


def test_unused_clean_models_are_not_opened_or_recorded(
    dataset_config: DatasetPrepConfig,
    tmp_path: Path,
) -> None:
    cfg = replace(
        dataset_config,
        clean_occluded_model=tmp_path / "missing-occluded.pt",
        clean_damaged_lamp_model=tmp_path / "missing-lamp.pt",
    )
    result = prepare_dataset(cfg)
    manifest = json.loads(result.manifest_path.read_text())
    assert manifest["clean_stats"]["weight_inputs"] == []


@pytest.mark.parametrize("mutation", ["contents", "replacement"])
def test_clean_weight_change_fails_before_publication(
    dataset_config: DatasetPrepConfig,
    tmp_path: Path,
    mutation: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    weights = tmp_path / "synthetic.pt"
    weights.write_bytes(b"original synthetic")
    cfg = replace(dataset_config, clean_damaged_lamp_model=weights)
    for label in cfg.sources[0].root_dir.rglob("*.txt"):
        label.write_text("2 0.5 0.5 0.2 0.3\n")
    (cfg.sources[0].root_dir / "data.yaml").write_text(
        "names: {2: streetlight_damaged}\n"
    )
    predictions: list[str] = []

    def yolo(path: str) -> SimpleNamespace:
        if mutation == "replacement":
            replacement = tmp_path / "replacement.pt"
            replacement.write_bytes(b"original synthetic")
            replacement.replace(weights)
        else:
            weights.write_bytes(b"changed synthetic")

        def predict(image: str, **kwargs: object) -> list[SimpleNamespace]:
            predictions.append(image)
            return [SimpleNamespace(boxes=None)]

        return SimpleNamespace(predict=predict)

    monkeypatch.setitem(sys.modules, "ultralytics", SimpleNamespace(YOLO=yolo))
    with pytest.raises(RuntimeError, match="清洗模型加载前后文件身份变化"):
        prepare_dataset(cfg)
    assert not predictions
    assert weights.exists()
    assert not list(cfg.output_dir.glob(".dataset-*"))


def test_clean_weight_digest_change_alone_prevents_publication(
    dataset_config: DatasetPrepConfig,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    weights = tmp_path / "synthetic.pt"
    weights.write_bytes(b"unchanged synthetic checkpoint")
    cfg = replace(dataset_config, clean_damaged_lamp_model=weights)
    for label in cfg.sources[0].root_dir.rglob("*.txt"):
        label.write_text("2 0.5 0.5 0.2 0.3\n")
    (cfg.sources[0].root_dir / "data.yaml").write_text(
        "names: {2: streetlight_damaged}\n"
    )
    predictions: list[str] = []
    box = SimpleNamespace(xywhn=[SimpleNamespace(tolist=lambda: [0.5, 0.5, 0.2, 0.3])])

    def predict(image: str, **kwargs: object) -> list[SimpleNamespace]:
        predictions.append(image)
        return [SimpleNamespace(boxes=[box])]

    model = SimpleNamespace(predict=predict)
    monkeypatch.setitem(
        sys.modules, "ultralytics", SimpleNamespace(YOLO=lambda path: model)
    )
    from tomori.vision.dataset_prep import cleaning
    from tomori.vision.dataset_prep.images import _sha256_file

    weight_hashes = iter(["a" * 64, "b" * 64])

    def synthetic_hash(path: Path) -> str:
        return next(weight_hashes) if path == weights else _sha256_file(path)

    with (
        patch.object(cleaning, "_sha256_file", side_effect=synthetic_hash),
        pytest.raises(RuntimeError, match="清洗模型加载前后文件身份变化"),
    ):
        prepare_dataset(cfg)
    assert not predictions
    assert weights.read_bytes() == b"unchanged synthetic checkpoint"
    assert not list(cfg.output_dir.glob(".dataset-*"))


def test_used_clean_weight_identity_is_written_to_manifest(
    dataset_config: DatasetPrepConfig,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    weights = tmp_path / "synthetic.pt"
    weights.write_bytes(b"synthetic checkpoint")
    cfg = replace(dataset_config, clean_damaged_lamp_model=weights)
    for label in cfg.sources[0].root_dir.rglob("*.txt"):
        label.write_text("2 0.5 0.5 0.2 0.3\n")
    (cfg.sources[0].root_dir / "data.yaml").write_text(
        "names: {2: streetlight_damaged}\n"
    )
    box = SimpleNamespace(xywhn=[SimpleNamespace(tolist=lambda: [0.5, 0.5, 0.2, 0.3])])
    model = SimpleNamespace(
        predict=lambda *args, **kwargs: [SimpleNamespace(boxes=[box])]
    )
    monkeypatch.setitem(
        sys.modules, "ultralytics", SimpleNamespace(YOLO=lambda path: model)
    )
    result = prepare_dataset(cfg)
    manifest = json.loads(result.manifest_path.read_text())
    assert manifest["clean_stats"]["weight_inputs"] == [
        {
            "role": "clean_damaged_lamp_model",
            "source_name": "synthetic.pt",
            "sha256": hashlib.sha256(b"synthetic checkpoint").hexdigest(),
            "verification": "unverified",
            "verification_scope": "file_identity_only",
            "identity_observation": "before_and_after_model_load",
        }
    ]
    assert weights.read_bytes() == b"synthetic checkpoint"
