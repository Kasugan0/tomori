(
    """Real-browser E2E fixtures: real PG17 + real `uvicorn` + real """
    """`pnpm vite dev` + real Chromium.

Port discipline: E2E uses `18142` / `15174` for the main """
    """`auto`-mode backend/frontend plus
`18143` / `15175` for the `strict_custom` vision-fallback """
    """backend/frontend, never occupying
the dev/Compose ports `18141` / `15173`.
Full runs execute under the built-in pure-Python guard """
    """(`tests/integration/e2e/guard.py`,
orchestrated by `tests/integration/e2e/run_split.py`) covering all """
    """4 E2E ports, `tomori_test`
connectivity, and `.team/runtime/e2e.lock`, and reuse the parent """
    """`tests/integration/conftest.py`
`/tmp/tomori-integration-pg.lock` session lock so E2E and """
    """integration never truncate `tomori_test`
concurrently (without re-entering the same lock in one process).

IMPORTANT — event-loop constraint (`asyncio_mode=auto` + `pytest-playwright`):
`pytest-asyncio` wraps every fixture it can reach inside the """
    """`pytest-playwright` runner loop,
so **no session fixture here may call `asyncio.run()`**. The reset """
    """uses a synchronous engine
(`psycopg` sync driver), and schema migration / demo seeding invoke """
    """`tomori` CLI in a clean
subprocess.

Each `e2e_baseline` reset truncates the 19 business tables, inserts """
    """a new operation epoch,
and restores the 3 roles and 5 v1 business rules in one """
    """transaction. After the setup reset,
`tomori init-db` creates accounts, regions, scope authorizations, """
    """lighting points, and facility
assets before `uvicorn` starts (`uvicorn` `lifespan` itself """
    """performs zero demo seeding).
"""
)

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import time
import urllib.error
import urllib.request
from collections.abc import Generator, Iterator
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
import pytest
from playwright.sync_api import Page, Request, expect

from integration.conftest import (
    _DEFAULT_ROLES,
    _OPERATION_EPOCH_SEED_SQL,
    DEMO_CREDENTIALS,
    _default_business_rule_seeds,
    _ordered_business_table_names,
    make_night_normal_lit_png,
    make_occluded_fault_png,
    make_static_image,
)
from integration.e2e.guard import (
    E2E_BACKEND_PORT,
    E2E_FRONTEND_PORT,
    STRICT_VISION_BACKEND_PORT,
    STRICT_VISION_FRONTEND_PORT,
    is_port_listening,
    verify_tomori_test_db,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
BACKEND_ROOT = REPO_ROOT / "src" / "backend"
E2E_BACKEND_URL = f"http://127.0.0.1:{E2E_BACKEND_PORT}"
E2E_FRONTEND_URL = f"http://127.0.0.1:{E2E_FRONTEND_PORT}"
STRICT_VISION_BACKEND_URL = f"http://127.0.0.1:{STRICT_VISION_BACKEND_PORT}"
STRICT_VISION_FRONTEND_URL = f"http://127.0.0.1:{STRICT_VISION_FRONTEND_PORT}"
E2E_DATABASE_URL = os.environ.get("E2E_DATABASE_URL", "")
SYNC_DATABASE_URL = E2E_DATABASE_URL
LOG_DIR = REPO_ROOT / ".team" / "notes" / "tester" / "logs" / "e2e-run"
ARTIFACT_DIR = REPO_ROOT / ".team" / "notes" / "tester" / "logs" / "e2e-artifacts"


# ── subprocess / network helpers ──────────────────────────────────────────────
def _e2e_env() -> dict[str, str]:
    """Environment for the real `uvicorn` E2E backend (isolated `tomori_test`)."""
    env = dict(os.environ)
    env.update(
        {
            "APP_ENV": "e2e",
            "SEED_DEMO": "false",
            "DATABASE_URL": E2E_DATABASE_URL,
            "E2E_DATABASE_URL": E2E_DATABASE_URL,
            "TEST_DATABASE_URL": E2E_DATABASE_URL,
            "JWT_SECRET_KEY": "tomori-stage2-isolated-test-jwt-secret-key-not-for-prod",
            "BACKEND_HOST": "127.0.0.1",
            "BACKEND_PORT": str(E2E_BACKEND_PORT),
            "CORS_ORIGINS": f"http://127.0.0.1:{E2E_FRONTEND_PORT}",
            "UPLOAD_DIR": str(LOG_DIR / "uploads"),
            "MAX_UPLOAD_SIZE_MB": "15",
            "YOLO_INFERENCE_ENABLED": "true",
            "YOLO_INFERENCE_MODE": "auto",
            "YOLO_WEIGHTS_PATH": str(LOG_DIR / "missing_weights.pt"),
            "YOLO_DEVICE": "cpu",
            "YOLO_AUTOINSTALL": "false",
        }
    )
    return env


def _wait_http_ok(
    url: str, *, timeout: float, proc: subprocess.Popen[bytes] | None = None
) -> None:
    deadline = time.monotonic() + timeout
    last = "no attempt"
    while time.monotonic() < deadline:
        if proc is not None and proc.poll() is not None:
            raise RuntimeError(
                f"子进程提前退出（exit={proc.returncode}），无法等待 {url}"
            )
        try:
            with urllib.request.urlopen(url, timeout=2) as resp:  # noqa: S310 - fixed localhost URL
                if resp.status < 500:
                    return
                last = f"HTTP {resp.status}"
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            last = repr(exc)
        time.sleep(0.25)
    raise RuntimeError(f"等待 {url} 就绪超时（{timeout}s），最后错误：{last}")


def _port_is_listening(port: int) -> bool:
    return is_port_listening(port)


def _spawn(
    cmd: list[str], *, log_name: str, env: dict[str, str]
) -> subprocess.Popen[bytes]:
    verify_tomori_test_db(E2E_DATABASE_URL)
    env = dict(
        env,
        DATABASE_URL=E2E_DATABASE_URL,
        TEST_DATABASE_URL=E2E_DATABASE_URL,
        E2E_DATABASE_URL=E2E_DATABASE_URL,
    )
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    handle = (LOG_DIR / log_name).open("wb")
    return subprocess.Popen(  # noqa: S603 - fixed argv, no shell
        cmd,
        cwd=str(REPO_ROOT),
        env=env,
        stdout=handle,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )


def _terminate(
    proc: subprocess.Popen[bytes], *, label: str, timeout: float = 20.0
) -> None:
    if proc.poll() is not None:
        return
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        proc.communicate(timeout=timeout)
    finally:
        print(f"[e2e] stopped {label} (exit={proc.returncode})")


# ── database baseline (synchronous: no asyncio.run inside fixture) ───────────
def _reset_and_reseed_rules() -> None:
    """Reset business tables and seed the epoch, roles, and v1 rules atomically."""
    from sqlalchemy import create_engine, text
    from sqlalchemy.pool import NullPool

    verify_tomori_test_db(SYNC_DATABASE_URL)
    quoted = ", ".join(f'"{name}"' for name in _ordered_business_table_names())
    engine = create_engine(SYNC_DATABASE_URL, poolclass=NullPool)
    try:
        with engine.begin() as conn:
            conn.execute(text(f"TRUNCATE TABLE {quoted} RESTART IDENTITY CASCADE"))
            conn.execute(text(_OPERATION_EPOCH_SEED_SQL))
            for code, name, desc in _DEFAULT_ROLES:
                conn.execute(
                    text(
                        "INSERT INTO roles (code, name, description) "
                        "VALUES (:code, :name, :description)"
                    ),
                    {"code": code, "name": name, "description": desc},
                )
            for rule_code, rule_value, description in _default_business_rule_seeds():
                conn.execute(
                    text(
                        "INSERT INTO business_rules "
                        "(rule_code, version, rule_value, description, is_active) "
                        "VALUES (:rule_code, 1, CAST(:rule_value AS jsonb), "
                        ":description, true)"
                    ),
                    {
                        "rule_code": rule_code,
                        "rule_value": json.dumps(rule_value, ensure_ascii=False),
                        "description": description,
                    },
                )
    finally:
        engine.dispose()


# ── session fixtures ─────────────────────────────────────────────────────────
@pytest.fixture(scope="session")
def base_url(pytestconfig: pytest.Config) -> str | None:
    (
        """Module-level `base_url` session fixture replacing """
        """`pytest_playwright._BaseUrlFallback`.

    `pytest-playwright` (without `pytest-base-url`) registers """
        """`_BaseUrlFallback.base_url`
    as a bound instance method with `scope="session"`, which triggers
    `PytestRemovedIn10Warning` on pytest 9.2+. Defining the same """
        """fixture at module scope
    keeps `--base-url` / `base_url` ini semantics intact with zero warning.
    """
    )
    raw = (
        pytestconfig.getoption("--base-url") or pytestconfig.getini("base_url") or None
    )
    return str(raw) if raw else None


@pytest.fixture(scope="session")
def e2e_pg_session_lock(serialize_integration_pg_session: None) -> None:
    (
        """Reuse parent `tests/integration/conftest.py` PG lock without """
        """re-entering flock."""
    )
    _ = serialize_integration_pg_session


def _cli_env(*, seed_demo: bool) -> dict[str, str]:
    env = dict(os.environ)
    env.update(
        {
            "APP_ENV": "test",
            "SEED_DEMO": "true" if seed_demo else "false",
            "DATABASE_URL": E2E_DATABASE_URL,
            "TEST_DATABASE_URL": E2E_DATABASE_URL,
            "JWT_SECRET_KEY": "tomori-stage2-isolated-test-jwt-secret-key-not-for-prod",
            "UPLOAD_DIR": str(LOG_DIR / "uploads"),
        }
    )
    return env


def _run_init_db(*, seed_demo: bool) -> None:
    """Run `tomori init-db` as a loop-safe subprocess."""
    from integration.e2e.run_split import CLI_TIMEOUT, run_process

    verify_tomori_test_db(E2E_DATABASE_URL)
    result = run_process(
        ["uv", "run", "--no-sync", "--project", str(BACKEND_ROOT), "tomori", "init-db"],
        cwd=str(REPO_ROOT),
        env=_cli_env(seed_demo=seed_demo),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=CLI_TIMEOUT,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"tomori init-db 失败（exit={result.returncode}）:\n"
            f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )


def _run_alembic_upgrade_head() -> None:
    """Run `tomori init-db` (`SEED_DEMO=false`) as a loop-safe subprocess."""
    _run_init_db(seed_demo=False)


def _run_seed_demo() -> None:
    (
        """Run `tomori init-db` (`SEED_DEMO=true`) as a loop-safe """
        """subprocess against `tomori_test`."""
    )
    _run_init_db(seed_demo=True)


@pytest.fixture(scope="session")
def e2e_migrated_db(e2e_pg_session_lock: None) -> Iterator[str]:
    """Ensure `tomori_test` schema is at Alembic head (subprocess, loop-safe)."""
    _ = e2e_pg_session_lock
    _run_alembic_upgrade_head()
    yield E2E_DATABASE_URL


@pytest.fixture(scope="session")
def e2e_baseline(e2e_migrated_db: str, e2e_pg_session_lock: None) -> Iterator[str]:
    """Reset `tomori_test` and explicitly run `tomori init-db` before backends boot."""
    _ = (e2e_migrated_db, e2e_pg_session_lock)
    (LOG_DIR / "uploads").mkdir(parents=True, exist_ok=True)
    _reset_and_reseed_rules()
    _run_seed_demo()
    yield E2E_DATABASE_URL
    _reset_and_reseed_rules()


@pytest.fixture(scope="session")
def backend_server(e2e_baseline: str) -> Iterator[str]:
    (
        """Start the real `uvicorn` on 18142 against `tomori_test` seeded """
        """by `e2e_baseline`."""
    )
    _ = e2e_baseline
    for port in (E2E_BACKEND_PORT, E2E_FRONTEND_PORT):
        if _port_is_listening(port):
            raise RuntimeError(f"端口 {port} 已被占用，E2E 必须独占 18142/15174")

    proc = _spawn(
        [
            "uv",
            "run",
            "--no-sync",
            "--project",
            str(BACKEND_ROOT),
            "uvicorn",
            "tomori.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(E2E_BACKEND_PORT),
        ],
        log_name="backend.log",
        env=_e2e_env(),
    )
    try:
        _wait_http_ok(f"{E2E_BACKEND_URL}/api/v1/health", timeout=150, proc=proc)
        yield E2E_BACKEND_URL
    finally:
        _terminate(proc, label="backend:18142")
        if _port_is_listening(E2E_BACKEND_PORT):
            raise RuntimeError(
                f"后端进程已回收但端口 {E2E_BACKEND_PORT} 仍在监听（僵尸进程）"
            )


def _start_frontend(
    *, port: int, api_target: str, log_name: str, cache_dir: Path
) -> subprocess.Popen[bytes]:
    """Spawn the real Vite dev server on `port`, proxying `/api/v1` to `api_target`."""
    if shutil.which("pnpm") is None:
        raise RuntimeError("未找到 pnpm，无法启动 E2E 前端")
    if not (REPO_ROOT / "src" / "frontend" / "node_modules").is_dir():
        raise RuntimeError(
            "src/frontend/node_modules 缺失，请先执行 pnpm --dir src/frontend install"
        )

    env = dict(os.environ)
    env["VITE_API_TARGET"] = api_target
    env["VITE_CACHE_DIR"] = str(cache_dir)
    proc = _spawn(
        [
            "pnpm",
            "--dir",
            "src/frontend",
            "dev",
            "--mode",
            "e2e",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
        ],
        log_name=log_name,
        env=env,
    )
    base = f"http://127.0.0.1:{port}"
    try:
        _wait_http_ok(f"{base}/", timeout=180, proc=proc)
        _wait_http_ok(f"{base}/api/v1/health", timeout=60, proc=proc)
    except Exception:
        _terminate(proc, label=f"frontend:{port}")
        raise
    return proc


@pytest.fixture(scope="session")
def frontend_server(
    backend_server: str, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[str]:
    """Start the real Vite dev server on 15174 proxying to the auto-mode backend."""
    _ = backend_server
    proc = _start_frontend(
        port=E2E_FRONTEND_PORT,
        api_target=E2E_BACKEND_URL,
        log_name="frontend.log",
        cache_dir=tmp_path_factory.mktemp("vite-auto"),
    )
    try:
        yield E2E_FRONTEND_URL
    finally:
        _terminate(proc, label="frontend:15174")
        if _port_is_listening(E2E_FRONTEND_PORT):
            raise RuntimeError(
                f"前端进程已回收但端口 {E2E_FRONTEND_PORT} 仍在监听（僵尸进程）"
            )


@pytest.fixture(scope="session")
def strict_vision_frontend(
    strict_vision_backend: str, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[str]:
    (
        """Real Vite dev server on 15175 proxying to the `strict_custom` """
        """backend on 18143."""
    )
    _ = strict_vision_backend
    if _port_is_listening(STRICT_VISION_FRONTEND_PORT):
        raise RuntimeError(f"端口 {STRICT_VISION_FRONTEND_PORT} 已被占用")
    proc = _start_frontend(
        port=STRICT_VISION_FRONTEND_PORT,
        api_target=STRICT_VISION_BACKEND_URL,
        log_name="frontend-strict-vision.log",
        cache_dir=tmp_path_factory.mktemp("vite-strict"),
    )
    try:
        yield STRICT_VISION_FRONTEND_URL
    finally:
        _terminate(proc, label="frontend:15175")
        if _port_is_listening(STRICT_VISION_FRONTEND_PORT):
            raise RuntimeError(
                f"前端进程已回收但端口 {STRICT_VISION_FRONTEND_PORT} 仍在监听"
            )


@pytest.fixture(scope="session")
def strict_vision_backend(e2e_baseline: str) -> Iterator[str]:
    (
        """Second real `uvicorn` on 18143 with `strict_custom` -> """
        """guaranteed 503 VISION_DISABLED."""
    )
    _ = e2e_baseline
    if _port_is_listening(STRICT_VISION_BACKEND_PORT):
        raise RuntimeError(f"端口 {STRICT_VISION_BACKEND_PORT} 已被占用")

    env = _e2e_env()
    env["YOLO_INFERENCE_MODE"] = "strict_custom"
    env["BACKEND_PORT"] = str(STRICT_VISION_BACKEND_PORT)
    proc = _spawn(
        [
            "uv",
            "run",
            "--no-sync",
            "--project",
            str(BACKEND_ROOT),
            "uvicorn",
            "tomori.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(STRICT_VISION_BACKEND_PORT),
        ],
        log_name="backend-strict-vision.log",
        env=env,
    )
    try:
        _wait_http_ok(
            f"{STRICT_VISION_BACKEND_URL}/api/v1/health", timeout=150, proc=proc
        )
        yield STRICT_VISION_BACKEND_URL
    finally:
        _terminate(proc, label="backend:18143")
        if _port_is_listening(STRICT_VISION_BACKEND_PORT):
            raise RuntimeError(
                f"后端进程已回收但端口 {STRICT_VISION_BACKEND_PORT} 仍在监听"
            )


@pytest.fixture(scope="session")
def e2e_artifacts() -> Iterator[Path]:
    (
        """Screenshot directory; the per-test count backs the `artifacts N` """
        """evidence figure."""
    )
    ARTIFACT_DIR.mkdir(parents=True, exist_ok=True)
    for stale in ARTIFACT_DIR.glob("*.png"):
        stale.unlink()
    yield ARTIFACT_DIR


@pytest.fixture(scope="session")
def e2e_upload_files(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    """Materialize real static inspection images for `<input type=file>` uploads."""
    base = tmp_path_factory.mktemp("e2e-uploads")
    files = {
        "night_normal_lit": base / "night_normal_lit.png",
        "occluded_fault": base / "occluded_fault.png",
        "repair_photo": base / "repair_photo.jpg",
        "acceptance_photo": base / "acceptance_photo.jpg",
    }
    files["night_normal_lit"].write_bytes(make_night_normal_lit_png())
    files["occluded_fault"].write_bytes(make_occluded_fault_png())
    files["repair_photo"].write_bytes(make_static_image("JPEG", bg_color=(12, 88, 144)))
    files["acceptance_photo"].write_bytes(
        make_static_image("JPEG", bg_color=(30, 160, 90))
    )
    return files


@pytest.fixture(scope="session")
def frontend_url(frontend_server: str) -> str:
    return frontend_server


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(
    item: pytest.Item, call: pytest.CallInfo[Any]
) -> Generator[None, Any, Any]:
    report = yield
    if report.when == "call":
        item.stash[_E2E_CALL_FAILED] = report.failed
    return report


_E2E_CALL_FAILED = pytest.StashKey[bool]()


def _safe_url(url: str) -> str:
    parts = urlsplit(url)
    allowed = {
        "login",
        "dashboard",
        "inspection",
        "new",
        "tickets",
        "repairs",
        "dispatch",
        "403",
    }
    path = "/".join(
        part if part in allowed else "<id>" if part.isdecimal() else "<redacted>"
        for part in parts.path.split("/")
        if part
    )
    host = (
        parts.hostname
        if parts.hostname in {"127.0.0.1", "localhost"}
        else "<external>"
    )
    port = f":{parts.port}" if parts.port else ""
    return f"{parts.scheme}://{host}{port}/{path}"


def _record_request_failed(events: list[dict[str, str]], failed: Request) -> None:
    failure = failed.failure or ""
    if failure.startswith("net::ERR_ABORTED"):
        return
    events.append(
        {
            "event": "requestfailed",
            "url": _safe_url(failed.url),
            "method": failed.method,
            "resource_type": failed.resource_type,
            "failure": failure,
        }
    )


@pytest.fixture(autouse=True)
def _artifact_capture(
    request: pytest.FixtureRequest,
    page: Page,
    e2e_artifacts: Path,
) -> Iterator[None]:
    """Save screenshots and secret-free structural diagnostics for failed calls."""
    events: list[dict[str, str]] = []
    resource_errors: list[tuple[str, dict[str, str]]] = []
    error_responses: set[str] = set()

    def record_console(message: Any) -> None:
        if message.type != "error":
            return
        event = {"event": "console_error"}
        if message.text.startswith(
            "Failed to load resource: the server responded with a status of "
        ):
            resource_errors.append((message.location["url"], event))
        else:
            events.append(event)

    page.on("console", record_console)
    page.on(
        "response",
        lambda response: error_responses.add(response.url)
        if response.status >= 400
        else None,
    )
    page.on("pageerror", lambda _error: events.append({"event": "pageerror"}))
    page.on("requestfailed", lambda failed: _record_request_failed(events, failed))
    yield
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", request.node.nodeid)[-120:]
    try:
        page.screenshot(path=str(e2e_artifacts / f"{safe}.png"), full_page=True)
    except Exception as exc:
        print(
            f"[e2e] artifact screenshot skipped for {request.node.nodeid}: "
            f"{type(exc).__name__}"
        )
    events.extend(event for url, event in resource_errors if url not in error_responses)
    call_failed = request.node.stash.get(_E2E_CALL_FAILED, False)
    if not call_failed and not events:
        return
    try:
        diagnostic = {"url": _safe_url(page.url), "events": events}
        (e2e_artifacts / f"{safe}.diagnostic.json").write_text(
            json.dumps(diagnostic, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        structure = page.evaluate(
            "() => {\n"
            "          const root = document.documentElement.cloneNode(true);\n"
            "          for (const node of root.querySelectorAll('script,style')) "
            "node.remove();\n"
            "          const walker = document.createTreeWalker(root, "
            "NodeFilter.SHOW_TEXT);\n"
            "          const texts = []; while (walker.nextNode()) "
            "texts.push(walker.currentNode);\n"
            "          for (const text of texts) text.textContent = '';\n"
            "          for (const element of [root, ...root.querySelectorAll('*')]) {\n"
            "            for (const attr of [...element.attributes]) "
            "element.removeAttribute(attr.name);\n"
            "          }\n"
            "          return root.outerHTML;\n"
            "        }"
        )
        (e2e_artifacts / f"{safe}.structure.html").write_text(
            structure, encoding="utf-8"
        )
    except Exception as exc:
        print(f"[e2e] diagnostic capture skipped: {type(exc).__name__}")
    if events and not call_failed:
        pytest.fail(f"Unexpected browser events: {events}", pytrace=False)


# ── interaction helpers (testids are the frozen contract) ────────────────────
MESSAGE_BOX_NOTE = (
    "Element Plus `ElMessageBox.confirm` 渲染在 Vue app 之外且 "
    "`src/frontend/src` 未外包封装，"
    "无法承载 data-testid；确认弹窗只能按 role=button + 可见名称定位。"
)


def open_app(page: Page, frontend_url: str, path: str = "/login") -> None:
    """Navigate to a route and wait until the SPA finished its first render."""
    page.goto(f"{frontend_url}{path}", wait_until="networkidle")


# auditor `batch19` `P3-2`: `auth-username-input` 偶发 `30s` 渲染超时
# （vite 冷编译/资源抖动）。
# 统一登录/登出入口加「visibility 等待 + 指数退避重试 + 失败落诊断快照」。
_LOGIN_BACKOFF_SECONDS: tuple[float, ...] = (0.0, 2.0, 5.0)


def _diagnose(page: Page, *, label: str) -> str:
    """落最后截图 + URL/title，供 flake 诊断（与 `_artifact_capture` 同目录）。"""
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    shot = LOG_DIR / f"{label}-diag-{int(time.time())}.png"
    import contextlib

    with contextlib.suppress(Exception):  # 截图失败不能让诊断本身再失败
        page.screenshot(path=str(shot), full_page=True)
    url, title = "<unavailable>", "<unavailable>"
    with contextlib.suppress(Exception):
        url, title = page.url, page.title()
    return f"url={url!r} title={title!r} screenshot={shot}"


def login(page: Page, frontend_url: str, account_key: str) -> None:
    """Log in through the real form using only frozen `data-testid` anchors.

    `auth-username-input` render flake（`P3-2`）：`expect().to_be_visible` 确认 +
    `(0, 2, 5)s` 指数退避最多 3 次导航重试；仍失败则落截图与页面上下文后抛出。
    """
    username, secret = DEMO_CREDENTIALS[account_key]
    last_exc: Exception | None = None
    for _attempt, delay in enumerate(_LOGIN_BACKOFF_SECONDS, start=1):
        if delay > 0:
            # 指数退避休眠节拍（backoff），不是元素等待 —— `auth-username-input` 可见性
            # 由下方 `expect().to_be_visible` 保证；
            # 此处仅让下一次重试在冷编译后错峰发起。
            page.wait_for_timeout(int(delay * 1000))
        try:
            open_app(page, frontend_url, "/login")
            expect(page.get_by_test_id("auth-username-input")).to_be_visible(
                timeout=30_000
            )
            break
        except Exception as exc:  # noqa: BLE001 — 重试循环需捕获一切动作性失败
            last_exc = exc
    else:
        raise AssertionError(
            f"login({account_key}): auth-username-input 在 "
            f"{len(_LOGIN_BACKOFF_SECONDS)} 次尝试后仍不可见 — "
            f"{_diagnose(page, label='login-flake')}"
        ) from last_exc
    page.get_by_test_id("auth-username-input").fill(username)
    page.get_by_test_id("auth-password-input").fill(secret)
    page.get_by_test_id("auth-login-submit").click()
    page.wait_for_function(
        "() => !window.location.pathname.startsWith('/login')", timeout=20_000
    )


def logout(page: Page) -> None:
    """Log out via the frozen `auth-logout-btn`（桌面/移动双锚取第一个可见）。"""
    btn = page.get_by_test_id("auth-logout-btn").first
    expect(btn).to_be_visible(timeout=30_000)
    btn.click()
    page.wait_for_function(
        "() => window.location.pathname.startsWith('/login')", timeout=20_000
    )


def confirm_message_box(page: Page, confirm_label: str) -> None:
    (
        """Accept an `ElMessageBox.confirm` dialog (no testid available, """
        """see `MESSAGE_BOX_NOTE`)."""
    )
    page.get_by_role("button", name=confirm_label, exact=True).click()


def select_option(page: Page, select_testid: str, option_testid: str) -> None:
    """Drive an `el-select` (`:teleported=false`) and pick an option by its testid."""
    page.get_by_test_id(select_testid).click()
    option = page.get_by_test_id(option_testid)
    option.wait_for(state="visible", timeout=10_000)
    option.click()


def _localhost_client() -> httpx.Client:
    (
        """httpx client that ignores proxy env vars.

    The host's `no_proxy` contains a bracketed `[::1]` entry, which """
        """`httpx` 0.28 cannot
    parse (`ValueError: invalid literal for int() ... ':1]'`). """
        """Chromium handles the same
    env correctly, so only the Python-side assertions need `trust_env=False`.
    """
    )
    return httpx.Client(trust_env=False, timeout=30)


def api_login(backend_url: str, account_key: str) -> str:
    (
        """Direct backend login returning a Bearer token (for real captured """
        """error payloads)."""
    )
    username, secret = DEMO_CREDENTIALS[account_key]
    with _localhost_client() as client:
        resp = client.post(
            f"{backend_url}/api/v1/auth/login",
            json={"username": username, "password": secret},
        )
    resp.raise_for_status()
    payload: dict[str, Any] = resp.json()
    return str(payload["access_token"])


def create_lighting_point(
    backend_url: str, admin_token: str, *, point_code: str
) -> int:
    (
        """Create a real lighting point through `POST /lighting-points` """
        """(production path).

    AI-candidate tests need a point that has never produced an """
        """active ticket, otherwise the
    real `409 DUPLICATE_ACTIVE_TICKET` guard fires across tests.
    """
    )
    payload = {
        "point_code": point_code,
        "region_id": 2,
        "name": f"E2E 点位 {point_code}",
        "road_name": "E2E 测试路段",
        "road_level": "BRANCH",
        "longitude": "113.6812340",
        "latitude": "34.7891230",
        "lamp_count": 1,
        "power_supply_type": "GRID",
    }
    with _localhost_client() as client:
        created = client.post(
            f"{backend_url}/api/v1/lighting-points",
            headers={"Authorization": f"Bearer {admin_token}"},
            json=payload,
        )
    if created.status_code != 201:
        raise RuntimeError(
            f"创建 E2E 照明点位失败（{created.status_code}）：{created.text}"
        )
    body: dict[str, Any] = created.json()
    return int(body["id"])


def api_get(backend_url: str, token: str, path: str) -> httpx.Response:
    (
        """Authenticated GET against the real backend (independent of the """
        """browser context)."""
    )
    with _localhost_client() as client:
        return client.get(
            f"{backend_url}{path}", headers={"Authorization": f"Bearer {token}"}
        )


def api_post(
    backend_url: str, token: str, path: str, *, json_body: Any = None
) -> httpx.Response:
    """Authenticated POST against the real backend."""
    with _localhost_client() as client:
        return client.post(
            f"{backend_url}{path}",
            headers={"Authorization": f"Bearer {token}"},
            json=json_body,
        )


# ── collection guard ─────────────────────────────────────────────────────────
_E2E_DIR = str(Path(__file__).resolve().parent)


def pytest_collection_modifyitems(
    config: pytest.Config, items: list[pytest.Item]
) -> None:
    (
        """Run E2E only when explicitly targeted (`tests/integration/e2e`) """
        """or `TOMORI_E2E=1`.

    Browser E2E runs as a separate serial gate (via """
        """`tests/integration/e2e/run_split.py` and the
    built-in 4-port lease guard in """
        """`tests/integration/e2e/guard.py`) because it boots real
    `uvicorn` + `vite` servers plus Chromium. `testpaths` in """
        """`src/backend/pyproject.toml` is
    `["tests"]`, so plain `pytest tests` or `pytest """
        """tests/integration` would otherwise pull E2E
    items into the unit/integration gate. Skipping keeps that gate """
        """fast and hermetic while leaving
    explicit E2E execution intact. Only items under """
        """`tests/integration/e2e/` are touched.
    """
    )
    if os.environ.get("TOMORI_E2E") == "1":
        return
    if any(
        "tests/integration/e2e" in str(arg).replace("\\", "/") for arg in config.args
    ):
        return
    skip_marker = pytest.mark.skip(
        reason="E2E 需显式指定 `pytest tests/integration/e2e` 或 TOMORI_E2E=1"
        "（请使用 tests/integration/e2e/run_split.py）"
    )
    for item in items:
        if str(item.path).startswith(_E2E_DIR):
            item.add_marker(skip_marker)
