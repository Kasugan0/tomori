"""`dataset_prep` 编排（`prepare_dataset`）、manifest 落盘与 CLI 入口."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
from collections import Counter, defaultdict
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from tomori.vision import config
from tomori.vision.dataset_prep.cleaning import _clean_samples
from tomori.vision.dataset_prep.coco import (
    _CocoIndex,
    _discover_coco_index,
    _lookup_coco_entry,
)
from tomori.vision.dataset_prep.dedupe import (
    _cluster_and_dedupe_phash,
    _dedupe_exact_and_rf,
)
from tomori.vision.dataset_prep.images import (
    _inspect_image,
    _is_lfs_pointer,
    _sha256_file,
    compute_phash64,
)
from tomori.vision.dataset_prep.labels import (
    _parse_coco_entry,
    _parse_voc_xml,
    _parse_yolo_labels,
)
from tomori.vision.dataset_prep.models import (
    DatasetPrepConfig,
    DatasetSourceSpec,
    PrepResult,
    SourceStats,
    _ImageSample,
)
from tomori.vision.dataset_prep.sources import (
    VIDEO_EXTENSIONS,
    _build_id_map,
    _find_voc_xml_file,
    _find_yolo_label_file,
    _load_metadata_video_map,
    _out_names,
    _parse_roboflow_stem_and_split,
    _parse_yaml_or_text_names,
)
from tomori.vision.dataset_prep.splits import _assign_group_splits


def _materialize_file(src: Path, dst: Path, link_mode: str) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists() or dst.is_symlink():
        dst.unlink()
    if link_mode == "symlink":
        os.symlink(src.resolve(), dst)
    elif link_mode == "hardlink":
        try:
            os.link(src, dst)
        except OSError:
            shutil.copy2(src, dst)
    else:
        shutil.copy2(src, dst)


def _write_data_yaml(output_dir: Path, *, names: dict[int, str]) -> Path:
    yaml_path = output_dir / "data.yaml"
    lines = [
        "train: images/train",
        "val: images/val",
        "test: images/test",
        f"nc: {len(names)}",
        "names:",
    ]
    for cid, cname in names.items():
        lines.append(f"  {cid}: {cname}")
    yaml_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return yaml_path


def _discard_stage(
    version_dir: Path,
    root_fd: int,
    root_identity: os.stat_result,
    identity: os.stat_result,
) -> None:
    if not shutil.rmtree.avoids_symlink_attacks:
        raise RuntimeError("当前平台不支持抗符号链接的目录清理")
    current_root = version_dir.parent.lstat()
    current_version = os.stat(version_dir.name, dir_fd=root_fd, follow_symlinks=False)
    if not os.path.samestat(current_root, root_identity) or not os.path.samestat(
        current_version, identity
    ):
        raise RuntimeError("暂存目录或父目录身份已变化，拒绝清理")
    # dir_fd 固定父目录；不合作写者在校验后替换普通目录的竞态仍需由目录权限隔离。
    shutil.rmtree(version_dir.name, dir_fd=root_fd)


def prepare_dataset(cfg: DatasetPrepConfig) -> PrepResult:
    """生成独立版本，返回已发布版本的路径。"""
    output_root = cfg.output_dir.resolve()
    names: set[str] = set()
    for spec in cfg.sources:
        if (
            not spec.name
            or "\x00" in spec.name
            or spec.name in {".", ".."}
            or "/" in spec.name
            or "\\" in spec.name
            or Path(spec.name).name != spec.name
        ):
            raise ValueError(f"非法来源名: {spec.name!r}")
        if spec.name in names:
            raise ValueError(f"来源名重复: {spec.name!r}")
        names.add(spec.name)
        source_root = spec.root_dir.resolve()
        if source_root.is_relative_to(output_root) or output_root.is_relative_to(
            source_root
        ):
            raise ValueError(f"输入与输出目录重叠: {source_root}, {output_root}")
        for path in spec.root_dir.rglob("*"):
            if path.is_symlink() and path.resolve().is_relative_to(output_root):
                raise ValueError(f"来源路径指向输出目录: {path}")
    output_root.mkdir(parents=True, exist_ok=True)
    root_fd = os.open(output_root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        root_identity = os.fstat(root_fd)
        version_dir = Path(tempfile.mkdtemp(prefix=".dataset-", dir=output_root))
        identity = version_dir.lstat()
        stage = version_dir / "stage"
        published = version_dir / "dataset"
        try:
            result = _prepare_dataset_staged(replace(cfg, output_dir=stage), published)
            for split, expected in result.split_image_counts.items():
                images = list((stage / "images" / split).iterdir())
                labels = list((stage / "labels" / split).iterdir())
                if len(images) != expected or {p.stem for p in images} != {
                    p.stem for p in labels
                }:
                    raise RuntimeError(f"暂存数据集不完整: {split}")
                if any(not p.is_file() for p in (*images, *labels)):
                    raise RuntimeError(f"暂存数据集包含不可读文件: {split}")
            if (
                not result.data_yaml_path.is_file()
                or not result.manifest_path.is_file()
            ):
                raise RuntimeError("暂存数据集缺少元数据")
        except BaseException as error:
            try:
                _discard_stage(version_dir, root_fd, root_identity, identity)
            except BaseException as cleanup_error:
                error.add_note(
                    f"暂存清理失败，保留路径 {version_dir}: {cleanup_error!r}"
                )
            raise
    finally:
        os.close(root_fd)
    try:
        stage.rename(published)
    except BaseException as error:
        error.add_note(f"发布结果未确认，保留版本路径: {version_dir}")
        raise
    return replace(
        result,
        output_dir=published,
        data_yaml_path=published / "data.yaml",
        manifest_path=published / "prep_manifest.json",
    )


_SPLITS = ("train", "val", "test")


@dataclass
class _SplitLineage:
    videos: set[tuple[str, str]] = field(default_factory=set)
    rf_stems: set[tuple[str, str]] = field(default_factory=set)
    phash_clusters: set[int] = field(default_factory=set)
    content_hashes: set[str] = field(default_factory=set)


@dataclass
class _SplitCounts:
    images: int = 0
    boxes: int = 0
    source_images: Counter[str] = field(default_factory=Counter)
    class_images: Counter[str] = field(default_factory=Counter)
    class_boxes: Counter[str] = field(default_factory=Counter)


@dataclass
class _SplitAudit:
    assignment: dict[str, Any]
    lineage: dict[str, _SplitLineage]
    leakage_checks: dict[str, int]


def _prepare_dataset_staged(cfg: DatasetPrepConfig, published_dir: Path) -> PrepResult:
    """执行多源数据准备并写入独占暂存目录。"""
    samples, source_stats = _collect_samples(cfg)
    kept_samples, etl_stages, clean_stats = _deduplicate_and_clean(
        samples, cfg, source_stats
    )
    out_names = _out_names(cfg)
    for sample in kept_samples:
        stats = source_stats[sample.source_name]
        stats.kept_images += 1
        if sample.is_preaugmented:
            stats.preaugmented_images += 1

    split_audit = _split_and_validate(kept_samples, cfg)
    split_counts = _materialize_splits(kept_samples, cfg, out_names)
    data_yaml_path, manifest_path = _write_metadata(
        cfg,
        published_dir,
        names=out_names,
        source_stats=source_stats,
        etl_stages=etl_stages,
        clean_stats=clean_stats,
        split_counts=split_counts,
        split_audit=split_audit,
    )
    return PrepResult(
        output_dir=cfg.output_dir,
        data_yaml_path=data_yaml_path,
        manifest_path=manifest_path,
        total_kept_images=len(kept_samples),
        total_skipped_videos=sum(
            stats.skipped_videos for stats in source_stats.values()
        ),
        total_deduped_phash=sum(stats.deduped_phash for stats in source_stats.values()),
        split_image_counts={split: split_counts[split].images for split in _SPLITS},
        leakage_checks=split_audit.leakage_checks,
    )


def _collect_samples(
    cfg: DatasetPrepConfig,
) -> tuple[list[_ImageSample], dict[str, SourceStats]]:
    output_root = cfg.output_dir.resolve()
    names: set[str] = set()
    for spec in cfg.sources:
        source_root = spec.root_dir.resolve()
        if source_root.is_relative_to(output_root) or output_root.is_relative_to(
            source_root
        ):
            raise ValueError(f"输入与输出目录重叠: {source_root}, {output_root}")
        if (
            not spec.name
            or "\x00" in spec.name
            or spec.name in {".", ".."}
            or "/" in spec.name
            or "\\" in spec.name
            or Path(spec.name).name != spec.name
        ):
            raise ValueError(f"非法来源名: {spec.name!r}")
        if spec.name in names:
            raise ValueError(f"来源名重复: {spec.name!r}")
        names.add(spec.name)
        for path in spec.root_dir.rglob("*"):
            if path.is_symlink() and path.resolve().is_relative_to(output_root):
                raise ValueError(f"来源路径指向输出目录: {path}")

    samples: list[_ImageSample] = []
    source_stats: dict[str, SourceStats] = {}
    for spec in cfg.sources:
        root = spec.root_dir
        if not root.is_dir():
            raise FileNotFoundError(f"数据集目录不存在: {root}")
        stats = SourceStats(
            name=spec.name,
            root_dir=str(root.resolve()),
            rf_cluster_mode=spec.rf_cluster_mode,
        )
        source_stats[spec.name] = stats
        _scan_source(spec, min_box_px=cfg.min_box_px, stats=stats, samples=samples)

    for sample in samples:
        for input_path in (sample.image_path, sample.label_path):
            if input_path is not None and input_path.resolve().is_relative_to(
                output_root
            ):
                raise ValueError(f"来源路径指向输出目录: {input_path}")
    return samples, source_stats


def _scan_source(
    spec: DatasetSourceSpec,
    *,
    min_box_px: float,
    stats: SourceStats,
    samples: list[_ImageSample],
) -> None:
    root = spec.root_dir
    source_names = _parse_yaml_or_text_names(root)
    id_map = _build_id_map(spec, source_names)
    video_map = _load_metadata_video_map(root)
    coco_idx = (
        _discover_coco_index(root) if spec.format_hint in {"auto", "coco"} else None
    )
    seen_videos: set[str] = set()
    seen_rf_stems: set[str] = set()
    detected_formats: set[str] = set()

    image_stem_counts: Counter[str] = Counter()
    images = list(_iter_source_images(spec, stats, image_stem_counts=image_stem_counts))
    for file_path, rf_stem, split_hint in images:
        stats.raw_images_found += 1
        if file_path.stat().st_size <= 0 or _is_lfs_pointer(file_path):
            stats.skipped_corrupt_or_empty += 1
            continue

        try:
            image_shape = _inspect_image(file_path)
            _, _, ori, upright_w, upright_h = image_shape
        except Exception:
            stats.skipped_corrupt_or_empty += 1
            continue

        if ori != 1:
            stats.exif_non_identity_images += 1

        boxes, label_path, detected_format, had_raw_rows = _read_annotations(
            file_path,
            spec,
            image_shape=image_shape,
            id_map=id_map,
            coco_idx=coco_idx,
            image_stem_counts=image_stem_counts,
            min_box_px=min_box_px,
            stats=stats,
        )
        if detected_format is not None:
            detected_formats.add(detected_format)

        if detected_format is None and not spec.include_unlabeled:
            stats.skipped_missing_labels += 1
            continue

        if had_raw_rows and not boxes and not spec.keep_emptied_by_drop:
            stats.skipped_emptied_by_drop += 1
            continue

        try:
            phash64 = compute_phash64(file_path)
        except Exception:
            stats.skipped_corrupt_or_empty += 1
            continue

        rel_str = str(file_path.relative_to(root)).replace("\\", "/")
        sub_rel = rel_str[len("images/") :] if rel_str.startswith("images/") else None
        vid = (
            video_map.get(rel_str)
            or (video_map.get(sub_rel) if sub_rel is not None else None)
            or video_map.get(file_path.name)
        )
        if rf_stem is not None:
            seen_rf_stems.add(rf_stem)

        is_preaug = bool(spec.has_preaugmentation and split_hint == "train")
        if vid is not None:
            seen_videos.add(vid)
            group_key = f"{spec.name}::video::{vid}"
        elif rf_stem is not None:
            group_key = f"{spec.name}::rf::{rf_stem}"
        else:
            group_key = f"{spec.name}::file::{rel_str}"

        samples.append(
            _ImageSample(
                sample_id=f"{spec.name}_{len(samples) + 1:06d}_{file_path.stem}",
                source_name=spec.name,
                image_path=file_path,
                label_path=label_path,
                video_id=vid,
                rf_orig_stem=rf_stem,
                source_split_hint=split_hint,
                is_preaugmented=is_preaug,
                val_test_eligible=not is_preaug,
                group_key=group_key,
                upright_width=upright_w,
                upright_height=upright_h,
                exif_orientation=ori,
                boxes=boxes,
                phash64=phash64,
                content_sha256=_sha256_file(file_path),
            )
        )

    stats.detected_format = (
        "+".join(sorted(detected_formats)) if detected_formats else spec.format_hint
    )
    stats.unique_video_ids = len(seen_videos)
    stats.unique_rf_stems = len(seen_rf_stems)


def _iter_source_images(
    spec: DatasetSourceSpec,
    stats: SourceStats,
    *,
    image_stem_counts: Counter[str] | None = None,
) -> Iterator[tuple[Path, str | None, str]]:
    root = spec.root_dir
    for file_path in sorted(root.rglob("*")):
        if not file_path.is_file():
            continue
        rel_parts = file_path.relative_to(root).parts
        if any(part.startswith(".") for part in rel_parts):
            continue

        ext = file_path.suffix.lower()
        if ext in VIDEO_EXTENSIONS:
            stats.skipped_videos += 1
            if len(stats.skipped_video_samples) < 20:
                stats.skipped_video_samples.append(str(file_path.relative_to(root)))
            continue

        if ext not in config.ALLOWED_EXTENSIONS:
            if ext not in {".txt", ".csv", ".yaml", ".yml", ".json", ".xml", ".md"}:
                stats.skipped_non_images += 1
            continue

        if image_stem_counts is not None:
            image_stem_counts[file_path.stem] += 1
        rf_stem, split_hint = _parse_roboflow_stem_and_split(file_path, root)
        if spec.include_splits is not None and split_hint not in spec.include_splits:
            continue
        if spec.rf_cluster_mode == "phash":
            rf_stem = None
        yield file_path, rf_stem, split_hint


def _read_annotations(
    file_path: Path,
    spec: DatasetSourceSpec,
    *,
    image_shape: tuple[int, int, int, int, int],
    id_map: dict[int, tuple[int | None, str]],
    coco_idx: _CocoIndex | None,
    image_stem_counts: Counter[str] | None = None,
    min_box_px: float,
    stats: SourceStats,
) -> tuple[list[tuple[int, float, float, float, float]], Path | None, str | None, bool]:
    """按 YOLO、COCO、VOC 的优先顺序读取匹配的标注。"""
    root = spec.root_dir
    raw_w, raw_h, ori, upright_w, upright_h = image_shape
    yolo_lbl = (
        _find_yolo_label_file(
            root,
            file_path,
            same_stem_images=(
                image_stem_counts.get(file_path.stem, 1)
                if image_stem_counts is not None
                else None
            ),
        )
        if spec.format_hint in {"auto", "yolo"}
        else None
    )
    coco_entry = (
        _lookup_coco_entry(coco_idx, root, file_path)
        if coco_idx is not None and spec.format_hint in {"auto", "coco"}
        else None
    )
    voc_xml = (
        _find_voc_xml_file(root, file_path)
        if spec.format_hint in {"auto", "voc"}
        else None
    )

    if yolo_lbl is not None:
        if ori in {5, 6, 7, 8}:
            stats.yolo_exif_rotated_images += 1
        boxes, had_raw_rows = _parse_yolo_labels(
            yolo_lbl,
            id_map,
            upright_w=upright_w,
            upright_h=upright_h,
            min_box_px=min_box_px,
            stats=stats,
        )
        return boxes, yolo_lbl, "yolo", had_raw_rows
    if coco_entry is not None:
        boxes, had_raw_rows = _parse_coco_entry(
            coco_entry,
            spec,
            raw_w=raw_w,
            raw_h=raw_h,
            ori=ori,
            upright_w=upright_w,
            upright_h=upright_h,
            min_box_px=min_box_px,
            stats=stats,
        )
        return boxes, None, "coco", had_raw_rows
    if voc_xml is not None:
        boxes, had_raw_rows = _parse_voc_xml(
            voc_xml,
            spec,
            raw_w=raw_w,
            raw_h=raw_h,
            ori=ori,
            upright_w=upright_w,
            upright_h=upright_h,
            min_box_px=min_box_px,
            stats=stats,
        )
        return boxes, voc_xml, "voc", had_raw_rows
    return [], None, None, False


def _deduplicate_and_clean(
    samples: list[_ImageSample],
    cfg: DatasetPrepConfig,
    stats_by_source: dict[str, SourceStats],
) -> tuple[list[_ImageSample], dict[str, int], dict[str, Any]]:
    after_exact = _dedupe_exact_and_rf(
        samples,
        dedupe_rf_siblings=cfg.dedupe_rf_siblings,
        stats_by_source=stats_by_source,
    )

    kept_samples = _cluster_and_dedupe_phash(
        after_exact,
        phash_threshold=cfg.phash_threshold,
        dedupe=cfg.dedupe_phash,
        stats_by_source=stats_by_source,
    )
    pre_clean_count = len(kept_samples)
    kept_samples, clean_stats = _clean_samples(kept_samples, cfg=cfg)
    etl_stages = {
        "accepted_before_deduplication": len(samples),
        "after_exact_and_rf_deduplication": len(after_exact),
        "before_cleaning": pre_clean_count,
        "after_cleaning": len(kept_samples),
    }
    return kept_samples, etl_stages, clean_stats


def _split_and_validate(
    kept_samples: list[_ImageSample], cfg: DatasetPrepConfig
) -> _SplitAudit:
    split_info = _assign_group_splits(
        kept_samples,
        train_ratio=cfg.train_ratio,
        val_ratio=cfg.val_ratio,
        test_ratio=cfg.test_ratio,
        seed=cfg.seed,
        allow_small_groups=cfg.allow_small_groups,
        forbid_preaug_in_val_test=cfg.forbid_preaug_in_val_test,
        search_budget_seconds=cfg.search_budget_seconds,
    )
    lineage, leakage_checks = _validate_splits(
        kept_samples, forbid_preaug_in_val_test=cfg.forbid_preaug_in_val_test
    )
    return _SplitAudit(
        assignment=split_info, lineage=lineage, leakage_checks=leakage_checks
    )


def _validate_splits(
    samples: list[_ImageSample], *, forbid_preaug_in_val_test: bool
) -> tuple[dict[str, _SplitLineage], dict[str, int]]:
    lineage: dict[str, _SplitLineage] = defaultdict(_SplitLineage)
    val_test_preaug = 0
    for sample in samples:
        split = lineage[sample.split]
        split.videos.update(sample.lineage_video_keys)
        split.rf_stems.update(sample.lineage_rf_keys)
        split.phash_clusters.add(sample.phash_cluster)
        split.content_hashes.add(sample.content_sha256)
        if (
            forbid_preaug_in_val_test
            and sample.split in {"val", "test"}
            and sample.is_preaugmented
        ):
            val_test_preaug += 1

    split_pairs = (("train", "val"), ("train", "test"), ("val", "test"))
    leakage_checks = {
        **{
            f"video_id_{a}_{b}_overlap": len(lineage[a].videos & lineage[b].videos)
            for a, b in split_pairs
        },
        **{
            f"rf_stem_{a}_{b}_overlap": len(lineage[a].rf_stems & lineage[b].rf_stems)
            for a, b in split_pairs
        },
        **{
            f"phash_cluster_{a}_{b}_overlap": len(
                lineage[a].phash_clusters & lineage[b].phash_clusters
            )
            for a, b in split_pairs
        },
        **{
            f"content_sha256_{a}_{b}_overlap": len(
                lineage[a].content_hashes & lineage[b].content_hashes
            )
            for a, b in split_pairs
        },
        "val_test_preaugmented_count": val_test_preaug,
    }
    if any(v != 0 for v in leakage_checks.values()):
        raise RuntimeError(f"检测到跨 split 数据泄漏或预增广污染: {leakage_checks}")
    return lineage, leakage_checks


def _materialize_splits(
    samples: list[_ImageSample], cfg: DatasetPrepConfig, names: dict[int, str]
) -> dict[str, _SplitCounts]:
    out_dir = cfg.output_dir
    for split_name in _SPLITS:
        for sub in ("images", "labels"):
            (out_dir / sub / split_name).mkdir(parents=True)

    counts: dict[str, _SplitCounts] = defaultdict(_SplitCounts)
    for s in samples:
        split = counts[s.split]
        split.images += 1
        split.source_images[s.source_name] += 1
        img_dst = (
            out_dir / "images" / s.split / f"{s.sample_id}{s.image_path.suffix.lower()}"
        )
        lbl_dst = out_dir / "labels" / s.split / f"{s.sample_id}.txt"
        _materialize_file(s.image_path, img_dst, cfg.link_mode)

        label_lines = [
            f"{cls_id} {xc:.6f} {yc:.6f} {bw:.6f} {bh:.6f}"
            for cls_id, xc, yc, bw, bh in s.boxes
        ]
        lbl_dst.write_text(
            "\n".join(label_lines) + ("\n" if label_lines else ""), encoding="utf-8"
        )

        split.boxes += len(s.boxes)
        present_classes = {cls_id for cls_id, *_ in s.boxes}
        for cls_id in present_classes:
            split.class_images[names[cls_id]] += 1
        for cls_id, *_ in s.boxes:
            split.class_boxes[names[cls_id]] += 1
    return counts


def _class_proportion_deviation(
    counts: dict[str, _SplitCounts], names: dict[int, str], cfg: DatasetPrepConfig
) -> dict[str, dict[str, dict[str, int | float]]]:
    class_totals = {
        cname: sum(counts[sp].class_boxes[cname] for sp in _SPLITS)
        for cname in names.values()
    }
    class_proportion_deviation: dict[str, dict[str, dict[str, int | float]]] = {}
    for cname, tot in class_totals.items():
        if tot <= 0:
            continue
        entry: dict[str, dict[str, int | float]] = {}
        for sp, tgt in (
            ("train", cfg.train_ratio),
            ("val", cfg.val_ratio),
            ("test", cfg.test_ratio),
        ):
            cnt = counts[sp].class_boxes[cname]
            share = cnt / tot
            entry[sp] = {
                "boxes": cnt,
                "share": round(share, 4),
                "target_share": tgt,
                "deviation_pp": round(abs(share - tgt) * 100.0, 3),
            }
        class_proportion_deviation[cname] = entry
    return class_proportion_deviation


def _write_metadata(
    cfg: DatasetPrepConfig,
    published_dir: Path,
    *,
    names: dict[int, str],
    source_stats: dict[str, SourceStats],
    etl_stages: dict[str, int],
    clean_stats: dict[str, Any],
    split_counts: dict[str, _SplitCounts],
    split_audit: _SplitAudit,
) -> tuple[Path, Path]:
    class_proportion_deviation = _class_proportion_deviation(split_counts, names, cfg)
    data_yaml_path = _write_data_yaml(cfg.output_dir, names=names)
    manifest_payload: dict[str, Any] = {
        "generated_at": datetime.now(tz=UTC).isoformat(),
        "output_dir": str(published_dir.resolve()),
        "target_names": names,
        "config": {
            "train_ratio": cfg.train_ratio,
            "val_ratio": cfg.val_ratio,
            "test_ratio": cfg.test_ratio,
            "phash_threshold": cfg.phash_threshold,
            "dedupe_phash": cfg.dedupe_phash,
            "dedupe_rf_siblings": cfg.dedupe_rf_siblings,
            "min_box_px": cfg.min_box_px,
            "forbid_preaug_in_val_test": cfg.forbid_preaug_in_val_test,
            "seed": cfg.seed,
            "link_mode": cfg.link_mode,
            "clean_day_mean_v_max": cfg.clean_day_mean_v_max,
            "clean_occluded_model": (
                str(cfg.clean_occluded_model) if cfg.clean_occluded_model else None
            ),
            "clean_drop_occluded": cfg.clean_drop_occluded,
            "clean_damaged_lamp_model": (
                str(cfg.clean_damaged_lamp_model)
                if cfg.clean_damaged_lamp_model
                else None
            ),
            "allow_small_groups": cfg.allow_small_groups,
            "search_budget_seconds": cfg.search_budget_seconds,
        },
        "etl_funnel_totals": _etl_funnel_totals(
            source_stats, etl_stages["after_cleaning"]
        ),
        "etl_stages": {
            **etl_stages,
            "kept_boxes_total_stage": (
                "annotation_parsing_before_deduplication_and_cleaning"
            ),
        },
        "sources": [_source_manifest_entry(stats) for stats in source_stats.values()],
        "splits": {
            sp: {
                "images": split_counts[sp].images,
                "boxes": split_counts[sp].boxes,
                "unique_video_ids": len(split_audit.lineage[sp].videos),
                "unique_rf_stems": len(split_audit.lineage[sp].rf_stems),
                "unique_phash_clusters": len(split_audit.lineage[sp].phash_clusters),
                "source_image_counts": dict(
                    sorted(split_counts[sp].source_images.items())
                ),
                "class_image_counts": {
                    cname: split_counts[sp].class_images[cname]
                    for cname in names.values()
                },
                "class_box_counts": {
                    cname: split_counts[sp].class_boxes[cname]
                    for cname in names.values()
                },
            }
            for sp in _SPLITS
        },
        "class_proportion_deviation": class_proportion_deviation,
        "split_assignment": split_audit.assignment["split_assignment"],
        "split_objective": split_audit.assignment["objective"],
        "leakage_checks": split_audit.leakage_checks,
        "clean_stats": clean_stats,
    }
    manifest_path = cfg.output_dir / "prep_manifest.json"
    manifest_path.write_text(
        json.dumps(manifest_payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return data_yaml_path, manifest_path


def _etl_funnel_totals(
    stats_by_source: dict[str, SourceStats], kept_images: int
) -> dict[str, int]:
    return {
        "raw_images_found": sum(st.raw_images_found for st in stats_by_source.values()),
        "skipped_videos": sum(st.skipped_videos for st in stats_by_source.values()),
        "skipped_corrupt_or_empty": sum(
            st.skipped_corrupt_or_empty for st in stats_by_source.values()
        ),
        "skipped_missing_labels": sum(
            st.skipped_missing_labels for st in stats_by_source.values()
        ),
        "skipped_emptied_by_drop": sum(
            st.skipped_emptied_by_drop for st in stats_by_source.values()
        ),
        "exif_non_identity_images": sum(
            st.exif_non_identity_images for st in stats_by_source.values()
        ),
        "raw_annotations_total": sum(
            st.raw_annotations_total for st in stats_by_source.values()
        ),
        "clipped_boxes": sum(st.clipped_boxes for st in stats_by_source.values()),
        "dropped_unmapped_boxes": sum(
            st.dropped_unmapped_boxes for st in stats_by_source.values()
        ),
        "dropped_degenerate_boxes": sum(
            st.dropped_degenerate_boxes for st in stats_by_source.values()
        ),
        "dropped_invalid_boxes": sum(
            st.dropped_invalid_boxes for st in stats_by_source.values()
        ),
        "kept_boxes_total": sum(st.kept_boxes_total for st in stats_by_source.values()),
        "deduped_sha256": sum(st.deduped_sha256 for st in stats_by_source.values()),
        "deduped_rf_siblings": sum(
            st.deduped_rf_siblings for st in stats_by_source.values()
        ),
        "deduped_phash": sum(st.deduped_phash for st in stats_by_source.values()),
        "kept_images": kept_images,
    }


def _source_manifest_entry(stats: SourceStats) -> dict[str, Any]:
    return {
        "name": stats.name,
        "root_dir": stats.root_dir,
        "detected_format": stats.detected_format,
        "raw_images_found": stats.raw_images_found,
        "skipped_videos": stats.skipped_videos,
        "skipped_video_samples": stats.skipped_video_samples,
        "skipped_non_images": stats.skipped_non_images,
        "skipped_missing_labels": stats.skipped_missing_labels,
        "skipped_corrupt_or_empty": stats.skipped_corrupt_or_empty,
        "skipped_emptied_by_drop": stats.skipped_emptied_by_drop,
        "exif_non_identity_images": stats.exif_non_identity_images,
        "yolo_exif_rotated_images": stats.yolo_exif_rotated_images,
        "raw_annotations_total": stats.raw_annotations_total,
        "clipped_boxes": stats.clipped_boxes,
        "dropped_unmapped_boxes": stats.dropped_unmapped_boxes,
        "dropped_degenerate_boxes": stats.dropped_degenerate_boxes,
        "dropped_invalid_boxes": stats.dropped_invalid_boxes,
        "kept_boxes_total": stats.kept_boxes_total,
        "format_box_counts": stats.format_box_counts,
        "mapped_classes_counts": stats.mapped_classes_counts,
        "dropped_classes_counts": stats.dropped_classes_counts,
        "deduped_sha256": stats.deduped_sha256,
        "deduped_rf_siblings": stats.deduped_rf_siblings,
        "deduped_phash": stats.deduped_phash,
        "preaugmented_images": stats.preaugmented_images,
        "kept_images": stats.kept_images,
        "unique_video_ids": stats.unique_video_ids,
        "unique_rf_stems": stats.unique_rf_stems,
        "rf_cluster_mode": stats.rf_cluster_mode,
    }


def _parse_source_arg(raw: str) -> DatasetSourceSpec:
    """解析 `--source name=/path[|opts]` 或传统 `name=/path[:0=0,1=1,2=3]` 参数.

    扩展格式支持以 `;` 分隔的键值对：
    `name=/path|preaug=1,format=coco,map=Damaged:2;NormalPole:DROP`
    同时保持旧语法 `name=/path[:0=0,1=1,2=3]` 完全兼容。
    """
    if "=" not in raw:
        raise ValueError(f"--source 格式应为 name=/path[:id_map][|opts]，收到: {raw}")
    name, rest = raw.split("=", 1)

    has_preaug = False
    format_hint = "auto"
    class_name_map: dict[str, int | str | None] | None = None
    include_unlabeled = False
    include_splits: tuple[str, ...] | None = None
    rf_cluster_mode = "stem"

    if "|" in rest:
        rest, opt_str = rest.split("|", 1)
        for token in opt_str.split(","):
            token = token.strip()
            if not token:
                continue
            if "=" not in token:
                raise ValueError(f"非法选项 {token!r}")
            ok, ov = token.split("=", 1)
            ok = ok.strip().lower()
            ov = ov.strip()
            if ok == "preaug":
                has_preaug = ov.lower() in {"1", "true", "yes"}
            elif ok == "format":
                format_hint = ov.lower()
            elif ok == "unlabeled":
                include_unlabeled = ov.lower() in {"1", "true", "yes"}
            elif ok == "splits":
                include_splits = tuple(s.strip() for s in ov.split(";") if s.strip())
            elif ok == "rfmode":
                rf_cluster_mode = ov.lower()
            elif ok == "map":
                class_name_map = {}
                for pair in ov.split(";"):
                    pair = pair.strip()
                    if not pair:
                        continue
                    src_k, dst_v = pair.split(":", 1)
                    class_name_map[src_k.strip()] = (
                        int(dst_v) if dst_v.strip().isdigit() else dst_v.strip()
                    )
            else:
                raise ValueError(f"未知 --source 选项 {ok!r}")

    explicit_map: dict[int, int | None] | None = None
    if ":" in rest:
        path_str, map_str = rest.rsplit(":", 1)
        explicit_map = {}
        for item in map_str.split(","):
            item = item.strip()
            if not item:
                continue
            src_k, dst_v = item.split("=", 1)
            dv = dst_v.strip()
            explicit_map[int(src_k)] = None if dv.upper() == "DROP" else int(dv)
    else:
        path_str = rest
    return DatasetSourceSpec(
        name=name.strip(),
        root_dir=Path(path_str),
        explicit_id_map=explicit_map,
        class_name_map=class_name_map,
        format_hint=format_hint,
        include_unlabeled=include_unlabeled,
        has_preaugmentation=has_preaug,
        include_splits=include_splits,
        rf_cluster_mode=rf_cluster_mode,
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Tomori YOLO26 多源异构路灯数据集 ETL、pHash/RF 去重与防泄漏分层切分 CLI"
        )
    )
    parser.add_argument(
        "--source",
        action="append",
        required=True,
        help=(
            "数据集来源，格式 name=/path[:0=0,1=1,2=3]"
            "[|preaug=1,format=auto,map=A:2;B:DROP]"
        ),
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        required=True,
        help="数据集版本的容器目录；实际版本路径见输出 JSON",
    )
    parser.add_argument("--train-ratio", type=float, default=0.70)
    parser.add_argument("--val-ratio", type=float, default=0.15)
    parser.add_argument("--test-ratio", type=float, default=0.15)
    parser.add_argument("--phash-threshold", type=int, default=6)
    parser.add_argument(
        "--no-dedupe", action="store_true", help="仅做组防泄漏切分，不删 pHash 重复"
    )
    parser.add_argument(
        "--dedupe-rf-siblings",
        action="store_true",
        help="对同一 Roboflow `.rf.` 原图 stem 的多副本仅保留 1 个规范代表",
    )
    parser.add_argument("--min-box-px", type=float, default=2.0)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument(
        "--search-budget-seconds",
        type=float,
        default=30.0,
        help="切分求解器的协作式搜索预算（秒），必须是有限正数",
    )
    parser.add_argument(
        "--link-mode",
        choices=("hardlink", "copy", "symlink"),
        default="hardlink",
    )
    parser.add_argument(
        "--allow-small-groups",
        action="store_true",
        help="跳过分组数量预检；最终切分仍须满足所有硬约束",
    )
    # merged_v6 清洗开关（`task-161` 实测依据；默认全关保持 merged_v5 兼容）
    parser.add_argument(
        "--clean-day-mean-v-max",
        type=float,
        default=0.0,
        help=">0 时剔除「`mean_v` 超阈值且全为 `on`」的白天帧",
    )
    parser.add_argument(
        "--clean-occluded-model",
        type=Path,
        default=None,
        help="`best.pt`：`occluded` 自证重标（`conf>=0.65` 判 `on` → `3`→`0`）",
    )
    parser.add_argument(
        "--drop-occluded",
        "--nc3",
        action="store_true",
        dest="clean_drop_occluded",
        help=(
            "`task-165`：`occluded` 弃用——删 `cid==3` + "
            "`nc`/`names`/`target_names` 改 `3` 类"
        ),
    )
    parser.add_argument(
        "--clean-damaged-lamp-model",
        type=Path,
        default=None,
        help="`best.pt`：`d3` `damaged` 灯头区过滤（`conf>=0.25` 检出灯具框，"
        "`damaged` GT 须 `IoU>=0.1` 或中心点落灯具框内才保留）",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)

    specs = tuple(_parse_source_arg(item) for item in args.source)
    cfg = DatasetPrepConfig(
        sources=specs,
        output_dir=args.output_dir,
        train_ratio=args.train_ratio,
        val_ratio=args.val_ratio,
        test_ratio=args.test_ratio,
        phash_threshold=args.phash_threshold,
        dedupe_phash=not args.no_dedupe,
        dedupe_rf_siblings=args.dedupe_rf_siblings,
        min_box_px=args.min_box_px,
        seed=args.seed,
        link_mode=args.link_mode,
        allow_small_groups=args.allow_small_groups,
        search_budget_seconds=args.search_budget_seconds,
        clean_day_mean_v_max=args.clean_day_mean_v_max,
        clean_occluded_model=args.clean_occluded_model,
        clean_drop_occluded=args.clean_drop_occluded,
        clean_damaged_lamp_model=args.clean_damaged_lamp_model,
    )
    res = prepare_dataset(cfg)
    print(
        json.dumps(
            {
                "output_dir": str(res.output_dir),
                "data_yaml": str(res.data_yaml_path),
                "manifest": str(res.manifest_path),
                "total_kept_images": res.total_kept_images,
                "total_skipped_videos": res.total_skipped_videos,
                "total_deduped_phash": res.total_deduped_phash,
                "split_image_counts": res.split_image_counts,
                "leakage_checks": res.leakage_checks,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
