# 共享测试样本（`tests/fixtures/`）

本目录存放只读静态媒体样本（有效位图、边界/负向媒体文件与夜间亮灯样图），用于手工接口调试、离线视觉核验或独立复现，无需在运行前依赖 Pillow 动态生成。

> **与自动化测试的关系**：当前 `tests/unit/`、`tests/integration/`、`tests/integration/e2e/` 中的自动化测试**不直接读取本目录文件**，而是在运行时通过代码生成字节载荷——共用生成器位于 `tests/integration/conftest.py`（`make_static_image`、`make_night_normal_lit_png`、`make_occluded_fault_png`、`make_animated_bytes`、`make_minimal_png_with_dimensions`），`tests/integration/e2e/conftest.py` 复用这些函数并在会话临时目录中落盘 `e2e_upload_files`（`night_normal_lit.png`、`occluded_fault.png`、`repair_photo.jpg`、`acceptance_photo.jpg`）。本目录中的 4 个合成 PNG 文件与对应生成器保持字节级一致。

演示初始化使用[后端演示素材](../../src/backend/assets/demo/)中的原始 JPEG。`tomori init-db` 按[统一种子 SQL](../../src/database/seed.sql)的档位清单校验并发布这些图片。本目录的上传测试样本与演示工单各自维护；演示图和点位的关联、AI 候选框及置信度均为教学模拟。[演示图片与模拟工单](../../docs/05-数据设计.md#演示图片与模拟工单)

## 文件清单

### 顶层静态样本（7 个文件）

| 文件 | 大小与实测属性 | 说明与对应校验口径 |
|---|---|---|
| `valid_static.png` | `902 B`，PNG `160×160` RGB | 与 `make_static_image("PNG")` 字节一致；合法单帧静态图片正路径样本 |
| `night_normal_lit.png` | `1,415 B`，PNG `400×400` RGB | 与 `make_night_normal_lit_png()` 字节一致（暗背景 + 中央白色亮块）；基线视觉识别为夜间正常亮灯参照（`streetlight_on` → `NORMAL_LIT`，`is_fault_candidate=false`） |
| `occluded_fault.png` | `1,414 B`，PNG `400×400` RGB | 与 `make_occluded_fault_png()` 字节一致（暗背景 + 中央绿色块）；基线视觉识别为绿植遮挡故障候选（`streetlight_occluded`，`is_fault_candidate=true`） |
| `minimal_40mp.png` | `67 B`，PNG `IHDR` 声明 `8000×5000` | 仅含 `IHDR`/`IDAT`/`IEND` 的最小 PNG，与 `make_minimal_png_with_dimensions(8000, 5000)` 字节一致，恰位于 `MAX_IMAGE_PIXELS = 40,000,000` 边界（注：白名单与媒体服务拦截条件为严格大于 `> 40,000,000` 像素或单边 `> 12,000`，触发 `422 IMAGE_PIXEL_LIMIT_EXCEEDED` 的自动化测试在运行时动态生成 `8001×5000`、`8000×5001` 或 `12001×10`） |
| `corrupt_truncated.jpg` | `36 B`，`FF D8 FF E0` 头 + 零填充 | 截断损坏的 JPEG 字节，Pillow 无法识别，对应 `415 UNSUPPORTED_IMAGE_FORMAT` 负向样本 |
| `sample.svg` | `154 B`，XML/SVG 文本（`64×64`） | 非位图矢量输入；允许的静态图扩展名仅 `.jpg`/`.jpeg`/`.png`/`.webp`，对应 `415 UNSUPPORTED_IMAGE_FORMAT` 负向样本 |
| `sample.mp4` | `56 B`，MP4 `ftypmp42` + `mdat` 头 | 视频容器头样本；系统拒绝视频与实时流输入，对应 `415 MEDIA_VIDEO_STREAM_FORBIDDEN` 负向样本 |

### 夜间亮灯实拍样图（`d30_samples/`，3 组共 6 个文件）

用于离线或手工核验视觉推理在真实夜间亮灯场景下返回非故障参照（`streetlight_on` → `NORMAL_LIT`，`is_fault_candidate=false`）。配套 `.txt` 为 YOLO 格式标注，全部标注框类别均为 `0`（`streetlight_on` / `lamp_on`）。

| 图像文件 | 图像属性 | 配套标注文件 | 标注框数（均为类 `0`） |
|---|---|---|---:|
| `d30_samples/10_01453.jpg` | `105,457 B`，JPEG `1280×720` RGB | `d30_samples/10_01453.txt`（`117 B`） | 3 |
| `d30_samples/10_01606.jpg` | `92,842 B`，JPEG `1280×720` RGB | `d30_samples/10_01606.txt`（`78 B`） | 2 |
| `d30_samples/10_01751.jpg` | `66,417 B`，JPEG `1280×720` RGB | `d30_samples/10_01751.txt`（`39 B`） | 1 |

## 维护约定

- 本目录文件保持**只读**，不要在测试运行期原地修改或写入临时产物。
- 新增静态共享样本时，同步补充上表的文件大小、格式/尺寸与对应校验口径。
- 不要在本目录存放任何真实密钥、令牌或个人隐私图片。
