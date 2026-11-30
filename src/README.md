# `src/` 源码目录说明

本目录为 Tomori 应用源码根目录，按后端、前端与独立数据库脚本三层组织；详细架构、接口、数据模型与部署步骤分别由对应设计文档唯一维护，本文件仅提供目录索引与基础开发入口。

## 目录结构

```text
src/
├── backend/
│   └── tomori/               # 唯一 Python 包根（tomori.*，由仓库根 pyproject.toml 声明）
│       ├── main.py           # FastAPI 应用装配入口（create_app、app、lifespan 后台循环启停）
│       ├── cli.py            # 数据库迁移与可选演示数据初始化 CLI（tomori init-db / seed-demo）
│       ├── settings.py       # 运行时配置模型（Settings、get_settings，加载环境变量与 .env）
│       ├── api/              # HTTP 路由薄壳、鉴权依赖、统一错误响应与幂等控制
│       │   └── v1/           # auth / dispatches / health / master_data / operations / tickets
│       ├── services/         # 核心业务领域服务、集中状态机引擎、分级、SLA、媒体校验与异常定义
│       ├── models/           # SQLAlchemy 2.0 ORM 数据模型定义
│       ├── schemas/          # Pydantic 请求与响应契约（auth / common / dispatch / master_data / operations / ticket）
│       ├── workers/          # 异步后台循环（notifier 通知投递、sla_scanner SLA 扫描与 AI 候选超期回收）
│       ├── db/               # ORM Base、异步会话工厂与自定义数据库类型辅助
│       └── vision/           # 进程内视觉模块（__getattr__ 延迟导出；含 dataset_prep 子包）
├── frontend/                 # Vue 3 + TypeScript + Vite + Element Plus 单页应用（tomori-web）
│   ├── src/                  # api / components / features / layouts / router / shared / stores / styles / views
│   ├── index.html            # SPA 入口页
│   ├── vite.config.ts        # Vite 开发服务（/api/v1 代理）与构建配置
│   ├── package.json          # 前端依赖声明与脚本（dev / build / preview / typecheck / lint）
│   ├── pnpm-lock.yaml        # pnpm 依赖锁文件
│   ├── tsconfig.json         # TypeScript 编译选项
│   ├── eslint.config.mjs     # ESLint 规则配置
│   ├── .env.development      # 开发模式前端 Vite 变量默认值
│   └── .env.e2e              # 端到端测试模式前端 Vite 变量默认值
└── database/                 # 独立 PostgreSQL 直建与演示种子脚本（独立于仓库根 migrations/）
    ├── schema.sql            # 业务表、约束与索引直建 DDL
    └── seed.sql              # 本地演示种子 SQL
```

仓内与源码配合的根级已跟踪目录及清单：

- [`../pyproject.toml`](../pyproject.toml)：Python 包构建配置（`module-name = "tomori"`、`module-root = "src/backend"`）、`tomori` CLI 脚本入口、核心依赖、`vision-runtime`（轻量 CPU 视觉推理）与 `vision`（完整训练/导出）可选依赖组及检查工具配置。
- [`../alembic.ini`](../alembic.ini) 与 `../migrations/`：Alembic 数据库迁移配置与版本化迁移脚本。
- [`../.env.example`](../.env.example)：本地开发环境变量示例。
- [`../compose.yaml`](../compose.yaml) 与 `../deploy/`：本地容器栈与运维辅助脚本。
- `../tests/`：单元测试、集成测试、端到端测试及测试夹具。

## 全栈体验与构建

在仓库根目录运行 `docker compose up -d` 启动全栈；源码更新后可用 `docker compose up -d --build` 重建镜像。环境、初始化和访问步骤见[部署与使用说明](../docs/08-部署与使用说明.md)。演示种子使用真实测试集图片生成模拟工单，素材许可尚待核实，详见[数据设计](../docs/05-数据设计.md#演示图片与模拟工单)。

仓库根目录的 [pyproject.toml](../pyproject.toml) 声明 `src/backend` 为 Python 包根，`uv sync` 在仓库根目录安装项目及所选依赖；它服务于宿主机开发与容器构建，不需要在 `src/backend/` 再建构建清单。前端构建使用 `pnpm --dir src/frontend build`。

## 基础开发命令

完整环境准备、数据库初始化、迁移与运行验收步骤请以[部署与使用说明](../docs/08-部署与使用说明.md)为准；以下仅列出针对本目录源码的常用安装与本地命令：

```bash
# 后端 Python 依赖安装（核心依赖 / 轻量 CPU 视觉推理 / 完整视觉训练与导出）
uv sync
uv sync --extra vision-runtime
uv sync --extra vision

# 数据库迁移与可选演示数据初始化（受 SEED_DEMO 与 APP_ENV 控制）
uv run tomori init-db

# 前端依赖安装（pnpm）
pnpm --dir src/frontend install

# 本地启动后端与前端开发服务器（端口默认值见部署与使用说明）
uv run uvicorn tomori.main:app --host 127.0.0.1 --port 18141
pnpm --dir src/frontend dev

# 前端生产构建
pnpm --dir src/frontend build

# 静态检查（Python 与前端）
uv run ruff check src tests
uv run ruff format --check src tests
uv run mypy src/backend/tomori
pnpm --dir src/frontend typecheck
pnpm --dir src/frontend lint
```

## 目录约束与边界

- **单一 Python 导入路径**：后端源码统一从 `tomori.*` 导入，包根位于 `src/backend/tomori/`。
- **启动无隐式写入**：Web 应用 `lifespan` 仅管理后台异步扫描与通知循环，不在服务进程启动时隐式执行迁移或演示种子；数据库迁移与演示初始化统一由 `tomori init-db` / `tomori seed-demo` 显式执行。
- **视觉依赖按需隔离**：`tomori.vision` 通过包级 `__getattr__` 与函数内按需导入隔离视觉可选依赖，未安装视觉依赖组时仍可导入核心后端模块；模型权重、训练报告与上传文件等运行时产物不存放在 `src/` 下（路径与配置见[部署与使用说明](../docs/08-部署与使用说明.md)）。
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
