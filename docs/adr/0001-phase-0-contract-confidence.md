# ADR-0001：PingCode 契约置信度与实测门禁

- 状态：Accepted
- 日期：2026-08-14
- 基线：`docs/development-plan.md` v1.1

## 决策

每个 PingCode 契约必须携带置信状态：`documented-live-pending`、`not-found-in-public-docs-live-required` 或后续实测得到的 `live-verified`。Mock/contract 测试不得把状态提升为 `live-verified`。

公开文档缺失写入端点、撤销语义、精确权限或企业字典时，客户端必须拒绝猜测。Phase 1 可以实现可配置的适配边界和 mock 测试，但只有测试企业的脱敏证据才能冻结具体写入语义。

所有写操作使用 QA Auto 本地幂等账本、审计 trace 和“查询/映射后再创建”策略；没有证据表明 PingCode 支持通用 Idempotency-Key，因此不得假设服务端提供幂等保障。

## 影响

- Phase 0 的公开契约与本地准备可以独立完成，真实秘密不是工程推进的前置条件。
- 完整 Phase 0 退出条件在 live checklist 关闭前保持未满足。
- Client Credentials `client_secret` 不进入 Spike 输出、插件包、本地配置、SQLite、日志或报告；正式连接只保存到 OS Keychain。
- 关系写入仍不得调用未知 API；企业 Token 失效仅使用供应商已记录的应用删除或 Secret 重置机制，并在测试企业验证延迟。
