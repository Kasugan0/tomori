"""数据源类别映射、视频元数据与标签路径定位。"""

from __future__ import annotations

import csv
import re
from pathlib import Path
from typing import Any, Final

from tomori.vision import config
from tomori.vision.dataset_prep.models import DatasetPrepConfig, DatasetSourceSpec

TARGET_NAMES: Final[dict[int, str]] = dict(enumerate(config.RAW_CLASSES))
TARGET_NAME_TO_ID: Final[dict[str, int]] = {
    name: idx for idx, name in enumerate(config.RAW_CLASSES)
}

VIDEO_EXTENSIONS: Final[frozenset[str]] = frozenset(
    {
        ".mp4",
        ".mov",
        ".avi",
        ".mkv",
        ".flv",
        ".webm",
        ".m4v",
        ".ts",
        ".mpg",
        ".mpeg",
        ".wmv",
        ".m3u8",
    }
)

# Roboflow 导出文件名模式：`<orig_stem>_jpg.rf.<32hex>` 或 `<orig_stem>.rf.<32hex>`
_RF_STEM_RE: Final[re.Pattern[str]] = re.compile(
    r"^(.+?)(?:_(?:jpg|jpeg|png|webp|bmp))?\.rf\.[0-9a-fA-F]{32}$",
    re.IGNORECASE,
)


def _norm_label(raw: str) -> str:
    """将原始类名规范化为小写下划线形式，便于稳健语义匹配."""
    return re.sub(r"[\s\-]+", "_", raw.strip().lower())


# 仅收录语义明确且与 Tomori 4 类一致的别名；
# 严禁将 `pole` / `utility_pole` / `street_light` / `normal`
# 等健康杆体或泛化类名纳入破损映射！
SOURCE_CLASS_ALIASES: Final[dict[str, int]] = {
    "streetlight_on": 0,
    "lamp_on": 0,
    "working": 0,
    "on": 0,
    "on_streetlight": 0,
    "lit": 0,
    "working_light": 0,
    "working_streetlight": 0,
    "working_street_light": 0,
    "good_light": 0,
    "streetlight_off": 1,
    "lamp_off": 1,
    "not_working": 1,
    "not working": 1,
    "not-working": 1,
    "non_working": 1,
    "off": 1,
    "off_streetlight": 1,
    "unlit": 1,
    "streetlight_damaged": 2,
    "damaged": 2,
    "lamp_damaged": 2,
    "damaged_lamp": 2,
    "damaged_light": 2,
    "damaged_lights": 2,
    "broken": 2,
    "broken_pole": 2,
    "pole_damaged": 2,
    "damaged_pole": 2,
    "broken_light": 2,
    "broken_lamp": 2,
    "defective_lamp": 2,
    "tilted_pole": 2,
    "fallen_pole": 2,
    "rusted_pole": 2,
    "streetlight_occluded": 3,
    "lamp_occluded": 3,
    "occluded": 3,
    "occluded_lamp": 3,
    "obstructed": 3,
    "obstructed_lamp": 3,
}

# D1 (`ngocleltt/lamp-state-detection`) 在无 data.yaml/classes.txt 覆盖时的保底映射
DEFAULT_D1_ID_MAP: Final[dict[int, int]] = {0: 0, 1: 1, 2: 3}


def _parse_yaml_or_text_names(root_dir: Path) -> dict[int, str]:
    """尝试从数据集根目录读取 `data.yaml` 或 `classes.txt` 的原始类别名映射。"""
    yaml_path = root_dir / "data.yaml"
    if yaml_path.is_file():
        try:
            yaml: Any = __import__("yaml")
            loaded = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict) and "names" in loaded:
                names_obj = loaded["names"]
                if isinstance(names_obj, list):
                    return {i: str(v).strip() for i, v in enumerate(names_obj)}
                if isinstance(names_obj, dict):
                    return {int(k): str(v).strip() for k, v in names_obj.items()}
        except Exception:
            pass

    classes_txt = root_dir / "classes.txt"
    if classes_txt.is_file():
        lines = [
            line.strip()
            for line in classes_txt.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        if lines:
            return dict(enumerate(lines))
    return {}


def _resolve_target_class_value(val: int | str | None) -> int | None:
    """将用户配置的映射目标解析为 `0..3` 或 `None`（显式 `DROP`）."""
    if val is None:
        return None
    if isinstance(val, int):
        if val not in TARGET_NAMES:
            raise ValueError(f"非法目标类别 ID {val}，允许: {sorted(TARGET_NAMES)}")
        return val
    norm = val.strip()
    if norm.upper() == "DROP" or norm == "":
        return None
    if norm in TARGET_NAME_TO_ID:
        return TARGET_NAME_TO_ID[norm]
    norm_low = _norm_label(norm)
    if norm_low in SOURCE_CLASS_ALIASES:
        return SOURCE_CLASS_ALIASES[norm_low]
    raise ValueError(
        f"无法解析目标类别 {val!r}，允许: {list(TARGET_NAME_TO_ID)} 或 'DROP'"
    )


def _resolve_name_to_target(
    raw_name: str,
    spec: DatasetSourceSpec,
) -> int | None:
    """根据显式 `class_name_map` → `SOURCE_CLASS_ALIASES` 决定目标 ID 或
    `None` (`DROP`).
    """
    norm = _norm_label(raw_name)
    if spec.class_name_map is not None:
        for k, v in spec.class_name_map.items():
            if _norm_label(k) == norm or k.strip() == raw_name.strip():
                return _resolve_target_class_value(v)
        if spec.drop_unmapped:
            return None
        raise ValueError(f"数据源 {spec.name} 未映射类别 {raw_name!r}")

    if norm in SOURCE_CLASS_ALIASES:
        return SOURCE_CLASS_ALIASES[norm]
    if raw_name.strip().lower() in SOURCE_CLASS_ALIASES:
        return SOURCE_CLASS_ALIASES[raw_name.strip().lower()]
    if spec.drop_unmapped:
        return None
    raise ValueError(
        f"数据源 {spec.name} 发现未知类别 {raw_name!r} 且 drop_unmapped=False"
    )


def _build_id_map(
    spec: DatasetSourceSpec, source_names: dict[int, str]
) -> dict[int, tuple[int | None, str]]:
    """构建源类别 ID → `(目标类别 ID 或 None(DROP), 原始类名)` 映射表."""
    out: dict[int, tuple[int | None, str]] = {}
    if spec.explicit_id_map is not None:
        for src_id, dst_id in spec.explicit_id_map.items():
            raw_name = source_names.get(src_id, f"class_{src_id}")
            if dst_id is not None and dst_id not in TARGET_NAMES:
                raise ValueError(
                    f"数据源 {spec.name} explicit_id_map 目标非法: {dst_id}"
                )
            out[src_id] = (dst_id, raw_name)
        for src_id, raw_name in source_names.items():
            if src_id not in out:
                out[src_id] = (None, raw_name)
        return out

    if source_names:
        for src_id, raw_name in source_names.items():
            out[src_id] = (_resolve_name_to_target(raw_name, spec), raw_name)
        return out

    return out


def _load_metadata_video_map(root_dir: Path) -> dict[str, str]:
    """读取 D1 `metadata.csv`，按 `relative_path`、`file_name` 与 stem 建立到
    `video_id` 的映射。
    """
    csv_path = root_dir / "metadata.csv"
    if not csv_path.is_file():
        return {}

    video_map: dict[str, str] = {}
    # D1 metadata.csv 首列带 UTF-8 BOM（\ufeffrelative_path），必须用 utf-8-sig 剥除
    with csv_path.open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            vid = (row.get("video_id") or "").strip()
            if not vid:
                continue
            rel = (row.get("relative_path") or "").strip().replace("\\", "/")
            fname = (row.get("file_name") or "").strip()
            if rel:
                video_map[rel] = vid
                video_map[f"images/{rel}"] = vid
                video_map[Path(rel).name] = vid
            if fname:
                video_map[fname] = vid
    return video_map


def _parse_roboflow_stem_and_split(
    file_path: Path, root: Path
) -> tuple[str | None, str]:
    """识别 Roboflow `.rf.<32hex>` 原图 stem 与原始目录划分
    （`train`/`valid`/`test`）。
    """
    rel_parts = [p.lower() for p in file_path.relative_to(root).parts[:-1]]
    split_hint = ""
    for part in rel_parts:
        if part in {"train", "valid", "val", "test"}:
            split_hint = "val" if part == "valid" else part
            break

    m = _RF_STEM_RE.match(file_path.stem)
    rf_stem = m.group(1) if m else None
    return rf_stem, split_hint


def _find_yolo_label_file(
    root_dir: Path,
    image_path: Path,
    *,
    same_stem_images: int | None = None,
) -> Path | None:
    """按常见 YOLO 目录结构定位标签 `.txt` 文件
    （覆盖 `images/` 与 `<split>/images/`）。
    """
    rel = image_path.relative_to(root_dir)
    parts = list(rel.parts)
    candidates: list[Path] = []
    # 从右往左替换最近的 `images` 段
    # （适配 `train/images/foo.jpg` -> `train/labels/foo.txt`）
    for idx in range(len(parts) - 1, -1, -1):
        if parts[idx] == "images":
            lbl_parts = [*parts[:idx], "labels", *parts[idx + 1 :]]
            candidates.append(root_dir.joinpath(*lbl_parts).with_suffix(".txt"))
    candidates.append((root_dir / "labels" / rel).with_suffix(".txt"))
    candidates.append(image_path.with_suffix(".txt"))

    existing = list(dict.fromkeys(cand for cand in candidates if cand.is_file()))
    flat_label = (root_dir / "labels" / image_path.name).with_suffix(".txt")
    if flat_label.is_file() and flat_label not in existing:
        if same_stem_images is None:
            same_stem_images = sum(
                1
                for path in root_dir.rglob("*")
                if path.is_file()
                and path.stem == image_path.stem
                and path.suffix.lower() in config.ALLOWED_EXTENSIONS
                and not any(
                    part.startswith(".") for part in path.relative_to(root_dir).parts
                )
            )
        if same_stem_images == 1:
            existing.append(flat_label)
        elif not existing:
            raise ValueError(f"YOLO 扁平标签无法唯一对应图片: {flat_label}")
    if not existing:
        return None

    def rows(path: Path) -> list[tuple[str, ...]]:
        result = []
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            parts = line.split()
            if not parts or parts[0].startswith("#"):
                continue
            normalized = []
            for part in parts:
                try:
                    normalized.append(float(part).hex())
                except ValueError:
                    normalized.append(part)
            result.append(tuple(normalized))
        return sorted(result)

    first = existing[0]
    if any(rows(cand) != rows(first) for cand in existing[1:]):
        raise ValueError(f"图片对应多个冲突的 YOLO 标签: {image_path}: {existing}")
    return first


def _find_voc_xml_file(root_dir: Path, image_path: Path) -> Path | None:
    """定位对应 Pascal VOC `.xml` 文件."""
    rel = image_path.relative_to(root_dir)
    parts = list(rel.parts)
    candidates: list[Path] = []
    for folder_name in ("Annotations", "annotations", "labels"):
        for idx in range(len(parts) - 1, -1, -1):
            if parts[idx].lower() in {"images", "jpegimages"}:
                xml_parts = [*parts[:idx], folder_name, *parts[idx + 1 :]]
                candidates.append(root_dir.joinpath(*xml_parts).with_suffix(".xml"))
        candidates.append((root_dir / folder_name / rel).with_suffix(".xml"))
        candidates.append(
            (root_dir / folder_name / image_path.name).with_suffix(".xml")
        )
    candidates.append(image_path.with_suffix(".xml"))

    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def _out_names(cfg: DatasetPrepConfig) -> dict[int, str]:
    """`merged_v7` 输出类表：`occluded` 弃用（`cid==3`）时从 `TARGET_NAMES` 剔除."""
    if cfg.clean_drop_occluded:
        return {k: v for k, v in TARGET_NAMES.items() if k != 3}
    return TARGET_NAMES
