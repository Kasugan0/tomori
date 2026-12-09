import io
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import Any, NoReturn, cast

import numpy as np
import pytest
from PIL import Image
from pydantic import ValidationError

from tomori.vision import baseline, config, image_io, mapping, metrics, whitelist
from tomori.vision.client import (
    VisionClient,
    validate_onnx_session,
)
from tomori.vision.contract import FaultCandidateResult, ImageQualityOut
from tomori.vision.errors import (
    HTTP_STATUS_BY_CODE,
    MANUAL_FALLBACK,
    VisionError,
    make_degraded_error,
)
from tomori.vision.onnx_contract import _validate_metrics_names


def settings_data(tmp_path: Path) -> dict[str, Any]:
    return {
        "upload_dir": tmp_path,
        "max_upload_bytes": 100,
        "yolo_weights_path": tmp_path / "unused.pt",
        "yolo_inference_enabled": True,
        "yolo_inference_mode": "auto",
        "yolo_img_size": 1280,
        "yolo_conf_threshold": 0.25,
        "yolo_device": "cpu",
    }


@pytest.mark.parametrize(
    "changes",
    [
        {"max_upload_bytes": 0},
        {"max_upload_bytes": -1},
        {"max_upload_bytes": 1.5},
        {"max_upload_bytes": True},
        *(
            {name: value}
            for name in ("yolo_conf_threshold", "yolo_iou_threshold")
            for value in (-0.1, 1.1, float("nan"), float("inf"))
        ),
        *(
            {"vision_timeout_seconds": value}
            for value in (0, -1, float("nan"), float("inf"))
        ),
    ],
)
def test_settings_reject_invalid_runtime_limits(
    tmp_path: Path, changes: dict[str, Any]
) -> None:
    with pytest.raises(ValueError):
        config.Settings(**(settings_data(tmp_path) | changes))


def test_settings_accept_valid_boundaries(tmp_path: Path) -> None:
    for value in (0.0, 1.0):
        settings = config.Settings(
            **(
                settings_data(tmp_path)
                | {
                    "max_upload_bytes": 1,
                    "yolo_conf_threshold": value,
                    "yolo_iou_threshold": value,
                    "vision_timeout_seconds": 0.001,
                }
            )
        )
        assert settings.yolo_conf_threshold == value
        assert settings.output_dir == tmp_path / "vision"


@pytest.mark.parametrize(
    "box", [(8, 8, 2, 2), (2, 2, 2, 3), (-5, 1, -1, 3), (10, 1, 12, 3)]
)
def test_public_mapping_rejects_invalid_or_outside_boxes(
    box: tuple[int, int, int, int],
) -> None:
    detection = baseline.RawDetection(
        box, "streetlight_off", 0.5, metrics.RoiMetrics(1, 1, 1, 0, 0, 0, 0)
    )
    with pytest.raises(VisionError) as error:
        mapping.map_detection(
            detection,
            metrics.ImageQuality("pass", 1, 1, 0, 0, "night"),
            image_width=10,
            image_height=10,
            inference_mode="yolo26_pt",
            candidate_id="c",
        )
    assert error.value.code == "INTERNAL_ERROR"


def test_mapping_preserves_valid_clipped_box() -> None:
    assert mapping._clip_and_normalize_box((-1, -2, 12, 15), 10, 10) == (
        (0, 0, 10, 10),
        (0.0, 0.0, 1.0, 1.0),
    )


def test_error_status_registry_and_fallback_are_enforced() -> None:
    for code, status in HTTP_STATUS_BY_CODE.items():
        assert VisionError(code, "message").http_status == status
        assert VisionError(code, "message", http_status=status).http_status == status
        with pytest.raises(ValueError):
            VisionError(code, "message", http_status=200)
    with pytest.raises(KeyError):
        VisionError("UNKNOWN", "message", http_status=200)
    for code in ("VISION_DISABLED", "VISION_TIMEOUT", "VISION_INFERENCE_FAILED"):
        for supplied in (None, {}, {"action": "wrong", "resubmit_required": False}):
            error = make_degraded_error(
                code,
                "message",
                analysis_stage="INFERENCE",
                details={"fallback": supplied},
            )
            assert error.http_status == 503
            assert error.details["fallback"] == MANUAL_FALLBACK
            assert error.details["fallback"] is not MANUAL_FALLBACK
            assert error.details["analysis_stage"] == "INFERENCE"
            assert error.message_key


def png_bytes(color: tuple[int, int, int] = (255, 255, 255)) -> bytes:
    stream = io.BytesIO()
    Image.new("RGB", (8, 8), color).save(stream, format="PNG")
    return stream.getvalue()


def test_class_metadata_schema() -> None:
    _validate_metrics_names(list(config.RAW_CLASSES[:2]))
    _validate_metrics_names({"1": config.RAW_CLASSES[1], "0": config.RAW_CLASSES[0]})
    for invalid in (
        123,
        None,
        {},
        {"7": config.RAW_CLASSES[0]},
        {0.5: config.RAW_CLASSES[0]},
        {False: config.RAW_CLASSES[0]},
        {True: config.RAW_CLASSES[0]},
        {"+0": config.RAW_CLASSES[0]},
        {"00": config.RAW_CLASSES[0]},
        {"0": config.RAW_CLASSES[0], "00": config.RAW_CLASSES[1]},
    ):
        with pytest.raises(VisionError):
            _validate_metrics_names(invalid)


@pytest.mark.parametrize("metadata", [{"names": None}, {"imgsz": None}])
def test_explicit_metadata_null_rejected_at_session_entry(
    tmp_path: Path, metadata: dict[str, None]
) -> None:
    session = SimpleNamespace(
        get_inputs=lambda: [SimpleNamespace(name="in", shape=[1, 3, 1280, 1280])],
        get_outputs=lambda: [SimpleNamespace(name="out", shape=[1, 300, 6])],
    )
    path = tmp_path / "metrics.json"
    path.write_text(json.dumps(metadata))
    with pytest.raises(VisionError) as error:
        validate_onnx_session(session, metrics_path=path)
    assert error.value.code == "VISION_DISABLED"
    assert error.value.details["error_kind"] == "INVALID_ARGUMENT"
    path.write_text("{}")
    assert validate_onnx_session(session, metrics_path=path) == ("in", "out")


def test_pillow_limit_unchanged_on_success_failure_and_threads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", None)
    raw = png_bytes()

    def work(_: int) -> int | None:
        whitelist.validate_bytes(raw, "a.png")
        image_io.decode_bytes_to_bgr(raw)
        with pytest.raises(VisionError):
            whitelist.validate_bytes(b"invalid", "a.png")
        return Image.MAX_IMAGE_PIXELS

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert list(pool.map(work, range(20))) == [None] * 20
    assert Image.MAX_IMAGE_PIXELS is None


def test_pixel_and_byte_limits_keep_global_threshold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = png_bytes()
    path = tmp_path / "image.png"
    path.write_bytes(raw)
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", None)
    monkeypatch.setattr(config, "MAX_IMAGE_PIXELS", 63)
    for operation in (
        lambda: whitelist.validate_bytes(raw),
        lambda: image_io.decode_bytes_to_bgr(raw),
    ):
        with pytest.raises(VisionError) as error:
            operation()
        assert error.value.code == "IMAGE_PIXEL_LIMIT_EXCEEDED"
        assert Image.MAX_IMAGE_PIXELS is None
    with pytest.raises(VisionError) as error:
        whitelist.read_validated_file(path, max_bytes=4)
    assert error.value.code == "IMAGE_SIZE_EXCEEDED"


def test_file_decode_uses_validated_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "image.png"
    original = png_bytes((255, 0, 0))
    path.write_bytes(original)
    client = object.__new__(VisionClient)
    client.settings = cast(config.Settings, SimpleNamespace(max_upload_bytes=10000))
    monkeypatch.setattr(client, "_resolve_backend", lambda **kwargs: None)
    monkeypatch.setattr(client, "_run_pipeline_on_bgr", lambda bgr, **kwargs: bgr)
    validate = whitelist.read_validated_file

    def replace_after_validation(
        *args: Any, **kwargs: Any
    ) -> tuple[bytes, whitelist.ValidatedImage]:
        result = validate(*args, **kwargs)
        path.write_bytes(png_bytes((0, 0, 255)))
        return result

    monkeypatch.setattr(whitelist, "read_validated_file", replace_after_validation)
    result = cast(Any, client.analyze_file(path, save_annotated=False))
    assert result[0, 0].tolist() == [0, 0, 255]


@pytest.mark.parametrize("stage", ["whitelist", "decode"])
@pytest.mark.parametrize("failure", ["unexpected", "import", "passthrough", "internal"])
def test_file_snapshot_stages_preserve_error_mapping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str, failure: str
) -> None:
    path = tmp_path / "image.png"
    path.write_bytes(png_bytes())
    client = object.__new__(VisionClient)
    client.settings = cast(config.Settings, SimpleNamespace(max_upload_bytes=10000))
    monkeypatch.setattr(client, "_resolve_backend", lambda **kwargs: None)

    def fail(*args: Any, **kwargs: Any) -> NoReturn:
        if failure == "passthrough":
            raise VisionError("UNSUPPORTED_IMAGE_FORMAT", "rejected")
        if failure == "internal":
            raise VisionError("INTERNAL_ERROR", "internal")
        if failure == "import":
            raise ImportError("missing")
        raise RuntimeError("unexpected")

    if stage == "whitelist":
        monkeypatch.setattr(whitelist, "read_validated_file", fail)
    else:
        monkeypatch.setattr(image_io, "decode_bytes_to_bgr", fail)
    with pytest.raises(VisionError) as error:
        client.analyze_file(path, save_annotated=False)
    if failure == "passthrough":
        assert error.value.http_status == 415
    elif stage == "decode" and failure == "import":
        assert error.value.code == "VISION_DISABLED"
        assert error.value.details["analysis_stage"] == "CONFIG_CHECK"
    else:
        assert error.value.code == "VISION_INFERENCE_FAILED"
        assert error.value.details["analysis_stage"] == "DECODE"


@pytest.mark.parametrize(
    "message,code",
    [
        ("MAX_IMAGE_PIXELS", "IMAGE_PIXEL_LIMIT_EXCEEDED"),
        ("bad input", "UNSUPPORTED_IMAGE_FORMAT"),
    ],
)
def test_pillow_precheck_still_reaches_opencv_errors(
    monkeypatch: pytest.MonkeyPatch, message: str, code: str
) -> None:
    import cv2

    def fail(*args: Any, **kwargs: Any) -> NoReturn:
        raise cv2.error(message)

    monkeypatch.setattr(cv2, "imdecode", fail)
    with pytest.raises(VisionError) as error:
        image_io.decode_bytes_to_bgr(png_bytes())
    assert error.value.code == code


def test_saturated_highlights() -> None:
    hsv = np.full((10, 10, 3), 255, dtype=np.uint8)
    for scene in ("day", "night", "twilight"):
        assert (
            baseline._highlight_mask(
                hsv, cast(metrics.ImageQuality, SimpleNamespace(scene_lighting=scene))
            ).min()
            == 255
        )


def test_result_contract_rejects_invalid_values_and_serializes() -> None:
    quality = ImageQualityOut(
        quality_grade="pass",
        laplacian_var=1,
        brightness_mean_v=1,
        overexposed_ratio=0,
        underexposed_ratio=0,
        scene_lighting="day",
    )
    data: dict[str, Any] = {
        "analysis_id": "a",
        "inference_mode": "yolo26_pt",
        "ai_is_baseline_mode": False,
        "model_version": "v",
        "image_width": 1,
        "image_height": 1,
        "original_image_url": "a",
        "annotated_image_url": None,
        "image_quality": quality,
        "primary_fault_type_suggestion": None,
        "max_fused_confidence": 0,
        "candidates": [],
    }
    assert FaultCandidateResult(**data).to_json_dict()["image_width"] == 1
    for changes in (
        {"ai_is_baseline_mode": True},
        {"image_width": -1},
        {"max_fused_confidence": float("nan")},
        {"disclaimer": "  "},
    ):
        with pytest.raises(ValidationError):
            FaultCandidateResult(**(data | changes))
    with pytest.raises(ValidationError):
        ImageQualityOut(**(quality.model_dump() | {"laplacian_var": float("inf")}))
