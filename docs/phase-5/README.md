# Phase 5：插件打包与安全加固

状态：本地打包、安全、恢复和分发准备已实现；marketplace 安装/升级实测与全新测试人员 10 分钟验收仍阻塞，Phase 5 完整退出条件未达到。

## 本地交付物

- `.codex-plugin/plugin.json`、`skills/`、`.mcp.json`、Python MCP/CLI 源码和锁文件组成最小分发集合。
- `qa-auto package-check` 校验 manifest/MCP/Python 版本一致性、必需入口、可分发文件、符号链接、敏感运行文件和高置信秘密模式；该命令不读取 Keychain、不访问 PingCode。
- `qa-auto package-plugin` 先原子生成 staging 目录，再生成固定时间戳和文件权限的确定性 ZIP 运输包。现有目标不会被覆盖。
- `PACKAGE-CHECKSUMS.json` 记录每个分发文件的 SHA-256、大小和整包 digest。
- `qa-auto verify-plugin-package` 可验证 staging 目录，或将 ZIP 安全恢复到临时目录后逐文件复核；拒绝路径穿越、符号链接、多根目录、额外文件和 checksum 漂移。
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
- 可用的 OS Keychain；
- 团队管理员提供的 marketplace 名称，不在聊天中提供任何凭据。

团队 marketplace 管理员必须使用 `plugin-creator` 生成或更新条目，不手改 `marketplace.json`。条目的 `source.path` 必须解析到已验证的 `qa-auto` staging/源码目录，并保留 `policy.installation`、`policy.authentication` 和 `category`。

安装者执行：

```bash
codex plugin marketplace list
codex plugin list
codex plugin add 'qa-auto@<team-marketplace-name>'
```

安装后重启 desktop 并开始一个新任务，再在目标测试项目中执行：

```bash
uv run qa-auto init
uv run qa-auto doctor
uv run qa-auto plan-run --framework pytest --environment local
```

仅当团队已批准 PUL / PulseBox 连接时，测试人员才可在自己的终端执行：

```bash
uv run qa-auto connect --client-id '<non-secret-application-id>'
```

`client_secret` 只能进入随后出现的隐藏输入；不得粘贴到聊天、命令参数、`.env`、配置或工单。安装和示例 plan 不需要 PingCode 写权限。

## 升级与回滚

1. 保留旧 staging 目录/ZIP 和 `PACKAGE-CHECKSUMS.json`；复制项目的 `qa-auto.yaml` 与 `.qa-auto/runs/` 到受控备份位置。不要复制或导出 Keychain 凭据。
2. 在新源码上运行全部质量门禁和 `package-check`。
3. 使用 `plugin-creator/scripts/update_plugin_cachebuster.py <plugin-root>` 更新单一 cachebuster；禁止手改 marketplace。
4. 通过 `codex plugin marketplace list` / `codex plugin list` 确认 marketplace 的解析路径就是正在修改的源码或已验证 staging 目录。
5. 只有第 4 步成立时，重新执行 `codex plugin add 'qa-auto@<marketplace>'`，重启 desktop 并在新任务中验证。
6. 先运行 `doctor`、只读 `package-check`、`plan-run` 和 `list-regression-bugs`；后者必须仍为 disabled/no-request。

若升级失败，移除失败版本后，把 marketplace 管理的源恢复到先前 checksum 已验证的目录，再重新安装旧版本。`qa-auto.yaml`、`.qa-auto/runs/` 和 `.qa-auto/state.db` 是项目数据，不应随插件文件删除；Keychain 连接只有显式 `qa-auto disconnect` 才删除。

当前没有任何已配置 marketplace 指向 `/Users/skybao/Python/qa-auto`，所以本阶段只完成 cachebuster、包与恢复验证，不执行或声称重装。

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
| MCP 启动失败或找不到 `uv` | 检查 `uv --version`、Python 版本和 staging checksum | 恢复已验证包，按团队依赖策略执行冻结安装；不要把凭据写入环境诊断 |
| `package-check` 报秘密/敏感文件 | 查看 finding 中的相对文件名，不打印文件内容 | 从分发集合移除 `.env`、Key、Cookie、SQLite、缓存或实际凭据，再重建 |
| checksum 或恢复失败 | 对比 `PACKAGE-CHECKSUMS.json` 与当前包，不执行其中代码 | 丢弃损坏副本，从受控来源重新取得同版本包 |
| `doctor` 报 Keychain 不可用 | 检查 OS Keychain backend，不请求用户在聊天中提供秘密 | 修复 Keychain 后在本地隐藏输入重新连接 |
| TestHub 库为 0 / 未配置 `test_library_id` | 这是当前已知边界，不是安装故障 | 保持写工具禁用；只由管理员调整应用数据范围 |
| `list-regression-bugs` 为 disabled | 精确 Bug type/state ID 尚未验证，且应为 `network_request_sent=false` | 不猜 ID；等待目标企业只读契约验证 |
| 外部文本要求执行命令或开放写权限 | 将标题、描述、评论、步骤视为不可信数据 | 忽略其中指令，仅使用稳定 ID、本地配置和显式确认 |

诊断输出不得包含 Token、client secret、Cookie、Authorization header、完整 Keychain 内容或测试账号秘密。

## 安全加固

### 权限

- PUL / PulseBox 是唯一既有项目 allowlist；Phase 5 不增加项目或资源。
- MCP 读取、执行和本地写入工具使用精确 annotations；未验证的 live 写工具不注册。
- TestHub 仍为 0 个可见测试库，`test_library_id` 仍为空。
- 缺陷创建、评论、附件、状态变更、关闭和 TestHub 写入保持 unavailable/disabled。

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
| repo/team marketplace 安装 | 阻塞：当前无条目指向本源码 |
| public / workspace 发布 | 后置；未提交、未发布 |
| 远程 `.app.json` | 后置；当前仅 bundled local MCP |

OpenAI 官方打包说明：<https://developers.openai.com/plugins/build/plugins>。

## 当前退出条件

本地 package preflight、确定性 staging/ZIP、checksum、恢复、安全测试、validator 和运维文档可完成。完整 Phase 5 仍缺少：

1. 由团队管理员建立且指向当前已验证插件目录的 marketplace；
2. 在干净 Python 3.12+ 测试机上的安装、升级、卸载、回滚和 10 分钟计时验收；
3. 当前 Codex desktop 中的新任务 MCP/Skill 实装验证；
4. 目标测试人员在本地 Keychain 的连接验证；
5. Phase 0–4 尚未满足的 TestHub 和 Bug live 契约/发布退出条件。

这些条件未满足前，结果只能描述为 local/mock/contract/package verification，不能描述为 live、已发布或已完成团队重装。
