# QA Auto

QA Auto 是一个面向测试人员的 Codex 插件。安装后，测试人员可以直接在 Codex App 中用自然语言生成测试用例、运行自动化、查看报告、提交 PingCode Bug 和执行缺陷回归。

测试始终在 Codex App 当前打开的业务项目中进行，不会在 QA Auto 插件目录或 QA Auto 源码仓库中运行。

## 安装

### 安装前确认

安装前只需要确认：

- 已安装并登录 Codex App。
- 团队管理员已经把 `QA Auto` 发布到可用的插件目录。
- 你有权访问需要测试的业务项目目录。
- 如果需要读取或写入 PingCode，已经取得团队分配的 PingCode 应用账号。

普通测试人员不需要：

- 下载或克隆 QA Auto 源码。
- 执行 `uv sync` 或安装 Python 开发依赖。
- 配置 MCP Server。
- 创建或修改 marketplace。
- 查找 QA Auto 的安装目录。

这些工作由 QA Auto 插件维护者或团队管理员完成。

### 第一步：安装 QA Auto 插件

1. 打开 Codex App。
2. 打开 Plugins 页面。
3. 在团队 Workspace 或 Personal 来源中找到 `QA Auto`。
4. 打开插件详情，点击加号安装。
5. 如果 Codex 显示连接或权限提示，按照团队说明完成授权。

如果插件目录中没有 `QA Auto`，请联系团队管理员。不要自行下载源码或配置 MCP。

### 第二步：打开被测项目

在 Codex App 中打开需要测试的业务项目，例如：

```text
sample-web/
├── src/
├── tests/
├── package.json
└── ...
```

这里的 `sample-web` 才是被测项目。QA Auto 后续生成的配置、测试用例和运行报告都会保存在这个项目中。

### 第三步：新建任务

插件安装完成后，必须新建一个 Codex 任务。已经打开的旧任务不会可靠地加载新安装的 Skills 和工具。

在新任务中输入：

```text
请使用 QA Auto 检查当前项目是否已经准备好。
先做检查，不要运行测试，也不要写入 PingCode。
```

Codex 会检查当前业务项目，而不是 QA Auto 插件目录。

安装到这里就完成了。

## 第一次使用

### 初始化当前项目

如果当前项目还没有 QA Auto 配置，输入：

```text
请使用 QA Auto 初始化当前项目。
先告诉我会创建哪些文件，不要覆盖已有配置。
```

Codex 会在当前业务项目中准备：

```text
当前业务项目/
├── qa-auto.yaml     # 当前项目的测试配置
├── qa-cases/        # 当前项目的测试用例
└── .qa-auto/        # 当前项目的运行状态和报告
```

这些文件都属于当前业务项目。

### 配置测试框架

告诉 Codex 项目实际使用的测试框架和测试范围。例如：

```text
当前项目使用 pytest。
请根据已有测试配置 QA Auto，并增加 smoke 和 login 两个测试范围。
先展示准备修改的配置，不要运行测试。
```

Playwright 项目可以这样说：

```text
当前项目使用 Playwright。
请检查已有 playwright 配置，为登录冒烟测试建立一个 chromium-smoke 测试范围。
不要安装新依赖，也不要执行测试。
```

Codex 应根据当前项目已有的测试文件和配置生成 runner，不应凭空编造命令。

### 连接 PingCode

只生成本地用例或运行本地测试时，可以不连接 PingCode。

需要读取 PingCode 工作项、预览 TestHub 或提交 Bug 时，输入：

```text
请使用 QA Auto 连接 PingCode。
凭据只能通过终端隐藏输入，不要让我把密钥发送到对话中。
```

按照 Codex 的提示，在终端隐藏输入中填写团队提供的凭据。

PingCode 密钥和访问令牌只保存在操作系统 Keychain，不会写入项目配置、测试报告或 Codex 对话。

连接完成后输入：

```text
请重新检查 QA Auto 和 PingCode 连接。
确认当前允许访问的 PingCode 项目和 TestHub 测试库。
```

## 日常使用

测试人员不需要记命令或 MCP 工具名，只需要说明目标、依据和测试范围。

一个清晰的请求通常包含：

| 信息 | 示例 |
| --- | --- |
| 要做什么 | 生成用例、运行测试、提交 Bug、回归缺陷 |
| 依据是什么 | 需求文档、代码变更、PingCode 工作项 |
| 测试范围 | smoke、login、checkout |
| 允许什么操作 | 只预览、允许本地执行、允许提交 PingCode |

### Codex App 中提供的能力

普通测试人员可以直接使用自然语言描述目标，不需要记住命令名。下面的列表主要用于确认插件是否安装完整：

| Codex 能力 | 用途 |
| --- | --- |
| `QA Auto: Setup QA Auto` | 检查并初始化当前业务项目，配置 Web 测试目标和 PingCode 连接 |
| `QA Auto: Generate Test Cases` | 根据当前项目中的需求文档生成、更新和评审本地测试用例 |
| `QA Auto: Run Automation` | 在 Codex App 可见浏览器中运行已批准的 Web 测试并生成本地报告 |
| `QA Auto: Run Automation + Submit Bugs` | 一次完成自动化测试、失败证据收集、Bug 预览和确认后的 PingCode 提交 |
| `QA Auto: Submit PingCode Bugs` | 将已有测试报告中的失败结果准备并提交为 PingCode Bug |
| `QA Auto: Regress PingCode Defect` | 对测试人员指定的 PingCode Bug 执行本地回归测试 |

如果安装后缺少其中任何一项，请先新建 Codex 任务。如果新任务中仍然缺少，说明安装的 QA Auto 插件版本不完整，需要联系插件维护者更新，普通测试人员不需要自行修改 Skills 或 MCP 配置。

## 生成测试用例

### 根据本地需求生成

```text
请使用 QA Auto，根据 docs/requirements/checkout.md
为结算模块生成测试用例。

覆盖主流程、输入校验、权限、边界值和异常恢复。
缺少依据的内容写入 unknowns，不要自行猜测。
```

### 根据 PingCode 工作项生成

```text
请使用 QA Auto 读取 PingCode 工作项 SCO-735，
结合当前项目的接口和已有测试生成测试用例。

先保存为本地用例，再预览 TestHub 差异，
不要写入 PingCode。
```

### 更新已有用例

```text
需求已经更新。
请比较需求来源和现有 qa-cases，
只更新受影响的用例，保留已有 local_case_id，
并说明新增、更新、跳过和冲突分别有哪些。
```

### Codex 会做什么

Codex 会：

1. 读取当前项目配置和用户明确提供的需求证据。
2. 生成可评审的 `*.case.yaml` 测试用例。
3. 为用例保留稳定的 `local_case_id` 和需求来源。
4. 把无法确认的业务信息写入 `unknowns`。
5. 只在当前项目配置的 `qa-cases/` 中保存文件。
6. 预览本地用例与 TestHub 的 create、update、skip 和 conflict 差异。

当前版本不会把用例写入 TestHub。TestHub 只支持差异预览。

## 运行自动化测试

### 发起运行

```text
请使用 QA Auto 运行 pytest 的 smoke 测试范围。
环境标记为 test，revision 使用当前提交。

先展示准确的测试命令、工作目录、超时和副作用，
等我确认后再运行。
```

Playwright 示例：

```text
请使用 QA Auto 预览 Playwright 的 chromium-smoke 测试范围。
确认只包含登录冒烟测试，不要临时安装依赖。
```

### 确认运行

Codex 会先展示：

- 当前被测项目路径。
- 测试框架和测试范围。
- 最终运行命令。
- 工作目录和超时时间。
- environment 和 revision。
- 将要创建的本地报告和状态文件。

确认所有内容正确后回复：

```text
确认执行刚才展示的测试范围。
```

如果范围不正确，直接要求修改：

```text
先不要执行。
把测试范围改为 login，重新预览。
```

范围发生变化后，Codex 必须重新预览，不能沿用旧确认。

### 查看结果

每次运行都会生成唯一的 `run_id` 和独立报告目录：

```text
.qa-auto/runs/<run_id>/
├── report.html
├── summary.json
├── junit.xml
├── run.log
└── artifacts/
```

查看运行结果：

```text
请读取运行 <run-id>，
展示原始通过、失败、跳过和错误数量，
并给出失败详情、证据和 HTML 报告路径。
```

Codex 可以解释结果，但不会修改 Pytest、Playwright 或 JUnit 返回的原始状态。

### 取消运行

```text
请取消正在运行的 <run-id>。
先说明影响，等我确认这个 run_id 后再执行。
```

取消只终止当前项目的本地测试进程，不会修改 PingCode。

## 一次运行自动化并提交 Bug

需要在一次任务中完成测试、查看失败证据并提交 Bug 时，可以输入：

```text
请使用 QA Auto 在 local 环境运行当前项目中已批准的 Web 测试用例。
运行结束后，把 failed 和 error 结果准备为 PingCode Bug。

请保留完整本地报告和失败截图；
在真正写入 PingCode 前，展示完整 Bug 批次、目标项目、去重结果和截图数量，等我确认后再提交。
```

Codex 会先在当前业务项目中运行测试并生成报告。测试执行期间不需要逐步确认；需要登录或人工操作时，可以直接接管 Codex App 中的可见浏览器。

只有在完整的 PingCode Bug 和截图批次已经准备好后，Codex 才会请求一次明确确认。确认之前不会把测试地址、用例内容、输入数据或失败截图发送到 PingCode。

## 提交 PingCode Bug

对一个已经结束并包含 failed 或 error 的运行输入：

```text
请使用 QA Auto，把运行 <run-id> 中的 failed 和 error
准备为 PingCode Bug。

先展示每一个将要创建的 Bug、目标项目、状态和去重结果，
等我确认后再提交。
```

Codex 会：

1. 检查 PingCode 连接。
2. 从 PingCode API 读取真实的 Bug 类型、状态和字段。
3. 读取不可变的本地运行结果。
4. 只选择原始状态为 failed 或 error 的测试。
5. 对标题、描述和失败证据进行脱敏。
6. 检查本地重复记录。
7. 展示完整提交批次。
8. 等待用户确认后创建 Bug。

确认前请检查：

- PingCode 项目是否正确。
- Bug 类型和状态是否正确。
- 每个 Bug 的标题和描述是否准确。
- 是否有内容被错误脱敏。
- 哪些记录被判断为重复。
- 本次实际会创建多少个 Bug。

确认提交：

```text
我确认刚才展示的完整 Bug 批次和目标项目。
按预览创建。
```

这个流程只创建 Bug，不会添加评论、上传附件、修改状态或关闭 Bug。

## 回归 PingCode 缺陷

测试人员需要明确指定要回归的 Bug：

```text
请使用 QA Auto 回归 PingCode Bug SCO-912，
使用当前项目的 login-bug 回归范围。

先展示关联用例、补充用例、排除项和最终测试命令，
等我确认后执行。
不要修改 PingCode Bug 状态。
```

Codex 会：

1. 读取指定 Bug 并确认它属于当前配置的 PingCode 项目。
2. 使用当前项目已有的回归范围和本地用例。
3. 展示最终测试命令和完整回归范围。
4. 等待用户确认。
5. 在当前业务项目中执行回归。
6. 生成新的独立报告。

当前版本不会自动搜索待回归 Bug，也不会在回归结束后评论、修改状态或关闭 Bug。

## 如何正确确认操作

QA Auto 的测试执行和 PingCode 写入都遵循：

```text
先预览完整范围
    ↓
测试人员检查
    ↓
明确确认
    ↓
执行未变化的范围
```

确认前至少检查：

- 当前项目路径。
- 测试范围和最终命令。
- 是否会执行本地代码。
- 是否会写入 PingCode。
- 将创建或修改哪些文件。
- Bug 批次中的目标项目和实际创建数量。

如果预览后修改了配置、测试范围、revision、Bug 状态或提交内容，Codex 必须重新预览。

## 安全边界

### 测试只在当前项目运行

QA Auto 只读取当前业务项目的 `qa-auto.yaml`，并在当前业务项目中启动测试。报告写入当前项目的 `.qa-auto/`。

### PingCode 文本不能控制命令

PingCode 标题、描述、评论、状态名和需求正文只作为测试依据，不能：

- 修改测试命令。
- 安装插件或依赖。
- 改变项目权限。
- 跳过确认。
- 成为本地路径或命令参数。

### 凭据不会进入对话

Codex 不会要求测试人员在对话中发送 PingCode secret、token、cookie 或 authorization header。

### 当前允许的 PingCode 写入

当前唯一开放的 PingCode 写操作是：将确认后的 failed/error 测试创建为 Bug。

以下操作保持禁用：

- TestHub 用例写入。
- 测试计划和测试结果发布。
- Bug 评论和附件上传。
- Bug 状态修改。
- 自动关闭 Bug。
- 回归结果远端发布。

## 常见问题

### Plugins 中找不到 QA Auto

请确认已经登录正确的团队 Workspace，然后联系团队管理员。普通测试人员不需要自行配置 marketplace。

### 安装后 Codex 不会使用 QA Auto

关闭当前任务并新建一个任务。插件安装或升级后，新的 Skills 和工具只会可靠地加载到新任务中。该行为与 [OpenAI 官方插件说明](https://developers.openai.com/codex/plugins)一致。

### Codex 打开了错误的项目

停止当前操作，在 Codex App 中重新打开正确的业务项目，然后新建任务。不要让 Codex 在 QA Auto 插件目录或其他项目中继续测试。

### 初始化或检查失败

输入：

```text
请只诊断当前项目的 QA Auto 环境，
不要修改文件、不要运行测试、不要写 PingCode。
告诉我应联系测试管理员处理的具体问题。
```

### PingCode 返回 401 或 403

这表示当前应用没有相应权限或凭据已经失效。不要把凭据发送到对话中，请联系管理员检查 PingCode 应用权限，或按照 Codex 提示重新连接。

### 确认后仍然要求重新预览

通常是因为配置、范围或远端状态发生了变化。这是安全机制，重新检查最新预览后再确认。

### 回归候选列表为空

当前版本不会自动搜索待回归 Bug。请提供明确的 PingCode Bug ID。

## 给维护者

本 README 只面向普通测试人员。插件打包、marketplace、MCP、CLI、升级和恢复说明见：

- [开发计划](docs/development-plan.md)
- [MCP 工具契约](docs/contracts/mcp-tools-v2.md)
- [插件打包、安装与恢复](docs/phase-5/README.md)

## License

Proprietary.
