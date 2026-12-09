"""Synthetic in-memory coverage of the residual hard-constraint solver."""

import builtins
import itertools
import random
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import numpy as np
import pytest

from tomori.vision.dataset_prep import splits
from tomori.vision.dataset_prep.models import _ImageSample

optimize = pytest.importorskip(
    "scipy.optimize", reason="requires the vision extra with SciPy"
)


def _sample(name: str, classes: list[int]) -> _ImageSample:
    return _ImageSample(
        sample_id=name,
        source_name="synthetic",
        image_path=Path(name),
        label_path=None,
        video_id=None,
        rf_orig_stem=None,
        source_split_hint="train",
        is_preaugmented=False,
        val_test_eligible=True,
        group_key=name,
        upright_width=10,
        upright_height=10,
        exif_orientation=1,
        boxes=[(cid, 0.5, 0.5, 0.2, 0.2) for cid in classes],
        phash64=0,
        content_sha256=name,
    )


def _items() -> list[_ImageSample]:
    classes = [[2], [0, 2], [2, 1], [1, 0], [2], [1], [2, 0], [], [], [], []]
    return [_sample(str(i), c) for i, c in enumerate(classes)]


def _split(items: list[_ImageSample]) -> dict[str, Any]:
    return splits._assign_group_splits(
        items,
        train_ratio=0.6,
        val_ratio=0.2,
        test_ratio=0.2,
        seed=42,
        allow_small_groups=True,
        forbid_preaug_in_val_test=True,
        enumeration_limit=0,
    )


def _solve(
    classes: list[list[int]],
    *,
    base: Counter[int] | None = None,
    min_occl: int = 0,
) -> tuple[dict[int, str], dict[str, Any]]:
    return splits._solve_hard_constraints(
        [(i, 1, Counter(c)) for i, c in enumerate(classes)],
        {"train": int(base is not None), "val": 0, "test": 0},
        {"train": Counter(base), "val": Counter(), "test": Counter()},
        {cid for c in classes for cid in c} | set(base or {}),
        min_occl,
    )


def test_eleven_group_witness_succeeds_and_repeats() -> None:
    first, second = _items(), _items()
    info = _split(first)
    _split(second)
    assert [s.split for s in first] == [s.split for s in second]
    for sp in ("train", "val", "test"):
        assert {box[0] for s in first if s.split == sp for box in s.boxes} == {0, 1, 2}
    result = info["objective"]["result"]
    assert result["hard_ok"]
    assert result["fallback_combos_evaluated"] == 0
    solver = result["hard_constraint_solver"]
    assert solver["status"] in {"FEASIBLE", "FEASIBLE_LIMIT"}
    assert solver["version"]
    assert 0 < solver["time_limit"] <= 30.0
    assert solver["node_limit"] == 100_000
    assert solver["proportion_objective_optimal"] is False


def test_residual_solver_keeps_multisample_lineage_groups_together() -> None:
    first = _items()
    copies = [
        _sample(f"copy_{item.sample_id}", [box[0] for box in item.boxes])
        for item in first
    ]
    for item, copy in zip(first, copies, strict=True):
        item.video_id = copy.video_id = f"video_{item.sample_id}"
    info = _split([*first, *copies])
    assert info["objective"]["result"]["hard_constraint_solver"] is not None
    assert all(
        item.split == copy.split for item, copy in zip(first, copies, strict=True)
    )
    for sp in ("train", "val", "test"):
        assert {box[0] for item in first if item.split == sp for box in item.boxes} == {
            0,
            1,
            2,
        }


def test_all_groups_locked_reports_infeasible() -> None:
    items = [_sample("locked", [0])]
    items[0].val_test_eligible = False
    with pytest.raises(RuntimeError, match="HiGHS 报告无解"):
        _split(items)
    assert items[0].split == ""


@pytest.mark.parametrize(("occluded_total", "expected_min"), [(5, 0), (6, 3)])
def test_occluded_threshold_at_production_entry(
    monkeypatch: pytest.MonkeyPatch, occluded_total: int, expected_min: int
) -> None:
    items = _items()
    for i in range(occluded_total):
        items[i].boxes.append((3, 0.5, 0.5, 0.2, 0.2))
    actual = splits._solve_hard_constraints
    seen: list[int] = []

    def observe(*args: Any) -> Any:
        seen.append(args[4])
        return actual(*args)

    monkeypatch.setattr(splits, "_solve_hard_constraints", observe)
    kwargs: dict[str, Any] = {
        "train_ratio": 0.6,
        "val_ratio": 0.2,
        "test_ratio": 0.2,
        "seed": 42,
        "allow_small_groups": True,
        "forbid_preaug_in_val_test": True,
        "enumeration_limit": 0,
        "occluded_min_per_split": 3,
    }
    if expected_min:
        for item in items:
            item.split = "previous"
        with pytest.raises(RuntimeError, match="INFEASIBLE"):
            splits._assign_group_splits(items, **kwargs)
        assert seen == [expected_min]
        assert all(item.split == "previous" for item in items)
        return
    result = splits._assign_group_splits(items, **kwargs)
    assert (
        result["objective"]["hard_constraints"]["occluded_min_per_split"]
        == expected_min
    )
    for sp in ("train", "val", "test"):
        assert {box[0] for item in items if item.split == sp for box in item.boxes} == {
            0,
            1,
            2,
            3,
        }
    for sp in ("val", "test"):
        assert (
            sum(box[0] == 3 for item in items if item.split == sp for box in item.boxes)
            >= expected_min
        )
    if seen:
        assert seen == [expected_min]


@pytest.mark.parametrize("budget", [0.0, -1.0, float("inf"), float("nan")])
def test_invalid_search_budget(budget: float) -> None:
    with pytest.raises(ValueError, match="有限正数"):
        splits._assign_group_splits(
            _items(),
            train_ratio=0.6,
            val_ratio=0.2,
            test_ratio=0.2,
            seed=42,
            allow_small_groups=True,
            forbid_preaug_in_val_test=True,
            search_budget_seconds=budget,
        )


def test_budget_expires_during_preprocessing_without_mutation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(time, "monotonic", Mock(side_effect=[0.0, 31.0]))
    items = _items()
    for item in items:
        item.split = "previous"
    with pytest.raises(TimeoutError, match="UNKNOWN"):
        _split(items)
    assert all(item.split == "previous" for item in items)


def test_budget_expired_during_model_construction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    solver = Mock()
    monkeypatch.setattr(optimize, "milp", solver)
    rows_seen = 0

    def clock() -> float:
        nonlocal rows_seen
        frame = sys._getframe(1)
        if (
            frame.f_code.co_name == "check_deadline"
            and frame.f_back is not None
            and frame.f_back.f_code.co_name == "add_row"
        ):
            rows_seen += 1
            if rows_seen == 2:
                return 31.0
        return 0.0

    monkeypatch.setattr(time, "monotonic", clock)
    with pytest.raises(RuntimeError, match="UNKNOWN"):
        _solve([[0], [0], [0]])
    assert rows_seen == 2
    solver.assert_not_called()


def test_budget_remaining_is_passed_to_solver(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(time, "monotonic", lambda: 4.0)
    solver = Mock(
        return_value=optimize.OptimizeResult(status=1, x=None, message="limit")
    )
    monkeypatch.setattr(optimize, "milp", solver)
    with pytest.raises(RuntimeError, match="UNKNOWN"):
        splits._solve_hard_constraints(
            [(i, 1, Counter({0: 1})) for i in range(3)],
            dict.fromkeys(("train", "val", "test"), 0),
            {sp: Counter() for sp in ("train", "val", "test")},
            {0},
            0,
            10.0,
        )
    assert solver.call_args.kwargs["options"]["time_limit"] == 6.0


def test_deadline_returns_previously_validated_best(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    greedy_checks = 0

    def clock() -> float:
        nonlocal greedy_checks
        frame = sys._getframe(1)
        if (
            frame.f_code.co_name == "check_deadline"
            and frame.f_back is not None
            and frame.f_back.f_code.co_name == "_greedy_fill"
        ):
            greedy_checks += 1
            if greedy_checks == 4:
                return 31.0
        return 0.0

    monkeypatch.setattr(time, "monotonic", clock)
    samples = [_sample(str(i), [0]) for i in range(5)]
    samples[0].video_id = samples[1].video_id = "shared"
    result = splits._assign_group_splits(
        samples,
        train_ratio=0.6,
        val_ratio=0.2,
        test_ratio=0.2,
        seed=42,
        allow_small_groups=True,
        forbid_preaug_in_val_test=True,
        enumeration_limit=1,
    )
    report = result["objective"]["result"]
    assert greedy_checks == 4
    assert report["combos_evaluated"] == 2
    assert report["enumeration_complete"] is False
    assert report["proportion_objective_optimal"] is False
    assert samples[0].split == samples[1].split
    for sp in ("train", "val", "test"):
        assert any(s.split == sp and s.boxes for s in samples)


def test_existing_success_does_not_call_solver(monkeypatch: pytest.MonkeyPatch) -> None:
    solve = Mock(side_effect=AssertionError("unexpected solver invocation"))
    monkeypatch.setattr(splits, "_solve_hard_constraints", solve)
    info = _split([_sample(str(i), [0]) for i in range(3)])
    assert info["objective"]["result"]["hard_constraint_solver"] is None
    solve.assert_not_called()


def test_solver_respects_locked_counts_and_occluded_minimum() -> None:
    classes = [[0, 3, 3], [0, 3, 3], [], []]
    assignment, _ = _solve(classes, base=Counter({0: 1, 3: 1}), min_occl=2)
    for sp in ("val", "test"):
        counts = Counter(
            cid for i, c in enumerate(classes) if assignment[i] == sp for cid in c
        )
        assert counts[0] >= 1
        assert counts[3] >= 2
    with pytest.raises(RuntimeError, match="INFEASIBLE"):
        _solve(classes, base=Counter({0: 1}), min_occl=2)


def test_native_highs_model_error_is_not_reported_as_infeasible() -> None:
    # The row sum fits in a double, but HiGHS rejects the individual coefficients.
    count = 2**52
    with pytest.raises(RuntimeError, match=r"求解错误: status=\d+, .*Model error"):
        splits._solve_hard_constraints(
            [(0, 1, Counter({3: count})), (1, 1, Counter({3: count}))],
            {"train": 1, "val": 0, "test": 0},
            {"train": Counter({3: 1}), "val": Counter(), "test": Counter()},
            {3},
            count,
        )


def test_infeasible_preserves_samples() -> None:
    items = [_sample(str(i), [0] if i < 2 else []) for i in range(11)]
    with pytest.raises(RuntimeError, match="HiGHS 报告无解.*INFEASIBLE"):
        _split(items)
    assert all(s.split == "" for s in items)


@pytest.mark.parametrize("status", [1, 3, 4])
def test_solver_failure_status_preserves_samples(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    solver = Mock(
        return_value=optimize.OptimizeResult(status=status, x=None, message="synthetic")
    )
    monkeypatch.setattr(optimize, "milp", solver)
    items = _items()
    for item in items:
        item.split = "previous"
    with pytest.raises(
        RuntimeError, match="UNKNOWN" if status == 1 else f"status={status}"
    ):
        _split(items)
    assert all(s.split == "previous" for s in items)
    options = solver.call_args.kwargs["options"]
    assert 0 < options["time_limit"] <= 30.0
    assert options["node_limit"] == 100_000


def test_limited_solver_with_valid_incumbent_is_accepted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    solve = optimize.milp

    def limited(*args: Any, **kwargs: Any) -> Any:
        result = solve(*args, **kwargs)
        assert result.status == 0
        result.status = 1
        result.success = False
        return result

    monkeypatch.setattr(optimize, "milp", limited)
    info = _split(_items())
    assert (
        info["objective"]["result"]["hard_constraint_solver"]["status"]
        == "FEASIBLE_LIMIT"
    )


@pytest.mark.parametrize("status", [0, 1])
@pytest.mark.parametrize(
    "values", [None, [float("nan")] * 33, [0.5] * 33, [2.0] * 33, [0.0], [0.0] * 33]
)
def test_invalid_incumbents_do_not_mutate_samples(
    monkeypatch: pytest.MonkeyPatch, status: int, values: list[float] | None
) -> None:
    result = optimize.OptimizeResult(
        status=status, x=None if values is None else np.array(values)
    )
    monkeypatch.setattr(optimize, "milp", Mock(return_value=result))
    items = _items()
    with pytest.raises(RuntimeError, match="UNKNOWN|非法整数候选|Python 整数校验"):
        _split(items)
    assert all(s.split == "" for s in items)


def test_missing_dependency_is_explicit_and_preserves_samples(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = builtins.__import__

    def import_without_solver(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "scipy":
            raise ModuleNotFoundError("synthetic missing dependency")
        return original(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", import_without_solver)
    items = _items()
    with pytest.raises(RuntimeError, match="依赖 SciPy 不可用"):
        _split(items)
    assert all(s.split == "" for s in items)


@pytest.mark.parametrize(
    "assignment",
    [{}, dict.fromkeys(range(11), "invalid"), dict.fromkeys(range(11), "train")],
)
def test_revalidates_assignment_before_mutation(
    monkeypatch: pytest.MonkeyPatch, assignment: dict[int, str]
) -> None:
    monkeypatch.setattr(
        splits, "_solve_hard_constraints", lambda *args: (assignment, {})
    )
    items = _items()
    with pytest.raises(RuntimeError, match="非法分配|整数校验"):
        _split(items)
    assert all(s.split == "" for s in items)


@pytest.mark.parametrize("count", [-1, 0.5, True])
def test_non_integer_or_negative_counts_rejected(count: Any) -> None:
    with pytest.raises(ValueError, match="非负整数"):
        splits._solve_hard_constraints(
            [(0, 1, Counter({3: count}))],
            {"train": 0, "val": 0, "test": 0},
            {sp: Counter() for sp in ("train", "val", "test")},
            {3},
            1,
        )


def test_exact_integer_matrix_boundary_and_overflow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    limit = 2**52
    solver = Mock(
        return_value=optimize.OptimizeResult(status=0, x=np.array([0, 1, 0, 0, 0, 1]))
    )
    monkeypatch.setattr(optimize, "milp", solver)
    assignment, _ = splits._solve_hard_constraints(
        [(0, 1, Counter({3: limit})), (1, 1, Counter({3: limit}))],
        {"train": 1, "val": 0, "test": 0},
        {"train": Counter({3: 1}), "val": Counter(), "test": Counter()},
        {3},
        limit,
    )
    assert assignment == {0: "val", 1: "test"}
    constraint = solver.call_args.kwargs["constraints"]
    assert constraint.A.sum(axis=1).max() == 2**53
    solver.reset_mock()
    with pytest.raises(ValueError, match=r"2\*\*53"):
        splits._solve_hard_constraints(
            [(0, 1, Counter({3: limit + 1})), (1, 1, Counter({3: limit + 1}))],
            {"train": 1, "val": 0, "test": 0},
            {"train": Counter({3: 1}), "val": Counter(), "test": Counter()},
            {3},
            limit + 1,
        )
    solver.assert_not_called()


def test_huge_counts_are_capped_before_double_conversion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    solve = optimize.milp

    def bounded(*args: Any, **kwargs: Any) -> Any:
        matrix = kwargs["constraints"].A
        assert matrix.data.max() <= 2
        return solve(*args, **kwargs)

    monkeypatch.setattr(optimize, "milp", bounded)
    assignment, _ = splits._solve_hard_constraints(
        [(0, 1, Counter({3: 10**100})), (1, 1, Counter({3: 10**100}))],
        {"train": 1, "val": 0, "test": 0},
        {"train": Counter({3: 1}), "val": Counter(), "test": Counter()},
        {3},
        2,
    )
    assert set(assignment.values()) == {"val", "test"}


def _oracle_valid(
    classes: list[list[int]],
    candidate: tuple[int, ...],
    base: Counter[int] | None,
    minimum: int,
) -> bool:
    counts = [Counter(base), Counter(), Counter()]
    images = [int(base is not None), 0, 0]
    for group, split_idx in zip(classes, candidate, strict=True):
        counts[split_idx].update(group)
        images[split_idx] += 1
    present = {cid for group in classes for cid in group} | set(base or {})
    return (
        all(images)
        and all(count[cid] > 0 for count in counts for cid in present)
        and all(counts[sp][3] >= minimum for sp in (1, 2))
    )


def test_small_synthetic_instances_match_independent_exhaustive_oracle() -> None:
    rng = random.Random(164)
    feasible = infeasible = 0
    for _ in range(40):
        classes = [
            [cid for cid in range(4) for _ in range(rng.randrange(3))]
            for _ in range(rng.randrange(3, 8))
        ]
        base = (
            Counter({cid: rng.randrange(1, 3) for cid in range(4)})
            if rng.randrange(2)
            else None
        )
        minimum = rng.randrange(4)
        witness = next(
            (
                candidate
                for candidate in itertools.product(range(3), repeat=len(classes))
                if _oracle_valid(classes, candidate, base, minimum)
            ),
            None,
        )
        if witness is None:
            infeasible += 1
            with pytest.raises(RuntimeError, match="INFEASIBLE"):
                _solve(classes, base=base, min_occl=minimum)
        else:
            feasible += 1
            assignment, _ = _solve(classes, base=base, min_occl=minimum)
            assert set(assignment) == set(range(len(classes)))
            candidate = tuple(
                ("train", "val", "test").index(assignment[i])
                for i in range(len(classes))
            )
            assert _oracle_valid(classes, candidate, base, minimum)
    assert feasible > 0
    assert infeasible > 0
