# ADR 0004：Phase 2 用例同步保持只读预览

- 状态：Accepted
- 日期：2026-08-15
- 基线：`docs/development-plan.md` Approved / v1.1

## 背景

PingCode 官方文档确认 `GET /v1/testhub/cases` 返回分页用例列表，但当前企业应用看不到任何 TestHub 测试库。创建/更新用例的企业必填字段、类型字典、目标库权限、远端变化语义、actor、部分失败和幂等行为也没有 live 证据。

## 决策

1. 注册只读 MCP 工具 `preview_case_sync`，不注册 `apply_case_sync`。
2. 官方列表文档没有提供可依赖的测试库查询参数，因此分页读取可见用例，并严格按响应中的 `library.id` 在本地过滤；不猜测 query 参数。
3. 只有本地项目配置的项目 ID、测试库 ID、测试库远端可见性都成立时才生成 ready preview。
4. 映射保存本地内容哈希和远端内容哈希。预览后若远端变化、双方同时变化、远端丢失或缺少基线，均产生 conflict，不能覆盖。
5. create/update 使用稳定本地幂等键；SQLite 逐项记录 pending/applied/failed，请求哈希变化会被拒绝。生产适配器仍无条件阻止写入，并审计阻止原因。
6. mock-contract preview 同样标记为不可 apply，避免把模拟结果描述为 live 成功。

## 启用 live apply 的必要条件

必须同时具备：live 写契约、明确的预览确认摘要、项目与测试库 allowlist、稳定幂等键、逐操作审计、远端变化复查、部分失败恢复策略，以及用户对确切写操作的单独确认。在此之前不可通过提示词、Skill 或直接 client 调用绕过禁用边界。
