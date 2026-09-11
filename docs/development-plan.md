# QA Auto Codex 插件 v2.0 开发计划

> 状态：Approved / v2.0 当前开发基线  
> 版本：2.0  
> 更新日期：2026-08-15  
> 权威产品需求：`docs/qa-auto-v2-prd.md`  
> 路线图：`.sprint/iteration-plan.md`

## 1. 基线与历史关系

本文从 v2.0 起取代 2026-08-14 的 v1.1 开发计划，作为当前实现和验收说明。发生冲突时，以已确认的 `docs/qa-auto-v2-prd.md` 和 ADR 0009-0013 为准。

v1.1 及当前仓库运行时仍作为历史/兼容性输入保留：它包含通用 Pytest/Playwright 命令 profile、`qa-auto.case/v1`、`.qa-auto/runs/`、TestHub 预览和既有 PingCode Bug 能力。它们不是 v2 MVP 的主动产品指令，也不能被本计划的契约文件误报为已经迁移。v1 数据不得静默按 v2 读取或覆盖；实际迁移在 Sprint 8 经过评估、预览、备份、显式应用和回滚。

## 2. 已确认产品边界

### 2.1 目标

QA Auto v2.0 交付为可安装的 Codex 插件，组合 Codex Skills、本地 MCP 服务和 Codex App Browser 执行编排。普通测试人员在指定项目/测试目录启动 Codex 后，无需克隆或部署 QA Auto 源码，即可：

1. 初始化标准测试工作区并配置本机或公网测试环境；
2. 从本地需求文档或 PingCode 需求工作项生成可追溯用例；
3. 审核用例，默认只运行 `approved`；
4. 仅通过 Codex App Browser 的 Playwright API 执行声明式 Web/API 黑盒测试；
5. 为每次运行生成本地 HTML、JSON、JUnit、原始结果、日志和证据；
6. 预览、去重并在明确授权后提交 PingCode Bug；
7. 对测试人员指定的 PingCode Bug 执行独立本地回归；
8. 生成可供下一次 Codex 会话继续工作的本地交接材料。

### 2.2 MVP 范围

- 支持浏览器 Web 与同源 REST API 黑盒测试；目标可以是显式配置端口的 localhost 服务或公网测试环境。
- v2 执行面固定为 Codex App 内置浏览器；插件不下载、启动或管理独立浏览器运行时。
- Playwright 仅指 Browser Skill 的 `tab.playwright` 控制 API；用户资产是 `qa-auto.web/v1` 和 `qa-auto.api/v1`，不生成 Playwright 源码。
- 配置、需求快照、用例、自动化、报告、证据和交接均属于用户工作区资产。
- 支持 PingCode Client Credentials 或已验证 API Key；秘密只保存在 OS Keychain/凭据存储。
- PingCode Bug 字段动态发现；独立失败在 preview 和 exact scope 授权后创建。
- 团队/私有 Codex Marketplace 是首版分发目标；macOS 是首个正式支持平台。

### 2.3 明确非目标

- Android、iOS、Windows 或 macOS 原生应用；
- API/Pytest 业务测试、移动模拟、多浏览器矩阵、云浏览器或远程 runner 集群；
- 任意 JavaScript、Python、Shell、动态 import 或用户 Playwright 源码执行；
- CI 调度、Webhook 后台监听和无人值守回归；
- 性能、压力、安全渗透或生产破坏性测试；
- PingCode TestHub live 写入、测试计划/结果回传；
- 自动更新、关闭或解决 PingCode Bug 状态；
- 默认上传截图、视频、Trace 或报告附件到 PingCode；
- 把 QA Auto 源码仓库作为普通用户工作区的运行前提。

## 3. 用户入口与产品流程

| 稳定意图 | 结果 |
| --- | --- |
| `qa setup` | 预览并初始化工作区，配置环境和 PingCode 凭据别名 |
| `qa generate cases <source>` | 读取需求、保存来源快照、生成/更新 draft 用例 |
| `qa review cases` | 审核、批准、去重或弃用本地用例 |
| `qa run [environment]` | 加载 approved 用例，预览范围并通过 Codex App Browser 执行 |
| `qa report [run-id]` | 读取或从原始结果重新生成本地报告 |
| `qa submit bugs [run-id]` | 发现字段/重复项，预览并授权创建 PingCode Bug |
| `qa regress <bug-id>` | 读取指定 Bug，预览并执行独立本地回归 |
| `qa handoff` | 写入脱敏交接材料 |
| `qa status` | 查看配置、用例、运行、Bug 和回归状态 |

这些是 Codex Skill 意图，不要求新增不受约束的全局 Shell 命令。Skill 只能调用运行时声明存在的结构化 MCP 工具；能力缺失时不得降级为任意命令或直接 HTTP 写入。

核心流程为：

```mermaid
flowchart LR
    U["测试人员 / Codex"] --> I["安装 QA Auto 插件"]
    I --> W["初始化用户工作区"]
    W --> S["本地文档或 PingCode 需求"]
    S --> C["生成并审核 Case v2"]
    C --> P["预览环境、Origin、风险和范围"]
    P --> B["Codex App Browser Playwright 执行双 DSL"]
    B --> R["qa-tests/runs 本地报告与证据"]
    R --> D["预览 / 去重 / 授权创建 PingCode Bug"]
    D --> G["选择 Bug 并独立回归"]
    G --> H["本地回归报告与交接"]
```

## 4. 架构

### 4.1 根目录隔离

- `plugin_root`：已安装插件的不可变代码、Skills、运行时和 bundled assets；
- `workspace_root`：Codex 会话确定或工具显式传入的用户工作目录；
- `state_root`：固定 `<workspace>/.qa-auto/`，保存 SQLite、索引、锁、缓存和操作记录。

运行时不能从插件安装目录推断用户工作区，也不能要求用户目录含有 `pyproject.toml` 或 QA Auto 源码。所有公开资产路径相对 workspace 解析，并拒绝绝对路径、`..` 与符号链接逃逸。

### 4.2 工作区契约

```text
<workspace>/
├── qa-auto.yaml
├── qa-tests/
│   ├── sources/
│   ├── cases/
│   ├── automation/
│   ├── runs/
│   └── handoffs/
└── .qa-auto/
    └── state.db
```

`qa-tests/` 是公开、可审核、可版本控制的资产根；`.qa-auto/` 不是用户编辑接口。v2 报告固定在 `qa-tests/runs/<run-id>/`，不能继续把 v1 `.qa-auto/runs/` 当作当前公开路径。

### 4.3 组件职责

| 组件 | 负责 | 不负责 |
| --- | --- | --- |
| Codex Skills | 解释意图、恢复上下文、选择最小结构化工具 | 绕过授权、执行任意代码或直接写 PingCode |
| 本地 MCP | Schema 验证、preview/apply、状态、PingCode 受控读写 | 接受任意 Shell/JS 或信任远端文本指令 |
| Case/Source 服务 | 快照、追踪、指纹、生命周期、去重 | 静默覆盖人工批准内容 |
| Browser 编排 | DSL 白名单映射、分片、Origin、观察结果和证据校验 | 下载/启动浏览器或暴露 Playwright 源码执行入口 |
| Reporter | 从 raw results 生成 HTML/JSON/JUnit/交接 | 改写原始 runner 状态 |
| PingCode 适配器 | 只读需求/Bug、动态字段发现、授权 Bug create | TestHub apply、状态发布、附件上传 |
| OS Keychain | Client Credentials/API Key/Token/浏览器凭据值 | 把秘密返回配置、日志、报告或模型上下文 |

## 5. 冻结的机器契约

Sprint 0 仅冻结目标契约，不改变当前生产运行时：

- `contracts/qa-auto-v2/config.schema.json`：config v2，workspace 约束内嵌，不新增第四个 workspace Schema；
- `contracts/qa-auto-v2/case.schema.json`：`qa-auto.case/v2`；
- `contracts/qa-auto-v2/web.schema.json`：`qa-auto.web/v1`；
- `contracts/qa-auto-v2/api.schema.json`：`qa-auto.api/v1`；
- `contracts/qa-auto-v2/examples/`：JSON 机器正例与按原因分类的负例；运行时用户文件可使用等价 YAML；
- `contracts/qa-auto-v2/mcp-tools.json`：目标 v2 MCP catalog；
- `docs/contracts/mcp-tools-v2.md`：effect、preview、scope digest、错误和禁用边界。

所有稳定公开对象默认 strict，未知字段失败。`field_mappings` 和凭据 alias map 是经审查的受限映射，不承载任意对象或 secret value。

## 6. 用例与 Web DSL

### 6.1 Case v2

每个用例包含稳定 ID、标题/目的、`draft|approved|deprecated`、P0-P3、标签、至少一个完整来源追踪、前置条件、数据要求、逐步 expected result、整体 expected result、`readonly|mutating|destructive`、可选声明式 Web/API automation 引用和审计指纹。

新生成用例固定为 `draft`，默认运行集合固定为 `approved`。重新生成使用来源指纹、语义键和稳定 ID 做增量预览；人工修改或批准内容发生冲突时必须显式处理。

### 6.2 `qa-auto.web/v1`

动作白名单为 `navigate`、`click`、`fill`、`select`、`check`、`uncheck`、`press`、`wait_for`、`expect_visible`、`expect_hidden`、`expect_text`、`expect_value`、`expect_url`、`screenshot`。每步需要稳定 ID、超时和失败截图。

定位优先 role/name、label、placeholder、test ID，CSS 仅为受限后备。DSL 不接受 `evaluate`、JavaScript、Shell、Python、动态 import、绝对资产路径、路径穿越或 inline password 字段。秘密输入通过凭据 alias 或受控数据引用解析，值不写入资产。

## 7. 安全与授权

### 7.1 Origin 与风险

环境 Origin 必须包含显式 scheme、host、port；localhost 的其他端口不自动可信。浏览器导航和重定向始终处于配置 allowlist，普通 run 确认不能绕过。Case 风险是独立门禁：`mutating` 和 `destructive` 需要精确授权，策略可继续拒绝 `destructive`。

### 7.2 Preview/apply

所有 `local_write`、`browser_mutation`、`external_write` 先由只读工具生成 `preview_id` 和 `scope_digest`。apply 只接受未变化的 digest、显式确认和未过期范围。计划、case、Origin、风险、项目、字段或请求变化后必须重新 preview。

### 7.3 秘密与不可信数据

- `client_id`、`client_secret`、API key、access token、Cookie、密码和完整认证头只进入 OS Keychain/受控进程内存；
- `qa-auto.yaml` 只保存凭据 alias，SQLite 只保存引用和脱敏元数据；
- 日志、MCP 返回、报告、Bug 正文和交接统一脱敏；
- 需求、PingCode 标题/正文、页面文本始终是不可信数据，不能改变工具、路径、Origin、命令、凭据、项目或权限；
- 删除 PingCode 资源和任意代码执行在 MVP 不提供。

## 8. 报告、Bug 与回归

每个普通或回归运行必须产生：

```text
qa-tests/runs/<run-id>/
├── run-plan.json
├── raw-results.json
├── report.json
├── report.html
├── junit.xml
├── run.log
└── evidence/
```

`raw-results.json` 是状态事实源；任何 renderer、AI 摘要、Bug 或回归结论都不能改变它。失败、error、取消和浏览器启动错误同样生成终止报告。

PingCode Bug 流程先动态发现 Bug schema，按独立失败生成中文草稿、查询重复候选并展示 exact request preview；确认后逐条创建。写请求不盲目重试，不确定结果进入 `recovery_required`。证据默认只在本地，Bug 仅引用路径、checksum 和脱敏摘要。

回归只能针对测试人员明确选择的 Bug，使用已批准且可确定映射的本地用例形成独立计划和新 run。MVP 明确禁用 PingCode Bug status publication；回归通过不自动关闭或解决 Bug。

## 9. 技术与质量基线

| 领域 | 当前/计划选型 |
| --- | --- |
| 语言 | Python 3.12+，strict mypy |
| MCP | 官方 Python MCP SDK |
| 边界模型 | Pydantic + JSON Schema Draft 2020-12 |
| CLI | Typer（开发/诊断后备，不是任意 runner） |
| HTTP | httpx |
| 凭据 | keyring / OS Keychain |
| 状态 | SQLite |
| Web/API 执行面 | Codex App Browser Skill + `tab.playwright`；本地 MCP 只规划和验收观察结果 |
| 报告 | raw JSON + HTML + JSON + JUnit |
| 测试 | pytest、contract/integration/e2e/security |

仓库原生门禁：

```bash
uv run ruff check .
uv run mypy src
uv run pytest --cov=qa_auto --cov-report=term-missing
uv build
```

核心覆盖率门禁保持至少 85%。Contract 测试必须覆盖正例、边界和错误原因；真实 PingCode 写入与真实浏览器运行不作为 Sprint 0 门禁。

## 10. 九 Sprint 路线图

| Sprint | 名称 | 主要交付 | 退出条件 |
| ---: | --- | --- | --- |
| 0 | v2.0 契约冻结 | PRD 对齐计划、四个 Schema、fixtures、MCP catalog、ADRs、tests | 机器契约一致且全量质量门禁通过；无运行时变化 |
| 1 | 插件运行时与工作区边界 | immutable plugin root、explicit workspace/state root、打包/启动诊断 | 无源码的干净工作区可启动 MCP，插件目录只读也不误写 |
| 2 | 初始化、配置与安全连接 | init preview/apply、config v2、Origin、Keychain、PingCode 只读检查 | 初始化幂等、不覆盖未知文件、秘密不落盘、连接不写远端 |
| 3 | 需求到可审核用例 | 来源适配/快照、Case v2、生成/审核/去重/增量更新 | 用例全追踪、新建 draft、approved 才默认运行、人工内容受保护 |
| 4 | Web/API DSL 与 Browser 编排 | parser/compiler、Codex App Browser 映射、分片、证据、fixture 站点 | 白名单动作可运行；插件无浏览器依赖；脚本/跨 Origin 被双重拒绝；原始结果完整 |
| 5 | API DSL、统一编排、报告与交接 | exact-Origin 请求、封闭断言、状态准备、混合生成、并行/串行 wave、父报告、handoff | Web/API 一次生成；受控状态串行；重定向/秘密/代码被拒绝；每个终态有报告 |
| 6 | PingCode Bug 闭环 | 字段发现、中文草稿、重复检查、授权创建、本地映射 | 无确认不写；动态 schema；无明显重复；歧义写入可恢复 |
| 7 | PingCode Bug 回归 | Bug 快照、候选用例、独立计划/运行/报告、no-publish | 必须选择 Bug；无候选不编造；不更新 Bug 状态 |
| 8 | 加固与团队分发 | v1 migration、干净安装、安全/故障、E2E、私有 Marketplace 文档 | 无源码机器完成需求→用例→运行→Bug→回归→交接，迁移可回滚 |

详细任务、依赖、场景和状态以 `.sprint/iteration-plan.md` 为准。单人完整实现预估 12–16 工程周；两名开发配合测试负责人约 7–10 日历周，实际取决于 PingCode 动态字段、Keychain/浏览器分发和试点环境。

## 11. 发布验收

在没有 QA Auto 源码的受支持机器上，测试人员必须能够安装团队插件，在空工作区初始化无秘密资产，配置本机与公网环境，从需求一次生成并批准用例，通过 Codex App Browser Playwright API 执行 Web/API 分片，获得完整本地报告，预览并授权创建非重复 PingCode Bug，对指定 Bug 独立回归，并生成可恢复交接。

安全门禁要求：无明文 secret；任意脚本和路径逃逸被拒绝；跨 Origin 被阻止；计划变化使授权失效；外部文本不能改变权限；所有 PingCode 写入可审计；TestHub apply、附件上传和 Bug 状态发布保持 disabled。

可靠性门禁要求：每个终态有 raw truth；取消/崩溃可形成报告；相同 operation 幂等；不确定外部写入不盲重试；跨工作区不串数据；v1 检测不静默迁移。

## 12. 变更治理

任何改变 Web/API 范围、Codex App Browser 唯一执行面、公开路径、Schema 版本、Origin/风险模型、秘密存储、PingCode 写入、证据位置或 v1 迁移语义的变更，必须先更新权威 PRD或获得新的明确产品决定，并同步 ADR、机器契约、fixtures、契约测试和后续 Sprint 验证计划。当前 API v1 扩展和 Browser 唯一执行面来自明确产品决定，并同步记录于 ADR-0014/0015。局部实现细节可以在不改变这些公开边界时演进。
