"""拒绝表单、JSON 及上传文件名中的视频流地址和清单。"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Final

from tomori.services.exceptions import MEDIA_VIDEO_STREAM_FORBIDDEN, AppError

_STREAM_SCHEME_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:^|[\s\"'(=,;])(?:rtsp|rtsps|rtmp|rtmps|mms|srt):/", re.IGNORECASE
)
_STREAM_MANIFEST_SUFFIXES: Final[tuple[str, ...]] = (".m3u8", ".mpd")
_FILENAME_STREAM_SUFFIXES: Final[tuple[str, ...]] = (".m3u8", ".mpd", ".ts", ".m4s")

_SUSPICIOUS_KEY_EXACT: Final[frozenset[str]] = frozenset(
    {
        "stream_url",
        "stream_uri",
        "video_url",
        "video_uri",
        "video_stream",
        "live_stream",
        "live_url",
        "rtsp_url",
        "rtmp_url",
        "hls_url",
        "mpd_url",
        "camera",
        "camera_url",
        "camera_uri",
        "camera_stream",
        "camera_ip",
    }
)
_SUSPICIOUS_KEY_PREFIXES: Final[tuple[str, ...]] = (
    "camera_",
    "stream_",
    "rtsp_",
    "rtmp_",
    "video_stream",
    "live_stream",
)
_SUSPICIOUS_KEY_SUFFIXES: Final[tuple[str, ...]] = (
    "_stream_url",
    "_stream_uri",
    "_rtsp_url",
    "_rtmp_url",
)


def _check_field_name(key: object) -> str:
    key_name = str(key)
    lowered = key_name.strip().lower()
    if (
        lowered in _SUSPICIOUS_KEY_EXACT
        or lowered.startswith(_SUSPICIOUS_KEY_PREFIXES)
        or lowered.endswith(_SUSPICIOUS_KEY_SUFFIXES)
    ):
        raise AppError(
            MEDIA_VIDEO_STREAM_FORBIDDEN,
            f"禁止提交实时流/摄像头字段 {key_name}",
            {"detected_kind": "STREAM_FIELD", "field": key_name},
        )
    return key_name


def _contains_stream_indicator(
    value: str,
    *,
    suffixes: tuple[str, ...] = _STREAM_MANIFEST_SUFFIXES,
) -> bool:
    stripped = value.strip()
    if not stripped:
        return False
    if _STREAM_SCHEME_RE.search(stripped):
        return True
    for token in stripped.lower().split():
        cleaned = token.strip("\"'()[]{}<>,;")
        path_part = cleaned.split("?", 1)[0].split("#", 1)[0]
        if path_part.endswith(suffixes):
            return True
    return False


def reject_stream_filename(filename: str, *, file_index: int) -> None:
    """拒绝用上传文件名提交视频流地址、清单或分片。"""
    if _contains_stream_indicator(filename, suffixes=_FILENAME_STREAM_SUFFIXES):
        raise AppError(
            MEDIA_VIDEO_STREAM_FORBIDDEN,
            "仅支持静态巡查图片，严禁提交实时视频流地址或清单",
            {"file_index": file_index, "detected_kind": "STREAM_URL"},
        )


def _inspect_value_for_streams(value: object, *, key_name: str | None = None) -> None:
    if value is None or isinstance(
        value, (bytes, bytearray, memoryview, int, float, bool)
    ):
        return
    if isinstance(value, str):
        if _contains_stream_indicator(value):
            details: dict[str, str] = {"detected_kind": "STREAM_URL"}
            if key_name is not None:
                details["field"] = key_name
            raise AppError(
                MEDIA_VIDEO_STREAM_FORBIDDEN,
                "系统仅支持静态图片上传，严禁提交实时视频流地址或清单",
                details,
            )
        return
    if isinstance(value, Mapping):
        for sub_key, sub_value in value.items():
            _inspect_field(sub_key, sub_value)
        return
    if isinstance(value, Iterable):
        for item in value:
            _inspect_value_for_streams(item, key_name=key_name)


def _inspect_field(key: object, value: object) -> None:
    _inspect_value_for_streams(value, key_name=_check_field_name(key))


def reject_stream_fields(
    fields: Mapping[str, object] | Iterable[object] | str | None = None,
    *,
    field_names: Iterable[str] | None = None,
    values: Iterable[object] | None = None,
    **extra_fields: object,
) -> None:
    """拦截表单键名（`stream_url`/`camera_*`）或字段值中的实时视频流地址（415）。"""
    if field_names is not None:
        for key in field_names:
            _check_field_name(key)

    if values is not None:
        for value in values:
            _inspect_value_for_streams(value)

    if isinstance(fields, (str, Mapping)):
        _inspect_value_for_streams(fields)
    elif fields is not None:
        for item in fields:
            if isinstance(item, tuple) and len(item) == 2:
                key, value = item
                _inspect_field(key, value)
            else:
                _inspect_value_for_streams(item)

    if extra_fields:
        _inspect_value_for_streams(extra_fields)
