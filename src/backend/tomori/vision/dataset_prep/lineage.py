"""Group related samples and build the split search pools."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from typing import Final

from tomori.vision.dataset_prep.dedupe import _UnionFind
from tomori.vision.dataset_prep.images import _deterministic_hash
from tomori.vision.dataset_prep.models import _ImageSample

_SPLIT_NAMES: Final = ("train", "val", "test")


@dataclass
class _Group:
    gid: int
    members: list[_ImageSample]
    size: int
    cls_boxes: Counter[int]
    val_test_eligible: bool
    tie_key: str


def _lineage_groups(
    samples: list[_ImageSample], check_deadline: Callable[[], None]
) -> dict[int, list[_ImageSample]]:
    """Find the connected components of the sample lineage keys."""
    uf = _UnionFind(len(samples))
    by_video_key: dict[tuple[str, str], int] = {}
    by_rf_key: dict[tuple[str, str], int] = {}
    by_phash_cluster: dict[int, int] = {}
    by_sha: dict[str, int] = {}

    for idx, sample in enumerate(samples):
        check_deadline()
        for video_key in sample.lineage_video_keys:
            prev = by_video_key.setdefault(video_key, idx)
            if prev != idx:
                uf.union(prev, idx)
        for rf_key in sample.lineage_rf_keys:
            prev = by_rf_key.setdefault(rf_key, idx)
            if prev != idx:
                uf.union(prev, idx)
        if sample.phash_cluster >= 0:
            prev = by_phash_cluster.setdefault(sample.phash_cluster, idx)
            if prev != idx:
                uf.union(prev, idx)
        if sample.content_sha256:
            prev = by_sha.setdefault(sample.content_sha256, idx)
            if prev != idx:
                uf.union(prev, idx)

    groups: dict[int, list[_ImageSample]] = defaultdict(list)
    for idx, sample in enumerate(samples):
        check_deadline()
        groups[uf.find(idx)].append(sample)
    return groups


def _group_samples(
    samples: list[_ImageSample],
    *,
    seed: int,
    forbid_preaug_in_val_test: bool,
    check_deadline: Callable[[], None],
) -> tuple[list[_Group], Counter[int]]:
    """Collect class counts, eligibility, and tie-break keys for lineage groups."""
    groups = []
    total_cls_boxes: Counter[int] = Counter()
    for gid, members in _lineage_groups(samples, check_deadline).items():
        check_deadline()
        cls_boxes = Counter(cid for member in members for cid, *_ in member.boxes)
        total_cls_boxes.update(cls_boxes)
        groups.append(
            _Group(
                gid=gid,
                members=members,
                size=len(members),
                cls_boxes=cls_boxes,
                val_test_eligible=(
                    not forbid_preaug_in_val_test
                    or all(m.val_test_eligible for m in members)
                ),
                tie_key=_deterministic_hash(seed, members[0].group_key),
            )
        )
    return groups, total_cls_boxes


def _locked_counts(
    groups: list[_Group],
) -> tuple[dict[str, int], dict[str, Counter[int]]]:
    """Count groups locked to train before searching over the eligible groups."""
    imgs = dict.fromkeys(_SPLIT_NAMES, 0)
    cls: dict[str, Counter[int]] = {sp: Counter() for sp in _SPLIT_NAMES}
    for group in sorted(
        (g for g in groups if not g.val_test_eligible),
        key=lambda g: (-g.size, g.tie_key),
    ):
        imgs["train"] += group.size
        cls["train"].update(group.cls_boxes)
    return imgs, cls


def _search_pools(
    eligible_groups: list[_Group], total_cls_boxes: Counter[int], enumeration_limit: int
) -> tuple[list[_Group], list[_Group]]:
    """Rank multi-image groups for enumeration and sort the remaining greedy pool."""
    rarest_cid = min(
        total_cls_boxes, key=lambda cid: (total_cls_boxes[cid], cid), default=0
    )
    enum_groups = sorted(
        (g for g in eligible_groups if g.size > 1),
        key=lambda g: (-g.cls_boxes.get(rarest_cid, 0), -g.size, g.tie_key),
    )[:enumeration_limit]
    enum_gids = {g.gid for g in enum_groups}
    single_groups = sorted(
        (g for g in eligible_groups if g.gid not in enum_gids),
        key=lambda g: (
            -sum(count / total_cls_boxes[cid] for cid, count in g.cls_boxes.items()),
            -g.size,
            g.tie_key,
        ),
    )
    return enum_groups, single_groups
