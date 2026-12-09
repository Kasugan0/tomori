from pathlib import Path
from typing import Any

import pytest

from tomori.vision.dataset_prep.cleaning import _clean_samples
from tomori.vision.dataset_prep.dedupe import (
    _cluster_and_dedupe_phash,
    _dedupe_exact_and_rf,
)
from tomori.vision.dataset_prep.models import (
    DatasetPrepConfig,
    DatasetSourceSpec,
    SourceStats,
    _ImageSample,
)
from tomori.vision.dataset_prep.splits import _assign_group_splits


def sample(
    name: str,
    *,
    video: str | None = None,
    rf: str | None = None,
    sha: str | None = None,
    phash: int = 0,
    preaug: bool = False,
    boxes: list[tuple[int, float, float, float, float]] | None = None,
) -> _ImageSample:
    return _ImageSample(
        sample_id=name,
        source_name="s",
        image_path=Path(name),
        label_path=None,
        video_id=video,
        rf_orig_stem=rf,
        source_split_hint="train",
        is_preaugmented=preaug,
        val_test_eligible=not preaug,
        group_key=name,
        upright_width=10,
        upright_height=10,
        exif_orientation=1,
        boxes=[(0, 0.5, 0.5, 0.2, 0.2)] if boxes is None else boxes,
        phash64=phash,
        content_sha256=sha or name,
    )


def dedupe(
    samples: list[_ImageSample], *, rf: bool = False, phash: bool = True
) -> list[_ImageSample]:
    stats = {s.source_name: SourceStats(s.source_name, "") for s in samples}
    samples = _dedupe_exact_and_rf(
        samples, dedupe_rf_siblings=rf, stats_by_source=stats
    )
    return _cluster_and_dedupe_phash(
        samples, phash_threshold=0, dedupe=phash, stats_by_source=stats
    )


def split(samples: list[_ImageSample], **kwargs: int) -> dict[str, Any]:
    return _assign_group_splits(
        samples,
        train_ratio=0.6,
        val_ratio=0.2,
        test_ratio=0.2,
        seed=42,
        allow_small_groups=True,
        forbid_preaug_in_val_test=True,
        **kwargs,
    )


def test_same_video_name_in_different_sources_does_not_group() -> None:
    a = sample("a", video="shared", phash=1)
    b = sample("b", video="shared", phash=2)
    b.source_name = "other"
    c = sample("c", video="third", phash=3)
    result = dedupe([a, b, c], phash=False)
    assert a.lineage_video_keys == {("s", "shared")}
    assert b.lineage_video_keys == {("other", "shared")}
    _assign_group_splits(
        result,
        train_ratio=1 / 3,
        val_ratio=1 / 3,
        test_ratio=1 / 3,
        seed=42,
        allow_small_groups=True,
        forbid_preaug_in_val_test=True,
    )
    assert len({item.split for item in result}) == 3
    assert a.split != b.split


@pytest.mark.parametrize("bridge", ["sha", "phash"])
def test_cross_source_duplicate_bridges_video_and_taint(bridge: str) -> None:
    a = sample(
        "a", video="left", sha="same" if bridge == "sha" else "a", phash=1, preaug=True
    )
    b = sample(
        "b",
        video="right",
        sha="same" if bridge == "sha" else "b",
        phash=4 if bridge == "sha" else 1,
    )
    b.source_name = "other"
    c = sample("c", video="right", phash=2)
    c.source_name = "other"
    result = dedupe([a, b, c])
    assert len(result) == 2
    for item in result:
        assert item.lineage_video_keys == {("s", "left"), ("other", "right")}
        assert item.is_preaugmented and not item.val_test_eligible
    extras = [sample("x", phash=10), sample("y", phash=11)]
    for i, item in enumerate(extras):
        item.phash_cluster = 20 + i
    split(result + extras)
    assert {item.split for item in result} == {"train"}


def test_multihop_sha_video_phash_and_taint() -> None:
    a = sample("a", video="a", sha="same", phash=1, preaug=True)
    b = sample("b", video="b", sha="same", phash=1)
    c = sample("c", video="b", phash=2)
    d = sample("d", video="d", phash=2)
    result = dedupe([a, b, c, d])
    assert len(result) == 2
    for item in result:
        assert item.lineage_video_keys == {("s", "a"), ("s", "b"), ("s", "d")}
        assert item.is_preaugmented and not item.val_test_eligible
    others = [sample(f"other{i}", phash=10 + i) for i in range(2)]
    for i, item in enumerate(others):
        item.phash_cluster = 100 + i
    split(result + others)
    assert {item.split for item in result} == {"train"}


def test_rf_sha_count_and_phash_bridge() -> None:
    distinct = dedupe(
        [
            sample("a", rf="a", sha="same", phash=1),
            sample("b", rf="b", sha="same", phash=1),
        ]
    )
    assert len(distinct) == 1 and distinct[0].val_test_eligible
    result = dedupe(
        [
            sample("a", rf="r", phash=1),
            sample("b", rf="r", phash=2),
            sample("c", video="v", phash=2),
        ],
        rf=True,
    )
    assert len(result) == 1
    assert result[0].lineage_video_keys == {("s", "v")}
    assert result[0].lineage_rf_keys == {("s", "r")}
    assert result[0].is_preaugmented and not result[0].val_test_eligible


def test_removed_rf_hash_matches_near_phash() -> None:
    stats = {"s": SourceStats("s", "")}
    samples = [
        sample("a", rf="r", phash=0),
        sample("b", rf="r", phash=7),
        sample("c", video="v", phash=3),
    ]
    samples = _dedupe_exact_and_rf(
        samples, dedupe_rf_siblings=True, stats_by_source=stats
    )
    assert len(samples) == 2
    result = _cluster_and_dedupe_phash(
        samples, phash_threshold=1, dedupe=True, stats_by_source=stats
    )
    assert len(result) == 1
    assert ("s", "v") in result[0].lineage_video_keys
    assert result[0].lineage_rf_keys == {("s", "r")}


def test_no_phash_dedupe_propagates_before_removing_bridge() -> None:
    samples = dedupe(
        [
            sample("a", video="a", phash=1),
            sample("b", video="a", phash=2),
            sample("c", video="c", phash=2),
        ],
        phash=False,
    )
    assert len(samples) == 3
    assert (
        samples[0].lineage_video_keys
        == samples[2].lineage_video_keys
        == {("s", "a"), ("s", "c")}
    )
    samples[0].phash_cluster = 11
    samples[2].phash_cluster = 12
    extras = [sample("x", phash=20), sample("y", phash=21)]
    for i, item in enumerate(extras):
        item.phash_cluster = 20 + i
    split([samples[0], samples[2], *extras])
    assert samples[0].split == samples[2].split


def test_three_single_groups_default_ratios_and_seed_reproducible() -> None:
    def assign() -> list[str]:
        items = [sample(str(i), phash=i) for i in range(3)]
        result = _assign_group_splits(
            items,
            train_ratio=0.7,
            val_ratio=0.15,
            test_ratio=0.15,
            seed=42,
            allow_small_groups=False,
            forbid_preaug_in_val_test=True,
        )
        assert result["objective"]["result"]["hard_ok"]
        assert {item.split for item in items} == {"train", "val", "test"}
        return [item.split for item in items]

    assert assign() == assign()


def test_multiclass_occluded_with_locked_lineage_group() -> None:
    def boxes(*classes: int) -> list[tuple[int, float, float, float, float]]:
        return [(cid, 0.5, 0.5, 0.2, 0.2) for cid in classes]

    locked = sample("locked", video="same", preaug=True, boxes=boxes(0, 1, 3))
    linked = sample("linked", video="same", boxes=boxes(0, 1, 3))
    others = [sample(f"free{i}", boxes=boxes(0, 1, 3)) for i in range(2)]
    items = [locked, linked, *others]
    info = split(items, enumeration_limit=0, occluded_min_per_split=1)
    assert locked.split == linked.split == "train"
    assert {item.split for item in others} == {"val", "test"}
    assert info["objective"]["result"]["hard_ok"]
    for sp in ("train", "val", "test"):
        assert {box[0] for item in items if item.split == sp for box in item.boxes} == {
            0,
            1,
            3,
        }


def test_fallback_finds_multiclass_hard_solution() -> None:
    classes = [[2], [0, 2], [2, 1], [1, 0], [2], [1], [2, 0]]
    items = [
        sample(str(i), boxes=[(cid, 0.5, 0.5, 0.2, 0.2) for cid in c])
        for i, c in enumerate(classes)
    ]
    info = split(items, enumeration_limit=0)
    result = info["objective"]["result"]
    assert result["fallback_combos_evaluated"] == 0
    assert result["hard_ok"]
    assert result["hard_constraint_solver"]["status"] in {"FEASIBLE", "FEASIBLE_LIMIT"}
    for sp in ("train", "val", "test"):
        assert {box[0] for item in items if item.split == sp for box in item.boxes} == {
            0,
            1,
            2,
        }


def test_more_than_ten_groups_finds_hard_solution() -> None:
    classes = [[2], [0, 2], [2, 1], [1, 0], [2], [1], [2, 0]] + [[], [], [], []]
    items = [
        sample(str(i), boxes=[(cid, 0.5, 0.5, 0.2, 0.2) for cid in c])
        for i, c in enumerate(classes)
    ]
    feasible_groups = ((1, 2), (0, 3), (5, 6))
    for group in feasible_groups:
        assert {cid for idx in group for cid in classes[idx]} == {0, 1, 2}
    info = split(items, enumeration_limit=0)
    result = info["objective"]["result"]
    assert result["hard_ok"]
    assert result["fallback_combos_evaluated"] == 0
    assert result["hard_constraint_solver"]["status"] in {"FEASIBLE", "FEASIBLE_LIMIT"}
    partitions = [
        {i for i, item in enumerate(items) if item.split == sp}
        for sp in ("train", "val", "test")
    ]
    assert len(items) == 11
    assert set.union(*partitions) == set(range(11))
    assert all(
        not left & right
        for i, left in enumerate(partitions)
        for right in partitions[i + 1 :]
    )
    for partition in partitions:
        assert {cid for idx in partition for cid in classes[idx]} == {0, 1, 2}


def test_hard_constraints_rejected_without_split_assignment() -> None:
    items = [sample("only", phash=1)]
    assert len(items) == 1 and {box[0] for box in items[0].boxes} == {0}
    with pytest.raises(RuntimeError, match="INFEASIBLE"):
        split(items)
    assert items[0].split == ""


def test_enumeration_limit_changes_evaluated_combinations() -> None:
    def make() -> list[_ImageSample]:
        return [
            sample(f"{group}-{i}", video=str(group), phash=group * 2 + i)
            for group in range(6)
            for i in range(2)
        ]

    low = split(make(), enumeration_limit=0)
    high = split(make(), enumeration_limit=2)
    assert low["objective"]["result"]["combos_evaluated"] == 1
    assert high["objective"]["result"]["combos_evaluated"] == 9
    with pytest.raises(ValueError, match="enumeration_limit"):
        split(make(), enumeration_limit=-1)


def test_clean_preserves_admitted_empty_and_respects_keep_emptied(
    tmp_path: Path,
) -> None:
    import cv2
    import numpy as np

    image = tmp_path / "image.png"
    assert cv2.imwrite(str(image), np.full((10, 10, 3), 255, dtype=np.uint8))
    for keep in (False, True):
        cfg = DatasetPrepConfig(
            sources=(
                DatasetSourceSpec(
                    "s", tmp_path, include_unlabeled=True, keep_emptied_by_drop=keep
                ),
            ),
            output_dir=tmp_path / "out",
            clean_drop_occluded=True,
            clean_day_mean_v_max=1,
        )
        empty = sample("empty", boxes=[])
        dropped = sample("drop", boxes=[(3, 0.5, 0.5, 0.2, 0.2)])
        empty.image_path = dropped.image_path = image
        kept, stats = _clean_samples([empty, dropped], cfg=cfg)
        assert empty in kept
        assert (dropped in kept) is keep
        assert stats["empty_frames_dropped"] == int(not keep)
