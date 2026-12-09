"""Synthetic regression tests for EDA report publication."""

import importlib.util
import json
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest


def _load_eda() -> ModuleType:
    path = Path(__file__).parents[2] / "src/backend/tomori/vision/eda.py"
    spec = importlib.util.spec_from_file_location("synthetic_eda", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


eda = _load_eda()


def test_publication_and_cli_paths(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = tmp_path / "input"
    source.mkdir()
    out = tmp_path / "out"
    assert eda.main(["--source", f"synthetic={source}", "--output-dir", str(out)]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["publication"]["json_path"] == str(out / "dataset_eda.json")
    assert summary["publication"]["markdown_path"] == str(out / "dataset-eda-report.md")
    assert (
        json.loads((out / "dataset_eda.json").read_text())["datasets"][0]["name"]
        == "synthetic"
    )
    assert "## synthetic" in (out / "dataset-eda-report.md").read_text()


@pytest.mark.parametrize("kind", ["empty", "nonempty", "file", "symlink", "dangling"])
def test_existing_destination_is_never_overwritten(tmp_path: Path, kind: str) -> None:
    out = tmp_path / "out"
    if kind in {"empty", "nonempty"}:
        out.mkdir()
        if kind == "nonempty":
            (out / "keep").write_text("original")
    elif kind == "file":
        out.write_text("original")
    else:
        target = tmp_path / "target"
        if kind == "symlink":
            target.mkdir()
        out.symlink_to(target, target_is_directory=True)
    with pytest.raises(FileExistsError):
        eda.run_eda([], output_dir=out)
    assert out.is_symlink() if kind in {"symlink", "dangling"} else out.exists()
    if kind == "file":
        assert out.read_text() == "original"
    if kind == "nonempty":
        assert (out / "keep").read_text() == "original"


def test_competing_publishers_never_overwrite_empty_race_target(tmp_path: Path) -> None:
    barrier = threading.Barrier(2)
    out = tmp_path / "out"

    def publish(name: str) -> str:
        barrier.wait(timeout=5)
        try:
            eda.run_eda([(name, tmp_path / name)], output_dir=out)
            return name
        except FileExistsError:
            return "exists"

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(publish, name) for name in ("alpha", "beta")]
        results = [future.result(timeout=10) for future in futures]
    winners = [name for name in results if name != "exists"]
    assert len(winners) == 1
    assert (
        json.loads((out / "dataset_eda.json").read_text())["datasets"][0]["name"]
        == winners[0]
    )
    assert f"## {winners[0]}" in (out / "dataset-eda-report.md").read_text()


def test_racing_empty_destination_survives_commit(
    tmp_path: Path, monkeypatch: Any
) -> None:
    out = tmp_path / "out"
    original = eda._rename_noreplace

    def race(stage: Path, target: Path) -> None:
        target.mkdir()
        original(stage, target)

    monkeypatch.setattr(eda, "_rename_noreplace", race)
    with pytest.raises(FileExistsError):
        eda.run_eda([], output_dir=out)
    assert out.is_dir() and list(out.iterdir()) == []


def test_interrupted_after_real_rename_preserves_published_reports(
    tmp_path: Path, monkeypatch: Any
) -> None:
    out = tmp_path / "out"
    original = eda._rename_noreplace

    def interrupt(stage: Path, target: Path) -> None:
        original(stage, target)
        raise KeyboardInterrupt("after commit")

    monkeypatch.setattr(eda, "_rename_noreplace", interrupt)
    with pytest.raises(KeyboardInterrupt) as exc:
        eda.run_eda([], output_dir=out)
    assert "发布状态可能已改变" in " ".join(exc.value.__notes__)
    assert json.loads((out / "dataset_eda.json").read_text())["datasets"] == []
    assert (out / "dataset-eda-report.md").is_file()


def test_parent_fsync_failure_preserves_published_reports(
    tmp_path: Path, monkeypatch: Any
) -> None:
    out = tmp_path / "out"
    original = eda._fsync_dir

    def fail_parent(path: Path) -> None:
        if path == tmp_path:
            raise OSError("parent fsync failed")
        original(path)

    monkeypatch.setattr(eda, "_fsync_dir", fail_parent)
    with pytest.raises(OSError, match="parent fsync failed"):
        eda.run_eda([], output_dir=out)
    assert (out / "dataset_eda.json").is_file()
    assert (out / "dataset-eda-report.md").is_file()


@pytest.mark.parametrize("filename", ["dataset_eda.json", "dataset-eda-report.md"])
def test_partial_write_is_cleaned_before_commit(
    tmp_path: Path, monkeypatch: Any, filename: str
) -> None:
    out = tmp_path / "out"
    original = eda._write_report

    def fail(path: Path, text: str) -> None:
        if path.name == filename:
            path.write_text("partial")
            raise OSError("write failure")
        original(path, text)

    monkeypatch.setattr(eda, "_write_report", fail)
    with pytest.raises(OSError, match="write failure"):
        eda.run_eda([], output_dir=out)
    assert not out.exists()
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    "content", [b"{bad", b"\xff", b"[]", b"{}x", b'{"splits": []}']
)
def test_bad_manifest_fails_before_publish(tmp_path: Path, content: bytes) -> None:
    source = tmp_path / "src"
    source.mkdir()
    (source / "prep_manifest.json").write_bytes(content)
    out = tmp_path / "out"
    with pytest.raises(ValueError, match="prep_manifest.json"):
        eda.run_eda([("bad", source)], output_dir=out)
    assert not out.exists()


def test_long_destination_name_uses_short_staging_prefix(tmp_path: Path) -> None:
    out = tmp_path / ("r" * 250)
    eda.run_eda([], output_dir=out)
    assert (out / "dataset_eda.json").is_file()
    assert (out / "dataset-eda-report.md").is_file()


def test_unreadable_manifest_fails_explicitly(tmp_path: Path, monkeypatch: Any) -> None:
    source = tmp_path / "src"
    source.mkdir()
    manifest = source / "prep_manifest.json"
    manifest.write_text("{}")
    original = Path.read_text

    def fail(path: Path, *args: Any, **kwargs: Any) -> str:
        if path == manifest:
            raise PermissionError("denied")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", fail)
    with pytest.raises(ValueError, match="读取 prep_manifest.json 失败"):
        eda.run_eda([("bad", source)], output_dir=tmp_path / "out")
