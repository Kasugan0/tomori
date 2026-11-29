# 测试运行指南

本目录包含 Tomori 的单元测试（`tests/unit/`）、集成测试（`tests/integration/`）和浏览器端到端测试（`tests/e2e/`）。Pytest 配置位于仓库根目录 `pyproject.toml`（`[tool.pytest.ini_options]`：`testpaths = ["tests"]`、`pythonpath = ["src/backend"]`、`asyncio_mode = "auto"`）。

## 1. 环境准备

在仓库根目录执行：

```bash
# 安装 Python 运行、测试与视觉依赖（tests/unit 会导入 cv2 / numpy）
uv sync --extra vision

# 仅运行 tests/integration 与 tests/e2e 时需要：启动本地 PostgreSQL 17（含 tomori_test）
./deploy/stack-guard.sh up

# 仅运行 tests/e2e 时额外需要：安装前端依赖与 Chromium 浏览器
pnpm --dir src/frontend install
uv run playwright install chromium
```

| 测试层 | 必需依赖 | 是否连接数据库 |
|---|---|---|
| `tests/unit/` | `.venv`（`uv sync --extra vision`） | 否（但导入 `tests/conftest.py` 时仍会校验 `TEST_DATABASE_URL` 格式） |
| `tests/integration/` | `.venv` + `tomori-postgres`（`127.0.0.1:25432/tomori_test`） | 是（真实 PostgreSQL 17） |
| `tests/e2e/` | `.venv` + `tomori-postgres` + `pnpm`（`src/frontend/node_modules`）+ Playwright Chromium | 是（真实 PostgreSQL 17 + 真实后端/前端服务） |

## 2. 固定端口与数据库

以下端口由 `compose.yaml`、`deploy/stack-guard.sh`、`tests/conftest.py` 与 `tests/e2e/conftest.py` 固定配置（均仅绑定 `127.0.0.1`）：

| 地址与端口 | 用途 | 启动/管理方式 |
|---|---|---|
| `127.0.0.1:25432` | PostgreSQL 17 容器（`tomori-postgres`，含 `tomori_dev` / `tomori_test`） | `./deploy/stack-guard.sh up` |
| `127.0.0.1:18142` | E2E 主后端 `uvicorn`（`YOLO_INFERENCE_MODE=auto`） | `tests/e2e/conftest.py` 自动启停 |
| `127.0.0.1:15174` | E2E 主前端 `vite dev --mode e2e`（代理 `/api/v1` 至 `18142`） | `tests/e2e/conftest.py` 自动启停 |
| `127.0.0.1:18143` | E2E 严格视觉降级后端 `uvicorn`（`YOLO_INFERENCE_MODE=strict_custom`，测 `503 VISION_DISABLED`） | `strict_vision_backend` fixture 按需启停 |
| `127.0.0.1:15175` | E2E 严格视觉降级前端 `vite dev --mode e2e`（代理 `/api/v1` 至 `18143`） | `strict_vision_frontend` fixture 按需启停 |

端口注意事项：

- 宿主机开发默认使用 `18141`（后端）/ `15173`（前端），本地 Compose 演示栈（`deploy/compose.local.yaml`）默认使用 `25433` / `28141` / `25173`，均与测试端口隔离；测试套件不连接 `25433`。
- `deploy/stack-guard.sh` 的 `claim-e2e` / `release-e2e` 仅校验 `18142` 与 `15174` 空闲；`18143` 与 `15175` 由 `tests/e2e/conftest.py` 在启动前自行检查占用。运行完整 E2E 前，请确认 `18142`、`15174`、`18143`、`15175` 均未监听。

## 3. 隔离测试库与 TRUNCATE 警示

> **警告：测试会破坏性清空 `tomori_test` 中的全部业务表数据。**
>
> - `tests/conftest.py` 在导入阶段即读取 `TEST_DATABASE_URL`（未设置时默认为 `127.0.0.1:25432/tomori_test`），强制要求协议为 `postgresql*` 且库名严格为 `tomori_test`（拒绝 SQLite 与 `tomori_dev`），并同步写入进程内 `DATABASE_URL` 与 `APP_ENV=test`。
> - 校验**不限制数据库主机地址**。切勿将 `TEST_DATABASE_URL` 指向任何存有业务数据或共享环境数据的 PostgreSQL 实例上的 `tomori_test` 库。
> - 运行集成测试或 E2E 测试时，夹具会自动执行 `alembic upgrade head`，并对全部 **17 张业务表** 执行 `TRUNCATE TABLE ... RESTART IDENTITY CASCADE`（仅保留 `alembic_version`，随后重建 3 条基础角色与 5 条 v1 `business_rules`，再由应用启动路径的 `seed_demo_data()` 写入演示基线）：
>   - `tests/integration/conftest.py`（`asgi_app`）：使用该夹具的用例执行前后都会 TRUNCATE 并重建基线；
>   - `tests/conftest.py`（`real_commit_session`）：用例结束后 TRUNCATE 并重建基线；
>   - `tests/e2e/conftest.py`（`e2e_baseline`）：**每次 E2E 会话启动前与结束后**都会 TRUNCATE 并重建基线。
> - `tests/e2e/conftest.py` 中的 `E2E_DATABASE_URL` 与 `SYNC_DATABASE_URL` 固定指向 `127.0.0.1:25432/tomori_test`，不随 `TEST_DATABASE_URL` 环境变量切换。
> - `tests/integration/conftest.py` 与 `tests/e2e/conftest.py` 共用文件锁 `/tmp/tomori-integration-pg.lock`（`fcntl.flock`），用于串行化对 `tomori_test` 的迁移与 TRUNCATE，避免并发死锁。

集成与 E2E 演示账号由应用启动时在 `SEED_DEMO=true` 下调用 `src/backend/tomori/services/auth.py:seed_demo_data()` 生成，测试登录凭据定义在 `tests/integration/conftest.py:DEMO_CREDENTIALS`（与 `src/database/seed.sql` 中的纯 SQL 演示口令不同）。

## 4. 运行测试命令

### 4.1 单元测试与集成测试

```bash
# 单元测试（无需启动 PostgreSQL）
uv run pytest tests/unit -q

# 集成测试（需先运行 ./deploy/stack-guard.sh up）
uv run pytest tests/integration -q

# 指定单文件或关键字
uv run pytest tests/integration/test_api_auth.py -q
uv run pytest tests/integration -k "idempotent" -q

# 仅运行标注 real_commit 的集成用例
uv run pytest tests/integration -m real_commit -q

# 单元 + 集成覆盖率
uv run pytest tests/unit tests/integration --cov=src/backend/tomori --cov-report=term-missing
```

可选迁移守卫回归测试：`tests/integration/test_migration_table_guard_regression.py` 不使用 `tomori_test`，仅在显式提供独立临时 PostgreSQL 容器的 `MIGRATION_GUARD_DSN`、`MIGRATION_GUARD_CONTAINER_ID`、`MIGRATION_GUARD_TOKEN`（且端口非 `25432`）时执行；未设置时自动 `skip`。

### 4.2 完整 E2E 测试（`tests/e2e/run_split.py`）

`tests/e2e/` 同时包含同步 Playwright 用例和异步 Playwright 用例。在 `pyproject.toml` 启用 `asyncio_mode = "auto"` 时，**不要直接单进程执行 `uv run pytest tests/e2e`**——同步 `pytest-playwright` 与异步 `pytest-asyncio` / `async_playwright()` 混跑在同一进程中会产生事件循环冲突。

运行完整 E2E 请始终使用分组入口脚本，并提供一个**尚不存在的新日志目录**（脚本以 `exist_ok=False` 创建该目录）：

```bash
uv run --no-sync python tests/e2e/run_split.py --log-dir test-results/e2e-run
```

> 若尚未同步虚拟环境，请先执行 `uv sync --extra vision`。

`tests/e2e/run_split.py` 的执行机制：

1. **版本门禁**：要求 `pytest-asyncio == 1.5.0`（保证 `PytestAsyncioFunction` 分类判定一致）。
2. **收集与分类校验**：先在独立 `collect` 子进程中收集 `tests/e2e`，同时检查 `isinstance(item, PytestAsyncioFunction)` 与 `inspect.iscoroutinefunction(inspect.unwrap(item.obj))` 是否一致，将所有用例不重不漏地分为 `sync` 和 `async` 两组并写入 `<log-dir>/collection.json`（存在歧义、重复项或任一组为空时直接以退出码 `2` 终止）。
3. **分进程隔离执行**：按顺序启动 `sync`、`async` 两个独立子进程。每组执行前自动调用 `./deploy/stack-guard.sh claim-e2e --owner e2e-<pid>`，子进程内将日志与截图目录重定向到 `<log-dir>/<group>/run` 与 `<log-dir>/<group>/artifacts`，并在收集完成后二次核对实际收集项与 `<log-dir>/<group>/manifest.json` 完全一致；每组结束后在 `finally` 中自动调用 `./deploy/stack-guard.sh release-e2e --owner e2e-<pid>`。
4. **产物与退出码**：输出 `<log-dir>/collect.log`、`collection.json`、`exit-codes.json`，以及 `<log-dir>/{sync,async}/` 下的 `manifest.json`、`guard.log`、`pytest.log`、`run/`（前后端日志）与 `artifacts/`（截图）。仅当 `sync` 与 `async` 两组的 `claim`、`pytest`、`release` 退出码全部为 `0` 时，脚本才返回 `0`。

当前 `tests/e2e/` 模块的 `sync` / `async` 分类：

| 分组 | 运行机制 | 模块清单 |
|---|---|---|
| `sync`（14 个模块） | 使用 `playwright.sync_api` 与 `pytest-playwright` 的 `page` fixture，自动截屏写入 `artifacts/` | `test_account_pagination_regression.py`、`test_ai_candidate_flow.py`、`test_asset_pagination_regression.py`、`test_auth_session_regression.py`、`test_candidate_decisions_regression.py`、`test_deep_business_flows.py`、`test_dispatch_pagination_regression.py`、`test_full_workflow.py`、`test_pagination_regression.py`、`test_reference_manual_regression.py`、`test_repair_pagination_regression.py`、`test_responsive.py`、`test_role_isolation.py`、`test_ticket_refresh_failure_regression.py` |
| `async`（12 个模块） | `async def` 由 `pytest-asyncio` 驱动，直接使用 `playwright.async_api.async_playwright()`，模块内覆写 `_artifact_capture` 为空操作避免引入同步 `page` | `test_async_cross_account_upload.py`、`test_async_session_races.py`、`test_async_ticket_races.py`、`test_cross_session_write_lock.py`、`test_dispatch_candidate_errors.py`、`test_dispatch_candidates_race.py`、`test_dispatch_selection_races.py`、`test_same_tick_auth_regression.py`、`test_ticket_candidate_errors.py`、`test_ticket_candidates_aba.py`、`test_upload_purpose_coexistence.py`、`test_upload_reload_regression.py` |

单文件调试 E2E 时，一次只能运行**同一分类**（纯 `sync` 或纯 `async`）的模块，且需手工申请并释放 E2E 租约：

```bash
./deploy/stack-guard.sh claim-e2e --owner local
uv run pytest tests/e2e/test_role_isolation.py -q
./deploy/stack-guard.sh release-e2e --owner local
```

## 5. 收集不等于通过

检查测试结果时请注意以下事实：

- **`--collect-only` 只验证用例发现，不代表通过**：`pytest --collect-only` 仅检查模块导入和参数化展开，不会运行断言、数据库迁移或浏览器交互。
- **被跳过的用例不计作通过**：
  - 直接执行 `uv run pytest tests -q`（未显式传入 `tests/e2e` 路径且未设置 `TOMORI_E2E=1`）时，`tests/e2e/conftest.py` 的 `pytest_collection_modifyitems` 会将全部 E2E 用例标记为 `skip`（该钩子依据命令行参数和 `TOMORI_E2E=1` 判断，并不检查是否持有 `claim-e2e` 锁）。
  - 执行 `uv run pytest tests/integration -q` 时，未配置独立临时容器环境变量的 `test_migration_table_guard_regression.py` 会被标记为 `skip`。
- **Marker 现状**：`pyproject.toml` 注册了 `real_commit`、`vision_weights`、`e2e` 三个 marker，但当前测试代码中仅 `real_commit` 有 1 处标注；`vision_weights` 与 `e2e` 均无用例标注。不要用 `-m e2e` 或 `-m vision_weights` 替代目录路径（只会收集 0 项并以退出码 `5` 退出）。
- **有效通过标准**：同时核对进程退出码为 `0` 以及实际 `passed` / `skipped` / `failed` 计数；对于 `tests/e2e/run_split.py`，还应确认 `<log-dir>/exit-codes.json` 中 `sync` 与 `async` 两组的 `claim`、`pytest`、`release` 均为 `0`。

## 6. `deploy/stack-guard.sh` 常用命令

脚本若检测到仓库根目录存在 `.env` 会将其作为 shell 文件加载（值需兼容 shell 语法）。

```bash
./deploy/stack-guard.sh up                            # 启动 tomori-postgres 并验证 tomori_dev 与 tomori_test 就绪
./deploy/stack-guard.sh status                        # 查看容器、数据库连通性、固定端口监听与 E2E 租约状态
./deploy/stack-guard.sh stop [--force]                # 停止 tomori-postgres 容器并保留 tomori_pgdata 卷（--force 仅跳过租约检查）
./deploy/stack-guard.sh claim-e2e [--owner <name>]    # 校验数据库健康且 18142/15174 空闲后申请独占 E2E 租约
./deploy/stack-guard.sh release-e2e [--owner <name>] [--force]
                                                      # 释放 E2E 租约；具体检查条件见下文
```

释放已有租约时，默认检查 `18142` / `15174` 空闲；只有显式提供 `--owner`、未使用 `--force` 且租约元数据存在时才比较属主（记录的属主非空且不匹配时拒绝释放）。省略 `--owner` 不检查属主。`--force` 跳过已有租约的属主与端口检查；若当前没有租约目录，命令仍检查两个端口，即使提供了 `--force`。

## 7. 测试静态样本与生成器

- 静态媒体样图与负向样本清单见 [`tests/fixtures/README.md`](fixtures/README.md)。
- 自动化测试（`unit` / `integration` / `e2e`）默认使用内存生成器构造上传载荷，而非直接读取 `tests/fixtures/`：共用生成器位于 `tests/integration/conftest.py`（`make_static_image`、`make_night_normal_lit_png`、`make_occluded_fault_png`、`make_animated_bytes`、`make_minimal_png_with_dimensions`），`tests/e2e/conftest.py` 直接导入并在会话临时目录中生成 `e2e_upload_files`。
