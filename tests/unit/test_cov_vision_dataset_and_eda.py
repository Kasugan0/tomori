import json
import os
from pathlib import Path
from typing import Any

import pytest

from tomori.vision import eda
from tomori.vision.dataset_prep import (
    coco,
    images,
    labels,
    manifest_cli,
    models,
    sources,
)
from tomori.vision.dataset_prep.manifest_cli import _parse_source_arg, main
from tomori.vision.dataset_prep.models import DatasetPrepConfig, DatasetSourceSpec
from tomori.vision.dataset_prep.sources import _build_id_map
from tomori.vision.eda import _percentiles
from unit.test_vision_etl_and_eda import _write_noise_img


def test_dataset_explicit_map_drops_unspecified_classes(tmp_path: Path) -> None:
    source = DatasetSourceSpec("sample", tmp_path, explicit_id_map={0: 1, 1: None})
    assert _build_id_map(source, {0: "a", 1: "b", 2: "c"}) == {
        0: (1, "a"),
        1: (None, "b"),
        2: (None, "c"),
    }


def test_dataset_rejects_invalid_mapping_and_split_ratios(tmp_path: Path) -> None:
    source = DatasetSourceSpec("sample", tmp_path, explicit_id_map={0: 99})
    with pytest.raises(ValueError, match="目标非法"):
        _build_id_map(source, {0: "a"})
    with pytest.raises(ValueError, match="比例之和"):
        DatasetPrepConfig((source,), tmp_path, train_ratio=0.9)


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"train_ratio": 0.0, "val_ratio": 0.5, "test_ratio": 0.5}, "大于 0"),
        ({"phash_threshold": -1}, "phash_threshold"),
        ({"phash_threshold": 65}, "phash_threshold"),
        ({"min_box_px": -1}, "min_box_px"),
        ({"link_mode": "invalid"}, "link_mode"),
    ],
)
def test_dataset_config_invalid_options_are_rejected(
    tmp_path: Path, kwargs: dict[str, Any], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        DatasetPrepConfig(
            (DatasetSourceSpec("x", tmp_path),), tmp_path / "out", **kwargs
        )
    with pytest.raises(ValueError, match="至少需要"):
        DatasetPrepConfig((), tmp_path / "out")


def test_eda_percentiles_interpolate_and_handle_empty() -> None:
    assert _percentiles([10, 0, 20], [0, 0.25, 0.5, 1]) == {
        "p0": 0.0,
        "p25": 5.0,
        "p50": 10.0,
        "p100": 20.0,
    }
    assert _percentiles([], [0.5]) == {"p50": 0.0}
    assert _percentiles([7], [0, 1]) == {"p0": 7.0, "p100": 7.0}


def test_source_parser_preserves_options_and_normalizes_splits() -> None:
    source = _parse_source_arg(
        "sample=/tmp/input|preaug=yes,format=coco,unlabeled=1,splits=train;valid,"
        "rfmode=phash,map=broken:2;other:DROP"
    )
    assert source.name == "sample"
    assert source.root_dir == Path("/tmp/input")
    assert source.has_preaugmentation and source.include_unlabeled
    assert source.include_splits == ("train", "val")
    assert source.format_hint == "coco"
    assert source.rf_cluster_mode == "phash"
    assert source.class_name_map == {"broken": 2, "other": "DROP"}
    legacy = _parse_source_arg("x=/tmp/data:0=2,1=DROP")
    assert legacy.explicit_id_map == {0: 2, 1: None}


@pytest.mark.parametrize("source", ["no-equals", "x=/tmp/a|bad", "x=/tmp/a|unknown=1"])
def test_source_parser_rejects_invalid_options(source: str) -> None:
    with pytest.raises(ValueError):
        _parse_source_arg(source)


def test_dataset_cli_rejects_missing_source_directory(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError, match="数据集目录不存在"):
        main(
            [
                "--source",
                f"x={tmp_path / 'missing'}",
                "--output-dir",
                str(tmp_path / "out"),
            ]
        )
    assert not (tmp_path / "out" / "prep_manifest.json").exists()


def test_eda_discovers_real_images_and_excludes_lfs_pointers(tmp_path: Path) -> None:
    from PIL import Image

    (tmp_path / "labels").mkdir()
    Image.new("RGB", (30, 20), "white").save(tmp_path / "image.jpg")
    (tmp_path / "pointer.jpg").write_text(
        "version https://git-lfs.github.com/spec/v1\n"
    )
    (tmp_path / "video.mp4").write_bytes(b"video")
    (tmp_path / ".hidden").mkdir()
    Image.new("RGB", (2, 2)).save(tmp_path / ".hidden" / "hidden.png")
    facts = eda.discover_dataset("example", tmp_path)
    assert [p.name for p in facts.images] == ["image.jpg"]
    assert [p.name for p in facts.videos] == ["video.mp4"]
    assert [p.name for p in facts.label_dirs] == ["labels"]
    assert eda._read_image_header(tmp_path / "image.jpg") == (30, 20, 1)
    assert eda._read_image_header(tmp_path / "pointer.jpg") is None
    assert eda._brightness_stats(tmp_path / "pointer.jpg") is None
    assert eda._brightness_stats(tmp_path / "image.jpg") == (255, 255, 255)


def test_eda_labels_skip_malformed_and_convert_polygon(tmp_path: Path) -> None:
    path = tmp_path / "labels.txt"
    path.write_text("bad\nnot-a-class 1 2 3 4\n1 0.5 0.4 0.2 0.1\n2 0 0 1 0 1 1 0 1\n")
    assert eda._parse_yolo_label_file(path) == [
        (1, 0.5, 0.4, 0.2, 0.1),
        (2, 0.5, 0.5, 1, 1),
    ]
    assert eda._parse_yolo_label_file(tmp_path / "missing.txt") == []
    assert eda._scene_lighting(115, 0) == "day"
    assert eda._scene_lighting(65, 75) == "night"
    assert eda._scene_lighting(66, 76) == "twilight"


@pytest.mark.parametrize("broken", [False, True])
def test_eda_cli_empty_and_unreadable_images_render_without_fabricated_values(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], broken: bool
) -> None:
    source = tmp_path / "input"
    source.mkdir()
    (source / "metadata.csv").write_text("video_id,labels_present,num_objects\n")
    if broken:
        (source / "broken.jpg").write_bytes(b"broken")
    out = tmp_path / "out"
    assert eda.main(["--source", f"empty={source}", "--output-dir", str(out)]) == 0
    markdown = (out / "dataset-eda-report.md").read_text()
    assert "| 宽 (px) | — | — | — | — | — |" in markdown
    assert "每组帧数：无数据" in markdown
    assert (out / "dataset_eda.json").is_file()
    assert f'"image_count": {int(broken)}' in capsys.readouterr().out


def test_eda_render_failure_leaves_no_partial_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "input"
    source.mkdir()
    out = tmp_path / "out"

    def fail_render(report: object) -> str:
        raise ValueError("render failure")

    monkeypatch.setattr(eda, "_render_markdown", fail_render)
    with pytest.raises(ValueError, match="render failure"):
        eda.run_eda([("empty", source)], output_dir=out)
    assert not (out / "dataset_eda.json").exists()
    assert not (out / "dataset-eda-report.md").exists()


def test_eda_rejects_existing_output_directory_without_changes(tmp_path: Path) -> None:
    source = tmp_path / "input"
    source.mkdir()
    out = tmp_path / "out"
    out.mkdir()
    marker = out / "dataset_eda.json"
    marker.write_text("existing report")
    with pytest.raises(FileExistsError):
        eda.run_eda([("empty", source)], output_dir=out)
    assert marker.read_text() == "existing report"
    assert list(out.iterdir()) == [marker]


def test_eda_cli_rejects_malformed_source(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="--source"):
        eda.main(["--source", "invalid", "--output-dir", str(tmp_path / "out")])


def test_coco_polygon_fallback_and_invalid_geometry() -> None:
    assert coco._extract_coco_xyxy_from_ann({"bbox": [2, 3, 4, 5]}) == (
        "coco_bbox",
        (2, 3, 6, 8),
    )
    assert coco._extract_coco_xyxy_from_ann(
        {
            "bbox": ["broken", 0, 2, 3],
            "segmentation": [["bad", 1, 2, 3, 4, 5], [1, 2, 4, 2, 4, 8]],
        }
    ) == ("coco_polygon", (1, 2, 4, 8))
    assert coco._extract_coco_xyxy_from_ann({"bbox": [float("nan"), 0, 1, 1]}) is None


def test_coco_index_uses_image_id_and_avoids_ambiguous_fallback(tmp_path: Path) -> None:
    data = {
        "images": [
            {"id": 1, "file_name": "a/lamp.jpg", "width": 80, "height": 40},
            {"id": 2, "file_name": "b/lamp.jpg", "width": 40, "height": 30},
            {"id": 3},
        ],
        "categories": [{"id": 3, "name": "damaged"}],
        "annotations": [
            {"image_id": 1, "category_id": 3, "bbox": [1, 2, 3, 4]},
            {"image_id": 2, "category_id": 3, "segmentation": [[1, 1, 3, 1, 3, 4]]},
            {"image_id": 2},
        ],
    }
    (tmp_path / "annotations.json").write_text(json.dumps(data))
    _write_noise_img(tmp_path / "a/lamp.jpg", "a")
    _write_noise_img(tmp_path / "b/lamp.jpg", "b")
    index = coco._discover_coco_index(tmp_path)
    assert index is not None
    found = coco._lookup_coco_entry(index, tmp_path, tmp_path / "a" / "lamp.jpg")
    assert found == (80, 40, [("coco_bbox", "damaged", (1, 2, 4, 6))])
    assert (
        coco._lookup_coco_entry(index, tmp_path, tmp_path / "unknown" / "lamp.jpg")
        is None
    )


@pytest.mark.parametrize(
    ("labelled_path", "other_path"),
    [
        ("train/lamp.jpg", "val/lamp.jpg"),
        ("train/lamp.jpg", "images/train/lamp.jpg"),
        ("exports/lamp.jpg", None),
    ],
)
def test_coco_source_matches_only_the_labelled_image(
    tmp_path: Path, labelled_path: str, other_path: str | None
) -> None:
    labelled = tmp_path / "train/lamp.jpg"
    _write_noise_img(labelled, "labelled")
    if other_path is not None:
        other = tmp_path / other_path
        _write_noise_img(other, "unlabelled")
        assert other.read_bytes() != labelled.read_bytes()
    data = {
        "images": [{"id": 1, "file_name": labelled_path, "width": 256, "height": 256}],
        "categories": [{"id": 1, "name": "streetlight_on"}],
        "annotations": [{"image_id": 1, "category_id": 1, "bbox": [32, 64, 64, 128]}],
    }
    (tmp_path / "annotations.json").write_text(json.dumps(data), encoding="utf-8")
    spec = DatasetSourceSpec("sample", tmp_path, format_hint="coco")
    stats = models.SourceStats("sample", str(tmp_path))
    samples: list[models._ImageSample] = []

    manifest_cli._scan_source(spec, min_box_px=1, stats=stats, samples=samples)

    assert stats.skipped_missing_labels == int(other_path is not None)
    assert [sample.image_path for sample in samples] == [labelled]
    assert samples[0].boxes == [(0, 0.25, 0.5, 0.25, 0.5)]


def test_yolo_parser_accounts_for_malformed_dropped_clipped_and_kept(
    tmp_path: Path,
) -> None:
    path = tmp_path / "sample.txt"
    path.write_text(
        "# comment\n\n0 1\nx 0.5 0.5 0.2 0.2\n9 0.5 0.5 0.2 0.2\n"
        "1 0.5 0.5 0.2 0.2\n0 x 0.5 0.2 0.2\n"
        "0 0 0 1 0 1 bad\n0 0 0 1 0 1\n"
        "0 0.05 0.05 0.4 0.4\n0 0.5 0.5 0.001 0.001\n"
        "0 0.1 0.1 0.3 0.1 0.3 0.3\n"
    )
    stats = models.SourceStats("sample", str(tmp_path))
    boxes, had_rows = labels._parse_yolo_labels(
        path,
        {0: (0, "on"), 1: (None, "drop")},
        upright_w=100,
        upright_h=100,
        min_box_px=2,
        stats=stats,
    )
    assert had_rows is True
    assert len(boxes) == 2
    assert boxes[0] == pytest.approx((0, 0.125, 0.125, 0.25, 0.25))
    assert boxes[1] == pytest.approx((0, 0.2, 0.2, 0.2, 0.2))
    assert stats.raw_annotations_total == 10
    assert stats.dropped_invalid_boxes == 5
    assert stats.dropped_unmapped_boxes == 2
    assert stats.dropped_degenerate_boxes == 1
    assert stats.clipped_boxes == 1
    assert stats.kept_boxes_total == 2
    assert stats.format_box_counts == {"yolo_bbox": 1, "yolo_polygon": 1}


def test_dataset_cli_real_small_dataset_creates_manifest(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import random

    from PIL import Image, ImageDraw

    root = tmp_path / "source"
    images = root / "train" / "images"
    labels = root / "train" / "labels"
    images.mkdir(parents=True)
    labels.mkdir(parents=True)
    (root / "data.yaml").write_text(
        "names: [streetlight_on, streetlight_off, streetlight_damaged]\n"
    )
    for index in range(9):
        image = Image.frombytes(
            "RGB", (64, 64), random.Random(index).randbytes(64 * 64 * 3)
        )
        ImageDraw.Draw(image).rectangle(
            (index % 3 * 8, 5, index % 3 * 8 + 8, 40), fill="white"
        )
        image.save(images / f"lamp-{index}.png")
        (labels / f"lamp-{index}.txt").write_text(f"{index % 3} 0.5 0.5 0.5 0.5\n")
    Image.new("RGB", (64, 64), "purple").save(images / "unlabelled.png")
    Image.new("RGB", (64, 64), "blue").save(images / "dropped.png")
    (labels / "dropped.txt").write_text("8 0.5 0.5 0.3 0.3\n")
    (images / "bad.png").write_bytes(b"not an image")
    (images / "empty.png").write_bytes(b"")
    (images / "video.mp4").write_bytes(b"not an image")
    (images / "data.bin").write_bytes(b"unrecognized")
    (images / ".hidden.png").write_bytes(b"ignored")
    out = tmp_path / "output"
    assert (
        main(
            [
                "--source",
                f"sample={root}",
                "--output-dir",
                str(out),
                "--no-dedupe",
                "--allow-small-groups",
                "--link-mode",
                "copy",
            ]
        )
        == 0
    )
    summary = json.loads(capsys.readouterr().out)
    assert summary["total_kept_images"] == 9
    assert sum(summary["split_image_counts"].values()) == 9
    assert Path(summary["data_yaml"]).is_file()
    assert Path(summary["manifest"]).is_file()
    source_stats = json.loads(Path(summary["manifest"]).read_text())["sources"][0]
    assert source_stats["skipped_corrupt_or_empty"] == 2
    assert source_stats["skipped_videos"] == 1
    assert source_stats["skipped_missing_labels"] == 1
    assert source_stats["skipped_emptied_by_drop"] == 1
    assert source_stats["skipped_non_images"] == 1
    dataset_dir = Path(summary["output_dir"])
    (dataset_dir / "metadata.csv").write_text(
        "video_id,labels_present,num_objects\nvideo-a,on,1\nvideo-a,off,invalid\nvideo-b,off,2\n"
    )
    report_dir = tmp_path / "report"
    assert (
        eda.main(["--source", f"merged={dataset_dir}", "--output-dir", str(report_dir)])
        == 0
    )
    report = json.loads((report_dir / "dataset_eda.json").read_text())
    dataset = report["datasets"][0]
    assert dataset["image_count"] == 9
    assert dataset["groups"]["video_id_count"] == 2
    assert dataset["groups"]["metadata_rows"] == 3
    assert dataset["merged_manifest"]["sources"][0]["name"] == "sample"
    markdown = (report_dir / "dataset-eda-report.md").read_text()
    assert "每组帧数" in markdown
    assert "sample" in markdown


@pytest.mark.parametrize(
    ("orientation", "expected"),
    [
        (1, (0.2, 0.3)),
        (2, (0.8, 0.3)),
        (3, (0.8, 0.7)),
        (4, (0.2, 0.7)),
        (5, (0.3, 0.2)),
        (6, (0.7, 0.2)),
        (7, (0.7, 0.8)),
        (8, (0.3, 0.8)),
    ],
)
def test_all_exif_orientations_map_coordinates(
    orientation: int, expected: tuple[float, float]
) -> None:
    assert images._transform_norm_point_for_exif(
        0.2, 0.3, orientation
    ) == pytest.approx(expected)


def test_annotation_clip_reversed_bounds_nonfinite_and_size_threshold() -> None:
    swapped, clipped, degenerate = images._clip_and_validate_xyxy(
        0.8, 0.9, 0.2, 0.3, img_w=100, img_h=100, min_box_px=2
    )
    assert swapped == pytest.approx((0.5, 0.6, 0.6, 0.6))
    assert (clipped, degenerate) == (False, False)
    assert images._clip_and_validate_xyxy(
        float("nan"), 0, 1, 1, img_w=100, img_h=100, min_box_px=2
    ) == (None, False, True)
    assert (
        images._clip_and_validate_xyxy(
            0, 0, 0.02, 0.02, img_w=100, img_h=100, min_box_px=2
        )[2]
        is False
    )
    assert (
        images._clip_and_validate_xyxy(0, 0, 0, 1, img_w=100, img_h=100, min_box_px=2)[
            2
        ]
        is True
    )


def test_phash_rejects_empty_and_corrupt_files(tmp_path: Path) -> None:
    path = tmp_path / "bad.jpg"
    path.write_bytes(b"")
    with pytest.raises(ValueError, match="空图片"):
        images.compute_phash64(path)
    path.write_bytes(b"broken")
    with pytest.raises(ValueError, match="图片损坏"):
        images.compute_phash64(path)


def test_class_names_fallback_and_explicit_mapping(tmp_path: Path) -> None:
    (tmp_path / "data.yaml").write_text("names: [\n")
    (tmp_path / "classes.txt").write_text("on\n\noff\n")
    assert sources._parse_yaml_or_text_names(tmp_path) == {0: "on", 1: "off"}
    (tmp_path / "data.yaml").write_text(
        "names: {1: streetlight_off, 0: streetlight_on}\n"
    )
    assert sources._parse_yaml_or_text_names(tmp_path) == {
        0: "streetlight_on",
        1: "streetlight_off",
    }
    assert sources._resolve_target_class_value(None) is None
    assert sources._resolve_target_class_value("DROP") is None
    assert sources._resolve_target_class_value(1) == 1
    assert sources._resolve_target_class_value("streetlight_on") == 0
    with pytest.raises(ValueError, match="非法目标类别"):
        sources._resolve_target_class_value(99)
    with pytest.raises(ValueError, match="无法解析"):
        sources._resolve_target_class_value("no such class")
    strict = DatasetSourceSpec(
        "x", tmp_path, class_name_map={"broken": 2}, drop_unmapped=False
    )
    assert sources._resolve_name_to_target("broken", strict) == 2
    with pytest.raises(ValueError, match="未映射类别"):
        sources._resolve_name_to_target("unknown", strict)


def test_materialize_symlink_replacement_and_hardlink_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = tmp_path / "source"
    src.write_bytes(b"content")
    dst = tmp_path / "dest" / "image"
    manifest_cli._materialize_file(src, dst, "symlink")
    assert dst.is_symlink()
    assert dst.resolve() == src

    def fail_link(*args: object, **kwargs: object) -> None:
        raise OSError("cross-device")

    monkeypatch.setattr(os, "link", fail_link)
    manifest_cli._materialize_file(src, dst, "hardlink")
    assert not dst.is_symlink()
    assert dst.read_bytes() == b"content"
    src.write_bytes(b"modified")
    assert dst.read_bytes() == b"content"


def test_voc_dataset_cli_preserves_label_and_counts_invalid_boxes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import random

    from PIL import Image

    root = tmp_path / "voc"
    images = root / "images"
    labels = root / "annotations"
    images.mkdir(parents=True)
    labels.mkdir()
    for i in range(3):
        image = Image.frombytes(
            "RGB", (40, 40), random.Random(i).randbytes(40 * 40 * 3)
        )
        image.save(images / f"lamp{i}.png")
        (labels / f"lamp{i}.xml").write_text(
            "<annotation><size><width>40</width><height>40</height></size>"
            "<object><name>streetlight_on</name><bndbox>"
            "<xmin>4</xmin><ymin>8</ymin><xmax>20</xmax><ymax>24</ymax>"
            "</bndbox></object>"
            "<object><name>streetlight_on</name></object>"
            "</annotation>"
        )
    out = tmp_path / "out"
    assert (
        main(
            [
                "--source",
                f"voc={root}|format=voc",
                "--output-dir",
                str(out),
                "--no-dedupe",
                "--allow-small-groups",
                "--link-mode",
                "copy",
            ]
        )
        == 0
    )
    summary = json.loads(capsys.readouterr().out)
    stats = json.loads(Path(summary["manifest"]).read_text())["sources"][0]
    assert summary["total_kept_images"] == 3
    assert stats["format_box_counts"]["voc_xml"] == 3
    assert stats["dropped_invalid_boxes"] == 3
    labels_out = list(Path(summary["output_dir"]).rglob("*.txt"))
    assert len(labels_out) == 3
    for label in labels_out:
        lines = label.read_text().splitlines()
        assert len(lines) == 1
        assert [float(value) for value in lines[0].split()] == pytest.approx(
            [0, 0.3, 0.4, 0.4, 0.4]
        )
