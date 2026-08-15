# ADR-0003：Client Credentials 本机安全边界

- 状态：Accepted
- 日期：2026-08-14
- 基线：`docs/development-plan.md` v1.1
- 取代：ADR-0002

## 决策

内部 MVP 使用 PingCode OAuth2 Client Credentials，不部署 OAuth Broker，也不配置回调地址。管理员创建专用 QA Auto 企业应用并把数据范围限制到 MVP 必需资源；测试人员通过 `qa-auto connect --client-id <id>` 连接，`client_secret` 只能在隐藏提示中输入。

`client_id`、`client_secret` 和企业 access token 只保存到当前电脑的 OS Keychain。项目配置、SQLite、日志、报告、MCP 参数、技能文本和模型输出不得持有这些值。SQLite 只保存 `keyring://` 引用、认证模式、企业/范围元数据、过期时间、幂等记录和审计事件。

企业 Token 到期后，本地连接层使用 Keychain 凭据调用公开的 `GET /v1/auth/token?grant_type=client_credentials...` 重新签发。400/401/403 表示凭据需要重新输入；传输、429 或 5xx 不删除凭据，连接保持可恢复的续签状态。注销删除本机凭据与 Token；泄露处置通过 PingCode 重置 Secret 或删除应用完成。

## 身份与写入边界

PingCode 官方把 Client Credentials Token 定义为不区分用户身份的企业令牌。QA Auto 因此遵守以下规则：

- 远端 actor 固定视为 `enterprise_application`，不得宣称由 Bug 负责人、创建人或本地测试人员执行。
- `assignee_id` 等业务字段只改变资源属性，不代表调用身份。
- 每次写入必须绑定用户明确选择的项目和稳定资源 ID，并经过预览/确认与本地 allowlist 校验。
- SQLite 审计分别记录本地操作来源、企业应用 actor、目标 ID、动作、trace 和结果；不得记录秘密或完整敏感正文。
- 写入使用本地幂等账本；未知 PingCode 端点、状态或关联 body 不得猜测。

## 已接受风险

与每用户 Authorization Code 相比，共享 `client_secret` 和企业 Token 的泄露半径更大，PingCode 远端活动也无法按测试人员归因。用户基于“企业内部使用、输入 Bug ID 为主”的范围明确接受此取舍。缓解措施是应用最小数据范围、项目 allowlist、OS Keychain、隐藏输入、秘密扫描、轮换/设备清理流程，以及所有写操作的显式目标与本地审计。

若插件未来公开分发、跨企业使用或要求 PingCode 侧每用户审计，应重新启用每用户 Authorization Code/PKCE 方案，而不是继续分发企业应用 secret。
