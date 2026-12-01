"""Cross-platform pure-Python E2E lease, 4-port preflight, and `tomori_test` DB guard.

Implements E2E environment preflight and mutual exclusion using stdlib + `psycopg`:
- Atomic directory lease at `.team/runtime/e2e.lock` with JSON owner/PID/timestamp metadata.
- Full 4-port preflight covering both main E2E (`18142`, `15174`) and `strict_custom`
  vision-fallback E2E (`18143`, `15175`).
- Real PostgreSQL connectivity and database-name verification against `tomori_test`.

CLI usage:
  uv run --no-sync --project src/backend python tests/integration/e2e/guard.py status
  uv run --no-sync --project src/backend python tests/integration/e2e/guard.py claim
  uv run --no-sync --project src/backend python tests/integration/e2e/guard.py release
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import socket
import sys
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TextIO

import psycopg

REPO_ROOT = Path(__file__).resolve().parents[3]
for _path_entry in (str(REPO_ROOT / "src" / "backend"), str(REPO_ROOT / "tests")):
    if _path_entry not in sys.path:
        sys.path.insert(0, _path_entry)
DEFAULT_LOCK_DIR = REPO_ROOT / ".team" / "runtime" / "e2e.lock"


def default_e2e_database_url() -> str:
    """Build the isolated test URL from the public example configuration."""
    import yaml
    from sqlalchemy.engine import URL

    values = yaml.safe_load((REPO_ROOT / "config/application.example.yml").read_text())
    return URL.create(
        "postgresql+psycopg",
        username=str(values["TOMORI_PG_USER"]),
        password=str(values["TOMORI_PG_PASSWORD"]),
        host="127.0.0.1",
        port=25432,
        database="tomori_test",
    ).render_as_string(hide_password=False)


DEFAULT_E2E_DATABASE_URL = default_e2e_database_url()

E2E_BACKEND_PORT = 18142
E2E_FRONTEND_PORT = 15174
STRICT_VISION_BACKEND_PORT = 18143
STRICT_VISION_FRONTEND_PORT = 15175

E2E_PORTS: tuple[tuple[int, str], ...] = (
    (E2E_BACKEND_PORT, "backend-e2e"),
    (E2E_FRONTEND_PORT, "frontend-e2e"),
    (STRICT_VISION_BACKEND_PORT, "strict-vision-backend-e2e"),
    (STRICT_VISION_FRONTEND_PORT, "strict-vision-frontend-e2e"),
)


@contextlib.contextmanager
def interprocess_file_lock(lock_path: Path) -> Iterator[None]:
    """Cross-platform exclusive file lock (`fcntl.flock` on POSIX, `msvcrt` on Windows)."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    if sys.platform == "win32":
        import msvcrt

        with lock_path.open("a+b") as handle:
            handle.seek(0)
            if handle.tell() == 0:
                handle.write(b"\0")
                handle.flush()
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        with lock_path.open("w", encoding="utf-8") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def is_port_listening(
    port: int, *, host: str = "127.0.0.1", timeout: float = 0.5
) -> bool:
    """Return True if a TCP listener accepts connections on `port` (IPv4 or IPv6 loopback)."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock4:
        sock4.settimeout(timeout)
        if sock4.connect_ex((host, port)) == 0:
            return True

    if host == "127.0.0.1" and socket.has_ipv6:
        try:
            with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as sock6:
                sock6.settimeout(timeout)
                if sock6.connect_ex(("::1", port)) == 0:
                    return True
        except OSError:
            return False

    return False


def find_listening_ports(
    ports: Sequence[tuple[int, str]] = E2E_PORTS,
) -> list[tuple[int, str]]:
    """Return every `(port, label)` from `ports` that currently has an active listener."""
    return [(port, label) for port, label in ports if is_port_listening(port)]


def _to_psycopg_conninfo(raw_url: str) -> str:
    if raw_url.startswith("postgresql+psycopg://"):
        return "postgresql://" + raw_url.removeprefix("postgresql+psycopg://")
    if raw_url.startswith("postgresql+"):
        _, rest = raw_url.split("://", 1)
        return f"postgresql://{rest}"
    return raw_url


def resolve_e2e_database_url(explicit_url: str | None = None) -> str:
    """Resolve and validate the isolated `tomori_test` PostgreSQL URL."""
    for path_entry in (str(REPO_ROOT / "src" / "backend"), str(REPO_ROOT / "tests")):
        if path_entry not in sys.path:
            sys.path.insert(0, path_entry)
    from integration.conftest import validate_test_database_url

    raw = (
        explicit_url
        or os.environ.get("E2E_DATABASE_URL")
        or os.environ.get("TEST_DATABASE_URL")
        or DEFAULT_E2E_DATABASE_URL
    )
    return validate_test_database_url(raw)


def verify_tomori_test_db(
    raw_url: str | None = None,
    *,
    connect_timeout: int = 5,
) -> tuple[str, str]:
    """Connect to `tomori_test` via `psycopg` and execute a live verification query."""
    validated_url = resolve_e2e_database_url(raw_url)
    conninfo = _to_psycopg_conninfo(validated_url)
    with (
        psycopg.connect(conninfo, connect_timeout=connect_timeout) as conn,
        conn.cursor() as cur,
    ):
        cur.execute("SELECT current_database(), current_user")
        row = cur.fetchone()
    if row is None or str(row[0]) != "tomori_test":
        actual = None if row is None else row[0]
        raise RuntimeError(f"Expected connected database 'tomori_test', got {actual!r}")
    return str(row[0]), str(row[1])


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        return True
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def read_lock_metadata(lock_dir: Path = DEFAULT_LOCK_DIR) -> dict[str, Any] | None:
    """Read JSON metadata (or legacy `owner.env`) from an active `e2e.lock` directory."""
    meta_json = lock_dir / "owner.json"
    if meta_json.is_file():
        try:
            loaded = json.loads(meta_json.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                return loaded
        except (OSError, json.JSONDecodeError):
            return None

    legacy_env = lock_dir / "owner.env"
    if legacy_env.is_file():
        parsed: dict[str, Any] = {}
        try:
            for line in legacy_env.read_text(encoding="utf-8").splitlines():
                if "=" in line:
                    key, val = line.split("=", 1)
                    parsed[key.strip().lower()] = val.strip()
        except OSError:
            return None
        if "pid" in parsed and str(parsed["pid"]).isdigit():
            parsed["pid"] = int(parsed["pid"])
        return parsed

    return None


def _cleanup_lock_dir(lock_dir: Path) -> None:
    for filename in ("owner.json", "owner.env"):
        candidate = lock_dir / filename
        if candidate.exists():
            candidate.unlink()
    lock_dir.rmdir()


def _emit(stream: TextIO | None, message: str) -> None:
    target = stream if stream is not None else sys.stdout
    target.write(message + "\n")
    target.flush()


def claim_e2e(
    owner: str | None = None,
    *,
    lock_dir: Path = DEFAULT_LOCK_DIR,
    db_url: str | None = None,
    ports: Sequence[tuple[int, str]] = E2E_PORTS,
    stream: TextIO | None = None,
) -> int:
    """Verify 4 E2E ports + `tomori_test` readiness and atomically acquire `e2e.lock`."""
    effective_owner = owner.strip() if owner and owner.strip() else f"pid-{os.getpid()}"
    lock_dir.parent.mkdir(parents=True, exist_ok=True)

    try:
        lock_dir.mkdir(exist_ok=False)
    except FileExistsError:
        meta = read_lock_metadata(lock_dir) or {}
        held_owner = meta.get("owner", "unknown")
        held_pid = meta.get("pid")
        held_host = meta.get("hostname", "unknown")
        held_at = meta.get("acquired_at", "unknown")
        alive_note = ""
        if isinstance(held_pid, int) and held_host == socket.gethostname():
            alive = _pid_is_alive(held_pid)
            alive_note = f", pid_alive={alive}"
        _emit(
            stream,
            f"[e2e-guard] ERROR: E2E lock already held at {lock_dir} "
            f"(owner={held_owner!r}, pid={held_pid!r}, host={held_host!r}, "
            f"acquired_at={held_at!r}{alive_note}). "
            "Use `uv run --no-sync --project src/backend python tests/integration/e2e/guard.py "
            "release --force` if stale.",
        )
        return 1

    try:
        metadata = {
            "owner": effective_owner,
            "pid": os.getpid(),
            "hostname": socket.gethostname(),
            "acquired_at": datetime.now(UTC).isoformat(),
        }
        (lock_dir / "owner.json").write_text(
            json.dumps(metadata, indent=2),
            encoding="utf-8",
        )

        busy = find_listening_ports(ports)
        if busy:
            formatted = ", ".join(f"{port} ({label})" for port, label in busy)
            _emit(
                stream,
                f"[e2e-guard] ERROR: E2E port(s) already in use: {formatted}",
            )
            _cleanup_lock_dir(lock_dir)
            return 1

        try:
            db_name, db_user = verify_tomori_test_db(db_url)
        except Exception as exc:  # noqa: BLE001 — guard CLI reports any DB failure as exit 1
            _emit(
                stream,
                f"[e2e-guard] ERROR: PostgreSQL tomori_test check failed: {exc}",
            )
            _cleanup_lock_dir(lock_dir)
            return 1
    except BaseException:
        with contextlib.suppress(OSError):
            _cleanup_lock_dir(lock_dir)
        raise

    port_list = "/".join(str(port) for port, _ in ports)
    _emit(
        stream,
        f"[e2e-guard] E2E window claimed by {effective_owner!r} "
        f"(ports {port_list} free, db={db_name}, user={db_user}).",
    )
    return 0


def release_e2e(
    owner: str | None = None,
    *,
    force: bool = False,
    lock_dir: Path = DEFAULT_LOCK_DIR,
    ports: Sequence[tuple[int, str]] = E2E_PORTS,
    stream: TextIO | None = None,
) -> int:
    """Verify E2E ports are stopped and release `e2e.lock`."""
    expected_owner = owner.strip() if owner and owner.strip() else ""

    if not lock_dir.exists():
        _emit(stream, f"[e2e-guard] no active E2E lock at {lock_dir}.")
        if not force:
            busy = find_listening_ports(ports)
            if busy:
                formatted = ", ".join(f"{port} ({label})" for port, label in busy)
                _emit(
                    stream,
                    f"[e2e-guard] ERROR: E2E port(s) still listening: {formatted}",
                )
                return 1
        return 0

    meta = read_lock_metadata(lock_dir)
    if expected_owner and not force and meta is not None:
        recorded_owner = str(meta.get("owner", "")).strip()
        if recorded_owner and recorded_owner != expected_owner:
            _emit(
                stream,
                f"[e2e-guard] ERROR: E2E lock owned by {recorded_owner!r}, "
                f"not {expected_owner!r}. Pass --force to override.",
            )
            return 1

    if not force:
        busy = find_listening_ports(ports)
        if busy:
            formatted = ", ".join(f"{port} ({label})" for port, label in busy)
            _emit(
                stream,
                f"[e2e-guard] ERROR: E2E port(s) still listening before release: {formatted}",
            )
            return 1

    try:
        _cleanup_lock_dir(lock_dir)
    except OSError as exc:
        _emit(stream, f"[e2e-guard] ERROR: failed to remove {lock_dir}: {exc}")
        return 1

    _emit(stream, f"[e2e-guard] E2E window released ({lock_dir}).")
    return 0


def status_e2e(
    *,
    lock_dir: Path = DEFAULT_LOCK_DIR,
    db_url: str | None = None,
    ports: Sequence[tuple[int, str]] = E2E_PORTS,
    stream: TextIO | None = None,
) -> int:
    """Inspect current E2E lock state, all 4 E2E ports, and `tomori_test` connectivity."""
    if lock_dir.exists():
        meta = read_lock_metadata(lock_dir) or {}
        held_pid = meta.get("pid")
        alive_str = (
            str(_pid_is_alive(held_pid))
            if isinstance(held_pid, int)
            and meta.get("hostname") == socket.gethostname()
            else "unknown"
        )
        _emit(
            stream,
            f"[e2e-guard] lock: HELD at {lock_dir} "
            f"(owner={meta.get('owner', 'unknown')!r}, pid={held_pid!r}, "
            f"pid_alive={alive_str}, acquired_at={meta.get('acquired_at', 'unknown')!r})",
        )
    else:
        _emit(stream, f"[e2e-guard] lock: FREE ({lock_dir})")

    for port, label in ports:
        state = "LISTENING" if is_port_listening(port) else "FREE"
        _emit(stream, f"[e2e-guard] port {port} ({label}): {state}")

    try:
        db_name, db_user = verify_tomori_test_db(db_url)
        _emit(stream, f"[e2e-guard] db: READY (database={db_name}, user={db_user})")
        return 0
    except Exception as exc:  # noqa: BLE001 — status command reports DB error cleanly
        _emit(stream, f"[e2e-guard] db: UNREACHABLE ({exc})")
        return 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python tests/integration/e2e/guard.py",
        description="Pure-Python E2E lease, 4-port preflight, and tomori_test connectivity guard",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser(
        "status",
        help="Show E2E lock metadata, 4-port status, and tomori_test readiness",
    )

    claim_p = sub.add_parser(
        "claim", help="Verify 4 E2E ports + tomori_test and acquire e2e.lock"
    )
    claim_p.add_argument("--owner", default=None, help="Lease owner identifier")
    claim_p.add_argument("--lock-dir", type=Path, default=DEFAULT_LOCK_DIR)

    rel_p = sub.add_parser(
        "release", help="Verify 4 E2E ports stopped and release e2e.lock"
    )
    rel_p.add_argument("--owner", default=None, help="Expected lease owner identifier")
    rel_p.add_argument(
        "--force", action="store_true", help="Skip owner and port checks"
    )
    rel_p.add_argument("--lock-dir", type=Path, default=DEFAULT_LOCK_DIR)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "status":
        return status_e2e()
    if args.command == "claim":
        return claim_e2e(owner=args.owner, lock_dir=args.lock_dir)
    if args.command == "release":
        return release_e2e(
            owner=args.owner, force=bool(args.force), lock_dir=args.lock_dir
        )
    return 2  # pragma: no cover


if __name__ == "__main__":
    raise SystemExit(main())
