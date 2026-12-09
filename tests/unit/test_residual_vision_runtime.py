import multiprocessing
import sys
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import BoundedSemaphore
from types import SimpleNamespace
from typing import Any, cast

import cv2
import numpy as np
import pytest
from numpy.typing import NDArray

from tomori.vision import config, image_io, metrics
from tomori.vision.baseline import RawDetection
from tomori.vision.client import VisionClient, _coerce_settings
from tomori.vision.errors import IMAGE_SIZE_EXCEEDED, VisionError
from tomori.vision.trainer import PublishedArtifacts


@pytest.mark.parametrize(
    "name", ["max_upload_bytes", "max_upload_size_bytes", "yolo_img_size"]
)
@pytest.mark.parametrize("value", [True, False, 1.5, "123", 0, -1])
def test_duck_integer_validation(name: str, value: object) -> None:
    with pytest.raises(ValueError):
        _coerce_settings(
            SimpleNamespace(**{name: value}), fallback=config.load_settings()
        )


def test_duck_integer_alias_and_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MAX_UPLOAD_SIZE_MB", "2")
    monkeypatch.setenv("YOLO_IMG_SIZE", "1280")
    base = config.load_settings()
    assert base.max_upload_bytes == 2 * 1024 * 1024
    assert base.yolo_img_size == 1280
    assert (
        _coerce_settings(
            SimpleNamespace(max_upload_size_bytes=123), fallback=base
        ).max_upload_bytes
        == 123
    )


def test_precomputed_gray_preserves_roi_metrics() -> None:
    rng = np.random.default_rng(41)
    bgr = rng.integers(0, 256, (19, 23, 3), dtype=np.uint8)
    hsv = metrics.to_hsv(bgr)
    gray = cast(NDArray[np.uint8], cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY))
    for box in [(0, 0, 23, 19), (0, 0, 1, 1), (-5, -2, 10, 11), (20, 16, 30, 40)]:
        assert metrics.roi_metrics(bgr, hsv, box, gray=gray) == metrics.roi_metrics(
            bgr, hsv, box
        )
    assert metrics.assess_quality(bgr, hsv, gray=gray) == metrics.assess_quality(
        bgr, hsv
    )


def test_baseline_pipeline_converts_gray_once(monkeypatch: pytest.MonkeyPatch) -> None:
    image = np.zeros((160, 160, 3), dtype=np.uint8)
    image[20:35, 20:35] = 255
    image[70:85, 70:85] = 255
    client = VisionClient(config.load_settings())
    monkeypatch.setattr(
        client,
        "_resolve_backend",
        lambda **kwargs: ("baseline_pretrained_opencv", None),
    )
    original = cv2.cvtColor
    calls = []

    def tracked(src: Any, code: int, *args: Any, **kwargs: Any) -> Any:
        if code == cv2.COLOR_BGR2GRAY:
            calls.append(code)
        return original(src, code, *args, **kwargs)

    monkeypatch.setattr(cv2, "cvtColor", tracked)
    client._run_pipeline_on_bgr(
        image,
        original_image_url="image.png",
        scene_lighting_hint="auto",
        save_annotated=False,
    )
    assert len(calls) == 1


def test_file_decode_is_bounded(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(config, "MAX_UPLOAD_BYTES", 4)
    path = tmp_path / "image.png"
    path.write_bytes(b"12345")
    with pytest.raises(VisionError) as exc:
        image_io.decode_to_bgr(path)
    assert exc.value.code == IMAGE_SIZE_EXCEEDED
    seen: list[bytes] = []
    monkeypatch.setattr(image_io, "decode_bytes_to_bgr", lambda raw: seen.append(raw))
    path.write_bytes(b"1234")
    image_io.decode_to_bgr(path)
    assert seen == [b"1234"]


def _postprocess(
    backend: str, rows: list[list[float]], *, threshold: float = 0.25
) -> list[RawDetection]:
    client = VisionClient(
        replace(config.load_settings(), yolo_conf_threshold=threshold)
    )
    bgr = np.zeros((80, 100, 3), dtype=np.uint8)
    hsv = metrics.to_hsv(bgr)
    if backend == "onnx":
        arr = np.asarray(rows, dtype=np.float32).reshape(-1, 6)
        return client._postprocess_onnx(
            bgr, hsv, [arr], 1.0, 0.0, 0.0, Path("fake.onnx")
        )[0]
    boxes = SimpleNamespace(
        xyxy=[row[:4] for row in rows],
        conf=[row[4] for row in rows],
        cls=[row[5] for row in rows],
    )
    return client._postprocess_pt(
        bgr, hsv, [SimpleNamespace(boxes=boxes)], Path("fake.pt")
    )[0]


@pytest.mark.parametrize("backend", ["onnx", "pt"])
@pytest.mark.parametrize("column", range(6))
@pytest.mark.parametrize("value", [float("nan"), float("inf"), -float("inf")])
def test_model_nonfinite_is_failure_even_below_threshold(
    backend: str, column: int, value: float
) -> None:
    row = [10.0, 10.0, 20.0, 30.0, 0.01, 0.0]
    row[column] = value
    with pytest.raises(ValueError):
        _postprocess(backend, [row])


@pytest.mark.parametrize("backend", ["onnx", "pt"])
@pytest.mark.parametrize(
    "column,value", [(4, -0.1), (4, 1.1), (5, -1), (5, 99), (5, 0.5), (5, -0.5)]
)
def test_invalid_model_confidence_or_class_fails_batch(
    backend: str, column: int, value: float
) -> None:
    row = [10.0, 10.0, 20.0, 30.0, 0.01, 0.0]
    row[column] = value
    with pytest.raises(ValueError):
        _postprocess(backend, [[1, 1, 10, 10, 0.9, 0], row])


@pytest.mark.parametrize("backend", ["onnx", "pt"])
def test_valid_output_boundaries(backend: str) -> None:
    assert _postprocess(backend, []) == []
    assert _postprocess(backend, [[10, 10, 20, 20, 0.01, 0]]) == []
    assert _postprocess(backend, [[110, 10, 120, 20, 0.9, 0]]) == []
    assert _postprocess(backend, [[10.1, 10.1, 10.2, 10.2, 0.9, 0]]) == []
    found = _postprocess(backend, [[-5, 10, 20, 30, 0.9, 0], [80, 60, 120, 90, 0.9, 0]])
    assert [item.box for item in found] == [(0, 10, 20, 30), (80, 60, 100, 80)]
    with pytest.raises(ValueError):
        _postprocess(backend, [[20, 10, 10, 30, 0.9, 0]])


def test_padding_and_pt_clipped_degenerate_box() -> None:
    assert _postprocess("onnx", [[0, 0, 0, 0, 0, 0]], threshold=0) == []
    assert _postprocess("pt", [[0, 10, 0, 30, 0.9, 0]]) == []
    with pytest.raises(ValueError):
        _postprocess("onnx", [[0, 10, 0, 30, 0.9, 0]])


@pytest.mark.parametrize("shape", [(1, 2, 5), (1, 2, 7), (2, 2, 6)])
def test_onnx_rejects_invalid_shape(shape: tuple[int, ...]) -> None:
    client = VisionClient(config.load_settings())
    bgr = np.zeros((80, 100, 3), dtype=np.uint8)
    with pytest.raises(ValueError):
        client._postprocess_onnx(
            bgr, metrics.to_hsv(bgr), [np.zeros(shape)], 1, 0, 0, Path("fake.onnx")
        )


@pytest.mark.parametrize("raw", [None, [], [SimpleNamespace(boxes=None)]])
def test_pt_missing_structure_fails(raw: Any) -> None:
    client = VisionClient(config.load_settings())
    bgr = np.zeros((80, 100, 3), dtype=np.uint8)
    with pytest.raises(ValueError):
        client._postprocess_pt(bgr, metrics.to_hsv(bgr), raw, Path("fake.pt"))


def test_pointer_is_resolved_once_per_analysis(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls = []
    onnx_path = tmp_path / "generation" / "weights" / "best_e2e.onnx"
    metrics_path = tmp_path / "generation" / "metrics.json"
    best_pt = tmp_path / "generation" / "weights" / "best.pt"
    sums = tmp_path / "generation" / "SHA256SUMS"
    onnx_path.parent.mkdir(parents=True)
    for path in (onnx_path, metrics_path, best_pt, sums):
        path.write_bytes(b"synthetic")

    def resolve(pointer: Path) -> SimpleNamespace:
        calls.append(pointer)
        return SimpleNamespace(
            best_e2e_onnx=onnx_path,
            metrics_json=metrics_path,
            best_pt=best_pt,
            sha256sums=sums,
        )

    monkeypatch.setitem(
        sys.modules,
        "tomori.vision.trainer",
        SimpleNamespace(resolve_published_artifacts=resolve),
    )
    pointer = tmp_path / "run.json"
    pointer.write_text("synthetic")
    client = VisionClient(replace(config.load_settings(), yolo_weights_path=pointer))

    def session(path: Path) -> tuple[tuple[None, str, str], int]:
        assert path == onnx_path
        assert client._published_metrics[path] == metrics_path
        return (None, "images", "output"), len(config.RAW_CLASSES)

    monkeypatch.setattr(client, "_get_validated_onnx_session", session)
    monkeypatch.setattr(
        client, "_run_onnx_infer", lambda *args: ([np.zeros((1, 0, 6))], 1, 0, 0)
    )
    _, encoded = cv2.imencode(".png", np.zeros((8, 8, 3), dtype=np.uint8))
    result = client.analyze_bytes(encoded.tobytes(), "image.png", save_annotated=False)
    assert result.candidates == []
    assert calls == [pointer]


@pytest.mark.parametrize("backend", ["onnx", "pt"])
def test_invalid_output_surfaces_as_postprocess_failure(
    monkeypatch: pytest.MonkeyPatch, backend: str
) -> None:
    client = VisionClient(config.load_settings())
    mode = "yolo26_onnx_e2e" if backend == "onnx" else "yolo26_pt"
    monkeypatch.setattr(
        client, "_resolve_backend", lambda **kwargs: (mode, Path("fake"))
    )
    if backend == "onnx":
        monkeypatch.setattr(
            client,
            "_get_validated_onnx_session",
            lambda *args: ((None, "in", "out"), 4),
        )
        monkeypatch.setattr(
            client,
            "_run_onnx_infer",
            lambda *args: ([np.array([[1, 1, 5, 5, 0.9, 0.5]])], 1, 0, 0),
        )
    else:
        raw = [
            SimpleNamespace(
                boxes=SimpleNamespace(xyxy=[[1, 1, 5, 5]], conf=[0.9], cls=[0.5])
            )
        ]
        monkeypatch.setattr(client, "_run_pt_infer", lambda *args: raw)
    with pytest.raises(VisionError) as caught:
        client._run_pipeline_on_bgr(
            np.zeros((10, 10, 3), dtype=np.uint8),
            original_image_url="synthetic.png",
            scene_lighting_hint="auto",
            save_annotated=False,
        )
    assert caught.value.code == "VISION_INFERENCE_FAILED"
    assert caught.value.details["analysis_stage"] == "POSTPROCESS"


def test_worker_timeout_error_is_inference_failure_and_releases_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tomori.vision import baseline
    from tomori.vision import client as module

    client = VisionClient(config.load_settings())
    monkeypatch.setattr(
        client,
        "_resolve_backend",
        lambda **kwargs: ("baseline_pretrained_opencv", None),
    )
    image = np.zeros((8, 8, 3), dtype=np.uint8)
    _, encoded = cv2.imencode(".png", image)
    raw = encoded.tobytes()
    calls = 0

    def detect(*args: Any) -> list[RawDetection]:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise TimeoutError("worker-side timeout")
        return []

    monkeypatch.setattr(baseline, "detect", detect)
    monkeypatch.setattr(module, "_INFER_SLOT", BoundedSemaphore(1))
    with ThreadPoolExecutor(max_workers=1) as pool:
        monkeypatch.setattr(module, "_INFER_POOL", pool)
        with pytest.raises(VisionError) as caught:
            client.analyze_bytes(raw, "image.png", save_annotated=False)
        assert caught.value.code == "VISION_INFERENCE_FAILED"
        assert caught.value.details["analysis_stage"] == "INFERENCE"
        assert (
            client.analyze_bytes(raw, "image.png", save_annotated=False).candidates
            == []
        )
    assert calls == 2


def test_fixed_generation_metrics_are_passed_to_validation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from tomori.vision import client as module

    client = VisionClient(config.load_settings())
    onnx = tmp_path / "fake.onnx"
    metadata = tmp_path / "metrics.json"
    onnx.write_bytes(b"synthetic")
    metadata.write_text("{}")
    client._published_metrics[onnx] = metadata
    monkeypatch.setitem(
        sys.modules,
        "onnxruntime",
        SimpleNamespace(InferenceSession=lambda *args, **kwargs: object()),
    )
    monkeypatch.setattr(
        client, "_select_onnx_providers", lambda ort: ["CPUExecutionProvider"]
    )
    observed = []

    def validate(session: Any, **kwargs: Any) -> tuple[str, str, int]:
        observed.append((kwargs["weights_path"], kwargs["metrics_path"]))
        return "images", "output", 3

    monkeypatch.setattr(module, "_validated_onnx_contract", validate)
    client._get_validated_onnx_session(onnx)
    assert observed == [(onnx, metadata)]


def _bounded_concurrency_check(action: Callable[[], None]) -> None:
    process = multiprocessing.get_context("fork").Process(target=action)
    process.start()
    process.join(timeout=5)
    if process.is_alive():
        process.terminate()
        process.join(timeout=3)
        if process.is_alive():
            process.kill()
            process.join(timeout=3)
        assert not process.is_alive(), "concurrency subprocess survived forced cleanup"
        pytest.fail("concurrency check exceeded its process deadline")
    assert process.exitcode == 0


def test_real_publication_to_client_same_generation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from tomori.vision import trainer

    monkeypatch.setenv("YOLO_AUTOINSTALL", "False")
    weight = tmp_path / "source.pt"
    weight.write_bytes(b"synthetic-weight")

    class Model:
        def __init__(self, path: str) -> None:
            self.path = Path(path)

        def val(self, **kwargs: Any) -> None:
            return None

        def export(self, **kwargs: Any) -> str:
            result = self.path.with_suffix(".onnx")
            result.write_bytes(b"synthetic-onnx")
            return str(result)

    monkeypatch.setitem(sys.modules, "ultralytics", SimpleNamespace(YOLO=Model))
    monkeypatch.setattr(
        trainer, "validate_data_yaml", lambda _: ({}, list(config.RAW_CLASSES), 1)
    )
    monkeypatch.setattr(trainer, "_verify_exported_onnx", lambda *args, **kwargs: {})
    cfg = trainer.TrainConfig(
        data_yaml=tmp_path / "synthetic.yaml",
        project_dir=tmp_path / "runs",
        run_name="published",
        export_only=True,
        weights_override=weight,
    )
    artifacts = trainer.run_training_pipeline(cfg)
    pointer = cfg.project_dir / "published.json"
    client = VisionClient(replace(config.load_settings(), yolo_weights_path=pointer))
    loaded = []
    output = np.zeros((1, config.ONNX_MAX_DET, 6), dtype=np.float32)

    class Session:
        def __init__(self, path: str, **kwargs: Any) -> None:
            loaded.append(Path(path))

        def get_inputs(self) -> list[SimpleNamespace]:
            return [
                SimpleNamespace(
                    name="images",
                    shape=[
                        1,
                        3,
                        config.EXPECTED_YOLO_IMG_SIZE,
                        config.EXPECTED_YOLO_IMG_SIZE,
                    ],
                )
            ]

        def get_outputs(self) -> list[SimpleNamespace]:
            return [SimpleNamespace(name="output", shape=[1, config.ONNX_MAX_DET, 6])]

        def run(
            self, output_names: list[str], feed: dict[str, Any]
        ) -> list[NDArray[np.float32]]:
            assert output_names == ["output"] and set(feed) == {"images"}
            return [output]

    monkeypatch.setitem(
        sys.modules, "onnxruntime", SimpleNamespace(InferenceSession=Session)
    )
    monkeypatch.setattr(
        client, "_select_onnx_providers", lambda ort: ["CPUExecutionProvider"]
    )
    _, encoded = cv2.imencode(".png", np.zeros((8, 8, 3), dtype=np.uint8))
    resolver = trainer.resolve_published_artifacts
    resolved = []

    def tracked(pointer: Path) -> PublishedArtifacts:
        resolved.append(pointer)
        return resolver(pointer)

    monkeypatch.setattr(trainer, "resolve_published_artifacts", tracked)
    result = client.analyze_bytes(encoded.tobytes(), "image.png", save_annotated=False)
    assert result.candidates == []
    output[0, 0] = [
        0,
        0,
        config.EXPECTED_YOLO_IMG_SIZE,
        config.EXPECTED_YOLO_IMG_SIZE,
        0.9,
        3,
    ]
    result = client.analyze_bytes(encoded.tobytes(), "image.png", save_annotated=False)
    assert [item.raw_class for item in result.candidates] == ["streetlight_occluded"]
    assert loaded == [artifacts.best_e2e_onnx]
    assert resolved == [pointer]
    assert client._published_metrics[artifacts.best_e2e_onnx] == artifacts.metrics_json
    monkeypatch.setattr(
        trainer, "validate_data_yaml", lambda _: ({}, list(config.RAW_CLASSES[:3]), 1)
    )
    second = trainer.run_training_pipeline(replace(cfg, run_name="next"))
    pointer.write_bytes((cfg.project_dir / "next.json").read_bytes())
    assert artifacts.best_e2e_onnx.parent.parent == artifacts.run_dir
    artifacts.best_e2e_onnx.unlink()

    def concurrent_rollover() -> None:
        before = len(resolved)
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = [pool.submit(client._resolve_backend) for _ in range(4)]
            assert all(
                future.result(timeout=3)[1] == second.best_e2e_onnx
                for future in results
            )
        assert len(resolved) == before + 1

    _bounded_concurrency_check(concurrent_rollover)
    with pytest.raises(VisionError) as invalid_class:
        client.analyze_bytes(encoded.tobytes(), "image.png", save_annotated=False)
    assert invalid_class.value.code == "VISION_INFERENCE_FAILED"
    assert invalid_class.value.details["analysis_stage"] == "POSTPROCESS"
    output[0, 0, 5] = 0
    client.analyze_bytes(encoded.tobytes(), "image.png", save_annotated=False)
    assert len(resolved) == 2
    assert loaded == [artifacts.best_e2e_onnx, second.best_e2e_onnx]
    assert len(client._onnx_cache) == 1
    assert client._published_metrics[second.best_e2e_onnx] == second.metrics_json
    concurrent_client = VisionClient(
        replace(config.load_settings(), yolo_weights_path=pointer)
    )

    def concurrent_checks() -> None:
        before = len(resolved)
        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = [
                pool.submit(concurrent_client._resolve_backend) for _ in range(4)
            ]
            assert all(
                future.result(timeout=3)[1] == second.best_e2e_onnx
                for future in futures
            )
        assert len(resolved) == before + 1
        monkeypatch.setattr(
            concurrent_client,
            "_select_onnx_providers",
            lambda ort: ["CPUExecutionProvider"],
        )
        prior_loads = len(loaded)
        with ThreadPoolExecutor(max_workers=4) as pool:
            sessions = [
                pool.submit(
                    concurrent_client._get_validated_onnx_session, second.best_e2e_onnx
                )
                for _ in range(4)
            ]
            entries = [future.result(timeout=3) for future in sessions]
        assert all(entry is entries[0] for entry in entries)
        assert len(loaded) == prior_loads + 1

    _bounded_concurrency_check(concurrent_checks)
    original_content = second.best_e2e_onnx.read_bytes()
    assert second.best_e2e_onnx.parent.parent == second.run_dir
    second.best_e2e_onnx.unlink()
    with pytest.raises(VisionError) as missing:
        client.analyze_bytes(encoded.tobytes(), "image.png", save_annotated=False)
    assert missing.value.code == "VISION_DISABLED"
    assert missing.value.details["analysis_stage"] == "CONFIG_CHECK"
    second.best_e2e_onnx.write_bytes(original_content)
    client.analyze_bytes(encoded.tobytes(), "image.png", save_annotated=False)
    second.best_e2e_onnx.write_bytes(b"tampered-content")
    with pytest.raises(VisionError) as caught:
        client.analyze_bytes(encoded.tobytes(), "image.png", save_annotated=False)
    assert caught.value.code == "VISION_DISABLED"
    assert caught.value.details["analysis_stage"] == "CONFIG_CHECK"

    def concurrent_failures() -> None:
        with ThreadPoolExecutor(max_workers=4) as pool:
            failures = [
                pool.submit(concurrent_client._resolve_backend) for _ in range(4)
            ]
            for future in failures:
                with pytest.raises(VisionError):
                    future.result(timeout=3)

    _bounded_concurrency_check(concurrent_failures)

    legacy = tmp_path / "legacy" / "explicit.onnx"
    legacy.parent.mkdir()
    legacy.write_bytes(b"synthetic-legacy-onnx")
    (legacy.parent / "metrics.json").write_text("{}", encoding="utf-8")
    legacy_client = VisionClient(
        replace(config.load_settings(), yolo_weights_path=legacy)
    )
    monkeypatch.setattr(
        legacy_client, "_select_onnx_providers", lambda ort: ["CPUExecutionProvider"]
    )
    output[0, 0, 5] = 3
    result = legacy_client.analyze_bytes(
        encoded.tobytes(), "image.png", save_annotated=False
    )
    assert [item.raw_class for item in result.candidates] == ["streetlight_occluded"]


def test_explicit_onnx_does_not_resolve_pointer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    onnx = tmp_path / "explicit.onnx"
    onnx.write_bytes(b"synthetic")
    client = VisionClient(replace(config.load_settings(), yolo_weights_path=onnx))

    def forbidden(pointer: Path) -> None:
        raise AssertionError("explicit ONNX must not resolve a pointer")

    monkeypatch.setattr(client, "_resolve_publication", forbidden)
    assert client._resolve_backend() == ("yolo26_onnx_e2e", onnx)


@pytest.mark.parametrize("backend", ["onnx", "pt"])
def test_only_visible_retained_boxes_compute_roi(
    backend: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = metrics.roi_metrics
    sampled: list[tuple[int, int, int, int]] = []

    def observed(
        bgr: Any, hsv: Any, box: tuple[int, int, int, int], **kwargs: Any
    ) -> metrics.RoiMetrics:
        sampled.append(box)
        return original(bgr, hsv, box, **kwargs)

    monkeypatch.setattr(metrics, "roi_metrics", observed)
    _postprocess(
        backend,
        [
            [-5, 10, 20, 30, 0.9, 0],
            [80, 60, 120, 90, 0.9, 0],
            [110, 10, 120, 20, 0.9, 0],
            [10.1, 10.1, 10.2, 10.2, 0.9, 0],
            [10, 10, 20, 20, 0.01, 0],
        ],
    )
    assert sampled == [(0, 10, 20, 30), (80, 60, 100, 80)]


def test_onnx_scale_and_padding_are_preserved() -> None:
    client = VisionClient(config.load_settings())
    bgr = np.zeros((80, 100, 3), dtype=np.uint8)
    found, _ = client._postprocess_onnx(
        bgr,
        metrics.to_hsv(bgr),
        [np.array([[10, 30, 50, 70, 0.9, 0]])],
        2,
        10,
        10,
        Path("fake.onnx"),
    )
    assert [item.box for item in found] == [(0, 10, 20, 30)]


@pytest.mark.parametrize(
    "boxes",
    [
        SimpleNamespace(xyxy=[[1, 1, 5]], conf=[0.9], cls=[0]),
        SimpleNamespace(xyxy=[[1, 1, 5, 5]], conf=[], cls=[0]),
        SimpleNamespace(xyxy=[], conf=[0.9], cls=[]),
    ],
)
def test_pt_malformed_boxes_fail(boxes: Any) -> None:
    client = VisionClient(config.load_settings())
    bgr = np.zeros((80, 100, 3), dtype=np.uint8)
    with pytest.raises(ValueError):
        client._postprocess_pt(
            bgr, metrics.to_hsv(bgr), [SimpleNamespace(boxes=boxes)], Path("fake.pt")
        )
