import json
import random
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from PIL import Image

from tomori.vision.dataset_prep.manifest_cli import prepare_dataset
from tomori.vision.dataset_prep.models import DatasetPrepConfig, DatasetSourceSpec


def _source(root: Path) -> tuple[Path, Path]:
    image = root / "images" / "train" / "sample.png"
    label = root / "labels" / "train" / "sample.txt"
    image.parent.mkdir(parents=True, exist_ok=True)
    label.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (32, 32), (20, 40, 60)).save(image)
    label.write_text("0 0.5 0.5 0.5 0.5\n", encoding="utf-8")
    return image, label


@pytest.mark.parametrize(
    "relation", ["same", "output_inside", "source_inside", "alias", "source_alias"]
)
def test_overlapping_roots_preserve_source(relation: str) -> None:
    with TemporaryDirectory() as directory:
        base = Path(directory)
        source = base / "source"
        image, label = _source(source)
        before = (image.read_bytes(), label.read_bytes())
        if relation == "same":
            output = source
        elif relation == "output_inside":
            output = source / "images" / "train"
        elif relation == "source_inside":
            output = base
        elif relation == "source_alias":
            alias = base / "source_alias"
            alias.symlink_to(source, target_is_directory=True)
            source = alias
            output = base / "source" / "sub"
        else:
            output = base / "alias"
            output.symlink_to(source, target_is_directory=True)
        with pytest.raises(ValueError, match="重叠"):
            prepare_dataset(
                DatasetPrepConfig((DatasetSourceSpec("source", source),), output)
            )
        assert (image.read_bytes(), label.read_bytes()) == before


@pytest.mark.parametrize(
    "name", ["../escape", "/absolute", "nested/name", "nested\\name", "", ".", ".."]
)
def test_invalid_source_name_preserves_files(name: str) -> None:
    with TemporaryDirectory() as directory:
        base = Path(directory)
        image, label = _source(base / "source")
        before = (image.read_bytes(), label.read_bytes())
        output = base / "output"
        with pytest.raises(ValueError, match="来源名"):
            prepare_dataset(
                DatasetPrepConfig((DatasetSourceSpec(name, base / "source"),), output)
            )
        assert (image.read_bytes(), label.read_bytes()) == before
        assert not output.exists()


def test_duplicate_source_names_rejected_before_output() -> None:
    with TemporaryDirectory() as directory:
        base = Path(directory)
        first = base / "first"
        second = base / "second"
        image, label = _source(first)
        _source(second)
        before = (image.read_bytes(), label.read_bytes())
        output = base / "output"
        specs = (DatasetSourceSpec("same", first), DatasetSourceSpec("same", second))
        with pytest.raises(ValueError, match="来源名重复"):
            prepare_dataset(DatasetPrepConfig(specs, output))
        assert (image.read_bytes(), label.read_bytes()) == before
        assert not output.exists()


def test_manifest_records_cleaning_configuration_and_source_counts() -> None:
    with TemporaryDirectory() as directory:
        base = Path(directory)
        source = base / "source"
        image, label = _source(source)
        for index in range(3):
            name = "sample" if index == 0 else f"sample{index}"
            Image.frombytes(
                "RGB", (32, 32), random.Random(index).randbytes(32 * 32 * 3)
            ).save(image.with_name(f"{name}.png"))
            label.with_name(f"{name}.txt").write_text(
                "".join(f"{cid} 0.5 0.5 0.5 0.5\n" for cid in range(4)),
                encoding="utf-8",
            )
        image.with_name("duplicate.png").write_bytes(image.read_bytes())
        label.with_name("duplicate.txt").write_bytes(label.read_bytes())
        (source / "metadata.csv").write_text(
            "file_name,video_id\nsample.png,videoA\nduplicate.png,videoB\n",
            encoding="utf-8",
        )
        before = (image.read_bytes(), label.read_bytes())
        result = prepare_dataset(
            DatasetPrepConfig(
                (
                    DatasetSourceSpec(
                        "valid-source", source, explicit_id_map={0: 0, 1: 1, 2: 2, 3: 3}
                    ),
                ),
                base / "output",
                allow_small_groups=True,
                dedupe_phash=False,
                train_ratio=1 / 3,
                val_ratio=1 / 3,
                test_ratio=1 / 3,
            )
        )
        manifest = json.loads(result.manifest_path.read_text(encoding="utf-8"))
        assert manifest["config"]["clean_damaged_lamp_model"] is None
        assert manifest["config"]["allow_small_groups"] is True
        assert manifest["etl_stages"]["after_cleaning"] == 3
        assert manifest["sources"][0]["raw_images_found"] == 4
        assert (
            sum(split["unique_video_ids"] for split in manifest["splits"].values()) == 2
        )
        assert manifest["sources"][0]["kept_images"] == result.total_kept_images == 3
        assert (image.read_bytes(), label.read_bytes()) == before


@pytest.mark.parametrize("kind", ["image", "label", "yaml", "coco", "voc", "metadata"])
def test_source_symlink_into_output_preserves_all_bytes(kind: str) -> None:
    with TemporaryDirectory() as directory:
        base = Path(directory)
        source = base / "source"
        image, label = _source(source)
        output = base / "output"
        old_image, old_label = _source(output)
        paths = {
            "image": (image, old_image),
            "label": (label, old_label),
            "yaml": (source / "data.yaml", output / "data.yaml"),
            "coco": (source / "annotations.json", output / "annotations.json"),
            "voc": (source / "sample.xml", output / "sample.xml"),
            "metadata": (source / "metadata.csv", output / "metadata.csv"),
        }
        link, target = paths[kind]
        if kind not in {"image", "label"}:
            target.write_text("synthetic metadata\n", encoding="utf-8")
        if link.exists():
            link.unlink()
        link.symlink_to(target)
        tracked = [path for path in base.rglob("*") if path.is_file()]
        before = {path: path.read_bytes() for path in tracked}
        with pytest.raises(ValueError, match="来源路径指向输出目录"):
            prepare_dataset(
                DatasetPrepConfig((DatasetSourceSpec("source", source),), output)
            )
        assert {path: path.read_bytes() for path in tracked} == before
        assert link.is_symlink()
