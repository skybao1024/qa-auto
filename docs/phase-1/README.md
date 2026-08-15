# Phase 1：工程骨架与连接层

状态：mock/contract 范围完成；真实 Client Credentials 连接、项目发现和目标 Bug 读取已通过，TestHub 读取验收待配置。

## 已实现

- Python 3.12+ `pyproject.toml`，`uv`/pip 兼容依赖、Ruff、mypy、pytest 与覆盖率配置。
- `plugin-creator` 规范生成并验证的 `.codex-plugin/plugin.json`、三条 Skill 和本地 `.mcp.json`。
- 异步 PingCode client：Bearer 企业 Token、0-based 分页、429 `x-pc-retry-after`、可重试 5xx、401/403/404/冲突错误映射。
- 写请求默认不重试；只有调用方已在 SQLite 预留幂等键时才允许传入 `idempotency_key` 开启安全重试。客户端不会假设 PingCode 支持通用 Idempotency-Key。
- OS Keychain 凭据抽象与连接状态机；SQLite 只存 Keychain 引用、认证模式、幂等记录和审计元数据。
- Client Credentials 企业 Token 签发与续签；成功时更新 Keychain/过期时间，错误凭据转 `credentials_required`，临时故障保留 `renewal_required`，不会继续使用过期 Token。
- `qa-auto connect` 只把非秘密 `client_id` 放入参数，`client_secret` 由隐藏提示输入；不需要 Browser、OAuth Broker 或回调地址。
- 本地 stdio MCP Server 与三项只读工具：`get_connection_status`、`list_test_contexts`、`get_work_item_context`；三者均标注 `readOnlyHint=true`、`destructiveHint=false`、`openWorldHint=false`。工作项工具支持项目范围内的 `SCO-735` 类展示编号解析，并只接受唯一精确匹配。
- `qa-auto init`、`qa-auto doctor`、`qa-auto connect`、`qa-auto disconnect`。
- 配置秘密键拒绝、日志/文本脱敏和 untrusted PingCode 工作项标记。

## 验证命令

```bash
uv sync --extra dev
uv run ruff check .
uv run mypy src
uv run pytest
uv run pytest --cov=qa_auto --cov-report=term-missing
python3 /path/to/plugin-creator/scripts/validate_plugin.py .
```

## 本地使用

```bash
uv run qa-auto init
uv run qa-auto doctor
```

连接企业应用：

```bash
uv run qa-auto connect --client-id '<non-secret-client-id>'
```

随后在隐藏提示中输入 `client_secret`。不要把 secret 写入 `.env`、仓库、插件、测试快照或聊天。

## Phase 1 门禁判断

工程、mock 与契约门禁可执行。2026-08-14 已完成 Client Credentials 连接、`doctor`、项目发现及目标 Bug 的脱敏只读实测。完整退出条件“测试人员可以安装开发版、连接 PingCode 并读取目标项目/测试库”尚需：

1. 为企业应用增加所需的 TestHub 只读范围；
2. 确认应用数据范围包含目标测试库（当前实测返回 0 个可见测试库），选择后把非敏感 `test_library_id` 写入 `qa-auto.yaml`；
3. 执行 `list_test_contexts` 的 TestHub 部分和基础字典读取实测。

在这些外部条件具备前，Phase 2 不应冻结 PingCode 写入字段或状态映射；本地骨架和自动化测试可以继续演进。

## 2026-08-15 门禁复查

真实只读复查再次得到：连接正常、目标项目可见、TestHub 测试库接口成功但返回 0 个资源。Phase 1 的工程、连接、项目读取和本地 MCP 门禁保持通过；“读取目标测试库”的完整退出条件仍未关闭。该外部阻塞不妨碍 Phase 2 的本地/mock/contract 开发，但所有 TestHub 写入继续禁用。

用户随后明确把当前接入目标从 `SCO / Scopelabs webapp` 切换为 `PUL / PulseBox`。只读项目列表精确返回唯一 PulseBox 项目，本地 `qa-auto.yaml` 已改用其经验证的内部项目 ID。未创建或关联测试计划，未执行远端写入。
