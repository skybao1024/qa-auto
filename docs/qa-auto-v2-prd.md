# QA Auto Codex 插件 v2.0 产品需求文档

- 状态：已确认，作为 v2.0 实施基线
- 确认日期：2026-08-15
- 产品形态：Codex 插件（Skills + 本地 MCP 服务 + Codex App Browser 执行编排）
- 适用范围：浏览器 Web 与同源 REST API 黑盒测试；目标可以是本机服务或公网测试环境
- 权威关系：本文件是 v2.0 的产品需求来源；与 `docs/development-plan.md` v1.1 冲突时，以本文件为准

## 1. 背景

当前仓库已经具备用例资产、自动化运行、报告、PingCode Bug 和缺陷回归的基础模块，但使用方式仍与项目源码、开发环境和现有命令结构耦合。目标用户是普通测试人员：他们不应先克隆并部署 QA Auto 源码，也不应编写 Python 或 Playwright 测试代码。

v2.0 将 QA Auto 交付为可安装的 Codex 插件。用户只需在待测试项目的指定目录中启动 Codex 会话，安装插件、完成 PingCode 凭据与环境配置，即可通过自然语言或稳定命令完成需求到用例、用例到执行、失败到 Bug、Bug 到回归的完整闭环。

## 2. 产品目标

1. 插件独立交付，不要求用户在测试目录中部署 QA Auto 项目源码。
2. 首次使用时在当前工作区生成标准测试资产目录和本地配置。
3. 从本地需求文档或 PingCode 需求工作项生成可追溯、可审核的测试用例。
4. 运行时自动加载已批准且适用于目标环境的本地用例。
5. 仅通过 Codex App 内置浏览器及其 Playwright API 执行页面行为和同源 API 黑盒测试。
6. 为每次执行生成独立、可追溯的本地 HTML、JSON、JUnit 和证据资产。
7. 将经过预览和授权的独立失败提交为 PingCode Bug，并避免明显重复提交。
8. 支持选择 PingCode Bug，加载关联证据和本地用例后执行独立回归。
9. 生成可交给下一位测试人员或下一次 Codex 会话继续工作的交接材料。

## 3. 非目标

v2.0 MVP 不包含：

- Android、iOS、Windows 或 macOS 原生应用测试；
- 多浏览器矩阵、浏览器农场和移动设备模拟；
- 面向用户的任意 Python、JavaScript 或 Shell 代码执行；
- 自动把所有生成用例写入 PingCode TestHub；
- 无预览、无授权地创建或修改 PingCode 数据；
- 性能、压力、安全渗透和生产环境破坏性测试；
- 将本地截图、视频、Trace 或凭据上传到 PingCode；
- 以 QA Auto 源码仓库作为普通用户的工作区运行前提。

## 4. 目标用户与核心旅程

### 4.1 首次初始化

用户在目标工作目录启动 Codex，会话调用 QA Auto 初始化能力。插件创建 `qa-tests/` 目录和 `qa-auto.yaml`，声明 Codex App Browser 为唯一执行面，指导用户将 PingCode 密钥写入操作系统凭据存储，并验证只读连接。密钥不得写入工作区文件。

### 4.2 从需求生成用例

用户指定一个本地需求文档路径或 PingCode 需求工作项。插件读取并保存来源快照，生成带来源追踪、优先级、风险等级、前置条件、步骤和预期结果的本地用例。新用例默认处于 `draft`，必须经过审核后变为 `approved`，才可进入默认自动执行集合。

### 4.3 自动化测试

用户选择环境并发起执行。插件从 `qa-tests/cases/` 自动加载符合筛选条件的已批准用例，连续补齐声明式 Web/API 资产，形成一次最终作用域后，由 Codex App Browser 的 Playwright API 执行。无共享状态用例可进入独立 Browser 标签页/会话的有界并发分片，显式状态准备进入串行 wave。插件本身只规划分片并校验、保存严格观察结果，不下载或启动独立浏览器。任何报告层都不得把失败或错误改写为通过。

### 4.4 Bug 提交

插件根据独立失败或错误生成中文 Bug 草稿，包含明确标题、环境、前置条件、复现步骤、实际结果、预期结果和本地证据引用。插件先发现 PingCode 项目 Bug 字段和候选重复项，再向用户展示预览；只有获得明确授权后才创建 Bug。截图、视频和 Trace 默认保留本地。

### 4.5 Bug 回归

用户指定 PingCode Bug。插件读取 Bug、关联用例和最近执行记录，生成独立回归计划。确认后执行选定用例并生成新的回归报告。MVP 不自动关闭、解决或修改 PingCode Bug 状态；如未来开放发布，必须新增独立预览和确认边界。

### 4.6 交接

插件生成交接文档，记录需求来源、用例状态、目标环境、最近运行、未提交或已提交 Bug、证据位置、阻塞项和建议下一步。交接文档不得包含密钥、Cookie 或完整认证头。

## 5. 用户入口

插件应提供以下稳定意图；自然语言可以映射到这些意图，不要求用户记忆底层 MCP 工具名：

| 意图 | 作用 |
| --- | --- |
| `qa setup` | 初始化工作区、配置环境和 PingCode 连接 |
| `qa generate cases <source>` | 从需求来源生成或更新本地测试用例 |
| `qa review cases` | 审核、批准、去重或弃用用例 |
| `qa run [environment]` | 自动加载用例、预览并运行 Web 测试 |
| `qa report [run-id]` | 查看或重新生成本地测试报告 |
| `qa submit bugs [run-id]` | 预览并提交本次执行产生的 PingCode Bug |
| `qa regress <bug-id>` | 为指定 PingCode Bug 准备并执行回归 |
| `qa handoff` | 生成当前测试工作的交接材料 |
| `qa status` | 查看配置、用例、运行、Bug 与回归状态 |

这些是产品级意图，不要求实现一个新的全局 Shell 命令。Codex Skill 应负责解释意图并调用最小、结构化的 MCP 工具。

## 6. 工作区资产契约

初始化后的公开目录为：

```text
<workspace>/
├── qa-auto.yaml
└── qa-tests/
    ├── sources/
    ├── cases/
    ├── automation/
    ├── runs/
    └── handoffs/
```

内部状态位于 `<workspace>/.qa-auto/`，至少包含索引、锁和状态数据库；它不是用户编辑接口。所有公开路径必须相对当前会话确定的工作区根目录解析，不得依赖插件安装目录或 QA Auto 源码目录。

目录职责：

- `sources/`：需求来源快照和来源元数据；
- `cases/`：可审核、可版本控制的 YAML 用例资产；
- `automation/`：声明式 Web/API 自动化定义，不存放任意可执行脚本；
- `runs/<run-id>/`：一次执行的计划、原始结果、HTML、JSON、JUnit 和证据；
- `handoffs/`：面向人的 Markdown 交接记录；
- `.qa-auto/`：SQLite 状态、文件锁、缓存和运行控制信息。

## 7. 配置契约

`qa-auto.yaml` v2 至少包含：

- `version`：固定为 `2`；
- `workspace`：公开测试资产目录和内部状态目录；
- `web.environments`：环境名称、`base_url` 和允许访问的 Origin；
- `web.browser`：固定 `codex_in_app_browser` 执行面、超时和截图证据策略；
- `web.safety`：默认拒绝的危险操作和授权策略；
- `cases`：用例目录、默认状态筛选、标签和优先级策略；
- `reporting`：报告格式和保留策略；
- `pingcode`：服务地址、项目 ID、可选工作项类型与字段映射；
- `secrets`：仅保存凭据别名，不保存凭据值。

环境安全规则：

1. 导航目标必须匹配已配置的 `base_url` 或 Origin 白名单。
2. 默认不允许从公网环境跳转到未配置域名。
3. 本机环境必须显式配置端口；不能把任意 localhost 端口视为可信。
4. 配置中的 URL、项目 ID 和字段映射可以进入版本控制；密钥、令牌和 Cookie 不可以。

## 8. 用例契约

每个用例必须具有稳定 ID，并包含：

- 标题、目的、状态、优先级、标签；
- 来源类型、来源标识、来源片段或引用、来源指纹；
- 前置条件；
- 数据要求；
- 操作步骤和逐步预期结果；
- 整体预期结果；
- 风险等级：`readonly`、`mutating` 或 `destructive`；
- 可选的声明式自动化引用；
- 创建与更新时间、生成器版本和内容指纹。

状态固定为 `draft`、`approved`、`deprecated`。默认执行只加载 `approved`。重新生成时必须以来源指纹、语义键和稳定 ID 做增量更新，不能静默覆盖人工审核后的内容，也不能制造明显重复用例。

## 9. Web/API 自动化 DSL

MVP 使用单独版本化的 `qa-auto.web/v1` 声明式 DSL。允许的核心动作：

- `navigate`
- `click`
- `fill`
- `select`
- `check` / `uncheck`
- `press`
- `wait_for`
- `expect_visible`
- `expect_hidden`
- `expect_text`
- `expect_value`
- `expect_url`
- `screenshot`

定位优先级为语义角色与可访问名称、Label、占位符、稳定测试 ID，最后才是 CSS。DSL 不允许任意 JavaScript、Shell、文件系统写入或动态模块导入。

每个步骤必须有稳定步骤 ID、超时和失败证据策略。Codex App Browser Skill 负责将冻结 DSL 映射到其 `tab.playwright` API；生成 Playwright 源码不是普通用户的必经步骤，也不是 MVP 的用户资产。

API 自动化使用单独冻结的 `qa-auto.api/v1`，不扩展或改写 Web v1。它只允许：

- 配置 exact Origin 内的根相对路径；
- `GET`、`HEAD`、`POST`、`PUT`、`PATCH`、`DELETE` 固定方法；
- JSON 或为非法 JSON 场景准备的有界 `raw_json`；
- 固定状态码、Header 白名单和封闭式 JSON 值/类型/长度/范围/格式/排序断言；
- 显式 `setup` 与 `verify` 阶段。

API v1 不接受任意 Header、Cookie、认证值、跨 Origin URL、重定向跟随、代码、Shell 或文件写入。
非只读方法会要求相应 Case 风险；受控状态准备可在唯一最终预览中把 `readonly` 单向提升为
`mutating`。需要重启、清空或进程控制的前置条件不能由 Browser 执行层执行。

## 10. 浏览器运行契约

- 执行面：仅允许 Codex App 内置浏览器；QA Auto 不包含、下载或启动独立浏览器；
- 控制 API：只使用 Browser Skill 文档化的 `tab.playwright` 能力；
- 隔离：每个并行分片使用独立的内置浏览器标签页/会话；
- 认证：MVP 通过声明式登录步骤或受控 storage state 引用，不在用例文件中保存密码；
- 证据：页面失败保存截图、步骤日志和当前 URL；纯 API 失败保存有界脱敏消息，不伪造截图；
- 结果：至少区分 `passed`、`failed`、`error`、`skipped`、`cancelled`；
- 停止：用户可直接停止/接管对应 Browser 标签页，停止后仍记录完整终止结果；
- API：通过内置浏览器 Playwright API 执行，同一配置 Origin、禁止跨 Origin 重定向，观察结果有界且脱敏；
- 并发：只有同一精确批次中标记为并行安全的分片可有限并发，受控状态按 wave 串行。

## 11. MCP 工具边界

工具按能力分组，具体名称在契约冻结 Sprint 中确定：

1. 工作区：检查、初始化预览、初始化、状态；
2. 配置：读取、校验、连接检查；
3. 来源和用例：读取来源、生成预览、写入、审核状态、去重；
4. Web/API 自动化：验证双 DSL、一次生成/链接、发现可运行用例、执行计划预览、Browser 观察结果提交和状态；
5. 报告和交接：读取运行、生成报告、生成交接；
6. PingCode Bug：读取字段、重复检查、创建预览、授权创建；
7. 回归：候选发现、回归计划预览、授权执行、结果读取。

读取、预览和校验工具不得产生外部写入。所有有副作用的工具应使用结构化输入，返回机器可读的授权摘要、影响范围和稳定操作 ID。

## 12. 授权与安全边界

### 12.1 不需要逐次确认

- 读取本地需求、用例、配置、报告和交接文件；
- 读取 PingCode 需求或 Bug；
- 生成本地草稿、执行计划和 Bug 预览；
- 只读连接验证和重复项查询。

### 12.2 必须确认

- 首次创建或覆盖工作区公开资产；
- 执行 `mutating` 或 `destructive` 用例；
- 目标 URL 或 Origin 超出已配置白名单；
- 创建或修改 PingCode Bug；
- 未来任何 PingCode TestHub 写入或 Bug 状态更新。

一批已明确列出目标、环境、风险和 PingCode 写入范围的任务可以使用一次前置批量授权。授权不得扩展到计划外用例、域名或外部写入。

## 13. PingCode 凭据与数据

- 支持已验证的 Client Credentials 或现有 API Key 认证方式；
- 凭据值保存于操作系统 Keychain/凭据存储；
- `qa-auto.yaml` 仅保存凭据别名；
- 日志、报告、MCP 返回和异常必须统一脱敏；
- PingCode 字段使用 API 动态发现，不将客户自定义字段硬编码为全局默认；
- Bug 描述引用本地证据路径和摘要，不默认上传附件；
- 所有 PingCode 写入保存请求摘要、响应标识、时间和授权记录。

## 14. 报告与交接

每次运行必须生成：

- `run-plan.json`
- `raw-results.json`
- `report.json`
- `report.html`
- `junit.xml`
- `evidence/`
- `run.log`

回归运行还必须包含原 Bug 快照、回归范围和本次独立结论。报告按用例和步骤保留原始状态、耗时、错误、证据及来源追踪。

交接文档至少包含：

- 当前目标和需求来源；
- 已批准、草稿、弃用用例统计；
- 最近运行及失败摘要；
- PingCode Bug 对应关系；
- 未完成事项、阻塞和安全注意事项；
- 可由下一会话直接执行的建议命令或自然语言提示。

## 15. 非功能要求

- 可重复：相同配置、用例和目标版本应生成可比较结果；
- 可恢复：Codex 会话中断后可以从本地状态继续，不能依赖聊天上下文作为唯一事实来源；
- 可审计：生成、审核、执行和外部写入都有稳定 ID 与时间记录；
- 可移植：工作区资产可以进入版本控制，内部缓存可以重建；
- 安全：最小权限、凭据不落盘、Origin 白名单、无任意代码执行；
- 兼容：macOS 为首个正式支持平台，Linux 作为后续兼容目标；
- 质量：核心模块维持严格类型检查，单元、契约和集成测试覆盖关键失败路径；
- 性能：不含浏览器下载时，常规 MCP 工具启动和状态读取应在可交互时延内完成。

## 16. 交付阶段

### Phase 0：契约冻结

固化工作区、配置、用例、Web DSL、MCP 工具、授权和迁移契约，更新架构决策与开发计划。验收标准是机器可读 Schema、示例和契约测试通过，且与本 PRD 无冲突。

### Phase 1：插件运行时与工作区根目录

让已安装插件能够从任意用户工作区启动本地 MCP 服务，修正插件安装目录与用户工作区目录的边界，完成可重复打包和安装验证。

### Phase 2：初始化、配置与安全连接

实现工作区初始化、配置校验、Keychain 凭据、Origin 白名单和 PingCode 只读连接检查。

### Phase 3：需求与用例生成

实现本地文档/PingCode 来源读取、来源快照、用例生成、审核状态、增量更新、去重和追踪。

### Phase 4：Web/API DSL 与 Codex App Browser 编排

实现 Web/API DSL 验证、Browser Playwright 映射、exact-Origin 约束、观察结果校验、证据和确定性结果；插件不管理浏览器生命周期。

### Phase 5：执行编排、报告与交接

实现自动用例加载、计划预览、批量授权、本地报告、历史索引和交接材料。

### Phase 6：PingCode Bug 闭环

实现 Bug 字段发现、中文草稿、重复检查、授权创建和本地映射。

### Phase 7：PingCode Bug 回归

实现 Bug 选择、关联用例发现、独立回归计划、执行和报告；PingCode 状态发布继续保持关闭。

### Phase 8：加固与团队分发

完成跨工作区安装验证、安全审计、故障恢复、升级/迁移、团队私有 Marketplace 发布材料和用户文档。

## 17. MVP 验收场景

在一台没有 QA Auto 源码副本的受支持机器上，测试人员应能：

1. 安装 QA Auto 插件并在一个空测试工作区启动 Codex；
2. 运行初始化，得到标准目录和不含密钥的配置；
3. 配置本机 Web 环境、公网测试环境及 PingCode 凭据别名；
4. 指定需求文档，生成带来源追踪的用例并批准其中一部分；
5. 运行测试，系统只加载批准用例并通过 Codex App Browser Playwright API 执行 Web/API 资产；
6. 获得本地 HTML、JSON、JUnit、日志和失败截图；
7. 预览失败对应的 PingCode Bug，确认后创建且不产生明显重复项；
8. 在修复后指定该 Bug 执行回归，得到独立回归报告；
9. 生成不含秘密的交接文档，并在新 Codex 会话中继续工作。

## 18. 已确认决策

- 只做浏览器 Web 与同源 REST API 黑盒测试，暂不做移动端和桌面端应用；
- 测试目标支持本机浏览器环境与公网测试环境；
- v2 仅使用 Codex App 内置浏览器，不提供本地浏览器运行时或浏览器矩阵；
- 普通用户通过安装插件使用，无需先部署 QA Auto 源码；
- 用例和自动化采用本地、可审核资产；Playwright 仅指 Codex App Browser 暴露的控制 API；
- 测试报告与自动化证据保存在用户指定工作区；
- 失败可以在确认后提交为 PingCode Bug；
- 支持对测试人员指定的 PingCode Bug 进行本地独立回归；
- PingCode TestHub 写入和 Bug 状态自动更新不属于 MVP；
- 本 PRD 未留下会改变 Phase 0 实施方向的产品决策问题。
