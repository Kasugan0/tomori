"""COCO 标注发现与图像索引。"""

from __future__ import annotations

import json
import math
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from tomori.vision.config import ALLOWED_EXTENSIONS

type _CocoEntry = tuple[
    int, int, list[tuple[str, str, tuple[float, float, float, float]]]
]


@dataclass
class _CocoIndex:
    """实际源图片的 COCO 标注，按源内相对路径索引。"""

    by_relative_path: dict[Path, _CocoEntry]


def _extract_coco_xyxy_from_ann(
    ann: dict[str, Any],
) -> tuple[str, tuple[float, float, float, float]] | None:
    """从单条 COCO annotation 提取 `(fmt, (xmin_px, ymin_px, xmax_px, ymax_px))`."""
    bbox = ann.get("bbox")
    if isinstance(bbox, list) and len(bbox) == 4:
        try:
            x, y, w, h = float(bbox[0]), float(bbox[1]), float(bbox[2]), float(bbox[3])
            if (
                math.isfinite(x)
                and math.isfinite(y)
                and math.isfinite(w)
                and math.isfinite(h)
            ):
                return "coco_bbox", (x, y, x + w, y + h)
        except (TypeError, ValueError):
            pass

    seg = ann.get("segmentation")
    if isinstance(seg, list) and seg:
        xs: list[float] = []
        ys: list[float] = []
        for poly in seg:
            if isinstance(poly, list) and len(poly) >= 6:
                try:
                    pts = [float(v) for v in poly]
                except (TypeError, ValueError):
                    continue
                xs.extend(pts[0::2])
                ys.extend(pts[1::2])
        if xs and ys:
            return "coco_polygon", (min(xs), min(ys), max(xs), max(ys))
    return None


def _discover_coco_index(root_dir: Path) -> _CocoIndex | None:
    """扫描 `root_dir` 下所有 COCO JSON（排除 D1 单图注释 JSON）并建立索引."""
    json_files: list[Path] = []
    source_images: set[Path] = set()
    for path in root_dir.rglob("*"):
        relative_path = path.relative_to(root_dir)
        if any(part.startswith(".") for part in relative_path.parts):
            continue
        if path.suffix == ".json" and path.is_file():
            json_files.append(path)
        elif path.suffix.lower() in ALLOWED_EXTENSIONS and path.is_file():
            source_images.add(relative_path)

    by_relative_path: dict[Path, _CocoEntry] = {}
    by_images_prefix: dict[Path, _CocoEntry] = {}
    by_basename: dict[str, _CocoEntry | None] = {}

    found_coco = False
    for jp in sorted(json_files):
        try:
            raw_bytes = jp.read_bytes()
        except OSError:
            continue
        if (
            b'"categories"' not in raw_bytes
            or b'"images"' not in raw_bytes
            or b'"annotations"' not in raw_bytes
        ):
            continue
        try:
            data = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        images_list = data.get("images")
        anns_list = data.get("annotations")
        cats_list = data.get("categories")
        if not (
            isinstance(images_list, list)
            and isinstance(anns_list, list)
            and isinstance(cats_list, list)
        ):
            continue

        found_coco = True
        cat_map: dict[int, str] = {}
        for c in cats_list:
            if isinstance(c, dict) and "id" in c and "name" in c:
                cat_map[int(c["id"])] = str(c["name"]).strip()

        anns_by_img: dict[
            int, list[tuple[str, str, tuple[float, float, float, float]]]
        ] = defaultdict(list)
        for ann in anns_list:
            if not isinstance(ann, dict) or "image_id" not in ann:
                raise ValueError(f"COCO 标注缺少 image_id: {jp}")
            img_id = int(ann["image_id"])
            parsed = _extract_coco_xyxy_from_ann(ann)
            if "category_id" not in ann or parsed is None:
                anns_by_img[img_id].append(("invalid", "", (0.0, 0.0, 0.0, 0.0)))
                continue
            cname = cat_map.get(int(ann["category_id"]), f"cat_{ann['category_id']}")
            fmt, xyxy = parsed
            anns_by_img[img_id].append((fmt, cname, xyxy))

        json_parent = jp.parent.relative_to(root_dir)
        for im_rec in images_list:
            if (
                not isinstance(im_rec, dict)
                or "id" not in im_rec
                or "file_name" not in im_rec
            ):
                continue
            img_id = int(im_rec["id"])
            file_name = Path(str(im_rec["file_name"]).replace("\\", "/").lstrip("./"))
            cw = int(im_rec.get("width") or 0)
            ch = int(im_rec.get("height") or 0)
            entry = (cw, ch, anns_by_img.get(img_id, []))

            if (json_parent / file_name) in source_images:
                by_relative_path[json_parent / file_name] = entry
            elif file_name in source_images:
                by_relative_path[file_name] = entry
            elif (json_parent / "images" / file_name) in source_images:
                by_images_prefix[json_parent / "images" / file_name] = entry
            elif (Path("images") / file_name) in source_images:
                by_images_prefix[Path("images") / file_name] = entry

            basename = file_name.name
            by_basename[basename] = None if basename in by_basename else entry

    if not found_coco:
        return None
    entries = by_images_prefix | by_relative_path
    basename_counts = Counter(path.name for path in source_images)
    for path in source_images:
        fallback_entry = by_basename.get(path.name)
        if basename_counts[path.name] == 1 and fallback_entry is not None:
            entries.setdefault(path, fallback_entry)
    return _CocoIndex(by_relative_path=entries)


def _lookup_coco_entry(
    coco: _CocoIndex, root_dir: Path, image_path: Path
) -> _CocoEntry | None:
    return coco.by_relative_path.get(image_path.relative_to(root_dir))
