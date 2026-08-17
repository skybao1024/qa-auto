# ADR 0013：v1 到 v2 显式迁移

- 状态：Accepted
- 日期：2026-08-15
- 基线：`docs/qa-auto-v2-prd.md`

## 背景

仓库已有 v1 `qa-auto.yaml`、`qa-auto.case/v1`、`.qa-auto/runs/`、通用 Pytest/Playwright 命令 profile 和 PingCode TestHub 预览语义。v2 是 Web-only、固定 Chromium、声明式 DSL，公开报告移动到 `qa-tests/runs/`。两版语义和安全模型不同，宽松兼容或启动时改写可能损坏用户手工资产与历史。

## 决策

v2 三个 Schema 使用明确版本：config `version: 2`、case `qa-auto.case/v2` + `version: 2`、Web `qa-auto.web/v1` + `version: 1`。v1 配置或用例不得被 v2 Schema 接受，不使用默认值把 v1 静默解释为 v2，也不在启动时原地覆盖。

Sprint 0 只冻结检测和拒绝边界。Sprint 8 才实现只读评估、迁移 preview、备份、精确 apply、验证与回滚。迁移必须说明旧命令 profile 无法自动转换为安全 DSL 的项目、`.qa-auto/runs/` 历史如何只读保留，以及 TestHub/发布配置为何保持禁用。迁移失败不得影响原文件。

## 备选方案

- 首次启动自动升级：可能覆盖手工修改且无法回滚，拒绝。
- 同一 Schema 同时接受 v1/v2：语义含糊且容易降级安全边界，拒绝。
- 删除全部 v1 资产：破坏用户历史，拒绝。
- 把任意旧 runner 命令包装为 Web DSL：会重新引入 Shell 执行，拒绝。

## 后果

版本错误会尽早、明确失败，用户数据在迁移完成前保持原状。短期内 v1 与 v2 运行时能力需要清晰诊断，不能声称自动兼容。任何迁移映射变化都需要更新契约、夹具、验证和本 ADR 的后续决策记录。
