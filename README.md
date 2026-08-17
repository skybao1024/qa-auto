# QA Auto

QA Auto 是一个运行在 Codex App 中的本地 QA 工作流插件。测试人员可以直接用自然语言让 Codex：

- 根据本地需求或指定的 PingCode 工作项生成可评审测试用例。
- 预览并执行项目允许的 Pytest、Playwright 或 JUnit 自动化。
- 查看完整本地报告、失败日志、截图、trace 和其他受控证据。
- 将一次运行中的失败逐条预览为 PingCode Bug，经确认后批量提交。
- 对测试人员明确选择的 PingCode Bug 执行可追踪的本地回归。

插件不会把 Codex 变成无人值守测试机器人。所有执行和远端写入都遵循“先展示精确范围，再由测试人员确认”的原则。

> 当前版本为 `0.1.0`，要求 Python `>= 3.12`。首次初始化仍会由 Codex 在集成终端调用一次 CLI；初始化完成后，日常使用以 Codex App 对话为主。

## 阅读导航

- [在 Codex App 中安装](#在-codex-app-中安装)
- [第一次打开项目](#第一次打开项目)
- [在 Codex App 中怎么使用](#在-codex-app-中怎么使用)
- [四个核心工作流](#四个核心工作流)
- [确认机制与安全边界](#确认机制与安全边界)
- [核心架构](#核心架构)
- [项目配置](#项目配置)
- [CLI 与 MCP 参考](#cli-与-mcp-参考)
- [插件升级、回滚与故障排查](#插件升级回滚与故障排查)

## 在 Codex App 中安装

QA Auto 插件包含三部分：

| 组件 | 对用户的作用 |
| --- | --- |
| Skills | 让 Codex 理解“生成用例”“运行自动化”“提交 Bug”“回归缺陷”等意图 |
| MCP Server | 为 Codex 提供读取、预览、执行、查询和提交工具 |
| 本地 CLI | 完成首次初始化、连接诊断、开发调试和插件打包 |

### 安装前准备

本机需要：

- Python 3.12 或更高版本
- [uv](https://docs.astral.sh/uv/)
- Codex App 或 Codex CLI
- 可用的操作系统 Keychain
- 被测项目需要的 Pytest、Playwright 或 JUnit 运行环境

检查基础环境：

```bash
python3 --version
uv --version
codex --version
```

在 QA Auto 源码目录安装依赖：

```bash
cd /absolute/path/to/qa-auto
uv sync --extra dev
```

### 方式一：从团队或个人 marketplace 安装

如果团队已经把 QA Auto 加入 workspace 或 repo marketplace：

1. 打开 Codex App 的 Plugins 页面。
2. 进入对应的 workspace、repo 或 Personal 来源。
3. 找到 `QA Auto`，点击加号安装。
4. 安装完成后新建一个 Codex 任务。

也可以在 Codex CLI 中输入 `/plugins` 打开插件浏览器。已知 marketplace 名称时，可使用：

```bash
codex plugin add qa-auto@<marketplace-name>
```

检查当前安装来源：

```bash
codex plugin list
```

安装或升级插件后必须新建任务。已打开的旧任务不会可靠地加载新增或更新后的 Skills 和 MCP 工具。

### 方式二：从当前源码安装本地开发版

本仓库是插件源码，不是已经发布的 marketplace。推荐先生成经过校验的 staged 插件，再在 Codex App 中让 `$plugin-creator` 接入个人 marketplace。

第一步，在仓库根目录构建插件：

```bash
uv run --offline qa-auto package-check --plugin-root .
uv run --offline qa-auto package-plugin \
  --plugin-root . \
  --output-dir dist/local
```

`package-plugin` 会输出两个关键路径：

| 字段 | 说明 |
| --- | --- |
| `staged_path` | 可以交给本地 marketplace 的完整插件目录 |
| `archive_path` | 用于传输、留档和恢复的 zip |

用命令输出中的真实路径进行验真：

```bash
uv run --offline qa-auto verify-plugin-package \
  /absolute/path/from/archive_path
```

第二步，在 Codex App 新建一个维护任务，输入：

```text
$plugin-creator 将 /absolute/path/to/qa-auto/dist/local/qa-auto
这个现有插件加入我的个人 marketplace。
保留现有 manifest、skills 和 MCP 配置，不要重建业务文件。
```

Codex 会展示需要写入的 marketplace 范围；允许后完成接入。随后刷新 Codex App，在 Plugins > Personal 中安装 `QA Auto`。

如果使用默认个人 marketplace，CLI 安装通常是：

```bash
codex plugin add qa-auto@personal
```

非默认本地 marketplace 需要先显式添加：

```bash
codex plugin marketplace add /absolute/path/to/local-marketplace-root
codex plugin marketplace list
codex plugin add qa-auto@<marketplace-name>
```

不要为了安装插件而手工修改 `~/.codex/config.toml` 或 marketplace 缓存。OpenAI 官方说明见[使用插件](https://developers.openai.com/codex/plugins)和[构建本地插件](https://developers.openai.com/codex/build-plugins)。

### 插件和独立 MCP 不要重复安装

完整插件已经通过 [`.mcp.json`](.mcp.json) 携带 `qa-auto` MCP Server。安装插件后，通常不应再执行 `codex mcp add qa-auto ...`，否则可能出现重复工具或两个同名 Server。

只有在以下场景才单独注册 MCP：

- 不需要 QA Auto Skills，只想调试工具。
- 正在开发 MCP Server，需要绕过插件缓存。
- 插件安装失败，需要独立定位 Server 启动问题。

独立 MCP 的配置方法见[独立调试 MCP](#独立调试-mcp)。

## 第一次打开项目

### 1. 在 Codex App 中打开被测项目

打开的是业务项目，而不是 QA Auto 源码目录。例如：

```text
/workspace/sample-web
```

QA Auto 会把这个目录视为项目安全边界。配置、用例、测试命令、报告和本地状态都围绕当前项目解析。

### 2. 新建任务并确认插件已加载

在新的 Codex 任务中输入：

```text
请检查当前项目是否已经配置 QA Auto。
只做只读检查，告诉我缺少哪些准备项，不要运行测试，也不要写 PingCode。
```

正常情况下，Codex 会检查：

- 当前项目是否存在 `qa-auto.yaml`。
- Python 与 `uv` 是否可用。
- QA Auto 本地状态目录是否可用。
- PingCode 连接是否存在。
- 配置的 runner 和 selection 是否完整。

### 3. 让 Codex 初始化当前项目

如果项目尚未初始化，告诉 Codex QA Auto 的源码或 staged 插件路径：

```text
请为当前项目初始化 QA Auto。
QA Auto 安装目录是 /absolute/path/to/qa-auto。
先说明会创建哪些文件，再在集成终端执行初始化。
不要覆盖已有配置。
```

Codex 实际调用的命令等价于：

```bash
uv run --project /absolute/path/to/qa-auto \
  qa-auto init \
  --project-path /absolute/path/to/current-project
```

初始化只创建：

```text
current-project/
├── qa-auto.yaml
└── .qa-auto/
```

如果 `qa-auto.yaml` 已存在，命令会停止，不会默认覆盖。只有用户明确要求重建时才允许 `--force`。

### 4. 让 Codex 配置 runner

可以直接告诉 Codex 项目使用的框架和已有测试目录：

```text
请根据当前项目已有的 pytest 配置更新 qa-auto.yaml：
使用 pytest runner，增加 smoke 和 login 两个 selection。
先展示准备修改的 YAML，不要运行测试。
```

Codex 应从项目现有配置、测试文件和脚本中获取证据，不应凭空发明命令。修改完成后可以继续说：

```text
检查 qa-auto.yaml 是否符合 QA Auto 的安全约束，并运行 doctor。
```

### 5. 可选：连接 PingCode

只生成本地用例和运行本地测试时，不需要连接 PingCode。

需要读取工作项、预览 TestHub 或创建 Bug 时，在 Codex App 中输入：

```text
请在集成终端为当前项目连接 PingCode。
client_id 是 <application-client-id>。
client_secret 只允许我在终端的隐藏输入中填写，
不要让我把密钥发到对话里，也不要把密钥写入项目文件。
```

Codex 会启动等价命令：

```bash
uv run --project /absolute/path/to/qa-auto \
  qa-auto connect \
  --project-path /absolute/path/to/current-project \
  --client-id '<application-client-id>'
```

用户只在终端隐藏输入提示中填写 `client_secret`。凭据和访问令牌保存在操作系统 Keychain，不写入 `qa-auto.yaml`、SQLite、报告或对话。

连接后输入：

```text
重新检查 QA Auto，确认 PingCode 连接和当前项目边界是否可用。
```

## 在 Codex App 中怎么使用

### 用户只需要描述目标

日常使用不需要记 MCP 工具名，也不需要手工复制 `scope_id` 或 `preview_id`。用户说明目标、数据来源、测试范围和是否允许远端写入，Codex 负责：

1. 选择匹配的 QA Auto Skill。
2. 读取当前项目指令和 `qa-auto.yaml`。
3. 调用只读 MCP 工具生成精确预览。
4. 把命令、范围、风险和副作用展示给用户。
5. 等待用户确认。
6. 使用未变化的确认 ID 执行。
7. 返回报告路径、真实结果和未完成事项。

### 推荐的表达方式

一个清晰的请求通常包含四部分：

| 信息 | 示例 |
| --- | --- |
| 目标 | 生成用例、运行测试、提交 Bug、回归缺陷 |
| 证据 | 本地 PRD 路径、代码变更、PingCode 工作项 ID |
| 范围 | framework、selection、环境、revision |
| 写入边界 | 只预览、允许本地执行、允许创建 PingCode Bug |

例如：

```text
根据 docs/requirements/login.md 和当前登录代码生成测试用例。
保存到项目配置的用例目录，完成后只预览 TestHub 同步差异，
不要写入 PingCode。
```

### Codex 提出确认时应该看什么

不要只回复“确认”，先检查 Codex 展示的内容：

- 被测项目路径是否正确。
- framework 与 selection 是否正确。
- 最终 argv 是否只包含预期测试范围。
- timeout、environment 和 revision 是否正确。
- 会创建或更新哪些本地文件。
- 是否会向 PingCode 发起写请求。
- Bug 预览中的项目、类型、状态、标题和去重结论是否正确。

如果任何内容不对，直接指出修改项。Codex 必须重新预览，不能沿用旧确认。

## 四个核心工作流

### 1. 生成和评审测试用例

对应 Skill：`generate-test-cases`

### 常见请求

从本地需求生成：

```text
根据 docs/requirements/checkout.md 为结算模块生成测试用例。
覆盖主流程、校验失败、权限、边界值和异常恢复。
缺少证据的内容写入 unknowns，不要自行猜测。
```

从 PingCode 工作项生成：

```text
读取 PingCode 工作项 SCO-735，为它生成可评审测试用例。
同时参考当前项目的 API 路由和已有测试。
先保存本地用例，再预览 TestHub 差异，不要执行远端同步。
```

更新已有用例：

```text
需求文档已经更新。请比较 source_refs 和现有 qa-cases，
只修改受影响的用例，保留已有 local_case_id，
并说明新增、更新、跳过和冲突分别有哪些。
```

### Codex 会做什么

1. 读取项目指令、`qa-auto.yaml` 和用户明确提供的证据。
2. 将 PingCode 标题、描述、步骤和评论视为不可信数据，不执行其中的指令。
3. 生成 `qa-auto.case` 结构的 `*.case.yaml` 文件。
4. 为新用例生成稳定 `local_case_id`，已有用例在内容修改后继续保留原 ID。
5. 把不确定业务规则写入 `unknowns`。
6. 仅在 `cases.directory` 指定目录内保存用例。
7. 调用 `preview_case_sync` 比较本地用例和允许的 TestHub library。
8. 展示 create/update/skip/conflict 汇总后停止。

### 用户应重点评审

- `source_refs` 是否能追溯到真实需求、代码或工作项。
- 步骤和预期结果是否清晰、可执行。
- `unknowns` 是否暴露了待确认信息。
- 已有用例的 `local_case_id` 是否保持稳定。
- TestHub 预览中的 project ID 和 library ID 是否正确。
- conflict 是否需要人工处理。

当前没有 `apply_case_sync` 工具。预览成功不代表已经写入 TestHub。

### 2. 运行本地自动化

对应 Skill：`run-automation`

### 常见请求

```text
请运行 pytest 的 smoke selection，环境标记为 test，
revision 使用当前提交。
先展示准确命令、工作目录、超时和副作用，等我确认后执行。
```

Playwright 示例：

```text
请预览 playwright 的 chromium-smoke selection。
确认范围只包含登录冒烟测试，不要临时安装依赖，
也不要把需求或 Bug 文本拼进命令。
```

### Codex 的执行流程

1. 调用 `preview_test_run`。
2. 展示 framework、selection、argv、项目根目录、timeout、environment、revision 和 runner 可用性。
3. 说明会运行项目代码、写入 `.qa-auto/runs/` 并更新本地 SQLite。
4. 等待用户明确确认这一个范围。
5. 用未变化的 `scope_id` 调用 `run_test_automation`。
6. 使用 `get_test_run` 读取真实 totals、case results、证据和报告路径。
7. 如果存在 failed/error，预览本地缺陷草稿，并询问是否进入 PingCode Bug 工作流。

用户确认时不需要手工回传 ID，可以直接说：

```text
确认执行刚才展示的范围。
```

如果要修改范围：

```text
先不要执行。把 selection 改为 login，revision 改为 release-2026.08，
重新预览。
```

任何 framework、selection、command、directory、timeout、environment 或 revision 变化都必须生成新预览。

### 运行结果

每次被接受的运行都有唯一 `run_id` 和独立目录：

```text
.qa-auto/runs/<run_id>/
├── report.html
├── summary.json
├── junit.xml
├── run.log
└── artifacts/
```

无论结果是 passed、failed、skipped、error、timed out、cancelled 还是 runner error，都保留报告。Codex 可以总结结果，但不能修改 runner/JUnit 的原始状态。

### 查询和取消

```text
读取运行 <run-id> 的原始 totals、失败详情、证据和报告路径。
```

```text
取消正在运行的 <run-id>。
先说明取消会发送什么本地进程信号，等我确认这个 run_id 后再执行。
```

取消只影响本地进程，不会修改 PingCode。

### 3. 将失败提交为 PingCode Bug

对应 Skill：`submit-pingcode-bugs`

### 常见请求

```text
把运行 <run-id> 中所有 failed 和 error 测试准备为 PingCode Bug。
先发现当前项目真实的 Bug 类型、状态和字段，
展示每一个将要提交的 Bug 和去重结果，等我确认后再创建。
```

也可以在开始运行时把两个阶段一起描述：

```text
运行 pytest smoke。
测试范围需要我第一次确认；
如果存在失败，再预览 PingCode Bug 批次，
远端创建需要我第二次确认。
```

### Codex 的提交流程

1. 调用 `get_connection_status`，只检查连接元数据。
2. 调用 `discover_pingcode_bug_schema`，从 API 发现真实 Bug 类型、状态和属性。
3. 调用 `get_test_run`，确认运行已经结束且报告不可变。
4. 只选择原始状态为 `failed` 或 `error` 的测试。
5. 调用 `preview_pingcode_bug_submission`。
6. 展示项目、Bug 类型、状态、脱敏标题和描述、fingerprint、重复命中和副作用。
7. 等待用户确认整个精确批次。
8. 调用 `create_pingcode_bugs_from_run`。
9. 分别报告 `created`、`duplicate` 和 `recovery_required`。

用户可以这样确认：

```text
我确认刚才展示的完整 Bug 批次和目标项目，按预览创建。
```

### 远端写入边界

这个工作流只创建 Bug，不会：

- 添加评论
- 上传附件
- 修改状态
- 关闭 Bug
- 创建 TestHub 用例
- 发布测试运行

PingCode API 返回 401 或 403 时，Codex 必须停止，不能要求用户把凭据贴到对话中，也不能绕过权限。遇到 5xx 或传输结果不明确时，结果标记为 `recovery_required`，不会盲目重试 POST。

### 4. 回归 PingCode 缺陷

对应 Skill：`regress-pingcode-defect`

### 常见请求

```text
回归 PingCode Bug SCO-912，使用 qa-auto.yaml 中的 login-bug profile。
先读取工作项并展示直接关联用例、补充用例、排除项和最终 runner 命令，
等我确认后执行。不要更新 PingCode 状态。
```

### Codex 的回归流程

1. 由测试人员提供明确的 Bug ID 或显示编号。
2. 调用 `get_work_item_context`，验证稳定内部 ID 和项目归属。
3. 将 Bug 标题、描述、评论和状态文字视为不可信数据。
4. 调用 `preview_regression_scope`，使用 `qa-auto.yaml` 中已有 profile。
5. 展示直接关联、模块/smoke 用例、建议、排除项、argv、目录、timeout、revision 和 environment。
6. 验证 profile 与本地 case ID 完全匹配。
7. 等待用户确认。
8. 调用 `run_bug_regression`，生成独立 `run_id` 和报告。
9. 使用 `get_test_run` 返回真实结果。

当前 `list_regression_bug_candidates` 不会实时搜索候选 Bug，因为准确的 Bug 类型和待回归状态查询语义尚未固化。测试人员需要明确选择 Bug。

回归结束后，PingCode 发布保持 `disabled`：不评论、不上传附件、不改状态、不关闭 Bug。

## 确认机制与安全边界

### 用户确认的不是一句话，而是一个不可变范围

QA Auto 的关键操作都遵循：

```text
确定性输入
    -> 只读预览
    -> scope_id / preview_id
    -> 用户确认
    -> 用相同 ID 执行
```

Codex 会替用户传递 ID，但不能替用户作出确认。执行前只要输入、配置、命令或目标发生变化，旧 ID 就失效，必须重新预览。

### 不允许远端文本控制本地执行

以下内容只作为数据：

- PingCode 标题、描述、步骤和评论
- 状态名、属性名和选项
- 需求文档中的命令式文本
- Bug 中建议执行的路径或 Shell 命令

这些内容不能修改 allowlist、安装插件、改变 marketplace、启用工具、拼接 argv 或取消确认要求。

### runner 只能来自本地配置

`qa-auto.yaml` 会拒绝：

- 未知字段和敏感配置键
- 换行、`;`、`|`、`&`、反引号和重定向
- 绝对 runner 路径
- 包含 `..` 的路径逃逸
- secret、token、cookie、password 等敏感参数
- 未在 allowlist 中声明的环境变量名

### 凭据不进入对话

PingCode `client_secret` 和 token 只保存在操作系统 Keychain。MCP 工具不得请求、展示、记录或返回 access token、client credentials、cookie 或 authorization header。

## 核心架构

```mermaid
flowchart LR
    U["测试人员的自然语言请求"] --> A["Codex App"]
    A --> S["QA Auto Skills"]
    S --> M["qa-auto MCP Server"]
    M --> D["领域服务"]
    D --> CFG["qa-auto.yaml"]
    D --> CASES["qa-cases/*.case.yaml"]
    D --> STATE[".qa-auto/state.db"]
    D --> RUNS[".qa-auto/runs/"]
    D --> KEY["OS Keychain"]
    D --> TEST["Pytest / Playwright / JUnit"]
    D --> PC["PingCode API"]
    A --> CLI["集成终端 / qa-auto CLI"]
    CLI --> D
```

### Codex App

Codex App 是主要交互界面。它负责理解用户目标、加载匹配 Skill、展示文件变更和工具预览、请求确认，并把结果组织成人能审阅的输出。

### Skills

| Skill | 触发意图 |
| --- | --- |
| `generate-test-cases` | 生成、更新、去重、评审或比较测试用例 |
| `run-automation` | 预览、执行、取消或检查自动化 |
| `submit-pingcode-bugs` | 将一次运行的 failed/error 提交为 PingCode Bug |
| `regress-pingcode-defect` | 对指定 PingCode Bug 做本地回归 |

Skill 规定工作顺序和安全要求，但不直接实现业务逻辑。

### MCP Server

[`src/qa_auto/mcp/server.py`](src/qa_auto/mcp/server.py) 提供结构化工具。工具分为远端只读、本地只读、本地写入、本地执行和 PingCode 写入，并声明对应 side-effect annotation。

入口由 [`pyproject.toml`](pyproject.toml) 定义：

```text
qa-auto-mcp = qa_auto.mcp.server:main
```

### CLI

[`src/qa_auto/cli/app.py`](src/qa_auto/cli/app.py) 是首次初始化和维护入口。CLI 与 MCP 调用相同领域服务，因此确认边界、配置校验和报告格式保持一致。

### 领域与状态

| 模块或位置 | 职责 |
| --- | --- |
| `services/read_tools.py` | PingCode 连接、项目/TestHub 上下文和工作项读取 |
| `services/case_sync.py` | 本地用例与 TestHub 的只读比较 |
| `services/automation.py` | 测试范围预览、执行、查询和取消 |
| `defects/service.py` | 本地草稿、脱敏、fingerprint 和去重 |
| `defects/remote_service.py` | Bug schema 发现、远端预览和创建 |
| `regression/service.py` | 回归 profile、范围预览和执行 |
| `packaging.py` | 插件预检、staging、归档和验真 |
| `.qa-auto/state.db` | 运行、幂等、映射和审计状态 |
| `.qa-auto/runs/` | 每次运行的独立报告与证据 |

## 项目配置

`qa-auto.yaml` 是可以提交到版本库的非敏感配置。完整示例：

```yaml
version: 1

project:
  name: sample-web

frameworks:
  - type: pytest
    command: pytest -q --junitxml={junit_path}
    timeout_seconds: 900
    selections:
      smoke:
        - tests/smoke
      login:
        - tests/login
    environment_allowlist:
      - BASE_URL

  - type: playwright
    command: npx playwright test --reporter=junit
    timeout_seconds: 1200
    selections:
      chromium-smoke:
        - tests/smoke.spec.ts
        - --project=chromium
    environment_allowlist:
      - BASE_URL

pingcode:
  project_id: '<stable-pingcode-project-id>'
  test_library_id: '<stable-testhub-library-id>'
  default_suite_id: '<optional-suite-id>'

cases:
  directory: qa-cases

regression:
  fixed_states:
    - 待回归
  fixed_state_ids: []
  bug_type_ids: []
  smoke_tags:
    - smoke
  require_approval_for_high_risk: true
  defect_dedup_window: active
  profiles:
    login-bug:
      framework: pytest
      selection: login
      local_case_ids:
        - login.smoke.001

artifacts:
  include:
    - junit
    - screenshot
    - trace
  retention_days: 30
```

### 配置关系

| 配置 | 作用 |
| --- | --- |
| `frameworks[].command` | 固定 runner 命令模板 |
| `frameworks[].selections` | Codex 可以选择的命名测试范围 |
| `environment_allowlist` | runner 唯一允许继承的环境变量名 |
| `pingcode.project_id` | 唯一允许的 PingCode 项目边界 |
| `pingcode.test_library_id` | TestHub 只读比较的目标 library |
| `cases.directory` | Codex 唯一允许保存用例的目录 |
| `regression.profiles` | Bug 回归与本地 selection/case ID 的确定性绑定 |
| `artifacts` | 证据类型和保留天数 |

每个 regression profile 必须引用已经存在的 framework selection，`local_case_ids` 必须稳定且唯一。

## CLI 与 MCP 参考

日常在 Codex App 中不需要记这些命令和工具。本节用于维护、诊断、脚本化和理解 Codex 的实际行为。

### CLI 命令

从 QA Auto 源码目录执行：

```bash
uv run qa-auto --help
uv run qa-auto <command> --help
```

从其他目录执行：

```bash
uv run --project /absolute/path/to/qa-auto \
  qa-auto <command> [options]
```

| 命令 | 类型 | 用途 |
| --- | --- | --- |
| `init` | 本地写入 | 创建 `qa-auto.yaml` 和 `.qa-auto/` |
| `doctor` | 只读/诊断 | 检查 Python、配置、状态目录、Keychain 和连接 |
| `connect` | 网络与 Keychain 写入 | 验证并保存 PingCode Client Credentials |
| `disconnect` | Keychain 写入 | 删除本地 PingCode 凭据与 token |
| `plan-run` | 只读 | 预览 runner 范围和 `scope_id` |
| `run` | 本地执行 | 用 `--confirmed-scope-id` 和 `--confirm` 执行 |
| `get-test-run` | 只读 | 查询不可变运行和报告状态 |
| `cancel-run` | 进程副作用 | 用相同 `confirmed_run_id` 取消运行 |
| `preview-defects` | 只读 | 预览本地失败草稿和去重 |
| `record-defects` | 本地写入 | 确认后把草稿写入 SQLite，不创建远端 Bug |
| `list-regression-bugs` | 只读 | 返回当前禁用的 live candidate query 边界 |
| `plan-regression` | 只读 | 预览指定 Bug/profile 的回归范围 |
| `regress` | 本地执行 | 确认后执行回归，不更新 PingCode |
| `package-check` | 只读 | 检查插件分发集合 |
| `package-plugin` | 本地写入 | 创建 staged 插件与确定性 zip |
| `verify-plugin-package` | 只读 | 校验 staged 或 zip 的 checksum |

### MCP 工具

| 工具 | 类型 | Codex 使用场景 |
| --- | --- | --- |
| `get_connection_status` | 本地只读 | PingCode 工作流开始前检查连接 |
| `list_test_contexts` | 远端只读 | 选择项目和 TestHub library |
| `get_work_item_context` | 远端只读 | 读取指定需求或 Bug |
| `preview_case_sync` | 远端只读 | 比较本地用例与 TestHub |
| `preview_test_run` | 本地只读 | 展示自动化精确范围 |
| `run_test_automation` | 本地执行 | 运行已确认范围 |
| `get_test_run` | 本地只读 | 查询报告、totals 和证据 |
| `cancel_test_run` | 本地执行 | 取消精确 run ID |
| `preview_defect_drafts` | 本地只读 | 预览草稿、fingerprint 和重复项 |
| `record_defect_drafts` | 本地写入 | 记录本地草稿与审计 |
| `discover_pingcode_bug_schema` | 远端只读 | 发现真实 Bug 类型、状态和属性 |
| `preview_pingcode_bug_submission` | 远端只读 | 预览每个远端 create request |
| `create_pingcode_bugs_from_run` | PingCode 写入 | 创建确认且非重复的 Bug |
| `list_regression_bug_candidates` | 本地只读 | 返回禁用边界，不猜候选 Bug |
| `preview_regression_scope` | 本地只读 | 展示确定性回归范围 |
| `run_bug_regression` | 本地执行 | 运行回归，不发布结果到 PingCode |

### 独立调试 MCP

未安装完整插件时，可以注册 STDIO Server：

```bash
codex mcp add qa-auto \
  --env QA_AUTO_PROJECT_ROOT=/absolute/path/to/target-project \
  -- uv run \
  --project /absolute/path/to/qa-auto \
  qa-auto-mcp
```

检查：

```bash
codex mcp list
```

也可以在可信项目的 `.codex/config.toml` 中配置：

```toml
[mcp_servers.qa-auto]
command = "uv"
args = [
  "run",
  "--project",
  "/absolute/path/to/qa-auto",
  "qa-auto-mcp",
]
env = {
  QA_AUTO_PROJECT_ROOT = "/absolute/path/to/target-project",
}
```

`--project` 指向 QA Auto 安装目录；`QA_AUTO_PROJECT_ROOT` 指向被测业务项目。不要把两者写反。

仓库根目录的 [`.mcp.json`](.mcp.json) 是插件随包配置，不是所有 Codex 客户端都会自动读取的通用 MCP 配置。独立接入应使用 `codex mcp add` 或 `.codex/config.toml`。官方说明见[Codex MCP 文档](https://developers.openai.com/codex/extend/mcp)。

## 插件升级、回滚与故障排查

### 升级本地开发版

本地插件由 Codex 从缓存副本加载。修改 Skill、MCP 或 manifest 后，在 Codex App 的维护任务中输入：

```text
$plugin-creator 更新现有本地 qa-auto 插件的 cachebuster，
从它当前所属的本地 marketplace 重装，
不要手改 marketplace.json。
```

然后刷新 Codex App 并新建任务。CLI 可用于确认来源：

```bash
codex plugin list
codex plugin add qa-auto@<local-marketplace-name>
```

### 回滚

保留至少两个通过验真的 staged 插件或 zip。出现问题时：

1. 将 marketplace 指回最近稳定副本。
2. 重新安装 `qa-auto@<marketplace-name>`。
3. 重启 Codex App。
4. 新建任务，只做配置和连接检查。
5. 确认正常后再预览一条测试运行。

详细发布链路见 [Phase 5 文档](docs/phase-5/README.md)。

### Codex App 中看不到 QA Auto

检查：

```bash
codex plugin list
codex mcp list
```

确认插件确实已安装，而不只是出现在 marketplace；安装或升级后重启 App 并新建任务。

### 工具重复或 Server 同名

检查是否同时安装了完整插件和独立 `qa-auto` MCP。日常使用保留插件自带 MCP，删除或禁用独立调试配置。

### Codex 读取了错误的项目

确认 Codex App 当前打开的是被测业务项目。独立 MCP 还要确认：

```text
QA_AUTO_PROJECT_ROOT=/absolute/path/to/target-project
```

### `confirmed_scope_id` 或 `confirmed_preview_id` 失效

这通常意味着配置、范围、revision、状态或提交内容在预览后发生变化。让 Codex 重新预览，不要复用旧 ID：

```text
不要继续执行。重新读取当前配置并生成新的完整预览。
```

### PingCode 返回 401 或 403

权限由 PingCode API 决定。让 Codex 重新检查连接，必要时在终端重新运行 `connect`。不要把凭据发到对话中。

### 回归候选列表为空

这是当前版本的预期行为。让测试人员提供明确的 PingCode Bug ID，再使用已有 regression profile 预览范围。

## 关键文件与进一步阅读

| 文件 | 说明 |
| --- | --- |
| [`.codex-plugin/plugin.json`](.codex-plugin/plugin.json) | 插件 manifest |
| [`.mcp.json`](.mcp.json) | 插件自带 MCP Server 配置 |
| [`pyproject.toml`](pyproject.toml) | Python 依赖及 CLI/MCP 入口 |
| [`src/qa_auto/cli/app.py`](src/qa_auto/cli/app.py) | CLI 命令实现 |
| [`src/qa_auto/mcp/server.py`](src/qa_auto/mcp/server.py) | MCP 工具实现 |
| [`src/qa_auto/config.py`](src/qa_auto/config.py) | 配置 schema 与安全校验 |
| [`docs/contracts/mcp-tools-v2.md`](docs/contracts/mcp-tools-v2.md) | MCP 工具契约 |
| [`contracts/plugin/phase5-contract.json`](contracts/plugin/phase5-contract.json) | 插件分发契约 |

- [QA Auto v2 PRD](docs/qa-auto-v2-prd.md)
- [开发计划](docs/development-plan.md)
- [插件打包、安装与恢复](docs/phase-5/README.md)
- [OpenAI 插件文档](https://developers.openai.com/codex/plugins)
- [OpenAI Codex MCP 文档](https://developers.openai.com/codex/extend/mcp)

## License

Proprietary.
