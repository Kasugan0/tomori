"""按图像亮度与模型检测结果清洗样本标注。"""

from __future__ import annotations

import os
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from tomori.vision.dataset_prep.images import _sha256_file
from tomori.vision.dataset_prep.models import DatasetPrepConfig, _ImageSample


def _load_clean_model(
    path: Path, *, role: str, weight_inputs: list[dict[str, str]]
) -> Any:
    before = path.stat()
    digest = _sha256_file(path)
    os.environ["YOLO_AUTOINSTALL"] = "False"
    ultralytics_mod: Any = __import__("ultralytics")
    model = ultralytics_mod.YOLO(str(path))
    after_digest = _sha256_file(path)
    after = path.stat()
    if (
        not os.path.samestat(before, after)
        or (before.st_size, before.st_mtime_ns, before.st_ctime_ns)
        != (after.st_size, after.st_mtime_ns, after.st_ctime_ns)
        or digest != after_digest
    ):
        raise RuntimeError(f"清洗模型加载前后文件身份变化: {path}")
    weight_inputs.append(
        {
            "role": role,
            "source_name": path.name,
            "sha256": digest,
            "verification": "unverified",
            "verification_scope": "file_identity_only",
            "identity_observation": "before_and_after_model_load",
        }
    )
    return model


def _clean_samples(
    samples: list[_ImageSample],
    *,
    cfg: DatasetPrepConfig,
) -> tuple[list[_ImageSample], dict[str, Any]]:
    """merged_v6 清洗管线：夜间过滤 + `occluded` 自证重标 + `damaged` 子集过滤.

    依据 `task-161` 实测：`occluded` 类 `~95%` 错标（楼窗/高架灯/树叶/杆上小物），
    自证重标仅 `~22%` 可归向；`damaged` 混「杆体磨损」与「灯头损坏」；
    `off`/`on` 白天帧混入为 `off` `P≈44%` 与 `on` 漏标的根因。零人工标注。

    Args:
        samples: `_cluster_and_dedupe_phash` 产出的全量样本。
        cfg: `DatasetPrepConfig`（`clean_*` 开关）。

    Returns:
        `(cleaned_samples, clean_stats)`：`cleaned_samples` 为夜间过滤 + 类清洗后的样本
        （`s.boxes` 已原地更新）；`clean_stats` 为清洗漏斗计数
        （供 `prep_manifest.json`）。
    """
    stats: dict[str, Any] = {
        "day_dropped_images": 0,
        "day_dropped_by_source": Counter(),
        "day_dropped_boxes_by_cls": Counter(),
        "occluded_relabeled_on": 0,
        "occluded_deleted": 0,
        "damaged_dropped_nonlamp_images": 0,
        "damaged_dropped_nonlamp_boxes": 0,
        "damaged_kept_lamp_overlap": 0,
        "empty_frames_dropped": 0,
        "weight_inputs": [],
    }
    cv2: Any = __import__("cv2")

    # `occluded` 自证重标模型（`best.pt`，`conf>=0.65` 判 `on` 则 `3`→`0`）与
    # `damaged` 灯头区过滤模型（`best.pt`，`conf>=0.25` 检出灯具框）共用懒加载
    occl_model = None
    lamp_model = None

    def _n2x(c: Sequence[float]) -> tuple[float, float, float, float]:
        xc, yc, w, h = c
        return (xc - w / 2, yc - h / 2, xc + w / 2, yc + h / 2)

    def _iou(a: tuple[float, ...], b: tuple[float, ...]) -> float:
        ix1, iy1 = max(a[0], b[0]), max(a[1], b[1])
        ix2, iy2 = min(a[2], b[2]), min(a[3], b[3])
        iw, ih = max(0.0, ix2 - ix1), max(0.0, iy2 - iy1)
        inter = iw * ih
        if inter <= 0:
            return 0.0
        return inter / (
            (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
        )

    kept: list[_ImageSample] = []
    keep_emptied = {spec.name: spec.keep_emptied_by_drop for spec in cfg.sources}
    for s in samples:
        had_boxes = bool(s.boxes)
        # 夜间过滤：`mean_v` 超过阈值的帧整帧剔除（`off`/`on` 白天混入为污染根因）
        img = cv2.imread(str(s.image_path))
        if img is None:
            raise RuntimeError(f"清洗时无法读取图片: {s.image_path}")
        if cfg.clean_day_mean_v_max > 0.0:
            # 夜滤：仅删「`mean_v` 超阈值 **且** 全为 `on` 框」的帧——
            # 白天亮招牌误标的 `on` 该删，
            # 但白天含 `off`/`damaged`/`occluded` 的帧是合法样本
            # （灭灯外观/损坏/遮挡不因白天失效）
            v = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)[:, :, 2].astype(float)
            if (
                s.boxes
                and float(v.mean()) > cfg.clean_day_mean_v_max
                and all(cid == 0 for cid, *_ in s.boxes)
            ):
                stats["day_dropped_images"] += 1
                stats["day_dropped_by_source"][s.source_name] += 1
                for cid, *_ in s.boxes:
                    stats["day_dropped_boxes_by_cls"][cid] += 1
                continue

        occl_results = None
        lamp_results = None
        dropped_lamp_boxes = 0
        new_boxes: list[tuple[int, float, float, float, float]] = []
        for cid, xc, yc, bw, bh in s.boxes:
            if cid == 3 and cfg.clean_occluded_model is not None:
                if occl_model is None:
                    occl_model = _load_clean_model(
                        cfg.clean_occluded_model,
                        role="clean_occluded_model",
                        weight_inputs=stats["weight_inputs"],
                    )
                # `occluded` 自证重标：框区判 `on`(cid=0) 且 `conf>=0.65`
                # → `3`→`0`，否则删框
                if occl_results is None:
                    occl_results = occl_model.predict(
                        str(s.image_path),
                        imgsz=1280,
                        conf=0.65,
                        iou=0.7,
                        verbose=False,
                    )[0]
                relabeled = False
                if occl_results.boxes is not None:
                    gb = _n2x((xc, yc, bw, bh))
                    for b in occl_results.boxes:
                        # `conf=0.65` 已做推理阈值过滤，
                        # `pcid==0` 即满足「`conf>=0.65` 判 `on`」
                        if (
                            int(b.cls[0]) == 0
                            and _iou(gb, _n2x(tuple(map(float, b.xywhn[0].tolist()))))
                            >= 0.1
                        ):
                            relabeled = True
                            break
                if relabeled:
                    new_boxes.append((0, xc, yc, bw, bh))
                    stats["occluded_relabeled_on"] += 1
                else:
                    stats["occluded_deleted"] += 1
                continue
            if cid == 3 and cfg.clean_drop_occluded:
                # `task-165`：`occluded` 弃用——
                # 无自证模型时兜底删 `cid==3`（`nc=3` 输出）
                stats["occluded_deleted"] += 1
                continue
            if cid == 2 and cfg.clean_damaged_lamp_model is not None:
                if lamp_model is None:
                    lamp_model = _load_clean_model(
                        cfg.clean_damaged_lamp_model,
                        role="clean_damaged_lamp_model",
                        weight_inputs=stats["weight_inputs"],
                    )
                # `task-204`：`d3` `damaged` 灯头区过滤——`damaged` GT 框须与任一灯具
                # 检测框 `IoU>=0.1` 或 `GT` 中心点落在灯具框内，否则剔除（`d3` 杆体/
                # 基座/地坪误标 `damaged` `~82%` 实测，`task-199` 抽检依据）
                if lamp_results is None:
                    lamp_results = lamp_model.predict(
                        str(s.image_path),
                        imgsz=1280,
                        conf=0.25,
                        iou=0.7,
                        verbose=False,
                    )[0]
                gb = _n2x((xc, yc, bw, bh))
                lamp_ok = False
                if lamp_results.boxes is not None:
                    for b in lamp_results.boxes:
                        lb = _n2x(tuple(map(float, b.xywhn[0].tolist())))
                        if _iou(gb, lb) >= 0.1 or (
                            lb[0] <= xc <= lb[2] and lb[1] <= yc <= lb[3]
                        ):
                            lamp_ok = True
                            break
                if lamp_ok:
                    stats["damaged_kept_lamp_overlap"] += 1
                    new_boxes.append((cid, xc, yc, bw, bh))
                else:
                    stats["damaged_dropped_nonlamp_boxes"] += 1
                    dropped_lamp_boxes += 1
                continue
            # `damaged` 全保留（`task-161` 已证「杆体 vs 灯头」语义混杂但不删，
            # 由 `D-30` 映射层按「设施损坏」语义处理；`lamp_model` 缺省时不过滤）
            new_boxes.append((cid, xc, yc, bw, bh))

        if dropped_lamp_boxes > 0:
            stats["damaged_dropped_nonlamp_images"] += 1

        if new_boxes or not had_boxes or keep_emptied[s.source_name]:
            s.boxes = new_boxes
            kept.append(s)
        else:
            stats["empty_frames_dropped"] += 1

    return kept, stats
