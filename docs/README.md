# 文档导航

Tomori 文档按业务、设计、实现与验证组织。初次体验从部署说明开始；需要理解业务边界时先读案例，再查需求。

| 文档 | 适合读者 | 主要内容 |
|---|---|---|
| [01 案例说明](01-案例说明.md) | 产品、新成员 | 场景、角色、业务边界和术语 |
| [02 需求规格说明](02-需求规格说明.md) | 产品、开发、测试 | 用例、功能与非功能需求 |
| [03 概要设计](03-概要设计.md) | 架构与开发 | 分层、技术栈、目录和依赖 |
| [04 详细设计](04-详细设计.md) | 后端与视觉开发 | 核心流程、状态机与视觉设计 |
| [05 数据设计](05-数据设计.md) | 后端、数据库开发 | 数据表、约束、规则与种子 |
| [06 接口设计](06-接口设计.md) | 前后端开发 | API、权限、幂等和错误契约 |
| [07 测试说明](07-测试说明.md) | 测试、开发 | 测试入口、隔离条件与模型评估边界 |
| [08 部署与使用说明](08-部署与使用说明.md) | 运维、体验者 | 单命令容器部署、宿主机开发、模型热挂载、备份与角色操作 |
| [09 需求追踪表](09-需求追踪表.md) | 产品、测试、审阅者 | 需求到设计、实现与测试的追踪 |

## 事实来源

| 问题 | 维护位置 |
|---|---|
| 需求和业务范围 | [需求规格](02-需求规格说明.md) |
| 架构与状态行为 | [概要设计](03-概要设计.md)、[详细设计](04-详细设计.md) |
| 数据结构与默认规则 | [数据设计](05-数据设计.md)，以仓库 SQL 和迁移为准 |
| API 契约 | [接口设计](06-接口设计.md)，以路由与 schema 为准 |
| 测试执行和模型评估范围 | [测试说明](07-测试说明.md) |
| 启动、配置和使用 | [部署与使用说明](08-部署与使用说明.md) |

默认运行时配置位于 [application.example.yml](../config/application.example.yml)（统一承载本地开发数据库密码、开发占位 `JWT_SECRET_KEY` 与 `DEMO_ADMIN_PASSWORD`、`DEMO_INSPECTOR_PASSWORD`、`DEMO_TECHNICIAN_PASSWORD` 初始演示口令；应用运行时、`compose.yaml` 与集成测试默认凭据均从配置模板读取、不嵌入上述模板默认凭据；单元测试可保留公开占位串或弱口令负向测试样例，部分测试夹具与用例亦可使用测试专用构造密钥或口令）；加载优先级为 `Settings 显式参数 > 进程环境变量 > src/backend/.env > config/application.local.yml > config/application.yml > file secrets（显式启用时）> config/application.example.yml`（支持 `TOMORI_CONFIG_DIR` 覆盖配置目录，环境变量覆盖示例见 [src/backend/.env.example](../src/backend/.env.example)；`APP_ENV=production` 下拒绝从 `application.example.yml` 回退读取敏感密钥与密码并强制拦截弱密钥）。

[rental-sequence.puml](diagrams/rental-sequence.puml) 及其 [SVG](images/rental-sequence.svg) 按课程作业目录结构命名，实际内容为公共照明故障报障、派工和验收业务顺序图（不涉及租车业务）；[order-state.puml](diagrams/order-state.puml) 描述工单及关联实体的状态流转。非功能约束与核验方法见[需求规格](02-需求规格说明.md#非功能需求与核验说明)。

图源存放在 [diagrams](diagrams/)，渲染图存放在 [images](images/)；业务用例、架构、领域模型、数据模型、流程与状态机分别在相关正文中引用。界面截图记录了[管理员看板](images/screenshots/admin-health-notifications.png)、[待派工详情](images/screenshots/workorder-full-flow.png)、[夜间正常亮灯参照](images/screenshots/ai-candidates-d30.png)和[视觉不可用时的人工填报](images/screenshots/vision-disabled-fallback.png)。截图使用演示数据，不代表现场识别效果或全流程验收。

| 已核实 | 已知限制 | 未运行或未覆盖 |
|---|---|---|
| 导航目标是仓库中的编号文档与图像资源。 | 源码是实现事实的最终依据；文档可能随代码演进。 | 本页不独立验证所有业务行为或部署环境。 |
