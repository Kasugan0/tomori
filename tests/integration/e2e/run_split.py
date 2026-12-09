"""Run the browser sync, async, and seed suites in isolated processes.

Usage:
  uv run --no-sync --project src/backend python\
 tests/integration/e2e/run_split.py --log-dir logs
  uv run --no-sync --project src/backend python\
 tests/integration/e2e/run_split.py --guard-status
  uv run --no-sync --project src/backend python\
 tests/integration/e2e/run_split.py --claim-lock
  uv run --no-sync --project src/backend python\
 tests/integration/e2e/run_split.py --release-lock

Each test process has a separate baseline, logs, screenshots, and\
 pure-Python 4-port E2E lease.
"""

from __future__ import annotations

import argparse
import contextlib
import inspect
import json
import os
import signal
import subprocess
import sys
from collections.abc import Sequence
from importlib.metadata import version
from pathlib import Path
from typing import Any

import pytest
from pytest_asyncio.plugin import PytestAsyncioFunction

ROOT = Path(__file__).resolve().parents[3]
BACKEND_ROOT = ROOT / "src" / "backend"
PYTEST_CONFIG_PATH = BACKEND_ROOT / "pyproject.toml"
for _entry in (str(BACKEND_ROOT), str(ROOT / "tests")):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

from integration.e2e import guard as e2e_guard  # noqa: E402

SUPPORTED_PYTEST_ASYNCIO = "1.5.0"
COLLECT_TIMEOUT = 300
GROUP_TIMEOUT = 3600
CLI_TIMEOUT = 300


def run_process(
    command: list[str], *, timeout: float, **kwargs: Any
) -> subprocess.CompletedProcess[Any]:
    proc = subprocess.Popen(command, start_new_session=True, **kwargs)
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except BaseException:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGTERM)
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.communicate(timeout=90)
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        proc.communicate(timeout=10)
        raise
    return subprocess.CompletedProcess(command, proc.returncode, stdout, stderr)


def collection_matches(actual: dict[str, str], expected: dict[str, str]) -> bool:
    return actual == expected


class Collection:
    def __init__(self) -> None:
        self.items: dict[str, str] = {}
        self.errors: list[str] = []
        self.passed = 0

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        if report.when == "call" and report.passed:
            self.passed += 1

    def pytest_collection_finish(self, session: pytest.Session) -> None:
        for item in session.items:
            name = item.nodeid
            obj = getattr(item, "obj", None)
            is_async = isinstance(item, PytestAsyncioFunction)
            is_coroutine = (
                inspect.iscoroutinefunction(inspect.unwrap(obj)) if obj else False
            )
            if is_async != is_coroutine:
                self.errors.append(f"ambiguous async classification: {name}")
            if name in self.items:
                self.errors.append(f"duplicate test: {name}")
            if name.startswith("tests/integration/e2e/test_seed_data_integration.py::"):
                self.items[name] = "seed"
            else:
                self.items[name] = "async" if is_async else "sync"


def child(mode: str, log_dir: Path, expected: dict[str, str] | None) -> int:
    import integration.e2e.conftest as fixtures

    original = fixtures.LOG_DIR, fixtures.ARTIFACT_DIR
    fixtures.LOG_DIR = log_dir / "run"
    fixtures.ARTIFACT_DIR = log_dir / "artifacts"
    try:
        return _child(mode, log_dir, expected)
    finally:
        fixtures.LOG_DIR, fixtures.ARTIFACT_DIR = original


def _child(mode: str, log_dir: Path, expected: dict[str, str] | None) -> int:
    collection = Collection()
    base_pytest_args = ["-c", str(PYTEST_CONFIG_PATH), "--rootdir", str(ROOT)]
    args = (
        [*base_pytest_args, "tests/integration/e2e", "--collect-only", "-q"]
        if mode == "collect"
        else [*base_pytest_args, *(expected or []), "-q"]
    )
    if mode == "run":

        class Check(Collection):
            def pytest_collection_finish(self, session: pytest.Session) -> None:
                super().pytest_collection_finish(session)
                if not collection_matches(self.items, expected or {}) or self.errors:
                    raise pytest.UsageError(
                        "selected collection or classification differs from manifest"
                    )

        collection = Check()
    status = int(pytest.main(args, plugins=[collection]))
    if mode == "collect":
        (log_dir / "collection.json").write_text(
            json.dumps(
                {"items": collection.items, "errors": collection.errors}, indent=2
            ),
            encoding="utf-8",
        )
    if collection.errors:
        return 2
    if mode == "run" and status == 0 and collection.passed == 0:
        print("No tests passed in this E2E group")
        return 1
    return status


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Split E2E runner (sync, async, seed) with 4-port and tomori_test guard"
        ),
    )
    parser.add_argument(
        "--log-dir", type=Path, help="New directory for split E2E logs/artifacts"
    )
    parser.add_argument("--child", choices=("collect", "run"))
    parser.add_argument("--manifest", type=Path)

    guard_group = parser.add_mutually_exclusive_group()
    guard_group.add_argument(
        "--guard-status",
        action="store_true",
        help=(
            "Inspect E2E lock metadata, 4 E2E ports (18142/15174/18143/15175), and "
            "tomori_test DB"
        ),
    )
    guard_group.add_argument(
        "--claim-lock",
        action="store_true",
        help="Verify 4 E2E ports + tomori_test DB and acquire .team/runtime/e2e.lock",
    )
    guard_group.add_argument(
        "--release-lock",
        action="store_true",
        help="Verify 4 E2E ports stopped and release residual .team/runtime/e2e.lock",
    )
    parser.add_argument(
        "--owner", default=None, help="Lease owner name for --claim/--release-lock"
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Skip owner and port checks when used with --release-lock",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    def terminate(_signum: int, _frame: Any) -> None:
        raise SystemExit("terminated by signal")

    previous = signal.signal(signal.SIGTERM, terminate)
    try:
        return _main(argv)
    finally:
        signal.signal(signal.SIGTERM, previous)


def _main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.guard_status:
        return e2e_guard.status_e2e()
    if args.claim_lock:
        return e2e_guard.claim_e2e(owner=args.owner)
    if args.release_lock:
        return e2e_guard.release_e2e(owner=args.owner, force=bool(args.force))

    if args.log_dir is None:
        parser.error(
            "--log-dir is required unless "
            "--guard-status/--claim-lock/--release-lock is set"
        )

    if version("pytest-asyncio") != SUPPORTED_PYTEST_ASYNCIO:
        raise RuntimeError(
            "Unsupported pytest-asyncio version; review collection classification"
        )
    log_dir = args.log_dir.resolve()
    if not args.child:
        log_dir.mkdir(parents=True, exist_ok=False)
    else:
        log_dir.mkdir(parents=True, exist_ok=True)
    if args.child:
        expected = (
            json.loads(args.manifest.read_text(encoding="utf-8"))
            if args.manifest
            else None
        )
        return child(args.child, log_dir, expected)

    database_url = e2e_guard.resolve_e2e_database_url()
    e2e_guard.verify_e2e_database(database_url)
    env = dict(os.environ)
    env.update({"DATABASE_URL": database_url, "TEST_DATABASE_URL": database_url})
    env["PYTHONPATH"] = os.pathsep.join([str(BACKEND_ROOT), str(ROOT / "tests")])
    base = [sys.executable, str(Path(__file__).resolve()), "--log-dir", str(log_dir)]
    with (log_dir / "collect.log").open("w", encoding="utf-8") as output:
        collected = run_process(
            [*base, "--child", "collect"],
            cwd=ROOT,
            env=env,
            stdout=output,
            stderr=subprocess.STDOUT,
            timeout=COLLECT_TIMEOUT,
        )
    if collected.returncode != 0:
        print(f"collection exit={collected.returncode}; see {log_dir / 'collect.log'}")
        return collected.returncode
    manifest: dict[str, Any] = json.loads(
        (log_dir / "collection.json").read_text(encoding="utf-8")
    )
    items: dict[str, str] = manifest["items"]
    kinds = ("sync", "async", "seed")
    groups = {
        kind: [name for name, value in items.items() if value == kind] for kind in kinds
    }
    partitions = [set(groups[kind]) for kind in kinds]
    if (
        manifest["errors"]
        or any(not group for group in partitions)
        or sum(map(len, partitions)) != len(set.union(*partitions))
        or set.union(*partitions) != set(items)
    ):
        print("collection partition invalid")
        return 2

    owner = f"e2e-{os.getpid()}"
    exits: dict[str, dict[str, int | str | None]] = {}
    for kind in kinds:
        group_dir = log_dir / kind
        group_dir.mkdir(parents=True, exist_ok=True)
        group_manifest = group_dir / "manifest.json"
        group_manifest.write_text(
            json.dumps(dict.fromkeys(groups[kind], kind), indent=2), encoding="utf-8"
        )
        state: dict[str, int | str | None] = {
            "claim": None,
            "pytest": None,
            "release": None,
        }
        exits[kind] = state

        def save_state() -> None:
            (log_dir / "exit-codes.json").write_text(
                json.dumps(exits, indent=2), encoding="utf-8"
            )

        with (group_dir / "guard.log").open("w", encoding="utf-8") as guard:
            try:
                claim_rc = e2e_guard.claim_e2e(owner=owner, stream=guard)
            except BaseException as exc:
                state["claim"] = f"exception: {type(exc).__name__}: {exc}"
                save_state()
                raise
            state["claim"] = claim_rc
            if claim_rc != 0:
                save_state()
                break
            try:
                save_state()
                with (group_dir / "pytest.log").open("w", encoding="utf-8") as output:
                    run = run_process(
                        [
                            sys.executable,
                            str(Path(__file__).resolve()),
                            "--log-dir",
                            str(group_dir),
                            "--child",
                            "run",
                            "--manifest",
                            str(group_manifest),
                        ],
                        cwd=ROOT,
                        env={
                            **env,
                            "TOMORI_E2E_SEED_GROUP": "1" if kind == "seed" else "0",
                        },
                        stdout=output,
                        stderr=subprocess.STDOUT,
                        timeout=GROUP_TIMEOUT,
                    )
                state["pytest"] = run.returncode
            except BaseException as exc:
                state["pytest"] = f"exception: {type(exc).__name__}: {exc}"
                raise
            finally:
                try:
                    release_rc = e2e_guard.release_e2e(owner=owner, stream=guard)
                    state["release"] = release_rc
                except BaseException as exc:
                    state["release"] = f"exception: {type(exc).__name__}: {exc}"
                    raise
                finally:
                    save_state()
        print(f"{kind}: {len(groups[kind])} tests, statuses={state}")
        if state["release"] != 0:
            break
    return (
        0
        if len(exits) == len(kinds)
        and all(all(code == 0 for code in state.values()) for state in exits.values())
        else 1
    )


if __name__ == "__main__":
    raise SystemExit(main())
