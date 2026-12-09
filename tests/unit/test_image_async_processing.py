from __future__ import annotations

import asyncio
import hashlib
import io
import threading

from typing import NoReturn, TypedDict, cast

import pytest
from PIL import Image
from starlette.datastructures import UploadFile
from starlette.requests import Request
from starlette.types import Message

from tomori.api.idempotency import hash_multipart_payload
from tomori.api.v1._ticket_uploads import parse_ai_candidates
from tomori.services.exceptions import AppError
from tomori.services.media_io import images
from tomori.services.tickets.service import _validate_media_batch

pytestmark = pytest.mark.asyncio


async def test_image_work_runs_off_loop_and_limits_concurrency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop = asyncio.get_running_loop()
    release = threading.Event()
    lock = threading.Lock()
    two_started = asyncio.Event()
    third_started = asyncio.Event()
    active = 0
    peak = 0
    calls = 0
    loop_thread = threading.get_ident()
    worker_threads = []

    def blocked(raw: bytes, **kwargs: object) -> bytes:
        nonlocal active, peak, calls
        with lock:
            active += 1
            calls += 1
            peak = max(peak, active)
            worker_threads.append(threading.get_ident())
            if calls == 2:
                loop.call_soon_threadsafe(two_started.set)
            if calls == 3:
                loop.call_soon_threadsafe(third_started.set)
        try:
            assert release.wait(5), "worker was not released"
            return raw
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(images, "validate_and_normalize_image", blocked)
    tasks = [
        asyncio.create_task(images.async_validate_and_normalize_image(bytes([i])))
        for i in range(3)
    ]
    try:
        await asyncio.wait_for(two_started.wait(), timeout=3)
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(third_started.wait(), timeout=0.1)
        assert peak == 2
        assert all(thread_id != loop_thread for thread_id in worker_threads)
    finally:
        release.set()
        results = await asyncio.wait_for(asyncio.gather(*tasks), timeout=5)
    # The stubbed worker returns the raw bytes, not a ValidatedMediaFile.
    assert cast("list[bytes]", results) == [bytes([i]) for i in range(3)]
    assert third_started.is_set()
    assert peak == 2


async def test_image_worker_propagates_exception_and_arguments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    error = RuntimeError("decode failed")
    seen = []

    def fail(raw: bytes, **kwargs: object) -> NoReturn:
        seen.append((raw, kwargs))
        raise error

    monkeypatch.setattr(images, "validate_and_normalize_image", fail)
    with pytest.raises(RuntimeError) as caught:
        await images.async_validate_and_normalize_image(
            b"image",
            filename="a.png",
            content_type="image/png",
            file_index=3,
            max_bytes=100,
            max_pixels=20,
        )
    assert caught.value is error
    assert seen == [
        (
            b"image",
            {
                "filename": "a.png",
                "content_type": "image/png",
                "file_index": 3,
                "max_bytes": 100,
                "max_pixels": 20,
            },
        )
    ]


class _ImageKwargs(TypedDict, total=False):
    filename: str
    content_type: str


async def test_real_image_validation_and_normalization() -> None:
    output = io.BytesIO()
    Image.new("RGB", (3, 2), "green").save(output, format="PNG")
    raw = output.getvalue()
    kwargs: _ImageKwargs = {"filename": "image.png", "content_type": "image/png"}
    result = await images.async_validate_and_normalize_image(raw, **kwargs)
    assert result == images.validate_and_normalize_image(raw, **kwargs)
    assert (result.width, result.height, result.mime, result.ext) == (
        3,
        2,
        "image/png",
        "png",
    )
    with Image.open(io.BytesIO(result.content)) as decoded:
        assert decoded.size == (3, 2)
        assert decoded.format == "PNG"
    with pytest.raises(AppError):
        await images.async_validate_and_normalize_image(b"invalid", **kwargs)
    with pytest.raises(AppError):
        await images.async_validate_and_normalize_image(raw, max_pixels=5, **kwargs)


@pytest.mark.parametrize("duplicate", [False, True])
async def test_ai_parser_reuses_decoded_images_and_raw_digests(
    monkeypatch: pytest.MonkeyPatch, duplicate: bool
) -> None:
    files = []
    for color in ("red", "red" if duplicate else "blue"):
        output = io.BytesIO()
        Image.new("RGB", (3, 2), color).save(output, format="PNG")
        files.append(output.getvalue())

    body = b""
    for index, raw in enumerate(files):
        body += (
            b'--boundary\r\nContent-Disposition: form-data; name="files"; '
            + f'filename="{index}.png"\r\n'.encode()
            + b"Content-Type: image/png\r\n\r\n"
            + raw
            + b"\r\n"
        )
    body += b"--boundary--\r\n"
    sent = False

    async def receive() -> Message:
        nonlocal sent
        assert not sent
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/",
            "headers": [(b"content-type", b"multipart/form-data; boundary=boundary")],
        },
        receive,
    )
    original = images._decode_and_normalize_image
    decoded = []

    def count_decode(
        raw: bytes,
        detected_format: str,
        *,
        max_bytes: int,
        max_pixels: int,
        file_index: int,
    ) -> tuple[bytes, int, int]:
        decoded.append(raw)
        return original(
            raw,
            detected_format,
            max_bytes=max_bytes,
            max_pixels=max_pixels,
            file_index=file_index,
        )

    async def read_file(item: UploadFile, *, max_upload_bytes: int) -> bytes:
        return await item.read(max_upload_bytes + 1)

    monkeypatch.setattr(images, "_decode_and_normalize_image", count_decode)
    parsed = await parse_ai_candidates(
        request,
        max_upload_bytes=1024 * 1024,
        max_files=5,
        reject_oversized_body=lambda *args, **kwargs: None,
        reject_stream_fields=lambda *args, **kwargs: None,
        read_capped_file=read_file,
    )
    assert parsed.payload_hash == hash_multipart_payload(
        fields={
            "lighting_point_id": None,
            "facility_asset_id": None,
            "region_id": None,
            "scene_lighting_hint": "auto",
        },
        file_digests=[
            (f"{index}.png", hashlib.sha256(raw).hexdigest(), len(raw))
            for index, raw in enumerate(files)
        ],
    )
    assert [item[0] for item in parsed.raw_files] == files
    if duplicate:
        with pytest.raises(AppError) as caught:
            await _validate_media_batch(
                parsed.raw_files,
                min_count=1,
                max_upload_bytes=1024 * 1024,
                validated_files=parsed.validated_files,
            )
        details = caught.value.details
        assert details is not None
        assert details["reason"] == "DUPLICATE_EVIDENCE"
        assert details["file_index"] == 1
    else:
        result = await _validate_media_batch(
            parsed.raw_files,
            min_count=1,
            max_upload_bytes=1024 * 1024,
            validated_files=parsed.validated_files,
        )
        assert result == parsed.validated_files
    assert decoded == files


async def test_cancelled_task_keeps_worker_concurrency_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop = asyncio.get_running_loop()
    release = threading.Event()
    lock = threading.Lock()
    two_started = asyncio.Event()
    third_started = asyncio.Event()
    active = 0
    calls = 0
    peak = 0

    def blocked(raw: bytes, **kwargs: object) -> bytes:
        nonlocal active, calls, peak
        with lock:
            active += 1
            calls += 1
            peak = max(peak, active)
            if calls == 2:
                loop.call_soon_threadsafe(two_started.set)
            if calls == 3:
                loop.call_soon_threadsafe(third_started.set)
        try:
            assert release.wait(5)
            return raw
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(images, "validate_and_normalize_image", blocked)
    tasks = [
        asyncio.create_task(images.async_validate_and_normalize_image(b"x"))
        for _ in range(2)
    ]
    third = None
    try:
        await asyncio.wait_for(two_started.wait(), 3)
        tasks[0].cancel()
        with pytest.raises(asyncio.CancelledError):
            await tasks[0]
        third = asyncio.create_task(images.async_validate_and_normalize_image(b"x"))
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(third_started.wait(), 0.1)
        assert peak == 2
    finally:
        release.set()
        await asyncio.wait_for(
            asyncio.gather(*tasks, *([third] if third else []), return_exceptions=True),
            5,
        )
    assert third_started.is_set()
    assert peak == 2
