"""Coordinate caller-owned upload files with database commit and rollback outcomes."""

from __future__ import annotations

import asyncio
import logging
import os
import uuid
from collections.abc import Callable
from enum import Enum, auto
from pathlib import Path
from typing import ParamSpec, TypeVar

from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)
P = ParamSpec("P")
T = TypeVar("T")


class JournalState(Enum):
    OPEN = auto()
    COMMITTING = auto()
    COMMITTED = auto()
    UNKNOWN = auto()


async def join_task[T](task: asyncio.Task[T]) -> T:
    while True:
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            if task.done():
                return task.result()


class FileJournal:
    """Track files in a controlled upload directory shared by cooperating processes.

    Identity checks before unlink are non-atomic and do not protect hostile directory
    mutation.
    """

    def __init__(self) -> None:
        self.owned_paths: set[Path] = set()
        self._identities: dict[Path, tuple[int, int]] = {}
        self.state = JournalState.OPEN
        self._worker: asyncio.Task[object] | None = None
        self._commit: asyncio.Task[None] | None = None

    def track_created(self, path: Path, created_stat: os.stat_result) -> None:
        if self.state is not JournalState.OPEN:
            raise RuntimeError("cannot register files after commit starts")
        identity = (created_stat.st_dev, created_stat.st_ino)
        if path in self._identities and self._identities[path] != identity:
            raise RuntimeError(f"media identity changed: {path}")
        self._identities[path] = identity
        self.owned_paths.add(path)

    def owned_identity(self, path: Path) -> tuple[int, int]:
        """Return the device and inode recorded when the caller registered the file."""
        return self._identities[path]

    def discard_owned(self, path: Path) -> None:
        if path not in self.owned_paths:
            raise ValueError("path is not owned by this journal")
        try:
            stat = path.lstat()
        except FileNotFoundError:
            pass
        else:
            if (stat.st_dev, stat.st_ino) != self._identities[path]:
                raise RuntimeError(f"media identity changed: {path}")
            path.unlink(missing_ok=True)
        self.owned_paths.remove(path)
        del self._identities[path]

    def reserve_annotation(self, upload_dir: Path) -> tuple[str, Path]:
        vision_dir = upload_dir / "vision"
        vision_dir.mkdir(parents=True, exist_ok=True)
        analysis_id = str(uuid.uuid4())
        path = vision_dir / f"{analysis_id}_annotated.jpg"
        created = path.open("xb")
        try:
            try:
                created_stat = os.fstat(created.fileno())
            except OSError as first_error:
                try:
                    created_stat = os.fstat(created.fileno())
                except OSError as retry_error:
                    first_error.add_note(
                        f"annotation fstat retry failed: {retry_error!r}"
                    )
                    raise first_error from None
            self.track_created(path, created_stat)
        except BaseException as original:
            logger.exception("could not register annotation placeholder %s", path)
            try:
                created.close()
            except BaseException as close_error:
                original.add_note(f"annotation handle close failed: {close_error!r}")
            raise
        created.close()
        return analysis_id, path

    async def run_worker(
        self, func: Callable[P, T], *args: P.args, **kwargs: P.kwargs
    ) -> T:
        if self._worker is not None and not self._worker.done():
            raise RuntimeError("media worker already running")
        task = asyncio.create_task(asyncio.to_thread(func, *args, **kwargs))
        self._worker = task
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError as cancelled:
            try:
                await join_task(task)
            except BaseException as exc:
                cancelled.add_note(f"media worker failed while cancelling: {exc!r}")
            raise

    async def commit(self, session: AsyncSession) -> None:
        if self.state is not JournalState.OPEN:
            raise RuntimeError("journal is not open")
        self.state = JournalState.COMMITTING
        task = asyncio.create_task(session.commit())
        self._commit = task
        try:
            await asyncio.shield(task)
        except BaseException as original:
            self.state = JournalState.UNKNOWN
            try:
                await join_task(task)
            except BaseException as exc:
                if exc is not original:
                    original.add_note(f"commit task failed: {exc!r}")
            raise
        self.state = JournalState.COMMITTED

    async def rollback_and_cleanup(self, session: AsyncSession) -> None:
        task = asyncio.create_task(self._rollback_and_cleanup(session))
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as cancelled:
            try:
                await join_task(task)
            except BaseException as exc:
                cancelled.add_note(f"rollback or media cleanup failed: {exc!r}")
            raise

    async def _rollback_and_cleanup(self, session: AsyncSession) -> None:
        if self._worker is not None:
            try:
                await join_task(self._worker)
            except Exception:
                logger.exception("media worker failed before rollback")
        if self._commit is not None:
            try:
                await join_task(self._commit)
            except Exception:
                logger.exception("media commit failed; file ownership remains unknown")
        await session.rollback()
        if self.state is JournalState.OPEN:
            errors: list[Exception] = []
            for path in tuple(self.owned_paths):
                try:
                    self.discard_owned(path)
                except Exception as exc:
                    logger.exception("could not clean owned media %s", path)
                    errors.append(exc)
            if errors:
                raise ExceptionGroup("media cleanup failed", errors)
        elif self.state is JournalState.UNKNOWN:
            logger.warning(
                "media commit outcome unknown; retaining files: %s", self.owned_paths
            )
