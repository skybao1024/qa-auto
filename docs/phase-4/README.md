# Phase 4：缺陷创建与交互式 Bug 回归

状态：本地/mock/contract 工程范围已实现；真实 PingCode 缺陷创建、评论、附件、状态流转和关闭保持禁用，Phase 4 完整退出条件未达到。

## 已实现的本地能力

- runner 事实驱动的失败指纹：项目、稳定 case ID、failed/error 状态和脱敏摘要；消除 UUID、时间戳、内存地址与行号波动。
- 缺陷草稿包含稳定 draft/idempotency key、dedup window、运行/revision/环境、已脱敏 failure fact 与固定本地报告证据；不包含凭据或猜测的远端字段。
- SQLite 以 `project + fingerprint + window` 唯一去重，保存首个来源运行、disabled 状态和本地审计；重复确认不会创建第二条草稿。
- `preview_defect_drafts` 只读；`record_defect_drafts` 需要精确 preview ID 和显式确认，仅有本地 SQLite 副作用。
- 回归 profile 将一个已有 runner selection 与精确本地 case ID 集合绑定。直接 Bug 关联、显式关联、同模块 tag、配置 smoke tag 和 AI 建议形成候选；profile 多跑或漏跑均阻断。
- AI 建议只接受已存在的稳定 local case ID 与脱敏理由。Bug/建议文本不会进入 argv、路径或环境变量。
- `preview_regression_scope` 输出必选/建议理由、排除项、精确 argv/cwd/timeout/revision/environment、blocker 和稳定 scope digest。
- `run_bug_regression` 只接受未变化的精确 scope 确认，复用 Phase 3 受控 Runner，产生唯一回归 `run_id`、`pingcode_bug_regression` trigger、Bug correlation 和完整独立报告。

## 已实现的 mock/contract 能力

- Bug 候选查询 contract 要求精确 project/type/state ID；`MockPingCodeBugReader` 只过滤内存 fixture，不执行网络 I/O。
- 生产 `DisabledPingCodeBugReader` 总是返回 disabled/no-request，并明确缺少的 Bug type/state ID；不猜测 `待回归` 等显示名。
- 缺陷创建与回归回写分别提供无网络 mock adapter；重复 idempotency key 或 `(run_id, Bug)` 返回 duplicate。
- 回归 evidence envelope 对 HTML、JSON、JUnit、log 和 runner artifacts 生成 SHA-256/size，并固定 `close_bug=false`、`status_transition=null`、远端 actor 为 enterprise application。
- 生产 disabled publisher 只记录本地 `(run_id, pingcode_bug:<id>)` 状态和审计，不发送评论、附件、更新或关闭请求。

## MCP 与 CLI

- 只读：`list_regression_bug_candidates`、`preview_regression_scope`、`preview_defect_drafts`。
- 本地副作用：`run_bug_regression`、`record_defect_drafts`；两者都需要精确确认，且明确不写 PingCode。
- live `create_defect_from_failure` 和 `publish_regression_outcome` 不注册。
- CLI：`list-regression-bugs`、`plan-regression`、`regress`、`preview-defects`、`record-defects`。

## 当前项目外部边界

- PingCode 项目 allowlist 保持 PUL / PulseBox 的既有稳定 `project_id`，未扩展到其他项目。
- TestHub 仍为 0 个可见测试库；`qa-auto.yaml` 仍未配置 `test_library_id`。
- 当前只配置显示策略 `fixed_states: [待回归]`，未配置或实测稳定 `bug_type_ids` / `fixed_state_ids`；因此生产候选查询安全禁用。
- 未实测缺陷创建必填字段、评论/附件主体、最大大小、状态转换、actor、最小权限、429/部分失败和 live 幂等恢复。
- 本阶段执行真实 PingCode 写入 0 次；mock/contract 结果不能描述为 live。

## 配置契约示例

下面只展示本地 profile 结构；case ID 和 selection 必须来自仓库事实，不能照抄占位值：

```yaml
regression:
  fixed_states: [待回归]
  fixed_state_ids: []
  bug_type_ids: []
  smoke_tags: [smoke]
  defect_dedup_window: active
  profiles:
    bug-profile:
      framework: pytest
      selection: configured-runner-selection
      local_case_ids:
        - case-from-local-assets
```

## 验证命令

```bash
.venv/bin/ruff check .
.venv/bin/mypy src
.venv/bin/pytest --cov=qa_auto --cov-report=term-missing
.venv/bin/python spikes/pingcode_phase0.py check-contract
.venv/bin/python spikes/pingcode_phase0.py mock
.venv/bin/python /path/to/plugin-creator/scripts/validate_plugin.py .
.venv/bin/python /path/to/skill-creator/scripts/quick_validate.py skills/run-automation
.venv/bin/python /path/to/skill-creator/scripts/quick_validate.py skills/regress-pingcode-defect
```

## 2026-08-15 最终本地验证

- Ruff：通过。
- mypy strict（Python 3.12 target）：49 个 source files，无问题。
- pytest：116 tests passed。
- branch coverage：89.61%，超过 85% 门禁。
- Phase 0 contract/mock：通过；mock 只刷新脱敏本地报告，不代表 live。
- Phase 4 contract JSON 与两份评估 YAML：解析及契约测试通过。
- 插件 validator：通过；`generate-test-cases`、`run-automation`、`regress-pingcode-defect` 三个 Skill validator 全部通过。
- `uv run --offline qa-auto plan-run --framework pytest`：只读预览通过，runner 可发现；未执行测试命令。
- `qa-auto list-regression-bugs`：返回 disabled、0 candidates、`network_request_sent=false`，未请求 PingCode。
- 插件 cachebuster：`0.1.0+codex.20260815030124`，由 `plugin-creator` helper 更新；未手改 marketplace。当前没有任何已配置 marketplace 指向本项目，因此按更新规则未声称或强行执行重装。
- PUL / PulseBox allowlist 保持不变；TestHub 仍为 0 个可见测试库，`test_library_id` 仍未配置。
- PingCode 写入：0 次。本轮没有请求、输出或持久化 Token、client secret、Cookie 或 Authorization header。

## Phase 4 退出条件判断

未达到完整退出条件。本地选择、确认、执行、独立报告、失败草稿、去重和审计已经可执行；live 待回归 Bug 查询、缺陷创建与证据回写仍缺少目标企业精确契约和专用资源验证。在这些外部条件满足前，生产远端工具继续保持 unavailable/disabled。
