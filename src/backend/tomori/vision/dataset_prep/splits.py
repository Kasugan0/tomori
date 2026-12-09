"""Assign dataset lineage groups to train, validation, and test splits."""

from __future__ import annotations

import math
import time
from collections import Counter
from typing import Any, Final

from tomori.vision.dataset_prep.lineage import (
    _SPLIT_NAMES,
    _Group,
    _group_samples,
    _locked_counts,
    _search_pools,
)
from tomori.vision.dataset_prep.models import _ImageSample
from tomori.vision.dataset_prep.stratification import (
    _enumerate_splits,
    _score_candidate,
)

# 多图组枚举限制为 3^12 种分配。
_SPLIT_ENUM_LIMIT: Final[int] = 12
# 仅当全库达到阈值的两倍时，才要求 val/test 各达到该阈值。
_OCCLUDED_MIN_PER_SPLIT: Final[int] = 30


def _validate_assignment(
    assignment: dict[int, str],
    eligible_groups: list[_Group],
    base_imgs: dict[str, int],
    base_cls: dict[str, Counter[int]],
    present_classes: set[int],
    min_occl: int,
    *,
    from_solver: bool = False,
) -> tuple[dict[str, int], dict[str, Counter[int]]]:
    """Recount an assignment independently before updating any samples."""
    if set(assignment) != {g.gid for g in eligible_groups} or any(
        sp not in _SPLIT_NAMES for sp in assignment.values()
    ):
        source = "硬约束求解器" if from_solver else "切分"
        raise RuntimeError(f"{source}返回不完整或非法分配")
    imgs = dict(base_imgs)
    cls = {sp: Counter(base_cls[sp]) for sp in _SPLIT_NAMES}
    for group in eligible_groups:
        sp = assignment[group.gid]
        imgs[sp] += group.size
        cls[sp].update(group.cls_boxes)
    if (
        any(imgs[sp] == 0 for sp in _SPLIT_NAMES)
        or any(cls[sp][cid] == 0 for sp in _SPLIT_NAMES for cid in present_classes)
        or (min_occl and any(cls[sp][3] < min_occl for sp in ("val", "test")))
    ):
        source = "硬约束求解器返回的分配" if from_solver else "切分分配"
        raise RuntimeError(f"{source}未通过独立整数校验")
    return imgs, cls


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
    """Assign intact lineage groups and return split metadata for the prep manifest.

    Require each present class in each split and apply the conditional occluded
    minimum. Rank feasible heuristic assignments by class deviation, image
    deviation, and then the number of occluded boxes in test relative to val.
    Update samples only after the assignment passes independent validation.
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
    if not samples:
        raise ValueError("清洗后无任何有效样本，无法切分")

    groups, total_cls_boxes = _group_samples(
        samples,
        seed=seed,
        forbid_preaug_in_val_test=forbid_preaug_in_val_test,
        check_deadline=check_deadline,
    )
    eligible_groups = [g for g in groups if g.val_test_eligible]
    if len(groups) < 3 and not allow_small_groups:
        raise ValueError(
            f"独立防泄漏分组仅 {len(groups)} 个（< 3），"
            f"无法同时保证 train/val/test 非空"
        )
    if len(eligible_groups) < 2 and not allow_small_groups:
        raise ValueError(
            f"可用于 val/test 的非增广独立分组仅 {len(eligible_groups)} 个（< 2），"
            "无法保证 val/test 纯净非空"
        )

    ratios = {"train": train_ratio, "val": val_ratio, "test": test_ratio}
    present_classes = set(total_cls_boxes)
    min_occl = (
        occluded_min_per_split
        if total_cls_boxes[3] >= 2 * occluded_min_per_split
        else 0
    )
    base_imgs, base_cls = _locked_counts(groups)
    enum_groups, single_groups = _search_pools(
        eligible_groups, total_cls_boxes, enumeration_limit
    )
    search = _enumerate_splits(
        enum_groups,
        single_groups,
        base_imgs,
        base_cls,
        ratios=ratios,
        total_images=len(samples),
        total_cls_boxes=total_cls_boxes,
        present_classes=present_classes,
        min_occl=min_occl,
        deadline=deadline,
        check_deadline=check_deadline,
    )

    best = search.best
    solver_info = None
    if best is None or not best.hard_ok:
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
        imgs, cls = _validate_assignment(
            assignment,
            eligible_groups,
            base_imgs,
            base_cls,
            present_classes,
            min_occl,
            from_solver=True,
        )
        best = _score_candidate(
            tuple(_SPLIT_NAMES.index(assignment[g.gid]) for g in enum_groups),
            assignment,
            imgs,
            cls,
            ratios=ratios,
            total_images=len(samples),
            total_cls_boxes=total_cls_boxes,
            present_classes=present_classes,
            min_occl=min_occl,
        )
    else:
        _validate_assignment(
            best.assignment,
            eligible_groups,
            base_imgs,
            base_cls,
            present_classes,
            min_occl,
        )
    elapsed = time.monotonic() - started

    for group in groups:
        sp = best.assignment[group.gid] if group.val_test_eligible else "train"
        for member in group.members:
            member.split = sp

    split_assignment: dict[str, Any] = {
        g.members[0].group_key: _SPLIT_NAMES[sp_idx]
        for g, sp_idx in zip(enum_groups, best.combo, strict=True)
    }
    split_assignment["_single_groups"] = {
        sp: sum(1 for g in single_groups if best.assignment[g.gid] == sp)
        for sp in _SPLIT_NAMES
    }
    return {
        "split_assignment": split_assignment,
        "objective": {
            "method": "group+single lexicographic stratified bin-packing",
            "targets": ratios,
            "hard_constraints": {
                "all_present_classes_nonzero_in_each_split": True,
                "occluded_min_per_split": min_occl,
            },
            "result": {
                "hard_ok": best.hard_ok,
                "empty_splits": best.key[0],
                "missing_class_cells": best.key[1],
                "class_box_deviation_pp": best.key[3],
                "image_deviation_pp": best.key[4],
                "occluded_boxes_val": best.cls["val"][3],
                "occluded_boxes_test": best.cls["test"][3],
                "combos_evaluated": search.evaluated,
                "combos_feasible": search.feasible,
                "fallback_combos_evaluated": 0,
                "hard_constraint_solver": solver_info,
                "enumeration_complete": search.complete
                and elapsed < search_budget_seconds,
                "search_budget_seconds": search_budget_seconds,
                "deadline_kind": "cooperative",
                "proportion_objective_optimal": False,
            },
        },
    }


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

    def add_row(
        coefficients: dict[int, int], minimum: int, maximum: int | None = None
    ) -> None:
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
                    {
                        3 * idx + sp_idx: 1
                        for idx, (_, _, boxes) in enumerate(groups)
                        if boxes[cid]
                    },
                    1,
                )
        need = max(0, min_occl - base_cls[sp][3]) if sp != "train" else 0
        if need:
            # Truncating a nonnegative contribution at the required total
            # preserves feasibility.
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
    # SciPy requires at least one variable, including when every group
    # is locked to train.
    num_vars = max(1, 3 * len(groups))
    matrix = csc_matrix(
        (data, (row_indices, columns)), shape=(len(rows), num_vars), dtype=float
    )
    objective = np.zeros(num_vars)
    integrality = np.ones(num_vars)
    bounds = Bounds(
        np.zeros(num_vars), np.ones(num_vars) if groups else np.zeros(num_vars)
    )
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
        raise RuntimeError(
            "分层切分硬约束由 HiGHS 报告无解 (INFEASIBLE)，非形式化无解证明"
        )
    if result.status == 1 and result.x is None:
        raise RuntimeError("分层切分硬约束在求解预算内未确定 (UNKNOWN)")
    if result.status not in (0, 1):
        raise RuntimeError(
            f"分层切分硬约束求解错误: status={result.status}, {result.message}"
        )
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
        not minimum
        <= sum(value * rounded[col] for col, value in row.items())
        <= maximum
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
