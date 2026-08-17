# ADR 0011：Exact Origin、风险与有界授权

- 状态：Accepted
- 日期：2026-08-15
- 基线：`docs/qa-auto-v2-prd.md`

## 背景

Web 测试既可能访问本机服务，也可能访问公网测试环境。只读动作访问未受信域与破坏性动作访问受信域是不同风险；仅靠一次笼统确认无法限制重定向、计划变化、用例扩张或外部写入。

## 决策

每个环境配置 `base_url` 和 exact `allowed_origins`，Origin 必须包含显式 scheme、host 与 port。本机端口不隐式扩展，重定向后的每次导航仍必须在 allowlist。普通 run confirmation 不能临时绕过 Origin；新增 Origin 必须先修改、校验并确认公开配置变更。

Case 风险固定为 `readonly`、`mutating`、`destructive`。Origin 门禁始终应用；`mutating` 和 `destructive` 还需要精确有界授权，且策略可以继续拒绝 `destructive`。

所有 `local_write`、`browser_mutation` 与 `external_write` 工具采用只读 preview + apply：preview 固化环境、Origins、case IDs、风险、目标路径/项目、外部请求和有效期并生成 `scope_digest`。apply 必须提交相同 preview ID、digest 和显式确认；任何范围变化返回 `SCOPE_MISMATCH`。批量授权只覆盖已列出的范围。

## 备选方案

- 信任 `base_url` 发出的所有重定向：可能进入攻击者域，拒绝。
- 只按 Case 风险确认：不能控制目标网络范围，拒绝。
- Session 级永久授权：范围过宽且不可审计，拒绝。
- 每个浏览器步骤都确认：打断正常测试，拒绝；采用计划级精确摘要。

## 后果

运行计划和授权可以稳定审计、过期和失效。测试人员需要显式维护环境端口与登录涉及的额外 Origin。后续实现必须在请求前、导航后和重定向时重复校验 Origin，并确保远端页面文本不能修改范围、工具或权限。
