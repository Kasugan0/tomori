"""Safety checks for offline Compose backup recovery."""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import subprocess
import sys
import tarfile
from collections.abc import Callable
from pathlib import Path
from typing import Any, BinaryIO, cast
from unittest.mock import Mock

import pytest

SPEC = importlib.util.spec_from_file_location(
    "backup_recovery",
    Path(__file__).resolve().parents[2] / "src/backend/deploy/backup.py",
)
assert SPEC and SPEC.loader
backup = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(backup)


@pytest.fixture(autouse=True)
def external_calls(monkeypatch: pytest.MonkeyPatch) -> dict[str, Mock]:
    calls = {}
    for name in ("run", "output", "inspect"):
        calls[name] = Mock(
            side_effect=AssertionError(f"Unexpected external call: {name}")
        )
        monkeypatch.setattr(backup, name, calls[name])
    monkeypatch.setattr(
        backup.subprocess, "run", Mock(side_effect=AssertionError("Unexpected process"))
    )
    return calls


@pytest.fixture
def recovery_io(
    monkeypatch: pytest.MonkeyPatch, info: dict[str, str]
) -> dict[str, Any]:
    commands: list[list[str]] = []
    state: dict[str, Any] = {"commands": commands}
    cid = "c" * 64

    def run(args: list[str], **kwargs: Any) -> None:
        assert args[:3] in (
            ["docker", "volume", "create"],
            ["docker", "start", cid],
            ["docker", "stop", cid],
        )
        commands.append(args)

    def output(args: list[str]) -> str:
        if args[:2] == ["docker", "create"]:
            state["create"] = args
            commands.append(args)
            return cid
        assert args[:4] == ["docker", "exec", cid, "psql"]
        if args[-1] == "SELECT to_regclass('public.operation_epoch') IS NOT NULL":
            return "f"
        assert args[-1] == (
            "SELECT json_build_array("
            "current_user, current_database(), pg_is_in_recovery())"
        )
        return json.dumps([info["user"], info["database"], False])

    def inspect(kind: str, name: str) -> dict[str, Any]:
        if kind == "volume":
            create = next(
                command
                for command in commands
                if command[:3] == ["docker", "volume", "create"]
                and command[-1] == name
            )
            labels = dict(
                arg.split("=", 1) for arg in create if arg.startswith("tomori.")
            )
            return {"Name": name, "Driver": "local", "Options": {}, "Labels": labels}
        assert kind == "container" and name == cid
        args = state["create"]
        labels = dict(
            arg.split("=", 1) for arg in args if arg.startswith("tomori.")
        )
        mounts = [args[i + 1] for i, arg in enumerate(args) if arg == "--mount"]
        mount_parts = [
            dict(part.split("=", 1) for part in mount.split(",") if "=" in part)
            for mount in mounts
        ]
        pg = next(
            mount
            for mount in mount_parts
            if mount.get("target") == "/var/lib/postgresql/data"
        )
        credential = next(
            mount
            for mount in mount_parts
            if mount.get("target") == "/run/tomori-secret"
        )
        return {
            "Id": cid,
            "Name": "/" + args[args.index("--name") + 1],
            "Image": info["db_image"],
            "Config": {"Labels": labels},
            "HostConfig": {"NetworkMode": "none"},
            "Mounts": [
                {
                    "Type": "volume",
                    "Name": pg["source"],
                    "Destination": pg["target"],
                    "RW": True,
                },
                {
                    "Type": "bind",
                    "Source": credential["source"],
                    "Destination": credential["target"],
                    "RW": False,
                },
            ],
        }

    monkeypatch.setattr(backup, "run", run)
    monkeypatch.setattr(backup, "output", output)
    monkeypatch.setattr(backup, "inspect", inspect)
    ready = Mock(return_value=subprocess.CompletedProcess([], 0))
    monkeypatch.setattr(backup.subprocess, "run", ready)
    monkeypatch.setattr(
        backup, "database_summary", Mock(return_value={"tables": {}, "sequences": {}})
    )
    state["ready"] = ready
    return state


@pytest.fixture
def info() -> dict[str, str]:
    return {
        "project": "tomori-prod",
        "user": "tomori",
        "database": "tomori_db",
        "volume": "tomori-prod_uploads",
        "db_container": "d" * 64,
        "backend_container": "b" * 64,
        "db_image": "sha256:" + "a" * 64,
    }


@pytest.fixture
def compose(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    containers: dict[str, dict[str, Any]] = {
        "db-id": {
            "Id": "d" * 64,
            "Name": "/source-db",
            "Image": "sha256:" + "a" * 64,
            "Config": {
                "Labels": {
                    "com.docker.compose.project": "tomori-prod",
                    "com.docker.compose.service": "db",
                }
            },
            "State": {"Running": True},
            "Mounts": [
                {
                    "Type": "volume",
                    "Name": "source-pg",
                    "RW": True,
                    "Source": "/volumes/source-pg",
                    "Destination": "/var/lib/postgresql/data",
                }
            ],
        },
        "backend-id": {
            "Id": "b" * 64,
            "Name": "/source-backend",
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
                    "Source": "/volumes/tomori-prod_uploads",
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
            return containers[
                {"d" * 64: "db-id", "b" * 64: "backend-id"}.get(name, name)
            ]
        return {
            "Id": name,
            "Name": name,
            "Driver": "local",
            "Options": {},
            "Mountpoint": "/volumes/" + name,
        }

    def fake_output(args: list[str]) -> str:
        if args[:2] == ["docker", "ps"]:
            return "d" * 64 if args[-1] == "volume=source-pg" else ""
        if "ps" in args:
            return {
                "db": "d" * 64,
                "backend": "b" * 64,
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
    dest: Path,
    info: dict[str, str],
    *,
    unsafe: bool = False,
    include_identity: bool = True,
) -> dict[str, Any]:
    (dest / "database.dump").write_bytes(b"database")
    with tarfile.open(dest / "uploads.tar.gz", "w:gz") as archive:
        entry = tarfile.TarInfo("../escape" if unsafe else "photo.txt")
        entry.size = 5
        archive.addfile(entry, io.BytesIO(b"image"))
    manifest = {
        "target": {
            key: info[key]
            for key in (
                "project",
                "user",
                "database",
                "volume",
                *(
                    ("db_container", "db_image", "backend_container")
                    if include_identity
                    else ()
                ),
            )
        },
        "sha256": {
            name: backup.digest(dest / name)
            for name in ("database.dump", "uploads.tar.gz")
        },
    }
    (dest / "manifest.json").write_text(json.dumps(manifest))
    return manifest


@pytest.mark.parametrize("key", ["project", "user", "database", "volume", "db_image"])
def test_restore_rejects_identity_mismatch_before_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, info: dict[str, str], key: str
) -> None:
    manifest = make_backup(tmp_path, info)
    manifest["target"][key] = "wrong"
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    transfer = Mock()
    monkeypatch.setattr(backup, "transfer", transfer)
    with pytest.raises(ValueError, match=f"^Backup source mismatch: {key}$"):
        backup.restore(tmp_path, info, allow_legacy=True)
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
        backup.restore(tmp_path, info, allow_legacy=True)
    transfer.assert_not_called()


@pytest.mark.parametrize(
    ("name", "member_type"),
    [
        ("../escape", tarfile.REGTYPE),
        ("/absolute", tarfile.REGTYPE),
        ("symlink", tarfile.SYMTYPE),
        ("hardlink", tarfile.LNKTYPE),
        ("fifo", tarfile.FIFOTYPE),
        ("character", tarfile.CHRTYPE),
        ("block", tarfile.BLKTYPE),
    ],
)
def test_restore_rejects_unsafe_archive_before_writes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    info: dict[str, str],
    name: str,
    member_type: bytes,
) -> None:
    manifest = make_backup(tmp_path, info)
    archive_path = tmp_path / "uploads.tar.gz"
    with tarfile.open(archive_path, "w:gz") as archive:
        entry = tarfile.TarInfo(name)
        entry.type = member_type
        if member_type in (tarfile.SYMTYPE, tarfile.LNKTYPE):
            entry.linkname = "photo.txt"
        archive.addfile(entry)
    manifest["sha256"]["uploads.tar.gz"] = backup.digest(archive_path)
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    transfer = Mock()
    monkeypatch.setattr(backup, "transfer", transfer)
    with pytest.raises(
        ValueError, match="^Unsafe (or duplicate )?uploads archive entry$"
    ):
        backup.restore(tmp_path, info, allow_legacy=True)
    transfer.assert_not_called()


def test_backup_writes_transfer_bytes_and_manifest_digests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, info: dict[str, str]
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    make_backup(source, info)
    payloads = [b"database bytes", (source / "uploads.tar.gz").read_bytes()]
    calls: list[tuple[list[str], dict[str, str] | None]] = []

    def transfer(
        args: list[str],
        stream: BinaryIO,
        *,
        reading: bool,
        info: dict[str, str] | None = None,
    ) -> None:
        assert reading is False
        stream.write(payloads[len(calls)])
        calls.append((args, info))

    summary = {"tables": {"public.photos": 1}, "sequences": {}}
    monkeypatch.setattr(backup, "database_summary", Mock(return_value=summary))
    monkeypatch.setattr(backup, "target", Mock(return_value=info))
    monkeypatch.setattr(backup, "transfer", transfer)
    dest = tmp_path / "backup"
    backup.backup(dest, info)
    assert len(calls) == 2
    assert "pg_dump" in calls[0][0]
    assert calls[0][1] is None
    assert calls[1][0][-5:] == ["-czf", "-", "-C", "/data", "."]
    helper_info = calls[1][1]
    assert helper_info is not None
    assert helper_info["volume"] == info["volume"]
    assert helper_info["helper_ledger"] == str(dest / "helpers.jsonl")
    assert helper_info["recovery_id"] and helper_info["recovery_token"]
    manifest = json.loads((dest / "manifest.json").read_text())
    assert manifest["version"] == 2
    assert manifest["database_summary"] == summary
    assert manifest["target"] == info
    assert (
        manifest["uploads"]["photo.txt"]["sha256"]
        == hashlib.sha256(b"image").hexdigest()
    )
    for name, payload in zip(
        ("database.dump", "uploads.tar.gz"), payloads, strict=True
    ):
        assert (dest / name).read_bytes() == payload
        assert manifest["sha256"][name] == hashlib.sha256(payload).hexdigest()


@pytest.mark.parametrize("version", [1, 2])
def test_restore_transfers_database_then_uploads(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    info: dict[str, str],
    recovery_io: dict[str, Any],
    version: int,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    manifest = make_backup(source, info)
    if version == 2:
        manifest.update(
            version=2,
            database_summary={"tables": {}, "sequences": {}},
            uploads=backup.archive_summary(source / "uploads.tar.gz"),
        )
        (source / "manifest.json").write_text(json.dumps(manifest))
    archive = (source / "uploads.tar.gz").read_bytes()
    transfers: list[tuple[list[str], bytes, dict[str, str] | None]] = []

    def transfer(
        args: list[str],
        stream: BinaryIO,
        *,
        reading: bool,
        info: dict[str, str] | None = None,
    ) -> None:
        payload = stream.read() if reading else b""
        if not reading:
            stream.write(archive)
        transfers.append((args, payload, info))

    monkeypatch.setattr(backup, "transfer", transfer)
    backup.restore(source, info, allow_legacy=version == 1)
    assert len(transfers) == 4
    assert "pg_restore" in transfers[0][0]
    assert transfers[0][1] == b"database"
    assert "db-id" not in transfers[0][0]
    assert "c" * 64 in transfers[0][0]
    assert transfers[1][0][-4:] == ["-pxzf", "-", "-C", "/data"]
    assert transfers[1][1] == archive
    assert transfers[2][0][-1] == "test -w /data && test -x /data"
    assert transfers[3][0][-5:] == ["-cf", "-", "-C", "/data", "."]
    for _, _, helper_info in transfers[1:]:
        assert helper_info is not None
        assert helper_info["volume"] != info["volume"]
        assert helper_info["db_container"] == "c" * 64
    (receipt_path,) = tmp_path.glob("tomori-recovery-*/recovery.json")

    backup.restore(
        source,
        {},
        allow_legacy=version == 1,
        confirm_offline_source_lost=True,
    )
    (offline_receipt_path,) = (
        path
        for path in tmp_path.glob("tomori-recovery-*/recovery.json")
        if path != receipt_path
    )
    offline_receipt = json.loads(offline_receipt_path.read_text())
    assert offline_receipt["offline"] is True
    assert offline_receipt["status"] == "awaiting-manual-acceptance"
    assert offline_receipt["source"]["volume"] == info["volume"]

    receipt = json.loads(receipt_path.read_text())
    assert receipt["status"] == "awaiting-manual-acceptance"
    credential_path = Path(receipt["credential_file"])
    assert credential_path.parent == receipt_path.parent
    assert credential_path.stat().st_mode & 0o777 == 0o600
    assert credential_path.read_text().strip()
    assert str(credential_path) in capsys.readouterr().out
    assert receipt["backup_version"] == version
    assert receipt["database_baseline_verified"] is (version == 2)
    assert receipt["operation_epoch"] == {"rotated": False, "reason": "table absent"}
    assert recovery_io["ready"].call_count == 2


@pytest.mark.parametrize("key", ["project", "user", "database", "volume"])
def test_offline_cli_rejects_mismatched_expected_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    info: dict[str, str],
    external_calls: dict[str, Mock],
    key: str,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    make_backup(source, info)
    argv = [
        "backup.py",
        "restore",
        "--confirm-offline-source-lost",
        "--confirm-legacy-backup",
        "--project",
        "wrong" if key == "project" else info["project"],
        "--directory",
        str(source),
    ]
    if key != "project":
        argv.extend([f"--expect-{key}", "wrong"])
    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(ValueError, match=f"^Backup source mismatch: {key}$"):
        backup.main()
    for call in external_calls.values():
        call.assert_not_called()


def test_offline_restore_rejects_backup_without_image_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    info: dict[str, str],
    recovery_io: dict[str, Any],
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    manifest = make_backup(source, info, include_identity=False)
    manifest.update(
        version=2,
        database_summary={"tables": {}, "sequences": {}},
        uploads=backup.archive_summary(source / "uploads.tar.gz"),
    )
    (source / "manifest.json").write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match="recorded source image identity"):
        backup.restore(source, {}, confirm_offline_source_lost=True)
    (receipt_path,) = tmp_path.glob("tomori-recovery-*/recovery.json")
    receipt = json.loads(receipt_path.read_text())
    assert receipt["status"] == "failed-do-not-use"
    assert receipt["volumes"] == []


def test_failed_pg_restore_never_extracts_uploads(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    info: dict[str, str],
    recovery_io: dict[str, Any],
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    make_backup(source, info)
    failure = subprocess.CalledProcessError(1, "pg_restore")
    transfer = Mock(side_effect=failure)
    monkeypatch.setattr(backup, "transfer", transfer)
    with pytest.raises(subprocess.CalledProcessError) as exc:
        backup.restore(source, info, allow_legacy=True)
    assert exc.value is failure
    transfer.assert_called_once()
    assert "pg_restore" in transfer.call_args.args[0]
    assert transfer.call_args.kwargs == {"reading": True}
    assert recovery_io["commands"][-1] == ["docker", "stop", "c" * 64]
    (receipt_path,) = tmp_path.glob("tomori-recovery-*/recovery.json")
    receipt = json.loads(receipt_path.read_text())
    assert receipt["status"] == "failed-do-not-use"
    assert receipt["container_stopped"] is True


@pytest.mark.parametrize("key", ["user", "database", "volume"])
def test_cli_rejects_unconfirmed_target_before_restore(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    info: dict[str, str],
    key: str,
    capsys: pytest.CaptureFixture[str],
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
    with pytest.raises(SystemExit) as exc:
        backup.main()
    assert exc.value.code == 2
    assert capsys.readouterr().err.splitlines()[-1] == (
        "backup.py: error: Provide directory and exact "
        "--expect-user/--expect-database/--expect-volume"
    )
    restore.assert_not_called()


@pytest.fixture
def helper_io(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, info: dict[str, str]
) -> dict[str, Any]:
    ledger = tmp_path / "helpers.jsonl"
    ledger.touch(mode=0o600)
    helper_info = {
        **info,
        "recovery_id": "unit-recovery",
        "recovery_token": "unit-token",
        "helper_ledger": str(ledger),
    }
    args = backup.volume_args(helper_info, reading=False)
    name = args[args.index("--name") + 1]
    labels = dict(arg.split("=", 1) for arg in args if arg.startswith("tomori."))
    cid = "e" * 64
    state: dict[str, Any] = {
        "args": args,
        "info": helper_info,
        "ledger": ledger,
        "name": name,
        "cid": cid,
        "wrong_identity": False,
        "removed": False,
    }

    def output(command: list[str]) -> str:
        if command == args:
            if "create_error" in state:
                raise state["create_error"]
            return cid
        if command == ["docker", "wait", cid]:
            return "0"
        assert command[:4] == ["docker", "container", "inspect", "--format"]
        if state["removed"]:
            raise subprocess.CalledProcessError(1, command, stderr="No such container")
        if command[-1] == name:
            return cid
        assert command[-1] == cid
        if "inspect_error" in state:
            raise state.pop("inspect_error")
        actual_labels = {**labels}
        if state["wrong_identity"]:
            actual_labels["tomori.helper-token"] = "someone-else"
        fields = [
            cid,
            "/" + name,
            info["db_image"],
            actual_labels,
            "none",
            True,
            [
                {
                    "Type": "volume",
                    "Name": info["volume"],
                    "Destination": "/data",
                    "RW": False,
                }
            ],
        ]
        return "\n".join(json.dumps(field) for field in fields)

    def run(command: list[str], **kwargs: Any) -> None:
        assert command in (
            ["docker", "start", "-a", cid],
            ["docker", "container", "rm", cid],
            ["docker", "container", "rm", "--force", cid],
        )
        if command[:2] == ["docker", "start"]:
            if state.get("wrong_after_start"):
                state["wrong_identity"] = True
            if "start_error" in state:
                raise state["start_error"]
        else:
            assert not state["removed"], "Container was already removed"
            state["removed"] = True

    state["output"] = Mock(side_effect=output)
    state["run"] = Mock(side_effect=run)
    monkeypatch.setattr(backup, "output", state["output"])
    monkeypatch.setattr(backup, "run", state["run"])
    return state


def helper_events(helper_io: dict[str, Any]) -> list[dict[str, Any]]:
    return [json.loads(line) for line in helper_io["ledger"].read_text().splitlines()]


def test_helper_transfer_records_identity_and_deletion(
    helper_io: dict[str, Any],
) -> None:
    stream = io.BytesIO()
    backup.transfer(helper_io["args"], stream, reading=False, info=helper_io["info"])
    events = helper_events(helper_io)
    assert [event["status"] for event in events] == ["planned", "created", "deleted"]
    assert events[0]["name"] == helper_io["name"]
    assert events[0]["volume"] == helper_io["info"]["volume"]
    assert events[0]["labels"]["tomori.recovery-token"] == "unit-token"
    assert events[1]["id"] == events[2]["id"] == helper_io["cid"]
    assert helper_io["run"].call_args_list[0].kwargs == {"stdout": stream}
    assert helper_io["run"].call_args_list[-1].args[0] == [
        "docker",
        "container",
        "rm",
        helper_io["cid"],
    ]


@pytest.mark.parametrize("stage", ["create", "inspect", "start"])
def test_helper_creation_or_start_exception_reconciles_and_deletes(
    helper_io: dict[str, Any],
    stage: str,
) -> None:
    failure = RuntimeError("connection lost")
    helper_io[stage + "_error"] = failure
    with pytest.raises(RuntimeError) as exc:
        backup.transfer(
            helper_io["args"], io.BytesIO(), reading=False, info=helper_io["info"]
        )
    assert exc.value is failure
    assert helper_io["run"].call_args_list[-1].args[0] == [
        "docker",
        "container",
        "rm",
        "--force",
        helper_io["cid"],
    ]
    assert [event["status"] for event in helper_events(helper_io)] == (
        ["planned", "created", "created", "deleted"]
        if stage == "start"
        else ["planned", "created", "deleted"]
    )


@pytest.mark.parametrize("after_start", [False, True])
def test_helper_identity_mismatch_never_deletes(
    helper_io: dict[str, Any], after_start: bool
) -> None:
    helper_io["wrong_after_start" if after_start else "wrong_identity"] = True
    with pytest.raises(ValueError) as exc:
        backup.transfer(
            helper_io["args"], io.BytesIO(), reading=False, info=helper_io["info"]
        )
    assert exc.value.args == ("Helper container identity mismatch",)
    if after_start:
        helper_io["run"].assert_called_once()
        assert helper_io["run"].call_args.args[0][:2] == ["docker", "start"]
    else:
        helper_io["run"].assert_not_called()
    assert [event["status"] for event in helper_events(helper_io)] == (
        ["planned", "created", "cleanup-error"]
        if after_start
        else ["planned", "cleanup-error"]
    )
    assert "Helper cleanup failed: ValueError" in exc.value.__notes__


@pytest.mark.parametrize("status", ["planned", "created", "deleted"])
def test_helper_ledger_failure_preserves_error_and_resource_accounting(
    helper_io: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    status: str,
) -> None:
    record = backup._helper_record
    failure = OSError("ledger unavailable")

    def fail_record(path: str, event: dict[str, Any]) -> None:
        if event["status"] == status:
            raise failure
        record(path, event)

    monkeypatch.setattr(backup, "_helper_record", fail_record)
    with pytest.raises(OSError) as exc:
        backup.transfer(
            helper_io["args"], io.BytesIO(), reading=False, info=helper_io["info"]
        )
    assert exc.value is failure
    if status == "planned":
        helper_io["output"].assert_not_called()
        helper_io["run"].assert_not_called()
        assert helper_events(helper_io) == []
    elif status == "created":
        helper_io["run"].assert_called_once_with(
            ["docker", "container", "rm", "--force", helper_io["cid"]]
        )
        assert [event["status"] for event in helper_events(helper_io)] == [
            "planned",
            "deleted",
        ]
        assert "Helper recovery record failed: OSError" in exc.value.__notes__
    else:
        assert helper_io["run"].call_count == 2
        assert helper_io["run"].call_args.args[0] == [
            "docker",
            "container",
            "rm",
            helper_io["cid"],
        ]
        assert helper_io["removed"]
        assert [event["status"] for event in helper_events(helper_io)] == [
            "planned",
            "created",
        ]
        assert (
            "Helper container removed; deletion record failed: OSError"
            in exc.value.__notes__
        )


def test_helper_cancelled_start_reconciles_before_reraising(
    helper_io: dict[str, Any],
) -> None:
    failure = KeyboardInterrupt()
    helper_io["start_error"] = failure
    with pytest.raises(KeyboardInterrupt) as exc:
        backup.transfer(
            helper_io["args"], io.BytesIO(), reading=False, info=helper_io["info"]
        )
    assert exc.value is failure
    assert helper_events(helper_io)[-1] == {
        "status": "deleted",
        "name": helper_io["name"],
        "id": helper_io["cid"],
    }
    assert helper_io["run"].call_args_list[-1].args[0] == [
        "docker",
        "container",
        "rm",
        "--force",
        helper_io["cid"],
    ]


def test_legacy_restore_requires_explicit_confirmation(
    tmp_path: Path,
    info: dict[str, str],
    external_calls: dict[str, Mock],
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    make_backup(source, info)
    with pytest.raises(
        ValueError, match="^Version 1 backup requires --confirm-legacy-backup$"
    ):
        backup.restore(source, info)
    for call in external_calls.values():
        call.assert_not_called()


@pytest.mark.parametrize("status", ["created", "deleted"])
def test_helper_transient_ledger_failure_cleans_verified_identity(
    helper_io: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    status: str,
) -> None:
    record = backup._helper_record
    failure = OSError("first ledger write failed")
    attempts = 0

    def record_once(path: str, event: dict[str, Any]) -> None:
        nonlocal attempts
        if event["status"] == status:
            attempts += 1
            if attempts == 1:
                raise failure
        record(path, event)

    monkeypatch.setattr(backup, "_helper_record", record_once)
    with pytest.raises(OSError) as exc:
        backup.transfer(
            helper_io["args"], io.BytesIO(), reading=False, info=helper_io["info"]
        )
    assert exc.value is failure
    assert helper_io["removed"]
    if status == "created":
        assert attempts == 2
        helper_io["run"].assert_called_once_with(
            ["docker", "container", "rm", "--force", helper_io["cid"]]
        )
        assert [event["status"] for event in helper_events(helper_io)] == [
            "planned",
            "created",
            "deleted",
        ]
    else:
        assert attempts == 1
        assert helper_io["run"].call_count == 2
        assert helper_io["run"].call_args.args[0] == [
            "docker",
            "container",
            "rm",
            helper_io["cid"],
        ]
        assert [event["status"] for event in helper_events(helper_io)] == [
            "planned",
            "created",
        ]
        assert exc.value.__notes__ == [
            "Helper container removed; deletion record failed: OSError"
        ]


def test_helper_cleanup_preserves_start_error_when_deletion_record_fails(
    helper_io: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    record = backup._helper_record
    failure = RuntimeError("helper failed to start")
    helper_io["start_error"] = failure

    def fail_deletion_record(path: str, event: dict[str, Any]) -> None:
        if event["status"] == "deleted":
            raise OSError("ledger unavailable")
        record(path, event)

    monkeypatch.setattr(backup, "_helper_record", fail_deletion_record)
    with pytest.raises(RuntimeError) as exc:
        backup.transfer(
            helper_io["args"], io.BytesIO(), reading=False, info=helper_io["info"]
        )
    assert exc.value is failure
    assert helper_io["removed"]
    assert helper_io["run"].call_count == 2
    assert helper_io["run"].call_args.args[0] == [
        "docker",
        "container",
        "rm",
        "--force",
        helper_io["cid"],
    ]
    assert [event["status"] for event in helper_events(helper_io)] == [
        "planned",
        "created",
        "created",
    ]
    assert exc.value.__notes__ == [
        "Helper container removed; deletion record failed: OSError"
    ]
