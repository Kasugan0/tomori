"""Back up or restore a stopped Compose stack using verified database and volume
targets."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import secrets
import shutil
import stat
import subprocess
import tarfile
import tempfile
import time
import unicodedata
import uuid
from collections.abc import Callable
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO

ROOT = Path(__file__).resolve().parents[3]
COMPOSE = ROOT / "src/backend/compose.yaml"


def run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
    short_command = args[:1] == ["docker"] and any(
        word in args[1:4] for word in ("inspect", "rm", "stop", "wait")
    )
    kwargs.setdefault("timeout", 60 if short_command else 900)
    return subprocess.run(args, check=True, **kwargs)


def output(args: list[str]) -> str:
    return str(run(args, capture_output=True, text=True).stdout).strip()


def inspect(kind: str, name: str) -> dict[str, Any]:
    return dict(json.loads(output(["docker", kind, "inspect", name]))[0])


def _source_container(compose: list[str], project: str, service: str) -> dict[str, Any]:
    found = output([*compose, "ps", "-a", "-q", service]).splitlines()
    if len(found) != 1:
        raise ValueError(f"Expected exactly one existing {service} container")
    info = inspect("container", found[0])
    labels = info["Config"].get("Labels") or {}
    if (
        len(info["Id"]) != 64
        or not str(info.get("Name", "")).startswith("/")
        or info["Id"] != found[0]
        or info.get("State", {}).get("Paused")
        or info.get("State", {}).get("Restarting")
        or info.get("State", {}).get("Dead")
    ):
        raise ValueError("Invalid source container identity or state")
    if (
        labels.get("com.docker.compose.project") != project
        or labels.get("com.docker.compose.service") != service
    ):
        raise ValueError("Container identity mismatch")
    if bool(info["State"]["Running"]) != (service == "db"):
        raise ValueError("Database must run and backend must be stopped")
    return info


def _source_database_storage(info: dict[str, Any]) -> tuple[str, str]:
    db_image = str(info["Image"])
    if (
        not db_image.startswith("sha256:")
        or len(db_image) != 71
        or any(c not in "0123456789abcdef" for c in db_image[7:])
        or inspect("image", db_image)["Id"] != db_image
    ):
        raise ValueError("Database image identity mismatch")
    mounts = [
        m for m in info["Mounts"] if m["Destination"] == "/var/lib/postgresql/data"
    ]
    if len(mounts) != 1 or mounts[0].get("Type") != "volume" or not mounts[0].get("RW"):
        raise ValueError("Expected a writable database named volume")
    database_volume = mounts[0]["Name"]
    meta = inspect("volume", database_volume)
    if (
        meta.get("Name") != database_volume
        or meta.get("Driver") != "local"
        or meta.get("Options")
        or meta.get("Mountpoint") != mounts[0].get("Source")
    ):
        raise ValueError("Database volume identity mismatch")
    return db_image, database_volume


def _source_uploads_volume(info: dict[str, Any], database_volume: str) -> str:
    mounts = [m for m in info["Mounts"] if m["Destination"] == "/app/uploads"]
    if len(mounts) != 1 or mounts[0]["Type"] != "volume":
        raise ValueError("Expected an existing uploads named volume")
    volume = str(mounts[0]["Name"])
    meta = inspect("volume", volume)
    if (
        meta.get("Name") != volume
        or meta.get("Driver") != "local"
        or meta.get("Options")
        or meta.get("Mountpoint") != mounts[0].get("Source")
        or volume == database_volume
    ):
        raise ValueError("Uploads volume identity mismatch")
    return volume


def _verify_source_writers_stopped(
    compose: list[str], db_container: str, database_volume: str, uploads_volume: str
) -> None:
    for service in ("frontend", "init"):
        for cid in output([*compose, "ps", "-a", "-q", service]).splitlines():
            if inspect("container", cid)["State"]["Running"]:
                raise ValueError(f"Stop {service} before backup or restore")
    for source_volume, allowed in (
        (database_volume, {db_container}),
        (uploads_volume, set()),
    ):
        running = set(
            output(
                [
                    "docker",
                    "ps",
                    "--no-trunc",
                    "--quiet",
                    "--filter",
                    "volume=" + source_volume,
                ]
            ).splitlines()
        )
        if running - allowed:
            raise ValueError(
                "A running container also uses a source data volume; stop all writers"
            )


def _verify_source_container(cid: str, service: str, snapshot: dict[str, Any]) -> None:
    actual = inspect("container", cid)
    if (
        any(
            actual.get(key) != snapshot.get(key)
            for key in ("Id", "Name", "Image", "Mounts")
        )
        or actual.get("State", {}).get("Running") != (service == "db")
        or actual.get("Config", {}).get("Labels") != snapshot["Config"].get("Labels")
    ):
        raise ValueError("Source container changed before use")


def _source_database_identity(cid: str) -> tuple[str, str]:
    cfg = json.loads(
        output(
            [
                "docker",
                "exec",
                cid,
                "python3",
                "-c",
                "import json,os; from tomori.settings import PostgresSettings; "
                "s=PostgresSettings(_env_file=None,tomori_config_dir="
                "os.getenv('TOMORI_CONFIG_DIR','/app/config')); "
                "print(json.dumps([s.tomori_pg_user,s.tomori_pg_db]))",
            ]
        )
    )
    identity = json.loads(
        output(
            [
                "docker",
                "exec",
                cid,
                "psql",
                "-X",
                "-w",
                "-v",
                "ON_ERROR_STOP=1",
                "-U",
                cfg[0],
                "-d",
                cfg[1],
                "-Atc",
                "SELECT json_build_array(current_user, current_database())",
            ]
        )
    )
    if cfg != identity:
        raise ValueError("Live database identity mismatch")
    return cfg[0], cfg[1]


def target(project: str) -> dict[str, str]:
    """Verify the stopped stack and identify its database and upload sources."""
    compose = [
        "docker",
        "compose",
        "--env-file",
        os.devnull,
        "-f",
        str(COMPOSE),
        "-p",
        project,
    ]
    database = _source_container(compose, project, "db")
    db_container = str(database["Id"])
    db_image, database_volume = _source_database_storage(database)
    backend = _source_container(compose, project, "backend")
    backend_container = str(backend["Id"])
    uploads_volume = _source_uploads_volume(backend, database_volume)
    _verify_source_writers_stopped(
        compose, db_container, database_volume, uploads_volume
    )
    _verify_source_container(db_container, "db", database)
    _verify_source_container(backend_container, "backend", backend)
    user, database_name = _source_database_identity(db_container)
    return {
        "project": project,
        "user": user,
        "database": database_name,
        "volume": uploads_volume,
        "db_container": db_container,
        "db_image": db_image,
        "backend_container": backend_container,
    }


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def volume_args(info: dict[str, str], *, reading: bool) -> list[str]:
    image = info["db_image"]
    if (
        not image.startswith("sha256:")
        or len(image) != 71
        or any(char not in "0123456789abcdef" for char in image[7:])
    ):
        raise ValueError("Expected a local immutable database image ID")
    if not info["volume"] or "," in info["volume"]:
        raise ValueError("Invalid helper volume name")
    if not info["recovery_id"] or not info["recovery_token"]:
        raise ValueError("Helper recovery identity is required")
    name = "tomori-helper-" + uuid.uuid4().hex
    token = secrets.token_hex(32)
    mount = f"type=volume,source={info['volume']},target=/data,volume-nocopy"
    if not reading:
        mount += ",readonly"
    return [
        "docker",
        "create",
        "--name",
        name,
        "--label",
        "tomori.recovery=" + info["recovery_id"],
        "--label",
        "tomori.recovery-token=" + info["recovery_token"],
        "--label",
        "tomori.helper-token=" + token,
        "--pull=never",
        "--network",
        "none",
        "--read-only",
        *(["-i"] if reading else []),
        "--entrypoint",
        "tar",
        "--mount",
        mount,
        "--tmpfs",
        "/var/lib/postgresql/data",
        image,
    ]


def _helper_record(path: str, event: dict[str, Any]) -> None:
    data = (json.dumps(event, separators=(",", ":")) + "\n").encode()
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("Helper ledger must be a regular file")
        if os.write(fd, data) != len(data):
            raise OSError("Incomplete helper ledger write")
        os.fsync(fd)
    finally:
        os.close(fd)


def _helper_identity(cid: str, expected: dict[str, Any]) -> None:
    fields = [
        ".Id",
        ".Name",
        ".Image",
        ".Config.Labels",
        ".HostConfig.NetworkMode",
        ".HostConfig.ReadonlyRootfs",
        ".Mounts",
    ]
    template = "\n".join("{{json " + field + "}}" for field in fields)
    values = output(
        ["docker", "container", "inspect", "--format", template, cid]
    ).splitlines()
    if len(values) != len(fields):
        raise ValueError("Invalid helper inspection")
    actual_id, name, image, labels, network, readonly, mounts = map(json.loads, values)
    data_mounts = [mount for mount in mounts if mount.get("Destination") == "/data"]
    if (
        actual_id != cid
        or name != "/" + expected["name"]
        or image != expected["image"]
        or not isinstance(labels, dict)
        or any(labels.get(key) != value for key, value in expected["labels"].items())
        or network != "none"
        or readonly is not True
        or len(mounts) != 1
        or len(data_mounts) != 1
        or data_mounts[0].get("Type") != "volume"
        or data_mounts[0].get("Name") != expected["volume"]
        or data_mounts[0].get("RW") is not expected["reading"]
    ):
        raise ValueError("Helper container identity mismatch")


def _cleanup_failed_transfer(
    name: str, expected: dict[str, Any], ledger: str, original: BaseException
) -> None:
    try:
        found = output(["docker", "container", "inspect", "--format", "{{.Id}}", name])
        if len(found) != 64 or any(char not in "0123456789abcdef" for char in found):
            raise ValueError("Invalid recovered helper container ID")
        _helper_identity(found, expected)
        try:
            _helper_record(ledger, {"status": "created", "name": name, "id": found})
        except BaseException as record_error:
            original.add_note(
                f"Helper recovery record failed: {type(record_error).__name__}"
            )
        _helper_identity(found, expected)
        run(["docker", "container", "rm", "--force", found])
    except BaseException as cleanup_error:
        original.add_note(f"Helper cleanup failed: {type(cleanup_error).__name__}")
        try:
            _helper_record(
                ledger,
                {
                    "status": "cleanup-error",
                    "name": name,
                    "error": type(cleanup_error).__name__,
                },
            )
        except BaseException as record_error:
            original.add_note(
                f"Helper cleanup record failed: {type(record_error).__name__}"
            )
    else:
        try:
            _helper_record(ledger, {"status": "deleted", "name": name, "id": found})
        except BaseException as record_error:
            original.add_note(
                f"Helper container removed; deletion record failed: "
                f"{type(record_error).__name__}"
            )


def transfer(
    args: list[str],
    stream: BinaryIO,
    *,
    reading: bool,
    info: dict[str, str] | None = None,
) -> None:
    if args[:2] == ["docker", "exec"]:
        run(args, **({"stdin": stream} if reading else {"stdout": stream}))
        return
    if args[:2] != ["docker", "create"] or info is None:
        raise ValueError(
            "Helper transfer requires create arguments and ledger information"
        )
    name = args[args.index("--name") + 1]
    labels = {
        arg.split("=", 1)[0]: arg.split("=", 1)[1]
        for index, arg in enumerate(args)
        if index and args[index - 1] == "--label" and "=" in arg
    }
    required = {
        "tomori.recovery": info["recovery_id"],
        "tomori.recovery-token": info["recovery_token"],
    }
    if any(labels.get(key) != value for key, value in required.items()):
        raise ValueError("Helper recovery labels mismatch")
    if not name.startswith("tomori-helper-") or not labels.get("tomori.helper-token"):
        raise ValueError("Helper name or token missing")
    expected = {
        "name": name,
        "image": info["db_image"],
        "volume": info["volume"],
        "reading": reading,
        "labels": {**required, "tomori.helper-token": labels["tomori.helper-token"]},
    }
    ledger = info["helper_ledger"]
    _helper_record(ledger, {"status": "planned", **expected})
    try:
        cid = output(args)
        if len(cid) != 64 or any(char not in "0123456789abcdef" for char in cid):
            raise ValueError("Invalid helper container ID; consult the helper ledger")
        _helper_identity(cid, expected)
        _helper_record(ledger, {"status": "created", "name": name, "id": cid})
        start = ["docker", "start", "-a", *(["-i"] if reading else []), cid]
        run(start, **({"stdin": stream} if reading else {"stdout": stream}))
        exit_code = output(["docker", "wait", cid])
        if exit_code != "0":
            raise RuntimeError(f"Helper container exited with status {exit_code}")
        _helper_identity(cid, expected)
        run(["docker", "container", "rm", cid])
    except BaseException as original:
        _cleanup_failed_transfer(name, expected, ledger, original)
        raise
    try:
        _helper_record(ledger, {"status": "deleted", "name": name, "id": cid})
    except BaseException as record_error:
        record_error.add_note(
            f"Helper container removed; deletion record failed: "
            f"{type(record_error).__name__}"
        )
        raise


def database_summary(info: dict[str, str]) -> dict[str, Any]:
    base = [
        "docker",
        "exec",
        info["db_container"],
        "psql",
        "-X",
        "-v",
        "ON_ERROR_STOP=1",
        "-U",
        info["user"],
        "-d",
        info["database"],
        "-Atc",
    ]
    table_sql = output(
        [
            *base,
            "SELECT coalesce(string_agg(format("
            "'SELECT %L AS name, count(*) AS value FROM %I.%I', "
            "schemaname || '.' || tablename, schemaname, tablename), "
            "' UNION ALL '), '') "
            "FROM pg_tables WHERE schemaname = 'public'",
        ]
    )
    sequence_sql = output(
        [
            *base,
            "SELECT coalesce(string_agg(format("
            "'SELECT %L AS name, last_value, is_called FROM %I.%I', "
            "schemaname || '.' || sequencename, schemaname, sequencename), "
            "' UNION ALL '), '') "
            "FROM pg_sequences WHERE schemaname = 'public'",
        ]
    )
    tables = (
        json.loads(
            output(
                [
                    *base,
                    "SELECT coalesce(json_object_agg(name,value),'{}'::json) FROM ("
                    + table_sql
                    + ") AS counts",
                ]
            )
        )
        if table_sql
        else {}
    )
    sequences = (
        json.loads(
            output(
                [
                    *base,
                    "SELECT coalesce(json_object_agg(name,json_build_array("
                    "last_value,is_called)),'{}'::json) FROM ("
                    + sequence_sql
                    + ") AS states",
                ]
            )
        )
        if sequence_sql
        else {}
    )
    return {"tables": tables, "sequences": sequences}


def _has_control_chars(value: str) -> bool:
    return any(unicodedata.category(ch).startswith("C") for ch in value)


def _unsafe_pax_key(key: str) -> bool:
    return "sparse" in key.lower() or key == "linkpath"


def _validate_archive_member(member: tarfile.TarInfo) -> None:
    if (
        not member.name
        or member.name.startswith("/")
        or "\\" in member.name
        or _has_control_chars(member.name)
        or _has_control_chars(member.uname)
        or _has_control_chars(member.gname)
        or member.type not in (tarfile.REGTYPE, tarfile.AREGTYPE, tarfile.DIRTYPE)
        or bool(member.linkname)
        or member.devmajor != 0
        or member.devminor != 0
        or member.sparse is not None
        or type(member.uid) is not int
        or member.uid < 0
        or type(member.gid) is not int
        or member.gid < 0
        or type(member.mode) is not int
        or member.mode < 0
        or (member.mode & ~0o777) != 0
    ):
        raise ValueError("Unsafe uploads archive entry")
    if any(
        _unsafe_pax_key(key) or _has_control_chars(value)
        for key, value in member.pax_headers.items()
    ):
        raise ValueError("Unsafe PAX uploads archive header")
    for num_key in ("size", "uid", "gid"):
        if num_key in member.pax_headers:
            raw_num = member.pax_headers[num_key]
            if not (raw_num.isascii() and raw_num.isdigit()):
                raise ValueError("Invalid PAX numeric archive header")
    if "path" in member.pax_headers:
        pax_path = member.pax_headers["path"]
        if (
            not pax_path
            or pax_path.startswith("/")
            or "\\" in pax_path
            or (not member.isdir() and pax_path.endswith("/"))
            or (pax_path.removesuffix("/") if member.isdir() else pax_path)
            != member.name
        ):
            raise ValueError("Unsafe PAX path archive header")


def _archive_member_summary(
    archive: tarfile.TarFile, member: tarfile.TarInfo
) -> dict[str, Any]:
    if member.isdir():
        return {
            "directory": True,
            "mode": member.mode,
            "uid": member.uid,
            "gid": member.gid,
        }
    stream = archive.extractfile(member)
    if stream is None:
        raise ValueError("Unreadable archive member")
    with stream:
        digest_algo = hashlib.sha256()
        total = 0
        while chunk := stream.read(65536):
            digest_algo.update(chunk)
            total += len(chunk)
    if total != member.size:
        raise ValueError("Archive member size mismatch")
    return {
        "size": member.size,
        "sha256": digest_algo.hexdigest(),
        "mode": member.mode,
        "uid": member.uid,
        "gid": member.gid,
    }


def archive_summary(path: Path) -> dict[str, Any]:
    """Validate an upload archive and summarize its files and directories."""
    members: dict[str, Any] = {}
    seen_root = False
    with tarfile.open(path, "r:*") as archive:
        if any(_unsafe_pax_key(key) for key in archive.pax_headers):
            raise ValueError("Unsafe PAX global archive header")
        for member in archive:
            _validate_archive_member(member)
            if member.name in (".", "./"):
                if not member.isdir() or member.size != 0 or seen_root:
                    raise ValueError("Unsafe or duplicate uploads archive root")
                seen_root = True
                continue
            if member.isdir():
                if member.size != 0:
                    raise ValueError("Directory archive entry must have zero size")
            elif member.name.endswith("/") or member.size < 0:
                raise ValueError("Unsafe file archive entry")
            canonical = member.name.removeprefix("./")
            if (
                not canonical
                or PurePosixPath(canonical).is_absolute()
                or any(p in ("", ".", "..") for p in canonical.split("/"))
                or canonical in members
            ):
                raise ValueError("Unsafe or duplicate uploads archive entry")
            members[canonical] = _archive_member_summary(archive, member)
    for name in members:
        if any(
            parent.as_posix() in members
            and not members[parent.as_posix()].get("directory")
            for parent in PurePosixPath(name).parents
            if parent.as_posix() != "."
        ):
            raise ValueError("Archive file/directory conflict")
    return members


def backup(dest: Path, info: dict[str, str]) -> None:
    dest.mkdir(mode=0o700, parents=True, exist_ok=False)
    ledger = dest / "helpers.jsonl"
    fd = os.open(ledger, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.close(fd)
    helper_info = {
        **info,
        "recovery_id": uuid.uuid4().hex,
        "recovery_token": secrets.token_hex(32),
        "helper_ledger": str(ledger),
    }
    summary = database_summary(info)
    with (dest / "database.dump").open("xb") as stream:
        transfer(
            [
                "docker",
                "exec",
                info["db_container"],
                "pg_dump",
                "-w",
                "-U",
                info["user"],
                "-d",
                info["database"],
                "-Fc",
            ],
            stream,
            reading=False,
        )
    with (dest / "uploads.tar.gz").open("xb") as stream:
        transfer(
            [
                *volume_args(helper_info, reading=False),
                "--numeric-owner",
                "-czf",
                "-",
                "-C",
                "/data",
                ".",
            ],
            stream,
            reading=False,
            info=helper_info,
        )
    if database_summary(info) != summary or target(info["project"]) != info:
        raise ValueError("Source changed during backup; discard this incomplete backup")
    manifest = {
        "version": 2,
        "database_summary": summary,
        "uploads": archive_summary(dest / "uploads.tar.gz"),
        "target": info,
        "sha256": {
            name: digest(dest / name) for name in ("database.dump", "uploads.tar.gz")
        },
    }
    fd, name = tempfile.mkstemp(prefix=".manifest-", dir=dest)
    with os.fdopen(fd, "w") as stream:
        json.dump(manifest, stream, indent=2)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(name, dest / "manifest.json")


def _recovery_identity(
    identifier: str, receipt: dict[str, Any], info: dict[str, str]
) -> dict[str, Any]:
    container = inspect("container", identifier)
    labels = container.get("Config", {}).get("Labels") or {}
    mounts = container.get("Mounts", [])
    cid = str(container.get("Id", ""))
    if (
        len(cid) != 64
        or any(c not in "0123456789abcdef" for c in cid)
        or (len(identifier) == 64 and identifier != cid)
        or container.get("Name") != "/" + receipt["planned_container"]
        or (not receipt.get("offline") and container.get("Image") != info["db_image"])
        or (
            receipt.get("offline")
            and not (
                container.get("Image") == info["db_image"]
                or container.get("Config", {}).get("Image") == info["db_image"]
            )
        )
        or not receipt.get("token")
        or labels.get("tomori.recovery") != receipt["id"]
        or labels.get("tomori.recovery-token") != receipt["token"]
        or container.get("HostConfig", {}).get("NetworkMode") != "none"
        or container.get("HostConfig", {}).get("PortBindings")
        or len(mounts) != 2
        or not any(
            m.get("Type") == "volume"
            and m.get("Name") == receipt["planned_volumes"][0]
            and m.get("Destination") == "/var/lib/postgresql/data"
            and m.get("RW")
            for m in mounts
        )
        or not any(
            m.get("Type") == "bind"
            and m.get("Source") == receipt["credential_file"]
            and m.get("Destination") == "/run/tomori-secret"
            and not m.get("RW")
            for m in mounts
        )
    ):
        raise ValueError("Recovery container identity mismatch")
    return container


def _copy_backup_inputs(dest: Path, private: Path) -> None:
    for name in ("manifest.json", "database.dump", "uploads.tar.gz"):
        fd = os.open(dest / name, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as source:
            if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                raise ValueError("Backup inputs must be regular files")
            with (private / name).open("xb") as copy:
                shutil.copyfileobj(source, copy)


def _read_backup_manifest(
    private: Path, *, allow_legacy: bool
) -> tuple[int, dict[str, Any]]:
    manifest = json.loads((private / "manifest.json").read_text())
    if not isinstance(manifest, dict):
        raise ValueError("Invalid backup manifest")
    version = manifest.get("version", 1)
    if type(version) is not int or version not in (1, 2):
        raise ValueError("Unsupported backup manifest version")
    if version == 1:
        if set(manifest) != {"target", "sha256"}:
            raise ValueError("Invalid legacy backup manifest")
        if not allow_legacy:
            raise ValueError("Version 1 backup requires --confirm-legacy-backup")
    elif set(manifest) != {
        "version",
        "target",
        "sha256",
        "uploads",
        "database_summary",
    }:
        raise ValueError("Invalid version 2 backup manifest")
    elif allow_legacy:
        raise ValueError("--confirm-legacy-backup is only for version 1 backups")
    if not isinstance(manifest["target"], dict) or not isinstance(
        manifest["sha256"], dict
    ):
        raise ValueError("Invalid backup target or checksum metadata")
    if set(manifest["sha256"]) != {"database.dump", "uploads.tar.gz"}:
        raise ValueError("Invalid backup checksum metadata")
    if version == 2 and (
        not isinstance(manifest["uploads"], dict)
        or not isinstance(manifest["database_summary"], dict)
        or set(manifest["database_summary"]) != {"tables", "sequences"}
        or not all(
            isinstance(value, dict) for value in manifest["database_summary"].values()
        )
    ):
        raise ValueError("Invalid backup verification metadata")
    return version, manifest


def _verify_backup_inputs(
    private: Path,
    manifest: dict[str, Any],
    info: dict[str, str],
    version: int,
    *,
    confirm_offline_source_lost: bool,
) -> dict[str, Any]:
    required = ("project", "user", "database", "volume")
    if any(
        not isinstance(manifest["target"].get(key), str) or not manifest["target"][key]
        for key in required
    ):
        raise ValueError("Invalid backup target metadata")
    for key in required:
        if key in info and manifest["target"][key] != info[key]:
            raise ValueError(f"Backup source mismatch: {key}")
        if key not in info:
            if not confirm_offline_source_lost:
                raise ValueError("Recovery source identity is unavailable")
            info[key] = manifest["target"][key]
    for name in ("database.dump", "uploads.tar.gz"):
        if digest(private / name) != manifest["sha256"][name]:
            raise ValueError("Backup checksum mismatch")
    expected_files = archive_summary(private / "uploads.tar.gz")
    if version == 2 and expected_files != manifest["uploads"]:
        raise ValueError("Backup upload metadata mismatch")
    if any(ch in info[key] for key in ("user", "database") for ch in "\r\n"):
        raise ValueError("Recovery database identifiers cannot contain newlines")
    image = manifest["target"].get("db_image")
    if confirm_offline_source_lost:
        if not isinstance(image, str):
            raise ValueError("Backup lacks recorded source image identity")
        info["db_image"] = image
    elif image is not None and image != info.get("db_image"):
        raise ValueError("Backup source mismatch: db_image")
    elif "db_image" not in info:
        raise ValueError("Source image identity is unavailable")
    return expected_files


def _allocate_recovery_volumes(
    recovery_id: str, receipt: dict[str, Any], record: Callable[[], None]
) -> tuple[list[str], list[str], str]:
    token = secrets.token_hex(32)
    labels = [
        "--label",
        "tomori.recovery=" + recovery_id,
        "--label",
        "tomori.recovery-token=" + token,
    ]
    volumes = [
        "tomori-recovery-" + recovery_id + suffix for suffix in ("-pg", "-uploads")
    ]
    receipt.update(
        token=token,
        planned_volumes=volumes,
        planned_container="tomori-recovery-" + recovery_id,
    )
    record()
    for volume in volumes:
        run(["docker", "volume", "create", *labels, volume], capture_output=True)
        meta = inspect("volume", volume)
        if (
            meta["Name"] != volume
            or meta["Driver"] != "local"
            or meta.get("Options")
            or (meta.get("Labels") or {}).get("tomori.recovery-token") != token
            or (meta.get("Labels") or {}).get("tomori.recovery") != recovery_id
        ):
            raise ValueError("New recovery volume identity mismatch")
        receipt["volumes"].append(volume)
        record()
    return volumes, labels, token


def _start_recovery_database(
    recovery: Path,
    info: dict[str, str],
    receipt: dict[str, Any],
    record: Callable[[], None],
) -> dict[str, str]:
    recovery_id = receipt["id"]
    volumes, labels, token = _allocate_recovery_volumes(recovery_id, receipt, record)
    credential = secrets.token_urlsafe(36)
    credential_path = recovery / "postgres-password"
    fd = os.open(credential_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as credential_stream:
        credential_stream.write(credential + "\n")
    receipt.update(
        credential_file=str(credential_path),
        uploads_volume=volumes[1],
        database=info["database"],
        user=info["user"],
    )
    record()
    create = [
        "docker",
        "create",
        "--name",
        "tomori-recovery-" + recovery_id,
        *labels,
        "--pull=never",
        "--network",
        "none",
        "--env",
        "POSTGRES_USER=" + info["user"],
        "--env",
        "POSTGRES_DB=" + info["database"],
        "--env",
        "POSTGRES_PASSWORD_FILE=/run/tomori-secret",
        "--mount",
        f"type=bind,source={credential_path},target=/run/tomori-secret,readonly",
        "--mount",
        f"type=volume,source={volumes[0]},target=/var/lib/postgresql/data,volume-nocopy",
        "--entrypoint",
        "/usr/local/bin/docker-entrypoint.sh",
        info["db_image"],
        "postgres",
    ]
    cid = output(create)
    receipt.update(
        container=cid,
        status="allocated",
        credential_file=str(credential_path),
        database=info["database"],
        user=info["user"],
        uploads_volume=volumes[1],
    )
    record()
    _recovery_identity(cid, receipt, info)
    run(["docker", "start", cid], capture_output=True)
    target_info = {
        **info,
        "db_container": cid,
        "volume": volumes[1],
        "recovery_id": recovery_id,
        "recovery_token": token,
        "helper_ledger": receipt["helper_ledger"],
    }
    return target_info


def _verify_empty_recovery_database(target_info: dict[str, str]) -> None:
    cid = target_info["db_container"]
    for _ in range(60):
        ready = subprocess.run(
            [
                "docker",
                "exec",
                cid,
                "pg_isready",
                "-h",
                "127.0.0.1",
                "-U",
                target_info["user"],
                "-d",
                target_info["database"],
            ],
            capture_output=True,
            timeout=5,
        )
        if ready.returncode == 0:
            break
        time.sleep(1)
    else:
        raise RuntimeError("Recovery database initialization did not become ready")
    identity = json.loads(
        output(
            [
                "docker",
                "exec",
                cid,
                "psql",
                "-X",
                "-w",
                "-U",
                target_info["user"],
                "-d",
                target_info["database"],
                "-Atc",
                "SELECT json_build_array(current_user, current_database(), "
                "pg_is_in_recovery())",
            ]
        )
    )
    if identity != [target_info["user"], target_info["database"], False]:
        raise ValueError("Recovery database identity mismatch")
    if database_summary(target_info) != {"tables": {}, "sequences": {}}:
        raise ValueError("New recovery database is unexpectedly populated")


def _restore_database(private: Path, target_info: dict[str, str]) -> None:
    with (private / "database.dump").open("rb") as stream:
        transfer(
            [
                "docker",
                "exec",
                "-i",
                target_info["db_container"],
                "pg_restore",
                "-w",
                "-U",
                target_info["user"],
                "-d",
                target_info["database"],
                "--exit-on-error",
                "--single-transaction",
            ],
            stream,
            reading=True,
        )


def _restore_uploads(private: Path, target_info: dict[str, str]) -> None:
    with (private / "uploads.tar.gz").open("rb") as stream:
        transfer(
            [
                *volume_args(target_info, reading=True),
                "--numeric-owner",
                "-pxzf",
                "-",
                "-C",
                "/data",
            ],
            stream,
            reading=True,
            info=target_info,
        )


def _verify_recovered_uploads(
    private: Path, target_info: dict[str, str], expected_files: dict[str, Any]
) -> None:
    access_check = volume_args(target_info, reading=True)
    entrypoint = access_check.index("--entrypoint")
    access_check[entrypoint:entrypoint] = ["--user", "10001:10001"]
    access_check[access_check.index("--entrypoint") + 1] = "sh"
    with open(os.devnull, "rb") as empty_input:
        transfer(
            [*access_check, "-c", "test -w /data && test -x /data"],
            empty_input,
            reading=True,
            info=target_info,
        )
    readback = private / "readback.tar"
    read_args = volume_args(target_info, reading=False)
    read_args[read_args.index("--entrypoint") : read_args.index("--entrypoint")] = [
        "--user",
        "10001:10001",
    ]
    with readback.open("xb") as readback_stream:
        transfer(
            [*read_args, "--numeric-owner", "-cf", "-", "-C", "/data", "."],
            readback_stream,
            reading=False,
            info=target_info,
        )
    if archive_summary(readback) != expected_files:
        raise ValueError("Recovered upload file contents differ from backup")


def _rotate_recovery_epoch(target_info: dict[str, str]) -> dict[str, Any]:
    epoch_args = [
        "docker",
        "exec",
        target_info["db_container"],
        "psql",
        "-X",
        "-w",
        "-q",
        "-v",
        "ON_ERROR_STOP=1",
        "-U",
        target_info["user"],
        "-d",
        target_info["database"],
        "-Atc",
    ]
    has_epoch = output(
        [*epoch_args, "SELECT to_regclass('public.operation_epoch') IS NOT NULL"]
    )
    if has_epoch == "t":
        epochs = json.loads(
            output(
                [
                    *epoch_args,
                    "SELECT coalesce(json_agg(epoch::text),'[]'::json) "
                    "FROM public.operation_epoch",
                ]
            )
        )
        if not isinstance(epochs, list) or len(epochs) != 1:
            raise ValueError("Recovery operation epoch singleton is invalid")
        old_epoch = str(uuid.UUID(epochs[0]))
        fresh_epoch = str(uuid.uuid4())
        if fresh_epoch == old_epoch:
            raise ValueError("Recovery epoch must change")
        output(
            [
                *epoch_args,
                "BEGIN; DO $rotation$ DECLARE affected integer; BEGIN "
                "PERFORM epoch FROM public.operation_epoch WHERE id=1 "
                f"AND epoch='{old_epoch}'::uuid FOR UPDATE; "
                "IF NOT FOUND THEN RAISE EXCEPTION 'Recovery epoch changed'; END IF; "
                f"UPDATE public.operation_epoch SET epoch='{fresh_epoch}'::uuid "
                "WHERE id=1 "
                f"AND epoch='{old_epoch}'::uuid; GET DIAGNOSTICS affected = ROW_COUNT; "
                "IF affected <> 1 THEN RAISE EXCEPTION 'Recovery epoch row count'; "
                "END IF; "
                "END $rotation$; COMMIT;",
            ]
        )
        if (
            output(
                [
                    *epoch_args,
                    "SELECT epoch::text FROM public.operation_epoch WHERE id=1",
                ]
            )
            != fresh_epoch
        ):
            raise ValueError("Recovery epoch readback failed")
        return {
            "old": old_epoch,
            "fresh": fresh_epoch,
            "rotated": True,
        }
    elif has_epoch == "f":
        return {"rotated": False, "reason": "table absent"}
    else:
        raise ValueError("Could not verify recovery epoch table")


def _record_failed_recovery(
    receipt_path: Path,
    info: dict[str, str],
    receipt: dict[str, Any],
    record: Callable[[], None],
) -> None:
    receipt["status"] = "failed-do-not-use"
    cleanup_errors: list[str] = []

    def record_failure() -> None:
        try:
            record()
        except BaseException as record_error:
            cleanup_errors.append("receipt: " + type(record_error).__name__)

    record_failure()
    for planned_volume in receipt.get("planned_volumes", []):
        try:
            meta = inspect("volume", planned_volume)
            if (
                meta.get("Name") == planned_volume
                and meta.get("Driver") == "local"
                and not meta.get("Options")
                and receipt.get("token")
                and (meta.get("Labels") or {}).get("tomori.recovery-token")
                == receipt["token"]
                and (meta.get("Labels") or {}).get("tomori.recovery") == receipt["id"]
                and planned_volume not in receipt["volumes"]
            ):
                receipt["volumes"].append(planned_volume)
                record_failure()
        except BaseException as inspect_error:
            cleanup_errors.append("volume inspection: " + type(inspect_error).__name__)
    if not receipt.get("container") and receipt.get("planned_container"):
        try:
            meta = _recovery_identity(receipt["planned_container"], receipt, info)
            receipt["container"] = meta["Id"]
            record_failure()
        except BaseException as inspect_error:
            cleanup_errors.append(
                "container inspection: " + type(inspect_error).__name__
            )
    container_id = receipt.get("container")
    if container_id:
        try:
            _recovery_identity(container_id, receipt, info)
            run(["docker", "stop", container_id], capture_output=True)
            receipt["container_stopped"] = True
        except BaseException as stop_error:
            receipt["container_stopped"] = False
            receipt["stop_error"] = type(stop_error).__name__
            cleanup_errors.append("container stop: " + type(stop_error).__name__)
    receipt["cleanup_errors"] = cleanup_errors
    record_failure()
    try:
        print(
            f"Recovery failed; source was not modified. "
            "Do not start services against these "
            f"new resources. Review and discard only the resources in {receipt_path}.",
            flush=True,
        )
    except BaseException as print_error:
        cleanup_errors.append("failure output: " + type(print_error).__name__)


def _offline_recovery_info(manifest: dict[str, Any]) -> dict[str, str]:
    target = manifest["target"]
    if not (
        isinstance(target.get("db_image"), str)
        and (
            target["db_image"].startswith("sha256:")
            and len(target["db_image"]) == 71
            and all(
                char in "0123456789abcdef" for char in target["db_image"][7:]
            )
        )
    ):
        raise ValueError("Backup lacks recorded source image identity")
    return {
        "project": target["project"],
        "user": target["user"],
        "database": target["database"],
        "volume": target["volume"],
        "db_image": target["db_image"],
    }


def restore(
    dest: Path,
    info: dict[str, str],
    *,
    allow_legacy: bool = False,
    confirm_offline_source_lost: bool = False,
) -> None:
    """Restore into isolated resources for manual acceptance."""
    recovery_id = uuid.uuid4().hex
    recovery = dest.parent / ("tomori-recovery-" + recovery_id)
    recovery.mkdir(mode=0o700, exist_ok=False)
    receipt_path = recovery / "recovery.json"
    ledger = recovery / "helpers.jsonl"
    fd = os.open(ledger, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.close(fd)
    receipt: dict[str, Any] = {
        "helper_ledger": str(ledger),
        "status": "preflight",
        "id": recovery_id,
        "source": info,
        "volumes": [],
        "container": None,
    }

    def record() -> None:
        fd, name = tempfile.mkstemp(prefix=".receipt-", dir=recovery)
        with os.fdopen(fd, "w") as stream:
            json.dump(receipt, stream, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, receipt_path)

    record()
    print(f"Recovery receipt (private): {receipt_path}", flush=True)
    try:
        with tempfile.TemporaryDirectory(prefix="verified-", dir=recovery) as temporary:
            private = Path(temporary)
            _copy_backup_inputs(dest, private)
            version, manifest = _read_backup_manifest(
                private, allow_legacy=allow_legacy
            )
            receipt.update(backup_version=version, database_baseline_verified=False)
            record()
            expected_files = _verify_backup_inputs(
                private,
                manifest,
                info,
                version,
                confirm_offline_source_lost=confirm_offline_source_lost,
            )
            if confirm_offline_source_lost:
                info = _offline_recovery_info(manifest)
                receipt["offline"] = True
                receipt["source"] = info
            elif "db_image" not in info:
                raise ValueError("Source image identity is unavailable")
            target_info = _start_recovery_database(recovery, info, receipt, record)
            _verify_empty_recovery_database(target_info)
            receipt["status"] = "restoring-database"
            record()
            _restore_database(private, target_info)
            receipt["status"] = "restoring-uploads"
            record()
            _restore_uploads(private, target_info)
            receipt["status"] = "verifying"
            record()
            if version == 2:
                if database_summary(target_info) != manifest["database_summary"]:
                    raise ValueError(
                        "Recovered table counts or sequence states differ from backup"
                    )
                receipt["database_baseline_verified"] = True
            _verify_recovered_uploads(private, target_info, expected_files)
            receipt["operation_epoch"] = _rotate_recovery_epoch(target_info)
            receipt["status"] = "awaiting-manual-acceptance"
            record()
            database_check = (
                "Table counts and sequence states matched."
                if version == 2
                else "Legacy backup: table counts and sequence states "
                "were not compared."
            )
            print(
                f"Upload bytes matched. {database_check} "
                "Recovery database credential file (private): "
                f"{receipt['credential_file']}. "
                "No service was switched; "
                "manually review the private receipt, keep writers stopped "
                "and old instances "
                "drained, and rotate JWT_SECRET_KEY before switching. "
                + (
                    "Operation epoch rotated."
                    if receipt["operation_epoch"]["rotated"]
                    else "Operation epoch table absent; no epoch was rotated."
                )
            )
    except BaseException:
        _record_failed_recovery(receipt_path, info, receipt, record)
        raise


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("target", "backup", "restore"))
    parser.add_argument("--project", required=True)
    parser.add_argument("--directory", type=Path)
    parser.add_argument("--expect-user")
    parser.add_argument("--expect-database")
    parser.add_argument("--expect-volume")
    parser.add_argument("--confirm-legacy-backup", action="store_true")
    parser.add_argument(
        "--confirm-offline-source-lost",
        action="store_true",
        help=(
            "Confirm the recorded source stack is unavailable and restore only "
            "into new isolated resources."
        ),
    )
    parser.add_argument(
        "--confirm-all-writers-stopped",
        action="store_true",
        help=(
            "Confirm all external database and upload writers remain stopped "
            "throughout backup."
        ),
    )
    args = parser.parse_args()
    if args.confirm_legacy_backup and args.action != "restore":
        parser.error("--confirm-legacy-backup is only valid for restore")
    if args.confirm_offline_source_lost and args.action != "restore":
        parser.error("--confirm-offline-source-lost is only valid for restore")
    if args.action == "backup" and not args.confirm_all_writers_stopped:
        parser.error(
            "Backup requires --confirm-all-writers-stopped for the entire backup window"
        )
    if args.confirm_offline_source_lost:
        info = {"project": args.project}
        info.update(
            (key, value)
            for key in ("user", "database", "volume")
            if (value := getattr(args, "expect_" + key)) is not None
        )
    else:
        info = target(args.project)
        print(json.dumps(info, ensure_ascii=False), flush=True)
    if args.action == "target":
        return
    if args.confirm_offline_source_lost:
        if not args.directory:
            parser.error("Provide a backup directory")
    elif not args.directory or any(
        getattr(args, "expect_" + key) != info[key]
        for key in ("user", "database", "volume")
    ):
        parser.error(
            "Provide directory and exact "
            "--expect-user/--expect-database/--expect-volume"
        )
    dest = args.directory.resolve()
    if dest.is_relative_to(ROOT):
        parser.error("Backup directory must be outside the repository")
    if args.action == "backup":
        backup(dest, info)
    else:
        restore(
            dest,
            info,
            allow_legacy=args.confirm_legacy_backup,
            confirm_offline_source_lost=args.confirm_offline_source_lost,
        )
    if args.action == "backup":
        print("Backup completed; validate the backup before restarting writers.")


if __name__ == "__main__":
    main()
