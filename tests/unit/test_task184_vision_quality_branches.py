"""Independent geometry cases for damaged lamp filtering."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import numpy as np
from PIL import Image

from tomori.vision.dataset_prep import (
    DatasetPrepConfig,
    DatasetSourceSpec,
    prepare_dataset,
)


def test_damaged_lamp_iou_and_center_are_independent(
    tmp_path: Path, monkeypatch: Any
) -> None:
    source = tmp_path / "source"
    (source / "train" / "images").mkdir(parents=True)
    (source / "train" / "labels").mkdir(parents=True)
    (source / "data.yaml").write_text(
        "names:\n  0: streetlight_on\n  1: streetlight_off\n  2: streetlight_damaged\n",
        encoding="utf-8",
    )
    # GT is [0.3, 0.3, 0.7, 0.7]. IoUs: 19/51, 1/64, 0.
    lamps = {
        "iou_only": [0.66, 0.5, 0.3, 0.4],
        "center_only": [0.5, 0.5, 0.05, 0.05],
        "neither": [0.85, 0.85, 0.1, 0.1],
        **{f"support_{i}": [0.5, 0.5, 0.4, 0.4] for i in range(3)},
    }
    for index, stem in enumerate(lamps):
        pixels = np.random.default_rng(index).integers(
            0, 256, (256, 256, 3), dtype=np.uint8
        )
        Image.fromarray(pixels).save(source / "train" / "images" / f"{stem}.jpg")
        (source / "train" / "labels" / f"{stem}.txt").write_text(
            "0 0.2 0.2 0.1 0.1\n1 0.8 0.2 0.1 0.1\n2 0.5 0.5 0.4 0.4\n",
            encoding="utf-8",
        )

    class LampModel:
        def predict(self, path: str, **kwargs: Any) -> list[SimpleNamespace]:
            box = SimpleNamespace(xywhn=[np.array(lamps[Path(path).stem])])
            return [SimpleNamespace(boxes=[box])]

    ultralytics = ModuleType("ultralytics")
    ultralytics.YOLO = lambda _: LampModel()  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "ultralytics", ultralytics)
    monkeypatch.setenv("YOLO_AUTOINSTALL", "False")
    lamp_weights = tmp_path / "lamp.pt"
    lamp_weights.write_bytes(b"test lamp weights")

    result = prepare_dataset(
        DatasetPrepConfig(
            sources=(DatasetSourceSpec(name="d3", root_dir=source),),
            output_dir=tmp_path / "output",
            dedupe_phash=False,
            clean_damaged_lamp_model=lamp_weights,
            allow_small_groups=True,
        )
    )
    stats = json.loads(result.manifest_path.read_text(encoding="utf-8"))["clean_stats"]
    assert stats["damaged_kept_lamp_overlap"] == 5
    assert stats["damaged_dropped_nonlamp_boxes"] == 1
    assert stats["damaged_dropped_nonlamp_images"] == 1

    labels = list((result.output_dir / "labels").rglob("*.txt"))
    for stem, expected in (
        ("iou_only", True),
        ("center_only", True),
        ("neither", False),
    ):
        matches = [path for path in labels if stem in path.stem]
        assert len(matches) == 1
        classes = [
            line.split()[0]
            for line in matches[0].read_text(encoding="utf-8").splitlines()
        ]
        assert "0" in classes and "1" in classes
        assert ("2" in classes) is expected
