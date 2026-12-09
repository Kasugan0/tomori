"""进程内视觉推理客户端（`docs/DESIGN.md` §5.1–§5.3）。

关键隔离与工程纪律：
1. **函数内延迟导入重依赖（`D1`）**：模块顶层仅导入 Python 标准库与轻量内模块
   `tomori.vision.config` / `tomori.vision.contract` / `tomori.vision.errors`，
   绝不在顶层导入 `cv2`、`numpy`、`onnxruntime`、`ultralytics` 或 `PIL`，
   保证纯后端环境缺失 `vision` extra 时应用启动不被阻塞。
2. **禁止运行期自动装包**：任何导入或调用 `ultralytics` 前强制设置
   `YOLO_AUTOINSTALL=False`（当 `settings.yolo_autoinstall` 为 `False` 时）。
3. **ONNX Runtime 启动期形状校验**：加载 `best_e2e.onnx` 时校验
   `sess.get_inputs()[0].shape` (`== [1, 3, 1280, 1280]`)、
   `sess.get_outputs()[0].shape` (`== [1, 300, 6]`) 及 `metrics.json` 中 `imgsz`；
   不符时抛出含 `INVALID_ARGUMENT` 诊断并在客户端层转为 `503 VISION_DISABLED`。
4. **互斥 `503` 降级与安全红线**：`YOLO_INFERENCE_ENABLED=false` 或
   `strict_custom`/`require_custom` 无可用自定义权重（含轻量 `vision-runtime` 环境仅挂载
   `.pt` 且缺失 `best_e2e.onnx`）均返回 `503 VISION_DISABLED`
   （该码是唯一权威，视觉侧不保留私有未就绪码）；`auto` 模式在上述轻量环境下记录 warning
   并平滑回退 `baseline_pretrained_opencv`；推理超时（`VISION_TIMEOUT_SECONDS=60.0`）
   返回 `503 VISION_TIMEOUT`；其余意外失败返回 `503 VISION_INFERENCE_FAILED`。
"""

from __future__ import annotations

import concurrent.futures
import importlib.util
import logging
import math
import os
import stat
import sys
import tempfile
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from tomori.vision import config
from tomori.vision.contract import FaultCandidateResult, InferenceMode
from tomori.vision.errors import (
    VISION_DISABLED,
    VISION_INFERENCE_FAILED,
    VISION_TIMEOUT,
    VisionError,
    make_degraded_error,
)
from tomori.vision.onnx_contract import (
    _validated_onnx_contract,
    validate_onnx_session,
)

if TYPE_CHECKING:
    from tomori.vision.baseline import RawDetection
    from tomori.vision.metrics import ImageQuality
    from tomori.vision.trainer import PublishedArtifacts

__all__ = [
    "ReadinessStatus",
    "VisionClient",
    "analyze_bytes",
    "analyze_image",
    "validate_onnx_session",
]

logger = logging.getLogger(__name__)

type _AnnotationReservation = tuple[Path, tuple[int, int]]

_VALID_INFERENCE_MODES = frozenset({"auto", "strict_custom"})

# 超时无法终止运行中的线程；槽位直到线程实际结束才释放。
_INFER_POOL = concurrent.futures.ThreadPoolExecutor(
    max_workers=1, thread_name_prefix="vision-infer"
)
_INFER_SLOT = threading.BoundedSemaphore(1)


def _parse_bool(raw: str) -> bool:
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _coerce_settings(
    raw: Any, *, fallback: config.Settings | None = None
) -> config.Settings:
    """将 `config.Settings`、`tomori.settings.Settings` 或鸭子类型配置
    统一转为 `config.Settings`.
    """
    if isinstance(raw, config.Settings):
        return raw
    base = fallback if fallback is not None else config.load_settings()
    max_bytes_raw: Any = getattr(raw, "max_upload_bytes", None)
    if max_bytes_raw is None:
        max_bytes_raw = getattr(raw, "max_upload_size_bytes", None)
    if max_bytes_raw is None:
        max_bytes_raw = base.max_upload_bytes
    weights_raw = getattr(raw, "yolo_weights_path", base.yolo_weights_path)
    upload_raw = getattr(raw, "upload_dir", base.upload_dir)
    timeout_raw = getattr(raw, "vision_timeout_seconds", config.VISION_TIMEOUT_SECONDS)

    return config.Settings(
        upload_dir=Path(upload_raw),
        max_upload_bytes=max_bytes_raw,
        yolo_weights_path=Path(weights_raw),
        yolo_inference_enabled=bool(
            getattr(raw, "yolo_inference_enabled", base.yolo_inference_enabled)
        ),
        yolo_inference_mode=str(
            getattr(raw, "yolo_inference_mode", base.yolo_inference_mode)
        )
        .strip()
        .lower(),
        yolo_img_size=getattr(raw, "yolo_img_size", base.yolo_img_size),
        yolo_conf_threshold=float(
            getattr(raw, "yolo_conf_threshold", base.yolo_conf_threshold)
        ),
        yolo_device=str(getattr(raw, "yolo_device", base.yolo_device)),
        yolo_iou_threshold=float(
            getattr(raw, "yolo_iou_threshold", base.yolo_iou_threshold)
        ),
        yolo_autoinstall=bool(getattr(raw, "yolo_autoinstall", base.yolo_autoinstall)),
        vision_timeout_seconds=float(timeout_raw),
    )


def _apply_env_overrides(settings: config.Settings) -> config.Settings:
    """允许环境变量覆盖缓存的 `tomori.settings` 字段，超时常量仍绑定 `60.0`s."""
    env = os.environ
    upload_dir = Path(env["UPLOAD_DIR"]) if "UPLOAD_DIR" in env else settings.upload_dir
    max_upload_bytes = (
        int(env["MAX_UPLOAD_SIZE_MB"]) * 1024 * 1024
        if "MAX_UPLOAD_SIZE_MB" in env
        else settings.max_upload_bytes
    )
    yolo_weights_path = (
        Path(env["YOLO_WEIGHTS_PATH"])
        if "YOLO_WEIGHTS_PATH" in env
        else settings.yolo_weights_path
    )
    yolo_inference_enabled = (
        _parse_bool(env["YOLO_INFERENCE_ENABLED"])
        if "YOLO_INFERENCE_ENABLED" in env
        else settings.yolo_inference_enabled
    )
    yolo_inference_mode = (
        env["YOLO_INFERENCE_MODE"].strip().lower()
        if "YOLO_INFERENCE_MODE" in env
        else settings.yolo_inference_mode
    )
    yolo_img_size = (
        int(env["YOLO_IMG_SIZE"]) if "YOLO_IMG_SIZE" in env else settings.yolo_img_size
    )
    yolo_conf_threshold = (
        float(env["YOLO_CONF_THRESHOLD"])
        if "YOLO_CONF_THRESHOLD" in env
        else settings.yolo_conf_threshold
    )
    yolo_iou_threshold = (
        float(env["YOLO_IOU_THRESHOLD"])
        if "YOLO_IOU_THRESHOLD" in env
        else settings.yolo_iou_threshold
    )
    yolo_device = env.get("YOLO_DEVICE", settings.yolo_device)
    yolo_autoinstall = (
        _parse_bool(env["YOLO_AUTOINSTALL"])
        if "YOLO_AUTOINSTALL" in env
        else settings.yolo_autoinstall
    )
    return config.Settings(
        upload_dir=upload_dir,
        max_upload_bytes=max_upload_bytes,
        yolo_weights_path=yolo_weights_path,
        yolo_inference_enabled=yolo_inference_enabled,
        yolo_inference_mode=yolo_inference_mode,
        yolo_img_size=yolo_img_size,
        yolo_conf_threshold=yolo_conf_threshold,
        yolo_device=yolo_device,
        yolo_iou_threshold=yolo_iou_threshold,
        yolo_autoinstall=yolo_autoinstall,
        vision_timeout_seconds=config.VISION_TIMEOUT_SECONDS,
    )


def _resolve_settings(settings: Any | None = None) -> config.Settings:
    """优先使用传入配置；否则尝试读取 `tomori.settings`，
    失败时回退 `config.load_settings()`.
    """
    if settings is not None:
        return _coerce_settings(settings)

    fallback = config.load_settings()
    try:
        app_settings_mod: Any = __import__("tomori.settings", fromlist=["get_settings"])
        get_settings = getattr(app_settings_mod, "get_settings", None)
        app_cfg = get_settings() if callable(get_settings) else None
    except Exception:
        app_cfg = None

    if app_cfg is None:
        return fallback

    coerced = _coerce_settings(app_cfg, fallback=fallback)
    return _apply_env_overrides(coerced)


@dataclass(frozen=True)
class ReadinessStatus:
    """视觉引擎就绪探针结果。"""

    ready: bool
    mode: InferenceMode | None
    weights_path: str | None
    detail: str


def _letterbox_and_normalize(
    bgr: Any,
    imgsz: int = config.EXPECTED_YOLO_IMG_SIZE,
) -> tuple[Any, float, float, float]:
    """等比缩放并填充灰色 `(114, 114, 114)` 至 `(imgsz, imgsz)`，
    返回 NCHW `float32` 张量与偏移.
    """
    cv2: Any = __import__("cv2")
    np: Any = __import__("numpy")

    h, w = int(bgr.shape[0]), int(bgr.shape[1])
    if h <= 0 or w <= 0:
        raise ValueError(f"输入图像尺寸非法: {w}x{h}")

    scale = min(imgsz / float(w), imgsz / float(h))
    new_w = max(1, min(imgsz, int(round(w * scale))))
    new_h = max(1, min(imgsz, int(round(h * scale))))
    if (w, h) != (new_w, new_h):
        interp = cv2.INTER_AREA if scale < 1.0 else cv2.INTER_LINEAR
        resized = cv2.resize(bgr, (new_w, new_h), interpolation=interp)
    else:
        resized = bgr

    pad_w = (imgsz - new_w) // 2
    pad_h = (imgsz - new_h) // 2
    canvas = np.full((imgsz, imgsz, 3), 114, dtype=np.uint8)
    canvas[pad_h : pad_h + new_h, pad_w : pad_w + new_w] = resized

    rgb = cv2.cvtColor(canvas, cv2.COLOR_BGR2RGB)
    chw = np.transpose(rgb.astype(np.float32) / 255.0, (2, 0, 1))
    blob = np.ascontiguousarray(np.expand_dims(chw, axis=0), dtype=np.float32)
    return blob, scale, float(pad_w), float(pad_h)


def _as_list(value: Any) -> list[Any]:
    if hasattr(value, "detach"):
        value = value.detach()
    if hasattr(value, "cpu"):
        value = value.cpu()
    if hasattr(value, "tolist"):
        result: list[Any] = value.tolist()
        return result
    return list(value)


def _is_module_available(module_name: str) -> bool:
    if sys.modules.get(module_name) is not None:
        return True
    if module_name in sys.modules:
        return False
    try:
        return importlib.util.find_spec(module_name) is not None
    except (ModuleNotFoundError, ValueError):
        return False


def _render_annotated_image(
    bgr: Any,
    result: FaultCandidateResult,
    output_dir: Path,
    *,
    annotation_reservation: _AnnotationReservation | None = None,
) -> str | None:
    """在图像副本上绘制检测框、标签与底部半透明水印条，仅目录可写时落盘."""
    filename = f"{result.analysis_id}_annotated.jpg"
    if (
        any(char in filename for char in ("/", "\\", "\x00"))
        or Path(filename).name != filename
    ):
        return None
    cv2: Any = __import__("cv2")

    canvas = bgr.copy()
    h, w = int(canvas.shape[0]), int(canvas.shape[1])

    for cand in result.candidates:
        x1, y1, x2, y2 = cand.bbox_px
        label_tag: str
        if cand.is_fault_candidate:
            color = (
                (0, 69, 255)
                if cand.suggested_severity_hint in {"P1", "P2"}
                else (0, 180, 255)
            )
            label_tag = cand.candidate_fault_type or cand.raw_class
        else:
            color = (60, 190, 90)
            label_tag = f"{cand.raw_class}:OK"

        cv2.rectangle(canvas, (x1, y1), (x2, y2), color, 2)
        caption = f"{label_tag} {cand.fused_confidence:.2f}"
        text_y = y1 - 6 if y1 >= 22 else min(h - 32, y1 + 18)
        cv2.putText(
            canvas,
            caption,
            (x1, text_y),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.55,
            color,
            2,
            cv2.LINE_AA,
        )

    bar_h = max(28, min(46, h // 12))
    y_top = max(0, h - bar_h)
    overlay = canvas.copy()
    cv2.rectangle(overlay, (0, y_top), (w, h), (0, 0, 0), -1)
    cv2.addWeighted(overlay, 0.72, canvas, 0.28, 0.0, dst=canvas)

    watermark = "AI CANDIDATE - REQUIRES INSPECTOR CONFIRMATION"
    if result.ai_is_baseline_mode:
        watermark = f"{watermark} [BASELINE]"
    font_scale = max(0.35, min(0.60, w / 1100.0))
    cv2.putText(
        canvas,
        watermark,
        (10, h - max(8, bar_h // 3)),
        cv2.FONT_HERSHEY_SIMPLEX,
        font_scale,
        (240, 240, 240),
        1,
        cv2.LINE_AA,
    )

    try:
        ok, encoded = cv2.imencode(".jpg", canvas)
        if not ok:
            return None
        payload = encoded.tobytes()
        if annotation_reservation is not None:
            reserved_path, identity = annotation_reservation
            if reserved_path.name != filename:
                return None
            return _write_reserved_annotation(reserved_path, identity, payload)

        output_dir.mkdir(parents=True, exist_ok=True)
        out_path = output_dir / filename
        with tempfile.TemporaryDirectory(dir=output_dir) as stage:
            staged = Path(stage) / filename
            staged.write_bytes(payload)
            out_path.hardlink_to(staged)
        return str(out_path)
    except OSError:
        return None


def _write_reserved_annotation(
    path: Path, identity: tuple[int, int], payload: bytes
) -> str | None:
    # Validate the descriptor before writing or truncating the journal's reservation.
    flags = os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(path, flags), "wb") as output:
        actual = os.fstat(output.fileno())
        if (
            (actual.st_dev, actual.st_ino) != identity
            or not stat.S_ISREG(actual.st_mode)
            or actual.st_nlink != 1
        ):
            return None
        output.write(payload)
        output.truncate()
        output.flush()
        return str(path) if os.path.samestat(actual, path.lstat()) else None


def _assess_image(bgr: Any, scene_lighting_hint: str) -> tuple[Any, Any, ImageQuality]:
    from tomori.vision import metrics

    try:
        cv2: Any = __import__("cv2")
        gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
        hsv = metrics.to_hsv(bgr)
        quality = metrics.assess_quality(bgr, hsv, gray)
        if scene_lighting_hint in {"day", "night", "twilight"}:
            quality = replace(quality, scene_lighting=scene_lighting_hint)
        return gray, hsv, quality
    except VisionError:
        raise
    except Exception as exc:
        raise make_degraded_error(
            VISION_INFERENCE_FAILED,
            f"图像质量评估阶段异常: {exc}",
            analysis_stage="DECODE",
        ) from exc


def _run_with_timeout[T](infer: Callable[[], T], timeout_s: float) -> T:
    def run() -> T:
        try:
            return infer()
        finally:
            _INFER_SLOT.release()

    if not _INFER_SLOT.acquire(blocking=False):
        raise make_degraded_error(
            VISION_TIMEOUT,
            "视觉推理繁忙，请稍后重试",
            analysis_stage="INFERENCE",
        )
    try:
        future = _INFER_POOL.submit(run)
    except BaseException:
        _INFER_SLOT.release()
        raise
    future.add_done_callback(
        lambda done: _INFER_SLOT.release() if done.cancelled() else None
    )
    _, pending = concurrent.futures.wait((future,), timeout=timeout_s)
    if pending:
        # 只取消排队中的任务，运行中的任务仍由工作线程释放槽位。
        future.cancel()
        raise make_degraded_error(
            VISION_TIMEOUT,
            f"视觉推理超过 {timeout_s:g} 秒上限",
            analysis_stage="INFERENCE",
            details={"timeout_seconds": timeout_s},
        )
    try:
        return future.result()
    except VisionError:
        raise
    except Exception as exc:
        raise make_degraded_error(
            VISION_INFERENCE_FAILED,
            f"视觉推理执行异常: {exc}",
            analysis_stage="INFERENCE",
        ) from exc


class VisionClient:
    """进程内视觉分析客户端。"""

    def __init__(self, settings: config.Settings | Any | None = None) -> None:
        self.settings: config.Settings = _resolve_settings(settings)
        self._lock = threading.Lock()
        self._onnx_cache: dict[tuple[Any, ...], tuple[tuple[Any, str, str], int]] = {}
        self._pt_cache: dict[tuple[Any, ...], Any] = {}
        self._published_metrics: dict[Path, Path] = {}
        self._publication_cache: dict[
            Path, tuple[tuple[tuple[int, ...], ...], PublishedArtifacts]
        ] = {}

    def _resolve_publication(self, pointer: Path) -> PublishedArtifacts:
        from tomori.vision.trainer import resolve_published_artifacts

        def identity(path: Path) -> tuple[int, ...]:
            info = path.lstat()
            return (
                info.st_dev,
                info.st_ino,
                info.st_mode,
                info.st_size,
                info.st_mtime_ns,
                info.st_ctime_ns,
            )

        def snapshot(artifacts: PublishedArtifacts) -> tuple[tuple[int, ...], ...]:
            return tuple(
                identity(path)
                for path in (
                    pointer,
                    artifacts.best_pt,
                    artifacts.best_e2e_onnx,
                    artifacts.metrics_json,
                    artifacts.sha256sums,
                )
            )

        with self._lock:
            before = identity(pointer)
            cached = self._publication_cache.get(pointer)
            if (
                cached is not None
                and before == cached[0][0]
                and snapshot(cached[1]) == cached[0]
            ):
                return cached[1]
            self._publication_cache.pop(pointer, None)
            artifacts = resolve_published_artifacts(pointer)
            after = snapshot(artifacts)
            if before != after[0] or after != snapshot(artifacts):
                raise ValueError("发布工件在校验期间改变")
            self._publication_cache[pointer] = (after, artifacts)
            return artifacts

    def _resolve_backend(
        self, *, require_custom: bool = False
    ) -> tuple[InferenceMode, Path | None]:
        if not self.settings.yolo_inference_enabled:
            raise make_degraded_error(
                VISION_DISABLED,
                "视觉推理已禁用（YOLO_INFERENCE_ENABLED=false）",
                analysis_stage="CONFIG_CHECK",
            )

        mode = self.settings.yolo_inference_mode.strip().lower()
        if mode not in _VALID_INFERENCE_MODES:
            raise make_degraded_error(
                VISION_DISABLED,
                f"无效的视觉推理模式配置: {self.settings.yolo_inference_mode}",
                analysis_stage="CONFIG_CHECK",
                details={"inference_mode": self.settings.yolo_inference_mode},
            )

        weights_path = self.settings.yolo_weights_path
        if weights_path.suffix.lower() == ".json":
            try:
                artifacts = self._resolve_publication(weights_path)
            except (ValueError, OSError) as exc:
                raise make_degraded_error(
                    VISION_DISABLED,
                    f"视觉发布指针无效: {exc}",
                    analysis_stage="CONFIG_CHECK",
                ) from exc
            self._published_metrics[artifacts.best_e2e_onnx] = artifacts.metrics_json
            return "yolo26_onnx_e2e", artifacts.best_e2e_onnx
        if weights_path.suffix.lower() == ".onnx" and weights_path.is_file():
            return "yolo26_onnx_e2e", weights_path

        sibling_onnx = weights_path.with_name("best_e2e.onnx")
        if sibling_onnx.is_file():
            return "yolo26_onnx_e2e", sibling_onnx

        if weights_path.suffix.lower() == ".pt" and weights_path.is_file():
            if _is_module_available("ultralytics"):
                return "yolo26_pt", weights_path
            if require_custom or mode == "strict_custom":
                raise make_degraded_error(
                    VISION_DISABLED,
                    (
                        f"检测到 PyTorch 权重 ({weights_path})，"
                        "但当前轻量运行环境未安装 PyTorch/Ultralytics"
                        "（ultralytics 不可用），已拒绝静默降级至基线模式；"
                        "请提供导出的 best_e2e.onnx 或切换完整 vision 环境"
                    ),
                    analysis_stage="CONFIG_CHECK",
                    details={
                        "inference_mode": mode,
                        "require_custom": require_custom,
                        "weights_path": str(weights_path),
                        "expected_onnx_path": str(sibling_onnx),
                        "missing_dependency": "ultralytics",
                    },
                )
            logger.warning(
                "检测到 PyTorch 权重 %s，但当前轻量运行环境未安装 PyTorch/Ultralytics"
                "（且未找到同目录 %s），auto 模式平滑回退至 baseline_pretrained_opencv",
                weights_path,
                sibling_onnx.name,
            )
            return "baseline_pretrained_opencv", None

        if require_custom or mode == "strict_custom":
            raise make_degraded_error(
                VISION_DISABLED,
                "自定义视觉权重不可用，已拒绝静默降级至基线模式",
                analysis_stage="CONFIG_CHECK",
                details={
                    "inference_mode": mode,
                    "require_custom": require_custom,
                },
            )
        return "baseline_pretrained_opencv", None

    def _select_onnx_providers(self, ort: Any) -> list[str]:
        device = self.settings.yolo_device.strip().lower()
        if device == "cpu":
            return ["CPUExecutionProvider"]
        get_providers = getattr(ort, "get_available_providers", None)
        available = (
            list(get_providers())
            if callable(get_providers)
            else ["CPUExecutionProvider"]
        )
        preferred = [
            provider
            for provider in ("CUDAExecutionProvider", "CPUExecutionProvider")
            if provider in available
        ]
        return preferred or available or ["CPUExecutionProvider"]

    def _get_validated_onnx_session(
        self, onnx_path: Path
    ) -> tuple[tuple[Any, str, str], int]:
        try:
            ort: Any = __import__("onnxruntime")
            stat = onnx_path.stat()
            providers = tuple(self._select_onnx_providers(ort))
            metrics_path = getattr(self, "_published_metrics", {}).get(onnx_path)
            # Legacy ONNX files also take their class count from adjacent metrics.
            metadata_file = metrics_path or onnx_path.with_name("metrics.json")
            try:
                metrics_stat = metadata_file.stat()
            except FileNotFoundError:
                if metrics_path is not None:
                    raise
                metrics_stat = None
            cache_key = (
                str(onnx_path),
                stat.st_mtime_ns,
                stat.st_size,
                stat.st_dev,
                stat.st_ino,
                stat.st_ctime_ns,
                self.settings.yolo_img_size,
                providers,
                id(ort.InferenceSession),
                str(metrics_path),
                metrics_stat.st_mtime_ns if metrics_stat is not None else None,
                metrics_stat.st_size if metrics_stat is not None else None,
                metrics_stat.st_ino if metrics_stat is not None else None,
                metrics_stat.st_ctime_ns if metrics_stat is not None else None,
            )
            with self._lock:
                cached = self._onnx_cache.get(cache_key)
                if cached is not None:
                    return cached
                sess = ort.InferenceSession(str(onnx_path), providers=list(providers))
                input_name, output_name, class_count = _validated_onnx_contract(
                    sess,
                    expected_imgsz=self.settings.yolo_img_size,
                    max_det=config.ONNX_MAX_DET,
                    weights_path=onnx_path,
                    metrics_path=metrics_path,
                )
                entry = ((sess, input_name, output_name), class_count)
                self._onnx_cache.clear()
                self._onnx_cache[cache_key] = entry
                return entry
        except VisionError:
            raise
        except Exception as exc:
            raise make_degraded_error(
                VISION_DISABLED,
                f"INVALID_ARGUMENT: ONNX 模型加载或启动期校验失败: {exc}",
                analysis_stage="CONFIG_CHECK",
                details={"error_kind": "INVALID_ARGUMENT"},
            ) from exc

    def _get_pt_model(self, pt_path: Path) -> Any:
        if not self.settings.yolo_autoinstall:
            os.environ["YOLO_AUTOINSTALL"] = "False"
        ultralytics_mod: Any = __import__("ultralytics")
        yolo_cls = ultralytics_mod.YOLO
        stat = pt_path.stat()
        cache_key = (
            str(pt_path),
            stat.st_dev,
            stat.st_ino,
            stat.st_size,
            stat.st_mtime_ns,
            stat.st_ctime_ns,
            id(yolo_cls),
        )
        with self._lock:
            cached = self._pt_cache.get(cache_key)
            if cached is not None:
                return cached
            model = yolo_cls(str(pt_path))
            self._pt_cache.clear()
            self._pt_cache[cache_key] = model
            return model

    def check_readiness(
        self,
        *,
        require_custom: bool = False,
        raise_on_error: bool = False,
    ) -> ReadinessStatus:
        """检查本地推理配置与权重门禁状态；默认返回状态对象，可选在未就绪时抛 `503`."""
        try:
            mode, weight_file = self._resolve_backend(require_custom=require_custom)
            if mode == "yolo26_onnx_e2e" and weight_file is not None:
                self._get_validated_onnx_session(weight_file)
            elif (
                mode == "yolo26_pt"
                and weight_file is not None
                and not _is_module_available("ultralytics")
            ):
                raise make_degraded_error(
                    VISION_DISABLED,
                    (
                        f"检测到 PyTorch 权重 ({weight_file})，"
                        "但当前轻量运行环境未安装 "
                        "PyTorch/Ultralytics（ultralytics 不可用）；"
                        "请提供导出的 best_e2e.onnx 或切换完整 vision 环境"
                    ),
                    analysis_stage="CONFIG_CHECK",
                )
            return ReadinessStatus(
                ready=True,
                mode=mode,
                weights_path=str(weight_file) if weight_file is not None else None,
                detail=f"视觉推理就绪（模式：{mode}）",
            )
        except VisionError as exc:
            if raise_on_error:
                raise
            return ReadinessStatus(
                ready=False,
                mode=None,
                weights_path=str(self.settings.yolo_weights_path),
                detail=str(exc),
            )
        except Exception as exc:
            err = make_degraded_error(
                VISION_DISABLED,
                f"视觉推理就绪检查失败: {exc}",
                analysis_stage="CONFIG_CHECK",
            )
            if raise_on_error:
                raise err from exc
            return ReadinessStatus(
                ready=False,
                mode=None,
                weights_path=str(self.settings.yolo_weights_path),
                detail=str(err),
            )

    def _run_onnx_infer(
        self,
        bgr: Any,
        onnx_session_bundle: tuple[Any, str, str],
    ) -> tuple[Any, float, float, float]:
        sess, input_name, output_name = onnx_session_bundle
        blob, scale, pad_w, pad_h = _letterbox_and_normalize(
            bgr,
            imgsz=self.settings.yolo_img_size,
        )
        try:
            raw_outputs = sess.run([output_name], {input_name: blob})
        except Exception as exc:
            if (
                "INVALID_ARGUMENT" in str(exc)
                or type(exc).__name__ == "InvalidArgument"
            ):
                raise make_degraded_error(
                    VISION_INFERENCE_FAILED,
                    f"INVALID_ARGUMENT: ONNX Runtime 推理输入校验失败: {exc}",
                    analysis_stage="INFERENCE",
                    details={"error_kind": "INVALID_ARGUMENT"},
                ) from exc
            raise
        return raw_outputs, scale, pad_w, pad_h

    def _postprocess_onnx(
        self,
        bgr: Any,
        hsv: Any,
        raw_outputs: Any,
        scale: float,
        pad_w: float,
        pad_h: float,
        onnx_path: Path,
        *,
        class_count: int = len(config.RAW_CLASSES),
        gray: Any = None,
    ) -> tuple[list[RawDetection], str]:
        np: Any = __import__("numpy")
        from tomori.vision.baseline import RawDetection
        from tomori.vision.metrics import roi_metrics

        arr = np.asarray(raw_outputs[0], dtype=np.float32)
        if arr.ndim == 3 and arr.shape[0] == 1 and arr.shape[2] == 6:
            preds = arr[0]
        elif arr.ndim == 2 and arr.shape[1] == 6:
            preds = arr
        else:
            raise ValueError(f"ONNX 输出张量维度异常: {tuple(arr.shape)}")

        img_h, img_w = int(bgr.shape[0]), int(bgr.shape[1])
        detections: list[RawDetection] = []
        for row in preds:
            rx1, ry1, rx2, ry2, conf_raw, cls_raw = (
                float(row[0]),
                float(row[1]),
                float(row[2]),
                float(row[3]),
                float(row[4]),
                float(row[5]),
            )
            if not all(
                math.isfinite(v) for v in (rx1, ry1, rx2, ry2, conf_raw, cls_raw)
            ):
                raise ValueError("ONNX 输出包含非有限数")
            if not 0.0 <= conf_raw <= 1.0:
                raise ValueError("ONNX 输出置信度超出 [0, 1]")
            if not cls_raw.is_integer() or not 0 <= cls_raw < class_count:
                raise ValueError("ONNX 输出类别非法")
            if not any((rx1, ry1, rx2, ry2, conf_raw, cls_raw)):
                continue
            if conf_raw < self.settings.yolo_conf_threshold:
                continue
            cls_id = int(cls_raw)
            if rx2 <= rx1 or ry2 <= ry1:
                raise ValueError("ONNX 输出框不是正面积 xyxy")

            ox1 = int(round((rx1 - pad_w) / scale))
            oy1 = int(round((ry1 - pad_h) / scale))
            ox2 = int(round((rx2 - pad_w) / scale))
            oy2 = int(round((ry2 - pad_h) / scale))

            x1 = max(0, min(ox1, img_w))
            y1 = max(0, min(oy1, img_h))
            x2 = max(0, min(ox2, img_w))
            y2 = max(0, min(oy2, img_h))
            if x2 <= x1 or y2 <= y1:
                continue

            box = (x1, y1, x2, y2)
            detections.append(
                RawDetection(
                    box=box,
                    raw_class=config.RAW_CLASSES[cls_id],
                    detector_confidence=conf_raw,
                    metrics=roi_metrics(bgr, hsv, box, gray=gray),
                )
            )
        return detections, f"yolo26s-onnx-{onnx_path.stem}"

    def _run_pt_infer(self, bgr: Any, pt_path: Path) -> Any:
        np: Any = __import__("numpy")
        if not isinstance(bgr, np.ndarray):
            raise TypeError("安全边界禁止向 YOLO.predict 传非内存 ndarray 输入")
        if not self.settings.yolo_autoinstall:
            os.environ["YOLO_AUTOINSTALL"] = "False"

        model = self._get_pt_model(pt_path)
        # 安全红线：绝不向 source= 传文件路径或 URL，仅传已解码的内存 BGR ndarray
        return model.predict(
            source=bgr,
            imgsz=self.settings.yolo_img_size,
            conf=self.settings.yolo_conf_threshold,
            iou=self.settings.yolo_iou_threshold,
            device=self.settings.yolo_device,
            verbose=False,
        )

    def _postprocess_pt(
        self,
        bgr: Any,
        hsv: Any,
        raw_results: Any,
        pt_path: Path,
        *,
        gray: Any = None,
    ) -> tuple[list[RawDetection], str]:
        from tomori.vision.baseline import RawDetection
        from tomori.vision.metrics import roi_metrics

        detections: list[RawDetection] = []
        img_h, img_w = int(bgr.shape[0]), int(bgr.shape[1])
        if raw_results is None:
            raise ValueError("PT 输出缺少 Results")
        results_list = list(raw_results)
        if len(results_list) != 1 or getattr(results_list[0], "boxes", None) is None:
            raise ValueError("PT 输出必须包含单图 boxes")
        boxes = results_list[0].boxes
        xyxy_list = _as_list(boxes.xyxy)
        conf_list = _as_list(boxes.conf)
        cls_list = _as_list(boxes.cls)
        for coords, conf_val, cls_val in zip(
            xyxy_list, conf_list, cls_list, strict=True
        ):
            conf_f = float(conf_val)
            cls_f = float(cls_val)
            if not (math.isfinite(conf_f) and math.isfinite(cls_f)):
                raise ValueError("PT 输出包含非有限数")
            if not 0.0 <= conf_f <= 1.0:
                raise ValueError("PT 输出置信度超出 [0, 1]")
            if not cls_f.is_integer() or not 0 <= cls_f < len(config.RAW_CLASSES):
                raise ValueError("PT 输出类别非法")
            if len(coords) != 4:
                raise ValueError("PT 输出框必须包含四个坐标")
            if not all(math.isfinite(float(v)) for v in coords):
                raise ValueError("PT 输出坐标包含非有限数")
            if conf_f < self.settings.yolo_conf_threshold:
                continue
            cls_id = int(cls_f)
            cx1, cy1, cx2, cy2 = (
                float(coords[0]),
                float(coords[1]),
                float(coords[2]),
                float(coords[3]),
            )
            if cx2 < cx1 or cy2 < cy1:
                raise ValueError("PT 输出框坐标逆序")
            if (cx1 == cx2 and cx1 not in (0, img_w)) or (
                cy1 == cy2 and cy1 not in (0, img_h)
            ):
                raise ValueError("PT 输出框在图像内部退化")
            x1 = max(0, min(int(round(cx1)), img_w))
            y1 = max(0, min(int(round(cy1)), img_h))
            x2 = max(0, min(int(round(cx2)), img_w))
            y2 = max(0, min(int(round(cy2)), img_h))
            if x2 <= x1 or y2 <= y1:
                continue
            box = (x1, y1, x2, y2)
            detections.append(
                RawDetection(
                    box=box,
                    raw_class=config.RAW_CLASSES[cls_id],
                    detector_confidence=conf_f,
                    metrics=roi_metrics(bgr, hsv, box, gray=gray),
                )
            )
        return detections, f"yolo26s-pt-{pt_path.stem}"

    def _run_pipeline_on_bgr(
        self,
        bgr: Any,
        *,
        original_image_url: str,
        scene_lighting_hint: str,
        save_annotated: bool,
        require_custom: bool = False,
        analysis_id: str | None = None,
        resolved_backend: tuple[InferenceMode, Path | None] | None = None,
        annotation_reservation: _AnnotationReservation | None = None,
    ) -> FaultCandidateResult:
        from tomori.vision import baseline, mapping

        mode, weight_file = (
            resolved_backend
            if resolved_backend is not None
            else self._resolve_backend(require_custom=require_custom)
        )
        onnx_bundle: tuple[Any, str, str] | None = None
        onnx_class_count = len(config.RAW_CLASSES)
        if mode == "yolo26_onnx_e2e" and weight_file is not None:
            onnx_bundle, onnx_class_count = self._get_validated_onnx_session(
                weight_file
            )

        gray, hsv, quality = _assess_image(bgr, scene_lighting_hint)

        def infer() -> Any:
            if mode == "yolo26_onnx_e2e" and onnx_bundle is not None:
                return self._run_onnx_infer(bgr, onnx_bundle)
            if mode == "yolo26_pt" and weight_file is not None:
                return self._run_pt_infer(bgr, weight_file)
            return baseline.detect(bgr, quality, gray)

        raw_infer_out = _run_with_timeout(infer, self.settings.vision_timeout_seconds)

        try:
            detections: list[RawDetection]
            model_version: str
            if mode == "yolo26_onnx_e2e" and weight_file is not None:
                raw_outputs, scale, pad_w, pad_h = raw_infer_out
                detections, model_version = self._postprocess_onnx(
                    bgr,
                    hsv,
                    raw_outputs,
                    scale,
                    pad_w,
                    pad_h,
                    weight_file,
                    class_count=onnx_class_count,
                    gray=gray,
                )
            elif mode == "yolo26_pt" and weight_file is not None:
                detections, model_version = self._postprocess_pt(
                    bgr, hsv, raw_infer_out, weight_file, gray=gray
                )
            else:
                detections = list(raw_infer_out)
                model_version = "baseline-opencv-heuristic-v1"

            resolved_id = analysis_id if analysis_id is not None else str(uuid.uuid4())
            img_h, img_w = int(bgr.shape[0]), int(bgr.shape[1])
            draft_result = mapping.build_result(
                detections=detections,
                quality=quality,
                image_width=img_w,
                image_height=img_h,
                inference_mode=mode,
                model_version=model_version,
                original_image_url=original_image_url,
                annotated_image_url=None,
                analysis_id=resolved_id,
            )
            annotated_url = None
            if save_annotated:
                if annotation_reservation is None:
                    annotated_url = _render_annotated_image(
                        bgr, draft_result, self.settings.output_dir
                    )
                else:
                    annotated_url = _render_annotated_image(
                        bgr,
                        draft_result,
                        self.settings.output_dir,
                        annotation_reservation=annotation_reservation,
                    )
            if annotated_url is None:
                return draft_result
            return draft_result.model_copy(
                update={"annotated_image_url": annotated_url}
            )
        except VisionError as exc:
            if exc.http_status in {413, 415, 422} or exc.code in {
                VISION_DISABLED,
                VISION_TIMEOUT,
                VISION_INFERENCE_FAILED,
            }:
                raise
            raise make_degraded_error(
                VISION_INFERENCE_FAILED,
                f"视觉结果后处理异常: {exc}",
                analysis_stage="POSTPROCESS",
            ) from exc
        except Exception as exc:
            raise make_degraded_error(
                VISION_INFERENCE_FAILED,
                f"视觉结果后处理异常: {exc}",
                analysis_stage="POSTPROCESS",
            ) from exc

    def analyze_bytes(
        self,
        raw: bytes,
        filename: str | None = None,
        *,
        original_image_url: str | None = None,
        scene_lighting_hint: str = "auto",
        save_annotated: bool = True,
        require_custom: bool = False,
        analysis_id: str | None = None,
    ) -> FaultCandidateResult:
        """执行字节流白名单校验、配置门禁、OpenCV/EXIF 解码与视觉推理."""
        try:
            from tomori.vision import whitelist

            validated = whitelist.validate_bytes(
                raw,
                filename=filename,
                max_bytes=self.settings.max_upload_bytes,
            )
        except VisionError as exc:
            if exc.http_status in {413, 415, 422} or exc.code in {
                VISION_DISABLED,
                VISION_TIMEOUT,
                VISION_INFERENCE_FAILED,
            }:
                raise
            raise make_degraded_error(
                VISION_INFERENCE_FAILED,
                f"白名单校验异常: {exc}",
                analysis_stage="DECODE",
            ) from exc
        except Exception as exc:
            raise make_degraded_error(
                VISION_INFERENCE_FAILED,
                f"白名单校验异常: {exc}",
                analysis_stage="DECODE",
            ) from exc

        return self._analyze_validated_bytes(
            raw,
            original_image_url=original_image_url or validated.source_name,
            scene_lighting_hint=scene_lighting_hint,
            save_annotated=save_annotated,
            require_custom=require_custom,
            analysis_id=analysis_id,
        )

    def analyze_file(
        self,
        path: Path | str,
        *,
        original_image_url: str | None = None,
        scene_lighting_hint: str = "auto",
        save_annotated: bool = True,
        require_custom: bool = False,
        analysis_id: str | None = None,
        annotation_reservation: _AnnotationReservation | None = None,
    ) -> FaultCandidateResult:
        """执行本地文件四重白名单校验、配置门禁、EXIF 解码与视觉推理."""
        file_path = Path(path)

        try:
            from tomori.vision import whitelist

            raw, validated = whitelist.read_validated_file(
                file_path, max_bytes=self.settings.max_upload_bytes
            )
        except VisionError as exc:
            if exc.http_status in {413, 415, 422} or exc.code in {
                VISION_DISABLED,
                VISION_TIMEOUT,
                VISION_INFERENCE_FAILED,
            }:
                raise
            raise make_degraded_error(
                VISION_INFERENCE_FAILED,
                f"文件白名单校验异常: {exc}",
                analysis_stage="DECODE",
            ) from exc
        except Exception as exc:
            raise make_degraded_error(
                VISION_INFERENCE_FAILED,
                f"文件白名单校验异常: {exc}",
                analysis_stage="DECODE",
            ) from exc

        return self._analyze_validated_bytes(
            raw,
            original_image_url=original_image_url or f"file://{validated.source_name}",
            scene_lighting_hint=scene_lighting_hint,
            save_annotated=save_annotated,
            require_custom=require_custom,
            analysis_id=analysis_id,
            annotation_reservation=annotation_reservation,
        )

    def _analyze_validated_bytes(
        self,
        raw: bytes,
        *,
        original_image_url: str,
        scene_lighting_hint: str,
        save_annotated: bool,
        require_custom: bool,
        analysis_id: str | None,
        annotation_reservation: _AnnotationReservation | None = None,
    ) -> FaultCandidateResult:
        resolved_backend = self._resolve_backend(require_custom=require_custom)

        try:
            from tomori.vision import image_io

            bgr = image_io.decode_bytes_to_bgr(raw)
        except VisionError as exc:
            if exc.http_status in {413, 415, 422} or exc.code in {
                VISION_DISABLED,
                VISION_TIMEOUT,
                VISION_INFERENCE_FAILED,
            }:
                raise
            raise make_degraded_error(
                VISION_INFERENCE_FAILED,
                f"图像解码阶段异常: {exc}",
                analysis_stage="DECODE",
            ) from exc
        except ImportError as exc:
            raise make_degraded_error(
                VISION_DISABLED,
                f"视觉运行时依赖未安装: {exc}",
                analysis_stage="CONFIG_CHECK",
            ) from exc
        except Exception as exc:
            raise make_degraded_error(
                VISION_INFERENCE_FAILED,
                f"图像解码阶段异常: {exc}",
                analysis_stage="DECODE",
            ) from exc

        return self._run_pipeline_on_bgr(
            bgr,
            resolved_backend=resolved_backend,
            original_image_url=original_image_url,
            scene_lighting_hint=scene_lighting_hint,
            save_annotated=save_annotated,
            require_custom=require_custom,
            analysis_id=analysis_id,
            annotation_reservation=annotation_reservation,
        )


_default_client_lock = threading.Lock()
_default_client: VisionClient | None = None


def get_default_vision_client() -> VisionClient:
    """Reuse the process client while the effective vision settings match."""
    global _default_client
    with _default_client_lock:
        settings = _resolve_settings()
        if _default_client is None or _default_client.settings != settings:
            _default_client = VisionClient(settings=settings)
        return _default_client


def analyze_image(
    path: Path | str,
    settings: config.Settings | Any | None = None,
    *,
    original_image_url: str | None = None,
    scene_lighting_hint: str = "auto",
    save_annotated: bool = True,
    require_custom: bool = False,
    analysis_id: str | None = None,
    annotation_reservation: _AnnotationReservation | None = None,
) -> FaultCandidateResult:
    """分析单张本地图像。

    Args:
        path: 本地图像路径。
        settings: 可选的视觉运行设置。
        original_image_url: 结果中使用的原图地址。
        scene_lighting_hint: 光照提示，默认为自动判定。
        save_annotated: 是否写入标注 JPEG。
        require_custom: 是否要求使用自定义模型。
        analysis_id: 标注文件名使用的分析 ID，省略时生成新 ID。
        annotation_reservation: 文件日志记录的预留路径及 (设备号, inode)。

    Returns:
        推理结果。独立调用复用已有标注文件的 ID 时保留原文件，
        本次结果的 annotated_image_url 为 None。
    """
    client = get_default_vision_client() if settings is None else VisionClient(settings)
    return client.analyze_file(
        path,
        original_image_url=original_image_url,
        scene_lighting_hint=scene_lighting_hint,
        save_annotated=save_annotated,
        require_custom=require_custom,
        analysis_id=analysis_id,
        annotation_reservation=annotation_reservation,
    )


def analyze_bytes(
    raw: bytes,
    filename: str | None = None,
    *,
    settings: config.Settings | Any | None = None,
    original_image_url: str | None = None,
    scene_lighting_hint: str = "auto",
    save_annotated: bool = True,
    require_custom: bool = False,
    analysis_id: str | None = None,
) -> FaultCandidateResult:
    """分析图像字节流。

    显式复用 analysis_id 且已有同名标注时，保留原文件，
    返回结果的 annotated_image_url 为 None。
    """
    client = get_default_vision_client() if settings is None else VisionClient(settings)
    return client.analyze_bytes(
        raw,
        filename=filename,
        original_image_url=original_image_url,
        scene_lighting_hint=scene_lighting_hint,
        save_annotated=save_annotated,
        require_custom=require_custom,
        analysis_id=analysis_id,
    )
