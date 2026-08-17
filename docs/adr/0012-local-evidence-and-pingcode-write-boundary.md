# ADR 0012：原始报告事实、本地证据与 PingCode 写边界

- 状态：Accepted
- 日期：2026-08-15
- 基线：`docs/qa-auto-v2-prd.md`

## 背景

自动化失败会驱动 Bug 和回归结论。若报告渲染器改写状态、运行异常不产出报告，或默认把截图/Trace 上传到 PingCode，就会破坏审计并泄露页面数据。不同 PingCode 项目又有自定义 Bug 类型、状态和字段，不能依赖客户特定 ID。

## 决策

每次普通或回归运行在 `qa-tests/runs/<run-id>/` 保存不可变 `raw-results.json`，并由其生成 `report.json`、`report.html`、`junit.xml`、`run.log` 和 `evidence/`。渲染器可聚合但不得把 `failed`、`error`、`skipped` 或 `cancelled` 改为 `passed`；启动失败和取消也必须形成终止报告。

截图、视频、Trace、Cookie、完整认证头和 storage state 默认只保存在工作区并脱敏。PingCode Bug 仅包含中文复现信息、结果摘要和本地证据引用，不在 MVP 上传附件。

创建 Bug 前必须动态发现目标项目的 Bug 类型、可用初始状态和必填字段，执行重复查询并产生精确 preview。只有 `create_pingcode_bugs_from_run` 可在 exact scope 授权后创建；写请求不盲目重试，超时/5xx 歧义进入恢复状态。TestHub apply、Bug 状态发布、评论和附件上传继续禁用，未经授权的 PingCode 写入不存在旁路。

## 备选方案

- 以 HTML 报告为事实源：格式变化且难以复现，拒绝。
- 失败时不写报告：丢失最关键证据，拒绝。
- 默认上传全部证据：隐私和远端契约未冻结，拒绝。
- 硬编码 Bug 字段或状态显示名：跨项目不可靠，拒绝。
- 写请求自动重试：可能产生重复 Bug，拒绝。

## 后果

Bug、回归和交接都可回到同一原始事实，报告可离线审计。用户需要自行管理本地证据保留与访问权限。未来开放附件、TestHub 或状态更新必须分别新增动态契约、preview/apply、恢复语义、ADR 和独立授权，不能复用 Bug create 的授权。
