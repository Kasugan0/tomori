# `config/` 配置目录说明

本目录用于存放项目占位配置参考模板，**不承载应用运行时实际加载的配置文件**。

## 目录内容

| 文件 | 角色与用途 | 运行时行为 |
|---|---|---|
| [`application.example.yml`](./application.example.yml) | YAML 形态的字段占位参考模板（所有值使用 `__PLACEHOLDER__` 占位），覆盖 `app`、`database`、`server`、`auth`、`upload`、`vision`、`gpu_ssh`、`log` 分组 | **应用不读取此文件**，也不读取任何名为 `application.yml` 的本地 YAML 配置文件 |

## 运行时配置真相与 `.env` 关系

- **唯一运行时加载来源**：后端配置由 `src/backend/tomori/settings.py` 中的 `Settings`（继承 Pydantic `BaseSettings`，经 `get_settings()` 惰性缓存）直接从**进程环境变量**与**当前工作目录 `.env` 文件**加载（UTF-8 编码，忽略未声明的额外变量），无自定义 YAML 配置源。
- **环境变量权威模板**：仓库根目录的 [`../.env.example`](../.env.example) 提供本地开发环境变量示例；本地真实 `.env` 文件与敏感凭据由版本控制忽略（见 [`../.gitignore`](../.gitignore)），严禁提交真实密钥或口令。
- **必填安全项**：`JWT_SECRET_KEY` 在 `Settings` 中无默认值且要求非空，缺失时应用配置初始化直接失败。
- **与 `Settings` 字段的差异边界**：`application.example.yml` 并非 `Settings` 的逐字段 1:1 映射：
  - 模板中的 `gpu_ssh.*`、`log.level` 及 `server.e2e_backend_port`、`server.e2e_frontend_port` 属于扩展或部署参考项，**未定义在 `Settings` 类中**；
  - `Settings` 与 [`../.env.example`](../.env.example) 中的 `SEED_DEMO` 与 `E2E_DATABASE_URL` 未列于 `application.example.yml`；
  - 模板注释中关于本地放于 YAML 文件的个别历史措辞不改变运行行为，应用仍仅消费环境变量与 `.env`。
- **仓库内其他 YAML 用途区分**：不加载应用配置 YAML 不代表整个仓库无任何 YAML 解析——视觉离线数据与训练工具（`tomori.vision.eda`、`tomori.vision.dataset_prep.core`、`tomori.vision.trainer`）会读取数据集 `data.yaml`，容器部署栈会消费仓库根 [`../compose.yaml`](../compose.yaml) 与部署编排文件，均与本目录及 `Settings` 运行时配置无关。

## 相关文档

- [文档导航](../docs/README.md)
- [概要设计](../docs/03-概要设计.md)
- [数据设计](../docs/05-数据设计.md)
- [接口设计](../docs/06-接口设计.md)
- [部署与使用说明](../docs/08-部署与使用说明.md)（完整环境变量说明、宿主机与容器配置步骤）
- [源码目录说明](../src/README.md)

## 诚实边界

| 已证实 | 未证实 | 未运行/未审计范围 |
|---|---|---|
| `config/` 目录清单、`application.example.yml` 字段分组与占位内容、`Settings` 仅以 `.env` 与环境变量作为配置源、以及视觉数据/容器栈 YAML 解析边界均经源码静态核对证实 | 特定部署环境中进程环境变量覆盖 `.env` 的实际生效值，以及外部部署平台注入方式 | 未启动应用进程验证运行时配置加载，未读取本地忽略的真实 `.env` 文件内容，亦未审计第三方库内部配置文件读取逻辑 |
