# ADR 0005：Phase 3 本地 Runner 与禁用回传边界

- 状态：Accepted
- 日期：2026-08-15
- 基线：`docs/development-plan.md` Approved / v1.1

## 背景

目标 PingCode 项目已只读确定为 PUL / PulseBox，但 TestHub 仍返回 0 个可见测试库，`test_library_id` 未配置。公开接口方向不足以冻结目标企业的计划必填字段、执行状态 ID、步骤语义和附件主体。另一方面，本地 `qa-auto.case` 与项目自动化不依赖 TestHub，可以独立执行并形成事实报告。

## 决策

1. 本地 Runner 采用 `preview_test_run` 与 `run_test_automation` 两步边界。执行必须携带用户明确确认的精确 `scope_id`。
2. 命令来自 `qa-auto.yaml` 单行模板，并用受控 `shlex` 转为 argv，始终 `shell=False`。运行范围只能选择配置中的命名 profile；外部文本永不追加到 argv。
3. 工作目录固定为解析后的项目根。绝对路径、`..`、shell 控制字符、秘密形态参数和未配置 selection 全部拒绝。
4. 子进程只接收基础运行环境和项目显式 allowlist 的变量名；值不进入预览、SQLite、报告或日志。Token、Cookie、Authorization、client secret 和 password 形态变量不可配置为转发项。
5. JUnit XML 是逐用例结果事实源。AI 不得改变状态；runner 非零退出但无对应失败事实时记录为 runner error。
6. 每个 `run_id` 在 `.qa-auto/runs/<run_id>/` 形成独立、可恢复的报告目录。`summary.json` 是提交标记；其存在后重复 `run_id` 不再重写报告。
7. SQLite 保存不可变运行身份、状态迁移、报告路径、审计和唯一 `(run_id, destination)` 回传记录。不会保存凭据或环境变量值。
8. PingCode 计划、执行结果和附件仅实现严格 schema、无网络 mock 以及 `DisabledPingCodeRunPublisher`。当前不注册 live publish 工具，不猜测测试库、状态 ID 或远端字段。

## 后果

- Phase 3 的本地执行、报告和恢复边界可在没有 TestHub 的环境中验证。
- 执行项目测试代码本身仍是明确副作用，必须展示范围并确认；它不是隔离容器或任意 Shell 能力。
- 进程取消只在持有该子进程的本地 MCP/CLI 进程内发送信号；跨进程/重启自动续跑不属于 MVP。
- live 回传退出条件保持未关闭，直到专用测试库、状态字典、计划/执行/附件契约和最小权限全部只读/专用资源实测完成。
