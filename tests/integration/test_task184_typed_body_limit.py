"""Real multipart uploads at and above the request-body limit."""

from __future__ import annotations

import asyncio
import hashlib
import io
import struct
import zlib
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from httpx import AsyncClient
from PIL import Image
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from integration.conftest import auth_headers_for, make_static_image, new_idem_key
from tomori.models.fault_evidence import FaultEvidence
from tomori.settings import MAX_FILES_PER_REQUEST, get_settings

_BOUNDARY = b"task184-boundary"
_BLOCK = b"x" * 65536


def _padded_png(color: int, size: int) -> tuple[bytes, int, bytes]:
    image = make_static_image("PNG", bg_color=(color, 40, 80))
    padding_size = size - len(image) - 12
    assert padding_size > 0
    crc = zlib.crc32(b"npAD")
    remaining = padding_size
    while remaining:
        block = _BLOCK[: min(remaining, len(_BLOCK))]
        crc = zlib.crc32(block, crc)
        remaining -= len(block)
    prefix = image[:-12] + struct.pack(">I", padding_size) + b"npAD"
    suffix = struct.pack(">I", crc) + image[-12:]
    assert len(prefix) + padding_size + len(suffix) == size
    return prefix, padding_size, suffix


def _multipart(
    size: int, file_size: int
) -> tuple[list[bytes | tuple[bytes, int, bytes]], int]:
    parts: list[bytes | tuple[bytes, int, bytes]] = [
        b"--"
        + _BOUNDARY
        + b'\r\nContent-Disposition: form-data; name="evidence_type"\r\n'
        b"\r\nINSPECTION_PHOTO\r\n",
        b"--"
        + _BOUNDARY
        + b'\r\nContent-Disposition: form-data; name="padding"\r\n\r\n',
        b"x" * (1024 * 1024 - 2048),
        b"\r\n",
        b"--"
        + _BOUNDARY
        + b'\r\nContent-Disposition: form-data; name="padding_extra"\r\n\r\n',
        b"x" * 2048,
        b"\r\n",
    ]
    headers = [
        b"--"
        + _BOUNDARY
        + b'\r\nContent-Disposition: form-data; name="files"; filename="'
        + f"{index}.png".encode()
        + b'"\r\nContent-Type: image/png\r\n\r\n'
        for index in range(MAX_FILES_PER_REQUEST)
    ]
    closing = b"--" + _BOUNDARY + b"--\r\n"
    framing_size = (
        sum(map(len, parts)) + sum(map(len, headers)) + 2 * len(headers) + len(closing)
    )
    file_sizes = [file_size - 1] * (MAX_FILES_PER_REQUEST - 1)
    file_sizes.append(size - framing_size - sum(file_sizes))
    assert all(0 < length < file_size for length in file_sizes)
    for index, (header, length) in enumerate(zip(headers, file_sizes, strict=True)):
        parts.extend([header, _padded_png(index + 1, length), b"\r\n"])
    parts.append(closing)
    actual = sum(
        len(p) if isinstance(p, bytes) else len(p[0]) + p[1] + len(p[2]) for p in parts
    )
    return parts, actual


async def _stream(
    parts: list[bytes | tuple[bytes, int, bytes]],
) -> AsyncIterator[bytes]:
    for part in parts:
        if isinstance(part, bytes):
            for offset in range(0, len(part), len(_BLOCK)):
                yield part[offset : offset + len(_BLOCK)]
            continue
        prefix, remaining, suffix = part
        yield prefix
        while remaining:
            chunk = _BLOCK[: min(remaining, len(_BLOCK))]
            yield chunk
            remaining -= len(chunk)
        yield suffix


def _files(directory: Path) -> set[Path]:
    return {path for path in directory.rglob("*") if path.is_file()}


def _stored_bytes(directory: Path, storage_path: str) -> bytes:
    root = directory.resolve()
    path = (root / storage_path).resolve()
    assert path.is_relative_to(root)
    return path.read_bytes()


@pytest.mark.parametrize("over", [False, True])
async def test_multipart_body_limit_with_real_evidence(
    api_client: AsyncClient,
    async_engine: AsyncEngine,
    isolated_upload_dir: Path,
    over: bool,
) -> None:
    headers = await auth_headers_for(api_client, "admin")
    points = (await api_client.get("/api/v1/lighting-points", headers=headers)).json()[
        "items"
    ]
    created = await api_client.post(
        "/api/v1/tickets",
        json={
            "lighting_point_id": points[0]["id"],
            "fault_type": "LAMP_OUT",
            "title": "limit",
        },
        headers={**headers, "Idempotency-Key": new_idem_key("task184")},
    )
    assert created.status_code == 201, created.text
    ticket_id = created.json()["id"]
    settings = get_settings()
    limit = settings.max_upload_size_bytes * MAX_FILES_PER_REQUEST + 1024 * 1024
    parts, actual_size = _multipart(limit + int(over), settings.max_upload_size_bytes)
    assert actual_size == limit + int(over)
    before = await asyncio.to_thread(_files, isolated_upload_dir)
    response = await api_client.post(
        f"/api/v1/tickets/{ticket_id}/evidences",
        content=_stream(parts),
        headers={
            **headers,
            "Content-Type": f"multipart/form-data; boundary={_BOUNDARY.decode()}",
        },
    )
    async with AsyncSession(async_engine) as session:
        rows = list(
            (
                await session.scalars(
                    select(FaultEvidence).where(FaultEvidence.ticket_id == ticket_id)
                )
            ).all()
        )
    if over:
        assert response.status_code == 413, response.text
        assert not rows
        assert await asyncio.to_thread(_files, isolated_upload_dir) == before
        return
    assert response.status_code == 201, response.text
    assert len(rows) == MAX_FILES_PER_REQUEST
    assert {row.id for row in rows} == {item["id"] for item in response.json()}
    for row in rows:
        assert row.evidence_type == "INSPECTION_PHOTO"
        assert row.media_mime == "image/png"
        data = await asyncio.to_thread(
            _stored_bytes, isolated_upload_dir, row.storage_path
        )
        assert len(data) == row.file_size_bytes
        assert hashlib.sha256(data).hexdigest() == row.sha256
        with Image.open(io.BytesIO(data)) as image:
            image.load()
            assert image.format == "PNG"
            assert image.size == (row.image_width, row.image_height) == (160, 160)
