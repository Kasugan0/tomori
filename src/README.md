# `src/` 源码目录说明

本目录为 Tomori 应用源码根目录，按后端、前端与数据库 SQL 三部分组织；详细架构、接口、数据模型与部署步骤分别由对应设计文档唯一维护，本文件仅提供目录索引与基础开发入口。

## 目录结构

```text
src/
├── backend/
│   ├── pyproject.toml        # Python 包构建、依赖分层、CLI 与检查工具配置（module-root = "."）
│   ├── uv.lock               # uv 依赖锁文件（配合 .python-version 锁定 3.12）
│   ├── alembic.ini           # Alembic 配置（script_location = %(here)s/migrations）
│   ├── migrations/           # Alembic 版本化数据库迁移脚本
│   ├── assets/demo/          # 课程作业演示用测试集实景样例图及数据集标注
│   ├── compose.yaml          # 本地容器编排入口（保持项目名 tomori 与卷身份不变）
│   ├── deploy/               # 多阶段非 root Dockerfile、Nginx 网关、建库脚本与权重挂载点
│   ├── .env.example          # 本地开发环境变量覆盖示例（注释模板，默认项由 config/application.example.yml 提供）
│   └── tomori/               # 唯一 Python 包根（tomori.*）
│       ├── main.py           # FastAPI 应用装配入口（create_app、app、lifespan 后台循环启停）
│       ├── cli.py            # 数据库迁移与演示数据初始化 CLI（tomori init-db / seed-demo）
│       ├── settings.py       # 运行时配置模型（Settings、get_settings，按 env > .env > config/*.yml 加载）
│       ├── api/              # HTTP 路由薄壳、鉴权依赖、统一错误响应与幂等控制
│       │   └── v1/           # auth / dispatches / health / master_data / operations / tickets
│       ├── services/         # 核心业务领域服务、按实体组织的状态机（state_machine/）、分级、SLA、媒体校验、演示播种与异常定义
│       ├── models/           # SQLAlchemy 2.0 ORM 数据模型定义
│       ├── schemas/          # Pydantic 请求与响应契约（auth / common / dispatch / master_data / operations / ticket）
│       ├── workers/          # 异步后台循环（notifier 通知投递、sla_scanner SLA 扫描、AI 候选超期回收与孤儿文件对账）
│       ├── db/               # ORM Base、异步会话工厂与自定义数据库类型辅助
│       └── vision/           # 进程内视觉模块（__getattr__ 延迟导出；含 dataset_prep 子包）
├── frontend/                 # Vue 3 + TypeScript + Vite + Arco Design Vue 单页应用（tomori-web）
│   ├── src/                  # api / components / features / layouts / router / shared / stores / styles / views
│   ├── index.html            # SPA 入口页
│   ├── vite.config.ts        # Vite 开发服务（/api/v1 代理）与构建配置
│   ├── package.json          # 前端依赖声明与脚本（dev / build / preview / typecheck / lint）
│   ├── pnpm-lock.yaml        # pnpm 依赖锁文件
│   ├── tsconfig.json         # TypeScript 编译选项
│   ├── eslint.config.mjs     # ESLint 规则配置
│   ├── .env.development      # 开发模式前端 Vite 变量默认值
│   └── .env.e2e              # 端到端测试模式前端 Vite 变量默认值
└── database/                 # PostgreSQL 结构导出及统一演示种子
    ├── schema.sql            # 供空库直建参考的 Alembic head DDL 导出
    └── seed.sql              # tomori init-db、seed-demo 和独立 psql 路径共用的演示数据 SQL
```

仓内与源码配合的其他顶层目录：

- [`../config/application.example.yml`](../config/application.example.yml)：结构化默认配置文件（承载本地开发数据库密码、开发占位 `JWT_SECRET_KEY` 与 `DEMO_ADMIN_PASSWORD`、`DEMO_INSPECTOR_PASSWORD`、`DEMO_TECHNICIAN_PASSWORD` 等默认项）；运行时加载优先级为 `Settings 显式参数 > 进程环境变量 > src/backend/.env > config/application.local.yml > config/application.yml > file secrets（显式启用时）> config/application.example.yml`（可通过 `TOMORI_CONFIG_DIR` 覆盖配置目录；`APP_ENV=production` 下拒绝回退读取 `application.example.yml` 中的敏感密钥与密码并拦截弱密钥）；应用运行时、`compose.yaml` 与集成测试默认凭据均从配置模板读取、不嵌入上述模板默认凭据；单元测试可保留公开占位串或弱口令负向测试样例，部分测试夹具与用例亦可使用测试专用构造密钥或口令。
- `../tests/`：单元测试（`unit/`）、集成与浏览器端到端测试（`integration/`）及测试样本（`fixtures/`）。

## 全栈体验与构建

在仓库根目录运行 `docker compose -f src/backend/compose.yaml up -d` 启动全栈；源码更新后可用 `docker compose -f src/backend/compose.yaml up -d --build` 重建镜像。环境、初始化和访问步骤见[部署与使用说明](../docs/08-部署与使用说明.md)。演示种子使用 `src/backend/assets/demo/` 中的测试集实景样例图生成模拟工单，素材来源与边界见[数据设计](../docs/05-数据设计.md#演示图片与模拟工单)。

后端 [pyproject.toml](backend/pyproject.toml) 声明 `module-root = "."`、`module-name = "tomori"`，在仓库根目录通过 `uv sync --project src/backend` 安装项目及所选依赖，服务于宿主机开发与容器构建。前端构建使用 `pnpm --dir src/frontend build`。

## 基础开发命令

完整环境准备、数据库初始化、迁移与运行验收步骤请以[部署与使用说明](../docs/08-部署与使用说明.md)为准；以下均在**仓库根目录**执行：

```bash
# 后端 Python 依赖安装（核心依赖 / 轻量 CPU 视觉推理 / 完整视觉训练与导出）
uv sync --project src/backend
uv sync --project src/backend --extra vision-runtime
uv sync --project src/backend --extra vision

# 数据库迁移与可选演示数据初始化（受 SEED_DEMO 与 APP_ENV 控制）
uv run --project src/backend tomori init-db
# 只迁移可设置 SEED_DEMO=false；开启播种时可用 --profile basic 或 --profile rich 覆盖 SEED_DEMO_PROFILE

# 对已迁移至 Alembic head 的非生产演示库单独播种，不依赖 SEED_DEMO
uv run --project src/backend tomori seed-demo --profile basic

# 前端依赖安装（pnpm）
pnpm --dir src/frontend install

# 本地启动后端与前端开发服务器（端口默认值见部署与使用说明）
uv run --project src/backend uvicorn tomori.main:app --host 127.0.0.1 --port 18141
pnpm --dir src/frontend dev

# 前端生产构建
pnpm --dir src/frontend build

# 静态检查（Python 完整检查需已安装 vision-runtime 或 vision）
uv run --project src/backend --no-sync ruff check --config src/backend/pyproject.toml src tests
uv run --project src/backend --no-sync ruff format --check --config src/backend/pyproject.toml src tests
uv run --project src/backend mypy --config-file src/backend/pyproject.toml src tests
pnpm --dir src/frontend typecheck
pnpm --dir src/frontend lint
```

## 目录约束与边界

- **单一 Python 导入路径**：后端源码统一从 `tomori.*` 导入，包根位于 `src/backend/tomori/`。
- **数据库初始化**。`tomori init-db` 先执行 Alembic 迁移，开启 `SEED_DEMO` 后使用 [seed.sql](database/seed.sql) 写入演示数据，并在场景档位发布图片。`tomori seed-demo` 单独播种，不执行迁移，也不依赖 `SEED_DEMO`；使用前须将目标库迁移至 head，生产环境拒绝运行。直接通过 `psql` 执行种子 SQL 只写数据库。Web 应用 `lifespan` 负责后台协程与连接池。源码与 Compose 部署步骤以及裸 wheel 的限制见[初始化说明](../docs/08-部署与使用说明.md#51-初始化迁移与演示种子机制)。
- **视觉依赖按需隔离**：`tomori.vision` 通过包级 `__getattr__` 与函数内按需导入隔离视觉可选依赖，未安装视觉依赖组时仍可导入核心后端模块；模型权重可放在 `src/backend/deploy/weights/`，训练报告与宿主机上传文件路径由配置决定（路径与配置见[部署与使用说明](../docs/08-部署与使用说明.md)）。
- **唯一事实来源**：端点数量、表与约束计数、状态机转移表、测试规模等可变或细粒度统计不在此目录说明中重复维护，均以对应文档为准。

## 相关文档

- [文档导航](../docs/README.md)
- [概要设计](../docs/03-概要设计.md)（系统架构、模块划分与依赖边界）
- [数据设计](../docs/05-数据设计.md)（数据模型、约束、迁移与种子口径）
- [接口设计](../docs/06-接口设计.md)（API 清单、鉴权、幂等与错误码）
- [测试说明](../docs/07-测试说明.md)（测试分层、覆盖范围与运行口径）
- [部署与使用说明](../docs/08-部署与使用说明.md)（配置、启动、迁移与运行验收）

## 诚实边界

| 已证实 | 未证实 | 未运行/未审计范围 |
|---|---|---|
| 目录树、文件存在性、Python 包根与 CLI 脚本声明（`pyproject.toml`）、前端脚本定义（`src/frontend/package.json`）、`lifespan` 零隐式种子及 `tomori.vision` 延迟导出机制均来自当前仓库源码静态核对 | 本文件所列命令在任意新克隆或特定宿主机环境下的实时执行结果与依赖安装状态 | 本文件不作为全量测试通过、数据库在线迁移或视觉推理效果的运行证明；各专项验证范围见对应主文档 |
