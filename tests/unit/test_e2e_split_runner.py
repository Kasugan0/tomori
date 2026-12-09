"""Exercise split runner failure accounting and pure-Python 4-port E2E guard."""

from __future__ import annotations

import io
import json
import os
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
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

    def fake_run(
        command: list[str], **_kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        if "collect" in command:
            (dest / "collection.json").write_text(
                json.dumps(
                    {"items": {"a": "sync", "b": "async", "c": "seed"}, "errors": []}
                ),
                encoding="utf-8",
            )
            return subprocess.CompletedProcess(command, 0)
        return subprocess.CompletedProcess(command, 7)

    monkeypatch.setattr(run_split, "run_process", fake_run)
    monkeypatch.setattr(e2e_guard, "resolve_e2e_database_url", lambda: "synthetic-url")
    monkeypatch.setattr(e2e_guard, "verify_e2e_database", lambda _url: ("db", "user"))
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
                json.dumps(
                    {"items": {"a": "sync", "b": "async", "c": "seed"}, "errors": []}
                ),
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

    monkeypatch.setattr(run_split, "run_process", fake_run)
    monkeypatch.setattr(e2e_guard, "resolve_e2e_database_url", lambda: "synthetic-url")
    monkeypatch.setattr(e2e_guard, "verify_e2e_database", lambda _url: ("db", "user"))
    monkeypatch.setattr(e2e_guard, "claim_e2e", lambda **_kw: 0)
    monkeypatch.setattr(e2e_guard, "release_e2e", fake_release)
    assert run_split.main() == 1
    states = json.loads((dest / "exit-codes.json").read_text(encoding="utf-8"))
    assert seen == [("sync", "0"), ("async", "0"), ("seed", "1")]
    assert states["seed"] == {"claim": 0, "pytest": 7, "release": 0}
    assert len(releases) == 3


def test_exception_still_releases_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dest = tmp_path / "result"
    monkeypatch.setattr(sys, "argv", ["run_split", "--log-dir", str(dest)])
    calls: list[str] = []

    def fake_run(
        command: list[str], **_kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        if "collect" in command:
            (dest / "collection.json").write_text(
                json.dumps(
                    {"items": {"a": "sync", "b": "async", "c": "seed"}, "errors": []}
                ),
                encoding="utf-8",
            )
            return subprocess.CompletedProcess(command, 0)
        raise RuntimeError("injected failure")

    def fake_release(
        *, owner: str | None = None, stream: TextIO | None = None, **_kw: Any
    ) -> int:
        _ = (owner, stream)
        calls.append("release")
        return 0

    monkeypatch.setattr(run_split, "run_process", fake_run)
    monkeypatch.setattr(e2e_guard, "resolve_e2e_database_url", lambda: "synthetic-url")
    monkeypatch.setattr(e2e_guard, "verify_e2e_database", lambda _url: ("db", "user"))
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

    def fake_run(
        command: list[str], **_kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        if "collect" in command:
            (dest / "collection.json").write_text(
                json.dumps(
                    {"items": {"a": "sync", "b": "async", "c": "seed"}, "errors": []}
                ),
                encoding="utf-8",
            )
        return subprocess.CompletedProcess(command, 0)

    def fake_release(**_kw: Any) -> int:
        calls.append("release")
        return 0

    monkeypatch.setattr(Path, "write_text", fake_write)
    monkeypatch.setattr(run_split, "run_process", fake_run)
    monkeypatch.setattr(e2e_guard, "resolve_e2e_database_url", lambda: "synthetic-url")
    monkeypatch.setattr(e2e_guard, "verify_e2e_database", lambda _url: ("db", "user"))
    monkeypatch.setattr(e2e_guard, "claim_e2e", lambda **_kw: 0)
    monkeypatch.setattr(e2e_guard, "release_e2e", fake_release)

    with pytest.raises(OSError, match="state write failure"):
        run_split.main()
    assert calls == ["release"]


@pytest.mark.parametrize(
    ("reports", "status", "expected"),
    [
        ([("setup", "skipped")], 0, 1),
        ([("call", "skipped")], 0, 1),
        ([("call", "passed")], 0, 0),
        ([("call", "failed")], 1, 1),
    ],
)
def test_child_requires_a_passing_test(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    reports: list[tuple[str, str]],
    status: int,
    expected: int,
) -> None:
    def fake_main(_args: list[str], plugins: list[Any]) -> int:
        item = SimpleNamespace(nodeid="test_case", obj=lambda: None)
        plugins[0].pytest_collection_finish(SimpleNamespace(items=[item]))
        for when, outcome in reports:
            plugins[0].pytest_runtest_logreport(
                SimpleNamespace(when=when, passed=outcome == "passed")
            )
        return status

    monkeypatch.setattr(pytest, "main", fake_main)
    assert run_split.child("run", tmp_path, {"test_case": "sync"}) == expected


@pytest.mark.parametrize(
    ("body", "expected"), [("pytest.skip('reason')", 1), ("pass", 0)]
)
def test_child_counts_real_pytest_outcomes(
    tmp_path: Path, body: str, expected: int
) -> None:
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (tmp_path / "test_case.py").write_text(
        f"import pytest\ndef test_case():\n    {body}\n", encoding="utf-8"
    )
    script = (
        "from pathlib import Path\n"
        "from integration.e2e import run_split\n"
        "run_split.ROOT = Path.cwd()\n"
        "run_split.PYTEST_CONFIG_PATH = Path('pytest.ini').resolve()\n"
        "raise SystemExit(run_split._child('run', Path.cwd(), "
        "{'test_case.py::test_case': 'sync'}))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        check=False,
        cwd=tmp_path,
        env={
            **os.environ,
            "PYTHONPATH": os.pathsep.join(
                [str(run_split.ROOT / "tests"), str(run_split.BACKEND_ROOT)]
            ),
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == expected, result.stdout + result.stderr
    assert ("No tests passed in this E2E group" in result.stdout) == (expected == 1)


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
    monkeypatch.setattr(
        e2e_guard, "verify_tomori_test_db", lambda *_a, **_kw: ("tomori_test", "u")
    )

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
    monkeypatch.setattr(
        e2e_guard, "verify_tomori_test_db", lambda *_a, **_kw: ("tomori_test", "u")
    )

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


def test_run_split_and_guard_cli_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, Any]] = []

    def fake_status() -> int:
        calls.append(("status", None))
        return 0

    def fake_claim(*, owner: str | None = None, **_kw: Any) -> int:
        calls.append(("claim", owner))
        return 0

    def fake_release(
        *, owner: str | None = None, force: bool = False, **_kw: Any
    ) -> int:
        calls.append(("release", (owner, force)))
        return 0

    monkeypatch.setattr(e2e_guard, "status_e2e", fake_status)
    monkeypatch.setattr(e2e_guard, "claim_e2e", fake_claim)
    monkeypatch.setattr(e2e_guard, "release_e2e", fake_release)

    assert run_split.main(["--guard-status"]) == 0
    assert run_split.main(["--claim-lock", "--owner", "ci"]) == 0
    assert run_split.main(["--release-lock", "--owner", "ci", "--force"]) == 0
    assert e2e_guard.main(["status"]) == 0
    assert (
        e2e_guard.main(["claim", "--owner", "cli", "--lock-dir", str(tmp_path / "l")])
        == 0
    )
    assert (
        e2e_guard.main(
            ["release", "--owner", "cli", "--force", "--lock-dir", str(tmp_path / "l")]
        )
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
    """Direct script runs (`python tests/integration/e2e/run_split.py`) \
work without PYTHONPATH."""
    clean_env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    for script in (
        "tests/integration/e2e/run_split.py",
        "tests/integration/e2e/guard.py",
    ):
        res = subprocess.run(
            [sys.executable, script, "--help"],
            cwd=run_split.ROOT,
            env=clean_env,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        assert res.returncode == 0, f"{script} failed: {res.stderr}"


def test_run_split_child_passes_backend_pyproject_and_rootdir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Embedded `pytest.main` must explicitly pass \
`-c src/backend/pyproject.toml --rootdir`."""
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


def test_main_restores_sigterm_handler_and_releases_lease_on_group_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dest = tmp_path / "result"
    monkeypatch.setattr(sys, "argv", ["run_split", "--log-dir", str(dest)])
    monkeypatch.setattr(run_split, "GROUP_TIMEOUT", 0.05)

    def previous_handler(_signum: int, _frame: Any) -> None:
        return None

    original_handler = signal.signal(signal.SIGTERM, previous_handler)
    try:
        real_run_process = run_split.run_process
        events: list[str] = []
        releases: list[str] = []

        class FakeProcess:
            pid = 12345
            returncode = -signal.SIGTERM

            def communicate(self, *, timeout: float) -> tuple[None, None]:
                events.append(f"wait:{timeout}")
                if timeout == run_split.GROUP_TIMEOUT:
                    raise subprocess.TimeoutExpired("child", timeout)
                return None, None

        monkeypatch.setattr(
            subprocess, "Popen", lambda *_args, **_kwargs: FakeProcess()
        )
        monkeypatch.setattr(
            os, "killpg", lambda _pid, sig: events.append(f"signal:{sig}")
        )

        def fake_or_real_run(
            command: list[str], **kwargs: Any
        ) -> subprocess.CompletedProcess[Any]:
            if "collect" in command:
                assert kwargs["timeout"] == run_split.COLLECT_TIMEOUT
                (dest / "collection.json").write_text(
                    json.dumps(
                        {
                            "items": {"a": "sync", "b": "async", "c": "seed"},
                            "errors": [],
                        }
                    ),
                    encoding="utf-8",
                )
                return subprocess.CompletedProcess(command, 0)
            return real_run_process(command, **kwargs)

        def fake_release(**_kw: Any) -> int:
            releases.append("released")
            return 0

        monkeypatch.setattr(run_split, "run_process", fake_or_real_run)
        monkeypatch.setattr(
            e2e_guard, "resolve_e2e_database_url", lambda: "synthetic-url"
        )
        monkeypatch.setattr(
            e2e_guard, "verify_e2e_database", lambda _url: ("db", "user")
        )
        monkeypatch.setattr(e2e_guard, "claim_e2e", lambda **_kw: 0)
        monkeypatch.setattr(e2e_guard, "release_e2e", fake_release)

        with pytest.raises(subprocess.TimeoutExpired):
            run_split.main()

        assert signal.getsignal(signal.SIGTERM) is previous_handler
        assert releases == ["released"]
        state = json.loads((dest / "exit-codes.json").read_text(encoding="utf-8"))[
            "sync"
        ]
        assert state["claim"] == 0
        assert "TimeoutExpired" in str(state["pytest"])
        assert state["release"] == 0
        assert events == [
            "wait:0.05",
            f"signal:{signal.SIGTERM}",
            "wait:90",
            f"signal:{signal.SIGKILL}",
            "wait:10",
        ]
    finally:
        signal.signal(signal.SIGTERM, original_handler)


def test_child_restores_fixture_globals_after_success_and_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import integration.e2e.conftest as fixtures

    original_log = fixtures.LOG_DIR
    original_artifact = fixtures.ARTIFACT_DIR
    seen_during_run: list[tuple[Path, Path]] = []

    def fake_main(_args: list[str], plugins: list[Any]) -> int:
        _ = plugins
        seen_during_run.append((fixtures.LOG_DIR, fixtures.ARTIFACT_DIR))
        return 0

    monkeypatch.setattr(pytest, "main", fake_main)
    assert run_split.child("collect", tmp_path, None) == 0
    assert seen_during_run == [(tmp_path / "run", tmp_path / "artifacts")]
    assert original_log == fixtures.LOG_DIR
    assert original_artifact == fixtures.ARTIFACT_DIR

    def raising_main(_args: list[str], plugins: list[Any]) -> int:
        item = SimpleNamespace(nodeid="test_changed", obj=lambda: None)
        session = cast(pytest.Session, SimpleNamespace(items=[item]))
        plugins[0].pytest_collection_finish(session)
        return 0

    monkeypatch.setattr(pytest, "main", raising_main)
    with pytest.raises(pytest.UsageError):
        run_split.child("run", tmp_path / "failed", {"test_changed": "async"})
    assert original_log == fixtures.LOG_DIR
    assert original_artifact == fixtures.ARTIFACT_DIR


def test_process_timeout_escalates_and_reaps(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []

    class FakeProcess:
        pid = 12345
        returncode = -signal.SIGKILL

        def communicate(self, *, timeout: float) -> tuple[None, None]:
            events.append(f"wait:{timeout}")
            if timeout != 10:
                raise subprocess.TimeoutExpired("child", timeout)
            return None, None

    monkeypatch.setattr(subprocess, "Popen", lambda *_args, **_kwargs: FakeProcess())
    monkeypatch.setattr(os, "killpg", lambda _pid, sig: events.append(f"signal:{sig}"))
    with pytest.raises(subprocess.TimeoutExpired):
        run_split.run_process(["child"], timeout=1)
    assert events == [
        "wait:1",
        f"signal:{signal.SIGTERM}",
        "wait:90",
        f"signal:{signal.SIGKILL}",
        "wait:10",
    ]


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX process groups")
def test_process_timeout_terminates_real_process_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    grandchild = tmp_path / "grandchild.py"
    grandchild.write_text(
        """import os, signal, sys, time
from pathlib import Path
root = Path(sys.argv[1])
def terminate(signum, frame):
    (root / 'terminated').write_text(str(signum))
    sys.exit(0)
signal.signal(signal.SIGTERM, terminate)
(root / 'ready').write_text(str(os.getpgrp()))
time.sleep(15)
""",
        encoding="utf-8",
    )
    child = tmp_path / "child.py"
    child.write_text(
        """import signal, subprocess, sys, time
from pathlib import Path
root = Path(sys.argv[1])
proc = subprocess.Popen([sys.executable, str(root / 'grandchild.py'), str(root)])
def terminate(signum, frame):
    status = proc.wait(timeout=5)
    (root / 'reaped').write_text(str(status))
    sys.exit(0)
signal.signal(signal.SIGTERM, terminate)
(root / 'child-ready').touch()
time.sleep(15)
""",
        encoding="utf-8",
    )
    processes: list[subprocess.Popen[Any]] = []
    popen = subprocess.Popen

    def capture_process(*args: Any, **kwargs: Any) -> subprocess.Popen[Any]:
        proc = popen(*args, **kwargs)
        processes.append(proc)
        deadline = time.monotonic() + 10
        try:
            while not all(
                (tmp_path / name).exists() for name in ("ready", "child-ready")
            ):
                if proc.poll() is not None or time.monotonic() >= deadline:
                    raise RuntimeError("process group did not become ready")
                time.sleep(0.01)
        except BaseException:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait(timeout=5)
            raise
        return proc

    monkeypatch.setattr(subprocess, "Popen", capture_process)
    try:
        with pytest.raises(subprocess.TimeoutExpired):
            run_split.run_process(
                [sys.executable, str(child), str(tmp_path)],
                timeout=1,
                cwd=tmp_path,
                env={},
                stdin=subprocess.DEVNULL,
            )
    finally:
        if processes and processes[0].poll() is None:
            os.killpg(processes[0].pid, signal.SIGKILL)
            processes[0].wait(timeout=5)

    assert len(processes) == 1
    proc = processes[0]
    assert int((tmp_path / "ready").read_text(encoding="utf-8")) == proc.pid
    assert (tmp_path / "terminated").read_text(encoding="utf-8") == str(signal.SIGTERM)
    assert (tmp_path / "reaped").read_text(encoding="utf-8") == "0"
    assert proc.returncode == 0
    with pytest.raises(ChildProcessError):
        os.waitpid(proc.pid, os.WNOHANG)


def test_e2e_cli_helpers_enforce_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    from integration.e2e import conftest as e2e_conftest

    seen_timeouts: list[float] = []

    def fake_run(
        command: list[str], *, timeout: float, **_kw: Any
    ) -> subprocess.CompletedProcess[str]:
        seen_timeouts.append(timeout)
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(run_split, "run_process", fake_run)
    monkeypatch.setattr(
        e2e_conftest, "verify_tomori_test_db", lambda _url: ("db", "user")
    )
    e2e_conftest._run_alembic_upgrade_head()
    e2e_conftest._run_seed_demo()
    assert seen_timeouts == [run_split.CLI_TIMEOUT, run_split.CLI_TIMEOUT]


def test_e2e_reset_seeds_epoch_after_truncate_in_same_transaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sqlalchemy
    from integration.conftest import _OPERATION_EPOCH_SEED_SQL
    from integration.e2e import conftest as fixtures
    from sqlalchemy.sql.elements import TextClause

    events: list[str] = []

    def execute(
        statement: TextClause, _parameters: dict[str, str] | None = None
    ) -> None:
        events.append(statement.text)

    @contextmanager
    def begin() -> Iterator[SimpleNamespace]:
        events.append("begin")
        yield SimpleNamespace(execute=execute)
        events.append("end")

    engine = SimpleNamespace(begin=begin, dispose=lambda: events.append("dispose"))
    monkeypatch.setattr(sqlalchemy, "create_engine", lambda *_args, **_kwargs: engine)
    monkeypatch.setattr(fixtures, "verify_tomori_test_db", lambda _url: ("db", "user"))
    monkeypatch.setattr(
        fixtures, "_ordered_business_table_names", lambda: ("operation_epoch",)
    )
    monkeypatch.setattr(fixtures, "_DEFAULT_ROLES", ())
    monkeypatch.setattr(fixtures, "_default_business_rule_seeds", lambda: ())

    fixtures._reset_and_reseed_rules()

    assert events == [
        "begin",
        'TRUNCATE TABLE "operation_epoch" RESTART IDENTITY CASCADE',
        _OPERATION_EPOCH_SEED_SQL,
        "end",
        "dispose",
    ]


def test_e2e_operations_guard_before_side_effects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sqlalchemy
    from integration.e2e import conftest as fixtures

    calls: list[str] = []

    def reject(url: str) -> tuple[str, str]:
        calls.append(url)
        raise RuntimeError("rejected")

    monkeypatch.setattr(fixtures, "E2E_DATABASE_URL", "explicit-url")
    monkeypatch.setattr(fixtures, "SYNC_DATABASE_URL", "explicit-url")
    monkeypatch.setattr(fixtures, "verify_tomori_test_db", reject)
    monkeypatch.setattr(
        sqlalchemy,
        "create_engine",
        lambda *_args, **_kwargs: pytest.fail("created engine"),
    )
    monkeypatch.setattr(
        run_split, "run_process", lambda *a, **kw: pytest.fail("spawned")
    )
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: pytest.fail("spawned"))
    for operation in (
        fixtures._run_alembic_upgrade_head,
        fixtures._run_seed_demo,
        fixtures._reset_and_reseed_rules,
        lambda: fixtures._spawn(["test"], log_name="test", env={}),
    ):
        with pytest.raises(RuntimeError, match="rejected"):
            operation()
    assert calls == ["explicit-url"] * 4


def test_e2e_guard_delegates_explicit_url(monkeypatch: pytest.MonkeyPatch) -> None:
    from integration import conftest as shared

    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(
        shared,
        "verify_disposable_database",
        lambda url, prefix: calls.append((url, prefix)),
    )
    url = "postgresql+psycopg://user:secret@127.0.0.1:1234/testdb"
    assert e2e_guard.verify_tomori_test_db(url) == ("testdb", "user")
    assert calls == [(url, "E2E")]
    monkeypatch.delenv("E2E_DATABASE_URL", raising=False)
    with pytest.raises(RuntimeError, match="explicitly configured"):
        e2e_guard.verify_tomori_test_db()


def test_guard_hides_database_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def reject(*_args: Any, **_kwargs: Any) -> tuple[str, str]:
        raise RuntimeError("secret-password")

    monkeypatch.setattr(e2e_guard, "verify_tomori_test_db", reject)
    output = io.StringIO()
    assert e2e_guard.claim_e2e(lock_dir=tmp_path / "lock", ports=(), stream=output) == 1
    assert "secret-password" not in output.getvalue()
    assert (
        e2e_guard.status_e2e(lock_dir=tmp_path / "lock", ports=(), stream=output) == 1
    )
    assert "secret-password" not in output.getvalue()


def test_lock_timeout_and_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if sys.platform == "win32":
        pytest.skip("POSIX mock")
    import errno
    import fcntl

    operations: list[int] = []

    def busy(_fd: int, operation: int) -> None:
        operations.append(operation)
        raise BlockingIOError(errno.EAGAIN, "busy")

    monkeypatch.setattr(fcntl, "flock", busy)
    with (
        pytest.raises(TimeoutError),
        e2e_guard.interprocess_file_lock(tmp_path / "lock", timeout=0),
    ):
        pytest.fail("acquired busy lock")
    assert operations == [fcntl.LOCK_EX | fcntl.LOCK_NB]
    operations.clear()
    monkeypatch.setattr(
        fcntl, "flock", lambda _fd, operation: operations.append(operation)
    )
    with pytest.raises(ValueError), e2e_guard.interprocess_file_lock(tmp_path / "lock"):
        raise ValueError("failure")
    assert operations == [fcntl.LOCK_EX | fcntl.LOCK_NB, fcntl.LOCK_UN]
