"""YOLO26s 远端 GPU 训练、双头离线评估与端到端 ONNX 导出流水线.

硬约束（对齐 `docs/DESIGN.md` §5.3、`docs/RUNBOOK.md` §6.4–§6.5 与 `D-06` / `D-28`）：
1. **唯一锁定底模**：`yolo26s.pt`（严禁 `n`/`m`/`l`/`x`）；
2. **唯一锁定分辨率**：`imgsz=1280`（`2×640`，对 D1 `81.86%` 的 `1280×720` 原图实现 `1.0×`
   零下采样，保留 `100%` vs `64%` 像素并将 `<16px` 小目标比例从 `14.72%` 降至 `5.81%`）；
3. **训练周期与早停**：默认 `epochs=500`、`patience=20`（`EarlyStopping` 监控纯 `mAP50-95`）；
   若远早于 `500` 轮处早停，线性 `lrf=0.01` 仍留 `70%–92%` LR、`close_mosaic=10`（需第 491 轮
   触发）与 `E2ELoss` 渐进转移不会走满，可用 `--mosaic-polish-epochs` 追加无 Mosaic 短微调。
4. **增强禁区**：`flipud=0.0`、`hsv_v <= 0.25`、`hsv_s <= 0.4`（防昼夜洗白引入标签噪声）；
5. **固定批大小**：`batch` 必填整数 `>= 1`（`RTX 4080 SUPER @ 1280` 实测 `batch=8` 峰值约
   `12 GiB`）；不再调用 `AutoBatch` 探测、不再向下取 2 的幂——显式给死、可复现；
6. **ONNX 导出与形状门禁**：`export(format="onnx", imgsz=1280, nms=False, dynamic=False,
   simplify=True)` 使用 Ultralytics 默认 opset（不写 `opset=17`），复制为 `best_e2e.onnx`，
   经 `onnxruntime.InferenceSession` 校验 `[1, 3, 1280, 1280] -> [1, 300, 6]` 后输出
   `metrics.json` 与 `SHA256SUMS`。
7. **禁止运行期自动装包 & D1 延迟导入**：`YOLO_AUTOINSTALL=False`，顶层仅导入标准库与轻量内模块。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import shutil
import sys
import tempfile
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from tomori.vision import config

# ---------------------------------------------------------------------------
# 单一事实源：D-06 / D-28 冻结超参与默认运行参数（CLI `default=` 与 `TrainConfig`
# 字段默认值均由此派生，一眼可读，不再散在 `add_argument` 里）。`model` / `project`
# 为机器特定绝对路径 → CLI `required=True`（不入 `_DEFAULTS`）。
# ---------------------------------------------------------------------------
# Ultralytics v8.4.216 ultralytics/data/utils.py IMG_FORMATS.
_TRAIN_IMAGE_SUFFIXES: Final[frozenset[str]] = frozenset(
    f".{suffix}"
    for suffix in (
        "avif",
        "bmp",
        "dng",
        "heic",
        "heif",
        "jp2",
        "jpeg",
        "jpg",
        "mpo",
        "png",
        "tif",
        "tiff",
        "webp",
    )
)

_DEFAULTS: Final[dict[str, Any]] = {
    "run_name": "streetlight_v1",
    "imgsz": config.EXPECTED_YOLO_IMG_SIZE,  # 1280 (D-28)
    "epochs": 500,
    "patience": 20,
    "batch": 8,  # RTX 4080 SUPER @ 1280 实测峰值 ~12GiB（固定，不再 AutoBatch）
    "optimizer": "auto",
    "lr0": 0.01,
    "lrf": 0.01,
    "close_mosaic": 10,
    "workers": 8,
    "flipud": 0.0,  # D-06 增强禁区（硬拦截 >0）
    "hsv_v": 0.25,  # D-06 增强禁区（硬拦截 >0.25）
    "hsv_s": 0.4,  # D-06 增强禁区（硬拦截 >0.4）
    "degrees": 5.0,
    "seed": 42,
}


@dataclass(frozen=True)
class TrainConfig:
    """远端 `yolo26s.pt @ 1280` 训练与导出配置（构造函数强制守卫项目红线）."""

    data_yaml: Path
    base_model: Path = Path("yolo26s.pt")  # CLI `--model` 必填；默认仅相对名供直接构造（D-06 兜底）
    project_dir: Path = Path("runs")  # CLI `--project` 必填；默认仅相对目录名供直接构造
    run_name: str = _DEFAULTS["run_name"]
    model_version: str = "yolo26s-streetlight-v1.0"
    imgsz: int = _DEFAULTS["imgsz"]
    epochs: int = _DEFAULTS["epochs"]
    patience: int = _DEFAULTS["patience"]
    batch: int = _DEFAULTS["batch"]  # 固定整数 >= 1，无探测、无向下取幂
    device: str = "0"
    amp: bool = True
    optimizer: str = _DEFAULTS["optimizer"]
    lr0: float = _DEFAULTS["lr0"]
    lrf: float = _DEFAULTS["lrf"]
    cos_lr: bool = False
    close_mosaic: int = _DEFAULTS["close_mosaic"]
    mosaic_polish_epochs: int = 0
    mosaic: float = 0.8
    mixup: float = 0.05
    copy_paste: float = 0.15
    flipud: float = _DEFAULTS["flipud"]
    fliplr: float = 0.5
    degrees: float = _DEFAULTS["degrees"]
    hsv_v: float = _DEFAULTS["hsv_v"]
    hsv_s: float = _DEFAULTS["hsv_s"]
    seed: int = _DEFAULTS["seed"]
    deterministic: bool = True
    workers: int = _DEFAULTS["workers"]
    exist_ok: bool = True
    dry_run: bool = False
    export_only: bool = False
    weights_override: Path | None = None

    def __post_init__(self) -> None:
        if not self.export_only and self.base_model.name != config.FALLBACK_MODEL_NAME:
            raise ValueError(
                f"D-06 硬约束：唯一允许底模为 {config.FALLBACK_MODEL_NAME}，"
                f"禁止使用 {self.base_model.name}"
            )
        if self.imgsz != config.EXPECTED_YOLO_IMG_SIZE:
            raise ValueError(
                f"D-28 硬约束：唯一允许分辨率 imgsz={config.EXPECTED_YOLO_IMG_SIZE}，"
                f"禁止使用 {self.imgsz}"
            )
        if self.flipud != 0.0:
            raise ValueError(f"增强禁区：路灯训练必须保持 flipud=0.0，收到 {self.flipud}")
        if not (0.0 <= self.hsv_v <= 0.25):
            raise ValueError(f"增强禁区：hsv_v 必须 <= 0.25（防昼夜洗白），收到 {self.hsv_v}")
        if not (0.0 <= self.hsv_s <= 0.4):
            raise ValueError(f"增强禁区：hsv_s 必须 <= 0.4（防昼夜洗白），收到 {self.hsv_s}")
        if self.batch < 1:
            raise ValueError(f"batch 必须 >= 1，收到 {self.batch}")
        if self.epochs < 1:
            raise ValueError(f"epochs 必须 >= 1，收到 {self.epochs}")
        if self.patience < 0:
            raise ValueError(f"patience 必须 >= 0，收到 {self.patience}")
        if not (0.0 < self.lrf <= 1.0):
            raise ValueError(f"lrf 必须在 (0, 1]，收到 {self.lrf}")
        if self.mosaic_polish_epochs < 0:
            raise ValueError(f"mosaic_polish_epochs 必须 >= 0，收到 {self.mosaic_polish_epochs}")


@dataclass(frozen=True)
class TrainArtifacts:
    """训练、评估、ONNX 导出与完整性文件产物路径."""

    run_dir: Path
    best_pt: Path
    best_e2e_onnx: Path
    metrics_json: Path
    sha256sums: Path
    batch: int
    val_map50: float | None
    val_map50_95: float | None
    dry_run: bool = False


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _load_yaml_dict(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise FileNotFoundError(f"data.yaml 不存在: {path}")
    yaml: Any = __import__("yaml")
    loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(loaded, dict):
        raise ValueError(f"data.yaml 顶层必须为字典: {path}")
    return loaded


def validate_data_yaml(data_yaml: Path) -> tuple[dict[str, Any], list[str], int]:
    """核验 `data.yaml` `names`/`nc` 为 `config.RAW_CLASSES` 的**前缀子集**并统计训练集图像数.

    `config.RAW_CLASSES` 是类名母集（`nc<=4` 的词汇全集）；`data.yaml` 是训练类表的
    **权威源**——`merged_v5`/`v6` `nc=4`（`RAW_CLASSES` 全保留）与 `merged_v7` `nc=3`
    （弃 `occluded`）都必须能用同一 `trainer.py`。判据：`names` 必须等于
    `RAW_CLASSES[:nc]`（前缀，不允许跳过中间类），且 `nc` 字段与 `names` 数量一致。

    Returns:
        `(parsed_data_yaml, class_names, train_count)`：`class_names` 为 `data.yaml`
        解析出的实际类表（透传给 `metrics.json`/`per_class`/`extract_det_metrics`）。
    """
    parsed = _load_yaml_dict(data_yaml)
    names_raw = parsed.get("names")
    vocab = list(config.RAW_CLASSES)
    if isinstance(names_raw, list):
        actual = [str(x) for x in names_raw]
    elif isinstance(names_raw, dict):
        try:
            indexed = {
                int(k): v
                for k, v in names_raw.items()
                if type(k) is int or (isinstance(k, str) and k.isdecimal())
            }
        except (TypeError, ValueError) as exc:
            raise ValueError(f"data.yaml names 索引无效: {data_yaml}") from exc
        if len(indexed) != len(names_raw) or set(indexed) != set(range(len(indexed))):
            raise ValueError(f"data.yaml names 索引必须从 0 连续: {data_yaml}")
        actual = [str(indexed[i]) for i in range(len(indexed))]
    else:
        raise ValueError(f"data.yaml 缺少合法 names 字段: {data_yaml}")

    if not actual or len(actual) > len(vocab) or actual != vocab[: len(actual)]:
        raise ValueError(
            f"data.yaml names 不是 config.RAW_CLASSES 的前缀子集: vocab={vocab}，实际 {actual}"
        )
    nc_val = parsed.get("nc")
    if "nc" in parsed and (type(nc_val) is not int or nc_val != len(actual)):
        raise ValueError(f"data.yaml nc={nc_val!r} 必须为与 names 数量一致的整数 {len(actual)}")

    if "train" not in parsed:
        return parsed, actual, 0

    root_str = parsed.get("path")
    base_dir = Path(root_str) if isinstance(root_str, str) else data_yaml.resolve().parent
    if not base_dir.is_absolute() and not base_dir.exists():
        utils: Any = __import__("ultralytics.utils", fromlist=["DATASETS_DIR"])
        base_dir = Path(utils.DATASETS_DIR) / base_dir
    base_dir = base_dir.resolve()
    train_spec = parsed.get("train")
    entries = train_spec if isinstance(train_spec, list) else [train_spec]
    images: list[Path] = []
    for entry in entries:
        if not isinstance(entry, str) or not entry.strip():
            raise ValueError("data.yaml train 必须是非空路径或路径列表")
        source = (base_dir / entry).resolve()
        if not source.exists() and isinstance(train_spec, str) and entry.startswith("../"):
            source = (base_dir / entry[3:]).resolve()
        if source.is_dir():
            images.extend(
                p
                for p in source.rglob("*")
                if p.is_file() and p.suffix.lower() in _TRAIN_IMAGE_SUFFIXES
            )
        elif source.is_file() and source.suffix.lower() in _TRAIN_IMAGE_SUFFIXES:
            images.append(source)
        elif source.is_file():
            for line in source.read_text(encoding="utf-8-sig").splitlines():
                if not line.strip():
                    continue
                image = source.parent / line[2:] if line.startswith("./") else Path(line)
                image = image.resolve()
                if image.suffix.lower() not in _TRAIN_IMAGE_SUFFIXES:
                    continue
                if image.is_file():
                    images.append(image)
        else:
            raise ValueError(f"train 路径不存在或类型无效: {source}")
    if not images:
        raise ValueError("训练集没有可发现的图像")
    return parsed, actual, len(images)


def extract_det_metrics(det_metrics: Any, class_names: Sequence[str]) -> dict[str, Any]:
    """按 `ultralytics==8.4.216` `DetMetrics` / `Metric` 精确字段抽取总体与逐类指标."""
    if det_metrics is None:
        return {}
    box = getattr(det_metrics, "box", None)
    if box is None:
        return {}

    per_class: dict[str, dict[str, Any]] = {
        cname: {
            "class_id": cid,
            "present_in_split": False,
            "precision": 0.0,
            "recall": 0.0,
            "f1": 0.0,
            "ap50": 0.0,
            "ap50_95": 0.0,
        }
        for cid, cname in enumerate(class_names)
    }

    ap_indices = [int(x) for x in list(getattr(box, "ap_class_index", []))]
    p_arr = list(getattr(box, "p", []))
    r_arr = list(getattr(box, "r", []))
    f1_arr = list(getattr(box, "f1", []))
    ap50_arr = list(getattr(box, "ap50", []))
    ap_arr = list(getattr(box, "ap", []))

    for pos, cls_id in enumerate(ap_indices):
        if 0 <= cls_id < len(class_names):
            cname = class_names[cls_id]
            per_class[cname] = {
                "class_id": cls_id,
                "present_in_split": True,
                "precision": round(float(p_arr[pos]), 5) if pos < len(p_arr) else 0.0,
                "recall": round(float(r_arr[pos]), 5) if pos < len(r_arr) else 0.0,
                "f1": round(float(f1_arr[pos]), 5) if pos < len(f1_arr) else 0.0,
                "ap50": round(float(ap50_arr[pos]), 5) if pos < len(ap50_arr) else 0.0,
                "ap50_95": round(float(ap_arr[pos]), 5) if pos < len(ap_arr) else 0.0,
            }

    speed_raw = getattr(det_metrics, "speed", {}) or {}
    speed_ms = {str(k): round(float(v), 3) for k, v in speed_raw.items()}
    fitness_fn = getattr(box, "fitness", None)
    fitness_val = (
        float(fitness_fn()) if callable(fitness_fn) else float(getattr(det_metrics, "fitness", 0.0))
    )

    return {
        "mAP50": round(float(box.map50), 5),
        "mAP50_95": round(float(box.map), 5),
        "mAP75": round(float(box.map75), 5),
        "mean_precision": round(float(box.mp), 5),
        "mean_recall": round(float(box.mr), 5),
        "fitness": round(fitness_val, 5),
        "speed_ms": speed_ms,
        "per_class": per_class,
    }


def _verify_exported_onnx(onnx_path: Path, expected_imgsz: int) -> dict[str, Any]:
    """用 `onnxruntime.InferenceSession` 核对 `[1, 3, imgsz, imgsz] -> [1, 300, 6]` 与元数据."""
    from tomori.vision.client import validate_onnx_session

    ort: Any = __import__("onnxruntime")
    sess = ort.InferenceSession(str(onnx_path), providers=["CPUExecutionProvider"])
    in_name, out_name = validate_onnx_session(
        sess,
        expected_imgsz=expected_imgsz,
        max_det=config.ONNX_MAX_DET,
    )
    meta_map = dict(sess.get_modelmeta().custom_metadata_map)
    return {
        "input_name": in_name,
        "output_name": out_name,
        "input_shape": list(sess.get_inputs()[0].shape),
        "output_shape": list(sess.get_outputs()[0].shape),
        "custom_metadata_map": meta_map,
    }


def _write_sha256sums(
    run_dir: Path,
    rel_targets: Sequence[str],
    *,
    staged_targets: dict[str, Path] | None = None,
    required_targets: Sequence[str] = (),
) -> Path:
    lines: list[str] = []
    for rel in rel_targets:
        target = (staged_targets or {}).get(rel, run_dir / rel)
        if not target.is_file() and rel in required_targets:
            raise FileNotFoundError(f"必要发布工件缺失: {target}")
        if target.is_file():
            lines.append(f"{_sha256_file(target)}  {rel}")
    sha_path = run_dir / "SHA256SUMS"
    with sha_path.open("x", encoding="utf-8") as stream:
        stream.write("\n".join(lines) + ("\n" if lines else ""))
    return sha_path


def _schedule_diagnostics(
    *,
    epochs: int,
    stopped_epoch_1based: int | None,
    lrf: float,
    cos_lr: bool,
    close_mosaic: int,
) -> dict[str, Any]:
    """依据 `ultralytics==8.4.216` 源码公式计算早停时的 LR/Mosaic/E2ELoss 真实状态."""
    if stopped_epoch_1based is None:
        return {}
    x = max(0, stopped_epoch_1based - 1)
    if cos_lr:
        lr_ratio = ((1.0 - math.cos(x * math.pi / max(1, epochs))) / 2.0) * (lrf - 1.0) + 1.0
    else:
        lr_ratio = max(1.0 - x / max(1, epochs), 0.0) * (1.0 - lrf) + lrf
    close_trigger_epoch = (epochs - close_mosaic + 1) if close_mosaic > 0 else None
    mosaic_closed = bool(close_mosaic > 0 and x >= (epochs - close_mosaic))
    o2m_weight = max(1.0 - x / max(epochs - 1, 1), 0.0) * (0.8 - 0.1) + 0.1
    return {
        "stopped_epoch": stopped_epoch_1based,
        "early_stopped": stopped_epoch_1based < epochs,
        "lr_remaining_ratio": round(lr_ratio, 5),
        "close_mosaic_trigger_epoch": close_trigger_epoch,
        "close_mosaic_triggered": mosaic_closed,
        "e2e_loss_o2m_weight": round(o2m_weight, 4),
        "e2e_loss_o2o_weight": round(1.0 - o2m_weight, 4),
    }


def _train_kwargs(cfg: TrainConfig, batch: int) -> dict[str, Any]:
    """抽出两次 `model.train()` 共用的关键字字典（单事实源，避免主训与精修块重复 30 行）."""
    return {
        "data": str(cfg.data_yaml.resolve()),
        "project": str(cfg.project_dir.resolve()),
        "imgsz": cfg.imgsz,
        "batch": batch,
        "device": cfg.device,
        "amp": cfg.amp,
        "optimizer": cfg.optimizer,
        "cos_lr": cfg.cos_lr,
        "close_mosaic": cfg.close_mosaic,
        "mosaic": cfg.mosaic,
        "mixup": cfg.mixup,
        "copy_paste": cfg.copy_paste,
        "flipud": cfg.flipud,
        "fliplr": cfg.fliplr,
        "degrees": cfg.degrees,
        "hsv_v": cfg.hsv_v,
        "hsv_s": cfg.hsv_s,
        "seed": cfg.seed,
        "deterministic": cfg.deterministic,
        "workers": cfg.workers,
        "exist_ok": cfg.exist_ok,
        # 早停判据头 == 部署头：`DetectionTrainer.get_validator()` 以 `copy(self.args)` 构造
        # validator，而 `BaseValidator.__call__` 内 `model.end2end = self.args.nms is False`
        # （`engine/validator.py:23`）决定 `self.validate()` 走 `one2one` 还是 `one2many`。
        # 故必须在 train 传 `nms=False`，否则 EarlyStopping 监控的是 `one2many`+外接 NMS，
        # 与 `export(..., nms=False)` 交付的 `one2one` 端到端头错位。
        "nms": False,
        "plots": True,
        "val": True,
    }


@contextmanager
def _export_scratch(weights_dir: Path) -> Iterator[str]:
    scratch = tempfile.TemporaryDirectory(prefix=".export-", dir=weights_dir)
    try:
        yield scratch.name
    except BaseException as exc:
        try:
            scratch.cleanup()
        except OSError as cleanup_error:
            exc.add_note(f"导出临时目录清理失败 {scratch.name}: {cleanup_error}")
        raise
    else:
        scratch.cleanup()


def _run_training_staged(
    cfg: TrainConfig, *, weight_inputs: Sequence[dict[str, str]] = ()
) -> TrainArtifacts:
    """在独占目录执行训练、评估、导出和清单生成。"""
    os.environ["YOLO_AUTOINSTALL"] = "False"
    # `data.yaml` 是训练类表权威源：`validate_data_yaml` 返回 `data.yaml.names`
    # （`nc=4`/`nc=3` 均合法），透传给 `metrics.json`/`per_class`/`extract_det_metrics`
    data_dict, class_names, train_count = validate_data_yaml(cfg.data_yaml)
    if not cfg.dry_run and not train_count:
        raise ValueError("真实训练或评估必须指定非空训练集")
    batch = cfg.batch  # 固定整数 batch（>= 1，经 __post_init__ 校验），不做任何探测/取幂

    if cfg.dry_run:
        run_dir = cfg.project_dir / cfg.run_name
        weights_dir = run_dir / "weights"
        return TrainArtifacts(
            run_dir=run_dir,
            best_pt=weights_dir / "best.pt",
            best_e2e_onnx=weights_dir / "best_e2e.onnx",
            metrics_json=run_dir / "metrics.json",
            sha256sums=run_dir / "SHA256SUMS",
            batch=batch,
            val_map50=None,
            val_map50_95=None,
            dry_run=True,
        )

    if cfg.export_only and cfg.weights_override is not None:
        candidate = cfg.weights_override.resolve()
        target_run = (
            candidate.parent.parent if candidate.parent.name == "weights" else candidate.parent
        )
    else:
        target_run = cfg.project_dir / cfg.run_name
    target_weights = (
        candidate.parent
        if cfg.export_only and cfg.weights_override is not None
        else target_run / "weights"
    )
    if (
        any((target_run / name).exists() for name in ("metrics.json", "SHA256SUMS"))
        or (target_weights / "best_e2e.onnx").exists()
    ):
        raise FileExistsError(f"运行目录已有发布清单，请使用新目录: {target_run}")
    if not cfg.export_only and any(
        (target_weights / name).exists() for name in ("best.pt", "last.pt")
    ):
        raise FileExistsError(f"训练目录已有权重，请使用新目录: {target_weights}")

    polish_run = cfg.project_dir / f"{cfg.run_name}_polish"
    if not cfg.export_only and cfg.mosaic_polish_epochs > 0 and polish_run.exists():
        raise FileExistsError(f"精修目录已存在，请使用新目录: {polish_run}")

    ultralytics_mod: Any = __import__("ultralytics")
    yolo_cls = ultralytics_mod.YOLO

    if cfg.export_only:
        # 仅复跑「导出 + 校验 + 清单」：--weights 指向已训练 best.pt，不重训。
        if cfg.weights_override is None or not cfg.weights_override.is_file():
            raise FileNotFoundError(
                f"--export-only 需要有效的 --weights 文件: {cfg.weights_override}"
            )
        best_pt = cfg.weights_override.resolve()
        run_dir = best_pt.parent.parent if best_pt.parent.name == "weights" else best_pt.parent
        weights_dir = best_pt.parent
        last_pt = weights_dir / "last.pt"
    else:
        if not cfg.base_model.is_file():
            raise FileNotFoundError(f"底模文件不存在: {cfg.base_model}")
        model = yolo_cls(str(cfg.base_model))
        model.train(
            name=cfg.run_name,
            epochs=cfg.epochs,
            patience=cfg.patience,
            lr0=cfg.lr0,
            lrf=cfg.lrf,
            **_train_kwargs(cfg, batch),
        )
        trainer_obj = getattr(model, "trainer", None)
        run_dir = (
            Path(trainer_obj.save_dir)
            if trainer_obj is not None and getattr(trainer_obj, "save_dir", None) is not None
            else (cfg.project_dir / cfg.run_name)
        )
        if run_dir.resolve() != target_run.resolve():
            raise ValueError(f"训练器输出目录不属于本次运行: {run_dir}")
        weights_dir = run_dir / "weights"
        best_pt = (
            Path(trainer_obj.best)
            if trainer_obj is not None and getattr(trainer_obj, "best", None) is not None
            else (weights_dir / "best.pt")
        )
        last_pt = (
            Path(trainer_obj.last)
            if trainer_obj is not None and getattr(trainer_obj, "last", None) is not None
            else (weights_dir / "last.pt")
        )
        if (
            best_pt.resolve() != (weights_dir / "best.pt").resolve()
            or last_pt.resolve() != (weights_dir / "last.pt").resolve()
        ):
            raise ValueError("训练器权重路径不属于本次运行")
        if not best_pt.is_file():
            raise FileNotFoundError(f"训练结束但未生成 best.pt: {best_pt}")
        if run_dir.is_symlink() or weights_dir.is_symlink():
            raise ValueError("训练目录不能是符号链接")
        _regular_file(best_pt)
        stopped_epoch = getattr(trainer_obj, "epoch", None)
        stopped_epoch_1based = int(stopped_epoch) + 1 if stopped_epoch is not None else None
        # 若显式开启两阶段精修且因早停未触发 close_mosaic，从 best.pt 追加无 Mosaic 微调
        if (
            cfg.mosaic_polish_epochs > 0
            and stopped_epoch_1based is not None
            and cfg.close_mosaic > 0
            and (stopped_epoch_1based - 1) < (cfg.epochs - cfg.close_mosaic)
        ):
            polish_model = yolo_cls(str(best_pt))
            # 合并去重：`_train_kwargs` 已含 `cos_lr`/`data`/`project`/`imgsz`/`batch` 等共用项，
            # 显式 polish kwargs 以 `update` 覆盖——避免 `cos_lr` 等键重复传参（`TypeError`）。
            polish_kwargs = _train_kwargs(cfg, batch)
            polish_kwargs.update(
                {
                    "name": f"{cfg.run_name}_polish",
                    "epochs": cfg.mosaic_polish_epochs,
                    "patience": 0,
                    "lr0": cfg.lr0 * 0.2,
                    "lrf": 0.05,
                    "cos_lr": False,
                    "mosaic": 0.0,
                    "mixup": 0.0,
                    "copy_paste": 0.0,
                }
            )
            polish_model.train(**polish_kwargs)
            p_trainer = getattr(polish_model, "trainer", None)
            p_best = (
                Path(p_trainer.best)
                if p_trainer is not None and getattr(p_trainer, "best", None) is not None
                else None
            )
            if p_best is not None and not p_best.resolve().is_relative_to(polish_run.resolve()):
                raise ValueError("精修权重路径不属于本次运行")
            if p_best is not None and p_best.is_file():
                # 精修产物接管部署位：pre-polish best 改名留证，
                # `weights/best.pt` 始终指向被评估/导出/记入清单的最终权重，
                # 消除 metrics.sha256 与 SHA256SUMS 同名不同实的错位
                canonical_best = weights_dir / "best.pt"
                if (
                    best_pt.resolve() == canonical_best.resolve()
                    and not (weights_dir / "best_pre_polish.pt").exists()
                ):
                    shutil.copy2(best_pt, weights_dir / "best_pre_polish.pt")
                shutil.copy2(p_best, canonical_best)
                best_pt = canonical_best
    if cfg.export_only:
        stopped_epoch_1based = None

    best_model = yolo_cls(str(best_pt))

    # --- 部署头（one2one 端到端）即早停判据头 ---
    # `EarlyStopping`（`utils/torch_utils.py:1120-1169`）监控训练内 `self.validate()` 的
    # `mAP50-95`，而该指标由 `DetectionValidator` 按 `args.nms is False` 选 `one2one` 头计算。
    # 此处独立 `val` 用同一 `nms=False`，复现与部署产物 `best_e2e.onnx` 完全相同的前向路径。
    val_e2e_raw = best_model.val(
        data=str(cfg.data_yaml.resolve()),
        imgsz=cfg.imgsz,
        split="val",
        device=cfg.device,
        nms=False,
        plots=True,
    )
    val_metrics_e2e = extract_det_metrics(val_e2e_raw, class_names)

    # --- 对照头（one2many + 外接 NMS）仅供诊断，不参与早停选择、不参与部署 ---
    val_default_raw = best_model.val(
        data=str(cfg.data_yaml.resolve()),
        imgsz=cfg.imgsz,
        split="val",
        device=cfg.device,
        nms=None,
        plots=False,
    )
    val_metrics_default = extract_det_metrics(val_default_raw, class_names)

    test_summary_default: dict[str, Any] = {}
    test_summary_e2e: dict[str, Any] = {}
    test_spec = data_dict.get("test")
    if test_spec is not None and not (
        (isinstance(test_spec, str) and test_spec.strip())
        or (
            isinstance(test_spec, list)
            and test_spec
            and all(isinstance(path, str) and path.strip() for path in test_spec)
        )
    ):
        raise ValueError("data.yaml test 必须是非空路径或路径列表")
    if test_spec:
        test_default = best_model.val(
            data=str(cfg.data_yaml.resolve()),
            imgsz=cfg.imgsz,
            split="test",
            device=cfg.device,
            nms=None,
            plots=False,
        )
        test_summary_default = extract_det_metrics(test_default, class_names)
        test_e2e = best_model.val(
            data=str(cfg.data_yaml.resolve()),
            imgsz=cfg.imgsz,
            split="test",
            device=cfg.device,
            nms=False,
            plots=False,
        )
        test_summary_e2e = extract_det_metrics(test_e2e, class_names)

    with _export_scratch(weights_dir) as stage_name:
        stage = Path(stage_name)
        # 导出端到端无 NMS ONNX（不硬写 opset=17，使用 Ultralytics 默认 opset）
        staged_pt = stage / best_pt.name
        shutil.copy2(best_pt, staged_pt)
        export_model = yolo_cls(str(staged_pt))
        exported_str = export_model.export(
            format="onnx",
            imgsz=cfg.imgsz,
            nms=False,
            dynamic=False,
            simplify=True,
        )
        exported_onnx = Path(exported_str)
        if not exported_onnx.resolve().is_relative_to(stage.resolve()):
            raise ValueError("导出器返回隔离目录之外的路径")
        if not exported_onnx.is_file():
            raise FileNotFoundError(f"ONNX 导出未生成文件: {exported_onnx}")

        best_e2e_onnx = weights_dir / "best_e2e.onnx"
        if exported_onnx.resolve() == best_e2e_onnx.resolve():
            raise ValueError("导出路径与已发布 ONNX 相同，无法在验证前保护旧产物")
        onnx_check = _verify_exported_onnx(exported_onnx, expected_imgsz=cfg.imgsz)

        prep_manifest_path = cfg.data_yaml.parent / "prep_manifest.json"
        dataset_manifest: dict[str, Any] | None = None
        if prep_manifest_path.is_file():
            try:
                dataset_manifest = json.loads(prep_manifest_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                dataset_manifest = None

        # 键名用实际文件名：export_only 的 --weights 可为任意文件名，
        # 固定写 "best.pt" 会让 metrics 哈希与清单同名不同实
        sha256_map: dict[str, str] = {
            best_pt.name: _sha256_file(best_pt),
            "best_e2e.onnx": _sha256_file(exported_onnx),
        }
        if not cfg.export_only and last_pt.is_file():
            sha256_map["last.pt"] = _sha256_file(last_pt)

        metrics_payload: dict[str, Any] = {
            "generated_at": datetime.now(tz=UTC).isoformat(),
            "model_version": cfg.model_version,
            "base_model": cfg.base_model.name,
            "weight_inputs": list(weight_inputs),
            "ultralytics_version": str(getattr(ultralytics_mod, "__version__", "unknown")),
            "imgsz": cfg.imgsz,
            "nms": False,
            "end2end": True,
            # 双头契约：显式声明「早停判据头」「部署头」「对照头」，避免再出现头错位静默失配
            "head_contract": {
                "deploy_head": "one2one_end2e",
                "deploy_nms": False,
                "early_stopping_head": "one2one_end2e",
                "early_stopping_nms": False,
                "comparison_head": "one2many_external_nms",
                "comparison_nms": None,
                "deploy_artifact": str(best_e2e_onnx.relative_to(run_dir)),
                "note": (
                    "EarlyStopping 监控训练内 validate() 的 mAP50-95；训练已传 nms=False，"
                    "故早停判据头与 best_e2e.onnx 部署头同为 one2one 端到端头。"
                ),
            },
            "names": {str(idx): cname for idx, cname in enumerate(class_names)},
            # 早停判据头 == 部署头（权威指标）
            "val_mAP50": val_metrics_e2e.get("mAP50"),
            "val_mAP50_95": val_metrics_e2e.get("mAP50_95"),
            "val_metrics_e2e_head": val_metrics_e2e,
            "val_metrics_default_head": val_metrics_default,
            "test_metrics_default_head": test_summary_default,
            "test_metrics_e2e_head": test_summary_e2e,
            "onnx_verification": onnx_check,
            "train_config": {
                "epochs": cfg.epochs,
                "patience": cfg.patience,
                "batch": batch,
                "imgsz": cfg.imgsz,
                "device": cfg.device,
                "amp": cfg.amp,
                "optimizer": cfg.optimizer,
                "lr0": cfg.lr0,
                "lrf": cfg.lrf,
                "cos_lr": cfg.cos_lr,
                "nms": False,  # 早停判据头选择：False = one2one 端到端头（== 部署头）
                "flipud": cfg.flipud,
                "fliplr": cfg.fliplr,
                "hsv_v": cfg.hsv_v,
                "hsv_s": cfg.hsv_s,
                "degrees": cfg.degrees,
                "mosaic": cfg.mosaic,
                "mixup": cfg.mixup,
                "copy_paste": cfg.copy_paste,
                "close_mosaic": cfg.close_mosaic,
                "mosaic_polish_epochs": cfg.mosaic_polish_epochs,
                "workers": cfg.workers,
                "exist_ok": cfg.exist_ok,
                "seed": cfg.seed,
                "deterministic": cfg.deterministic,
            },
            "early_stopping_diagnostics": _schedule_diagnostics(
                epochs=cfg.epochs,
                stopped_epoch_1based=stopped_epoch_1based,
                lrf=cfg.lrf,
                cos_lr=cfg.cos_lr,
                close_mosaic=cfg.close_mosaic,
            ),
            "sha256": sha256_map,
            "dataset_manifest": dataset_manifest,
            "dataset_manifest_verification": "unverified" if dataset_manifest is not None else None,
        }

        metrics_json = run_dir / "metrics.json"
        with metrics_json.open("x", encoding="utf-8") as stream:
            stream.write(json.dumps(metrics_payload, ensure_ascii=False, indent=2) + "\n")

        # 清单 = 本次运行实际评测/导出/写出的文件，按相对 run_dir 的真实路径记录；
        # last.pt、results.csv、args.yaml 是训练运行产物，export_only 不列
        sha_targets = [
            str(best_pt.relative_to(run_dir)),
            str(best_e2e_onnx.relative_to(run_dir)),
        ]
        if not cfg.export_only:
            sha_targets += ["weights/last.pt", "results.csv", "args.yaml"]
        sha_targets.append("metrics.json")
        if not cfg.export_only and (weights_dir / "best_pre_polish.pt").is_file():
            sha_targets.append("weights/best_pre_polish.pt")
        for required in (best_pt, exported_onnx, metrics_json):
            if not required.is_file():
                raise FileNotFoundError(f"必要发布工件缺失: {required}")
            _sha256_file(required)
        sha256sums = _write_sha256sums(
            run_dir,
            sha_targets,
            staged_targets={str(best_e2e_onnx.relative_to(run_dir)): exported_onnx},
            required_targets=[
                str(best_pt.relative_to(run_dir)),
                str(best_e2e_onnx.relative_to(run_dir)),
                "metrics.json",
            ],
        )
        # 同文件系统硬链接创建最终入口：目标存在时失败，不覆盖竞争者。
        os.link(exported_onnx, best_e2e_onnx)

        return TrainArtifacts(
            run_dir=run_dir,
            best_pt=best_pt,
            best_e2e_onnx=best_e2e_onnx,
            metrics_json=metrics_json,
            sha256sums=sha256sums,
            batch=batch,
            val_map50=val_metrics_e2e.get("mAP50"),
            val_map50_95=val_metrics_e2e.get("mAP50_95"),
            dry_run=False,
        )


@dataclass(frozen=True)
class PublishedArtifacts:
    run_dir: Path
    best_pt: Path
    best_e2e_onnx: Path
    metrics_json: Path
    sha256sums: Path


def _regular_file(path: Path) -> None:
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"发布文件不是普通文件: {path}")


def _resolve_bundle(project: Path, payload: object) -> PublishedArtifacts:
    if not isinstance(payload, dict) or set(payload) != {"version", "bundle"}:
        raise ValueError("发布指针格式无效")
    name = payload["bundle"]
    if type(payload["version"]) is not int or payload["version"] != 1:
        raise ValueError("发布指针版本无效")
    if not isinstance(name, str) or not _valid_name(name) or not name.startswith(".vision-bundle-"):
        raise ValueError("发布目录名称无效")
    bundle = project / name
    run = bundle / "run"
    weights = run / "weights"
    for directory in (bundle, run, weights):
        if directory.is_symlink() or not directory.is_dir():
            raise ValueError(f"发布目录无效: {directory}")
    artifacts = PublishedArtifacts(
        run_dir=run,
        best_pt=weights / "best.pt",
        best_e2e_onnx=weights / "best_e2e.onnx",
        metrics_json=run / "metrics.json",
        sha256sums=run / "SHA256SUMS",
    )
    for path in (
        artifacts.best_pt,
        artifacts.best_e2e_onnx,
        artifacts.metrics_json,
        artifacts.sha256sums,
    ):
        _regular_file(path)
    required = {"weights/best.pt", "weights/best_e2e.onnx", "metrics.json"}
    allowed = required | {
        "weights/last.pt",
        "weights/best_pre_polish.pt",
        "results.csv",
        "args.yaml",
    }
    seen: set[str] = set()
    checked = {artifacts.sha256sums: artifacts.sha256sums.stat()}
    for line in artifacts.sha256sums.read_text(encoding="utf-8").splitlines():
        digest, separator, name = line.partition("  ")
        if not separator or name not in allowed or name in seen:
            raise ValueError("发布清单包含非法或重复条目")
        target = run / name
        _regular_file(target)
        checked[target] = target.stat()
        if len(digest) != 64 or digest != _sha256_file(target):
            raise ValueError(f"发布文件摘要不匹配: {name}")
        seen.add(name)
    if not required <= seen:
        raise ValueError("发布清单缺少必要条目")
    for path, before in checked.items():
        _regular_file(path)
        after = path.stat()
        if (
            before.st_dev,
            before.st_ino,
            before.st_size,
            before.st_mtime_ns,
            before.st_ctime_ns,
        ) != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns):
            raise ValueError(f"校验期间发布文件发生变化: {path}")
    return artifacts


def _valid_name(name: str) -> bool:
    return (
        bool(name) and name not in {".", ".."} and not any(c in name for c in ("/", "\\", "\x00"))
    )


def resolve_published_artifacts(pointer: Path) -> PublishedArtifacts:
    """读取一次发布指针并验证同一批次的文件及摘要。"""
    pointer = pointer.absolute()
    _regular_file(pointer)
    payload = json.loads(pointer.read_text(encoding="utf-8"))
    return _resolve_bundle(pointer.parent, payload)


def run_training_pipeline(cfg: TrainConfig) -> TrainArtifacts:
    """在独占目录完成工作，并以不覆盖的单个入口发布。"""
    os.environ["YOLO_AUTOINSTALL"] = "False"
    if not _valid_name(cfg.run_name):
        raise ValueError("run_name 必须是单段目录名称")
    if cfg.dry_run:
        return _run_training_staged(cfg)
    data_dict, class_names, train_count = validate_data_yaml(cfg.data_yaml)
    if not train_count:
        raise ValueError("真实训练或评估必须指定非空训练集")
    del data_dict, class_names
    project = cfg.project_dir.absolute()
    pointer = project / f"{cfg.run_name}.json"
    if os.path.lexists(pointer):
        raise FileExistsError(f"运行目录已有发布清单，请使用新目录: {pointer}")
    legacy_run = project / cfg.run_name
    legacy_weights = legacy_run / "weights"
    if not cfg.export_only and (
        any((legacy_run / name).exists() for name in ("metrics.json", "SHA256SUMS"))
        or (legacy_weights / "best_e2e.onnx").exists()
    ):
        raise FileExistsError(f"运行目录已有发布清单，请使用新目录: {legacy_run}")
    if not cfg.export_only and any(
        (legacy_weights / name).exists() for name in ("best.pt", "last.pt")
    ):
        raise FileExistsError(f"训练目录已有权重，请使用新目录: {legacy_weights}")
    if not cfg.export_only and os.path.lexists(legacy_run):
        raise FileExistsError(f"运行目录已存在，请使用新名称: {legacy_run}")
    if (
        not cfg.export_only
        and cfg.mosaic_polish_epochs > 0
        and os.path.lexists(project / f"{cfg.run_name}_polish")
    ):
        raise FileExistsError(f"精修目录已存在，请使用新目录: {project / f'{cfg.run_name}_polish'}")
    if cfg.export_only:
        if cfg.weights_override is None or not cfg.weights_override.is_file():
            raise FileNotFoundError(
                f"--export-only 需要有效的 --weights 文件: {cfg.weights_override}"
            )
        _regular_file(cfg.weights_override)
    else:
        if not cfg.base_model.is_file():
            raise FileNotFoundError(f"底模文件不存在: {cfg.base_model}")
    if project.is_symlink():
        raise ValueError(f"项目目录不能是符号链接: {project}")
    project.mkdir(parents=True, exist_ok=True)
    bundle = Path(tempfile.mkdtemp(prefix=".vision-bundle-", dir=project))
    bundle_identity = bundle.lstat()
    link_attempted = False
    try:
        staged_cfg = replace(cfg, project_dir=bundle, run_name="run")
        if cfg.export_only and cfg.weights_override is not None:
            source_input = cfg.weights_override
            role = "weights_override"
            weights = bundle / "run" / "weights"
            weights.mkdir(parents=True)
            snapshot = weights / "best.pt"
            shutil.copy2(source_input, snapshot)
            staged_cfg = replace(staged_cfg, weights_override=snapshot)
        else:
            source_input = cfg.base_model
            role = "base_model"
            inputs = bundle / "inputs"
            inputs.mkdir()
            snapshot = inputs / source_input.name
            shutil.copy2(source_input, snapshot)
            staged_cfg = replace(staged_cfg, base_model=snapshot)
        weight_inputs = [
            {
                "role": role,
                "source_name": source_input.name,
                "sha256": _sha256_file(snapshot),
                "verification": "unverified",
                "verification_scope": "file_identity_only",
            }
        ]
        result = _run_training_staged(staged_cfg, weight_inputs=weight_inputs)
        payload = {"version": 1, "bundle": bundle.name}
        resolved = _resolve_bundle(project, payload)
        source = bundle / "publication.json"
        with source.open("x", encoding="utf-8") as stream:
            json.dump(payload, stream)
            stream.write("\n")
        link_attempted = True
        os.link(source, pointer)
        return replace(
            result,
            run_dir=resolved.run_dir,
            best_pt=resolved.best_pt,
            best_e2e_onnx=resolved.best_e2e_onnx,
            metrics_json=resolved.metrics_json,
            sha256sums=resolved.sha256sums,
        )
    except BaseException as exc:
        if link_attempted:
            exc.add_note(f"发布结果未知，保留本次目录供检查: {bundle}")
            raise
        try:
            parent_fd = os.open(project, os.O_RDONLY | os.O_DIRECTORY)
            try:
                current = os.stat(bundle.name, dir_fd=parent_fd, follow_symlinks=False)
                if not os.path.samestat(bundle_identity, current):
                    exc.add_note(f"目录身份已改变，未清理: {bundle}")
                elif not shutil.rmtree.avoids_symlink_attacks:
                    exc.add_note(f"平台不支持安全清理，保留目录: {bundle}")
                else:
                    shutil.rmtree(bundle.name, dir_fd=parent_fd)
            finally:
                os.close(parent_fd)
        except OSError as cleanup_error:
            exc.add_note(f"清理失败或目录已更改，保留路径 {bundle}: {cleanup_error}")
        raise


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Tomori YOLO26s@1280 远端 GPU 训练、双头验证与端到端 ONNX 导出 CLI"
    )
    parser.add_argument("--data", type=Path, required=True, help="数据集 data.yaml 路径")
    parser.add_argument(
        "--model",
        type=Path,
        required=True,
        help="唯一允许 yolo26s.pt 的权重路径（机器特定路径，必填）",
    )
    parser.add_argument(
        "--project",
        type=Path,
        required=True,
        help="训练输出根目录（机器特定路径，必填）",
    )
    parser.add_argument("--name", default=_DEFAULTS["run_name"])
    parser.add_argument("--model-version", default="yolo26s-streetlight-v1.0")
    parser.add_argument("--imgsz", type=int, default=_DEFAULTS["imgsz"])
    parser.add_argument("--epochs", type=int, default=_DEFAULTS["epochs"])
    parser.add_argument("--patience", type=int, default=_DEFAULTS["patience"])
    parser.add_argument(
        "--batch",
        type=int,
        default=_DEFAULTS["batch"],
        help="固定整数 batch >= 1（不探测、不向下取 2 的幂）",
    )
    parser.add_argument("--device", default="0")
    parser.add_argument("--optimizer", default=_DEFAULTS["optimizer"])
    parser.add_argument("--lr0", type=float, default=_DEFAULTS["lr0"])
    parser.add_argument("--lrf", type=float, default=_DEFAULTS["lrf"])
    parser.add_argument("--cos-lr", action="store_true")
    parser.add_argument("--close-mosaic", type=int, default=_DEFAULTS["close_mosaic"])
    parser.add_argument("--mosaic-polish-epochs", type=int, default=0)
    parser.add_argument("--workers", type=int, default=_DEFAULTS["workers"])
    parser.add_argument("--flipud", type=float, default=_DEFAULTS["flipud"])
    parser.add_argument("--hsv-v", type=float, default=_DEFAULTS["hsv_v"])
    parser.add_argument("--hsv-s", type=float, default=_DEFAULTS["hsv_s"])
    parser.add_argument("--degrees", type=float, default=_DEFAULTS["degrees"])
    parser.add_argument("--seed", type=int, default=_DEFAULTS["seed"])
    parser.add_argument("--no-amp", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--export-only", action="store_true")
    parser.add_argument(
        "--weights", type=Path, default=None, help="--export-only 时的 best.pt 路径"
    )
    args = parser.parse_args(list(argv) if argv is not None else None)

    cfg = TrainConfig(
        data_yaml=args.data,
        base_model=args.model,
        project_dir=args.project,
        run_name=args.name,
        model_version=args.model_version,
        imgsz=args.imgsz,
        epochs=args.epochs,
        patience=args.patience,
        batch=args.batch,
        device=args.device,
        amp=not args.no_amp,
        optimizer=args.optimizer,
        lr0=args.lr0,
        lrf=args.lrf,
        cos_lr=args.cos_lr,
        close_mosaic=args.close_mosaic,
        mosaic_polish_epochs=args.mosaic_polish_epochs,
        workers=args.workers,
        flipud=args.flipud,
        hsv_v=args.hsv_v,
        hsv_s=args.hsv_s,
        degrees=args.degrees,
        seed=args.seed,
        dry_run=args.dry_run,
        export_only=args.export_only,
        weights_override=args.weights,
    )
    artifacts = run_training_pipeline(cfg)
    payload = {k: (str(v) if isinstance(v, Path) else v) for k, v in asdict(artifacts).items()}
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
