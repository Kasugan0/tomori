# Tomori 公共照明故障工单系统

Tomori 为公共照明巡查、维修与验收提供一套工单流程。巡查员报告故障，管理员分级派工，维修员完成现场处理，再由巡查员验收；需要返修或人工复核的工单继续流转。静态图片识别提供辅助候选，最终判断由人作出。

![系统架构](docs/images/architecture.svg)

## 快速体验

本机仅需安装 Docker 和 Compose 插件（无需预先创建 `.env` 或运行额外初始化脚本）。在仓库根目录执行：

```bash
docker compose -f src/backend/compose.yaml up -d
```

服务就绪后访问 `http://127.0.0.1:15173/login`，在线接口文档可直接经统一入口访问 `http://127.0.0.1:15173/api/docs`（如需等待全部健康检查完成再返回，可执行 `docker compose -f src/backend/compose.yaml up -d --wait`；首次构建需下载基础镜像与依赖，耗时取决于网络）。Compose 的 `init` 服务运行 `tomori init-db`，先执行 Alembic 迁移，再按默认开启的 `SEED_DEMO` 执行 [seed.sql](src/database/seed.sql) 并发布演示图片。工单与图片的关联为模拟，初始化期间无需运行模型。素材来源与复用条件见[数据设计](docs/05-数据设计.md#4-迁移与演示数据初始化)。完整的演示账号、宿主机开发方式、自定义 ONNX 权重热挂载、端口自定义、停止及数据保留方法见 [部署与使用说明](docs/08-部署与使用说明.md)。这套配置面向本机演示与开发，不是生产部署方案。

新库默认使用 `rich` 档，创建 14 张演示工单、15 条证据并发布 8 张图片。设置 `SEED_DEMO_PROFILE=basic` 可创建 7 张工单、5 条证据并发布 3 张图片。已有同名记录缺少来源标记时，播种会拒绝复用。档位、旧库及图片发布条件见[初始化说明](docs/08-部署与使用说明.md#51-初始化迁移与演示种子机制)。隔离备份恢复及人工切换步骤见[部署与使用说明](docs/08-部署与使用说明.md#52-统一备份与恢复流程)。测试入口见[测试运行指南](tests/README.md)，验证结果见[测试说明](docs/07-测试说明.md#3-执行与结果记录)。

默认配置由顶层 [config/application.example.yml](config/application.example.yml) 提供，运行时按 `Settings 显式参数 > 进程环境变量 > src/backend/.env > config/application.local.yml > config/application.yml > file secrets（显式启用时）> config/application.example.yml` 依次覆盖（配置目录可通过 `TOMORI_CONFIG_DIR` 指定，宿主机环境变量覆盖参考 [src/backend/.env.example](src/backend/.env.example)）。Compose 的 `init` 默认注入 `SEED_DEMO=true`；生产环境须通过 Compose 环境显式设置 `SEED_DEMO=false`，仅在 YAML 中设置不足以覆盖该值。内置数据库模式只接受与 `db:5432` 及 `TOMORI_PG_*` 一致的连接串，不支持直接切换外部 DSN。初始演示口令（`DEMO_ADMIN_PASSWORD`、`DEMO_INSPECTOR_PASSWORD`、`DEMO_TECHNICIAN_PASSWORD`）、本地开发数据库密码与开发占位 `JWT_SECRET_KEY` 统一在 `config/application.example.yml` 声明，应用运行时、`compose.yaml` 与集成测试默认凭据均从配置模板读取，不嵌入上述模板默认凭据；单元测试可保留公开占位串与弱口令等负向拒绝样例，独立测试样例亦可使用测试专用构造口令；`APP_ENV=production` 下拒绝回退读取 `application.example.yml` 中的敏感密钥与密码，并强制拦截弱密钥。

## 成员分工

本项目由一人承担需求分析与业务建模、后端 API 与数据库设计、前端单页应用、视觉识别及模型训练管线、自动化测试、容器化部署和技术文档。AI 编码工具用于辅助协作，开发者负责判断、核验与最终交付；下述管理员、巡查员和维修员是系统用户角色。

## 使用场景

管理员看板汇总待派工、在途工单和通知死信统计：

![管理员汇总看板，显示待派工和通知死信统计](docs/images/screenshots/admin-health-notifications.png)

巡查员可上传现场静态图片并核对候选，或直接人工报障；管理员管理区域、点位、资产、规则和派工；维修员接单后记录维修过程及安全检查。各角色的操作入口见 [使用导览](docs/08-部署与使用说明.md)。

## 业务边界

- **N1**：只处理静态巡查图片，不接入实时视频监控。
- **N2**：不远程开关或控制照明设备。
- **N3**：不做能耗或电量预测。
- **N4**：AI 故障候选须由持有工单区域有效 `INSPECT` 授权的巡查员确认。权限与重放规则见[接口设计](docs/06-接口设计.md)。
- **N5**：AI 不能替代维修现场的电气安全检查。

应用使用 FastAPI、PostgreSQL 和 Vue 单页应用。视觉结果取决于配置和模型；未提供定制权重时可使用基线模式或按配置转为人工报障。历史模型产物的身份问题及测试范围见 [测试说明](docs/07-测试说明.md)。

## 文档

从 [文档导航](docs/README.md) 按角色进入需求、设计、接口、测试和部署说明；[案例说明](docs/01-案例说明.md)介绍业务流程，[需求追踪表](docs/09-需求追踪表.md)连接需求、实现与测试。

| 已核实 | 已知限制 | 未运行或未覆盖 |
|---|---|---|
| 系统角色、启动入口与架构依据仓库源码及配置整理。 | 截图展示单次演示数据，不能证明完整闭环或现场识别效果。 | 本文改写未重新执行部署、完整测试或生产环境验收。 |
