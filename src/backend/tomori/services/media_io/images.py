"""按上传校验优先级识别、解码并归一化静态图片。"""

from __future__ import annotations

import hashlib
import io
import struct
import threading
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Final

import anyio
from PIL import Image, ImageOps, UnidentifiedImageError

from tomori.services.exceptions import (
    IMAGE_PIXEL_LIMIT_EXCEEDED,
    IMAGE_SIZE_EXCEEDED,
    MEDIA_VIDEO_STREAM_FORBIDDEN,
    UNSUPPORTED_IMAGE_FORMAT,
    VALIDATION_ERROR,
    AppError,
)
from tomori.services.media_io.streams import reject_stream_filename
from tomori.settings import MAX_IMAGE_PIXELS

MAX_UPLOAD_BYTES: Final[int] = 15 * 1024 * 1024
MAX_IMAGE_EDGE: Final[int] = 12_000
_IMAGE_WORK_LIMITER = anyio.CapacityLimiter(2)
_IMAGE_DECODE_SLOTS = threading.BoundedSemaphore(2)

ALLOWED_IMAGE_EXTENSIONS: Final[frozenset[str]] = frozenset(
    {".jpg", ".jpeg", ".png", ".webp"}
)
ALLOWED_IMAGE_MIMES: Final[frozenset[str]] = frozenset(
    {"image/jpeg", "image/png", "image/webp"}
)

_ACCEPTED_CONTENT_TYPES: Final[frozenset[str]] = frozenset(
    {"image/jpeg", "image/jpg", "image/png", "image/webp", "application/octet-stream"}
)
_VIDEO_EXTENSIONS: Final[frozenset[str]] = frozenset(
    {
        ".mp4",
        ".m4v",
        ".mov",
        ".avi",
        ".mkv",
        ".webm",
        ".flv",
        ".wmv",
        ".mpeg",
        ".mpg",
        ".m2v",
        ".3gp",
        ".3g2",
        ".ogv",
        ".rm",
        ".rmvb",
        ".asf",
        ".m3u8",
        ".mpd",
        ".ts",
        ".m4s",
    }
)
_STREAM_MANIFEST_MIMES: Final[frozenset[str]] = frozenset(
    {
        "application/vnd.apple.mpegurl",
        "application/x-mpegurl",
        "audio/mpegurl",
        "application/dash+xml",
    }
)

_JPEG_MAGIC: Final[bytes] = b"\xff\xd8\xff"
_PNG_MAGIC: Final[bytes] = b"\x89PNG\r\n\x1a\n"
_NON_VIDEO_FTYP_BRANDS: Final[frozenset[bytes]] = frozenset(
    {b"heic", b"heix", b"heim", b"heis", b"mif1", b"msf1", b"avif", b"avis"}
)
_FORMAT_META: Final[dict[str, tuple[str, str]]] = {
    "JPEG": ("jpg", "image/jpeg"),
    "PNG": ("png", "image/png"),
    "WEBP": ("webp", "image/webp"),
}


@dataclass(frozen=True, slots=True)
class ValidatedMediaFile:
    """通过 4 层安全网关并完成 EXIF 归一化后的静态图片载荷。"""

    content: bytes
    ext: str
    mime: str
    width: int
    height: int
    sha256: str
    size_bytes: int


def _sniff_image_format(head: bytes) -> str | None:
    if head.startswith(_JPEG_MAGIC):
        return "JPEG"
    if head.startswith(_PNG_MAGIC):
        return "PNG"
    if len(head) >= 12 and head[0:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "WEBP"
    return None


def _looks_like_video_magic(head: bytes) -> bool:
    if len(head) >= 12 and head[0:4] == b"RIFF" and head[8:12] == b"AVI ":
        return True
    if len(head) >= 8 and head[4:8] == b"ftyp":
        brand = head[8:12] if len(head) >= 12 else b""
        if brand not in _NON_VIDEO_FTYP_BRANDS:
            return True
    if head.startswith(
        (
            b"\x1a\x45\xdf\xa3",
            b"\x00\x00\x01\xba",
            b"\x00\x00\x01\xb3",
            b"FLV\x01",
            b"OggS",
            b"\x30\x26\xb2\x75\x8e\x66\xcf\x11",
        )
    ):
        return True
    stripped_head = head.lstrip()
    if stripped_head.startswith(b"#EXTM3U"):
        return True
    return stripped_head.startswith(b"<") and b"<MPD" in stripped_head


def _extract_filename_suffix(filename: str) -> str:
    basename = filename.strip().rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
    return Path(basename).suffix.lower()


def _png_has_actl_before_idat(raw: bytes) -> bool:
    offset = 8
    total = len(raw)
    while offset + 8 <= total:
        length = struct.unpack(">I", raw[offset : offset + 4])[0]
        chunk_type = raw[offset + 4 : offset + 8]
        if chunk_type == b"acTL":
            return True
        if chunk_type in (b"IDAT", b"IEND"):
            return False
        next_offset = offset + 12 + length
        if next_offset <= offset or next_offset > total:
            return False
        offset = next_offset
    return False


def _webp_has_animation_flag(raw: bytes) -> bool:
    return (
        len(raw) >= 21
        and raw[0:4] == b"RIFF"
        and raw[8:12] == b"WEBP"
        and raw[12:16] == b"VP8X"
        and (raw[20] & 0x02) != 0
    )


def _extract_header_dimensions(raw: bytes, detected_format: str) -> tuple[int, int]:
    """在 Pillow 触发解压炸弹异常后，从容器头解析真实宽高用于诊断 details。"""
    if detected_format == "PNG":
        if len(raw) >= 24 and raw[12:16] == b"IHDR":
            w, h = struct.unpack(">II", raw[16:24])
            return int(w), int(h)
        return 0, 0

    if detected_format == "WEBP":
        if len(raw) < 30 or raw[:4] != b"RIFF" or raw[8:12] != b"WEBP":
            return 0, 0
        chunk = raw[12:16]
        if chunk == b"VP8 " and raw[23:26] == b"\x9d\x01\x2a":
            w, h = struct.unpack("<HH", raw[26:30])
            return w & 0x3FFF, h & 0x3FFF
        if chunk == b"VP8L" and raw[20] == 0x2F:
            b0, b1, b2, b3 = raw[21], raw[22], raw[23], raw[24]
            w = 1 + (((b1 & 0x3F) << 8) | b0)
            h = 1 + (((b3 & 0x0F) << 10) | (b2 << 2) | ((b1 & 0xC0) >> 6))
            return w, h
        if chunk == b"VP8X":
            w = 1 + int.from_bytes(raw[24:27], "little")
            h = 1 + int.from_bytes(raw[27:30], "little")
            return w, h
        return 0, 0

    if detected_format == "JPEG":
        pos = 2
        total = len(raw)
        while pos < total:
            while pos < total and raw[pos] != 0xFF:
                pos += 1
            while pos < total and raw[pos] == 0xFF:
                pos += 1
            if pos >= total:
                break
            marker = raw[pos]
            pos += 1
            if marker in (0x00, 0x01, 0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
                continue
            if pos + 2 > total:
                break
            seg_len = struct.unpack(">H", raw[pos : pos + 2])[0]
            if seg_len < 2 or pos + seg_len > total:
                break
            if (0xC0 <= marker <= 0xCF) and marker not in (0xC4, 0xC8, 0xCC):
                if pos + 7 <= total:
                    h, w = struct.unpack(">HH", raw[pos + 3 : pos + 7])
                    return int(w), int(h)
                break
            pos += seg_len
    return 0, 0


def _check_dimensions(
    width: int,
    height: int,
    *,
    max_pixels: int,
    file_index: int,
) -> None:
    if width <= 0 or height <= 0:
        raise AppError(
            UNSUPPORTED_IMAGE_FORMAT,
            f"图片尺寸非法：{width}x{height}",
            {"file_index": file_index, "width": width, "height": height},
        )
    pixels = width * height
    if pixels > max_pixels or width > MAX_IMAGE_EDGE or height > MAX_IMAGE_EDGE:
        raise AppError(
            IMAGE_PIXEL_LIMIT_EXCEEDED,
            f"图片尺寸 {width}x{height}（{pixels} 像素）超过安全上限",
            {
                "file_index": file_index,
                "width": width,
                "height": height,
                "pixels": pixels,
                "max_pixels": max_pixels,
            },
        )


def _encode_clean_image(
    image: Image.Image,
    *,
    detected_format: str,
    max_bytes: int,
    file_index: int,
) -> bytes:
    out_img = image
    encoded = b""

    if detected_format == "JPEG":
        if out_img.mode == "P":
            out_img = out_img.convert("RGBA").convert("RGB")
        elif out_img.mode not in ("RGB", "L"):
            out_img = out_img.convert("RGB")
        for quality in (92, 85):
            buf = io.BytesIO()
            out_img.save(buf, format="JPEG", quality=quality, optimize=True)
            encoded = buf.getvalue()
            if len(encoded) <= max_bytes:
                return encoded
    elif detected_format == "PNG":
        if out_img.mode == "P" and "transparency" in out_img.info:
            out_img = out_img.convert("RGBA")
        elif out_img.mode not in ("1", "L", "LA", "P", "RGB", "RGBA"):
            out_img = out_img.convert("RGBA" if "A" in out_img.getbands() else "RGB")
        buf = io.BytesIO()
        out_img.save(buf, format="PNG", optimize=True)
        encoded = buf.getvalue()
        if len(encoded) <= max_bytes:
            return encoded
    elif detected_format == "WEBP":
        if out_img.mode == "P":
            out_img = out_img.convert(
                "RGBA" if "transparency" in out_img.info else "RGB"
            )
        elif out_img.mode not in ("RGB", "RGBA"):
            out_img = out_img.convert("RGBA" if "A" in out_img.getbands() else "RGB")
        for quality in (90, 82):
            buf = io.BytesIO()
            out_img.save(buf, format="WEBP", quality=quality)
            encoded = buf.getvalue()
            if len(encoded) <= max_bytes:
                return encoded
    else:
        raise AppError(
            UNSUPPORTED_IMAGE_FORMAT,
            f"不支持的图片格式: {detected_format}",
            {"file_index": file_index},
        )

    raise AppError(
        IMAGE_SIZE_EXCEEDED,
        f"第 {file_index + 1} 个文件规范化后大小 {len(encoded)} 字节"
        f"超过上限 {max_bytes} 字节",
        {"file_index": file_index, "size_bytes": len(encoded), "max_bytes": max_bytes},
    )


def _inspect_upload(
    raw: bytes,
    filename: str | None,
    content_type: str | None,
    *,
    file_index: int,
) -> tuple[str | None, str | None]:
    """先拦截视频标志，再返回图片白名单所需的扩展名和 MIME。"""
    clean_filename = filename.strip() if filename is not None else ""
    if clean_filename:
        reject_stream_filename(clean_filename, file_index=file_index)

    if _looks_like_video_magic(raw[:512]):
        raise AppError(
            MEDIA_VIDEO_STREAM_FORBIDDEN,
            "检测到视频容器魔数，仅支持单帧静态巡查图片",
            {"file_index": file_index, "detected_kind": "VIDEO_MAGIC"},
        )

    normalized_mime: str | None = None
    if content_type is not None and content_type.strip():
        normalized_mime = content_type.split(";", 1)[0].strip().lower()
        if (
            normalized_mime.startswith("video/")
            or normalized_mime in _STREAM_MANIFEST_MIMES
        ):
            raise AppError(
                MEDIA_VIDEO_STREAM_FORBIDDEN,
                f"禁止上传视频类型载荷（{normalized_mime}），仅支持静态图片",
                {
                    "file_index": file_index,
                    "detected_kind": "VIDEO_MIME",
                    "content_type": normalized_mime,
                },
            )

    suffix: str | None = None
    if clean_filename:
        suffix = _extract_filename_suffix(clean_filename)
        if suffix in _VIDEO_EXTENSIONS:
            raise AppError(
                MEDIA_VIDEO_STREAM_FORBIDDEN,
                f"禁止上传视频文件扩展名 {suffix}，仅支持静态图片",
                {
                    "file_index": file_index,
                    "detected_kind": "VIDEO_EXTENSION",
                    "extension": suffix,
                },
            )

    return suffix, normalized_mime


def _detect_static_format(
    raw: bytes,
    filename: str | None,
    content_type: str | None,
    *,
    file_index: int,
) -> str:
    """按上传扩展名、MIME、魔数和容器头检查静态图片格式。"""
    suffix, normalized_mime = _inspect_upload(
        raw, filename, content_type, file_index=file_index
    )
    if suffix is not None and suffix not in ALLOWED_IMAGE_EXTENSIONS:
        raise AppError(
            UNSUPPORTED_IMAGE_FORMAT,
            f"不支持的图片扩展名 {suffix or '(无)'}，仅支持 JPEG / PNG / WebP",
            {
                "file_index": file_index,
                "detected_suffix": suffix,
                "expected": sorted(ALLOWED_IMAGE_EXTENSIONS),
            },
        )

    if normalized_mime is not None and normalized_mime not in _ACCEPTED_CONTENT_TYPES:
        raise AppError(
            UNSUPPORTED_IMAGE_FORMAT,
            f"不支持的媒体类型 {normalized_mime}，仅支持 JPEG / PNG / WebP",
            {
                "file_index": file_index,
                "detected_mime": normalized_mime,
                "expected": sorted(ALLOWED_IMAGE_MIMES),
            },
        )

    detected_format = _sniff_image_format(raw[:16])
    if detected_format is None:
        raise AppError(
            UNSUPPORTED_IMAGE_FORMAT,
            "文件魔数不符合 JPEG / PNG / WebP 静态图片签名",
            {
                "file_index": file_index,
                "detected_mime": normalized_mime,
                "expected": sorted(ALLOWED_IMAGE_EXTENSIONS),
            },
        )

    # 动图拒绝优先于像素上限错误。
    if detected_format == "PNG" and _png_has_actl_before_idat(raw):
        raise AppError(
            UNSUPPORTED_IMAGE_FORMAT,
            "检测到 APNG 多帧动图，仅支持单帧静态图片",
            {"file_index": file_index, "detected_kind": "ANIMATED_IMAGE"},
        )
    if detected_format == "WEBP" and _webp_has_animation_flag(raw):
        raise AppError(
            UNSUPPORTED_IMAGE_FORMAT,
            "检测到动态 WebP 多帧图片，仅支持单帧静态图片",
            {"file_index": file_index, "detected_kind": "ANIMATED_IMAGE"},
        )

    return detected_format


def _decode_and_normalize_image(
    raw: bytes,
    detected_format: str,
    *,
    max_bytes: int,
    max_pixels: int,
    file_index: int,
) -> tuple[bytes, int, int]:
    try:
        with Image.open(io.BytesIO(raw)) as img:
            if img.format not in _FORMAT_META:
                raise AppError(
                    UNSUPPORTED_IMAGE_FORMAT,
                    f"图片容器格式 {img.format} 不在静态图片白名单内",
                    {"file_index": file_index, "detected_format": img.format},
                )
            n_frames = int(getattr(img, "n_frames", 1))
            if getattr(img, "is_animated", False) or n_frames > 1:
                raise AppError(
                    UNSUPPORTED_IMAGE_FORMAT,
                    f"检测到 {n_frames} 帧动图，仅支持单帧静态图片",
                    {
                        "file_index": file_index,
                        "detected_kind": "ANIMATED_IMAGE",
                        "n_frames": n_frames,
                    },
                )

            raw_w, raw_h = img.size
            _check_dimensions(
                raw_w, raw_h, max_pixels=max_pixels, file_index=file_index
            )

            img.load()
            transposed = ImageOps.exif_transpose(img)
            work_img = transposed if transposed is not None else img
            try:
                norm_w, norm_h = work_img.size
                _check_dimensions(
                    norm_w, norm_h, max_pixels=max_pixels, file_index=file_index
                )
                clean_bytes = _encode_clean_image(
                    work_img,
                    detected_format=detected_format,
                    max_bytes=max_bytes,
                    file_index=file_index,
                )
            finally:
                if work_img is not img:
                    work_img.close()
    except AppError:
        raise
    except (Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        probe_w, probe_h = _extract_header_dimensions(raw, detected_format)
        raise AppError(
            IMAGE_PIXEL_LIMIT_EXCEEDED,
            "图片像素总量超过安全上限，疑似解压炸弹",
            {
                "file_index": file_index,
                "width": probe_w,
                "height": probe_h,
                "pixels": probe_w * probe_h,
                "max_pixels": max_pixels,
            },
        ) from exc
    except (UnidentifiedImageError, OSError, ValueError, EOFError, SyntaxError) as exc:
        raise AppError(
            UNSUPPORTED_IMAGE_FORMAT,
            f"图片解码失败，文件可能已损坏：{exc}",
            {"file_index": file_index, "reason": "DECODE_FAILED"},
        ) from exc
    return clean_bytes, norm_w, norm_h


def validate_and_normalize_image(
    raw: bytes,
    *,
    filename: str | None = None,
    content_type: str | None = None,
    file_index: int = 0,
    max_bytes: int = MAX_UPLOAD_BYTES,
    max_pixels: int = MAX_IMAGE_PIXELS,
) -> ValidatedMediaFile:
    """按体积、媒体格式和像素限制校验，并重新编码静态图片。"""
    if max_bytes <= 0:
        raise ValueError("max_bytes 必须为正整数")
    if max_pixels <= 0:
        raise ValueError("max_pixels 必须为正整数")

    # 体积错误优先于视频和格式错误。
    raw_size = len(raw)
    if raw_size == 0:
        raise AppError(
            VALIDATION_ERROR,
            "上传图片为空文件（0 字节），无法处理",
            {"file_index": file_index, "size_bytes": 0, "reason": "EMPTY_BUFFER"},
        )
    if raw_size > max_bytes:
        raise AppError(
            IMAGE_SIZE_EXCEEDED,
            f"第 {file_index + 1} 个文件大小 {raw_size} 字节超过上限 {max_bytes} 字节",
            {"file_index": file_index, "size_bytes": raw_size, "max_bytes": max_bytes},
        )

    detected_format = _detect_static_format(
        raw, filename, content_type, file_index=file_index
    )
    clean_bytes, width, height = _decode_and_normalize_image(
        raw,
        detected_format,
        max_bytes=max_bytes,
        max_pixels=max_pixels,
        file_index=file_index,
    )
    ext, mime = _FORMAT_META[detected_format]
    return ValidatedMediaFile(
        content=clean_bytes,
        ext=ext,
        mime=mime,
        width=width,
        height=height,
        sha256=hashlib.sha256(clean_bytes).hexdigest(),
        size_bytes=len(clean_bytes),
    )


def _limited_validate_image(
    raw: bytes,
    *,
    filename: str | None,
    content_type: str | None,
    file_index: int,
    max_bytes: int,
    max_pixels: int,
) -> ValidatedMediaFile:
    with _IMAGE_DECODE_SLOTS:
        return validate_and_normalize_image(
            raw,
            filename=filename,
            content_type=content_type,
            file_index=file_index,
            max_bytes=max_bytes,
            max_pixels=max_pixels,
        )


async def async_validate_and_normalize_image(
    raw: bytes,
    *,
    filename: str | None = None,
    content_type: str | None = None,
    file_index: int = 0,
    max_bytes: int = MAX_UPLOAD_BYTES,
    max_pixels: int = MAX_IMAGE_PIXELS,
) -> ValidatedMediaFile:
    """在线程中执行图片校验，并限制并发解码的内存开销。"""
    return await anyio.to_thread.run_sync(
        partial(
            _limited_validate_image,
            raw,
            filename=filename,
            content_type=content_type,
            file_index=file_index,
            max_bytes=max_bytes,
            max_pixels=max_pixels,
        ),
        limiter=_IMAGE_WORK_LIMITER,
    )
