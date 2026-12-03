import json
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np
import pytest
from pydantic import ValidationError

from tomori.vision import baseline, config, image_io, mapping, metrics, whitelist
from tomori.vision import client as vision_client
from tomori.vision.baseline import RawDetection
from tomori.vision.client import VisionClient
from tomori.vision.contract import FaultCandidate, FaultCandidateResult
from tomori.vision.errors import VisionError
from tomori.vision.mapping import build_result, map_detection
from tomori.vision.metrics import ImageQuality, RoiMetrics


@pytest.fixture
def client(tmp_path: Path) -> VisionClient:
    return VisionClient(
        config.Settings(
            upload_dir=tmp_path,
            max_upload_bytes=config.MAX_UPLOAD_BYTES,
            yolo_weights_path=tmp_path / "best.pt",
            yolo_inference_enabled=True,
            yolo_inference_mode="auto",
            yolo_img_size=1280,
            yolo_conf_threshold=0.25,
            yolo_device="cpu",
        )
    )


def test_onnx_postprocess_filters_and_unprojects(client: VisionClient) -> None:
    image = np.zeros((100, 200, 3), dtype=np.uint8)
    rows = np.array(
        [
            [0, 10, 430, 210, 0.25, 1],
            [20, 20, 50, 50, 0.249, 1],
            [500, 500, 600, 600, 0.9, 0],
        ],
        dtype=np.float32,
    )
    found, version = client._postprocess_onnx(image, image, [rows], 2, 10, 10, Path("x.onnx"))
    assert version == "yolo26s-onnx-x"
    assert len(found) == 1
    assert found[0].box == (0, 0, 200, 100)
    assert found[0].raw_class == "streetlight_off"
    assert found[0].detector_confidence == pytest.approx(0.25)


@pytest.mark.parametrize(
    ("row", "message"),
    [
        ([20, 20, 50, 50, float("nan"), 1], "ONNX 输出包含非有限数"),
        ([20, 20, 50, 50, 0.9, 9], "ONNX 输出类别非法"),
        ([30, 30, 30, 40, 0.9, 0], "ONNX 输出框不是正面积 xyxy"),
    ],
)
def test_onnx_postprocess_rejects_invalid_rows(
    client: VisionClient, row: list[float], message: str
) -> None:
    image = np.zeros((100, 200, 3), dtype=np.uint8)
    with pytest.raises(ValueError, match=message):
        client._postprocess_onnx(image, image, [np.array([row])], 2, 10, 10, Path("x.onnx"))


def test_onnx_invalid_shape_is_not_empty_success(client: VisionClient) -> None:
    image = np.zeros((4, 4, 3), dtype=np.uint8)
    with pytest.raises(ValueError, match="维度异常"):
        client._postprocess_onnx(image, image, [np.zeros((2, 2))], 1, 0, 0, Path("x.onnx"))


def test_pt_postprocess_empty_and_clipped_boxes(client: VisionClient) -> None:
    image = np.zeros((100, 200, 3), dtype=np.uint8)
    empty = SimpleNamespace(xyxy=[], conf=[], cls=[])
    assert client._postprocess_pt(image, image, [SimpleNamespace(boxes=empty)], Path("x.pt")) == (
        [],
        "yolo26s-pt-x",
    )
    with pytest.raises(ValueError, match="PT 输出缺少 Results"):
        client._postprocess_pt(image, image, None, Path("x.pt"))
    boxes = SimpleNamespace(
        xyxy=[[-5, -5, 210, 120], [1, 1, 5, 5]],
        conf=[0.25, 0.1],
        cls=[0, 0],
    )
    found, _ = client._postprocess_pt(image, image, [SimpleNamespace(boxes=boxes)], Path("x.pt"))
    assert len(found) == 1
    assert found[0].box == (0, 0, 200, 100)
    assert found[0].raw_class == "streetlight_on"


def test_build_result_empty_is_real_valid_contract() -> None:
    quality = ImageQuality("pass", 100, 50, 0, 0, "night")
    result = build_result([], quality, 200, 100, "yolo26_pt", "test", "example.jpg")
    assert result.candidates == []
    assert result.primary_fault_type_suggestion is None
    assert result.max_fused_confidence == 0
    assert result.requires_inspector_confirmation is True
    assert result.replaces_electrical_safety_check is False


@pytest.mark.parametrize(
    (
        "raw_class",
        "scene",
        "confidence",
        "edge",
        "foliage",
        "p95",
        "contrast",
        "fault",
        "severity",
    ),
    [
        ("streetlight_on", "day", 0.549, 0.0, 0.0, 50, 10, None, "none"),
        ("streetlight_on", "day", 0.55, 0.0, 0.0, 50, 10, "OTHER", "P4"),
        ("streetlight_off", "night", 0.9, 0.0, 0.0, 225, 80, "LAMP_OUT", "P2"),
        (
            "streetlight_damaged",
            "day",
            0.8,
            0.249,
            0.0,
            50,
            10,
            "FIXTURE_DAMAGED",
            "P2",
        ),
        ("streetlight_damaged", "day", 0.8, 0.25, 0.0, 50, 10, "FIXTURE_DAMAGED", "P1"),
        ("streetlight_occluded", "night", 0.8, 0.0, 0.3, 50, 10, "OCCLUDED", "P3"),
    ],
)
def test_mapping_thresholds_and_fault_semantics(
    raw_class: str,
    scene: str,
    confidence: float,
    edge: float,
    foliage: float,
    p95: float,
    contrast: float,
    fault: str | None,
    severity: str,
) -> None:
    roi = RoiMetrics(40, p95, 20, contrast, foliage, edge, 0)
    det = RawDetection((10, 10, 30, 30), raw_class, confidence, roi)
    quality = ImageQuality("pass", 100, 50, 0, 0, scene)
    result = map_detection(
        det,
        quality,
        image_width=100,
        image_height=100,
        inference_mode="yolo26_pt",
        candidate_id="test",
    )
    assert result.candidate_fault_type == fault
    assert result.is_fault_candidate is (fault is not None)
    assert result.suggested_severity_hint == severity
    if raw_class == "streetlight_off" and scene == "night" and p95 == 225:
        assert result.fused_confidence == 0.45
        assert result.opencv_roi_metrics.fusion_status == "low_confidence_conflict"
    if raw_class == "streetlight_occluded":
        assert result.fused_confidence == pytest.approx(0.824)


@pytest.mark.parametrize(
    ("message", "code", "status"),
    [
        ("MAX_IMAGE_PIXELS", "IMAGE_PIXEL_LIMIT_EXCEEDED", 422),
        ("bad input", "UNSUPPORTED_IMAGE_FORMAT", 415),
    ],
)
def test_opencv_decode_exception_maps_to_expected_error(
    monkeypatch: pytest.MonkeyPatch, message: str, code: str, status: int
) -> None:
    def fail(*args: object, **kwargs: object) -> None:
        raise cv2.error(message)

    monkeypatch.setattr(cv2, "imdecode", fail)
    with pytest.raises(VisionError) as caught:
        image_io.decode_imdecode_bgr(b"not-empty")
    assert caught.value.code == code
    assert caught.value.http_status == status


def test_decoder_rejects_invalid_channels_and_missing_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(cv2, "imdecode", lambda *args: np.zeros((10, 10), dtype=np.uint8))
    with pytest.raises(VisionError) as caught:
        image_io.decode_imdecode_bgr(b"x")
    assert caught.value.details["reason"] == "INVALID_CHANNELS"
    with pytest.raises(VisionError) as missing:
        image_io.decode_to_bgr(tmp_path / "missing.jpg")
    assert missing.value.http_status == 415
    assert missing.value.code == "UNSUPPORTED_IMAGE_FORMAT"


@pytest.mark.parametrize("stage", ["DECODE", "INFERENCE", "POSTPROCESS"])
def test_pipeline_maps_exception_to_actual_stage(
    client: VisionClient, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    image = np.zeros((32, 32, 3), dtype=np.uint8)
    quality = ImageQuality("pass", 100, 50, 0, 0, "night")
    monkeypatch.setattr(
        client,
        "_resolve_backend",
        lambda **kwargs: ("baseline_pretrained_opencv", None),
    )
    monkeypatch.setattr(metrics, "assess_quality", lambda *args: quality)
    monkeypatch.setattr(baseline, "detect", lambda *args: [])

    def fail(*args: object, **kwargs: object) -> None:
        raise RuntimeError(f"{stage} failure")

    if stage == "DECODE":
        monkeypatch.setattr(metrics, "to_hsv", fail)
    elif stage == "INFERENCE":
        monkeypatch.setattr(baseline, "detect", fail)
    else:
        monkeypatch.setattr(mapping, "build_result", fail)
    with pytest.raises(VisionError) as caught:
        client._run_pipeline_on_bgr(
            image,
            original_image_url="image.jpg",
            scene_lighting_hint="night",
            save_annotated=False,
        )
    assert caught.value.code == "VISION_INFERENCE_FAILED"
    assert caught.value.http_status == 503
    assert caught.value.details["analysis_stage"] == stage
    assert caught.value.details["fallback"] == {
        "action": "MANUAL_REPORT",
        "resubmit_required": True,
    }


def test_pipeline_real_baseline_empty_result_with_annotation(
    client: VisionClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    image = np.zeros((32, 32, 3), dtype=np.uint8)
    monkeypatch.setattr(
        client,
        "_resolve_backend",
        lambda **kwargs: ("baseline_pretrained_opencv", None),
    )
    monkeypatch.setattr(baseline, "detect", lambda *args: [])
    result = client._run_pipeline_on_bgr(
        image,
        original_image_url="image.jpg",
        scene_lighting_hint="night",
        save_annotated=True,
        analysis_id="empty-result",
    )
    assert result.candidates == []
    assert result.primary_fault_type_suggestion is None
    assert result.inference_mode == "baseline_pretrained_opencv"
    assert result.annotated_image_url is not None
    assert Path(result.annotated_image_url).is_file()


def test_settings_coercion_and_environment_overrides(
    client: VisionClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    base = client.settings
    coerced = vision_client._coerce_settings(
        SimpleNamespace(
            upload_dir=str(tmp_path),
            max_upload_size_bytes=123,
            yolo_inference_mode=" AUTO ",
        ),
        fallback=base,
    )
    assert coerced.upload_dir == tmp_path
    assert coerced.max_upload_bytes == 123
    assert coerced.yolo_inference_mode == "auto"
    assert vision_client._coerce_settings(base) is base
    env = {
        "UPLOAD_DIR": str(tmp_path / "upload"),
        "MAX_UPLOAD_SIZE_MB": "4",
        "YOLO_WEIGHTS_PATH": str(tmp_path / "weight.pt"),
        "YOLO_INFERENCE_ENABLED": "yes",
        "YOLO_INFERENCE_MODE": " STRICT_CUSTOM ",
        "YOLO_IMG_SIZE": "1280",
        "YOLO_CONF_THRESHOLD": "0.4",
        "YOLO_IOU_THRESHOLD": "0.5",
        "YOLO_DEVICE": "cpu",
        "YOLO_FALLBACK_MODEL": " fallback.pt ",
        "YOLO_AUTOINSTALL": "off",
    }
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    overridden = vision_client._apply_env_overrides(base)
    assert overridden.upload_dir == tmp_path / "upload"
    assert overridden.max_upload_bytes == 4 * 1024 * 1024
    assert overridden.yolo_weights_path == tmp_path / "weight.pt"
    assert overridden.yolo_inference_enabled is True
    assert overridden.yolo_inference_mode == "strict_custom"
    assert overridden.yolo_conf_threshold == 0.4
    assert overridden.yolo_iou_threshold == 0.5
    assert overridden.yolo_fallback_model == "fallback.pt"
    assert overridden.yolo_autoinstall is False


def test_whitelist_validates_real_file_and_exact_size_boundary(tmp_path: Path) -> None:
    from PIL import Image

    path = tmp_path / "lamp.png"
    Image.new("RGB", (12, 8), "white").save(path)
    size = path.stat().st_size
    valid = whitelist.validate_file(path, max_bytes=size)
    assert (valid.width, valid.height, valid.size_bytes) == (12, 8, size)
    with pytest.raises(VisionError) as large:
        whitelist.validate_file(path, max_bytes=size - 1)
    assert large.value.http_status == 413
    with pytest.raises(VisionError) as missing:
        whitelist.validate_file(tmp_path / "missing.png")
    assert missing.value.http_status == 415
    with pytest.raises(VisionError) as empty:
        whitelist.validate_bytes(b"")
    assert empty.value.code == "VALIDATION_ERROR"
    with pytest.raises(VisionError) as bad_header:
        whitelist.validate_bytes(b"bogus", "lamp.png")
    assert bad_header.value.http_status == 415
    with pytest.raises(VisionError) as broken:
        whitelist.validate_bytes(b"\x89PNG\r\n\x1a\ninvalid", "lamp.png")
    assert broken.value.code == "UNSUPPORTED_IMAGE_FORMAT"


@pytest.mark.parametrize("method", ["bytes", "file"])
@pytest.mark.parametrize("stage", ["whitelist", "decode"])
@pytest.mark.parametrize("failure", ["unexpected", "import", "passthrough", "internal"])
def test_input_stages_map_errors_without_hiding_validation(
    client: VisionClient,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    method: str,
    stage: str,
    failure: str,
) -> None:
    from PIL import Image

    path = tmp_path / "example.png"
    Image.new("RGB", (10, 10), "white").save(path)
    raw = path.read_bytes()
    monkeypatch.setattr(
        client,
        "_resolve_backend",
        lambda **kwargs: ("baseline_pretrained_opencv", None),
    )

    def fail(*args: object, **kwargs: object) -> None:
        if failure == "passthrough":
            raise VisionError("UNSUPPORTED_IMAGE_FORMAT", "expected rejection")
        if failure == "internal":
            raise VisionError("INTERNAL_ERROR", "internal failure")
        if failure == "import":
            raise ImportError("missing runtime")
        raise RuntimeError("unexpected failure")

    if stage == "whitelist":
        monkeypatch.setattr(
            whitelist, "validate_bytes" if method == "bytes" else "read_validated_file", fail
        )
    else:
        monkeypatch.setattr(
            image_io,
            "decode_bytes_to_bgr",
            fail,
        )
    with pytest.raises(VisionError) as caught:
        if method == "bytes":
            client.analyze_bytes(raw, "example.png", save_annotated=False)
        else:
            client.analyze_file(path, save_annotated=False)
    if failure == "passthrough":
        assert caught.value.code == "UNSUPPORTED_IMAGE_FORMAT"
        assert caught.value.http_status == 415
    elif stage == "decode" and failure == "import":
        assert caught.value.code == "VISION_DISABLED"
        assert caught.value.details["analysis_stage"] == "CONFIG_CHECK"
    else:
        assert caught.value.code == "VISION_INFERENCE_FAILED"
        assert caught.value.details["analysis_stage"] == "DECODE"


def test_analyze_file_with_real_decode_produces_empty_result(
    client: VisionClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from PIL import Image

    path = tmp_path / "image.png"
    Image.new("RGB", (20, 12), "white").save(path)
    monkeypatch.setattr(
        client,
        "_resolve_backend",
        lambda **kwargs: ("baseline_pretrained_opencv", None),
    )
    monkeypatch.setattr(baseline, "detect", lambda *args: [])
    result = client.analyze_file(path, save_annotated=False)
    assert (result.image_width, result.image_height) == (20, 12)
    assert result.original_image_url == "file://image.png"
    assert result.candidates == []


def _valid_fault() -> FaultCandidate:
    roi = RoiMetrics(40, 50, 20, 10, 0, 0.1, 0)
    quality = ImageQuality("pass", 100, 50, 0, 0, "night")
    det = RawDetection((10, 10, 30, 30), "streetlight_off", 0.6, roi)
    return map_detection(
        det,
        quality,
        image_width=100,
        image_height=100,
        inference_mode="yolo26_pt",
        candidate_id="test",
    )


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        ({"bbox_norm": [-0.1, 0, 0.5, 0.5]}, "bbox_norm"),
        ({"bbox_px": [1, 1, 1, 2]}, "bbox_px"),
        ({"candidate_fault_type": None}, "不得为空"),
        ({"is_fault_candidate": False}, "必须为空"),
    ],
)
def test_candidate_guards_independently(mutation: dict[str, object], message: str) -> None:
    payload = _valid_fault().model_dump()
    payload.update(mutation)
    with pytest.raises(ValidationError, match=message):
        FaultCandidate.model_validate(payload)


def test_baseline_real_green_region_and_overlap() -> None:
    bgr = np.zeros((200, 200, 3), dtype=np.uint8)
    bgr[40:80, 40:80] = (0, 255, 0)
    hsv = metrics.to_hsv(bgr)
    quality = ImageQuality("pass", 100, 50, 0, 0, "twilight")
    detected = baseline._detect_occluded(bgr, hsv, quality, [])
    assert len(detected) == 1
    assert detected[0].raw_class == "streetlight_occluded"
    assert detected[0].box == (40, 40, 80, 80)
    assert detected[0].detector_confidence == config.BASELINE_CONFIDENCE_CAP
    assert baseline._detect_occluded(bgr, hsv, quality, detected) == []
    assert baseline._overlap_ratio((0, 0, 20, 20), (10, 10, 30, 30)) == 0.25
    assert baseline._overlap_ratio((0, 0, 5, 5), (10, 10, 30, 30)) == 0
    assert not baseline._plausible_lamp_box((0, 0, 5, 5), 200, 200)
    assert not baseline._plausible_lamp_box((0, 0, 100, 100), 200, 200)


def test_baseline_detects_dense_edges_and_suppresses_overlaps() -> None:
    image = np.zeros((200, 200, 3), dtype=np.uint8)
    texture = np.random.default_rng(42).integers(0, 256, (45, 45), dtype=np.uint8)
    image[40:85, 40:85] = texture[:, :, None]
    hsv = metrics.to_hsv(image)
    quality = ImageQuality("pass", 100, 50, 0, 0, "night")
    found = baseline._detect_damaged(image, hsv, quality, [])
    assert len(found) == 1
    assert found[0].raw_class == "streetlight_damaged"
    assert found[0].metrics.edge_density >= 0.10
    assert found[0].detector_confidence <= config.BASELINE_CONFIDENCE_CAP
    assert baseline._detect_damaged(image, hsv, quality, found) == []


def test_forbidden_fault_defensive_guard() -> None:
    candidate = _valid_fault().model_copy(update={"candidate_fault_type": "FLICKERING"})
    with pytest.raises(ValueError, match="严禁产出"):
        candidate._fault_type_consistent()  # type: ignore[operator]


def test_result_guards_independently() -> None:
    quality = ImageQuality("pass", 100, 50, 0, 0, "night")
    det = RawDetection(
        (10, 10, 30, 30), "streetlight_off", 0.6, RoiMetrics(40, 50, 20, 10, 0, 0.1, 0)
    )
    valid = build_result([det], quality, 100, 100, "yolo26_pt", "v1", "image.jpg").model_dump()
    mutations: list[tuple[dict[str, object], str]] = [
        (
            {
                "inference_mode": "baseline_pretrained_opencv",
                "ai_is_baseline_mode": False,
            },
            "必须为 True",
        ),
        ({"max_fused_confidence": 0.01}, "不一致"),
        ({"primary_fault_type_suggestion": "OTHER"}, "不来自任何故障候选"),
    ]
    for mutation, message in mutations:
        with pytest.raises(ValidationError, match=message):
            FaultCandidateResult.model_validate(valid | mutation)
    empty = build_result([], quality, 100, 100, "yolo26_pt", "v1", "image.jpg").model_dump()
    with pytest.raises(ValidationError, match="没有任何"):
        FaultCandidateResult.model_validate(empty | {"primary_fault_type_suggestion": "LAMP_OUT"})


def test_onnx_session_cache_and_provider_selection(
    client: VisionClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    path = tmp_path / "model.onnx"
    path.write_bytes(b"onnx")
    calls: list[tuple[str, list[str]]] = []

    class Session:
        def __init__(self, model_path: str, providers: list[str]) -> None:
            calls.append((model_path, providers))

        def get_inputs(self) -> list[SimpleNamespace]:
            return [SimpleNamespace(name="input", shape=[1, 3, 1280, 1280])]

        def get_outputs(self) -> list[SimpleNamespace]:
            return [SimpleNamespace(name="output", shape=[1, 300, 6])]

    ort = SimpleNamespace(
        InferenceSession=Session,
        get_available_providers=lambda: [
            "CUDAExecutionProvider",
            "CPUExecutionProvider",
        ],
    )
    monkeypatch.setitem(sys.modules, "onnxruntime", ort)
    first = client._get_validated_onnx_session(path)
    assert client._get_validated_onnx_session(path) is first
    assert calls == [(str(path), ["CPUExecutionProvider"])]
    path.write_bytes(b"onnx updated")
    assert client._get_validated_onnx_session(path) is not first
    assert len(calls) == 2
    gpu_client = VisionClient(replace(client.settings, yolo_device="cuda"))
    assert gpu_client._select_onnx_providers(ort) == [
        "CUDAExecutionProvider",
        "CPUExecutionProvider",
    ]
    assert gpu_client._select_onnx_providers(SimpleNamespace(get_available_providers=list)) == [
        "CPUExecutionProvider"
    ]


def test_onnx_loading_failure_reports_disabled(
    client: VisionClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def fail(*args: object, **kwargs: object) -> None:
        raise RuntimeError("bad onnx")

    path = tmp_path / "broken.onnx"
    path.write_bytes(b"broken")
    monkeypatch.setitem(sys.modules, "onnxruntime", SimpleNamespace(InferenceSession=fail))
    with pytest.raises(VisionError) as caught:
        client._get_validated_onnx_session(path)
    assert caught.value.code == "VISION_DISABLED"
    assert caught.value.details["analysis_stage"] == "CONFIG_CHECK"
    assert caught.value.details["error_kind"] == "INVALID_ARGUMENT"


@pytest.mark.parametrize(
    "content",
    [
        "not json",
        "[]",
        '{"imgsz": true}',
        '{"imgsz": 640}',
        '{"names": {"x": "streetlight_on"}}',
    ],
)
def test_onnx_metrics_metadata_rejected_on_invalid_contract(tmp_path: Path, content: str) -> None:
    class Session:
        def get_inputs(self) -> list[SimpleNamespace]:
            return [SimpleNamespace(name="in", shape=[1, 3, 1280, 1280])]

        def get_outputs(self) -> list[SimpleNamespace]:
            return [SimpleNamespace(name="out", shape=[1, 300, 6])]

    path = tmp_path / "metrics.json"
    path.write_text(content)
    with pytest.raises(VisionError) as caught:
        vision_client.validate_onnx_session(Session(), metrics_path=path)
    assert caught.value.code == "VISION_DISABLED"
    assert caught.value.details["error_kind"] == "INVALID_ARGUMENT"
    path.write_text(json.dumps({"imgsz": 1280, "names": {"0": "streetlight_on"}}))
    assert vision_client.validate_onnx_session(Session(), metrics_path=path) == (
        "in",
        "out",
    )


def test_pt_model_cache_invalidates_when_file_changes(
    client: VisionClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    path = tmp_path / "model.pt"
    path.write_bytes(b"model")
    calls: list[str] = []

    class FakeModel:
        def __init__(self, weights: str) -> None:
            calls.append(weights)

    monkeypatch.setenv("YOLO_AUTOINSTALL", "original")
    monkeypatch.setitem(sys.modules, "ultralytics", SimpleNamespace(YOLO=FakeModel))
    first = client._get_pt_model(path)
    assert client._get_pt_model(path) is first
    assert calls == [str(path)]
    path.write_bytes(b"new model")
    assert client._get_pt_model(path) is not first
    assert calls == [str(path), str(path)]


def test_onnx_inference_shapes_and_invalid_argument(
    client: VisionClient,
) -> None:
    image = np.empty((20, 40, 3), dtype=np.uint8)
    image[:, :20] = (10, 40, 200)
    image[:, 20:] = (240, 80, 30)
    calls: list[tuple[object, object]] = []

    class Session:
        def run(self, names: object, inputs: object) -> list[object]:
            calls.append((names, inputs))
            return [np.zeros((1, 300, 6))]

    outputs, scale, pad_w, pad_h = client._run_onnx_infer(image, (Session(), "in", "out"))
    assert outputs[0].shape == (1, 300, 6)
    assert (scale, pad_w, pad_h) == (32, 0, 320)
    assert calls[0][0] == ["out"]
    inputs = calls[0][1]
    assert isinstance(inputs, dict)
    tensor = inputs["in"]
    assert tensor.shape == (1, 3, 1280, 1280)
    assert tensor.dtype == np.float32
    assert tensor.flags.c_contiguous
    np.testing.assert_allclose(tensor[0, :, 500, 200], np.array([200, 40, 10]) / 255)
    np.testing.assert_allclose(tensor[0, :, 500, 1000], np.array([30, 80, 240]) / 255)
    np.testing.assert_allclose(tensor[0, :, 100, 200], np.full(3, 114 / 255))
    np.testing.assert_allclose(tensor[0, :, 1180, 1000], np.full(3, 114 / 255))

    class BadSession:
        def run(self, names: object, inputs: object) -> None:
            raise ValueError("INVALID_ARGUMENT wrong shape")

    with pytest.raises(VisionError) as caught:
        client._run_onnx_infer(image, (BadSession(), "in", "out"))
    assert caught.value.code == "VISION_INFERENCE_FAILED"
    assert caught.value.details["error_kind"] == "INVALID_ARGUMENT"


def test_readiness_captures_internal_error_and_strict_mode_raises(
    client: VisionClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(**kwargs: object) -> None:
        raise RuntimeError("resolver failed")

    monkeypatch.setattr(client, "_resolve_backend", fail)
    readiness = client.check_readiness()
    assert readiness.ready is False
    assert readiness.mode is None
    assert "resolver failed" in readiness.detail
    with pytest.raises(VisionError) as caught:
        client.check_readiness(raise_on_error=True)
    assert caught.value.code == "VISION_DISABLED"
    assert caught.value.details["analysis_stage"] == "CONFIG_CHECK"


def test_resolve_backend_direct_onnx_and_invalid_mode(client: VisionClient, tmp_path: Path) -> None:
    path = tmp_path / "model.onnx"
    path.write_bytes(b"model")
    configured = VisionClient(replace(client.settings, yolo_weights_path=path))
    assert configured._resolve_backend() == ("yolo26_onnx_e2e", path)
    invalid = VisionClient(replace(client.settings, yolo_inference_mode="invalid"))
    with pytest.raises(VisionError) as caught:
        invalid._resolve_backend()
    assert caught.value.code == "VISION_DISABLED"
    assert caught.value.details["inference_mode"] == "invalid"


@pytest.mark.parametrize("field", ["dimensions", "mode", "scene", "quality", "fault"])
def test_mapping_rejects_invalid_inputs_with_internal_error(field: str) -> None:
    quality = ImageQuality(
        "bad" if field == "quality" else "pass",
        100,
        50,
        0,
        0,
        "bad" if field == "scene" else "night",
    )
    with pytest.raises(VisionError) as caught:
        if field == "fault":
            mapping.validate_fault_type("INVALID")
        elif field == "mode":
            mapping._validate_inference_mode("invalid")
        else:
            build_result(
                [],
                quality,
                0 if field == "dimensions" else 100,
                100,
                "yolo26_pt",
                "v1",
                "image.jpg",
            )
    assert caught.value.code == "INTERNAL_ERROR"
    assert caught.value.http_status == 500


def test_annotated_image_draws_fault_and_normal_candidates(tmp_path: Path) -> None:
    import cv2

    image = np.zeros((200, 200, 3), dtype=np.uint8)
    quality = ImageQuality("pass", 100, 50, 0, 0, "night")
    roi = RoiMetrics(40, 50, 20, 10, 0, 0.1, 0)
    detections = [
        RawDetection((10, 10, 60, 60), "streetlight_off", 0.8, roi),
        RawDetection((100, 30, 150, 80), "streetlight_on", 0.8, roi),
    ]
    result = build_result(detections, quality, 200, 200, "yolo26_pt", "v1", "image.jpg")
    output = vision_client._render_annotated_image(image, result, tmp_path)
    assert output is not None
    rendered = cv2.imread(output)
    assert rendered is not None
    assert rendered[10, 10, 2] > rendered[10, 10, 1]
    assert rendered[30, 100, 1] > rendered[30, 100, 2]


def test_decoder_pixel_limit_and_pillow_failure_restore_global_state(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from PIL import Image

    path = tmp_path / "image.png"
    Image.new("RGB", (8, 8), "white").save(path)
    raw = path.read_bytes()
    previous = Image.MAX_IMAGE_PIXELS
    monkeypatch.setattr(config, "MAX_IMAGE_EDGE", 7)
    with pytest.raises(VisionError) as too_large:
        image_io.decode_bytes_to_bgr(raw)
    assert too_large.value.code == "IMAGE_PIXEL_LIMIT_EXCEEDED"
    assert previous == Image.MAX_IMAGE_PIXELS
    monkeypatch.setattr(config, "MAX_IMAGE_EDGE", 100)

    def fail(*args: object, **kwargs: object) -> None:
        raise OSError("bad image header")

    monkeypatch.setattr(Image, "open", fail)
    with pytest.raises(VisionError) as broken:
        image_io.decode_bytes_to_bgr(raw)
    assert broken.value.code == "UNSUPPORTED_IMAGE_FORMAT"
    assert broken.value.http_status == 415
    assert previous == Image.MAX_IMAGE_PIXELS


def test_pt_inference_passes_only_in_memory_image_with_configured_options(
    client: VisionClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[dict[str, object]] = []

    class Model:
        def predict(self, **kwargs: object) -> list[str]:
            calls.append(kwargs)
            return ["prediction"]

    monkeypatch.setattr(client, "_get_pt_model", lambda _: Model())
    monkeypatch.setenv("YOLO_AUTOINSTALL", "True")
    image = np.zeros((10, 20, 3), dtype=np.uint8)
    assert client._run_pt_infer(image, tmp_path / "model.pt") == ["prediction"]
    assert calls[0]["source"] is image
    assert calls[0]["imgsz"] == 1280
    assert calls[0]["conf"] == 0.25
    assert calls[0]["device"] == "cpu"
    assert calls[0]["verbose"] is False
    with pytest.raises(TypeError, match="非内存 ndarray"):
        client._run_pt_infer("https://example.com/stream", tmp_path / "model.pt")


def test_pt_postprocess_valid_box(client: VisionClient) -> None:
    image = np.zeros((20, 20, 3), dtype=np.uint8)
    boxes = SimpleNamespace(xyxy=[[0, 0, 10, 10]], conf=[0.9], cls=[1])
    result, version = client._postprocess_pt(
        image, image, [SimpleNamespace(boxes=boxes)], Path("x.pt")
    )
    assert version == "yolo26s-pt-x"
    assert len(result) == 1
    assert result[0].raw_class == "streetlight_off"
    assert result[0].box == (0, 0, 10, 10)
    assert result[0].detector_confidence == pytest.approx(0.9)


@pytest.mark.parametrize(
    ("coords", "confidence", "cls", "message"),
    [
        ([0, 0, 10, 10], float("nan"), 0, "PT 输出包含非有限数"),
        ([0, 0, 10, 10], 0.9, 99, "PT 输出类别非法"),
        ([float("inf"), 0, 10, 10], 0.9, 0, "PT 输出坐标包含非有限数"),
        ([2, 2, 2, 8], 0.9, 1, "PT 输出框在图像内部退化"),
    ],
)
def test_pt_postprocess_rejects_nonfinite_and_invalid_classes(
    client: VisionClient, coords: list[float], confidence: float, cls: float, message: str
) -> None:
    image = np.zeros((20, 20, 3), dtype=np.uint8)
    boxes = SimpleNamespace(xyxy=[coords], conf=[confidence], cls=[cls])
    with pytest.raises(ValueError, match=message):
        client._postprocess_pt(image, image, [SimpleNamespace(boxes=boxes)], Path("x.pt"))


def test_tensor_like_conversion_detaches_moves_to_cpu_and_materializes() -> None:
    calls: list[str] = []

    class Tensor:
        def detach(self) -> "Tensor":
            calls.append("detach")
            return self

        def cpu(self) -> "Tensor":
            calls.append("cpu")
            return self

        def tolist(self) -> list[int]:
            calls.append("tolist")
            return [1, 2]

    assert vision_client._as_list(Tensor()) == [1, 2]
    assert calls == ["detach", "cpu", "tolist"]
    assert vision_client._as_list((3, 4)) == [3, 4]


def test_resolve_settings_fallback_and_application_override(
    client: VisionClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("UPLOAD_DIR", raising=False)
    monkeypatch.setattr(config, "load_settings", lambda: client.settings)
    monkeypatch.setitem(sys.modules, "tomori.settings", SimpleNamespace(get_settings=lambda: None))
    assert vision_client._resolve_settings() is client.settings
    monkeypatch.setitem(
        sys.modules,
        "tomori.settings",
        SimpleNamespace(get_settings=lambda: SimpleNamespace(upload_dir=tmp_path / "app")),
    )
    monkeypatch.setenv("YOLO_DEVICE", "cuda")
    resolved = vision_client._resolve_settings()
    assert resolved.upload_dir == tmp_path / "app"
    assert resolved.yolo_device == "cuda"
