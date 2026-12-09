"""Validate ONNX tensor shapes and the class vocabulary declared by a model."""

from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import Any

from tomori.vision import config
from tomori.vision.errors import VISION_DISABLED, VisionError


class _OnnxInvalidArgumentError(VisionError, ValueError):
    """ONNX 启动期形状/配置校验失败：既是 `VisionError(503 VISION_DISABLED)`
    也是 `ValueError`.
    """


def _load_metrics_metadata(
    weights_path: Path | None,
    metrics_path: Path | None = None,
) -> dict[str, Any] | None:
    """读 `metrics.json`：`metrics_path` 优先，
    `weights_path` 同目录次查（无硬编码 run 目录）.
    """
    candidates: list[Path] = []
    if metrics_path is not None:
        candidates.append(metrics_path)
    if weights_path is not None:
        candidates.append(weights_path.with_name("metrics.json"))

    for path in candidates:
        if not path.is_file():
            continue
        try:
            raw_data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise _OnnxInvalidArgumentError(
                VISION_DISABLED,
                f"INVALID_ARGUMENT: 无法解析模型指标文件 metrics.json: {exc}",
                {
                    "analysis_stage": "CONFIG_CHECK",
                    "error_kind": "INVALID_ARGUMENT",
                },
            ) from exc
        if not isinstance(raw_data, dict):
            raise _OnnxInvalidArgumentError(
                VISION_DISABLED,
                "INVALID_ARGUMENT: metrics.json 顶层必须为 JSON 对象",
                {
                    "analysis_stage": "CONFIG_CHECK",
                    "error_kind": "INVALID_ARGUMENT",
                },
            )
        return raw_data
    return None


def _class_error(message: str) -> _OnnxInvalidArgumentError:
    return _OnnxInvalidArgumentError(
        VISION_DISABLED,
        f"INVALID_ARGUMENT: {message}",
        {"analysis_stage": "CONFIG_CHECK", "error_kind": "INVALID_ARGUMENT"},
    )


def validated_class_names(names: Any, source: str) -> list[str]:
    if isinstance(names, dict):
        if any(type(key) not in (int, str) for key in names):
            raise _class_error(f"{source} names 索引必须是整数或规范十进制字符串")
        indexed = {str(key): value for key, value in names.items()}
        keys = [str(i) for i in range(len(names))]
        if indexed.keys() != set(keys):
            raise _class_error(f"{source} names 索引必须从 0 连续且唯一")
        names = [indexed[key] for key in keys]
    if (
        not isinstance(names, list)
        or not names
        or names != list(config.RAW_CLASSES[: len(names)])
    ):
        raise _class_error(
            f"{source} names 必须为 RAW_CLASSES 的有序前缀，实际 {names!r}"
        )
    return names


def _validate_metrics_names(names_obj: Any) -> int:
    return len(validated_class_names(names_obj, "metrics.json"))


def _onnx_class_names(session: Any) -> list[str] | None:
    get_modelmeta = getattr(session, "get_modelmeta", None)
    if get_modelmeta is None:
        return None
    metadata = get_modelmeta().custom_metadata_map
    if "names" not in metadata:
        return None
    try:
        raw = metadata["names"]
        if not isinstance(raw, str):
            raise ValueError("期望类别映射字符串")
        node = ast.parse(raw, mode="eval").body
        if not isinstance(node, ast.Dict):
            raise ValueError("期望类别索引映射")
        names = ast.literal_eval(node)
        if len(names) != len(node.keys):
            raise ValueError("类别索引重复")
    except (SyntaxError, ValueError, TypeError, RecursionError) as exc:
        raise _class_error(f"ONNX metadata names 映射无效: {exc}") from exc
    return validated_class_names(names, "ONNX metadata")


def _validated_onnx_contract(
    session: Any,
    *,
    expected_imgsz: int,
    max_det: int,
    weights_path: Path | None,
    metrics_path: Path | None,
    expected_names: list[str] | None = None,
) -> tuple[str, str, int]:
    inputs = session.get_inputs()
    outputs = session.get_outputs()
    if not inputs or not outputs:
        raise _OnnxInvalidArgumentError(
            VISION_DISABLED,
            "INVALID_ARGUMENT: ONNX 模型缺少有效输入或输出节点",
            {"analysis_stage": "CONFIG_CHECK", "error_kind": "INVALID_ARGUMENT"},
        )

    input_node = inputs[0]
    output_node = outputs[0]
    in_shape = list(input_node.shape)
    out_shape = list(output_node.shape)
    expected_in = [1, 3, expected_imgsz, expected_imgsz]
    expected_out = [1, max_det, 6]

    if in_shape != expected_in or out_shape != expected_out:
        raise _OnnxInvalidArgumentError(
            VISION_DISABLED,
            (
                f"INVALID_ARGUMENT: ONNX 模型静态张量形状不匹配: "
                f"期望输入 {expected_in} / 输出 {expected_out}，"
                f"实际输入 {in_shape} / 输出 {out_shape}"
            ),
            {
                "analysis_stage": "CONFIG_CHECK",
                "error_kind": "INVALID_ARGUMENT",
                "expected_input_shape": expected_in,
                "actual_input_shape": in_shape,
                "expected_output_shape": expected_out,
                "actual_output_shape": out_shape,
            },
        )

    metadata = _load_metrics_metadata(weights_path, metrics_path=metrics_path)
    names = _onnx_class_names(session)
    if expected_names is not None and names != expected_names:
        raise _class_error(
            f"ONNX metadata names {names!r} 与 data.yaml {expected_names!r} 不一致"
        )
    if metadata is not None:
        recorded_imgsz = metadata.get("imgsz")
        if "imgsz" in metadata:
            if isinstance(recorded_imgsz, bool) or not isinstance(recorded_imgsz, int):
                raise _OnnxInvalidArgumentError(
                    VISION_DISABLED,
                    (
                        f"INVALID_ARGUMENT: metrics.json imgsz 类型非法: "
                        f"期望整数 {expected_imgsz}，实际 {recorded_imgsz!r}"
                    ),
                    {
                        "analysis_stage": "CONFIG_CHECK",
                        "error_kind": "INVALID_ARGUMENT",
                        "expected_imgsz": expected_imgsz,
                        "metrics_imgsz": str(recorded_imgsz),
                    },
                )
            if recorded_imgsz != expected_imgsz:
                raise _OnnxInvalidArgumentError(
                    VISION_DISABLED,
                    (
                        f"INVALID_ARGUMENT: metrics.json imgsz={recorded_imgsz} "
                        f"与配置 YOLO_IMG_SIZE={expected_imgsz} 不一致"
                    ),
                    {
                        "analysis_stage": "CONFIG_CHECK",
                        "error_kind": "INVALID_ARGUMENT",
                        "expected_imgsz": expected_imgsz,
                        "metrics_imgsz": recorded_imgsz,
                    },
                )
        if "names" in metadata:
            sidecar_names = validated_class_names(metadata["names"], "metrics.json")
            if names is not None and names != sidecar_names:
                raise _class_error(
                    f"ONNX metadata names {names!r} 与 metrics.json "
                    f"{sidecar_names!r} 不一致"
                )
            names = sidecar_names

    return str(input_node.name), str(output_node.name), len(names or config.RAW_CLASSES)


def validate_onnx_session(
    session: Any,
    *,
    expected_imgsz: int = config.EXPECTED_YOLO_IMG_SIZE,
    max_det: int = config.ONNX_MAX_DET,
    weights_path: Path | None = None,
    metrics_path: Path | None = None,
    expected_names: list[str] | None = None,
) -> tuple[str, str]:
    """校验 ONNX 会话张量形状和指标元数据，返回输入与输出节点名称。"""
    input_name, output_name, _ = _validated_onnx_contract(
        session,
        expected_imgsz=expected_imgsz,
        max_det=max_det,
        weights_path=weights_path,
        metrics_path=metrics_path,
        expected_names=expected_names,
    )
    return input_name, output_name
