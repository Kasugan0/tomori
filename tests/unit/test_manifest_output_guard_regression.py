"""Existing container assets survive independent dataset publication and failures."""

import json
from pathlib import Path

import pytest
import yaml

from tomori.vision.dataset_prep import (
    DatasetPrepConfig,
    DatasetSourceSpec,
    manifest_cli,
    prepare_dataset,
)
from unit.test_vision_etl_and_eda import _seed_minimal_source

_SPECS = [
    (split, f"sample_{class_id}_{index}", f"{class_id} 0.5 0.5 0.2 0.3\n")
    for class_id in range(3)
    for index, split in enumerate(("train", "val", "test"))
]
_NAMES = {0: "streetlight_on", 1: "streetlight_off", 2: "streetlight_damaged"}


def _cfg(src: Path, out: Path) -> DatasetPrepConfig:
    return DatasetPrepConfig(
        sources=(DatasetSourceSpec(name="d1", root_dir=src),),
        output_dir=out,
        dedupe_phash=False,
        allow_small_groups=True,
    )


def _split_dirs(out: Path) -> list[Path]:
    return [
        out / sub / split
        for split in ("train", "val", "test")
        for sub in ("images", "labels")
    ]


def _prepare(src: Path, out: Path) -> Path:
    result = prepare_dataset(_cfg(src, out))
    dataset = result.output_dir
    assert dataset.name == "dataset"
    assert dataset.parent.parent == out.resolve()
    assert dataset.parent.name.startswith(".dataset-")
    assert result.data_yaml_path == dataset / "data.yaml"
    assert result.manifest_path == dataset / "prep_manifest.json"
    assert result.total_kept_images == len(_SPECS)
    parsed_yaml = yaml.safe_load(result.data_yaml_path.read_text(encoding="utf-8"))
    assert parsed_yaml["names"] == {**_NAMES, 3: "streetlight_occluded"}
    assert "path" not in parsed_yaml
    manifest = json.loads(result.manifest_path.read_text(encoding="utf-8"))
    assert manifest["output_dir"] == str(dataset)
    assert sum(split["images"] for split in manifest["splits"].values()) == len(_SPECS)
    for split in ("train", "val", "test"):
        images = list((dataset / "images" / split).iterdir())
        labels = list((dataset / "labels" / split).iterdir())
        assert len(images) == result.split_image_counts[split] > 0
        assert {p.stem for p in images} == {p.stem for p in labels}
        assert all(
            manifest["splits"][split]["class_box_counts"][name] > 0
            for name in _NAMES.values()
        )
    return dataset


@pytest.mark.parametrize(
    "nested_sub",
    [
        "images/train",
        "labels/train",
        "images/val",
        "labels/val",
        "images/test",
        "labels/test",
    ],
)
@pytest.mark.parametrize("nested_kind", ["empty_dir", "dir_symlink"])
def test_nested_dir_in_split_is_preserved(
    tmp_path: Path, nested_sub: str, nested_kind: str
) -> None:
    src = tmp_path / "src"
    _seed_minimal_source(src, specs=_SPECS, yaml_names=_NAMES)
    out = tmp_path / "out"
    stale_paths = [d / "stale.txt" for d in _split_dirs(out)]
    for p in stale_paths:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("keep me", encoding="utf-8")
    nested = out / nested_sub / "nested_thing"
    if nested_kind == "empty_dir":
        nested.mkdir()
    else:
        real_dir = tmp_path / "real_dir"
        real_dir.mkdir()
        (real_dir / "inner.jpg").write_bytes(b"junk")
        nested.symlink_to(real_dir, target_is_directory=True)

    _prepare(src, out)

    for p in stale_paths:
        assert p.read_text(encoding="utf-8") == "keep me"
    if nested_kind == "empty_dir":
        assert nested.is_dir() and not nested.is_symlink()
        assert list(nested.iterdir()) == []
    else:
        assert nested.is_symlink() and nested.resolve() == real_dir
        assert (real_dir / "inner.jpg").read_bytes() == b"junk"


def test_flat_stale_files_and_previous_generation_are_preserved(tmp_path: Path) -> None:
    src = tmp_path / "src"
    _seed_minimal_source(src, specs=_SPECS, yaml_names=_NAMES)
    out = tmp_path / "out"
    stale_paths = [d / "stale.txt" for d in _split_dirs(out)]
    for p in stale_paths:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("old", encoding="utf-8")

    first = _prepare(src, out)
    first_manifest = (first / "prep_manifest.json").read_bytes()
    first_yaml = (first / "data.yaml").read_bytes()
    first_files = {
        p.relative_to(first): p.read_bytes() for p in first.rglob("*") if p.is_file()
    }
    second = _prepare(src, out)

    assert first != second
    assert (first / "prep_manifest.json").read_bytes() == first_manifest
    assert (first / "data.yaml").read_bytes() == first_yaml
    assert {
        p.relative_to(first): p.read_bytes() for p in first.rglob("*") if p.is_file()
    } == first_files
    for p in stale_paths:
        assert p.read_text(encoding="utf-8") == "old"


@pytest.mark.parametrize(
    "link_target", ["images", "labels", "images/train", "labels/test"]
)
def test_split_root_symlink_and_external_target_are_preserved(
    tmp_path: Path, link_target: str
) -> None:
    src = tmp_path / "src"
    _seed_minimal_source(src, specs=_SPECS, yaml_names=_NAMES)
    out = tmp_path / "out"
    external = tmp_path / "external" / link_target.replace("/", "_")
    (external / "sentinel").mkdir(parents=True)
    (external / "sentinel" / "inner.txt").write_text("sentinel", encoding="utf-8")
    (external / "loose.txt").write_text("sentinel2", encoding="utf-8")
    link = out / link_target
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(external, target_is_directory=True)

    _prepare(src, out)

    assert link.is_symlink() and link.resolve() == external
    assert (external / "sentinel" / "inner.txt").read_text(
        encoding="utf-8"
    ) == "sentinel"
    assert (external / "loose.txt").read_text(encoding="utf-8") == "sentinel2"


@pytest.mark.parametrize("entry", ["data.yaml", "prep_manifest.json"])
def test_output_file_symlink_and_external_file_are_preserved(
    tmp_path: Path, entry: str
) -> None:
    src = tmp_path / "src"
    _seed_minimal_source(src, specs=_SPECS, yaml_names=_NAMES)
    out = tmp_path / "out"
    out.mkdir()
    external_file = tmp_path / "external" / entry
    external_file.parent.mkdir()
    external_file.write_text("do-not-touch", encoding="utf-8")
    link = out / entry
    link.symlink_to(external_file)

    _prepare(src, out)

    assert link.is_symlink() and link.resolve() == external_file
    assert external_file.read_text(encoding="utf-8") == "do-not-touch"


def test_regular_file_in_later_split_and_stale_files_are_preserved(
    tmp_path: Path,
) -> None:
    src = tmp_path / "src"
    _seed_minimal_source(src, specs=_SPECS, yaml_names=_NAMES)
    out = tmp_path / "out"
    stale_paths = [d / "stale.txt" for d in _split_dirs(out)]
    for p in stale_paths[:-1]:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("keep me", encoding="utf-8")
    blocker = out / "labels" / "test"
    blocker.write_text("i am a file", encoding="utf-8")

    _prepare(src, out)

    for p in stale_paths[:-1]:
        assert p.read_text(encoding="utf-8") == "keep me"
    assert blocker.is_file() and blocker.read_text(encoding="utf-8") == "i am a file"


@pytest.mark.parametrize("entry", ["data.yaml", "prep_manifest.json"])
def test_output_file_hardlink_and_external_file_are_preserved(
    tmp_path: Path, entry: str
) -> None:
    src = tmp_path / "src"
    _seed_minimal_source(src, specs=_SPECS, yaml_names=_NAMES)
    out = tmp_path / "out"
    out.mkdir()
    external_file = tmp_path / "external" / entry
    external_file.parent.mkdir()
    external_file.write_text("hardlinked-sentinel", encoding="utf-8")
    link = out / entry
    link.hardlink_to(external_file)
    sentinels = [directory / "stale.txt" for directory in _split_dirs(out)]
    for sentinel in sentinels:
        sentinel.parent.mkdir(parents=True, exist_ok=True)
        sentinel.write_text("preserve-split", encoding="utf-8")

    _prepare(src, out)

    assert link.samefile(external_file)
    assert external_file.read_text(encoding="utf-8") == "hardlinked-sentinel"
    assert link.read_text(encoding="utf-8") == "hardlinked-sentinel"
    for sentinel in sentinels:
        assert sentinel.read_text(encoding="utf-8") == "preserve-split"


def test_existing_plain_metadata_files_are_preserved(tmp_path: Path) -> None:
    src = tmp_path / "src"
    _seed_minimal_source(src, specs=_SPECS, yaml_names=_NAMES)
    out = tmp_path / "out"
    out.mkdir()
    (out / "data.yaml").write_text("stale-yaml", encoding="utf-8")
    (out / "prep_manifest.json").write_text("stale-manifest", encoding="utf-8")

    _prepare(src, out)

    assert (out / "data.yaml").read_text(encoding="utf-8") == "stale-yaml"
    assert (out / "prep_manifest.json").read_text(encoding="utf-8") == "stale-manifest"


@pytest.mark.parametrize("failure_point", ["stage", "publish"])
def test_failure_preserves_existing_assets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure_point: str
) -> None:
    src = tmp_path / "src"
    _seed_minimal_source(src, specs=_SPECS, yaml_names=_NAMES)
    out = tmp_path / "out"
    previous = _prepare(src, out)
    previous_files = {
        p.relative_to(previous): p.read_bytes()
        for p in previous.rglob("*")
        if p.is_file()
    }
    sentinel = out / "data.yaml"
    sentinel.write_text("original", encoding="utf-8")
    external = tmp_path / "external.txt"
    external.write_text("external", encoding="utf-8")
    link = out / "prep_manifest.json"
    link.symlink_to(external)

    def fail(*args: object, **kwargs: object) -> None:
        raise RuntimeError("injected failure")

    if failure_point == "stage":
        monkeypatch.setattr(manifest_cli, "_write_data_yaml", fail)
    else:
        monkeypatch.setattr(Path, "rename", fail)
    with pytest.raises(RuntimeError, match="injected failure"):
        prepare_dataset(_cfg(src, out))

    assert sentinel.read_text(encoding="utf-8") == "original"
    assert link.is_symlink() and link.resolve() == external
    assert external.read_text(encoding="utf-8") == "external"
    assert {
        p.relative_to(previous): p.read_bytes()
        for p in previous.rglob("*")
        if p.is_file()
    } == previous_files
