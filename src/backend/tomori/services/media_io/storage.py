"""公开媒体服务入口，负责上传数量校验和本地证据存储。"""

from __future__ import annotations

import logging
import os
import re
import uuid
from collections.abc import Callable, Iterable
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Final
from zoneinfo import ZoneInfo

from tomori.services.exceptions import (
    NO_FILES,
    TOO_MANY_FILES,
    UNSUPPORTED_IMAGE_FORMAT,
    VALIDATION_ERROR,
    AppError,
)
from tomori.services.media_io.images import (
    ALLOWED_IMAGE_EXTENSIONS,
    ValidatedMediaFile,
)
from tomori.settings import MAX_FILES_PER_REQUEST

__all__ = [
    "MediaPathTraversalError",
    "cleanup_files",
    "resolve_evidence_paths",
    "save_upload_file",
    "validate_upload_count",
]

_SAFE_ANALYSIS_ID_RE: Final[re.Pattern[str]] = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$"
)
_SHANGHAI_TZ: Final[ZoneInfo] = ZoneInfo("Asia/Shanghai")


class MediaPathTraversalError(AppError, ValueError):
    """存储路径或 analysis_id 存在越界 / 路径穿越风险。

    同时兼容 AppError 与 ValueError。
    """


def validate_upload_count(
    count: int,
    *,
    min_count: int = 1,
    max_count: int = MAX_FILES_PER_REQUEST,
) -> None:
    """校验单次请求上传文件个数范围（默认 1..10；人工报障传 `min_count=0`）。"""
    if count < 0:
        raise AppError(
            VALIDATION_ERROR,
            "上传文件数量不能为负数",
            {"count": count, "min_count": min_count, "max_count": max_count},
        )
    if count < min_count:
        if count == 0:
            raise AppError(
                NO_FILES,
                "至少需要上传 1 张静态巡查图片",
                {"count": count, "min_count": min_count, "max_count": max_count},
            )
        raise AppError(
            VALIDATION_ERROR,
            f"上传文件数量 {count} 少于最低要求 {min_count}",
            {"count": count, "min_count": min_count, "max_count": max_count},
        )
    if count > max_count:
        raise AppError(
            TOO_MANY_FILES,
            f"单次请求最多允许上传 {max_count} 个文件，当前为 {count} 个",
            {"count": count, "min_count": min_count, "max_count": max_count},
        )


def save_upload_file(
    validated: ValidatedMediaFile,
    upload_dir: Path,
    *,
    now: datetime | None = None,
    on_created: Callable[[Path, os.stat_result], None] | None = None,
) -> tuple[str, Path]:
    """独占创建图片文件；on_created 在创建成功后、写入内容前同步调用。"""
    if not validated.content:
        raise AppError(
            VALIDATION_ERROR, "无法保存空图片载荷", {"reason": "EMPTY_BUFFER"}
        )

    clean_ext = validated.ext.lstrip(".").lower()
    if f".{clean_ext}" not in ALLOWED_IMAGE_EXTENSIONS:
        raise AppError(
            UNSUPPORTED_IMAGE_FORMAT,
            f"非法的图片存储扩展名: {validated.ext}",
            {"ext": validated.ext},
        )

    if now is None:
        ts = datetime.now(_SHANGHAI_TZ)
    elif now.tzinfo is None:
        ts = now.replace(tzinfo=_SHANGHAI_TZ)
    else:
        ts = now.astimezone(_SHANGHAI_TZ)

    yyyy = f"{ts.year:04d}"
    mm = f"{ts.month:02d}"
    file_name = f"{uuid.uuid4()}.{clean_ext}"
    relative_path = f"{yyyy}/{mm}/{file_name}"

    target_dir = upload_dir / yyyy / mm
    target_dir.mkdir(parents=True, exist_ok=True)
    full_path = target_dir / file_name
    handle = full_path.open("xb")
    created_stat: os.stat_result | None = None
    try:
        created_stat = os.fstat(handle.fileno())
        if on_created is not None:
            on_created(full_path, created_stat)
        handle.write(validated.content)
        handle.close()
    except BaseException:
        if created_stat is None:
            try:
                created_stat = os.fstat(handle.fileno())
            except BaseException:
                logging.getLogger(__name__).exception(
                    "Failed to retry ownership metadata for media file %s", full_path
                )
        try:
            handle.close()
        except BaseException:
            logging.getLogger(__name__).exception(
                "Failed to close media file %s", full_path
            )
        if created_stat is None:
            logging.getLogger(__name__).exception(
                "Cannot obtain ownership metadata; retained unregistered upload: %s",
                full_path,
            )
        else:
            try:
                current_stat = full_path.lstat()
            except FileNotFoundError:
                pass
            except OSError:
                logging.getLogger(__name__).exception(
                    "Cannot verify media file ownership for cleanup: %s", full_path
                )
            else:
                if os.path.samestat(created_stat, current_stat):
                    cleanup_files((full_path,))
                else:
                    logging.getLogger(__name__).error(
                        "Media file was replaced; retained during cleanup: %s",
                        full_path,
                    )
        raise
    return relative_path, full_path


def cleanup_files(paths: Iterable[Path]) -> None:
    """Best-effort 删除磁盘文件（用于视觉降级 D2 整笔回滚）。"""
    for path in paths:
        try:
            candidate = Path(path)
            if not candidate.is_dir():
                candidate.unlink(missing_ok=True)
        except OSError:
            logging.getLogger(__name__).exception(
                "Failed to clean up media file %s", path
            )


def _validate_relative_storage_path(storage_path: str) -> PurePosixPath:
    if not storage_path or not storage_path.strip() or "\x00" in storage_path:
        raise MediaPathTraversalError(
            VALIDATION_ERROR,
            "证据存储路径无效",
            {"reason": "INVALID_STORAGE_PATH"},
        )
    if "\\" in storage_path or storage_path.startswith("/"):
        raise MediaPathTraversalError(
            VALIDATION_ERROR,
            "禁止绝对路径或反斜杠路径",
            {"reason": "PATH_TRAVERSAL_BLOCKED"},
        )
    if len(storage_path) >= 2 and storage_path[1] == ":":
        raise MediaPathTraversalError(
            VALIDATION_ERROR,
            "禁止盘符路径",
            {"reason": "PATH_TRAVERSAL_BLOCKED"},
        )
    posix_path = PurePosixPath(storage_path)
    if not posix_path.parts or ".." in posix_path.parts:
        raise MediaPathTraversalError(
            VALIDATION_ERROR,
            "检测到路径穿越片段，已拒绝访问",
            {"reason": "PATH_TRAVERSAL_BLOCKED"},
        )
    return posix_path


def resolve_evidence_paths(
    storage_path: str,
    analysis_id: str | uuid.UUID | None,
    upload_dir: Path,
) -> tuple[Path, Path | None]:
    """安全解析原图与可选标注图路径，严格阻断 `..` 与符号链接目录逃逸。"""
    rel_path = _validate_relative_storage_path(storage_path)
    base_dir = upload_dir.resolve()
    raw_path = (base_dir / rel_path).resolve()
    if not raw_path.is_relative_to(base_dir) or raw_path == base_dir:
        raise MediaPathTraversalError(
            VALIDATION_ERROR,
            "证据文件路径越界，已拒绝访问",
            {"reason": "PATH_TRAVERSAL_BLOCKED"},
        )

    if analysis_id is None:
        return raw_path, None

    aid = str(analysis_id).strip()
    if not aid:
        return raw_path, None
    if ".." in aid or not _SAFE_ANALYSIS_ID_RE.fullmatch(aid):
        raise MediaPathTraversalError(
            VALIDATION_ERROR,
            "非法的 analysis_id，已拒绝路径解析",
            {"reason": "INVALID_ANALYSIS_ID"},
        )

    vision_dir = (base_dir / "vision").resolve()
    if not vision_dir.is_relative_to(base_dir) or vision_dir == base_dir:
        raise MediaPathTraversalError(
            VALIDATION_ERROR,
            "标注目录存在越界风险，已拒绝访问",
            {"reason": "PATH_TRAVERSAL_BLOCKED"},
        )

    annotated_path = (vision_dir / f"{aid}_annotated.jpg").resolve()
    if not annotated_path.is_relative_to(vision_dir) or annotated_path == vision_dir:
        raise MediaPathTraversalError(
            VALIDATION_ERROR,
            "标注图片路径越界，已拒绝访问",
            {"reason": "PATH_TRAVERSAL_BLOCKED"},
        )

    return raw_path, annotated_path
