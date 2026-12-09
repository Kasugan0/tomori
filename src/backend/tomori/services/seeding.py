"""Execute the PostgreSQL demo seed and publish its evidence images."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import stat
import uuid
from datetime import datetime
from pathlib import Path
from typing import Literal

from psycopg import AsyncConnection
from psycopg.errors import RaiseException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from tomori.db.types import ensure_utc
from tomori.services.auth import hash_password, resolve_demo_role_passwords
from tomori.services.media_io.storage import cleanup_files, resolve_evidence_paths
from tomori.services.media_journal import FileJournal, join_task
from tomori.services.tickets.evidence import _lock_upload_files
from tomori.settings import Settings, get_settings

logger = logging.getLogger(__name__)

_DEMO_SEED_ADVISORY_LOCK_KEY = 0x544F4D4F_52495344


def resolve_demo_assets_dir(explicit_dir: Path | None = None) -> Path:
    """解析图片目录：显式参数、环境变量、当前目录、后端目录、容器目录。"""
    if explicit_dir is not None:
        resolved = explicit_dir.resolve()
        if not resolved.is_dir():
            raise FileNotFoundError(f"Demo assets directory not found: {resolved}")
        return resolved

    settings_dir = get_settings().demo_assets_dir
    if settings_dir is not None:
        resolved = settings_dir.resolve()
        if not resolved.is_dir():
            raise FileNotFoundError(
                f"Configured DEMO_ASSETS_DIR directory not found: {resolved}"
            )
        return resolved

    candidates: list[Path] = [Path.cwd() / "assets" / "demo"]
    file_parents = Path(__file__).resolve().parents
    candidates.append(file_parents[2] / "assets" / "demo")
    candidates.append(Path("/app/assets/demo"))

    checked: list[str] = []
    for candidate in candidates:
        resolved = candidate.resolve()
        checked.append(str(resolved))
        if resolved.is_dir():
            return resolved

    raise FileNotFoundError(
        "Demo assets directory 'assets/demo' not found; searched: " + ", ".join(checked)
    )


def _write_atomic_exclusive(
    target: Path, content: bytes, *, expected_sha256: str
) -> bool:
    """无覆盖原子写盘：同摘要跳过，否则校验冲突。返回 True 仅表示本次新建了文件。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        candidate = target.parent / f".demo-tmp-{uuid.uuid4().hex}.tmp"

        def open_temporary(path: str, flags: int) -> int:
            nonlocal tmp_path
            fd = os.open(path, flags, 0o600)
            tmp_path = candidate
            return fd

        # Close explicitly so a close failure cannot replace an earlier write error.
        handle = open(candidate, "xb", opener=open_temporary)  # noqa: SIM115
        try:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
            written_stat = os.fstat(handle.fileno())
        except BaseException:
            try:
                handle.close()
            except BaseException:
                logger.exception("Failed to close demo temporary file %s", tmp_path)
            raise
        handle.close()
        try:
            os.link(candidate, target)
            created = True
        except FileExistsError:
            actual_sha = hashlib.sha256(target.read_bytes()).hexdigest()
            if actual_sha != expected_sha256:
                raise RuntimeError(
                    f"Existing demo media file checksum mismatch at {target}: "
                    f"expected {expected_sha256}, got {actual_sha}"
                ) from None
            created = False
    except BaseException:
        if tmp_path is not None:
            cleanup_files([tmp_path])
        raise
    try:
        candidate.unlink(missing_ok=True)
    except OSError:
        logger.exception("Failed to remove demo temporary file %s", candidate)
        if created:
            _remove_failed_publication(target, written_stat)
        raise
    return created


def _remove_failed_publication(target: Path, written_stat: os.stat_result) -> None:
    try:
        target_stat = target.lstat()
    except OSError:
        logger.exception("Cannot verify demo target for cleanup: %s", target)
        return
    if stat.S_ISREG(target_stat.st_mode) and os.path.samestat(
        written_stat, target_stat
    ):
        cleanup_files([target])
    else:
        logger.error("Demo target was replaced; retained during cleanup: %s", target)


def _publish_demo_media(
    assets_dir: Path, upload_dir: Path, media: list[tuple[str, str]]
) -> int:
    checked: list[tuple[Path, bytes, str]] = []
    for filename, expected_sha256 in media:
        source = (assets_dir / filename).resolve()
        if not source.is_relative_to(assets_dir):
            raise ValueError(f"Demo asset path escapes its directory: {filename}")
        content = source.read_bytes()
        if hashlib.sha256(content).hexdigest() != expected_sha256:
            raise RuntimeError(f"Demo asset checksum mismatch: {filename}")
        storage_path = f"demo/{expected_sha256}.jpg"
        target, _ = resolve_evidence_paths(storage_path, None, upload_dir)
        checked.append((target, content, expected_sha256))

    return sum(
        _write_atomic_exclusive(target, content, expected_sha256=sha256)
        for target, content, sha256 in checked
    )


async def publish_demo_media(
    session: AsyncSession, *, upload_dir: Path, demo_assets_dir: Path | None = None
) -> int:
    """Publish and repair the image files declared by the SQL seed transaction."""
    rows = await session.execute(
        text("SELECT filename, sha256 FROM pg_temp.tomori_seed_media ORDER BY filename")
    )
    media = list(rows.tuples())
    if not media:
        return 0
    return await FileJournal().run_worker(
        _publish_demo_media, resolve_demo_assets_dir(demo_assets_dir), upload_dir, media
    )


def _read_seed_sql() -> str:
    source = Path(__file__).resolve().parents[3] / "database" / "seed.sql"
    if not source.is_file():
        source = Path("/app/database/seed.sql")
    return source.read_text(encoding="utf-8")


async def _execute_seed(
    session: AsyncSession, parameters: dict[str, str]
) -> dict[str, int]:
    connection = await session.connection()
    raw = await connection.get_raw_connection()
    driver = raw.driver_connection
    if not isinstance(driver, AsyncConnection):
        raise TypeError("Demo seeding requires an asynchronous Psycopg connection")
    async with driver.cursor() as cursor:
        await cursor.executemany("SELECT set_config(%s, %s, true)", parameters.items())
        try:
            await cursor.execute(_read_seed_sql(), prepare=False)
        except RaiseException as exc:
            raise RuntimeError(exc.diag.message_primary) from exc
        await cursor.execute("SELECT kind, created FROM pg_temp.tomori_seed_counts")
        return dict(await cursor.fetchall())


async def seed_demo_data(
    session: AsyncSession,
    *,
    settings: Settings | None = None,
    include_scenarios: bool | None = None,
    profile: Literal["basic", "rich"] | None = None,
    upload_dir: Path | None = None,
    demo_assets_dir: Path | None = None,
    now: datetime | None = None,
) -> dict[str, int]:
    """Write demo rows, then publish their evidence before the caller commits."""
    settings = settings if settings is not None else get_settings()
    scenarios = include_scenarios
    if scenarios is None:
        scenarios = profile is not None or settings.app_env.strip().lower() not in {
            "test",
            "production",
        }
    selected = (profile or settings.seed_demo_profile) if scenarios else "base"
    passwords = resolve_demo_role_passwords(settings=settings)
    parameters = {
        f"tomori.seed_{role.lower()}_hash": hash_password(secret)
        for role, secret in passwords.items()
    }
    parameters["tomori.seed_profile"] = selected
    parameters["tomori.seed_now"] = ensure_utc(now).isoformat() if now else ""

    if session.in_nested_transaction():
        raise RuntimeError("演示种子需要外层事务")

    try:
        previous_timeout, timeout_ms, search_path = (
            await session.execute(
                text(
                    "SELECT current_setting('lock_timeout'), setting, "
                    "current_setting('search_path') FROM pg_settings "
                    "WHERE name = 'lock_timeout'"
                )
            )
        ).one()
        cap_timeout = int(timeout_ms) == 0 or int(timeout_ms) > 5000
        if cap_timeout:
            await session.execute(text("SET LOCAL lock_timeout = '5s'"))
        await session.execute(
            text("SELECT pg_advisory_xact_lock(:lock_key)"),
            {"lock_key": _DEMO_SEED_ADVISORY_LOCK_KEY},
        )
        if scenarios:
            await _lock_upload_files(session)
        await session.flush()
        counts = await _execute_seed(session, parameters)
        await session.execute(
            text(
                "SELECT set_config('lock_timeout', :timeout, true), "
                "set_config('search_path', :search_path, true)"
            ),
            {"timeout": previous_timeout, "search_path": search_path},
        )
        counts["files_written"] = (
            await publish_demo_media(
                session,
                upload_dir=upload_dir or settings.upload_dir,
                demo_assets_dir=demo_assets_dir or settings.demo_assets_dir,
            )
            if scenarios
            else 0
        )
        return counts
    except BaseException as error:
        if session.in_transaction():
            try:
                await join_task(asyncio.create_task(session.rollback()))
            except BaseException as rollback_error:
                raise error from rollback_error
        raise
