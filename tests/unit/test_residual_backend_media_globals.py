"""Media and vision must enforce local limits without changing Pillow globals."""

import io
import warnings
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from typing import Any

import pytest
from PIL import Image, PngImagePlugin

from tomori.services.exceptions import IMAGE_PIXEL_LIMIT_EXCEEDED, AppError
from tomori.services.media_io import images
from tomori.vision import config, image_io
from tomori.vision.errors import VisionError


def png() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (4, 4), "red").save(buffer, format="PNG")
    return buffer.getvalue()


def test_concurrent_media_and_vision_keep_pillow_globals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw = png()
    original_open = Image.open
    pixels = Image.MAX_IMAGE_PIXELS
    filters = warnings.filters[:]
    observations: list[tuple[int | None, object]] = []

    def observe(*args: Any, **kwargs: Any) -> Any:
        observations.append((Image.MAX_IMAGE_PIXELS, warnings.filters[:]))
        return original_open(*args, **kwargs)

    monkeypatch.setattr(Image, "open", observe)
    monkeypatch.setattr(config, "MAX_IMAGE_PIXELS", 15)
    barrier = Barrier(4)

    def run(kind: str, limit: int) -> None:
        barrier.wait(timeout=5)
        if kind == "media":
            if limit == 15:
                with pytest.raises(AppError) as error:
                    images.validate_and_normalize_image(raw, max_pixels=limit)
                assert error.value.code == IMAGE_PIXEL_LIMIT_EXCEEDED
            else:
                assert (
                    images.validate_and_normalize_image(raw, max_pixels=limit).width
                    == 4
                )
        elif limit == 15:
            with pytest.raises(VisionError) as vision_error:
                image_io.decode_bytes_to_bgr(raw)
            assert vision_error.value.code == IMAGE_PIXEL_LIMIT_EXCEEDED
        else:
            assert image_io.decode_bytes_to_bgr(raw).shape == (4, 4, 3)

    # The vision limit is shared configuration, so its valid input uses a smaller image.
    small_buffer = io.BytesIO()
    Image.new("RGB", (2, 2), "red").save(small_buffer, format="PNG")
    small = small_buffer.getvalue()

    def valid_vision() -> None:
        barrier.wait(timeout=5)
        assert image_io.decode_bytes_to_bgr(small).shape == (2, 2, 3)

    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [
            pool.submit(run, "media", 15),
            pool.submit(run, "media", 16),
            pool.submit(run, "vision", 15),
            pool.submit(valid_vision),
        ]
        for future in futures:
            future.result(timeout=10)

    assert len(observations) >= 4
    assert all(
        value == pixels and current_filters == filters
        for value, current_filters in observations
    )
    assert pixels == Image.MAX_IMAGE_PIXELS
    assert warnings.filters == filters


def test_pixel_limits_checked_before_load(monkeypatch: pytest.MonkeyPatch) -> None:
    raw = png()
    calls: list[str] = []
    original_load = PngImagePlugin.PngImageFile.load

    def load(self: PngImagePlugin.PngImageFile) -> Any:
        calls.append("load")
        return original_load(self)

    monkeypatch.setattr(PngImagePlugin.PngImageFile, "load", load)
    monkeypatch.setattr(config, "MAX_IMAGE_PIXELS", 15)
    with pytest.raises(AppError) as media_error:
        images.validate_and_normalize_image(raw, max_pixels=15)
    assert media_error.value.code == IMAGE_PIXEL_LIMIT_EXCEEDED
    with pytest.raises(VisionError) as vision_error:
        image_io.decode_bytes_to_bgr(raw)
    assert vision_error.value.code == IMAGE_PIXEL_LIMIT_EXCEEDED
    assert calls == []


def test_external_bomb_warning_as_error_is_mapped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw = png()
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 10)
    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        filters = warnings.filters[:]
        with pytest.raises(AppError) as media_error:
            images.validate_and_normalize_image(raw, max_pixels=15)
        assert media_error.value.code == IMAGE_PIXEL_LIMIT_EXCEEDED
        with pytest.raises(VisionError) as vision_error:
            image_io.decode_bytes_to_bgr(raw)
        assert vision_error.value.code == IMAGE_PIXEL_LIMIT_EXCEEDED
        assert warnings.filters == filters
        assert Image.MAX_IMAGE_PIXELS == 10


def test_default_bomb_warning_still_rejects_before_load(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw = png()
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 10)
    monkeypatch.setattr(config, "MAX_IMAGE_PIXELS", 15)
    calls: list[str] = []

    def load(self: PngImagePlugin.PngImageFile) -> None:
        calls.append("load")

    monkeypatch.setattr(PngImagePlugin.PngImageFile, "load", load)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("default", Image.DecompressionBombWarning)
        with pytest.raises(AppError) as media_error:
            images.validate_and_normalize_image(raw, max_pixels=15)
        assert media_error.value.code == IMAGE_PIXEL_LIMIT_EXCEEDED
        with pytest.raises(VisionError) as vision_error:
            image_io.decode_bytes_to_bgr(raw)
        assert vision_error.value.code == IMAGE_PIXEL_LIMIT_EXCEEDED
    assert any(issubclass(w.category, Image.DecompressionBombWarning) for w in caught)
    assert calls == []
