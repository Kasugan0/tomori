"""Safety checks for offline Compose backup recovery."""

from __future__ import annotations

import importlib.util
import io
import json
import subprocess
import sys
import tarfile
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast
from unittest.mock import Mock

import pytest

SPEC = importlib.util.spec_from_file_location(
    "backup_recovery",
    Path(__file__).resolve().parents[2] / "src/backend/deploy/backup.py",
)
assert SPEC and SPEC.loader
backup = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(backup)


@pytest.fixture
def info() -> dict[str, str]:
    return {
        "project": "tomori-prod",
        "user": "tomori",
        "database": "tomori_db",
        "volume": "tomori-prod_uploads",
        "db_container": "db-id",
        "backend_container": "backend-id",
        "db_image": "sha256:" + "a" * 64,
    }


@pytest.fixture
def compose(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    containers: dict[str, dict[str, Any]] = {
        "db-id": {
            "Id": "db-id",
            "Image": "sha256:" + "a" * 64,
            "Config": {
                "Labels": {
                    "com.docker.compose.project": "tomori-prod",
                    "com.docker.compose.service": "db",
                }
            },
            "State": {"Running": True},
            "Mounts": [],
        },
        "backend-id": {
            "Id": "backend-id",
            "Config": {
                "Labels": {
                    "com.docker.compose.project": "tomori-prod",
                    "com.docker.compose.service": "backend",
                }
            },
            "State": {"Running": False},
            "Mounts": [
                {
                    "Type": "volume",
                    "Name": "tomori-prod_uploads",
                    "Destination": "/app/uploads",
                }
            ],
        },
        "frontend-id": {"State": {"Running": False}},
        "init-id": {"State": {"Running": False}},
    }
    inspected = []

    def fake_inspect(kind: str, name: str) -> dict[str, Any]:
        inspected.append((kind, name))
        if kind == "container":
            return containers[name]
        return {"Id": name, "Name": name}

    def fake_output(args: list[str]) -> str:
        if "ps" in args:
            return {
                "db": "db-id",
                "backend": "backend-id",
                "frontend": "frontend-id",
                "init": "init-id",
            }[args[-1]]
        return json.dumps(["tomori", "tomori_db"])

    monkeypatch.setattr(backup, "inspect", fake_inspect)
    monkeypatch.setattr(backup, "output", fake_output)
    return {"containers": containers, "inspected": inspected}


def test_target_uses_compose_identity_and_upload_mount(
    compose: dict[str, Any], info: dict[str, str]
) -> None:
    assert backup.target("tomori-prod") == info
    assert ("volume", "tomori-prod_uploads") in compose["inspected"]


@pytest.mark.parametrize("service", ["db", "backend"])
@pytest.mark.parametrize("label", ["project", "service"])
def test_target_rejects_wrong_compose_labels(
    compose: dict[str, Any], service: str, label: str
) -> None:
    compose["containers"][f"{service}-id"]["Config"]["Labels"][
        f"com.docker.compose.{label}"
    ] = "wrong"
    with pytest.raises(ValueError, match="identity mismatch"):
        backup.target("tomori-prod")


@pytest.mark.parametrize("index", [0, 1])
def test_target_rejects_live_database_identity_mismatch(
    compose: dict[str, Any], monkeypatch: pytest.MonkeyPatch, index: int
) -> None:
    original_output = cast(Callable[[list[str]], str], backup.output)

    def output(args: list[str]) -> str:
        if "psql" in args:
            identity = ["tomori", "tomori_db"]
            identity[index] = "wrong"
            return json.dumps(identity)
        return original_output(args)

    monkeypatch.setattr(backup, "output", output)
    with pytest.raises(ValueError, match="Live database identity mismatch"):
        backup.target("tomori-prod")


@pytest.mark.parametrize(
    "mounts", [[], [{"Type": "bind", "Destination": "/app/uploads"}]]
)
def test_target_rejects_missing_or_nonvolume_upload_mount(
    compose: dict[str, Any], mounts: list[dict[str, str]]
) -> None:
    compose["containers"]["backend-id"]["Mounts"] = mounts
    with pytest.raises(ValueError, match="uploads named volume"):
        backup.target("tomori-prod")


@pytest.mark.parametrize("service", ["backend", "frontend", "init"])
def test_target_rejects_running_application(
    compose: dict[str, Any], service: str
) -> None:
    compose["containers"][f"{service}-id"]["State"]["Running"] = True
    with pytest.raises(ValueError):
        backup.target("tomori-prod")


def make_backup(
    dest: Path, info: dict[str, str], *, unsafe: bool = False
) -> dict[str, Any]:
    (dest / "database.dump").write_bytes(b"database")
    with tarfile.open(dest / "uploads.tar.gz", "w:gz") as archive:
        entry = tarfile.TarInfo("../escape" if unsafe else "photo.txt")
        entry.size = 5
        archive.addfile(entry, io.BytesIO(b"image"))
    manifest = {
        "target": {key: info[key] for key in ("project", "user", "database", "volume")},
        "sha256": {
            name: backup.digest(dest / name)
            for name in ("database.dump", "uploads.tar.gz")
        },
    }
    (dest / "manifest.json").write_text(json.dumps(manifest))
    return manifest


@pytest.mark.parametrize("key", ["project", "user", "database", "volume"])
def test_restore_rejects_identity_mismatch_before_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, info: dict[str, str], key: str
) -> None:
    manifest = make_backup(tmp_path, info)
    manifest["target"][key] = "wrong"
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    transfer = Mock()
    monkeypatch.setattr(backup, "transfer", transfer)
    with pytest.raises(ValueError, match=f"target mismatch: {key}"):
        backup.restore(tmp_path, info)
    transfer.assert_not_called()


@pytest.mark.parametrize("name", ["database.dump", "uploads.tar.gz"])
def test_restore_rejects_bad_checksum_before_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, info: dict[str, str], name: str
) -> None:
    make_backup(tmp_path, info)
    (tmp_path / name).write_bytes(b"corrupt")
    transfer = Mock()
    monkeypatch.setattr(backup, "transfer", transfer)
    with pytest.raises(ValueError, match="checksum mismatch"):
        backup.restore(tmp_path, info)
    transfer.assert_not_called()


def test_restore_rejects_unsafe_archive_before_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, info: dict[str, str]
) -> None:
    make_backup(tmp_path, info, unsafe=True)
    transfer = Mock()
    monkeypatch.setattr(backup, "transfer", transfer)
    with pytest.raises(ValueError, match="unsafe entry"):
        backup.restore(tmp_path, info)
    transfer.assert_not_called()


def test_failed_pg_restore_never_extracts_uploads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, info: dict[str, str]
) -> None:
    make_backup(tmp_path, info)
    run = Mock(side_effect=subprocess.CalledProcessError(1, "pg_restore"))
    monkeypatch.setattr(backup.subprocess, "run", run)
    with pytest.raises(subprocess.CalledProcessError):
        backup.restore(tmp_path, info)
    assert run.call_count == 1
    args, kwargs = run.call_args
    assert "pg_restore" in args[0]
    assert kwargs["check"] is True


@pytest.mark.parametrize("key", ["user", "database", "volume"])
def test_cli_rejects_unconfirmed_target_before_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, info: dict[str, str], key: str
) -> None:
    monkeypatch.setattr(backup, "target", lambda project: info)
    restore = Mock()
    monkeypatch.setattr(backup, "restore", restore)
    expected = {name: info[name] for name in ("user", "database", "volume")}
    expected[key] = "wrong"
    argv = [
        "backup.py",
        "restore",
        "--project",
        info["project"],
        "--directory",
        str(tmp_path),
    ]
    for name, value in expected.items():
        argv.extend([f"--expect-{name}", value])
    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(SystemExit):
        backup.main()
    restore.assert_not_called()
