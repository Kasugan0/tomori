# 测试运行指南

本目录包含 Tomori 的单元测试（`tests/unit/`）、集成测试（`tests/integration/`）和浏览器端到端测试（`tests/integration/e2e/`）。Pytest 配置位于`src/backend/pyproject.toml`（`[tool.pytest.ini_options]`：`testpaths = ["tests"]`、`pythonpath = ["."]`、`asyncio_mode = "auto"`）。

## 1. 环境准备

在仓库根目录执行：

```bash
# 安装 Python 运行、测试与视觉依赖（tests/unit 会导入 cv2 / numpy）
uv sync --project src/backend --extra vision-runtime

# 仅运行 tests/integration 与 tests/integration/e2e 时需要：启动本地 PostgreSQL 17（含 tomori_dev 与 tomori_test）
# 也可直接与整栈 `docker compose -f src/backend/compose.yaml up -d` 共享 127.0.0.1:25432 上的独立 tomori_test 库
docker compose -f src/backend/compose.yaml up -d --wait db

# 仅运行 tests/integration/e2e 时额外需要：安装前端依赖与 Chromium 浏览器
pnpm --dir src/frontend install
uv run --project src/backend playwright install chromium
```

| 测试层 | 必需依赖 | 是否连接数据库 |
|---|---|---|
| `tests/unit/` | `.venv`（`uv sync --project src/backend --extra vision-runtime`） | 否（但加载 `tests/unit/conftest.py` 时仍会校验 `TEST_DATABASE_URL` 格式） |
| `tests/integration/` | `.venv` + Compose `db`（`127.0.0.1:25432/tomori_test`） | 是（真实 PostgreSQL 17） |
| `tests/integration/e2e/` | `.venv` + Compose `db` + `pnpm`（`src/frontend/node_modules`）+ Playwright Chromium | 是（真实 PostgreSQL 17 + 真实后端/前端服务） |

## 2. 固定端口与数据库

以下端口由 `src/backend/compose.yaml`、`tests/integration/conftest.py`、`tests/integration/e2e/guard.py` 与 `tests/integration/e2e/conftest.py` 固定配置（均仅绑定 `127.0.0.1`）：

| 地址与端口 | 用途 | 启动/管理方式 |
|---|---|---|
| `127.0.0.1:25432` | PostgreSQL 17 容器（Compose `db`，初始化脚本自动建好 `tomori_dev` / `tomori_test`） | `docker compose -f src/backend/compose.yaml up -d --wait db`（或 `docker compose -f src/backend/compose.yaml up -d`） |
| `127.0.0.1:18142` | E2E 主后端 `uvicorn`（`YOLO_INFERENCE_MODE=auto`） | `tests/integration/e2e/conftest.py` 自动启停 |
| `127.0.0.1:15174` | E2E 主前端 `vite dev --mode e2e`（代理 `/api/v1` 至 `18142`） | `tests/integration/e2e/conftest.py` 自动启停 |
| `127.0.0.1:18143` | E2E 严格视觉降级后端 `uvicorn`（`YOLO_INFERENCE_MODE=strict_custom`，测 `503 VISION_DISABLED`） | `strict_vision_backend` fixture 按需启停 |
| `127.0.0.1:15175` | E2E 严格视觉降级前端 `vite dev --mode e2e`（代理 `/api/v1` 至 `18143`） | `strict_vision_frontend` fixture 按需启停 |

端口注意事项：

- 宿主机开发与一键 Compose 栈默认使用 `18141`（后端）/ `15173`（前端），与 E2E 专用四端口（`18142` / `15174` / `18143` / `15175`）完全隔离，互不抢占。
- E2E 内置纯 Python 跨平台守卫（`tests/integration/e2e/guard.py`）在获取租约前一次性检查全部 4 个 E2E 端口（`18142`、`15174`、`18143`、`15175`）未监听，并实连校验 `tomori_test` 可查询。

## 3. 隔离测试库、显式初始化与 TRUNCATE 警示

> **警告：测试会破坏性清空 `tomori_test` 中的全部业务表数据。**
>
> - `tests/integration/conftest.py` 导入时优先读取进程环境变量 `TEST_DATABASE_URL`；未设置时使用 E2E 守卫从 `config/application.example.yml` 直接读取数据库用户名和口令、拼装的本地默认连接（`127.0.0.1:25432/tomori_test`），该默认连接不遵循 `Settings` 的配置覆盖链。夹具强制要求协议为 `postgresql*` 且库名严格为 `tomori_test`（拒绝 SQLite 与 `tomori_dev`），并将结果写入进程内 `DATABASE_URL`、`TEST_DATABASE_URL` 与 `APP_ENV=test`。
> - 校验**不限制数据库主机地址**。切勿将 `TEST_DATABASE_URL` 指向任何存有业务数据或共享环境数据的 PostgreSQL 实例上的 `tomori_test` 库。
> - 应用 Web `lifespan`（`src/backend/tomori/main.py`）保持纯净，不承担任何演示账号灌库；迁移与演示数据由一次性 CLI（`tomori init-db` / `tomori seed-demo`，`src/backend/tomori/cli.py`）及测试夹具显式管理。
> - 运行集成测试或 E2E 测试时，夹具会自动确保迁移至 `head`，并对全部 **17 张业务表** 执行 `TRUNCATE TABLE ... RESTART IDENTITY CASCADE`（仅保留 `alembic_version`，随后重建 3 条基础角色与 5 条 v1 `business_rules`，再按需写入演示基线）：
>   - `tests/integration/conftest.py`（`asgi_app`）：用例前后均 TRUNCATE 并重建基线；当非生产环境且 `SEED_DEMO=true` 时，在独立事务中显式调用 `seed_demo_data()` 提交演示基线；
>   - `tests/integration/conftest.py`（`real_commit_session`）：用例结束后 TRUNCATE 并重建基线；
>   - `tests/integration/e2e/conftest.py`（`e2e_baseline`）：会话启动前通过子进程执行 `tomori init-db`（`SEED_DEMO=false`）、TRUNCATE 重建规则并显式执行 `tomori seed-demo`；会话结束后再次 TRUNCATE 重建规则。
> - `tests/integration/e2e/conftest.py` 的 `E2E_DATABASE_URL` 与 `SYNC_DATABASE_URL` 取自守卫构造的本地默认连接，固定指向 `127.0.0.1:25432/tomori_test`，用户名和口令取自 `config/application.example.yml`，不随 `TEST_DATABASE_URL` 或其他配置覆盖切换。
> - E2E 夹具复用父级 `tests/integration/conftest.py` 提供的跨平台文件锁 `/tmp/tomori-integration-pg.lock`（`integration.e2e.guard.interprocess_file_lock`），用于串行化对 `tomori_test` 的迁移与 TRUNCATE，避免并发死锁。

测试默认登录凭据由 `tests/integration/conftest.py` 从 `Settings` 动态读取（`DEMO_ADMIN_PASSWORD`、`DEMO_INSPECTOR_PASSWORD`、`DEMO_TECHNICIAN_PASSWORD` 与本地开发数据库口令统一在顶层默认配置文件 [`config/application.example.yml`](../config/application.example.yml) 声明；应用运行时与集成测试默认凭据均从配置模板读取，不嵌入这些模板默认凭据；单元测试可保留公开占位串或弱口令作为负向拒绝样例，部分集成夹具与用例亦使用独立于模板的测试专用构造密钥或口令；与 `src/backend/tomori/services/auth.py:seed_demo_data()` 一致，不同于 `src/database/seed.sql` 中的纯 SQL 演示口令）。

## 4. 运行测试命令

### 4.1 单元测试与集成测试

```bash
# 单元测试（无需启动 PostgreSQL）
uv run --project src/backend pytest -c src/backend/pyproject.toml --rootdir=. tests/unit -q

# 集成测试（需先运行 docker compose -f src/backend/compose.yaml up -d --wait db）
uv run --project src/backend pytest -c src/backend/pyproject.toml --rootdir=. tests/integration -q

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
- `tests/integration/test_task147_seed_sql.py` 仅在设置 `TASK147_SEED_DSN`（`127.0.0.1`、端口非 `25432`、库名匹配 `task147_seed_<32 位小写十六进制>`）时执行；未设置时自动 `skip`。
- `tests/integration/test_task147_migration_0005.py` 仅在设置 `TASK147_MIGRATION_OPT_IN=1` 与 `TASK147_MIGRATION_DATABASE_URL`（`postgresql+psycopg`、回环 IP、库名匹配 `task147_migration_<UUID4 32 位小写十六进制>`）时执行；未设置时自动 `skip`。

### 4.2 完整 E2E 测试（`tests/integration/e2e/run_split.py`）

`tests/integration/e2e/` 同时包含同步 Playwright 用例和异步 Playwright 用例。在 `pyproject.toml` 启用 `asyncio_mode = "auto"` 时，**不要直接单进程执行 `uv run --project src/backend pytest -c src/backend/pyproject.toml --rootdir=. tests/integration/e2e`**——同步 `pytest-playwright` 与异步 `pytest-asyncio` / `async_playwright()` 混跑在同一进程中会产生事件循环冲突。

运行完整 E2E 请始终使用分组入口脚本，并提供一个**尚不存在的新日志目录**（脚本以 `exist_ok=False` 创建该目录）：

```bash
uv run --no-sync --project src/backend python tests/integration/e2e/run_split.py --log-dir test-results/e2e-run
```

> 若尚未同步虚拟环境，请先执行 `uv sync --project src/backend --extra vision-runtime`。

`tests/integration/e2e/run_split.py` 的执行机制：

1. **版本门禁**：要求 `pytest-asyncio == 1.5.0`（保证 `PytestAsyncioFunction` 分类判定一致）。
2. **收集与分类校验**：先在独立 `collect` 子进程中收集 `tests/integration/e2e`，同时检查 `isinstance(item, PytestAsyncioFunction)` 与 `inspect.iscoroutinefunction(inspect.unwrap(item.obj))` 是否一致，将所有用例不重不漏地分为 `sync` 和 `async` 两组并写入 `<log-dir>/collection.json`（存在歧义、重复项或任一组为空时直接以退出码 `2` 终止）。
3. **分进程隔离执行与内聚守卫**：按顺序启动 `sync`、`async` 两个独立子进程。每组执行前自动调用 `integration.e2e.guard.claim_e2e(owner="e2e-<pid>")`（校验 `18142/15174/18143/15175` 全部空闲、`tomori_test` 可连通查询，并原子创建 `.team/runtime/e2e.lock`）；子进程内将日志与截图目录重定向到 `<log-dir>/<group>/run` 与 `<log-dir>/<group>/artifacts`，并在收集完成后二次核对实际收集项与 `<log-dir>/<group>/manifest.json` 完全一致；每组结束后在 `finally` 中自动调用 `integration.e2e.guard.release_e2e(owner="e2e-<pid>")`。
4. **产物与退出码**：输出 `<log-dir>/collect.log`、`collection.json`、`exit-codes.json`，以及 `<log-dir>/{sync,async}/` 下的 `manifest.json`、`guard.log`、`pytest.log`、`run/`（前后端日志）与 `artifacts/`（截图）。仅当 `sync` 与 `async` 两组的 `claim`、`pytest`、`release` 退出码全部为 `0` 时，脚本才返回 `0`。

当前 `tests/integration/e2e/` 模块的 `sync` / `async` 分类：

| 分组 | 运行机制 | 模块清单 |
|---|---|---|
| `sync`（14 个模块） | 使用 `playwright.sync_api` 与 `pytest-playwright` 的 `page` fixture，自动截屏写入 `artifacts/` | `test_account_pagination_regression.py`、`test_ai_candidate_flow.py`、`test_asset_pagination_regression.py`、`test_auth_session_regression.py`、`test_candidate_decisions_regression.py`、`test_deep_business_flows.py`、`test_dispatch_pagination_regression.py`、`test_full_workflow.py`、`test_pagination_regression.py`、`test_reference_manual_regression.py`、`test_repair_pagination_regression.py`、`test_responsive.py`、`test_role_isolation.py`、`test_ticket_refresh_failure_regression.py` |
| `async`（12 个模块） | `async def` 由 `pytest-asyncio` 驱动，直接使用 `playwright.async_api.async_playwright()`，模块内覆写 `_artifact_capture` 为空操作避免引入同步 `page` | `test_async_cross_account_upload.py`、`test_async_session_races.py`、`test_async_ticket_races.py`、`test_cross_session_write_lock.py`、`test_dispatch_candidate_errors.py`、`test_dispatch_candidates_race.py`、`test_dispatch_selection_races.py`、`test_same_tick_auth_regression.py`、`test_ticket_candidate_errors.py`、`test_ticket_candidates_aba.py`、`test_upload_purpose_coexistence.py`、`test_upload_reload_regression.py` |

单文件调试 E2E 时，一次只能运行**同一分类**（纯 `sync` 或纯 `async`）的模块，且可手工申请并释放 E2E 租约：

```bash
uv run --no-sync --project src/backend python tests/integration/e2e/guard.py claim --owner local
uv run --project src/backend pytest -c src/backend/pyproject.toml --rootdir=. tests/integration/e2e/test_role_isolation.py -q
uv run --no-sync --project src/backend python tests/integration/e2e/guard.py release --owner local
```

## 5. 收集不等于通过

检查测试结果时请注意以下事实：

- **`--collect-only` 只验证用例发现，不代表通过**：`pytest --collect-only` 仅检查模块导入和参数化展开，不会运行断言、数据库迁移或浏览器交互。
- **被跳过的用例不计作通过**：
  - 直接执行 `uv run --project src/backend pytest -c src/backend/pyproject.toml --rootdir=. tests -q`（未显式传入 `tests/integration/e2e` 路径且未设置 `TOMORI_E2E=1`）时，`tests/integration/e2e/conftest.py` 的 `pytest_collection_modifyitems` 会将全部 E2E 用例标记为 `skip`（该钩子依据命令行参数和 `TOMORI_E2E=1` 判断，并不直接检查 `.team/runtime/e2e.lock`）。
  - 执行 `uv run --project src/backend pytest -c src/backend/pyproject.toml --rootdir=. tests/integration -q` 时，未配置各自隔离环境变量的 `test_migration_table_guard_regression.py`、`test_task147_seed_sql.py` 与 `test_task147_migration_0005.py` 会被标记为 `skip`。
- **Marker 现状**：`pyproject.toml` 注册了 `real_commit`、`vision_weights`、`e2e` 三个 marker，但当前测试代码中仅 `real_commit` 有 1 处标注；`vision_weights` 与 `e2e` 均无用例标注。不要用 `-m e2e` 或 `-m vision_weights` 替代目录路径（只会收集 0 项并以退出码 `5` 退出）。
- **有效通过标准**：同时核对进程退出码为 `0` 以及实际 `passed` / `skipped` / `failed` 计数；对于 `tests/integration/e2e/run_split.py`，还应确认 `<log-dir>/exit-codes.json` 中 `sync` 与 `async` 两组的 `claim`、`pytest`、`release` 均为 `0`。

## 6. E2E 内聚租约守卫 CLI（`tests/integration/e2e/guard.py`）

`tests/integration/e2e/guard.py` 提供纯 Python 标准库 + `psycopg` 的跨平台状态查询与锁管理子命令（`tests/integration/e2e/run_split.py` 亦提供等价参数 `--guard-status` / `--claim-lock` / `--release-lock`）：

```bash
uv run --no-sync --project src/backend python tests/integration/e2e/guard.py status                         # 查看租约元数据、4 个 E2E 端口状态与 tomori_test 连通性
uv run --no-sync --project src/backend python tests/integration/e2e/guard.py claim [--owner <name>]         # 校验 18142/15174/18143/15175 空闲且 tomori_test 就绪后获取租约
uv run --no-sync --project src/backend python tests/integration/e2e/guard.py release [--owner <name>] [--force]
                                                                          # 校验 4 个端口已停止后释放租约；异常中断残留锁可加 --force 清理
```

释放已有租约（`.team/runtime/e2e.lock`）时，默认检查全部 4 个 E2E 端口空闲；若显式传入 `--owner` 且未使用 `--force`，还会校验 `owner.json` 中记录的属主一致。`--force` 跳过属主与端口检查，用于清理异常中断遗留的陈旧锁。

## 7. 测试静态样本与生成器

- 静态媒体样图与负向样本清单见 [`tests/fixtures/README.md`](fixtures/README.md)。
- 自动化测试（`unit` / `integration` / `e2e`）默认使用内存生成器构造上传载荷，而非直接读取 `tests/fixtures/`：共用生成器位于 `tests/integration/conftest.py`（`make_static_image`、`make_night_normal_lit_png`、`make_occluded_fault_png`、`make_animated_bytes`、`make_minimal_png_with_dimensions`），`tests/integration/e2e/conftest.py` 直接导入并在会话临时目录中生成 `e2e_upload_files`。
