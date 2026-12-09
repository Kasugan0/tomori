# 测试运行指南

本目录包含 Tomori 的单元测试（`tests/unit/`）、集成测试（`tests/integration/`）和浏览器端到端测试（`tests/integration/e2e/`）。Pytest 配置位于`src/backend/pyproject.toml`（`[tool.pytest.ini_options]`：`testpaths = ["tests"]`、`pythonpath = ["."]`、`asyncio_mode = "auto"`）。

## 1. 环境准备

在仓库根目录执行：

```bash
# 安装 Python 测试依赖和完整视觉依赖（含 SciPy 求解器）
uv sync --project src/backend --extra vision

# 前端组件测试或浏览器 E2E 需要前端依赖
pnpm --dir src/frontend install

# 浏览器 E2E 需要 Chromium
uv run --project src/backend --no-sync playwright install chromium
```

| 测试层 | 必需依赖 | 是否连接数据库 |
|---|---|---|
| `tests/unit/` | `.venv`（安装 `vision` extra 以运行 SciPy 求解器用例） | 否 |
| `tests/integration/` | `.venv` + 调用方自建的专用临时 PostgreSQL | 是（数据库夹具执行时） |
| `tests/integration/e2e/` | `.venv` + 调用方自建的专用临时 PostgreSQL + `pnpm` + Playwright Chromium | 是（真实后端/前端服务） |

`vision-runtime` extra 提供推理依赖。仅安装该 extra 时，SciPy 求解器用例会跳过。[依赖定义](../src/backend/pyproject.toml#L30) · [求解器测试](unit/test_residual_vision_solver.py#L19)

## 2. 固定端口与数据库

以下 E2E 服务端口固定配置（绑定 `127.0.0.1`）；数据库地址必须显式指定，不使用固定默认端口：

| 地址与端口 | 用途 | 启动/管理方式 |
|---|---|---|
| `127.0.0.1:18142` | E2E 主后端 `uvicorn`（`YOLO_INFERENCE_MODE=auto`） | `tests/integration/e2e/conftest.py` 自动启停 |
| `127.0.0.1:15174` | E2E 主前端 `vite dev --mode e2e`（代理 `/api/v1` 至 `18142`） | `tests/integration/e2e/conftest.py` 自动启停 |
| `127.0.0.1:18143` | E2E 严格视觉降级后端 `uvicorn`（`YOLO_INFERENCE_MODE=strict_custom`，测 `503 VISION_DISABLED`） | `strict_vision_backend` fixture 按需启停 |
| `127.0.0.1:15175` | E2E 严格视觉降级前端 `vite dev --mode e2e`（代理 `/api/v1` 至 `18143`） | `strict_vision_frontend` fixture 按需启停 |

端口注意事项：

- 宿主机开发与一键 Compose 栈默认使用 `18141`（后端）/ `15173`（前端），与 E2E 专用四端口（`18142` / `15174` / `18143` / `15175`）完全隔离，互不抢占。
- E2E 守卫（`tests/integration/e2e/guard.py`）检查全部 4 个 E2E 端口未监听，并连接显式指定的数据库校验身份。

## 3. 隔离测试库、显式初始化与 TRUNCATE 警示

> **警告：测试会破坏性清空 `tomori_test` 中的全部业务表数据。**
>
> - 共享集成夹具要求显式设置 `TEST_DATABASE_URL`（库名为 `tomori_test`）、与其原文完全相同的 `TEST_DATABASE_CONFIRM_URL`、`TEST_DATABASE_DISPOSABLE=1`、`TEST_DATABASE_INSTANCE_TOKEN`。没有默认 DSN；普通 pytest 导入和收集不连接数据库，使用数据库夹具时校验并连接，再将目标写入测试进程环境。
> - 调用方必须自建、核验并独占临时实例，禁止指向含业务数据或共享环境的库。护栏要求字面回环 IP、显式端口、非空用户名；URL 禁止字面 `?`、`#`，且 `PGHOSTADDR`、`PGSERVICE`、`PGSERVICEFILE`、`PGOPTIONS` 必须为空或未设置。特殊凭据字符须正确百分号编码。
> - provisioner 在自己新建且已核验身份的临时库上，预先将 `COMMENT ON DATABASE` 的完整文本设为强随机生成的 64 位小写十六进制 token，并通过相应 `INSTANCE_TOKEN` 传入；测试不会创建或覆盖标记。护栏只读查询并核对当前库名、用户名、非空服务端地址及标记。此机制不能证明实例独占、非克隆或防恶意仿造，也不能排除连接间竞态；库名与回环地址本身不能证明资源归属。
> - 应用 Web `lifespan`（`src/backend/tomori/main.py`）保持纯净，不承担任何演示账号灌库；迁移与演示数据由一次性 CLI（`tomori init-db`，`src/backend/tomori/cli.py`）及测试夹具显式管理。
> - 数据库夹具迁移至 Alembic `head` 后，对模型元数据列出的 **19 张应用表** 执行 `TRUNCATE TABLE ... RESTART IDENTITY CASCADE`，其中包括 `operation_epoch` 与 `ticket_operation_fences`。`alembic_version` 不在清理列表中。随后在同一事务内先写入 `id=1` 和新随机 UUID 的操作纪元，再写入 3 个基础角色与 5 条 v1 `business_rules`。演示数据由对应夹具按需播种。[集成重置](integration/conftest.py#L351) · [E2E 重置](integration/e2e/conftest.py#L180)
>   - `tests/integration/conftest.py`（`asgi_app`）：用例前后均 TRUNCATE 并重建基线；当非生产环境且 `SEED_DEMO=true` 时，在独立事务中显式调用 `seed_demo_data(..., include_scenarios=False)`，以 SQL 的内部 `base` 档写入账号和基础档案，初始工单为空；
>   - `tests/integration/conftest.py`（`real_commit_session`）：用例结束后 TRUNCATE 并重建基线；
>   - `tests/integration/e2e/conftest.py`（`e2e_baseline`）：会话启动前通过子进程执行 `tomori init-db`（`SEED_DEMO=false`）、TRUNCATE 重建基线，再以 `SEED_DEMO=true` 执行同一个 `tomori init-db`；测试环境未显式指定档位时只写入基础档案；会话结束后再次 TRUNCATE 重建规则。
> - E2E 要求 `E2E_DATABASE_URL`（驱动为 `postgresql+psycopg`）、原文相同的 `E2E_CONFIRM_URL`、`E2E_DISPOSABLE=1` 和 `E2E_INSTANCE_TOKEN`；不提供默认地址，库名不能为 `tomori_dev`。E2E 夹具将同一目标传给子进程；纯 E2E 不要求 `TEST_DATABASE_*`。普通 pytest 收集不连接，但 `run_split.py` 会在收集子进程启动前验证 E2E 数据库。
> - E2E 夹具复用父级 `tests/integration/conftest.py` 提供的跨平台数据库文件锁（`integration.e2e.guard.interprocess_file_lock`），用于串行化对 `tomori_test` 的迁移与 TRUNCATE，避免并发死锁。

测试登录使用 `Settings` 中的 `DEMO_ADMIN_PASSWORD`、`DEMO_INSPECTOR_PASSWORD` 和 `DEMO_TECHNICIAN_PASSWORD`。同一份[演示 SQL](../src/database/seed.sql)在 CLI 和测试夹具中接收这些配置生成的角色口令散列。复现含图片的完整模拟工单须在专用演示库运行 `SEED_DEMO=true uv run --project src/backend tomori init-db --profile rich`；普通集成夹具使用空工单基线。[配置模板](../config/application.example.yml) · [演示场景](../docs/05-数据设计.md#演示图片与模拟工单)

## 4. 运行测试命令

### 4.1 单元测试与集成测试

```bash
# 单元测试（无需启动 PostgreSQL）
uv run --project src/backend pytest -c src/backend/pyproject.toml --rootdir=. tests/unit -q

# 非浏览器集成测试（先准备独占临时数据库并设置上述 TEST_DATABASE_* 变量）
uv run --project src/backend --no-sync pytest -c src/backend/pyproject.toml --rootdir=. tests/integration --ignore=tests/integration/e2e -q

# 指定单文件或关键字
uv run --project src/backend pytest -c src/backend/pyproject.toml --rootdir=. tests/integration/test_api_auth.py -q
uv run --project src/backend pytest -c src/backend/pyproject.toml --rootdir=. tests/integration -k "idempotent" -q

# 仅运行标注 real_commit 的集成用例
uv run --project src/backend pytest -c src/backend/pyproject.toml --rootdir=. tests/integration -m real_commit -q

# 单元 + 集成覆盖率
uv run --project src/backend --no-sync pytest -c src/backend/pyproject.toml --rootdir=. tests/unit tests/integration --ignore=tests/integration/e2e --cov --cov-config=src/backend/pyproject.toml --cov-report=term-missing

# 前端 Vitest 和 V8 覆盖率（先安装前端依赖）
pnpm --dir src/frontend test
pnpm --dir src/frontend test:cov
```

覆盖率配置必须显式传入 `--cov-config=src/backend/pyproject.toml`：后端设置 `branch = true`、`concurrency = ["greenlet"]`、全包综合门槛 90%；确保已安装项目依赖中的 `greenlet`，否则覆盖采集会失败。前端 V8 覆盖 `src/**/*.{ts,vue}`（排除声明及测试文件），行、语句、函数、分支门槛各 90%。阈值是配置要求，不代表当前工作树已达标；上述覆盖命令排除 E2E，下列迁移守卫未提供隔离容器配置时会跳过。

可选显式隔离回归测试（默认自动 `skip`）：

- `tests/integration/test_migration_table_guard_regression.py` 不使用 `tomori_test`，仅在显式提供独立临时 PostgreSQL 容器的 `MIGRATION_GUARD_DSN`、`MIGRATION_GUARD_CONTAINER_ID`、`MIGRATION_GUARD_TOKEN`（且端口非 `25432`）时执行；未设置时自动 `skip`。
- `tests/integration/test_task147_seed_sql.py` 仅在设置 `TASK147_SEED_DSN`（`127.0.0.1`、显式端口且非 `25432`、库名匹配 `task147_seed_<32 位小写十六进制>`）时执行；未设置时自动 `skip`。还须设置 `TASK147_SEED_DISPOSABLE=1`、与 DSN 原文相同的 `TASK147_SEED_CONFIRM_URL` 及 `TASK147_SEED_INSTANCE_TOKEN`，并由 provisioner 预置标记。
- `tests/integration/test_task147_migration_0005.py` 仅在设置 `TASK147_MIGRATION_OPT_IN=1` 与 `TASK147_MIGRATION_DATABASE_URL`（`postgresql+psycopg`、字面回环 IP、显式端口、库名匹配 `task147_migration_<UUID4 32 位小写十六进制>`）时执行。还须设置 `TASK147_MIGRATION_DISPOSABLE=1`、与 URL 原文相同的 `TASK147_MIGRATION_CONFIRM_URL` 及 `TASK147_MIGRATION_INSTANCE_TOKEN`，并由 provisioner 预置标记。
- [同会话建表播种与规则降级专项](integration/test_fullfix_deploy_migration_seed.py)使用 `TASK166_OPT_IN=1`。按 `active`、`inactive`、`seed` 分别准备库名为 `task166_<用途>_<UUID4 的 32 位小写十六进制>` 的独立空库；各用途使用 `TASK166_ACTIVE`、`TASK166_INACTIVE` 或 `TASK166_SEED` 前缀，设置 `_URL`、`_CONFIRM_URL`、`_DISPOSABLE=1` 和 `_INSTANCE_TOKEN`，并预置对应标记。
- [杆号迁移专项](integration/test_task184_pole_migration.py)和[完工约束迁移专项](integration/test_task184_completion_integrity.py)使用 `TASK184_MIGRATION_OPT_IN=1`、`TASK184_MIGRATION_DATABASE_URL`、`TASK184_MIGRATION_DISPOSABLE=1`、`TASK184_MIGRATION_CONFIRM_URL` 与 `TASK184_MIGRATION_INSTANCE_TOKEN`。URL 采用 `postgresql+psycopg`、字面回环 IP、显式端口，库名为 `task184_migration_<UUID4 32 位小写十六进制>`。每个迁移节点从各自已标记的专用空库开始，例如 `tests/integration/test_task184_completion_integrity.py::test_production_0010_history_roundtrip_constraints_and_lock_rollback`。该文件的业务 API 测试使用普通 `TEST_DATABASE_*` 夹具。

### 4.2 完整 E2E 测试（`tests/integration/e2e/run_split.py`）

`tests/integration/e2e/` 同时包含同步 Playwright 用例和异步 Playwright 用例。在 `pyproject.toml` 启用 `asyncio_mode = "auto"` 时，**不要直接单进程执行 `uv run --project src/backend pytest -c src/backend/pyproject.toml --rootdir=. tests/integration/e2e`**——同步 `pytest-playwright` 与异步 `pytest-asyncio` / `async_playwright()` 混跑在同一进程中会产生事件循环冲突。

先准备专用数据库和上述四个 `E2E_*` 变量。运行完整 E2E 请使用分组入口脚本，并提供一个**尚不存在的新日志目录**（脚本以 `exist_ok=False` 创建该目录）：

```bash
uv run --no-sync --project src/backend python tests/integration/e2e/run_split.py --log-dir test-results/e2e-run
```

> 若尚未同步虚拟环境，请先执行 `uv sync --project src/backend --extra vision-runtime`。

`tests/integration/e2e/run_split.py` 的执行机制：

1. **版本门禁**：要求 `pytest-asyncio == 1.5.0`（保证 `PytestAsyncioFunction` 分类判定一致）。
2. **收集与分类校验**：先验证 E2E 数据库身份，再在独立 `collect` 子进程中收集 `tests/integration/e2e`，检查 `isinstance(item, PytestAsyncioFunction)` 与 `inspect.iscoroutinefunction(inspect.unwrap(item.obj))` 是否一致；`test_seed_data_integration.py` 的用例归入 `seed`，其余按同步或异步归入 `sync`、`async`，结果写入 `<log-dir>/collection.json`。存在歧义、重复项或任一组为空时以退出码 `2` 终止。
3. **分进程隔离执行与内聚守卫**：按顺序启动 `sync`、`async`、`seed` 三个独立子进程，仅 `seed` 设置 `TOMORI_E2E_SEED_GROUP=1`。每组执行前自动调用 `integration.e2e.guard.claim_e2e(owner="e2e-<pid>")`（校验 `18142/15174/18143/15175` 全部空闲、测试库可连通查询，并原子创建 运行时租约目录）；子进程内将日志与截图目录重定向到 `<log-dir>/<group>/run` 与 `<log-dir>/<group>/artifacts`，并在收集完成后二次核对实际收集项与 `<log-dir>/<group>/manifest.json` 完全一致；每组结束后在 `finally` 中自动调用 `integration.e2e.guard.release_e2e(owner="e2e-<pid>")`。申请或释放失败会停止后续分组。收集子进程超时为 300 秒，每组为 3600 秒；异常或超时时终止进程组并等待回收。
4. **产物与退出码**：输出 `<log-dir>/collect.log`、`collection.json`、`exit-codes.json`，以及各 `<log-dir>/{sync,async,seed}/` 下的 `manifest.json`、`guard.log`、`pytest.log`、`run/`（前后端日志）与 `artifacts/`（截图）。仅当三组的 `claim`、`pytest`、`release` 状态全部为 `0` 时，脚本才返回 `0`；提前失败时后续产物可能不存在。

分组以每次收集的 node ID 和分类为准：普通同步用例进入 `sync`，异步用例进入 `async`，`test_seed_data_integration.py` 的用例进入独立 `seed`。完整清单见该次 `collection.json` 与各组 `manifest.json`，不要把历史模块数当作当前收集数。

单文件调试 E2E 时，先配置四个 `E2E_*` 变量，一次只运行同一同步或异步分类，并手工申请及释放 E2E 租约：

```bash
uv run --no-sync --project src/backend python tests/integration/e2e/guard.py claim --owner local
uv run --project src/backend pytest -c src/backend/pyproject.toml --rootdir=. tests/integration/e2e/test_role_isolation.py -q
uv run --no-sync --project src/backend python tests/integration/e2e/guard.py release --owner local
```

种子文件的单文件调试也须独占隔离测试库并申请租约；将上例 pytest 命令替换为以下命令，随后在服务退出后释放租约，即使测试失败也应释放并检查释放退出码：

```bash
TOMORI_E2E_SEED_GROUP=1 uv run --no-sync --project src/backend pytest -c src/backend/pyproject.toml --rootdir=. tests/integration/e2e/test_seed_data_integration.py -q
```

该文件执行 rich 演示播种，环境变量只用于允许该隔离分组，不能替代租约或隔离库。

## 5. 收集不等于通过

检查测试结果时请注意以下事实：

- **`--collect-only` 只验证用例发现，不代表通过**：`pytest --collect-only` 仅检查模块导入和参数化展开，不会运行断言、数据库迁移或浏览器交互。
- **被跳过的用例不计作通过**：
  - 直接执行 `uv run --project src/backend pytest -c src/backend/pyproject.toml --rootdir=. tests -q`（未显式传入 `tests/integration/e2e` 路径且未设置 `TOMORI_E2E=1`）时，`tests/integration/e2e/conftest.py` 的 `pytest_collection_modifyitems` 会将全部 E2E 用例标记为 `skip`（该钩子依据命令行参数和 `TOMORI_E2E=1` 判断，并不直接检查 运行时租约目录）。
  - 可选迁移和 SQL 种子测试在缺少各自的启用条件时跳过。启用后，缺少必要的数据库身份校验变量会失败。
  - 视觉求解器用例使用 `pytest.importorskip("scipy.optimize")`。只安装 `vision-runtime` 时请核对 SciPy 是否可用及日志中的跳过记录。[求解器测试](unit/test_residual_vision_solver.py#L19)
- **Marker 现状**：`pyproject.toml` 注册了 `real_commit`、`vision_weights`、`e2e` 三个 marker，但当前测试代码中仅 `real_commit` 有 1 处标注；`vision_weights` 与 `e2e` 均无用例标注。不要用 `-m e2e` 或 `-m vision_weights` 替代目录路径（只会收集 0 项并以退出码 `5` 退出）。
- **有效通过标准**：同时核对进程退出码为 `0` 以及实际 `passed` / `skipped` / `failed` 计数；对于 `tests/integration/e2e/run_split.py`，还应确认 `<log-dir>/exit-codes.json` 中 `sync`、`async`、`seed` 三组的 `claim`、`pytest`、`release` 均为 `0`。

## 6. E2E 内聚租约守卫 CLI（`tests/integration/e2e/guard.py`）

`tests/integration/e2e/guard.py` 提供纯 Python 标准库 + `psycopg` 的跨平台状态查询与锁管理子命令（`tests/integration/e2e/run_split.py` 亦提供等价参数 `--guard-status` / `--claim-lock` / `--release-lock`）：

```bash
uv run --no-sync --project src/backend python tests/integration/e2e/guard.py status                         # 查看租约、4 个端口状态与显式数据库身份
uv run --no-sync --project src/backend python tests/integration/e2e/guard.py claim [--owner <name>]         # 校验 4 个端口及数据库身份后获取租约
uv run --no-sync --project src/backend python tests/integration/e2e/guard.py release [--owner <name>] [--force]
                                                                          # 校验 4 个端口已停止后释放租约；异常中断残留锁可加 --force 清理
```

`status` 和 `claim` 需要上述四个 `E2E_*` 变量并连接数据库；`release` 不连接数据库。释放已有租约时，默认检查全部 4 个 E2E 端口空闲；若显式传入 `--owner` 且未使用 `--force`，还会校验 `owner.json` 中记录的属主一致。`--force` 跳过属主与端口检查，用于清理异常中断遗留的陈旧锁。

## 7. 本轮专项记录

- PostgreSQL 17 的 `0007 ↔ 0010` 迁移往返专项 `1 passed in 28.76s`，退出码 0。它检查历史数据、约束及迁移锁，目标止于 `0010`。
- 最小合成 v2 备份恢复往返及两项故障演练均有独立记录。往返核对源库及恢复库纪元，故障演练核对工具容器创建结果丢失及数据库还原失败后的处置。[故障记录](../docs/08-部署与使用说明.md#52-统一备份与恢复流程)

测试说明列出后端静态检查、单元测试、PostgreSQL 集成与前端检查的复跑命令和结果口径。完整日志及逐文件摘要保存在测试侧本地归档。本轮对浏览器 E2E 入口及夹具做了静态核对。[执行与结果记录](../docs/07-测试说明.md#3-执行与结果记录)

## 8. 测试静态样本与生成器

- 静态媒体样图与负向样本清单见 [`tests/fixtures/README.md`](fixtures/README.md)。
- 自动化测试（`unit` / `integration` / `e2e`）默认使用内存生成器构造上传载荷，而非直接读取 `tests/fixtures/`：共用生成器位于 `tests/integration/conftest.py`（`make_static_image`、`make_night_normal_lit_png`、`make_occluded_fault_png`、`make_animated_bytes`、`make_minimal_png_with_dimensions`），`tests/integration/e2e/conftest.py` 直接导入并在会话临时目录中生成 `e2e_upload_files`。
