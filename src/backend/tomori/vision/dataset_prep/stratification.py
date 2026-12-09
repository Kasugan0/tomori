"""Search for a stratified assignment with the target split proportions."""

from __future__ import annotations

import itertools
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass

from tomori.vision.dataset_prep.lineage import _SPLIT_NAMES, _Group


@dataclass
class _Candidate:
    combo: tuple[int, ...]
    assignment: dict[int, str]
    cls: dict[str, Counter[int]]
    key: tuple[int, int, int, float, float, int]

    @property
    def hard_ok(self) -> bool:
        return self.key[2] == 0


@dataclass
class _Enumeration:
    best: _Candidate | None
    evaluated: int
    feasible: int
    complete: bool


def _score_candidate(
    combo: tuple[int, ...],
    assignment: dict[int, str],
    imgs: dict[str, int],
    cls: dict[str, Counter[int]],
    *,
    ratios: dict[str, float],
    total_images: int,
    total_cls_boxes: Counter[int],
    present_classes: set[int],
    min_occl: int,
) -> _Candidate:
    """Rank a candidate by hard constraints, proportions, and the occluded tie-break."""
    empty_splits = sum(1 for sp in _SPLIT_NAMES if imgs[sp] == 0)
    missing_cells = sum(
        1 for c in present_classes for sp in _SPLIT_NAMES if cls[sp][c] == 0
    )
    hard_ok = (
        empty_splits == 0
        and missing_cells == 0
        and (
            min_occl == 0 or (cls["val"][3] >= min_occl and cls["test"][3] >= min_occl)
        )
    )
    cdev = sum(
        abs(cls[sp][c] / tot - ratios[sp]) * 100.0
        for c, tot in total_cls_boxes.items()
        if tot > 0
        for sp in _SPLIT_NAMES
    )
    idev = sum(abs(imgs[sp] / total_images - ratios[sp]) * 100.0 for sp in _SPLIT_NAMES)
    key = (
        empty_splits,
        missing_cells,
        0 if hard_ok else 1,
        round(cdev, 4),
        round(idev, 4),
        cls["val"][3] - cls["test"][3],
    )
    return _Candidate(combo, assignment, cls, key)


def _enumerate_splits(
    enum_groups: list[_Group],
    single_groups: list[_Group],
    base_imgs: dict[str, int],
    base_cls: dict[str, Counter[int]],
    *,
    ratios: dict[str, float],
    total_images: int,
    total_cls_boxes: Counter[int],
    present_classes: set[int],
    min_occl: int,
    deadline: float,
    check_deadline: Callable[[], None],
) -> _Enumeration:
    """Enumerate the bounded pool and fill each candidate with the remaining groups."""
    occl_in_singles = sum(g.cls_boxes[3] for g in single_groups)

    def _greedy_fill(
        imgs: dict[str, int], cls: dict[str, Counter[int]], assignment: dict[int, str]
    ) -> None:
        for group in single_groups:
            check_deadline()
            best_sp = _SPLIT_NAMES[0]
            best_key: tuple[int, int, int, float, float] | None = None
            for sp in _SPLIT_NAMES:
                d_cls = 0.0
                for cid, count in group.cls_boxes.items():
                    total = total_cls_boxes[cid]
                    before = abs(cls[sp][cid] / total - ratios[sp])
                    after = abs((cls[sp][cid] + count) / total - ratios[sp])
                    d_cls += after - before
                before_i = abs(imgs[sp] / total_images - ratios[sp])
                after_i = abs((imgs[sp] + group.size) / total_images - ratios[sp])
                missing_filled = sum(cls[sp][cid] == 0 for cid in group.cls_boxes)
                occl_filled = (
                    min(group.cls_boxes[3], max(0, min_occl - cls[sp][3]))
                    if sp != "train"
                    else 0
                )
                key = (
                    -missing_filled,
                    -occl_filled,
                    -int(imgs[sp] == 0),
                    d_cls,
                    after_i - before_i,
                )
                if best_key is None or key < best_key:
                    best_key, best_sp = key, sp
            assignment[group.gid] = best_sp
            imgs[best_sp] += group.size
            cls[best_sp].update(group.cls_boxes)

    best: _Candidate | None = None
    evaluated = feasible = 0
    complete = True
    for combo in itertools.product(range(3), repeat=len(enum_groups)):
        if time.monotonic() >= deadline:
            complete = False
            break
        evaluated += 1
        enum_occl = [0, 0, 0]
        for group, sp_idx in zip(enum_groups, combo, strict=True):
            enum_occl[sp_idx] += group.cls_boxes[3]
        if min_occl > 0:
            need_val = max(0, min_occl - enum_occl[1])
            need_test = max(0, min_occl - enum_occl[2])
            if need_val + need_test > occl_in_singles:
                continue

        feasible += 1
        imgs = dict(base_imgs)
        cls = {sp: Counter(base_cls[sp]) for sp in _SPLIT_NAMES}
        assignment: dict[int, str] = {}
        for group, sp_idx in zip(enum_groups, combo, strict=True):
            sp = _SPLIT_NAMES[sp_idx]
            assignment[group.gid] = sp
            imgs[sp] += group.size
            cls[sp].update(group.cls_boxes)
        try:
            _greedy_fill(imgs, cls, assignment)
        except TimeoutError:
            complete = False
            break
        candidate = _score_candidate(
            combo,
            assignment,
            imgs,
            cls,
            ratios=ratios,
            total_images=total_images,
            total_cls_boxes=total_cls_boxes,
            present_classes=present_classes,
            min_occl=min_occl,
        )
        if best is None or candidate.key < best.key:
            best = candidate

    return _Enumeration(best, evaluated, feasible, complete)
