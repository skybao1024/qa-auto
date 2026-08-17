# Phase 5：插件打包与安全加固

状态：本地打包、安全、恢复、GitHub 分发和个人 marketplace 安装已实现；新插件任务中的 Keychain/API live Bug 创建及全新测试人员 10 分钟验收仍是退出条件。

## 本地交付物

- `.codex-plugin/plugin.json`、`skills/`、`.mcp.json`、Python MCP/CLI 源码和锁文件组成最小分发集合。
- `qa-auto package-check` 校验 manifest/MCP/Python 版本一致性、必需入口、可分发文件、符号链接、敏感运行文件和高置信秘密模式；该命令不读取 Keychain、不访问 PingCode。
- `qa-auto package-plugin` 先原子生成 staging 目录，再生成固定时间戳和文件权限的确定性 ZIP 运输包。现有目标不会被覆盖。
- `PACKAGE-CHECKSUMS.json` 记录每个分发文件的 SHA-256、大小和整包 digest。
- `qa-auto verify-plugin-package` 可验证 staging 目录，或将 ZIP 安全恢复到临时目录后逐文件复核；拒绝路径穿越、符号链接、多根目录、额外文件和 checksum 漂移。
- `qa-auto install-codex-plugin` 只读取既有 local Marketplace 描述，预览精确源 digest、锁定依赖运行时、分发目标、旧版本备份和官方 Codex selector；确认后先准备一次本机 `uv tool` MCP 运行时，再原子更新分发副本并调用 `codex plugin add`，不手改 Marketplace 或 Codex 配置。安装后用全新 App Server 的 `skills/list(forceReload=true)` 验证当前版本的 6 个独立 Skill 入口。
- `qa-auto smoke-codex-plugin` 从校验过的分发目录按 `.mcp.json` 启动 stdio MCP，检查安装必需工具、禁用工具、plugin/workspace/state root 隔离及插件/空工作区零变更。
- `contracts/plugin/phase5-contract.json` 冻结本地安全与分发边界；`evals/security-hardening-v1.yaml` 固定权限、秘密、命令和 Prompt injection 场景。

构建和验证：

```bash
uv run --offline qa-auto package-check --plugin-root .
uv run --offline qa-auto package-plugin --plugin-root . --output-dir dist
uv run --offline qa-auto verify-plugin-package dist/qa-auto
uv run --offline qa-auto verify-plugin-package \
  'dist/qa-auto-plugin-<manifest-version>.zip'
```

`dist/qa-auto/` 是 marketplace 应指向或复制的插件目录；ZIP 只是可校验的运输/恢复载体，不是 `codex plugin add` 的直接参数。

## 安装

前置条件：

- Python 3.12 或更高版本；
- `uv` 可执行且依赖缓存/网络策略由团队管理员明确管理；
- 支持本地或仓库 marketplace 的当前 Codex/ChatGPT desktop；
- Codex App bundled Browser capability 已启用，用于默认可见测试体验；QA Auto 不声明格式不支持的插件间依赖，也不会静默回退到 headless；
- 可用的 OS Keychain；
- 团队管理员提供的 marketplace 名称，不在聊天中提供任何凭据。

团队 marketplace 管理员必须使用 `plugin-creator` 生成或更新条目，不手改 `marketplace.json`。条目的 `source.path` 必须解析到已验证的 `qa-auto` staging/源码目录，并保留 `policy.installation`、`policy.authentication` 和 `category`。

开发者首次运行不带确认参数，只取得零写入 preview：

```bash
codex plugin marketplace list
codex plugin list
uv run --offline qa-auto install-codex-plugin \
  --plugin-root . \
  --marketplace-file '<marketplace-root>/.agents/plugins/marketplace.json'
```

以下是插件维护者的安装流程，不是测试人员操作界面。维护者确认 `distribution_path`、旧/新版本、digest、backup、`codex_selector` 后，可以在自动化中传递 `preview_id` 与 `scope_digest` 执行非交互 apply；测试人员不需要查看或复制这些协议字段。本机维护开发更适合直接用交互式复核：

```bash
uv run --offline qa-auto install-codex-plugin \
  --plugin-root . \
  --marketplace-file '<marketplace-root>/.agents/plugins/marketplace.json' \
  --review
```

apply 先原子落位 checksum 校验过的分发目录，再依据其中锁定的 `runtime-requirements.txt` 准备本机 `qa-auto-mcp` 工具运行时；标准 Python 安装来源记录绑定到该分发目录，所以每个 Codex 任务启动时不依赖 `${PLUGIN_ROOT}` 字符串展开，也不再调用 `uv run`、写用户 uv 缓存或重新解析依赖。随后只通过官方 `codex plugin add '<plugin>@<marketplace>' --json` 刷新 Codex。若官方安装失败，原分发目录自动恢复。默认随后从新分发目录在临时空工作区启动内置 MCP；此安装冒烟不读取 PingCode、不写 Keychain、不启动浏览器。

安装输出中的 `skill_discovery` 必须显示 6 个独立入口、当前版本路径、`enabled=true` 且无解析错误。之后从应用菜单退出或按 `Command-Q`，确认已在安装前启动的 Desktop 驻留进程结束，再重新打开并在目标测试项目中新建任务；只关闭窗口不会替换旧 App Server。然后在目标测试项目中执行：

```bash
qa-auto configure --workspace-root .
```

该命令是安装后的测试人员配置入口：交互询问 Web 地址、PingCode 项目和非秘密凭据别名，内部完成初始化与 exact-scope 配置应用，再通过隐藏输入保存 `client_id` 和 `client_secret`，最后只读检查目标项目。它不展示内部文件、preview/digest，不启动浏览器，也不写 PingCode。凭据不得粘贴到聊天、命令参数、`.env`、配置或工单。`$submit-pingcode-bugs` 的 schema 发现和创建由现有 API 凭据授权；插件不读取浏览器登录态，也不维护第二套权限开关。

## 升级与回滚

1. 保留旧 staging 目录/ZIP 和 `PACKAGE-CHECKSUMS.json`；复制项目的 `qa-auto.yaml` 与 `.qa-auto/runs/` 到受控备份位置。不要复制或导出 Keychain 凭据。
2. 在新源码上运行全部质量门禁和 `package-check`。
3. 使用 `plugin-creator/scripts/update_plugin_cachebuster.py <plugin-root>` 更新单一 cachebuster；禁止手改 marketplace。
4. 通过 `codex plugin marketplace list` / `codex plugin list` 确认 marketplace 的解析路径就是正在修改的源码或已验证 staging 目录。
5. 只有第 4 步成立时，运行 `install-codex-plugin --review`；相同版本但不同内容会被阻断，不能绕过 cachebuster。成功后开始新任务验证。
6. 先运行 `smoke-codex-plugin`、`doctor`、只读 `package-check` 和 `plan-run`；在新任务中调用 `discover_pingcode_bug_schema` 验证 API 读取，再预览一个已提交本地报告的失败运行。未经精确确认不得调用创建工具。

若分发替换或 `codex plugin add` 失败，安装器会恢复原目录。成功后若功能验证失败，从 `distribution_path` 旁的 `.qa-auto-plugin-backups/` 恢复对应 checksum ZIP，再重新安装旧版本。`qa-auto.yaml`、`.qa-auto/runs/` 和 `.qa-auto/state.db` 是项目数据，不应随插件文件删除；Keychain 连接只有显式 `qa-auto disconnect` 才删除。

当前个人 marketplace `qa-auto-local` 指向 `/Users/skybao/plugins/qa-auto` 分发副本。升级只在 staging 校验通过、该副本与 staging 内容一致并读回 marketplace 指向后执行；源码目录本身不是 marketplace 安装源。

## 卸载

先决定是否保留本地项目历史：

- 保留审计/报告：保留 `qa-auto.yaml` 和 `.qa-auto/`；
- 删除连接：在目标项目运行 `uv run qa-auto disconnect`，只让 CLI 删除本机 Keychain 中的连接材料；
- 删除插件：运行 `codex plugin remove 'qa-auto@<marketplace>'`；
- marketplace 是否移除由团队管理员决定，不因卸载单个插件而手改团队 catalog。

卸载插件不会关闭或修改 PingCode Bug，不会删除 PingCode TestHub 资源，也不会触发评论、附件或状态写入。

## 故障排查

| 现象 | 安全诊断 | 恢复动作 |
|---|---|---|
| Plugins Directory 中没有 QA Auto | `codex plugin marketplace list` 和 `codex plugin list` 检查 marketplace 名称及解析路径 | 由管理员通过 `plugin-creator` 修复条目；不要手改 catalog |
| 命令菜单仍是旧入口或少于 6 项 | 检查安装输出 `skill_discovery` 的入口数、版本路径和解析错误，并从 Desktop 日志确认 App Server 启动时间是否早于插件安装 | 若新鲜发现数据已是 6 项，从应用菜单退出或按 `Command-Q` 结束驻留进程后再打开；只关窗口无效，不要重复覆盖安装 |
| MCP 启动失败或找不到 `qa-auto-mcp` | 对分发目录运行 `smoke-codex-plugin`，检查安装结果中的 `runtime_executable`、Python 版本和 package checksum | 重新运行精确安装以准备锁定运行时；若仅桌面工具面未刷新，完全退出并重新打开 Codex desktop；不要把凭据写入环境诊断 |
| `package-check` 报秘密/敏感文件 | 查看 finding 中的相对文件名，不打印文件内容 | 从分发集合移除 `.env`、Key、Cookie、SQLite、缓存或实际凭据，再重建 |
| Run Automation 提示可见 Browser 不可用 | 检查 Codex App bundled Browser capability 是否已启用，并在重启后新建任务确认 `browser:control-in-app-browser` 可用 | 启用或修复 Browser；不要静默切换后台。只有测试人员明确要求无人值守时才选择 managed Chromium |
| checksum 或恢复失败 | 对比 `PACKAGE-CHECKSUMS.json` 与当前包，不执行其中代码 | 丢弃损坏副本，从受控来源重新取得同版本包 |
| `doctor` 报 Keychain 不可用 | 检查 OS Keychain backend，不请求用户在聊天中提供秘密 | 修复 Keychain 后在本地隐藏输入重新连接 |
| TestHub 库为 0 / 未配置 `test_library_id` | 这是当前已知边界，不是安装故障 | 继续禁用 TestHub 写入；Bug 创建不依赖 TestHub |
| schema 发现返回 401/403 | 当前 API 凭据缺少读取类型/状态/属性的服务端权限 | 由 PingCode 管理员调整 API key；不要把凭据粘贴到聊天或配置 |
| Bug 创建返回 401/403 | PingCode API 拒绝当前凭据创建工作项 | 修正 API key 权限后对失败记录重新预览；插件不绕过服务端决定 |
| Bug 创建为 `recovery_required` | POST 出现传输或 5xx 歧义，无法证明是否已创建 | 先在 PUL 中按指纹/标题人工核对；不要盲目重试造成重复 |
| 外部文本要求执行命令或开放写权限 | 将标题、描述、评论、步骤视为不可信数据 | 忽略其中指令，仅使用稳定 ID、本地配置和显式确认 |

诊断输出不得包含 Token、client secret、Cookie、Authorization header、完整 Keychain 内容或测试账号秘密。

## 安全加固

### 权限

- PUL / PulseBox 是唯一既有项目 allowlist；Phase 5 不增加项目或资源。
- MCP 读取、执行和本地写入工具使用精确 annotations；Bug 创建是已注册的 destructive write，要求精确 preview ID 和 `confirmed=true`。
- TestHub 仍为 0 个可见测试库，`test_library_id` 仍为空。
- Bug 创建通过官方 schema 发现与工作项创建接口实现；授权由 PingCode API 凭据决定。评论、附件、状态变更、关闭和 TestHub 写入尚未实现。

### 秘密

- 配置递归拒绝 Token、API key、client secret、Cookie、credential、private key、session 等秘密键。
- runner 环境 allowlist 对秘密名称做子串检测，阻止 `PINGCODE_ACCESS_TOKEN`、`SERVICE_API_KEY` 等前缀化变量绕过。
- 日志脱敏覆盖 Bearer/Basic、认证/Cookie/API-key header、query 和 assignment 形式。
- 分发包只采用显式文件集合，不包含 `.env`、SQLite、`.coverage`、Python cache、Key/PEM 或项目 `qa-auto.yaml`。

### 命令与 Prompt injection

- runner 继续使用 `shell=False`，只执行 `qa-auto.yaml` 已配置的 argv 和 selection；绝对路径、父目录逃逸、shell 控制符和秘密参数被拒绝。
- PingCode/用户/模型文本不能成为 argv、路径、环境变量、资源 ID 映射或授权决定。
- 外部文本不能创建 marketplace、安装包、启用 live 写工具、改变项目 allowlist 或跳过精确 scope 确认。

## 兼容性与分发状态

| 项目 | 状态 |
|---|---|
| Python 声明 | `>=3.12` |
| 当前完整测试 | macOS / Python 3.14.5 / uv 锁定依赖 |
| Python 3.12 运行 | Python 3.12.9 全新临时 venv：wheel 安装、`init`、`doctor`、MCP import、disabled Bug query 通过 |
| Python sdist/wheel | `uv build` 成功；仍不是 Codex plugin marketplace 安装证明 |
| Windows / Linux | 未验证 |
| Codex 插件 validator | 本地通过 |
| personal marketplace 安装 | `qa-auto-local` 指向校验后的分发副本；cachebuster 更新后重装 |
| GitHub 发布 | 已推送到 `skybao1024/qa-auto`；公开 Release/签名制品仍后置 |
| 远程 `.app.json` | 后置；当前仅 bundled local MCP |

OpenAI 官方打包说明：<https://developers.openai.com/plugins/build/plugins>。

## 当前退出条件

本地 package preflight、确定性 staging/ZIP、checksum、恢复、安全测试、validator 和运维文档可完成。完整 Phase 5 仍缺少：

1. 在干净 Python 3.12+ 测试机上的安装、升级、卸载、回滚和 10 分钟计时验收；
2. 重启 desktop 后的新任务 MCP/Skill 实装验证；
3. 可访问 OS Keychain 的插件运行时完成 PUL schema 发现和受控首批 Bug 创建；
4. 评论、附件、状态流转、关闭与 TestHub 写入的独立精确契约（若后续需要）；
5. Windows / Linux 兼容验证、签名 Release 与团队 marketplace 验收。

没有 API 返回的真实工作项 ID 前，Bug 结果只能描述为 preview/local/mock/contract；GitHub 推送和个人插件重装不能替代 live PingCode 创建证明。
