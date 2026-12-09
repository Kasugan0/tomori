import json
from pathlib import Path

import pytest

from tomori.vision.dataset_prep.coco import _discover_coco_index
from tomori.vision.dataset_prep.dedupe import _dedupe_exact_and_rf
from tomori.vision.dataset_prep.labels import _parse_coco_entry, _parse_yolo_labels
from tomori.vision.dataset_prep.manifest_cli import _read_annotations
from tomori.vision.dataset_prep.models import (
    DatasetSourceSpec,
    SourceStats,
    _ImageSample,
)
from tomori.vision.dataset_prep.sources import _build_id_map, _find_yolo_label_file


def test_invalid_coco_annotation_is_not_negative(tmp_path: Path) -> None:
    (tmp_path / "image.jpg").touch()
    (tmp_path / "annotations.json").write_text(
        json.dumps(
            {
                "images": [
                    {"id": 1, "file_name": "image.jpg", "width": 100, "height": 100}
                ],
                "categories": [{"id": 1, "name": "on"}],
                "annotations": [{"image_id": 1, "category_id": 1, "bbox": ["bad"]}],
            }
        )
    )
    index = _discover_coco_index(tmp_path)
    assert index is not None
    stats = SourceStats("source", str(tmp_path))
    boxes, had_rows = _parse_coco_entry(
        index.by_relative_path[Path("image.jpg")],
        DatasetSourceSpec("source", tmp_path),
        raw_w=100,
        raw_h=100,
        ori=1,
        upright_w=100,
        upright_h=100,
        min_box_px=1,
        stats=stats,
    )
    assert boxes == []
    assert had_rows
    assert stats.raw_annotations_total == stats.dropped_invalid_boxes == 1


def test_yolo_missing_class_names_requires_explicit_mapping(tmp_path: Path) -> None:
    spec = DatasetSourceSpec("other", tmp_path)
    label = tmp_path / "image.txt"
    label.write_text("0 0.5 0.5 0.2 0.2\n")
    with pytest.raises(ValueError, match="类别名称"):
        _parse_yolo_labels(
            label,
            _build_id_map(spec, {}),
            upright_w=100,
            upright_h=100,
            min_box_px=1,
            stats=SourceStats("other", str(tmp_path)),
        )
    mapped = DatasetSourceSpec("other", tmp_path, explicit_id_map={0: 1})
    boxes, _ = _parse_yolo_labels(
        label,
        _build_id_map(mapped, {}),
        upright_w=100,
        upright_h=100,
        min_box_px=1,
        stats=SourceStats("other", str(tmp_path)),
    )
    assert boxes[0][0] == 1


def test_conflicting_yolo_sidecars_raise(tmp_path: Path) -> None:
    images = tmp_path / "images"
    labels = tmp_path / "labels"
    images.mkdir()
    labels.mkdir()
    image = images / "image.jpg"
    image.touch()
    (images / "image.txt").write_text("1 0.5 0.5 0.2 0.2\n")
    label = labels / "image.txt"
    label.write_text("0 0.5 0.5 0.2 0.2\n")
    with pytest.raises(ValueError, match="冲突"):
        _find_yolo_label_file(tmp_path, image)
    label.write_text("1   0.5 0.5  0.2 0.2\r\n# comment\n")
    assert _find_yolo_label_file(tmp_path, image) == label
    label.write_text("invalid\n")
    with pytest.raises(ValueError, match="冲突"):
        _find_yolo_label_file(tmp_path, image)


def test_yolo_lookup_does_not_use_another_split_label(tmp_path: Path) -> None:
    image = tmp_path / "train/images/a.jpg"
    image.parent.mkdir(parents=True)
    image.touch()
    split_label = tmp_path / "train/labels/a.txt"
    split_label.parent.mkdir(parents=True)
    split_label.write_text("0 0.5 0.5 0.2 0.2\n")
    other_image = tmp_path / "images/a.jpg"
    other_image.parent.mkdir()
    other_image.touch()
    other_label = tmp_path / "labels/a.txt"
    other_label.parent.mkdir()
    other_label.write_text("0 0.3 0.3 0.1 0.1\n")
    assert _find_yolo_label_file(tmp_path, image) == split_label
    label_file = _find_yolo_label_file(tmp_path, image)
    assert label_file is not None
    boxes, had_rows = _parse_yolo_labels(
        label_file,
        {0: (0, "on")},
        upright_w=100,
        upright_h=100,
        min_box_px=1,
        stats=SourceStats("source", str(tmp_path)),
    )
    assert had_rows and boxes[0][1] == pytest.approx(0.5)


def test_nested_image_flat_yolo_label_and_ambiguous_fallback(tmp_path: Path) -> None:
    image = tmp_path / "photos/a.jpg"
    image.parent.mkdir()
    image.touch()
    label = tmp_path / "labels/a.txt"
    label.parent.mkdir()
    label.write_text("0 0.5 0.5 0.2 0.2\n")
    spec = DatasetSourceSpec("source", tmp_path, format_hint="yolo")
    boxes, resolved, fmt, had_rows = _read_annotations(
        image,
        spec,
        image_shape=(100, 100, 1, 100, 100),
        id_map={0: (0, "on")},
        coco_idx=None,
        min_box_px=1,
        stats=SourceStats("source", str(tmp_path)),
    )
    assert resolved == label and fmt == "yolo" and had_rows and len(boxes) == 1
    other = tmp_path / "other/a.png"
    other.parent.mkdir()
    other.touch()
    with pytest.raises(ValueError, match="无法唯一对应"):
        _read_annotations(
            image,
            spec,
            image_shape=(100, 100, 1, 100, 100),
            id_map={0: (0, "on")},
            coco_idx=None,
            min_box_px=1,
            stats=SourceStats("source", str(tmp_path)),
        )


def test_flat_label_uses_prebuilt_image_stem_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    image = tmp_path / "photos/a.jpg"
    image.parent.mkdir()
    image.touch()
    label = tmp_path / "labels/a.txt"
    label.parent.mkdir()
    label.write_text("0 0.5 0.5 0.2 0.2\n")

    def fail_scan(path: Path) -> object:
        raise AssertionError("扁平标签查找不应重新递归扫描")

    monkeypatch.setattr(Path, "rglob", fail_scan)
    assert _find_yolo_label_file(tmp_path, image, same_stem_images=1) == label
    with pytest.raises(ValueError, match="无法唯一对应"):
        _find_yolo_label_file(tmp_path, image, same_stem_images=2)


def test_coco_and_yolo_equivalent_boxes_dedupe(tmp_path: Path) -> None:
    image = tmp_path / "image.jpg"
    image.touch()
    (tmp_path / "annotations.json").write_text(
        json.dumps(
            {
                "images": [
                    {"id": 1, "file_name": "image.jpg", "width": 100, "height": 100}
                ],
                "categories": [{"id": 1, "name": "on"}],
                "annotations": [
                    {"image_id": 1, "category_id": 1, "bbox": [1, 40, 4, 20]}
                ],
            }
        )
    )
    label = tmp_path / "image.txt"
    label.write_text("0 0.03 0.5 0.04 0.2\n")
    index = _discover_coco_index(tmp_path)
    assert index is not None
    stats = SourceStats("source", str(tmp_path))
    coco_boxes, _ = _parse_coco_entry(
        index.by_relative_path[Path("image.jpg")],
        DatasetSourceSpec("source", tmp_path),
        raw_w=100,
        raw_h=100,
        ori=1,
        upright_w=100,
        upright_h=100,
        min_box_px=1,
        stats=stats,
    )
    yolo_boxes, _ = _parse_yolo_labels(
        label,
        {0: (0, "on")},
        upright_w=100,
        upright_h=100,
        min_box_px=1,
        stats=stats,
    )
    assert coco_boxes != yolo_boxes

    def sample(
        name: str, boxes: list[tuple[int, float, float, float, float]]
    ) -> _ImageSample:
        return _ImageSample(
            name,
            "source",
            tmp_path / name,
            None,
            None,
            None,
            "",
            False,
            True,
            name,
            100,
            100,
            1,
            boxes,
            content_sha256="same",
        )

    def dedupe(
        boxes: list[tuple[int, float, float, float, float]],
    ) -> list[_ImageSample]:
        return _dedupe_exact_and_rf(
            [sample("coco", coco_boxes), sample("yolo", boxes)],
            dedupe_rf_siblings=False,
            stats_by_source={"source": stats},
        )

    assert len(dedupe(yolo_boxes)) == 1
    cls, x, y, w, h = yolo_boxes[0]
    second = (cls, 0.7, y, w, h)
    assert (
        len(
            _dedupe_exact_and_rf(
                [
                    sample("a", [coco_boxes[0], second]),
                    sample("b", [second, yolo_boxes[0]]),
                ],
                dedupe_rf_siblings=False,
                stats_by_source={"source": stats},
            )
        )
        == 1
    )
    with pytest.raises(ValueError, match="标注冲突"):
        dedupe([(cls, x + 1e-5, y, w, h)])
    with pytest.raises(ValueError, match="标注冲突"):
        dedupe([])


def test_identical_images_with_different_annotations_raise() -> None:
    def sample(name: str, cls: int) -> _ImageSample:
        return _ImageSample(
            name,
            "source",
            Path(name),
            None,
            None,
            None,
            "",
            False,
            True,
            name,
            100,
            100,
            1,
            [(cls, 0.5, 0.5, 0.2, 0.2)],
            content_sha256="same",
        )

    stats = {"source": SourceStats("source", "")}
    with pytest.raises(ValueError, match="标注冲突"):
        _dedupe_exact_and_rf(
            [sample("a", 0), sample("b", 1)],
            dedupe_rf_siblings=False,
            stats_by_source=stats,
        )
    result = _dedupe_exact_and_rf(
        [sample("a", 0), sample("b", 0)],
        dedupe_rf_siblings=False,
        stats_by_source=stats,
    )
    assert len(result) == 1
