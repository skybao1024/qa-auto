# QA Auto

QA Auto 是一个 Codex Skill + 本地 MCP Server 插件，用于生成可评审测试、执行经过确认的本地 Pytest/Playwright 自动化，并为受控 PingCode 工作流准备原始结果与报告证据。

当前实现范围包括 Phase 0 可执行契约、Phase 1 连接层、Phase 2 本地/mock/contract 用例资产与同步预览、Phase 3 本地 Runner/报告、Phase 4 失败指纹与精确 profile Bug 回归，以及 Phase 5 可复现插件包、安全预检、API schema 发现和逐失败测试的 PingCode Bug 提交。MVP 不包含 CI、Webhook 后台监听、远程 Runner 或无人值守回归。

## 开发安装

需要 Python 3.12+ 和 `uv`：

```bash
uv sync --extra dev
uv run qa-auto init
uv run qa-auto doctor
uv run qa-auto-mcp
```

Phase 0 验证：

```bash
python3 spikes/pingcode_phase0.py check-contract
python3 spikes/pingcode_phase0.py mock
```

## Phase 2 用例资产与预览

- 本地资产位于 `qa-auto.yaml` 的 `cases.directory`（默认 `qa-cases/`），文件名以 `.case.yaml` 结尾。
- `qa-auto.case` v1 schema 包含稳定 `local_case_id`、来源、优先级、类型、前置条件、步骤/预期、标签、自动化候选和未知项。
- canonicalization、内容指纹和同步 preview ID 均为确定性计算。
- MCP `preview_case_sync` 只读比较本地资产与配置的 TestHub 测试库，输出 create/update/skip/conflict。
- `apply_case_sync` 当前不注册为 MCP 工具；写契约、测试库可见性、资源 allowlist、确认摘要、幂等和审计全部实测前保持安全禁用。

详细状态见 `docs/phase-2/README.md`。

## Phase 3 本地自动化

执行采用严格的两步边界。先读取精确范围，不产生测试执行副作用：

```bash
uv run qa-auto plan-run --framework pytest --environment local
```

确认输出中的 allowlisted argv、工作目录、超时、revision、side effects 和 `scope_id` 后，才可执行同一范围：

```bash
uv run qa-auto run \
  --framework pytest \
  --environment local \
  --confirmed-scope-id '<exact-scope-id-from-plan>' \
  --confirm
```

任何用户或 PingCode 文本都不能成为 argv；可选范围只能引用 `qa-auto.yaml` 中预定义的 selection profile。每次接受的运行都会在 `.qa-auto/runs/<run_id>/` 生成 HTML、JSON、JUnit、脱敏日志和受限证据目录。`get-test-run` 保持只读。当前 PingCode TestHub 结果与附件回传仍安全禁用，不得描述为 live。

详细状态见 `docs/phase-3/README.md`。

## Phase 4 缺陷草稿与 Bug 回归

失败运行先生成只读、已脱敏、可去重的缺陷草稿预览；也可以只记录本地 SQLite 草稿与审计：

```bash
uv run qa-auto preview-defects '<run-id>'
uv run qa-auto record-defects '<run-id>' \
  --confirmed-preview-id '<exact-preview-id>' \
  --confirm
```

Bug 回归 profile 必须在 `qa-auto.yaml` 中把一个命名 runner selection 与精确 `local_case_ids` 绑定。直接关联、同模块、smoke 与显式建议得出的候选集合必须与该 profile 完全一致，否则阻断执行：

```bash
uv run qa-auto plan-regression '<stable-work-item-id>' --profile bug-profile
uv run qa-auto regress '<stable-work-item-id>' \
  --profile bug-profile \
  --confirmed-scope-id '<exact-regression-scope-id>' \
  --confirm
```

`list-regression-bugs` 当前明确返回 disabled/no-request；不会把显示状态名猜成远端 type/state ID。已选 Bug 可通过现有只读工作项工具验证并进行本地回归。回归结果的 PingCode 评论、附件、状态更新和关闭操作全部保持禁用。

安装后的 `$submit-pingcode-bugs` 工作流使用 `discover_pingcode_bug_schema` 读取 PUL 的真实 Bug 类型/状态/属性，通过 `preview_pingcode_bug_submission` 生成逐失败测试的精确请求，并仅在确认未变化的 preview ID 后调用 `create_pingcode_bugs_from_run`。权限由 PingCode API 凭据和服务端 401/403 决定；项目 allowlist、脱敏、确认与幂等是本地安全边界。评论、附件、状态更新和关闭尚未实现。

详细状态见 `docs/phase-4/README.md`。

## Phase 5 打包与安全验证

打包采用显式文件集合，不包含项目 `qa-auto.yaml`、`.qa-auto/`、`.env`、测试、缓存或本机凭据。先检查源码目录，再生成带 SHA-256 清单的 staging 目录和确定性 ZIP：

```bash
uv run --offline qa-auto package-check --plugin-root .
uv run --offline qa-auto package-plugin --plugin-root . --output-dir dist
uv run --offline qa-auto verify-plugin-package dist/qa-auto
```

ZIP 是运输/恢复载体；marketplace 应指向验证后的插件目录。安装、升级、卸载、回滚、兼容矩阵和故障排查见 `docs/phase-5/README.md`。

个人 marketplace `qa-auto-local` 指向经过校验的分发副本；升级时先验证、用 `plugin-creator` helper 更新 cachebuster，再更新该副本并重装。绝不手改 `marketplace.json`。

## 秘密边界

- PingCode `client_id`、`client_secret` 和企业 access token 只进入用户本机 OS Keychain。
- `qa-auto connect` 仅接受 `--client-id`；`client_secret` 通过隐藏提示输入，不进入命令行参数。
- 项目配置、SQLite、日志、报告和 MCP 输出不保存或返回凭据或 Token。
- 开发期 `PINGCODE_ACCESS_TOKEN` 只用于显式 live Spike，禁止写入 `.env` 或仓库。
- runner 环境 allowlist 拒绝带前缀的 Token、API key、client secret、session 和 private-key 变量；外部文本不能修改这一策略。
- 分发预检拒绝秘密、Key/PEM、Cookie、SQLite、符号链接、路径逃逸和未声明文件。

连接方式：

```bash
uv run qa-auto connect --client-id '<non-secret-application-id>'
```

命令随后会隐藏输入 `client_secret`；不要把 secret 粘贴到聊天或写入项目。

PingCode 应用权限由团队在 API 凭据中管理。插件不维护第二套权限开关；至少需要以下 API 能力才能发现 schema 并创建 Bug：

- `项目管理 · 项目/工作项配置`：读取工作项类型、状态和属性；
- `项目管理 · 工作项`：创建工作项。

即使凭据拥有更多权限，插件当前也不会评论、上传附件、变更/关闭 Bug 或写 TestHub，因为这些能力尚未实现精确契约。Client Credentials 是不区分用户身份的企业令牌；插件不能冒充 Bug 负责人或其他用户。

详细基线见 `docs/development-plan.md`，阶段记录见 `docs/phase-0/README.md`、`docs/phase-1/README.md` 和 `docs/phase-2/README.md`。
