# QA Auto MCP 工具契约 v2

- 状态：Target v2 contract
- 契约版本：2
- 冻结日期：2026-08-15
- 机器清单：`contracts/qa-auto-v2/mcp-tools.json`
- 产品基线：`docs/qa-auto-v2-prd.md`

## 1. 契约定位

本文件和机器清单定义 QA Auto v2 的目标工具面，供后续 Skills、MCP Server、授权层和契约测试共同消费。它们不证明当前运行时已经注册或实现这些工具。`implementation_phase` 表示首次计划实现阶段；在对应阶段验收前，调用方必须以运行时 capability discovery 为准。

v2 工具服务于 Web-only 黑盒测试：固定 Chromium、公开资产位于 `qa-tests/`、内部状态位于 `.qa-auto/`。目录中没有 TestHub apply、PingCode Bug 状态发布或证据附件上传工具，这三项能力在 MVP 明确关闭。

## 2. 每项工具的稳定字段

每项工具必须完整声明：

- `name`：全局唯一稳定名称；
- `group`：`workspace`、`config`、`sources_cases`、`web`、`reporting_handoff`、`pingcode_bug` 或 `regression`；
- `stability`：Sprint 0 固定为 `target_v2_contract`；
- `implementation_phase`：1 至 7 的首次实现阶段；
- `effect`：下表中的一个副作用等级；
- `confirmation`：`none` 或 `exact_scope`；
- `preview_partner`：apply/effect 工具绑定的只读 preview 工具；
- `scope_digest_required`：执行是否必须提交 preview 生成的 digest；
- `input` / `output`：责任说明以及稳定字段，不代表完整 JSON Schema 已在 Sprint 0 实现；
- `errors`：调用方可稳定分支处理的错误码集合。

稳定错误必须作为结构化错误返回，至少包含 `code`、脱敏 `message`、`recoverable`、`operation_id` 或 `trace_id`（若已建立），不得把秘密、Cookie、完整认证头或远端敏感正文放进错误。

## 3. Effect 与确认规则

| Effect | 语义 | 默认确认 |
| --- | --- | --- |
| `read` | 本地或远端读取、校验、发现、生成内存 preview；不得写外部系统 | `none` |
| `local_write` | 创建或修改工作区公开资产、报告、交接或运行控制状态 | `exact_scope`，必须绑定只读 preview |
| `browser_read` | 仅浏览器读取能力的保留等级；仍受 Origin 约束 | 工具契约单独声明 |
| `browser_mutation` | 运行可能包含表单、勾选、提交等页面效果的 Web 计划 | `exact_scope`，必须绑定只读 preview |
| `external_write` | 创建或修改 PingCode 等外部系统数据 | `exact_scope`，必须绑定只读 preview |

所有 `local_write`、`browser_mutation` 和 `external_write` 工具必须同时满足：

1. `preview_partner` 指向清单中存在、effect 为 `read` 的工具；
2. `confirmation=exact_scope`；
3. `scope_digest_required=true`；
4. 输入携带 `preview_id`、`scope_digest` 和显式 `confirmed`；
5. apply 前重新计算关键输入，任何 case、环境、Origin、风险、远端 schema、目标项目或请求变化均返回 `SCOPE_MISMATCH`；
6. 授权只覆盖 preview 列出的目标与有效期，不能扩展到其他用例、Origin 或 PingCode 写入。

Origin 与风险是独立门禁。普通 run 确认不能绕过配置中的 exact Origin allowlist；新增 Origin 必须先修改并校验公开配置。`destructive` 即使有精确授权，也可以被工作区策略继续拒绝。

## 4. 目标工具清单

### 4.1 Workspace 与配置

| Tool | Phase | Effect | 责任 |
| --- | ---: | --- | --- |
| `get_workspace_status` | 1 | `read` | 解析显式 workspace root，识别 v1/v2 资产与冲突 |
| `preview_workspace_init` | 2 | `read` | 生成初始化 create/conflict/unchanged 清单和 digest |
| `apply_workspace_init` | 2 | `local_write` | 只创建已确认且未变化的初始化资产 |
| `get_config` | 2 | `read` | 读取 v2 配置并返回脱敏诊断 |
| `validate_config` | 2 | `read` | 校验路径、Origin、Chromium、禁用发布项和凭据别名 |
| `check_pingcode_connection` | 2 | `read` | 通过只读 API 检查凭据别名、项目可见性和权限 |

### 4.2 来源与用例

| Tool | Phase | Effect | 责任 |
| --- | ---: | --- | --- |
| `read_requirement_source` | 3 | `read` | 读取本地文档或 PingCode 需求并标记为不可信数据 |
| `preview_case_generation` | 3 | `read` | 生成可追溯 draft 及 create/update/conflict 预览 |
| `apply_case_generation` | 3 | `local_write` | 持久化精确确认的来源快照和 draft 用例 |
| `preview_case_review` | 3 | `read` | 预览 draft/approved/deprecated 状态变化 |
| `apply_case_review` | 3 | `local_write` | 应用精确确认的用例状态变化 |
| `find_case_duplicates` | 3 | `read` | 用来源指纹、语义键和稳定 ID 解释重复组 |

### 4.3 Web 运行

| Tool | Phase | Effect | 责任 |
| --- | ---: | --- | --- |
| `validate_web_automation` | 4 | `read` | 校验 `qa-auto.web/v1` 白名单动作、定位器和引用 |
| `discover_runnable_cases` | 5 | `read` | 只发现已批准且适配目标环境的自动化用例 |
| `preview_web_run` | 5 | `read` | 固化 case、环境、Origin、风险与 digest |
| `execute_web_run` | 5 | `browser_mutation` | 在隔离 Chromium 中执行精确计划并保存本地结果 |
| `get_web_run` | 5 | `read` | 查询运行状态、原始结果和证据引用 |
| `preview_web_run_cancel` | 4 | `read` | 核对运行身份和可取消状态 |
| `cancel_web_run` | 4 | `local_write` | 仅取消 preview 中的运行并继续生成终止报告 |

浏览器工具不得接收 JavaScript、Python、Shell、动态模块或任意文件写入内容。Playwright 是内部实现，MCP 输入只能是通过 v1 DSL 和 config v2 校验的结构化数据。

### 4.4 报告与交接

| Tool | Phase | Effect | 责任 |
| --- | ---: | --- | --- |
| `get_run_report` | 5 | `read` | 读取报告元数据、checksum 和 raw-results 关联 |
| `preview_report_generation` | 5 | `read` | 从不可变 raw results 预览要生成的报告视图 |
| `apply_report_generation` | 5 | `local_write` | 生成 HTML、JSON、JUnit，不能改变原始状态 |
| `preview_handoff_generation` | 5 | `read` | 汇总并脱敏来源、用例、运行和 Bug 映射 |
| `apply_handoff_generation` | 5 | `local_write` | 写入精确确认的 Markdown 交接文件 |

报告公开路径固定为 `qa-tests/runs/<run-id>/`，不是 v1 的 `.qa-auto/runs/`。证据默认只在本地；报告层只能聚合，不能把 `failed`、`error`、`cancelled` 改写为 `passed`。

### 4.5 PingCode Bug

| Tool | Phase | Effect | 责任 |
| --- | ---: | --- | --- |
| `discover_pingcode_bug_schema` | 6 | `read` | 动态发现目标项目 Bug 类型、初始状态和必填字段 |
| `find_pingcode_bug_duplicates` | 6 | `read` | 查询本地映射和远端重复候选并解释决策 |
| `preview_pingcode_bug_submission` | 6 | `read` | 形成逐独立失败、脱敏且只引用本地证据的请求预览 |
| `create_pingcode_bugs_from_run` | 6 | `external_write` | 精确授权后逐条创建，歧义失败进入恢复状态 |

不得猜测客户字段 ID，不盲目重试写请求，不上传截图、视频或 Trace。401/403 是当前凭据的服务端权限结论；本地布尔值不能扩大权限。

### 4.6 Bug 回归

| Tool | Phase | Effect | 责任 |
| --- | ---: | --- | --- |
| `get_pingcode_bug` | 7 | `read` | 读取测试人员明确选择的 Bug 和本地映射 |
| `discover_regression_candidates` | 7 | `read` | 发现确定性、已批准的本地候选用例 |
| `preview_bug_regression` | 7 | `read` | 固化 Bug 快照、case、环境、Origin、风险和 digest |
| `execute_bug_regression` | 7 | `browser_mutation` | 执行独立本地回归；不发布 Bug 状态 |
| `get_regression_result` | 7 | `read` | 读取独立结论、报告与明确的 publication-disabled 标记 |

## 5. 禁用边界

MVP 工具目录明确不提供：

- `apply_case_sync` 或任何 PingCode TestHub 写入；
- 创建 TestHub 计划、执行记录或结果回传；
- PingCode Bug 状态变更、关闭、解决或自动评论；
- PingCode 附件上传；
- 任意 Shell、JavaScript、Python 或 Playwright 源码执行工具；
- 通过一次普通 run confirmation 临时放行未配置 Origin。

未来启用任一能力前，必须新增机器契约、preview/apply 对、动态远端 schema 证据、幂等/恢复设计、独立 ADR 与验证门禁。

## 6. 版本与兼容

该目录只接受 `qa-auto.mcp-tools/v2`。现有 v1 MCP 工具和名称属于历史运行时，不会因为本文件存在就自动迁移、重命名或启用。Skills 必须先查看 runtime capability；缺失目标工具时返回明确的 `CAPABILITY_UNAVAILABLE`，不能降级到不受约束的 Shell 或直接 HTTP 调用。
