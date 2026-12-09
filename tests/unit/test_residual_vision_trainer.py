import json
import multiprocessing
import os
import shutil
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from tomori.vision import config, trainer


@pytest.fixture(autouse=True)
def preserve_yolo_autoinstall(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("YOLO_AUTOINSTALL", "test-original")


@pytest.fixture
def export_setup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> trainer.TrainConfig:
    weight = tmp_path / "original.pt"
    weight.write_bytes(b"original")

    class Model:
        def __init__(self, path: str) -> None:
            self.path = Path(path)

        def val(self, **kwargs: object) -> None:
            assert self.path.read_bytes() == b"original"

        def export(self, **kwargs: object) -> str:
            path = self.path.with_suffix(".onnx")
            path.write_bytes(b"onnx")
            return str(path)

    monkeypatch.setitem(sys.modules, "ultralytics", SimpleNamespace(YOLO=Model))
    monkeypatch.setattr(
        trainer, "validate_data_yaml", lambda _: ({}, [config.RAW_CLASSES[0]], 1)
    )
    monkeypatch.setattr(trainer, "_verify_exported_onnx", lambda *args, **kwargs: {})
    return trainer.TrainConfig(
        data_yaml=tmp_path / "data.yaml",
        project_dir=tmp_path / "runs",
        run_name="test",
        export_only=True,
        weights_override=weight,
    )


def test_publication_is_resolved_and_input_preserved(
    export_setup: trainer.TrainConfig,
) -> None:
    result = trainer.run_training_pipeline(export_setup)
    resolved = trainer.resolve_published_artifacts(
        export_setup.project_dir / "test.json"
    )
    assert result.best_pt == resolved.best_pt
    assert resolved.best_pt.read_bytes() == b"original"
    assert resolved.best_e2e_onnx.read_bytes() == b"onnx"
    metrics = json.loads(resolved.metrics_json.read_text())
    assert metrics["export_only"] is True
    assert metrics["base_model"] is None
    assert metrics["train_config"] is None
    assert metrics["early_stopping_diagnostics"] is None
    assert metrics["head_contract"]["early_stopping_head"] is None
    identity = metrics["weight_inputs"]
    assert identity == [
        {
            "role": "weights_override",
            "source_name": "original.pt",
            "sha256": trainer._sha256_file(resolved.best_pt),
            "verification": "unverified",
            "verification_scope": "file_identity_only",
        }
    ]
    assert export_setup.weights_override is not None
    assert export_setup.weights_override.read_bytes() == b"original"
    resolved.best_e2e_onnx.write_bytes(b"tampered")
    with pytest.raises(ValueError, match="摘要"):
        trainer.resolve_published_artifacts(export_setup.project_dir / "test.json")


def test_publish_failure_preserves_existing_files(
    export_setup: trainer.TrainConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    original_link = os.link

    def fail_link(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        if Path(dst).name == "test.json":
            raise OSError("publish failed")
        original_link(src, dst)

    monkeypatch.setattr(os, "link", fail_link)
    with pytest.raises(OSError, match="publish failed") as exc:
        trainer.run_training_pipeline(export_setup)
    assert not (export_setup.project_dir / "test.json").exists()
    bundles = list(export_setup.project_dir.glob(".vision-bundle-*"))
    assert len(bundles) == 1
    assert str(bundles[0]) in " ".join(exc.value.__notes__)
    assert export_setup.weights_override is not None
    assert export_setup.weights_override.read_bytes() == b"original"


def test_simultaneous_publication_has_one_winner(
    export_setup: trainer.TrainConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    barrier = threading.Barrier(2)
    original_link = os.link

    def racing_link(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        if Path(dst).name == "test.json":
            barrier.wait(timeout=10)
        original_link(src, dst)

    monkeypatch.setattr(os, "link", racing_link)

    def attempt() -> str:
        try:
            trainer.run_training_pipeline(export_setup)
            return "ok"
        except FileExistsError:
            return "exists"

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(lambda _: attempt(), range(2))) == ["exists", "ok"]
    assert (
        trainer.resolve_published_artifacts(
            export_setup.project_dir / "test.json"
        ).best_pt.read_bytes()
        == b"original"
    )
    assert len(list(export_setup.project_dir.glob(".vision-bundle-*"))) == 2


@pytest.mark.parametrize("value", [True, 1.5, "1", None])
def test_nc_rejects_non_integer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: object
) -> None:
    monkeypatch.setattr(
        trainer,
        "_load_yaml_dict",
        lambda _: {"names": [config.RAW_CLASSES[0]], "nc": value},
    )
    with pytest.raises(ValueError, match="整数"):
        trainer.validate_data_yaml(tmp_path / "data.yaml")


def test_nc_accepts_integer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        trainer,
        "_load_yaml_dict",
        lambda _: {"names": [config.RAW_CLASSES[0]], "nc": 1},
    )
    assert trainer.validate_data_yaml(tmp_path / "data.yaml")[1] == [
        config.RAW_CLASSES[0]
    ]


def test_cleanup_failure_preserves_original_error(
    export_setup: trainer.TrainConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail_verify(*args: object, **kwargs: object) -> None:
        raise ValueError("verification failed")

    def fail_cleanup(*args: object, **kwargs: object) -> None:
        raise OSError("cleanup failed")

    monkeypatch.setattr(trainer, "_run_training_staged", fail_verify)
    monkeypatch.setattr(fail_cleanup, "avoids_symlink_attacks", True, raising=False)
    monkeypatch.setattr(shutil, "rmtree", fail_cleanup)
    with pytest.raises(ValueError, match="verification failed") as exc:
        trainer.run_training_pipeline(export_setup)
    assert any("cleanup failed" in note for note in exc.value.__notes__)
    assert not (export_setup.project_dir / "test.json").exists()
    assert export_setup.weights_override is not None
    assert export_setup.weights_override.read_bytes() == b"original"


def test_processes_compete_at_single_commit(
    export_setup: trainer.TrainConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = multiprocessing.get_context("fork")
    barrier = ctx.Barrier(2)
    results = ctx.Queue()
    real_link = os.link

    def racing_link(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        if Path(dst).name == "test.json":
            barrier.wait(timeout=10)
        real_link(src, dst)

    def run() -> None:
        try:
            trainer.run_training_pipeline(export_setup)
            results.put("ok")
        except FileExistsError:
            results.put("exists")

    monkeypatch.setattr(os, "link", racing_link)
    processes = [ctx.Process(target=run) for _ in range(2)]
    for process in processes:
        process.start()
    for process in processes:
        process.join(timeout=15)
        if process.is_alive():
            process.terminate()
            process.join(timeout=5)
        assert process.exitcode == 0
    assert sorted([results.get(timeout=2), results.get(timeout=2)]) == ["exists", "ok"]
    assert trainer.resolve_published_artifacts(
        export_setup.project_dir / "test.json"
    ).best_pt.is_file()


def test_link_side_effect_then_interruption_retains_bundle(
    export_setup: trainer.TrainConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_link = os.link

    def interrupted(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        real_link(src, dst)
        if Path(dst).name == "test.json":
            Path(dst).unlink()
            raise KeyboardInterrupt("interrupted after link")

    monkeypatch.setattr(os, "link", interrupted)
    with pytest.raises(KeyboardInterrupt) as exc:
        trainer.run_training_pipeline(export_setup)
    bundles = list(export_setup.project_dir.glob(".vision-bundle-*"))
    assert len(bundles) == 1
    assert str(bundles[0]) in " ".join(exc.value.__notes__)
    assert (bundles[0] / "run" / "weights" / "best.pt").read_bytes() == b"original"


def test_replaced_bundle_is_not_removed(
    export_setup: trainer.TrainConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    def replace_bundle(
        cfg: trainer.TrainConfig, **kwargs: object
    ) -> trainer.TrainArtifacts:
        bundle = cfg.project_dir
        bundle.rename(bundle.with_name("saved-original"))
        bundle.mkdir()
        (bundle / "user-asset").write_bytes(b"do not delete")
        raise ValueError("failed")

    monkeypatch.setattr(trainer, "_run_training_staged", replace_bundle)
    with pytest.raises(ValueError, match="failed") as exc:
        trainer.run_training_pipeline(export_setup)
    bundles = list(export_setup.project_dir.glob(".vision-bundle-*"))
    assert len(bundles) == 1
    assert (bundles[0] / "user-asset").read_bytes() == b"do not delete"
    assert any("身份已改变" in note for note in exc.value.__notes__)


def test_export_only_accepts_existing_legacy_run(
    export_setup: trainer.TrainConfig,
) -> None:
    legacy_weights = export_setup.project_dir / "test" / "weights"
    legacy_weights.mkdir(parents=True)
    original = legacy_weights / "best.pt"
    original.write_bytes(b"original")
    cfg = replace(export_setup, weights_override=original)
    result = trainer.run_training_pipeline(cfg)
    assert original.read_bytes() == b"original"
    assert result.best_pt != original
    assert (
        trainer.resolve_published_artifacts(
            export_setup.project_dir / "test.json"
        ).best_pt
        == result.best_pt
    )


@pytest.mark.parametrize("kind", ["file", "directory", "dangling_symlink"])
def test_existing_entry_is_never_overwritten(
    export_setup: trainer.TrainConfig, kind: str
) -> None:
    export_setup.project_dir.mkdir()
    pointer = export_setup.project_dir / "test.json"
    if kind == "file":
        pointer.write_bytes(b"user asset")
    elif kind == "directory":
        pointer.mkdir()
    else:
        pointer.symlink_to(export_setup.project_dir / "missing")
    with pytest.raises(FileExistsError):
        trainer.run_training_pipeline(export_setup)
    if kind == "file":
        assert pointer.read_bytes() == b"user asset"
    elif kind == "directory":
        assert pointer.is_dir()
    else:
        assert pointer.is_symlink()
    assert export_setup.weights_override is not None
    assert export_setup.weights_override.read_bytes() == b"original"


def test_training_records_actual_input_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = tmp_path / "yolo26s.pt"
    base.write_bytes(b"synthetic base")
    consumed: list[Path] = []

    class Model:
        def __init__(self, path: str) -> None:
            self.path = Path(path)
            self.trainer: object = None

        def train(self, **kwargs: object) -> None:
            consumed.append(self.path)
            assert self.path != base
            assert self.path.read_bytes() == b"synthetic base"
            run = Path(str(kwargs["project"])) / str(kwargs["name"])
            weights = run / "weights"
            weights.mkdir(parents=True)
            best = weights / "best.pt"
            last = weights / "last.pt"
            best.write_bytes(b"trained")
            last.write_bytes(b"last")
            self.trainer = SimpleNamespace(save_dir=run, best=best, last=last, epoch=0)

        def val(self, **kwargs: object) -> None:
            return None

        def export(self, **kwargs: object) -> str:
            onnx = self.path.with_suffix(".onnx")
            onnx.write_bytes(b"onnx")
            return str(onnx)

    monkeypatch.setitem(sys.modules, "ultralytics", SimpleNamespace(YOLO=Model))
    monkeypatch.setattr(
        trainer, "validate_data_yaml", lambda _: ({}, [config.RAW_CLASSES[0]], 1)
    )
    monkeypatch.setattr(trainer, "_verify_exported_onnx", lambda *args, **kwargs: {})
    result = trainer.run_training_pipeline(
        trainer.TrainConfig(
            data_yaml=tmp_path / "data.yaml",
            base_model=base,
            project_dir=tmp_path / "runs",
        )
    )
    identity = json.loads(result.metrics_json.read_text())["weight_inputs"]
    assert identity == [
        {
            "role": "base_model",
            "source_name": "yolo26s.pt",
            "sha256": trainer._sha256_file(consumed[0]),
            "verification": "unverified",
            "verification_scope": "file_identity_only",
        }
    ]
    assert identity[0]["sha256"] == trainer._sha256_file(base)
    assert base.read_bytes() == b"synthetic base"


def test_resolver_rejects_escape(tmp_path: Path) -> None:
    pointer = tmp_path / "run.json"
    pointer.write_text(json.dumps({"version": 1, "bundle": "../outside"}))
    with pytest.raises(ValueError):
        trainer.resolve_published_artifacts(pointer)


def test_resolver_rejects_symlink_and_unknown_manifest_entries(
    export_setup: trainer.TrainConfig,
) -> None:
    trainer.run_training_pipeline(export_setup)
    pointer = export_setup.project_dir / "test.json"
    symlink = export_setup.project_dir / "linked.json"
    symlink.symlink_to(pointer)
    with pytest.raises(ValueError, match="普通文件"):
        trainer.resolve_published_artifacts(symlink)
    resolved = trainer.resolve_published_artifacts(pointer)
    resolved.sha256sums.write_text(f"{'0' * 64}  unexpected.txt\n")
    with pytest.raises(ValueError, match="非法"):
        trainer.resolve_published_artifacts(pointer)
