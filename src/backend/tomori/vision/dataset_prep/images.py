"""图像检查、文件指纹与标注坐标归一化。"""

from __future__ import annotations

import hashlib
import math
from pathlib import Path
from typing import Any


def compute_phash64(image_path: Path) -> int:
    """计算 EXIF 转正后图像 64-bit 2D-DCT 感知哈希（防 `!buf.empty()` 崩溃）."""
    cv2: Any = __import__("cv2")
    np: Any = __import__("numpy")

    raw = image_path.read_bytes()
    if len(raw) == 0:
        raise ValueError(f"空图片文件（0 字节）无法计算 pHash: {image_path}")

    buf = np.frombuffer(raw, dtype=np.uint8)
    # 使用 IMREAD_COLOR 确保 OpenCV 5 自动应用 EXIF 方向后再转灰度
    bgr = cv2.imdecode(buf, cv2.IMREAD_COLOR)
    if bgr is None or bgr.size == 0:
        raise ValueError(f"图片损坏，cv2.imdecode 返回空矩阵: {image_path}")
    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)

    resized = cv2.resize(gray, (32, 32), interpolation=cv2.INTER_AREA)
    dct = cv2.dct(np.asarray(resized, dtype=np.float32))
    low_freq = dct[:8, :8].flatten()
    # 排除 (0,0) 直流分量计算 AC 中位数，保证亮度平移不变性
    ac = low_freq[1:]
    median = float(np.median(ac))
    bits = (low_freq > median).astype(np.uint8)
    phash = 0
    for idx, bit in enumerate(bits.tolist()):
        if bit:
            phash |= 1 << idx
    return phash


def hamming_distance64(a: int, b: int) -> int:
    """计算两个 64-bit pHash 的 Hamming 距离。"""
    return (a ^ b).bit_count()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _is_lfs_pointer(path: Path) -> bool:
    try:
        if path.stat().st_size >= 512:
            return False
        return path.read_bytes()[:32].startswith(b"version https://git-lfs")
    except OSError:
        return False


def _inspect_image(path: Path) -> tuple[int, int, int, int, int]:
    """`PIL.Image.verify()` 校验图像完整性并返回
    `(raw_w, raw_h, ori, upright_w, upright_h)`.
    """
    Image: Any = __import__("PIL.Image", fromlist=["Image"])
    with Image.open(path) as probe:
        probe.verify()
    with Image.open(path) as probe2:
        raw_w, raw_h = int(probe2.size[0]), int(probe2.size[1])
        ori_raw = probe2.getexif().get(274, 1)
        ori = int(ori_raw) if ori_raw else 1
    if raw_w <= 0 or raw_h <= 0:
        raise ValueError(f"非法图像尺寸 {raw_w}x{raw_h}: {path}")
    if ori in {5, 6, 7, 8}:
        return raw_w, raw_h, ori, raw_h, raw_w
    return raw_w, raw_h, ori, raw_w, raw_h


def _transform_norm_point_for_exif(
    x: float, y: float, orientation: int
) -> tuple[float, float]:
    """将归一化坐标 `(x, y)` 从存储像素系变换至 EXIF 转正后的显示像素系."""
    if orientation == 2:
        return (1.0 - x, y)
    if orientation == 3:
        return (1.0 - x, 1.0 - y)
    if orientation == 4:
        return (x, 1.0 - y)
    if orientation == 5:
        return (y, x)
    if orientation == 6:
        return (1.0 - y, x)
    if orientation == 7:
        return (1.0 - y, 1.0 - x)
    if orientation == 8:
        return (y, 1.0 - x)
    return (x, y)


def _transform_norm_xyxy_for_exif(
    xmin: float, ymin: float, xmax: float, ymax: float, orientation: int
) -> tuple[float, float, float, float]:
    if orientation not in {2, 3, 4, 5, 6, 7, 8}:
        return xmin, ymin, xmax, ymax
    x1, y1 = _transform_norm_point_for_exif(xmin, ymin, orientation)
    x2, y2 = _transform_norm_point_for_exif(xmax, ymax, orientation)
    return min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2)


def _clip_and_validate_xyxy(
    xmin: float,
    ymin: float,
    xmax: float,
    ymax: float,
    *,
    img_w: int,
    img_h: int,
    min_box_px: float,
) -> tuple[tuple[float, float, float, float] | None, bool, bool]:
    """裁剪归一化 `[xmin, ymin, xmax, ymax]` 至 `[0, 1]` 并过滤退化框.

    返回 `(xywh_norm_or_none, was_clipped, was_degenerate)`.
    """
    if not all(math.isfinite(v) for v in (xmin, ymin, xmax, ymax)):
        return None, False, True
    if xmin > xmax:
        xmin, xmax = xmax, xmin
    if ymin > ymax:
        ymin, ymax = ymax, ymin

    clipped = xmin < 0.0 or ymin < 0.0 or xmax > 1.0 or ymax > 1.0
    c_xmin = max(0.0, min(1.0, xmin))
    c_ymin = max(0.0, min(1.0, ymin))
    c_xmax = max(0.0, min(1.0, xmax))
    c_ymax = max(0.0, min(1.0, ymax))

    bw = c_xmax - c_xmin
    bh = c_ymax - c_ymin
    if bw <= 1e-6 or bh <= 1e-6:
        return None, clipped, True
    if (bw * img_w) < min_box_px or (bh * img_h) < min_box_px:
        return None, clipped, True

    xc = 0.5 * (c_xmin + c_xmax)
    yc = 0.5 * (c_ymin + c_ymax)
    return (xc, yc, bw, bh), clipped, False


def _deterministic_hash(seed: int, key: str) -> str:
    return hashlib.sha256(f"{seed}:{key}".encode()).hexdigest()
