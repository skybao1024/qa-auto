# QA Auto：AI 测试生成、自动化执行与 PingCode 回归插件开发计划

> 状态：Approved / MVP 开发基线
> 版本：1.1
> 更新日期：2026-08-14
> 确认日期：2026-08-14
> 目标读者：产品负责人、测试负责人、插件开发者、后端开发者、运维与安全负责人

## 1. 文档目的

本文档用于确认 QA Auto 的完整开发方向、技术边界、交付阶段和验收标准。确认后，它将作为后续架构设计、任务拆分、接口设计和版本验收的基线。

项目按绿地方式启动；Phase 0 契约和 Phase 1 工程骨架已经建立，后续阶段继续以本文档的退出条件为门禁。

### 1.1 本轮需要确认的核心决策

- [x] 产品范围：MVP 支持“测试用例生成、本地自动化执行、每次生成报告、缺陷回归”。
- [x] 插件形态：采用 Codex Skill + 本地 MCP Server 的组合，而不是只做提示词或脚本。
- [x] 用户模式：每位测试人员安装同一插件，内部团队共用一个最小数据范围的 PingCode 企业应用；应用凭据和 Token 分别保存在各自电脑的 OS Keychain。
- [x] PingCode 环境：公有云，默认 API 根地址为 `https://open.pingcode.com`。
- [x] PingCode 鉴权：内部 MVP 应用选择 **Client Credentials**；企业 Token 不区分用户身份，远端操作不得宣称由指定用户执行。
- [x] 密钥边界：`client_id`、`client_secret` 和企业 access token 只进入本机 OS Keychain，不进入插件包、项目配置、SQLite、日志、报告或模型上下文。
- [x] CI 范围：MVP 不开发 CI 调度、Webhook 后台监听或无人值守执行。
- [x] 报告要求：每次测试和回归都必须生成独立、可追溯的测试报告。
- [x] 后续自动化身份：进入无人值守阶段后允许使用项目级自动化账号。
- [x] 首版框架：优先支持 Pytest 和 Playwright，其他框架通过适配器扩展。
- [x] 首版分发：先通过团队/仓库级插件市场试点，稳定后再评估公开发布。

## 2. 产品目标与边界

### 2.1 产品目标

QA Auto 需要形成下面的闭环：

1. 从需求、工作项、代码和现有测试中生成可评审的测试用例。
2. 将确认后的测试用例保存为项目资产，并可同步到 PingCode TestHub。
3. 执行项目的自动化测试，收集结构化结果、日志、截图、视频和报告。
4. 将测试结果提交到 PingCode，并建立测试运行、测试用例和缺陷之间的关联。
5. 测试失败时，生成缺陷草稿或在用户确认后创建 PingCode 缺陷。
6. 测试人员选择处于“已修复/待回归”状态的缺陷，插件生成受影响测试范围，经确认后在本地触发回归。
7. 将回归结论、证据和关联报告回写 PingCode。

### 2.2 首版范围

首版包含：

- Web UI 自动化：Playwright。
- API/服务测试：Pytest。
- 测试用例生成、更新和去重。
- JUnit XML、Pytest、Playwright 结果归一化。
- PingCode 项目、工作项、TestHub 用例和计划集成。
- 每台测试人员电脑的 PingCode 企业应用连接。
- 手动触发测试与回归。
- 由测试人员在 Codex 中选择 PingCode Bug 后发起本地回归。
- 每次普通测试和 Bug 回归都生成 HTML、JSON 和 JUnit 报告。
- 测试运行审计、幂等和失败重试。
- Codex 团队插件的安装、升级和卸载说明。

### 2.3 非首版范围

- 原生 Android/iOS 真机自动化。
- 性能测试平台和大规模压测调度。
- 安全扫描平台替代品。
- 自动修改业务代码并直接合并。
- AI 单独决定测试是否通过。
- 未经确认自动关闭缺陷。
- 通用低代码测试录制器。
- 同时支持所有 CI 服务和所有测试框架。
- CI 调度、Webhook 后台监听和无人值守回归。
- 中央任务队列和远程 Runner 集群。

## 3. 设计原则

1. **原始测试结果是事实源。** AI 可以解释、归类和建议，但不能篡改 runner 的通过/失败状态。
2. **先预览再写入。** 用例批量同步、创建缺陷、改变缺陷状态等写操作默认需要明确确认。
3. **应用最小权限与目标约束。** 企业应用只获得 MVP 必需的数据范围；本地配置限制允许的项目，写入必须绑定用户明确选择的资源 ID。
4. **企业身份不冒充用户。** Client Credentials 不区分用户身份；远端审计主体按企业应用记录，本地审计另行记录操作来源。
5. **读取与写入工具分离。** MCP 工具必须清楚标注副作用和授权要求。
6. **框架通过适配器扩展。** 核心域模型不直接依赖 Pytest 或 Playwright 的内部格式。
7. **不在插件输出中暴露秘密。** Token、client secret、内部诊断和不必要的个人信息不得返回模型上下文。
8. **所有外部写入都可审计、可重试、可去重。**

## 4. 关键架构决策

### 4.1 Codex 插件结构

官方 OpenAI 文档将插件定义为可组合的 Skills、MCP Server 和可选 UI。QA Auto 需要工作流指导、外部认证和受控写操作，因此采用 Skill + MCP Server：

- Skill：指导 Codex 检查项目、生成测试、执行本地命令、分析失败和选择回归范围。
- MCP Server：连接 PingCode 企业应用、验证数据与项目范围、执行受控读写、管理任务元数据。
- CLI/Runner：在测试人员本地项目中真正执行测试并生成报告。
- Coordinator：Post-MVP 组件；用于未来接收 PingCode 事件并调度无人值守回归。

参考：

- [OpenAI 插件架构](https://developers.openai.com/plugins/concepts/plugins)
- [OpenAI MCP Server 开发指南](https://developers.openai.com/plugins/build/mcp-server)
- [OpenAI MCP 工具设计指南](https://developers.openai.com/plugins/plan/tools)
- [OpenAI 插件认证](https://developers.openai.com/plugins/build/auth)
- [OpenAI 插件打包](https://developers.openai.com/plugins/build/plugins)

### 4.2 总体架构

```mermaid
flowchart LR
    T["测试人员"] --> C["Codex + QA Auto Plugin"]
    C --> S["Workflow Skills"]
    C --> M["本地 QA Auto MCP Server"]
    S --> R["本地 Test Runner"]
    M --> A["OS Keychain / Client Credentials + 企业 Token"]
    M --> P["PingCode REST API"]
    R --> N["Result Normalizer"]
    N --> M
    N --> O["本地 HTML / JSON / JUnit 报告"]
    M --> D[("本地 SQLite 映射与审计")]
    C -. "Post-MVP" .-> Q["Webhook / Coordinator / CI"]
```

### 4.3 组件职责

| 组件 | 主要职责 | 不负责 |
|---|---|---|
| Codex Plugin | 安装入口、技能打包、MCP 连接、工作流说明 | 保存明文 Token、持续运行后台任务 |
| Workflow Skills | 生成用例、执行测试、分析失败、制定回归计划 | 直接绕过 MCP 权限调用外部写接口 |
| MCP Server | PingCode 读写、应用连接、输入校验、项目/资源范围、幂等、审计 | 执行任意未经限制的项目 Shell 命令 |
| CLI/Runner | 执行测试、收集证据、输出统一结果 | 自行判断缺陷是否修复 |
| 本地安全存储 | 使用 OS Keychain 保存 `client_id`、`client_secret` 和企业 Token | 把凭据或 Token 写入仓库、配置、报告或模型上下文 |
| 本地 SQLite | 保存映射、运行状态、审计、幂等键 | 作为源码仓库或无限期存储全部测试产物 |
| 本地报告目录 | 保存报告、截图、视频和日志 | 保存 PingCode client secret |
| Regression Coordinator | Post-MVP：接收事件、去重、选择 runner、调度无人值守回归 | MVP 不实现 |

## 5. 用户角色和主要流程

### 5.1 角色

| 角色 | 权限与职责 |
|---|---|
| 测试人员 | 安装插件、连接受控企业应用、生成/执行/同步测试、创建缺陷草稿 |
| 测试负责人 | 配置项目映射、批准批量同步、配置本地回归策略 |
| 项目管理员 | 创建 PingCode 应用、分配最小权限；Post-MVP 配置自动化身份 |

### 5.2 首次安装与连接

1. 测试人员从团队插件市场安装 QA Auto。
2. 插件检查 Python/Node、浏览器运行时及项目测试框架。
3. 测试人员执行 `qa-auto connect --client-id <id>`，在隐藏输入中提供 `client_secret`。
4. 插件直接获取企业 access token，并把应用凭据和 Token 保存到 OS Keychain；不需要浏览器、回调地址或 Broker。
5. 凭据和 Token 不写入项目配置、代码仓库、SQLite、测试报告或模型上下文。
6. Token 只提供给本地 MCP 子进程，并直接用于调用 PingCode 公有云 API；到期时使用 Keychain 中的凭据重新签发。
7. 插件让用户选择默认 PingCode 项目、测试库和测试套件。
8. 完成连通性和权限自检。

开发期可提供 `PINGCODE_ACCESS_TOKEN` 环境变量作为显式 Spike 调试入口；正式 MVP 通过 CLI 隐藏输入并使用 OS Keychain。不得把共享 `client_secret` 写入命令行参数、`.env`、项目文件或聊天。

### 5.3 测试用例生成

1. 用户选择输入：PingCode 需求/缺陷、项目文档、API Schema、代码变更或自然语言描述。
2. Skill 恢复项目测试规范、已有用例和目标模块。
3. 生成结构化用例草稿：标题、目的、优先级、前置条件、步骤、预期、标签、自动化候选状态。
4. 对已有用例执行相似度检索和稳定 ID 匹配，标记新增、更新、冲突和重复。
5. 用户评审并确认。
6. 在仓库保存用例资产，并通过 MCP 同步到 PingCode TestHub。
7. 保存本地 case ID 与 PingCode case ID 的映射。

### 5.4 自动化执行和结果回传

1. 用户选择测试范围或由 Skill 建议范围。
2. Runner 生成不可变的 `run_id`，记录代码 commit、环境和命令摘要。
3. 执行 Pytest/Playwright，并输出 JUnit、截图、视频和日志。
4. Normalizer 转换为统一结果模型；无论测试通过、失败、超时或 runner 异常，都生成本次运行报告。
5. MCP 校验用户、项目和运行归属。
6. 创建或更新 PingCode 测试计划/执行记录，并上传报告附件或关联证据。
7. 对失败用例生成失败聚类和缺陷候选。
8. 只有在策略允许或用户确认后才创建缺陷。

### 5.5 缺陷修复后的 AI 回归

1. 测试人员在 Codex 中指定一个 PingCode Bug，或让插件查询处于“待回归”状态的 Bug。
2. 插件读取缺陷、关联测试、历史失败、代码变更范围和项目回归规则。
3. AI 生成回归候选集；确定性规则补充直接关联、同模块和冒烟用例。
4. 测试人员确认回归范围。
5. 本地 Runner 执行回归。
6. 每次回归生成独立报告、原始结果和 AI 摘要。
7. 插件将回归结论和报告附件/证据回写 PingCode Bug。
8. MVP 不自动关闭缺陷，也不在后台持续监听状态变化。

## 6. 认证与密钥设计

### 6.1 两层认证

系统需要区分：

1. **Codex 到本地 QA Auto MCP Server**：MVP 不需要远程 OAuth，但必须让 Token 只存在于本机安全存储和 MCP 子进程中。Post-MVP 远程 MCP 才使用 OAuth 2.1、Authorization Code + PKCE。
2. **QA Auto 到 PingCode**：内部 MVP 使用 PingCode **Client Credentials**。本地 MCP 使用企业 access token 直接调用 PingCode，Token 不包含测试人员用户身份。

两层 Token 不得混用。PingCode Token 不能直接作为 MCP Server 的登录 Token。

### 6.2 PingCode 企业应用连接

- PingCode 应用创建时选择 **Client Credentials**，只授予 MVP 必需的项目、工作项、TestHub、评论和附件数据范围。
- 官方将该流程签发的 access token 定义为不区分用户身份的“企业令牌”；插件不得把远端操作描述为某位测试人员执行。
- `client_id`、`client_secret` 和企业 access token 保存到每台测试电脑的 OS Keychain；SQLite 只保存 Keychain 引用、认证模式、企业/范围元数据和过期时间。
- CLI 只允许 `--client-id` 命令行参数；`client_secret` 必须通过隐藏提示输入，不能进入 shell history 或进程参数。
- 企业 Token 到期时使用 Keychain 中的 Client Credentials 重新签发；400/401/403 进入 `credentials_required`，传输或服务端临时失败保持 `renewal_required`。
- 删除 PingCode 应用或重置 Secret 应使既有企业 Token 失效；具体失效延迟必须在测试企业实测。
- 开发 Spike 可显式导入临时 `PINGCODE_ACCESS_TOKEN`，但正式连接不读取 `.env` 或项目中的凭据。

PingCode Client Credentials 参考：[客户端凭据](https://pingcode.apifox.cn/folder-20092472)和[获取企业令牌](https://pingcode.apifox.cn/api-101722138)。

### 6.3 Post-MVP 无人值守回归身份

MVP 不实现无人值守回归。未来启用后台自动回归时，不能依赖个人电脑持续在线，推荐做法：

- 每个项目指定一个独立、可轮换、最小数据范围的企业应用或自动化账号。
- 该身份只拥有目标项目、TestHub 和缺陷读写权限。
- 个人触发的交互操作在本地审计中记录操作来源；PingCode 远端身份仍是企业应用。
- 所有自动化写操作同时记录发起事件、本地操作来源、企业应用身份和目标资源。

### 6.4 本地开发模式

本地开发可以暂时支持：

```text
PINGCODE_ACCESS_TOKEN=<temporary-enterprise-access-token>
PINGCODE_BASE_URL=https://open.pingcode.com
```

约束：

- 不提交 `.env`。
- 不在测试快照或错误信息中输出 Token。
- Post-MVP 的 CI 使用 secret store 注入。
- 正式 MVP 使用 OS Keychain，而不是明文配置文件。

### 6.5 Client Credentials 的安全落地

Client Credentials 省去浏览器登录、回调地址和 Broker，但企业 Token 权限与共享 secret 的泄露半径更大。内部 MVP 采用以下控制：

1. 管理员创建独立的 QA Auto 应用，只开放选定项目和必需资源范围。
2. 测试人员运行 `qa-auto connect --client-id <id>`，通过隐藏提示输入 `client_secret`。
3. 本地连接层直接获取企业 Token，将三项值写入 OS Keychain；项目配置和 SQLite 不保存秘密。
4. 业务 API 由本地 MCP 直连 PingCode；到期前不发送过期 Token，到期后使用 Keychain 凭据重新签发。
5. 所有写入先显示目标项目、Bug/用例/计划稳定 ID 和变更摘要，并在确认后使用幂等账本执行。
6. 远端 actor 记录为 `enterprise_application`；不得把 `assignee_id`、`created_by` 或本地操作人当成远端调用身份。
7. 注销删除本机凭据和 Token；泄露处置通过重置 Secret 或删除应用完成，并验证既有 Token 的失效延迟。

插件包、示例配置、日志、测试快照、报告、MCP 参数和模型输出均不得包含 `client_secret`。发布前执行秘密扫描；内部管理员必须维护轮换和离职设备清理流程。

## 7. PingCode 集成计划

### 7.1 已确认的基础能力

当前文档已确认以下接口方向：

| 能力 | 接口方向 | 文档 |
|---|---|---|
| 创建企业 Token | `GET /v1/auth/token?grant_type=client_credentials...` | [获取企业令牌](https://pingcode.apifox.cn/api-101722138) |
| 创建测试用例 | `POST /v1/testhub/cases` | [创建一个用例](https://pingcode.apifox.cn/api-115624229) |
| 创建测试计划 | `POST /v1/testhub/libraries/{library_id}/plans` | [创建一个计划](https://pingcode.apifox.cn/api-138106501) |
| 获取测试计划 | `GET /v1/testhub/libraries/{library_id}/plans` | [获取计划列表](https://pingcode.apifox.cn/api-138112371) |
| 创建执行用例 | `POST /v1/testhub/runs` | [创建一个执行用例](https://pingcode.apifox.cn/api-138113760) |
| 更新执行用例结果 | `PATCH /v1/testhub/runs/{run_id}` | [部分更新一个执行用例](https://pingcode.apifox.cn/api-138118390) |
| 批量更新执行结果 | `PATCH /v1/testhub/runs/bulk` | [批量部分更新执行用例](https://pingcode.apifox.cn/api-138118763) |
| 获取执行结果字典 | `GET /v1/testhub/run/statuses` | [获取执行用例执行结果列表](https://pingcode.apifox.cn/api-375673380) |
| 创建缺陷/工作项 | `POST /v1/project/work_items` | [创建一个工作项](https://pingcode.apifox.cn/api-115132424) |
| 关联测试计划与工作项 | 关系资源 | [获取一个关联](https://pingcode.apifox.cn/api-113943776) |
| 上传报告/附件 | `POST /v1/attachments` | [上传一个附件](https://pingcode.apifox.cn/api-113549866) |

PingCode 文档还说明 API 具有按使用者计算的频率限制，当前文档值为每分钟 200 次，因此客户端必须实现缓存、指数退避和 `429` 重试。[PingCode REST API 概述](https://pingcode.apifox.cn/)

### 7.2 Phase 0 必须验证的接口

公开文档已经确认 Client Credentials、执行用例和结果更新接口存在，但以下契约仍必须用 PingCode 测试企业做接口 Spike：

- Client Credentials 签发、30 天有效期、并发续期、Secret 重置/应用删除后的失效行为。
- 企业应用数据范围是否限制项目与资源，以及远端活动记录中的 actor 展示方式。
- TestHub 用例到执行用例的 ID 映射、计划必填字段和批量限制。
- `passed/failed/blocked/skipped` 到企业实际结果字典的映射，以及步骤结果、执行人和执行历史语义。
- 报告附件支持的 `principal_type`、文件类型、大小和数量限制。
- 企业 Token 对每个目标资源所需的精确权限和项目 allowlist 组合。

如果某个企业权限或 TestHub 配置导致结构化结果写入失败，运行本身不能丢失：本地报告仍正常完成，插件将报告关联到计划或 Bug，标记同步状态为 `PARTIAL_SYNC`，并允许用户修复权限后幂等重试。

### 7.3 “每次生成报告”和“写入 TestHub 结果”的区别

这两个要求相互独立：

- **每次生成报告是 MVP 硬性要求。** Runner 完成或异常退出后，QA Auto 都必须生成一个独立报告目录。
- **TestHub 原生结果是结构化视图。** 插件创建执行用例，并把通过/失败/阻塞/跳过及步骤实际结果写入 TestHub。
- **附件是完整证据。** 插件同时把 HTML 报告和必要证据上传为 PingCode 附件；即使结构化同步暂时失败，本地报告仍是可恢复的事实副本。

每次运行至少生成：

```text
.qa-auto/runs/<run_id>/
├── report.html        # 测试人员查看的完整报告
├── summary.json       # 插件、AI 和 PingCode 适配器读取
├── junit.xml          # 通用机器可读结果
├── run.log            # 已脱敏执行日志
└── artifacts/         # 截图、视频、trace、失败附件
```

报告至少包含：运行 ID、运行类型、开始/结束时间、执行人、项目、Git revision、测试环境、用例统计、逐用例结果、失败原因、耗时、截图/视频链接、关联 PingCode 需求或 Bug、AI 结果摘要。

## 8. 测试用例生成设计

### 8.1 输入源

- PingCode 需求、缺陷和项目工作项。
- Markdown、OpenAPI、JSON Schema 和接口示例。
- 代码差异、路由、控制器、页面组件和已有测试。
- 用户补充的业务规则和风险说明。
- 项目级 `qa-auto.yaml` 测试策略。

### 8.2 标准输出模型

```yaml
case_id: local-stable-id
title: 用户登录成功
source_refs:
  - type: pingcode_work_item
    id: PROJ-123
priority: P1
test_type: web
preconditions:
  - 存在有效测试账号
steps:
  - action: 打开登录页
    expected: 显示账号和密码输入框
  - action: 输入有效账号并提交
    expected: 跳转到工作台
automation:
  status: candidate
  framework: playwright
tags:
  - smoke
  - auth
```

### 8.3 生成约束

- 每个用例必须能追溯到至少一个输入来源或明确标记为探索性用例。
- 不能编造不存在的接口、页面、状态或测试账号。
- 将未知前置条件显式列为待确认项。
- 批量写入 PingCode 前必须显示新增、修改、跳过和冲突统计。
- 通过稳定 ID、来源 ID 和内容指纹实现幂等同步。
- 生成结果必须包含正向、负向、边界、权限和恢复路径，但数量由风险等级控制。

## 9. Runner 与结果归一化

### 9.1 Runner 适配器接口

```python
class TestRunnerAdapter:
    def detect(self, project_path): ...
    def plan(self, selection, config): ...
    def execute(self, plan, context): ...
    def collect(self, execution): ...
    def cancel(self, run_id): ...
```

首版实现：

- `PytestRunnerAdapter`
- `PlaywrightRunnerAdapter`
- `JUnitResultAdapter`

后续扩展：Newman、Cypress、Robot Framework、Appium、JMeter。

### 9.2 统一结果模型

| 字段 | 说明 |
|---|---|
| run_id | 全局不可变运行 ID |
| project_id | QA Auto 项目 ID |
| revision | Git commit SHA 或构建版本 |
| environment | dev/test/staging 等受控枚举 |
| status | queued/running/passed/failed/error/cancelled |
| started_at/finished_at | UTC 时间 |
| totals | passed/failed/skipped/error 数量 |
| case_results | 每个用例的稳定 ID、状态、耗时和失败摘要 |
| artifacts | 日志、截图、视频、trace、报告 URL |
| runner | 框架、版本、执行节点 |
| trigger | manual/pingcode_bug_regression |
| correlation | PingCode case/plan/work item IDs |

### 9.3 测试执行安全边界

- Runner 只能执行项目配置允许的命令模板。
- 来自 PingCode 工作项的文本不能直接拼接到 Shell 命令。
- 工作目录必须限制在目标仓库或隔离容器内。
- 默认不把环境变量、Cookie、认证头或页面存储写入报告。
- 上传日志前执行秘密扫描和大小限制。
- 本地执行前检查工作区、命令和测试环境；Post-MVP 远程执行使用短生命周期容器或干净 CI 工作区。

## 10. MCP 工具面设计

工具按用户目标设计，不直接一比一暴露 PingCode REST API。

### 10.1 读取工具

| 工具 | 用途 | 核心输出 |
|---|---|---|
| `get_connection_status` | 检查企业应用连接和授权范围 | auth_mode、principal、tenant、scopes、credentials_required |
| `list_test_contexts` | 获取应用数据范围内的项目、测试库和套件 | 稳定 ID、名称、默认值 |
| `get_work_item_context` | 获取需求/缺陷及关联测试上下文 | 工作项、状态、关联用例、历史运行 |
| `preview_case_sync` | 比较本地用例与 PingCode | create/update/skip/conflict 计划 |
| `get_test_run` | 查询一次运行和回传状态 | 原始统计、产物、同步状态 |
| `preview_regression_scope` | 预览缺陷回归范围和理由 | 必选、建议、排除测试 |

### 10.2 写入工具

| 工具 | 用途 | 默认确认策略 |
|---|---|---|
| `apply_case_sync` | 将已预览的用例变更写入 PingCode | 批量写入前确认 |
| `create_test_plan` | 创建 PingCode 测试计划 | 首次/高影响时确认 |
| `publish_test_run` | 回传已完成运行和证据 | 可按项目策略自动 |
| `create_defect_from_failure` | 从失败结果创建缺陷 | 默认确认 |
| `link_run_to_work_item` | 关联运行、计划、缺陷 | 可自动，但要求幂等 |
| `run_bug_regression` | 为选定 Bug 创建并执行本地回归运行 | 展示范围并由测试人员确认 |
| `publish_regression_outcome` | 回写回归结论 | 可自动，不自动关闭缺陷 |

### 10.3 工具契约要求

每个工具必须定义：

- JSON 输入和输出 schema。
- 用户、项目和资源级授权。
- 副作用说明。
- `readOnlyHint`、`destructiveHint` 和 `openWorldHint`。
- 稳定的错误码和可恢复建议。
- 幂等键。
- 请求和审计 trace ID。
- 超时、分页和速率限制行为。

## 11. 数据模型

### 11.1 核心实体

| 实体 | 关键字段 |
|---|---|
| User | id、identity_provider_subject、status |
| PingCodeConnection | user_id、tenant_id、keychain_token_ref、expires_at、scopes |
| Project | id、repo_url、default_branch、status |
| ProjectIntegration | project_id、pingcode_project_id、library_id、suite_id；Post-MVP 可增加 automation_connection_id |
| TestCase | local_case_id、source_refs、content_hash、framework、path |
| ExternalCaseMapping | local_case_id、pingcode_case_id、last_synced_hash |
| TestRun | run_id、project_id、revision、environment、status、trigger、timestamps |
| CaseResult | run_id、local_case_id、status、duration、failure_fingerprint |
| Artifact | run_id、type、local_path、pingcode_attachment_id、checksum、retention_until |
| DefectLink | work_item_id、run_id、failure_fingerprint、state |
| RegressionJob | job_id、work_item_id、trigger_event_id、selection、status、attempt |
| AuditEvent | actor、action、resource、request_id、outcome、timestamp |
| IdempotencyRecord | key、operation、request_hash、response_ref、expires_at |

### 11.2 本地项目配置

建议使用仓库内 `qa-auto.yaml`：

```yaml
version: 1
project:
  name: example-service
frameworks:
  - type: pytest
    command: pytest -q --junitxml=.qa-auto/results/junit.xml
  - type: playwright
    command: npx playwright test
pingcode:
  project_id: required-after-init
  test_library_id: required-after-init
  default_suite_id: optional
regression:
  fixed_states:
    - 待回归
  smoke_tags:
    - smoke
  require_approval_for_high_risk: true
artifacts:
  include:
    - junit
    - screenshot
    - trace
  retention_days: 30
```

配置中只保存非敏感 ID 和策略，不保存 Token、密码或 client secret。

## 12. 推荐代码结构

```text
qa-auto/
├── .codex-plugin/
│   └── plugin.json
├── .mcp.json
├── skills/
│   ├── generate-test-cases/
│   │   └── SKILL.md
│   ├── run-automation/
│   │   └── SKILL.md
│   └── regress-pingcode-defect/
│       └── SKILL.md
├── src/qa_auto/
│   ├── cli/
│   ├── mcp/
│   ├── auth/
│   ├── pingcode/
│   ├── generation/
│   ├── runners/
│   ├── reporting/
│   ├── regression/
│   ├── storage/
│   └── domain/
├── tests/
│   ├── unit/
│   ├── contract/
│   ├── integration/
│   ├── e2e/
│   └── fixtures/
├── docs/
├── pyproject.toml
└── README.md
```

### 12.1 推荐技术栈

| 领域 | 推荐选型 |
|---|---|
| 语言 | Python 3.12+ |
| 包管理 | `pyproject.toml`，优先 `uv`，保持 pip 兼容 |
| MCP | 官方 Python MCP SDK `mcp` |
| CLI | Typer |
| HTTP | httpx |
| Schema | Pydantic |
| 本地状态 | SQLite |
| 中央元数据 | Post-MVP：PostgreSQL |
| API/Webhook | Post-MVP：独立 FastAPI 协调服务 |
| 队列 | Post-MVP：Redis + Celery（可替换实现） |
| Token/Secret 存储 | `client_id`、`client_secret`、企业 Token：各测试电脑 OS Keychain；项目文件只存非敏感 ID |
| 测试 | Pytest、Playwright、respx、testcontainers |
| 报告 | JUnit XML + HTML/JSON 摘要 |
| 可观测性 | OpenTelemetry + 结构化日志 |

## 13. 失败处理、幂等与一致性

### 13.1 错误分类

- `AUTH_REQUIRED`：未配置 PingCode Client Credentials。
- `AUTH_EXPIRED`：企业 Token 续期失败或应用凭据已失效。
- `PERMISSION_DENIED`：企业应用无目标资源或数据范围权限。
- `RESOURCE_NOT_FOUND`：项目、测试库、用例或工作项不存在。
- `VALIDATION_FAILED`：输入或映射不完整。
- `RATE_LIMITED`：PingCode 返回 429。
- `REMOTE_CONFLICT`：远端内容在预览后发生变化。
- `RUNNER_UNAVAILABLE`：找不到可执行 runner。
- `TEST_EXECUTION_FAILED`：测试命令异常退出。
- `ARTIFACT_UPLOAD_FAILED`：结果存在但证据上传失败。
- `PARTIAL_SYNC`：部分 PingCode 写入成功。

### 13.2 幂等策略

- 用例同步键：`project + local_case_id + content_hash`。
- 运行回传键：`run_id + destination`。
- 缺陷创建键：`project + failure_fingerprint + revision/window`。
- 回归运行键：`run_id + work_item_id + revision`。
- 所有写操作保存远端资源 ID，重试时先查询再创建。

## 14. 安全与合规要求

### 14.1 必须实现

- `client_id`、`client_secret` 和企业 access token 只保存到 OS Keychain；项目文件、本地 SQLite、日志和报告仅保存 Keychain 引用或脱敏标识。
- `client_secret` 只通过 CLI 隐藏提示输入，禁止出现在命令行参数、`.env`、shell history、测试快照或 MCP 参数中。
- 企业 Token 到期后使用 Keychain 凭据重新签发；无可用凭据时不得发送过期 Token。
- 应用数据范围和本地项目 allowlist 双重限制可访问目标；任何写操作还必须绑定用户确认的稳定资源 ID。
- 远端写操作 actor 统一视为企业应用；本地操作来源与远端 actor 分开审计，不冒充 Bug 负责人或其他用户。
- 日志、追踪、异常和模型结果统一秘密脱敏。
- 所有 PingCode 写操作先校验企业应用连接、目标项目 allowlist 和稳定资源 ID。
- Runner 命令 allowlist、路径约束和超时。
- 产物上传 MIME、大小和扩展名校验。
- Prompt injection 防护：外部文本作为不可信数据，不得改变工具权限或系统策略。
- 数据删除、应用 Secret 轮换、企业 Token 失效、设备离线和项目停用流程。

Post-MVP 上线远程 MCP 或 Webhook 时，再增加 MCP OAuth 2.1、Webhook 防重放/来源校验和中央授权检查。

### 14.2 高风险操作策略

| 操作 | 默认策略 |
|---|---|
| 创建/批量更新测试用例 | 先预览并确认 |
| 创建缺陷 | 默认确认；试点后可按明确规则自动 |
| 更新缺陷描述/评论 | 允许自动，但保留审计和来源 |
| 修改缺陷状态 | 默认禁止自动；项目显式开启后允许有限流转 |
| 删除 PingCode 资源 | 首版不提供 |
| 执行任意 Shell | 不提供；只允许项目配置中的 runner 命令 |

## 15. 测试与质量计划

### 15.1 测试层级

| 层级 | 覆盖内容 |
|---|---|
| Unit | Token 状态机、映射、指纹、结果解析、权限和策略 |
| Contract | PingCode 请求/响应 schema、分页、429、401、403、部分失败 |
| Integration | 测试企业中的企业 Token、数据范围、用例、计划、工作项、附件和回传流程 |
| Runner E2E | 示例项目中的 Pytest/Playwright 成功、失败、超时和取消 |
| Plugin E2E | 安装、连接、工具选择、确认、结果展示和重装升级 |
| Security | Token 泄露、命令注入、路径穿越、产物泄密和越权 |
| AI Eval | 用例可追溯性、重复率、回归选择召回、错误工具选择 |

### 15.2 AI 评估集

建立固定评估集，至少包含：

- 10 个 Web 功能需求。
- 10 个 API 需求。
- 10 个真实缺陷及修复变更。
- 权限、边界、并发、重试、幂等场景。
- 含不完整需求和冲突信息的场景。
- 含 prompt injection 文本的 PingCode 工作项。

核心指标：

- 生成用例来源可追溯率：100%。
- 不存在页面/API 的编造率：0% 为目标，任何出现均阻断发布。
- 高风险缺陷的直接关联用例召回率：100%。
- 回归候选集人工接受率：试点目标不低于 80%。
- MCP 写工具误触发率：0%。

## 16. 可观测性与运维

### 16.1 日志与追踪

- 每个请求生成 `trace_id`，贯穿 Codex、MCP、Runner 和 PingCode 调用。
- 记录工具名、用户、项目、授权结论、耗时、结果状态和远端资源 ID。
- 不记录 Token、Cookie、Authorization header、完整测试数据和 client secret。
- PingCode 429、401、403、5xx 使用独立指标和告警。

### 16.2 关键指标

- Token 配置成功率、连接校验成功率和重新配置率。
- 测试运行数量、成功率、平均耗时和本地启动耗时。
- PingCode 同步成功率、部分失败率和重试次数。
- Bug 选择到回归运行开始的耗时。
- 回归运行完成率和 flaky retry 比例。
- 用例生成接受、修改、拒绝和重复率。

### 16.3 数据保留

推荐默认值：

- 审计日志：180 天。
- 测试运行元数据：180 天。
- 截图、视频和 trace：30 天。
- Token：连接有效期间保存，撤销后立即删除或不可逆擦除。
- 失败摘要：跟随运行元数据保留，不保存敏感请求/响应正文。

## 17. 开发阶段与里程碑

### Phase 0：API 可行性与原型验证（3–5 个工作日）

交付物：

- PingCode 测试企业和选择 Client Credentials 的最小数据范围应用。
- 企业 Token 签发、到期续签、Secret 重置/应用删除失效、权限矩阵和审计 actor 实测记录。
- TestHub 用例、计划、执行、结果和附件接口清单。
- 一个 Python Spike：登录、读取项目、创建测试用例和执行用例、更新结果、创建缺陷、上传示例报告。
- TestHub 状态/步骤映射、附件主体和失败重试契约。

退出条件：关键 API 有可复现请求、响应和错误样例；不存在依赖猜测的核心流程。

### Phase 1：工程骨架与连接层（1 周）

交付物：

- Python 项目、格式化、类型检查和本地测试基线；产品 CI 集成后置。
- PingCode API Client、重试、分页、错误映射和脱敏日志。
- Client Credentials 安全输入、本地 OS Keychain、企业 Token 续签和连接状态机。
- MCP Server 骨架和只读工具。
- `qa-auto init` 与 `qa-auto doctor`。

退出条件：测试人员可以安装开发版、连接 PingCode 并读取目标项目/测试库。

### Phase 2：测试用例生成与同步（1–1.5 周）

交付物：

- 用例 schema、稳定 ID、内容指纹和去重策略。
- `generate-test-cases` Skill。
- 本地用例资产格式。
- PingCode 同步预览和应用工具。
- 生成质量评估集第一版。

退出条件：从一个需求生成用例，经用户确认后幂等同步到 TestHub，重复执行不会重复创建。

### Phase 3：自动化执行与结果回传（1.5–2 周）

交付物：

- Pytest、Playwright 和 JUnit 适配器。
- 统一 TestRun/CaseResult 模型。
- 每次运行必生成的 HTML、JSON、JUnit 报告。
- 证据收集、脱敏、PingCode 附件上传和本地报告索引。
- `run-automation` Skill。
- PingCode 测试计划/执行/结果回传适配器。

退出条件：成功、失败、跳过、超时和 runner error 均能准确回传且可追溯。

### Phase 4：缺陷创建与交互式 Bug 回归（1–1.5 周）

交付物：

- 失败指纹、缺陷去重和缺陷草稿。
- 回归选择策略与 `regress-pingcode-defect` Skill。
- 本地 Bug 回归执行、独立报告、结果回写和审计。
- 查询待回归 Bug、选择 Bug、预览测试范围和用户确认流程。

退出条件：测试人员选择一个待回归 Bug 后，插件能生成回归范围、在本地执行测试、生成独立报告并回写证据。

### Phase 5：插件打包与安全加固（1 周）

交付物：

- `.codex-plugin/plugin.json`。
- `skills/` 和本地 `.mcp.json` 正式配置；远程 `.app.json` 后置。
- 团队/仓库级 marketplace 条目。
- 安装、升级、卸载和故障排查文档。
- 权限、秘密、命令执行和 Prompt injection 安全测试。

退出条件：全新测试人员可在 10 分钟内安装、连接并完成一次示例运行。

### Phase 6：试点与发布（1 周）

交付物：

- 2–3 个真实项目试点。
- 运行指标、问题列表和修复记录。
- 版本兼容矩阵和回滚方案。
- v1.0 发布说明和运维手册。

退出条件：连续一周无高等级安全问题和数据一致性问题，核心流程达到验收标准。

### 17.1 粗略工期

在 2 名开发人员（插件/PingCode 1 名、测试执行/报告 1 名）和 1 名兼职测试负责人配合的情况下，MVP 预计 6–8 个日历周；单人顺序开发预计 9–11 周。Phase 0 若发现企业权限、状态字典或附件主体与公开契约有差异，可能再增加 3–5 个工作日。

## 18. 发布门禁与验收标准

### 18.1 功能验收

- 每位测试人员可以独立安装和连接自己的 PingCode 用户身份。
- 用户只能看到和操作其 PingCode 权限允许的项目。
- 用例生成结果可以预览、编辑和取消。
- 同一用例重复同步不会产生重复资源。
- Pytest 和 Playwright 结果状态与原始报告一致。
- 每次普通测试和 Bug 回归均生成唯一 `run_id` 及 HTML、JSON、JUnit 报告；测试异常也生成错误报告。
- 测试运行和 PingCode 用例、计划、缺陷可以追溯关联。
- 测试人员可以从 PingCode Bug 发起本地回归，并在执行前确认测试范围。
- 回归结论包含 revision、环境、测试列表和证据链接。

### 18.2 安全验收

- 仓库、插件包、日志和 MCP 输出中无明文 Token/client secret。
- 用户 A 不能读取或使用用户 B 的 PingCode 连接。
- 被撤销或过期 Token 不会自动降级为更高权限令牌。
- 外部工作项文本不能注入 Shell 命令或改变工具权限。
- 所有外部写操作可在审计日志中还原发起人、目标和结果。

### 18.3 可靠性验收

- PingCode 429 和可重试 5xx 不导致重复用例、重复缺陷或重复结果。
- Runner 中断后任务状态可恢复或明确标记失败。
- 部分同步能够安全重试。
- 同一 `run_id` 重复回传不会重复创建报告附件或测试结果。
- 关键域逻辑单元测试覆盖率目标不低于 85%。

## 19. 风险登记

| 风险 | 等级 | 影响 | 缓解措施 |
|---|---|---|---|
| TestHub 状态/步骤语义因企业配置不同 | 中 | 原生结果映射错误或部分同步 | Phase 0 读取结果字典；保留本地报告并支持幂等重试 |
| 共享 PingCode `client_secret` 泄露 | 高 | 企业 Token 可被重新签发并访问应用数据范围 | 只存 OS Keychain、最小数据范围、项目 allowlist、发布包秘密扫描、定期轮换和设备清理 |
| 企业 Token 不区分用户身份 | 高 | PingCode 远端审计无法归因到测试人员 | 远端 actor 固定记录企业应用，本地记录操作来源；写入必须预览、确认并绑定目标 ID |
| 企业 Token 过期或应用 Secret 被重置 | 中 | 本地插件无法同步或回写 | 启动自检、Keychain 凭据自动重新签发、失败后要求重新连接 |
| 自动执行项目命令产生供应链/命令注入风险 | 高 | 主机和秘密泄露 | allowlist、容器隔离、短期凭据、受控工作目录 |
| AI 生成虚构测试或错误回归范围 | 中 | 漏测或噪声 | 来源追溯、确定性必选集、人工确认和评估集 |
| Flaky 测试造成重复缺陷 | 中 | 降低信任 | 失败指纹、稳定性历史、有限重试和 quarantine |
| PingCode 频率限制 | 中 | 同步延迟或失败 | 缓存、批处理、指数退避、队列限速 |
| 不同项目状态/字段配置差异 | 中 | 缺陷创建和流转失败 | 初始化时发现 schema，保存项目级映射 |
| 产物包含账号或业务敏感数据 | 高 | 数据泄露 | 上传前脱敏、大小/类型策略、保留期限 |

## 20. 待确认问题与推荐默认值

| ID | 待确认问题 | 推荐默认值 | 是否阻塞 |
|---|---|---|---|
| Q1 | 首版主要测试类型 | **已确认：Web + API；Playwright + Pytest** | 已确认 |
| Q2 | PingCode 是公有云还是私有部署 | **已确认：公有云** | 已确认 |
| Q3 | 首版插件分发范围 | **已确认：企业内部团队/仓库 marketplace，稳定后再评估公开发布** | 已确认 |
| Q4 | 主要 CI 平台 | **已确认：MVP 不考虑 CI 产品集成** | Post-MVP |
| Q5 | 无人值守回归使用谁的身份 | **已确认：Post-MVP 可使用项目专用自动化账号** | Post-MVP |
| Q6 | 每次测试是否必须生成报告 | **已确认：必须；本地完整报告 + PingCode 附件/原生结果** | 已确认 |
| Q7 | 是否允许失败后自动创建缺陷 | 首版生成草稿并由用户确认 | 否 |
| Q8 | 是否允许回归通过后自动关闭缺陷 | 首版不允许，只回写结论 | 否 |
| Q9 | 测试环境和账号如何提供 | **已确认：账号秘密使用本地环境变量/OS Keychain，项目文件只保存非敏感配置** | 已确认 |
| Q10 | 产物保存位置和期限 | 本地 `.qa-auto/runs/`，默认 30 天；报告同步到 PingCode | 否 |
| Q11 | 是否需要支持 ChatGPT | 首版只保证 Codex，保持 MCP/插件结构兼容 | 否 |
| Q12 | 是否需要多企业/多租户 | 数据模型支持，首版先单企业试点 | 否 |
| Q13 | 企业应用凭据和 Token 如何保存 | **已确认：Client Credentials；`client_id`、`client_secret` 和企业 Token 保存本机 OS Keychain** | 已确认 |
| Q14 | 无 CI 时 Bug 回归如何触发 | **已确认：测试人员在 Codex 中选择 Bug 后手动发起本地回归** | 已确认 |
| Q15 | PingCode 应用选择哪种鉴权方式 | **已确认：内部 MVP 使用 Client Credentials；不需要 OAuth 回调或 Broker** | 已确认 |

## 21. 评审与下一步

方案已经确认并冻结为 MVP 开发基线。后续按以下顺序执行：

1. 创建 PingCode 测试企业/项目并完成 Phase 0。
2. 根据 Phase 0 结果冻结 PingCode 接口契约、状态映射和失败策略。
3. 冻结 v1 MCP 工具清单和 `qa-auto.yaml`。
4. 使用 `plugin-creator` 生成正式插件骨架。
5. 进入 Phase 1 开发，并以每个阶段的退出条件作为验收门禁。

任何影响鉴权模式、MVP 范围、报告格式、执行框架或 PingCode 写入语义的变更，都需要更新文档版本并重新确认；实现细节和不改变验收标准的小调整可直接记录在变更日志中。
