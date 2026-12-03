"""`dataset_prep` `_assign_group_splits`：组+单图混合字典序分层装箱（`Union-Find` 分组不变）."""

from __future__ import annotations

import itertools
import math
import time
from collections import Counter, defaultdict
from dataclasses import dataclass
from typing import Any, Final

from tomori.vision.dataset_prep.core import (
    _deterministic_hash,
    _ImageSample,
    _UnionFind,
)

# 分层装箱枚举上限：`enum_groups`（多图组）最多枚举 `3^k` 种分配，截断到此规模防组合爆炸。
_SPLIT_ENUM_LIMIT: Final[int] = 12
# `occluded`（类 id=3）在 val/test 各自需达到的框数下限；仅当全库 `occluded` 达到其 2 倍时启用。
_OCCLUDED_MIN_PER_SPLIT: Final[int] = 30


def _solve_hard_constraints(
    groups: list[tuple[int, int, Counter[int]]],
    base_imgs: dict[str, int],
    base_cls: dict[str, Counter[int]],
    present_classes: set[int],
    min_occl: int,
    deadline: float | None = None,
) -> tuple[dict[int, str], dict[str, Any]]:
    if deadline is None:
        deadline = time.monotonic() + 30.0

    def check_deadline() -> None:
        if time.monotonic() >= deadline:
            raise RuntimeError("分层切分硬约束在求解预算内未确定 (UNKNOWN)")

    check_deadline()
    try:
        import numpy as np
        from scipy import __version__ as solver_version
        from scipy.optimize import Bounds, LinearConstraint, milp
        from scipy.sparse import csc_matrix
    except ImportError as exc:
        raise RuntimeError("硬约束求解依赖 SciPy 不可用，请安装 vision extra") from exc

    split_names = ("train", "val", "test")
    counts = [min_occl, *base_imgs.values()]
    counts.extend(count for boxes in base_cls.values() for count in boxes.values())
    counts.extend(count for _, _, boxes in groups for count in boxes.values())
    if any(type(count) is not int or count < 0 for count in counts) or any(
        type(size) is not int or size <= 0 for _, size, _ in groups
    ):
        raise ValueError("硬约束计数必须为非负整数，组大小必须为正整数")
    if len({gid for gid, _, _ in groups}) != len(groups):
        raise ValueError("硬约束组标识必须唯一")

    rows: list[dict[int, int]] = []
    lower: list[int] = []
    upper: list[int] = []

    def add_row(coefficients: dict[int, int], minimum: int, maximum: int | None = None) -> None:
        check_deadline()
        total = sum(coefficients.values())
        bound = max(total, minimum) if maximum is None else maximum
        if max(total, minimum, bound) > 2**53:
            raise ValueError("硬约束数值模型超出 double 精确整数范围 (2**53)")
        rows.append(coefficients)
        lower.append(minimum)
        upper.append(bound)

    for idx, _ in enumerate(groups):
        add_row({3 * idx + sp: 1 for sp in range(3)}, 1, 1)
    for sp_idx, sp in enumerate(split_names):
        if base_imgs[sp] == 0:
            add_row({3 * idx + sp_idx: 1 for idx in range(len(groups))}, 1)
        for cid in sorted(present_classes):
            if base_cls[sp][cid] == 0:
                add_row(
                    {3 * idx + sp_idx: 1 for idx, (_, _, boxes) in enumerate(groups) if boxes[cid]},
                    1,
                )
        need = max(0, min_occl - base_cls[sp][3]) if sp != "train" else 0
        if need:
            # Truncating a nonnegative contribution at the required total preserves feasibility.
            add_row(
                {
                    3 * idx + sp_idx: min(boxes[3], need)
                    for idx, (_, _, boxes) in enumerate(groups)
                    if boxes[3]
                },
                need,
            )

    row_indices, columns, data = [], [], []
    for row_idx, coefficients in enumerate(rows):
        check_deadline()
        for column, value in coefficients.items():
            row_indices.append(row_idx)
            columns.append(column)
            data.append(value)
    # SciPy requires at least one variable, including when every group is locked to train.
    num_vars = max(1, 3 * len(groups))
    matrix = csc_matrix((data, (row_indices, columns)), shape=(len(rows), num_vars), dtype=float)
    objective = np.zeros(num_vars)
    integrality = np.ones(num_vars)
    bounds = Bounds(np.zeros(num_vars), np.ones(num_vars) if groups else np.zeros(num_vars))
    constraints = LinearConstraint(matrix, lower, upper)
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise RuntimeError("分层切分硬约束在求解预算内未确定 (UNKNOWN)")
    result = milp(
        objective,
        integrality=integrality,
        bounds=bounds,
        constraints=constraints,
        options={"time_limit": remaining, "node_limit": 100_000},
    )
    # SciPy 1.18 maps both HiGHS model errors and infeasibility to status 2.
    if result.status == 2 and result.message.startswith("The problem is infeasible. "):
        raise RuntimeError("分层切分硬约束由 HiGHS 报告无解 (INFEASIBLE)，非形式化无解证明")
    if result.status == 1 and result.x is None:
        raise RuntimeError("分层切分硬约束在求解预算内未确定 (UNKNOWN)")
    if result.status not in (0, 1):
        raise RuntimeError(f"分层切分硬约束求解错误: status={result.status}, {result.message}")
    values = result.x
    if (
        values is None
        or np.shape(values) != (num_vars,)
        or not np.all(np.isfinite(values))
        or not np.all(np.abs(values - np.rint(values)) <= 1e-6)
        or not np.all((values >= -1e-6) & (values <= 1 + 1e-6))
    ):
        raise RuntimeError("硬约束求解器返回非法整数候选")
    rounded = [int(round(value)) for value in values]
    if any(
        not minimum <= sum(value * rounded[col] for col, value in row.items()) <= maximum
        for row, minimum, maximum in zip(rows, lower, upper, strict=True)
    ):
        raise RuntimeError("硬约束求解器返回的候选未通过 Python 整数校验")
    assignment = {
        gid: split_names[next(sp for sp in range(3) if rounded[3 * idx + sp])]
        for idx, (gid, _, _) in enumerate(groups)
    }
    return assignment, {
        "method": "scipy.optimize.milp/HiGHS",
        "status": "FEASIBLE" if result.status == 0 else "FEASIBLE_LIMIT",
        "status_code": int(result.status),
        "version": solver_version,
        "time_limit": remaining,
        "node_limit": 100_000,
        "proportion_objective_optimal": False,
    }


def _assign_group_splits(
    samples: list[_ImageSample],
    *,
    train_ratio: float,
    val_ratio: float,
    test_ratio: float,
    seed: int,
    allow_small_groups: bool,
    forbid_preaug_in_val_test: bool,
    occluded_min_per_split: int = _OCCLUDED_MIN_PER_SPLIT,
    enumeration_limit: int = _SPLIT_ENUM_LIMIT,
    search_budget_seconds: float = 30.0,
) -> dict[str, Any]:
    """组 + 单图混合的字典序三目标按类分层装箱（Union-Find 分组不变）.

    字典序目标：
      1. 硬约束——所有存在类别在 train/val/test 三集全非零；
         且若全库 `occluded` 框数 `>= 2 * occluded_min_per_split`，
         则要求 `occluded` 在 `val` 与 `test` 各 `>= occluded_min_per_split`
         （迫使含 `occluded` 的大组落入不同集合）；
      2. 主目标——最小化 `Σ|class_box_share - ratio|`（各类别框数占比偏差和）；
      3. 次目标——最小化 `Σ|img_share - ratio|`；
      4. 决胜——在满足硬约束下，倾向把含较多 `occluded` 的大组放入 `test`。

    返回切分目标信息（`split_assignment` / `objective`），供 `prep_manifest.json` 落盘。
    """
    started = time.monotonic()
    if not math.isfinite(search_budget_seconds) or search_budget_seconds <= 0:
        raise ValueError("search_budget_seconds 必须为有限正数")
    deadline = started + search_budget_seconds

    def check_deadline() -> None:
        if time.monotonic() >= deadline:
            raise TimeoutError("分层切分在求解预算内未确定 (UNKNOWN)")

    if enumeration_limit < 0:
        raise ValueError("enumeration_limit 不能为负")
    n = len(samples)
    if n == 0:
        raise ValueError("清洗后无任何有效样本，无法切分")

    uf = _UnionFind(n)
    by_video_key: dict[tuple[str, str], int] = {}
    by_rf_key: dict[tuple[str, str], int] = {}
    by_phash_cluster: dict[int, int] = {}
    by_sha: dict[str, int] = {}

    for idx, s in enumerate(samples):
        check_deadline()
        for vkey in s.lineage_video_keys:
            prev = by_video_key.get(vkey)
            if prev is not None:
                uf.union(prev, idx)
            else:
                by_video_key[vkey] = idx
        for rkey in s.lineage_rf_keys:
            prev_r = by_rf_key.get(rkey)
            if prev_r is not None:
                uf.union(prev_r, idx)
            else:
                by_rf_key[rkey] = idx
        if s.phash_cluster >= 0:
            prev_c = by_phash_cluster.get(s.phash_cluster)
            if prev_c is not None:
                uf.union(prev_c, idx)
            else:
                by_phash_cluster[s.phash_cluster] = idx
        if s.content_sha256:
            prev_sha = by_sha.get(s.content_sha256)
            if prev_sha is not None:
                uf.union(prev_sha, idx)
            else:
                by_sha[s.content_sha256] = idx

    groups_map: dict[int, list[_ImageSample]] = defaultdict(list)
    for idx, s in enumerate(samples):
        check_deadline()
        groups_map[uf.find(idx)].append(s)

    # 组特征汇总
    @dataclass
    class _GroupMeta:
        gid: int
        members: list[_ImageSample]
        size: int
        cls_boxes: Counter[int]
        val_test_eligible: bool
        tie_key: str

    groups: list[_GroupMeta] = []
    total_cls_boxes: Counter[int] = Counter()
    total_images = len(samples)

    for gid, members in groups_map.items():
        check_deadline()
        cls_boxes: Counter[int] = Counter()
        for m in members:
            for cid, *_ in m.boxes:
                cls_boxes[cid] += 1
                total_cls_boxes[cid] += 1
        eligible = True
        if forbid_preaug_in_val_test:
            eligible = all(m.val_test_eligible for m in members)
        groups.append(
            _GroupMeta(
                gid=gid,
                members=members,
                size=len(members),
                cls_boxes=cls_boxes,
                val_test_eligible=eligible,
                tie_key=_deterministic_hash(seed, members[0].group_key),
            )
        )

    eligible_groups = [g for g in groups if g.val_test_eligible]
    if len(groups) < 3 and not allow_small_groups:
        raise ValueError(
            f"独立防泄漏分组仅 {len(groups)} 个（< 3），无法同时保证 train/val/test 非空"
        )
    if len(eligible_groups) < 2 and not allow_small_groups:
        raise ValueError(
            f"可用于 val/test 的非增广独立分组仅 {len(eligible_groups)} 个（< 2），"
            "无法保证 val/test 纯净非空"
        )

    ratios = {"train": train_ratio, "val": val_ratio, "test": test_ratio}
    splits_order: tuple[str, str, str] = ("train", "val", "test")
    total_images = len(samples)
    present_classes = {cid for cid, cnt in total_cls_boxes.items() if cnt > 0}

    # --- 1) 基础状态：预增广组（`val_test_eligible=False`）全部锁入 `train` ---
    base_imgs = {"train": 0, "val": 0, "test": 0}
    base_cls: dict[str, Counter[int]] = {s: Counter() for s in splits_order}
    for g in sorted(
        (g for g in groups if not g.val_test_eligible),
        key=lambda g: (-g.size, g.tie_key),
    ):
        base_imgs["train"] += g.size
        for cid, cnt in g.cls_boxes.items():
            base_cls["train"][cid] += cnt

    # --- 2) 枚举池（多图组）与单图池 ---
    # 枚举池按「含最稀有类框数 → 组大小」降序截断到 `_SPLIT_ENUM_LIMIT`。
    rarest_cid = (
        min(present_classes, key=lambda c: (total_cls_boxes[c], c)) if present_classes else 0
    )
    enum_groups = sorted(
        (g for g in groups if g.val_test_eligible and g.size > 1),
        key=lambda g: (-g.cls_boxes.get(rarest_cid, 0), -g.size, g.tie_key),
    )[:enumeration_limit]
    enum_gids = {g.gid for g in enum_groups}
    # 单图池：所有可入 val/test 但未进枚举池的组（单图组 + 被截断的多图组），按稀有度加权排序。
    single_groups = sorted(
        (g for g in groups if g.val_test_eligible and g.gid not in enum_gids),
        key=lambda g: (
            -sum(
                g.cls_boxes.get(cid, 0) / max(1, total_cls_boxes.get(cid, 1)) for cid in g.cls_boxes
            ),
            -g.size,
            g.tie_key,
        ),
    )

    # --- 3) `occluded` 下限需求：全库 ≥ `2 * occluded_min_per_split` 时强制双集各 ≥ 该值 ---
    min_occl = (
        occluded_min_per_split if total_cls_boxes.get(3, 0) >= 2 * occluded_min_per_split else 0
    )
    occl_in_singles = sum(g.cls_boxes.get(3, 0) for g in single_groups)

    def _greedy_fill(
        imgs: dict[str, int],
        cls: dict[str, Counter[int]],
        out_assign: dict[int, str],
    ) -> None:
        """稀有度加权贪心：把单图池逐组分配到三集，使各类别框数占比最贴近 `ratio`."""
        for g in single_groups:
            check_deadline()
            best_sp = splits_order[0]
            best_key: tuple[int, int, int, float, float] | None = None
            for sp in splits_order:
                d_cls = 0.0
                for cid in g.cls_boxes:
                    tot = total_cls_boxes[cid]
                    if tot <= 0:
                        continue
                    before = abs(cls[sp][cid] / tot - ratios[sp])
                    after = abs((cls[sp][cid] + g.cls_boxes[cid]) / tot - ratios[sp])
                    d_cls += after - before
                before_i = abs(imgs[sp] / total_images - ratios[sp])
                after_i = abs((imgs[sp] + g.size) / total_images - ratios[sp])
                missing_filled = sum(cls[sp][cid] == 0 for cid in g.cls_boxes)
                occl_filled = (
                    min(g.cls_boxes.get(3, 0), max(0, min_occl - cls[sp][3]))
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
            out_assign[g.gid] = best_sp
            imgs[best_sp] += g.size
            for cid, cnt in g.cls_boxes.items():
                cls[best_sp][cid] += cnt

    def _deviation(cls: dict[str, Counter[int]], imgs: dict[str, int]) -> tuple[float, float]:
        """返回 `(Σ|类框数占比 - ratio|, Σ|图数占比 - ratio|)`（百分点）."""
        cdev = sum(
            abs(cls[sp][c] / tot - ratios[sp]) * 100.0
            for c, tot in total_cls_boxes.items()
            if tot > 0
            for sp in splits_order
        )
        idev = sum(abs(imgs[sp] / total_images - ratios[sp]) * 100.0 for sp in splits_order)
        return cdev, idev

    # --- 4) 枚举 `enum_groups` 全部 `3^k` 分配，字典序求最优 ---
    k = len(enum_groups)
    n_eval = n_feasible = 0
    best_key: tuple[int, int, int, float, float, int] | None = None
    best_combo: tuple[int, ...] | None = None
    best_cls: dict[str, Counter[int]] = {}
    best_assign: dict[int, str] = {}
    search_complete = True
    for combo in itertools.product(range(3), repeat=k):
        if time.monotonic() >= deadline:
            search_complete = False
            break
        n_eval += 1
        m_occl = [0, 0, 0]
        for i, sp_idx in enumerate(combo):
            m_occl[sp_idx] += enum_groups[i].cls_boxes.get(3, 0)
        # occluded 可行性预检：val/test 各需 ≥min_occl 框（含单图池兜底）
        if min_occl > 0:
            need_v = max(0, min_occl - m_occl[1])
            need_t = max(0, min_occl - m_occl[2])
            if need_v + need_t > occl_in_singles:
                continue
        n_feasible += 1
        imgs = dict(base_imgs)
        cls: dict[str, Counter[int]] = {s: Counter(base_cls[s]) for s in splits_order}
        out_assign: dict[int, str] = {}
        for i, sp_idx in enumerate(combo):
            sp = splits_order[sp_idx]
            g = enum_groups[i]
            out_assign[g.gid] = sp
            imgs[sp] += g.size
            for cid, cnt in g.cls_boxes.items():
                cls[sp][cid] += cnt
        try:
            _greedy_fill(imgs, cls, out_assign)
        except TimeoutError:
            search_complete = False
            break
        empty_splits = sum(1 for sp in splits_order if imgs[sp] == 0)
        missing_cells = sum(
            1 for c in present_classes for sp in splits_order if cls[sp].get(c, 0) == 0
        )
        hard_ok = (
            empty_splits == 0
            and missing_cells == 0
            and (
                min_occl == 0
                or (cls["val"].get(3, 0) >= min_occl and cls["test"].get(3, 0) >= min_occl)
            )
        )
        cdev, idev = _deviation(cls, imgs)
        tie = cls["test"].get(3, 0) - cls["val"].get(3, 0)
        key = (
            empty_splits,
            missing_cells,
            0 if hard_ok else 1,
            round(cdev, 4),
            round(idev, 4),
            -tie,
        )
        if best_key is None or key < best_key:
            best_key, best_combo, best_cls, best_assign = (
                key,
                combo,
                cls,
                out_assign,
            )

    solver_info: dict[str, Any] | None = None
    if best_key is None or best_key[2] != 0:
        check_deadline()
        assignment, solver_info = _solve_hard_constraints(
            [
                (g.gid, g.size, g.cls_boxes)
                for g in sorted(eligible_groups, key=lambda g: g.tie_key)
            ],
            base_imgs,
            base_cls,
            present_classes,
            min_occl,
            deadline,
        )
        if set(assignment) != {g.gid for g in eligible_groups} or any(
            sp not in splits_order for sp in assignment.values()
        ):
            raise RuntimeError("硬约束求解器返回不完整或非法分配")
        imgs = dict(base_imgs)
        cls = {sp: Counter(base_cls[sp]) for sp in splits_order}
        for group in eligible_groups:
            sp = assignment[group.gid]
            imgs[sp] += group.size
            cls[sp].update(group.cls_boxes)
        if (
            any(imgs[sp] == 0 for sp in splits_order)
            or any(cls[sp][cid] == 0 for sp in splits_order for cid in present_classes)
            or (min_occl and any(cls[sp][3] < min_occl for sp in ("val", "test")))
        ):
            raise RuntimeError("硬约束求解器返回的分配未通过独立整数校验")
        cdev, idev = _deviation(cls, imgs)
        best_key = (0, 0, 0, round(cdev, 4), round(idev, 4), cls["val"][3] - cls["test"][3])
        best_combo = tuple(splits_order.index(assignment[g.gid]) for g in enum_groups)
        best_cls, best_assign = cls, assignment

    if best_combo is None or best_key is None:
        raise RuntimeError("分层切分搜索未找到满足硬约束的分配")

    if best_key[2] != 0:
        raise RuntimeError(
            f"分层切分搜索未找到满足硬约束的分配: empty_splits={best_key[0]}, "
            f"missing_class_cells={best_key[1]}, occluded_min_per_split={min_occl}"
        )

    if set(best_assign) != {g.gid for g in eligible_groups} or any(
        sp not in splits_order for sp in best_assign.values()
    ):
        raise RuntimeError("切分返回不完整或非法分配")
    verified_imgs = dict(base_imgs)
    verified_cls = {sp: Counter(base_cls[sp]) for sp in splits_order}
    for group in eligible_groups:
        sp = best_assign[group.gid]
        verified_imgs[sp] += group.size
        verified_cls[sp].update(group.cls_boxes)
    if (
        any(verified_imgs[sp] == 0 for sp in splits_order)
        or any(verified_cls[sp][cid] == 0 for sp in splits_order for cid in present_classes)
        or (min_occl and any(verified_cls[sp][3] < min_occl for sp in ("val", "test")))
    ):
        raise RuntimeError("切分分配未通过独立整数校验")
    elapsed = time.monotonic() - started
    if elapsed >= search_budget_seconds:
        search_complete = False

    # --- 5) 应用已验证分配 ---
    for g in groups:
        sp = "train" if not g.val_test_eligible else best_assign.get(g.gid, "train")
        for m in g.members:
            m.split = sp

    # --- 6) 上报切分目标信息 ---
    split_assignment: dict[str, Any] = {
        enum_groups[i].members[0].group_key: splits_order[combo_i]
        for i, combo_i in enumerate(best_combo)
    }
    split_assignment["_single_groups"] = {
        "train": sum(1 for g in single_groups if best_assign.get(g.gid) == "train"),
        "val": sum(1 for g in single_groups if best_assign.get(g.gid) == "val"),
        "test": sum(1 for g in single_groups if best_assign.get(g.gid) == "test"),
    }
    return {
        "split_assignment": split_assignment,
        "objective": {
            "method": "group+single lexicographic stratified bin-packing",
            "targets": {"train": train_ratio, "val": val_ratio, "test": test_ratio},
            "hard_constraints": {
                "all_present_classes_nonzero_in_each_split": True,
                "occluded_min_per_split": min_occl,
            },
            "result": {
                "hard_ok": bool(best_key is not None and best_key[2] == 0),
                "empty_splits": best_key[0] if best_key else None,
                "missing_class_cells": best_key[1] if best_key else None,
                "class_box_deviation_pp": best_key[3] if best_key else None,
                "image_deviation_pp": best_key[4] if best_key else None,
                "occluded_boxes_val": best_cls["val"].get(3, 0),
                "occluded_boxes_test": best_cls["test"].get(3, 0),
                "combos_evaluated": n_eval,
                "combos_feasible": n_feasible,
                "fallback_combos_evaluated": 0,
                "hard_constraint_solver": solver_info,
                "enumeration_complete": search_complete,
                "search_budget_seconds": search_budget_seconds,
                "deadline_kind": "cooperative",
                "proportion_objective_optimal": False,
            },
        },
    }
