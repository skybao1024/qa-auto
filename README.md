# QA Auto

QA Auto 是一个 Codex Skill + 本地 MCP Server 插件，用于生成可评审测试、执行经过确认的本地 Pytest/Playwright 自动化，并为受控 PingCode 工作流准备原始结果与报告证据。

当前实现范围包括 Phase 0 可执行契约、Phase 1 连接层、Phase 2 本地/mock/contract 用例资产与同步预览、Phase 3 本地 Runner/报告、Phase 4 本地失败指纹/缺陷草稿/精确 profile Bug 回归，以及 Phase 5 可复现插件包、安全预检和恢复验证。真实 PingCode 写入在测试企业完成契约实测前保持关闭；MVP 不包含 CI、Webhook 后台监听、远程 Runner 或无人值守回归。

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

失败运行先生成只读、已脱敏、可去重的缺陷草稿预览；确认后只记录本地 SQLite 草稿与审计，不创建 PingCode Bug：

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

详细状态见 `docs/phase-4/README.md`。

## Phase 5 打包与安全验证

打包采用显式文件集合，不包含项目 `qa-auto.yaml`、`.qa-auto/`、`.env`、测试、缓存或本机凭据。先检查源码目录，再生成带 SHA-256 清单的 staging 目录和确定性 ZIP：

```bash
uv run --offline qa-auto package-check --plugin-root .
uv run --offline qa-auto package-plugin --plugin-root . --output-dir dist
uv run --offline qa-auto verify-plugin-package dist/qa-auto
```

ZIP 是运输/恢复载体；marketplace 应指向验证后的插件目录。安装、升级、卸载、回滚、兼容矩阵和故障排查见 `docs/phase-5/README.md`。

当前没有任何已配置 marketplace 指向本源码，因此不能执行或声称团队安装/重装成功。marketplace 只能由管理员通过 `plugin-creator` helper/CLI 管理，不手改 `marketplace.json`。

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

首次只读验证时，PingCode 应用只开放：

- `项目管理 · 项目`：只读；
- `项目管理 · 工作项`：只读；
- 其他范围：无权限。

报告附件、评论和 TestHub 写入权限等到只读实测通过后再按需增加。Client Credentials 是不区分用户身份的企业令牌；插件可以按稳定 Bug ID 指定目标，但不能冒充 Bug 负责人或其他用户。

详细基线见 `docs/development-plan.md`，阶段记录见 `docs/phase-0/README.md`、`docs/phase-1/README.md` 和 `docs/phase-2/README.md`。
