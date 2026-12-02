"""Back up or restore a stopped Compose stack using verified database and volume targets."""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import tarfile
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO

ROOT = Path(__file__).resolve().parents[3]
COMPOSE = ROOT / "src/backend/compose.yaml"


def run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
    return subprocess.run(args, check=True, **kwargs)


def output(args: list[str]) -> str:
    return str(run(args, capture_output=True, text=True).stdout).strip()


def inspect(kind: str, name: str) -> dict[str, Any]:
    return dict(json.loads(output(["docker", kind, "inspect", name]))[0])


def target(project: str) -> dict[str, str]:
    compose = ["docker", "compose", "-f", str(COMPOSE), "-p", project]
    ids: dict[str, str] = {}
    for service in ("db", "backend"):
        found = output([*compose, "ps", "-a", "-q", service]).splitlines()
        if len(found) != 1:
            raise ValueError(f"Expected exactly one existing {service} container")
        info = inspect("container", found[0])
        labels = info["Config"]["Labels"]
        if (
            labels.get("com.docker.compose.project") != project
            or labels.get("com.docker.compose.service") != service
        ):
            raise ValueError("Container identity mismatch")
        if bool(info["State"]["Running"]) != (service == "db"):
            raise ValueError("Database must run and backend must be stopped")
        ids[service] = str(info["Id"])
        if service == "db":
            db_image = str(info["Image"])
            if inspect("image", db_image)["Id"] != db_image:
                raise ValueError("Database image identity mismatch")
        if service == "backend":
            mounts = [m for m in info["Mounts"] if m["Destination"] == "/app/uploads"]
            if len(mounts) != 1 or mounts[0]["Type"] != "volume":
                raise ValueError("Expected an existing uploads named volume")
            volume = str(mounts[0]["Name"])
            # The stopped backend retains a reference, preventing removal of this volume.
            inspect("volume", volume)
    for service in ("frontend", "init"):
        for cid in output([*compose, "ps", "-a", "-q", service]).splitlines():
            if inspect("container", cid)["State"]["Running"]:
                raise ValueError(f"Stop {service} before backup or restore")
    cfg = json.loads(
        output(
            [
                "docker",
                "exec",
                ids["db"],
                "python3",
                "-c",
                "import json; from tomori.settings import PostgresSettings; "
                "s=PostgresSettings(); print(json.dumps([s.tomori_pg_user,s.tomori_pg_db]))",
            ]
        )
    )
    identity = json.loads(
        output(
            [
                "docker",
                "exec",
                ids["db"],
                "psql",
                "-X",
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
    return {
        "project": project,
        "user": cfg[0],
        "database": cfg[1],
        "volume": volume,
        "db_container": ids["db"],
        "db_image": db_image,
        "backend_container": ids["backend"],
    }


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def volume_args(info: dict[str, str], *, reading: bool) -> list[str]:
    image = info["db_image"]
    if not image.startswith("sha256:") or len(image) != 71:
        raise ValueError("Expected a local immutable database image ID")
    mount = f"type=volume,source={info['volume']},target=/data"
    if not reading:
        mount += ",readonly"
    return [
        "docker",
        "run",
        "--rm",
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


def transfer(args: list[str], stream: BinaryIO, *, reading: bool) -> None:
    run(args, **({"stdin": stream} if reading else {"stdout": stream}))


def backup(dest: Path, info: dict[str, str]) -> None:
    dest.mkdir(mode=0o700, parents=True, exist_ok=False)
    with (dest / "database.dump").open("xb") as stream:
        transfer(
            [
                "docker",
                "exec",
                info["db_container"],
                "pg_dump",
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
            [*volume_args(info, reading=False), "-czf", "-", "-C", "/data", "."],
            stream,
            reading=False,
        )
    manifest = {
        "target": info,
        "sha256": {name: digest(dest / name) for name in ("database.dump", "uploads.tar.gz")},
    }
    (dest / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")


def restore(dest: Path, info: dict[str, str]) -> None:
    manifest = json.loads((dest / "manifest.json").read_text())
    for key in ("project", "user", "database", "volume"):
        if manifest["target"][key] != info[key]:
            raise ValueError(f"Backup target mismatch: {key}")
    for name in ("database.dump", "uploads.tar.gz"):
        if digest(dest / name) != manifest["sha256"][name]:
            raise ValueError(f"Backup checksum mismatch: {name}")
    with tarfile.open(dest / "uploads.tar.gz", "r:gz") as archive:
        for member in archive:
            path = PurePosixPath(member.name)
            if path.is_absolute() or ".." in path.parts or not (member.isfile() or member.isdir()):
                raise ValueError("Uploads archive contains an unsafe entry")
    extract = [*volume_args(info, reading=True), "-xzf", "-", "-C", "/data"]
    with (dest / "database.dump").open("rb") as stream:
        transfer(
            [
                "docker",
                "exec",
                "-i",
                info["db_container"],
                "pg_restore",
                "-U",
                info["user"],
                "--exit-on-error",
                "--single-transaction",
                "--clean",
                "--if-exists",
                "-d",
                info["database"],
            ],
            stream,
            reading=True,
        )
    # A failed pg_restore raises before this extraction can run.
    with (dest / "uploads.tar.gz").open("rb") as stream:
        transfer(
            extract,
            stream,
            reading=True,
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("target", "backup", "restore"))
    parser.add_argument("--project", required=True)
    parser.add_argument("--directory", type=Path)
    parser.add_argument("--expect-user")
    parser.add_argument("--expect-database")
    parser.add_argument("--expect-volume")
    args = parser.parse_args()
    info = target(args.project)
    print(json.dumps(info, ensure_ascii=False), flush=True)
    if args.action == "target":
        return
    if not args.directory or any(
        getattr(args, "expect_" + key) != info[key] for key in ("user", "database", "volume")
    ):
        parser.error("Provide directory and exact --expect-user/--expect-database/--expect-volume")
    dest = args.directory.resolve()
    if dest.is_relative_to(ROOT):
        parser.error("Backup directory must be outside the repository")
    if args.action == "backup":
        backup(dest, info)
    else:
        restore(dest, info)
    print("Completed; keep writers stopped until verification succeeds.")


if __name__ == "__main__":
    main()
