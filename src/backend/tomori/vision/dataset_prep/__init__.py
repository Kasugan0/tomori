"""数据集准备的公共接口。"""

from tomori.vision.dataset_prep.images import compute_phash64, hamming_distance64
from tomori.vision.dataset_prep.manifest_cli import main, prepare_dataset
from tomori.vision.dataset_prep.models import (
    DatasetPrepConfig,
    DatasetSourceSpec,
    PrepResult,
    SourceStats,
)
from tomori.vision.dataset_prep.sources import (
    SOURCE_CLASS_ALIASES,
    TARGET_NAME_TO_ID,
    TARGET_NAMES,
    VIDEO_EXTENSIONS,
)

__all__ = [
    "DatasetPrepConfig",
    "DatasetSourceSpec",
    "PrepResult",
    "SOURCE_CLASS_ALIASES",
    "SourceStats",
    "TARGET_NAMES",
    "TARGET_NAME_TO_ID",
    "VIDEO_EXTENSIONS",
    "compute_phash64",
    "hamming_distance64",
    "main",
    "prepare_dataset",
]
