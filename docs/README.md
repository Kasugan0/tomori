# 文档目录与阅读导航

本目录汇总 Tomori 城市公共照明故障工单系统（`v0.1.0`）的需求分析、架构设计、数据库与接口契约、测试验证及运维部署文档。

## 1. 文档清单与建议阅读顺序

建议按读者职责选择阅读路径：
* **首次运行与功能体验**：先读 `08-部署与使用说明` 启动全栈容器并使用三角色演示账号操作，再结合 `01-案例说明` 了解业务背景。
* **需求评审与测试验收**：依次阅读 `01-案例说明` → `02-需求规格说明` → `09-需求追踪表` → `07-测试说明`。
* **架构开发与代码维护**：依次阅读 `03-概要设计` → `04-详细设计` → `05-数据设计` → `06-接口设计`。

| 文档编号与名称 | 适用读者 | 核心内容 |
| --- | --- | --- |
| [01-案例说明](01-案例说明.md) | 全体成员、审阅者 | 业务背景、业务目标（`BR`）、三角色职责、系统范围边界（`NB`）与领域术语 |
| [02-需求规格说明](02-需求规格说明.md) | 产品、开发、测试 | 业务规则（`RULE`）、九大核心用例规约（`UC`）、功能需求（`FR`）与非功能需求（`NFR`） |
| [03-概要设计](03-概要设计.md) | 架构、前后端开发 | 分层架构、组件职责边界、领域概念模型、技术选型、目录结构与横切机制 |
| [04-详细设计](04-详细设计.md) | 后端与视觉开发 | 报障闭环主流程、并发锁控制、核心模块职责、四套实体状态机、SLA 扫描与视觉推理流水线 |
| [05-数据设计](05-数据设计.md) | 后端、数据库维护 | 19 张应用表结构、完整性约束与部分唯一索引、五类默认业务规则、Alembic 迁移与演示种子 |
| [06-接口设计](06-接口设计.md) | 前后端开发、联调 | 接入约定、普通幂等与工单操作围栏协议、65 项 HTTP 接口契约、40 项错误码字典与视觉降级结构 |
| [07-测试说明](07-测试说明.md) | 测试、开发 | 四层测试资产统计、一次性测试库隔离护栏、执行命令、门禁实测结果、离线视觉评估与遗留问题 |
| [08-部署与使用说明](08-部署与使用说明.md) | 运维、开发、体验者 | Docker Compose 全栈部署、宿主机开发、ONNX 模型热挂载、统一备份恢复、三角色操作导览与远端训练 |
| [09-需求追踪表](09-需求追踪表.md) | 测试、开发、审阅者 | `FR-01`–`FR-29` 到用例、规则、设计章节、源码入口及自动化测试节点的双向追踪矩阵 |
| [10-小组分工与进度说明](10-小组分工与进度说明.md) | 团队成员、审阅者 | 小组成员分工、各模块完成度、阶段里程碑记录与收尾工作安排 |

## 2. 权威基线索引

| 查阅主题 | 基准维护位置 |
| --- | --- |
| 业务边界、功能与非功能需求 | [02-需求规格说明](02-需求规格说明.md)（非功能需求见 [第 5 节](02-需求规格说明.md#5-非功能需求)） |
| 组件分层、状态转换与超时机制 | [03-概要设计](03-概要设计.md)、[04-详细设计](04-详细设计.md) |
| 物理表结构、约束与默认规则版本 | [05-数据设计](05-数据设计.md)，物理定义对应 `src/database/` 与 `src/backend/migrations/` |
| HTTP 路由、权限范围与错误信封 | [06-接口设计](06-接口设计.md)，接口实现对应 `src/backend/tomori/api/v1/` |
| 测试隔离护栏、门禁结果与模型评估 | [07-测试说明](07-测试说明.md) |
| 容器编排、本地开发与界面使用步骤 | [08-部署与使用说明](08-部署与使用说明.md) |

## 3. 运行时配置加载规范

仓库顶层 [config/application.example.yml](../config/application.example.yml) 作为结构化默认配置模板，集中定义本地开发数据库凭据、开发占位 `JWT_SECRET_KEY` 及三类演示角色初始口令（`DEMO_ADMIN_PASSWORD`、`DEMO_INSPECTOR_PASSWORD`、`DEMO_TECHNICIAN_PASSWORD`）；业务源码与 `compose.yaml` 均从配置体系读取，不硬编码上述模板凭据。

运行时配置按以下优先级从高到低解析（高优先级覆盖低优先级，支持通过 `TOMORI_CONFIG_DIR` 指定配置目录，环境变量覆盖示例见 [src/backend/.env.example](../src/backend/.env.example)）：

1. `Settings` 显式初始化参数
2. 进程环境变量
3. `src/backend/.env`
4. `config/application.local.yml`
5. `config/application.yml`
6. 文件密钥源（file secrets，显式启用时）
7. `config/application.example.yml`

当 `APP_ENV=production` 时，系统强制禁止从 `config/application.example.yml` 回退读取敏感密钥与数据库密码，自动拦截弱密钥并拒绝执行演示数据播种。

## 4. 图表与界面截图索引

PlantUML 图源文件位于 [diagrams/](diagrams/)，导出的矢量图位于 [images/](images/)。其中 `rental-sequence.puml` 与 `order-state.puml` 沿用课程工程目录约定命名，实际分别刻画公共照明故障“报障—确认—派工—维修—验收”主流程时序以及工单、派工、返修、通知四套状态机。

| 图表类别 | PlantUML 源文件 | 渲染 SVG 文件 | 引用文档 |
| --- | --- | --- | --- |
| 核心用例图 | [use-case.puml](diagrams/use-case.puml) | [use-case.svg](images/use-case.svg) | `02-需求规格说明` |
| 系统架构图 | [architecture.puml](diagrams/architecture.puml) | [architecture.svg](images/architecture.svg) | `03-概要设计` |
| 领域概念模型图 | [domain-model.puml](diagrams/domain-model.puml) | [domain-model.svg](images/domain-model.svg) | `03-概要设计`、`05-数据设计` |
| 物理数据模型图 | [data-model.puml](diagrams/data-model.puml) | [data-model.svg](images/data-model.svg) | `05-数据设计` |
| 核心实体状态机图 | [order-state.puml](diagrams/order-state.puml) | [order-state.svg](images/order-state.svg) | `04-详细设计` |
| 报障与闭环顺序图 | [rental-sequence.puml](diagrams/rental-sequence.puml) | [rental-sequence.svg](images/rental-sequence.svg) | `04-详细设计` |

系统运行界面截图位于 [images/screenshots/](images/screenshots/)，包括：
* [admin-health-notifications.png](images/screenshots/admin-health-notifications.png)：管理员汇总看板、系统状态与通知概览。
* [workorder-full-flow.png](images/screenshots/workorder-full-flow.png)：巡查员查看待派工工单详情、现场证据与操作时间线。
* [ai-candidates-d30.png](images/screenshots/ai-candidates-d30.png)：OpenCV 基线模式下识别夜间正常亮灯参照且不生成故障工单。
* [vision-disabled-fallback.png](images/screenshots/vision-disabled-fallback.png)：严格定制视觉模式缺少权重时返回 `VISION_DISABLED` 并自动切换人工报障。