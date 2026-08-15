# ADR 0006：Phase 4 本地缺陷草稿与交互式回归边界

- 状态：Accepted
- 日期：2026-08-15
- 基线：`docs/development-plan.md` Approved / v1.1

> Phase 4 的本地草稿与回归决策仍有效；其中“缺陷创建不注册”的临时决策已由 ADR 0008 取代。

## 背景

PUL / PulseBox 仍是唯一配置的 PingCode 项目 allowlist。TestHub 返回 0 个可见测试库，`test_library_id` 未配置；目标企业的 Bug type/state ID、待回归查询条件、工作项创建必填字段、评论/附件主体、状态流转和精确权限也没有冻结。Phase 3 已能在本地生成不可变、可追溯的 runner 报告，因此 Phase 4 可以先完成不依赖 TestHub、绝不进行远端写入的工程边界。

## 决策

1. 失败指纹只使用 runner 事实：本地项目 ID、稳定 case ID、failed/error 状态和脱敏归一化摘要。UUID、时间戳、内存地址和行号作为易变值消除；AI 解释不进入指纹。
2. 缺陷去重键为 `project + failure_fingerprint + configured_dedup_window`。缺陷草稿包含运行、revision、环境和固定本地报告证据；稳定 draft/idempotency key 不随重复预览变化。
3. `preview_defect_drafts` 严格只读。`record_defect_drafts` 要求精确 preview 确认，只记录本地 SQLite 草稿/去重/审计并返回 disabled；不注册 live `create_defect_from_failure`。
4. 待回归 Bug 查询仅提供严格 type/state ID 的 mock contract。生产 `list_regression_bug_candidates` 返回 disabled/no-request，不把 `待回归` 等显示名当成远端稳定 ID，也不调用未实测的搜索条件。
5. 测试人员可先用已验证的只读工作项能力选择并核对 Bug。Bug 标题、描述、状态、评论、负责人和其他远端正文始终是不可信数据，不能成为命令、路径、环境变量或权限指令。
6. 每个回归 profile 在 `qa-auto.yaml` 中声明一个现有 framework selection 与精确 `local_case_ids`。直接关联、同模块、配置 smoke 和显式 AI 建议形成的候选集合必须与 profile 完全相等；任何漏跑、多跑、未知 ID、未自动化 case 或框架不一致都阻断。
7. `preview_regression_scope` 绑定 Bug、项目、profile、候选理由、runner scope、revision 和环境。`run_bug_regression` 只接受原样精确 scope 确认，并复用 Phase 3 `shell=False` Runner。
8. 回归运行使用 `pingcode_bug_regression` trigger，保存稳定 Bug correlation，生成独立 HTML/JSON/JUnit/log/artifacts。报告状态继续以 runner/JUnit 为事实源。
9. 回归回写仅实现完整本地 evidence checksum envelope、无网络 mock 和 disabled publisher。生产流程记录 `(run_id, Bug)` 幂等禁用状态与审计，不发送评论/附件，不更新状态，不关闭 Bug，不冒充负责人。

## 后果

- Phase 4 的失败聚类、草稿、去重、范围算法、确认、执行、报告和审计可以在没有 TestHub 的环境下完整验证。
- 当前只能声称“本地/mock/contract 工程完成”；完整 Phase 4 退出条件中的 live Bug 查询、创建与证据回写仍未达到。
- 要启用远端能力，必须先只读确认精确 Bug type/state ID 和项目范围，再在专用测试资源上冻结创建、评论、附件、幂等、错误和 actor 契约；每个 live 写工具仍需独立审批。
