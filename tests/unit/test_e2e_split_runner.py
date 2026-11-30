"""Exercise split runner failure accounting and pure-Python 4-port E2E guard."""

from __future__ import annotations

import io
import json
import os
import socket
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, TextIO, cast

import psycopg
import pytest
from integration.e2e import guard as e2e_guard
from integration.e2e import run_split


def test_preserves_pytest_and_release_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dest = tmp_path / "result"
    monkeypatch.setattr(sys, "argv", ["run_split", "--log-dir", str(dest)])

    def fake_run(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "collect" in command:
            (dest / "collection.json").write_text(
                json.dumps({"items": {"a": "sync", "b": "async", "c": "seed"}, "errors": []}),
                encoding="utf-8",
            )
            return subprocess.CompletedProcess(command, 0)
        return subprocess.CompletedProcess(command, 7)

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(e2e_guard, "claim_e2e", lambda **_kw: 0)
    monkeypatch.setattr(e2e_guard, "release_e2e", lambda **_kw: 8)

    assert run_split.main() == 1
    states = json.loads((dest / "exit-codes.json").read_text(encoding="utf-8"))
    assert states["sync"] == {"claim": 0, "pytest": 7, "release": 8}
    assert "async" not in states


def test_seed_group_failure_is_reported_and_lock_released(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dest = tmp_path / "result"
    monkeypatch.setattr(sys, "argv", ["run_split", "--log-dir", str(dest)])
    seen: list[tuple[str, str]] = []
    releases: list[str] = []

    def fake_run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "collect" in command:
            (dest / "collection.json").write_text(
                json.dumps({"items": {"a": "sync", "b": "async", "c": "seed"}, "errors": []}),
                encoding="utf-8",
            )
            return subprocess.CompletedProcess(command, 0)
        manifest = Path(command[command.index("--manifest") + 1])
        group = manifest.parent.name
        assert json.loads(manifest.read_text(encoding="utf-8")) == {
            {"sync": "a", "async": "b", "seed": "c"}[group]: group
        }
        seen.append((group, kwargs["env"]["TOMORI_E2E_SEED_GROUP"]))
        return subprocess.CompletedProcess(command, 7 if group == "seed" else 0)

    def fake_release(**_kwargs: Any) -> int:
        releases.append("released")
        return 0

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(e2e_guard, "claim_e2e", lambda **_kw: 0)
    monkeypatch.setattr(e2e_guard, "release_e2e", fake_release)
    assert run_split.main() == 1
    states = json.loads((dest / "exit-codes.json").read_text(encoding="utf-8"))
    assert seen == [("sync", "0"), ("async", "0"), ("seed", "1")]
    assert states["seed"] == {"claim": 0, "pytest": 7, "release": 0}
    assert len(releases) == 3


def test_exception_still_releases_guard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    dest = tmp_path / "result"
    monkeypatch.setattr(sys, "argv", ["run_split", "--log-dir", str(dest)])
    calls: list[str] = []

    def fake_run(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "collect" in command:
            (dest / "collection.json").write_text(
                json.dumps({"items": {"a": "sync", "b": "async", "c": "seed"}, "errors": []}),
                encoding="utf-8",
            )
            return subprocess.CompletedProcess(command, 0)
        raise RuntimeError("injected failure")

    def fake_release(*, owner: str | None = None, stream: TextIO | None = None, **_kw: Any) -> int:
        _ = (owner, stream)
        calls.append("release")
        return 0

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(e2e_guard, "claim_e2e", lambda **_kw: 0)
    monkeypatch.setattr(e2e_guard, "release_e2e", fake_release)

    with pytest.raises(RuntimeError, match="injected failure"):
        run_split.main()
    state = json.loads((dest / "exit-codes.json").read_text(encoding="utf-8"))["sync"]
    assert calls == ["release"] and state["release"] == 0
    assert "injected failure" in state["pytest"]


def test_state_write_error_still_releases_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dest = tmp_path / "result"
    monkeypatch.setattr(sys, "argv", ["run_split", "--log-dir", str(dest)])
    calls: list[str] = []
    original_write = Path.write_text
    failed = False

    def fake_write(path: Path, *args: Any, **kwargs: Any) -> int:
        nonlocal failed
        if path.name == "exit-codes.json" and not failed:
            failed = True
            raise OSError("injected state write failure")
        return original_write(path, *args, **kwargs)

    def fake_run(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "collect" in command:
            (dest / "collection.json").write_text(
                json.dumps({"items": {"a": "sync", "b": "async", "c": "seed"}, "errors": []}),
                encoding="utf-8",
            )
        return subprocess.CompletedProcess(command, 0)

    def fake_release(**_kw: Any) -> int:
        calls.append("release")
        return 0

    monkeypatch.setattr(Path, "write_text", fake_write)
    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(e2e_guard, "claim_e2e", lambda **_kw: 0)
    monkeypatch.setattr(e2e_guard, "release_e2e", fake_release)

    with pytest.raises(OSError, match="state write failure"):
        run_split.main()
    assert calls == ["release"]


def test_child_rejects_changed_classification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fake_main(_args: list[str], plugins: list[Any]) -> int:
        item = SimpleNamespace(nodeid="test_changed", obj=lambda: None)
        session = cast(pytest.Session, SimpleNamespace(items=[item]))
        plugins[0].pytest_collection_finish(session)
        return 0

    monkeypatch.setattr(pytest, "main", fake_main)
    with pytest.raises(pytest.UsageError, match="classification"):
        run_split.child("run", tmp_path, {"test_changed": "async"})


def test_guard_covers_all_four_e2e_ports_and_rejects_busy_strict_vision_port(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert [port for port, _ in e2e_guard.E2E_PORTS] == [18142, 15174, 18143, 15175]

    lock_dir = tmp_path / "runtime" / "e2e.lock"
    monkeypatch.setattr(e2e_guard, "verify_tomori_test_db", lambda *_a, **_kw: ("tomori_test", "u"))

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        busy_port = int(listener.getsockname()[1])

        buf = io.StringIO()
        rc = e2e_guard.claim_e2e(
            owner="tester",
            lock_dir=lock_dir,
            ports=((busy_port, "strict-vision-backend-e2e"),),
            stream=buf,
        )
        assert rc == 1
        assert f"{busy_port} (strict-vision-backend-e2e)" in buf.getvalue()
        assert not lock_dir.exists(), "busy-port failure must roll back lock_dir"


def test_guard_rolls_back_lock_when_tomori_test_db_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock_dir = tmp_path / "runtime" / "e2e.lock"

    def broken_db(*_a: Any, **_kw: Any) -> tuple[str, str]:
        raise psycopg.OperationalError("connection refused")

    monkeypatch.setattr(e2e_guard, "verify_tomori_test_db", broken_db)
    buf = io.StringIO()
    rc = e2e_guard.claim_e2e(
        owner="tester",
        lock_dir=lock_dir,
        ports=(),
        stream=buf,
    )
    assert rc == 1
    assert "PostgreSQL tomori_test check failed" in buf.getvalue()
    assert not lock_dir.exists()


def test_guard_claim_contention_owner_verification_and_force_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock_dir = tmp_path / "runtime" / "e2e.lock"
    monkeypatch.setattr(e2e_guard, "verify_tomori_test_db", lambda *_a, **_kw: ("tomori_test", "u"))

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as free_probe:
        free_probe.bind(("127.0.0.1", 0))
        free_port = int(free_probe.getsockname()[1])

    out_claim = io.StringIO()
    assert (
        e2e_guard.claim_e2e(
            owner="runner-a",
            lock_dir=lock_dir,
            ports=((free_port, "backend-e2e"),),
            stream=out_claim,
        )
        == 0
    )
    meta = e2e_guard.read_lock_metadata(lock_dir)
    assert meta is not None
    assert meta["owner"] == "runner-a"
    assert meta["pid"] == os.getpid()

    # Contention: second caller cannot steal active lock
    out_contend = io.StringIO()
    assert (
        e2e_guard.claim_e2e(
            owner="runner-b",
            lock_dir=lock_dir,
            ports=(),
            stream=out_contend,
        )
        == 1
    )
    assert "already held" in out_contend.getvalue()
    assert lock_dir.exists()

    # Wrong owner without --force is rejected
    out_wrong_owner = io.StringIO()
    assert (
        e2e_guard.release_e2e(
            owner="runner-b",
            lock_dir=lock_dir,
            ports=(),
            stream=out_wrong_owner,
        )
        == 1
    )
    assert "owned by 'runner-a'" in out_wrong_owner.getvalue()
    assert lock_dir.exists()

    # Busy port blocks non-force release; --force overrides both owner and port checks
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as zombie:
        zombie.bind(("127.0.0.1", 0))
        zombie.listen(1)
        zombie_port = int(zombie.getsockname()[1])

        out_busy = io.StringIO()
        assert (
            e2e_guard.release_e2e(
                owner="runner-a",
                lock_dir=lock_dir,
                ports=((zombie_port, "strict-vision-frontend-e2e"),),
                stream=out_busy,
            )
            == 1
        )
        assert lock_dir.exists()

        out_force = io.StringIO()
        assert (
            e2e_guard.release_e2e(
                owner="runner-b",
                force=True,
                lock_dir=lock_dir,
                ports=((zombie_port, "strict-vision-frontend-e2e"),),
                stream=out_force,
            )
            == 0
        )
        assert not lock_dir.exists()


def test_run_split_and_guard_cli_dispatch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, Any]] = []

    def fake_status() -> int:
        calls.append(("status", None))
        return 0

    def fake_claim(*, owner: str | None = None, **_kw: Any) -> int:
        calls.append(("claim", owner))
        return 0

    def fake_release(*, owner: str | None = None, force: bool = False, **_kw: Any) -> int:
        calls.append(("release", (owner, force)))
        return 0

    monkeypatch.setattr(e2e_guard, "status_e2e", fake_status)
    monkeypatch.setattr(e2e_guard, "claim_e2e", fake_claim)
    monkeypatch.setattr(e2e_guard, "release_e2e", fake_release)

    assert run_split.main(["--guard-status"]) == 0
    assert run_split.main(["--claim-lock", "--owner", "ci"]) == 0
    assert run_split.main(["--release-lock", "--owner", "ci", "--force"]) == 0
    assert e2e_guard.main(["status"]) == 0
    assert e2e_guard.main(["claim", "--owner", "cli", "--lock-dir", str(tmp_path / "l")]) == 0
    assert (
        e2e_guard.main(["release", "--owner", "cli", "--force", "--lock-dir", str(tmp_path / "l")])
        == 0
    )
    assert calls == [
        ("status", None),
        ("claim", "ci"),
        ("release", ("ci", True)),
        ("status", None),
        ("claim", "cli"),
        ("release", ("cli", True)),
    ]


def test_direct_script_invocation_without_pythonpath_succeeds() -> None:
    """Direct script runs (`python tests/integration/e2e/run_split.py`) work without PYTHONPATH."""
    clean_env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    for script in ("tests/integration/e2e/run_split.py", "tests/integration/e2e/guard.py"):
        res = subprocess.run(
            [sys.executable, script, "--help"],
            cwd=run_split.ROOT,
            env=clean_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0, f"{script} failed: {res.stderr}"


def test_run_split_child_passes_backend_pyproject_and_rootdir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Embedded `pytest.main` must explicitly pass `-c src/backend/pyproject.toml --rootdir`."""
    captured: list[list[str]] = []

    def fake_main(args: list[str], plugins: list[Any]) -> int:
        captured.append(list(args))
        _ = plugins
        return 0

    monkeypatch.setattr(pytest, "main", fake_main)
    assert run_split.child("collect", tmp_path, None) == 0
    assert captured == [
        [
            "-c",
            str(run_split.PYTEST_CONFIG_PATH),
            "--rootdir",
            str(run_split.ROOT),
            "tests/integration/e2e",
            "--collect-only",
            "-q",
        ]
    ]


def test_e2e_pg_session_lock_reuses_parent_lock_without_reentry() -> None:
    """E2E session lock must delegate to parent `serialize_integration_pg_session`."""
    import inspect

    from integration import conftest as integration_conftest
    from integration.e2e import conftest as e2e_conftest

    sig = inspect.signature(e2e_conftest.e2e_pg_session_lock)
    assert "serialize_integration_pg_session" in sig.parameters
    src = inspect.getsource(e2e_conftest.e2e_pg_session_lock)
    assert "interprocess_file_lock" not in src
    assert e2e_conftest.REPO_ROOT == integration_conftest.REPO_ROOT
    assert e2e_conftest.BACKEND_ROOT == integration_conftest.BACKEND_ROOT
