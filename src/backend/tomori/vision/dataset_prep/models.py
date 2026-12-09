"""数据集来源、准备配置、样本及统计结果。"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

_VALID_FORMATS: Final[frozenset[str]] = frozenset({"auto", "yolo", "coco", "voc"})

# `.rf.` 增广簇判据：
# - `stem`：以 Roboflow `.rf.<32hex>` 前缀
#   （去掉 `.rf.<hash>` 后的原图 stem）作为同源增广簇 key。
#   仅当原图 stem 具备标识性时可信
#   （如 `d4` 的 13 位 Unix 毫秒时间戳、`d3` 的 `806_20_<uuid>`）。
# - `phash`：完全忽略 `.rf.` 前缀，改用 64-bit pHash 聚簇判同源。
#   必须用于原图 stem 为**通用短名/数字名**的源（如 `d7` 的 `100`/`105`/`110`）：
#   该源实测存在「同名不同图」（`990` 对 dihedral-pHash `>14`、`MAD 31..63`）与
#   「异名同图」（`test/105_jpg` 与 `train/POSTEEEEEES-CAIDOS-50-_jpg`）双重陷阱，
#   盲目按 `.rf.` 前缀合并会把 `1,928` 个 pHash 独立簇误缩至 `1,450` 张。
_VALID_RF_MODES: Final[frozenset[str]] = frozenset({"stem", "phash"})


@dataclass(frozen=True)
class DatasetSourceSpec:
    """单个待纳入训练的原始数据集配置。"""

    name: str
    root_dir: Path
    explicit_id_map: dict[int, int | None] | None = None
    class_name_map: dict[str, int | str | None] | None = None
    format_hint: str = "auto"  # "auto" | "yolo" | "coco" | "voc"
    include_unlabeled: bool = False
    drop_unmapped: bool = True
    has_preaugmentation: bool = False
    keep_emptied_by_drop: bool = False
    include_splits: tuple[str, ...] | None = None
    rf_cluster_mode: str = "stem"

    def __post_init__(self) -> None:
        if self.format_hint not in _VALID_FORMATS:
            raise ValueError(
                f"不支持的 format_hint={self.format_hint!r}，"
                f"可选: {sorted(_VALID_FORMATS)}"
            )
        if self.include_splits is not None:
            norm_sp = tuple(
                ("val" if s.strip().lower() == "valid" else s.strip().lower())
                for s in self.include_splits
            )
            object.__setattr__(self, "include_splits", norm_sp)
        if self.rf_cluster_mode not in _VALID_RF_MODES:
            raise ValueError(
                f"不支持的 rf_cluster_mode={self.rf_cluster_mode!r}，"
                f"可选: {sorted(_VALID_RF_MODES)}"
            )


@dataclass(frozen=True)
class DatasetPrepConfig:
    """多源数据清洗、归一化、去重与防泄漏分层切分配置。"""

    sources: tuple[DatasetSourceSpec, ...]
    output_dir: Path
    train_ratio: float = 0.70
    val_ratio: float = 0.15
    test_ratio: float = 0.15
    phash_threshold: int = 6
    dedupe_phash: bool = True
    dedupe_rf_siblings: bool = False
    min_box_px: float = 2.0
    forbid_preaug_in_val_test: bool = True
    seed: int = 42
    link_mode: str = "hardlink"  # "hardlink" | "copy" | "symlink"
    allow_small_groups: bool = False
    search_budget_seconds: float = 30.0
    # merged_v6 清洗开关（`task-161` 实测依据；默认全关保持 merged_v5 兼容）
    clean_day_mean_v_max: float = 0.0  # >0：剔除「`mean_v` 超阈值且全 `on`」白天帧
    clean_occluded_model: Path | None = (
        None  # `best.pt`：`occluded` 自证重标（`conf>=0.65` 判 `on`）
    )
    # `task-165`：`occluded` 类明确弃用（`nc=3`）——`_clean_samples` 兜底删 `cid==3`，
    # 输出层 `data.yaml` `nc`/`names`/`target_names`/`split_class_*` 均为 `3` 类
    clean_drop_occluded: bool = False
    # `task-204`：`d3` `damaged` 灯头区过滤——`damaged`（`cid==2`）GT 框须与任一灯具
    # 检测框 `IoU>=0.1` 或中心点落灯具框内才保留（`best.pt`，`conf>=0.25` 检出）
    clean_damaged_lamp_model: Path | None = None

    def __post_init__(self) -> None:
        if not self.sources:
            raise ValueError("至少需要提供一个数据集来源")
        if (
            not math.isfinite(self.search_budget_seconds)
            or self.search_budget_seconds <= 0
        ):
            raise ValueError("search_budget_seconds 必须是有限正数")
        total = self.train_ratio + self.val_ratio + self.test_ratio
        if abs(total - 1.0) > 1e-6:
            raise ValueError(f"train/val/test 比例之和必须为 1.0，当前 {total:.6f}")
        if min(self.train_ratio, self.val_ratio, self.test_ratio) <= 0.0:
            raise ValueError("train/val/test 比例均必须大于 0")
        if self.phash_threshold < 0 or self.phash_threshold > 64:
            raise ValueError(
                f"phash_threshold 必须在 [0, 64]，实际 {self.phash_threshold}"
            )
        if self.min_box_px < 0.0:
            raise ValueError(f"min_box_px 不能为负，实际 {self.min_box_px}")
        if self.link_mode not in {"hardlink", "copy", "symlink"}:
            raise ValueError(f"不支持的 link_mode: {self.link_mode}")


@dataclass
class _ImageSample:
    sample_id: str
    source_name: str
    image_path: Path
    label_path: Path | None
    video_id: str | None
    rf_orig_stem: str | None
    source_split_hint: str
    is_preaugmented: bool
    val_test_eligible: bool
    group_key: str
    upright_width: int
    upright_height: int
    exif_orientation: int
    boxes: list[tuple[int, float, float, float, float]]
    phash64: int = 0
    phash_cluster: int = -1
    content_sha256: str = ""
    split: str = ""
    _lineage_video_keys: set[tuple[str, str]] = field(default_factory=set)
    _lineage_rf_keys: set[tuple[str, str]] = field(default_factory=set)
    _lineage_phashes: set[int] = field(default_factory=set)

    @property
    def lineage_video_keys(self) -> set[tuple[str, str]]:
        own = (
            {(self.source_name, self.video_id)} if self.video_id is not None else set()
        )
        return self._lineage_video_keys | own

    @property
    def lineage_rf_keys(self) -> set[tuple[str, str]]:
        own = (
            {(self.source_name, self.rf_orig_stem)}
            if self.rf_orig_stem is not None
            else set()
        )
        return self._lineage_rf_keys | own

    @property
    def lineage_phashes(self) -> set[int]:
        return self._lineage_phashes | {self.phash64}

    def merge_lineage(self, other: _ImageSample) -> None:
        self._lineage_video_keys.update(other.lineage_video_keys)
        self._lineage_rf_keys.update(other.lineage_rf_keys)
        self._lineage_phashes.update(other.lineage_phashes)
        self.is_preaugmented |= other.is_preaugmented
        self.val_test_eligible &= other.val_test_eligible


@dataclass
class SourceStats:
    name: str
    root_dir: str
    detected_format: str = "yolo"
    raw_images_found: int = 0
    skipped_videos: int = 0
    skipped_video_samples: list[str] = field(default_factory=list)
    skipped_non_images: int = 0
    skipped_missing_labels: int = 0
    skipped_corrupt_or_empty: int = 0
    skipped_emptied_by_drop: int = 0
    exif_non_identity_images: int = 0
    yolo_exif_rotated_images: int = 0
    raw_annotations_total: int = 0
    clipped_boxes: int = 0
    dropped_unmapped_boxes: int = 0
    dropped_degenerate_boxes: int = 0
    dropped_invalid_boxes: int = 0
    kept_boxes_total: int = 0
    format_box_counts: dict[str, int] = field(default_factory=dict)
    mapped_classes_counts: dict[str, int] = field(default_factory=dict)
    dropped_classes_counts: dict[str, int] = field(default_factory=dict)
    deduped_sha256: int = 0
    deduped_phash: int = 0
    deduped_rf_siblings: int = 0
    preaugmented_images: int = 0
    kept_images: int = 0
    unique_video_ids: int = 0
    unique_rf_stems: int = 0
    rf_cluster_mode: str = "stem"


@dataclass(frozen=True)
class PrepResult:
    """`prepare_dataset` 输出摘要与校验产物路径。"""

    output_dir: Path
    data_yaml_path: Path
    manifest_path: Path
    total_kept_images: int
    total_skipped_videos: int
    total_deduped_phash: int
    split_image_counts: dict[str, int]
    leakage_checks: dict[str, int]
