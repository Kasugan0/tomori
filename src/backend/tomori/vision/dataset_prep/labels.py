"""YOLO、COCO 和 Pascal VOC 标注解析。"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path

from tomori.vision.dataset_prep.images import (
    _clip_and_validate_xyxy,
    _transform_norm_xyxy_for_exif,
)
from tomori.vision.dataset_prep.models import DatasetSourceSpec, SourceStats
from tomori.vision.dataset_prep.sources import (
    TARGET_NAMES,
    _resolve_name_to_target,
)


def _parse_yolo_labels(
    label_path: Path,
    id_map: dict[int, tuple[int | None, str]],
    *,
    upright_w: int,
    upright_h: int,
    min_box_px: float,
    stats: SourceStats,
) -> tuple[list[tuple[int, float, float, float, float]], bool]:
    """解析 YOLO TXT（支持 5 列检测框与多边形 `cls x1 y1 ...`），返回
    `(boxes, had_raw_rows)`.
    """
    boxes: list[tuple[int, float, float, float, float]] = []
    had_raw_rows = False
    text = label_path.read_text(encoding="utf-8", errors="replace")

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        had_raw_rows = True
        stats.raw_annotations_total += 1
        if not id_map:
            raise ValueError(f"YOLO 标签缺少类别名称或显式 ID 映射: {label_path}")
        parts = line.split()
        if len(parts) < 5:
            stats.dropped_invalid_boxes += 1
            continue

        try:
            src_cls = int(float(parts[0]))
        except ValueError:
            stats.dropped_invalid_boxes += 1
            continue

        if src_cls not in id_map:
            stats.dropped_unmapped_boxes += 1
            cname = f"class_{src_cls}"
            stats.dropped_classes_counts[cname] = (
                stats.dropped_classes_counts.get(cname, 0) + 1
            )
            continue

        dst_cls, src_name = id_map[src_cls]
        if dst_cls is None or dst_cls not in TARGET_NAMES:
            stats.dropped_unmapped_boxes += 1
            stats.dropped_classes_counts[src_name] = (
                stats.dropped_classes_counts.get(src_name, 0) + 1
            )
            continue

        if len(parts) == 5:
            fmt = "yolo_bbox"
            try:
                xc, yc, bw, bh = (
                    float(parts[1]),
                    float(parts[2]),
                    float(parts[3]),
                    float(parts[4]),
                )
            except ValueError:
                stats.dropped_invalid_boxes += 1
                continue
            xmin, ymin = xc - 0.5 * bw, yc - 0.5 * bh
            xmax, ymax = xc + 0.5 * bw, yc + 0.5 * bh
        elif len(parts) >= 7 and (len(parts) - 1) % 2 == 0:
            fmt = "yolo_polygon"
            try:
                coords = [float(v) for v in parts[1:]]
            except ValueError:
                stats.dropped_invalid_boxes += 1
                continue
            xs, ys = coords[0::2], coords[1::2]
            xmin, xmax = min(xs), max(xs)
            ymin, ymax = min(ys), max(ys)
        else:
            stats.dropped_invalid_boxes += 1
            continue

        xywh, clipped, deg = _clip_and_validate_xyxy(
            xmin,
            ymin,
            xmax,
            ymax,
            img_w=upright_w,
            img_h=upright_h,
            min_box_px=min_box_px,
        )
        if clipped:
            stats.clipped_boxes += 1
        if deg or xywh is None:
            stats.dropped_degenerate_boxes += 1
            continue

        stats.format_box_counts[fmt] = stats.format_box_counts.get(fmt, 0) + 1
        map_key = f"{src_name}->{TARGET_NAMES[dst_cls]}"
        stats.mapped_classes_counts[map_key] = (
            stats.mapped_classes_counts.get(map_key, 0) + 1
        )
        stats.kept_boxes_total += 1
        boxes.append((dst_cls, *xywh))

    return boxes, had_raw_rows


def _parse_coco_entry(
    entry: tuple[int, int, list[tuple[str, str, tuple[float, float, float, float]]]],
    spec: DatasetSourceSpec,
    *,
    raw_w: int,
    raw_h: int,
    ori: int,
    upright_w: int,
    upright_h: int,
    min_box_px: float,
    stats: SourceStats,
) -> tuple[list[tuple[int, float, float, float, float]], bool]:
    cw, ch, anns = entry
    ann_w = cw if cw > 0 else upright_w
    ann_h = ch if ch > 0 else upright_h
    need_exif_rot = ori in {2, 3, 4, 5, 6, 7, 8} and ann_w == raw_w and ann_h == raw_h

    boxes: list[tuple[int, float, float, float, float]] = []
    had_raw_rows = bool(anns)
    for fmt, raw_name, (px_xmin, px_ymin, px_xmax, px_ymax) in anns:
        stats.raw_annotations_total += 1
        if fmt == "invalid":
            stats.dropped_invalid_boxes += 1
            continue
        dst_cls = _resolve_name_to_target(raw_name, spec)
        if dst_cls is None:
            stats.dropped_unmapped_boxes += 1
            stats.dropped_classes_counts[raw_name] = (
                stats.dropped_classes_counts.get(raw_name, 0) + 1
            )
            continue

        xmin = px_xmin / float(ann_w)
        ymin = px_ymin / float(ann_h)
        xmax = px_xmax / float(ann_w)
        ymax = px_ymax / float(ann_h)
        if need_exif_rot:
            xmin, ymin, xmax, ymax = _transform_norm_xyxy_for_exif(
                xmin, ymin, xmax, ymax, ori
            )

        xywh, clipped, deg = _clip_and_validate_xyxy(
            xmin,
            ymin,
            xmax,
            ymax,
            img_w=upright_w,
            img_h=upright_h,
            min_box_px=min_box_px,
        )
        if clipped:
            stats.clipped_boxes += 1
        if deg or xywh is None:
            stats.dropped_degenerate_boxes += 1
            continue

        stats.format_box_counts[fmt] = stats.format_box_counts.get(fmt, 0) + 1
        map_key = f"{raw_name}->{TARGET_NAMES[dst_cls]}"
        stats.mapped_classes_counts[map_key] = (
            stats.mapped_classes_counts.get(map_key, 0) + 1
        )
        stats.kept_boxes_total += 1
        boxes.append((dst_cls, *xywh))

    return boxes, had_raw_rows


def _parse_voc_xml(
    xml_path: Path,
    spec: DatasetSourceSpec,
    *,
    raw_w: int,
    raw_h: int,
    ori: int,
    upright_w: int,
    upright_h: int,
    min_box_px: float,
    stats: SourceStats,
) -> tuple[list[tuple[int, float, float, float, float]], bool]:
    tree = ET.parse(xml_path)
    root_el = tree.getroot()
    size_el = root_el.find("size")
    xw = int(float(size_el.findtext("width") or 0)) if size_el is not None else 0
    xh = int(float(size_el.findtext("height") or 0)) if size_el is not None else 0
    ann_w = xw if xw > 0 else upright_w
    ann_h = xh if xh > 0 else upright_h
    need_exif_rot = ori in {2, 3, 4, 5, 6, 7, 8} and ann_w == raw_w and ann_h == raw_h

    boxes: list[tuple[int, float, float, float, float]] = []
    objs = root_el.findall("object")
    had_raw_rows = bool(objs)
    for obj in objs:
        stats.raw_annotations_total += 1
        raw_name = (obj.findtext("name") or "").strip()
        if not raw_name:
            stats.dropped_invalid_boxes += 1
            continue
        dst_cls = _resolve_name_to_target(raw_name, spec)
        if dst_cls is None:
            stats.dropped_unmapped_boxes += 1
            stats.dropped_classes_counts[raw_name] = (
                stats.dropped_classes_counts.get(raw_name, 0) + 1
            )
            continue

        bnd = obj.find("bndbox")
        if bnd is None:
            stats.dropped_invalid_boxes += 1
            continue
        try:
            px_xmin = float(bnd.findtext("xmin") or "")
            px_ymin = float(bnd.findtext("ymin") or "")
            px_xmax = float(bnd.findtext("xmax") or "")
            px_ymax = float(bnd.findtext("ymax") or "")
        except ValueError:
            stats.dropped_invalid_boxes += 1
            continue

        xmin = px_xmin / float(ann_w)
        ymin = px_ymin / float(ann_h)
        xmax = px_xmax / float(ann_w)
        ymax = px_ymax / float(ann_h)
        if need_exif_rot:
            xmin, ymin, xmax, ymax = _transform_norm_xyxy_for_exif(
                xmin, ymin, xmax, ymax, ori
            )

        xywh, clipped, deg = _clip_and_validate_xyxy(
            xmin,
            ymin,
            xmax,
            ymax,
            img_w=upright_w,
            img_h=upright_h,
            min_box_px=min_box_px,
        )
        if clipped:
            stats.clipped_boxes += 1
        if deg or xywh is None:
            stats.dropped_degenerate_boxes += 1
            continue

        stats.format_box_counts["voc_xml"] = (
            stats.format_box_counts.get("voc_xml", 0) + 1
        )
        map_key = f"{raw_name}->{TARGET_NAMES[dst_cls]}"
        stats.mapped_classes_counts[map_key] = (
            stats.mapped_classes_counts.get(map_key, 0) + 1
        )
        stats.kept_boxes_total += 1
        boxes.append((dst_cls, *xywh))

    return boxes, had_raw_rows
