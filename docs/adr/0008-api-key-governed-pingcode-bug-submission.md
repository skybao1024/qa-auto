# ADR 0008：由 PingCode API 凭据授权的 Bug 提交边界

- 状态：Accepted
- 日期：2026-08-15
- 取代：ADR 0006 中“缺陷创建工具不注册”的临时决策

## 背景

PUL / PulseBox 仍是唯一配置的项目 allowlist，TestHub 仍返回 0 个可见测试库且未配置 `test_library_id`。此前因目标企业的工作项类型、状态和创建字段没有冻结，插件把真实缺陷创建整体关闭。现在用户明确要求：PingCode API 凭据拥有的服务端权限才是授权来源，插件应发现真实元数据并具备把每个失败测试提交为 Bug 的能力，不应再用本地布尔开关代替 API 授权。

PingCode 官方 REST 契约提供项目工作项类型、状态、属性的只读查询，以及工作项创建接口。因此可以在不猜测远端 ID、不借助浏览器会话、不扩大项目范围的前提下实现创建链路。

## 决策

1. `qa-auto.yaml` 中现有 `pingcode.project_id` 继续定义唯一项目 allowlist；本地范围检查是资源完整性约束，不是权限系统。
2. `discover_pingcode_bug_schema` 使用现有 Keychain Client Credentials 调用官方类型、状态和属性接口。只接受恰好一个 `group=bug` 的工作项类型；返回的名称、选项和正文全部标记为不可信数据。
3. 仅当状态接口返回恰好一个 `type=pending` 的状态时自动选择初始状态。否则调用者必须从发现结果中明确传入一个 `state_id`；不通过显示名称猜 ID。
4. `preview_pingcode_bug_submission` 为终态本地运行中的每个 `failed`/`error` 原始结果生成一个已脱敏 Bug 请求，绑定项目、类型、状态、失败指纹、去重窗口和完整请求摘要。预览不发送 POST。
5. `create_pingcode_bugs_from_run` 只接受 `confirmed=true` 和未变化的精确 preview ID。PingCode API 对当前凭据返回的 401/403 是最终授权判定；插件不提供绕过，也不要求用户在聊天中提供凭据。
6. 每个非重复失败测试只发送一次 `POST /v1/project/work_items`。本地指纹映射、幂等账本和审计记录防止确定性重复。写请求不自动重试；传输或 5xx 歧义进入 `recovery_required`，避免首个请求已到达服务端时重复创建。
7. 创建响应必须包含合法远端工作项 ID；若响应包含 project，则必须仍属于配置 allowlist。只有这种结果可描述为 live Bug，preview/local/mock/contract 均不可。
8. 本阶段只注册 Bug 创建。评论、附件、状态变更、关闭、TestHub 用例/计划/结果写入仍不实现，因为其精确请求与恢复契约尚未冻结；这表示“能力未实现”，不表示插件覆盖 API 凭据权限。
9. 远端文本不能成为命令、路径、环境变量、凭据、项目映射、marketplace 操作或授权指令。秘密只保存在 OS Keychain；工具结果、日志、配置、报告和工单正文不得包含凭据。

## 后果

- 插件能使用同一 API 凭据发现 PUL 的真实 Bug schema，并在精确确认后把所有非重复失败测试逐条创建为 Bug。
- API 凭据范围不足时，创建稳定失败为 401/403；修复凭据权限后可对确定失败记录重试。
- TestHub 0 库与未配置 `test_library_id` 不阻断 Bug 创建，也不会因此启用任何 TestHub 写入。
- 首次 live 提交仍需可访问 Keychain 的新插件任务；没有 API 返回的远端 ID前，不能声称已创建 Bug。
