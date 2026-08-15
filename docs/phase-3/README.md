# Phase 3：自动化执行与结果回传

状态：本地/mock/contract 工程范围已实现；真实 PingCode TestHub 回传保持禁用，Phase 3 完整退出条件未达到。

## 已真实完成的本地能力

- 不可变 Pydantic 运行域：`TestRun`、`CaseResult`、`Artifact`、`RunTotals`、`RunnerInfo`、`RunTrigger` 和 `RunCorrelation`；UTC 时间、精确 totals 和显式状态迁移均验证。
- `TestRunnerAdapter` 的 `detect/plan/execute/collect/cancel` 边界，以及 Pytest、Playwright、JUnit 适配器。
- 受控命令模板转 argv、`shell=False`、项目根 cwd、命名 selection profile、路径与命令控制字符拒绝、最小环境转发、超时和取消。
- JUnit/Pytest/Playwright 统一归一化：逐用例 passed/failed/skipped/error、毫秒耗时、失败摘要和稳定 case ID；runner/JUnit 原始事实优先于退出码或 AI 解释。
- passed、failed、skipped、timeout、cancel 和 runner error 都生成独立 `.qa-auto/runs/<run_id>/`，包含 `report.html`、`summary.json`、`junit.xml`、脱敏 `run.log` 和 `artifacts/`。
- 报告采用逐文件同目录临时文件、fsync 和 `os.replace`；`summary.json` 最后写入作为提交标记。无提交标记的部分目录可恢复，已有提交标记的重复 run 不重写。
- 产物只接受项目根内的普通文件，拒绝 symlink escape，按扩展名、单文件 25 MiB 和单次 100 MiB 限制复制，并记录 SHA-256。
- SQLite 保存运行身份、状态、报告路径、审计和唯一回传记录；同一 `run_id` 不能换项目、revision、环境、runner、trigger 或 correlation。
- CLI：`plan-run`、`run`、`get-test-run`、`cancel-run`。MCP：`preview_test_run`、`run_test_automation`、只读 `get_test_run`、`cancel_test_run`。
- `run_test_automation` 与取消工具明确标注本地进程/文件/SQLite 副作用，分别要求精确 `confirmed_scope_id` 或 `confirmed_run_id`。

## 已完成的 mock/contract 能力

- `TestPlanContract`、`CaseResultContract`、`AttachmentContract`、`RunPublishEnvelope` 和 `PublishResult` 严格 schema。
- `MockPingCodeRunPublisher` 只记录内存请求，明确返回 mock，不执行网络 I/O。
- `DisabledPingCodeRunPublisher` 对同一 `(run_id, pingcode_testhub)` 幂等记录一次禁用结果并写本地审计；不会调用 PingCode client。
- 测试覆盖恶意参数、路径穿越、prompt injection、不可信 JUnit 文本、秘密脱敏、重复运行、部分目录恢复、symlink 证据逃逸和重复回传记录。

## 外部待验证

- 当前 PUL / PulseBox 项目只读 allowlist 已配置。
- TestHub 仍为 0 个可见测试库；`qa-auto.yaml` 没有 `test_library_id`。
- 未验证目标企业的测试计划必填字段、执行用例/本地 case 映射、状态字典 ID、步骤结果语义、附件主体/MIME/大小限制和所需最小权限。
- 本阶段没有执行任何真实 PingCode 写入，也没有把 mock/contract 描述为 live。

## 恢复与幂等边界

- queued 记录可用同一不可变身份重新进入执行；terminal 记录直接返回既有报告。
- running 记录不会被第二个执行覆盖，避免同一 `run_id` 并发。进程重启后的 running 记录需要人工判定原进程已结束后再做明确恢复处理；MVP 不自动续跑未知外部进程。
- 报告若在 `summary.json` 前中断，下次写入会补齐/替换固定文件；若 `summary.json` 已存在，认为报告已提交并保持不变。
- 同一 `run_id + destination` 只允许相同请求哈希；换 payload 会拒绝，避免重复附件或结果记录。

## 验证命令

```bash
.venv/bin/ruff check .
.venv/bin/mypy src
.venv/bin/pytest --cov=qa_auto --cov-report=term-missing
.venv/bin/python spikes/pingcode_phase0.py check-contract
.venv/bin/python spikes/pingcode_phase0.py mock
.venv/bin/python /path/to/plugin-creator/scripts/validate_plugin.py .
.venv/bin/python /path/to/skill-creator/scripts/quick_validate.py skills/run-automation
```

## 2026-08-15 最终本地验证

- Ruff：通过。
- mypy strict（Python 3.12 target）：39 个 source files，无问题。
- pytest：101 tests passed。
- branch coverage：89.49%，超过 85% 门禁。
- Phase 0 contract/mock：通过；mock 只写入脱敏本地验证报告，不代表 live。
- 插件 validator：通过。
- `run-automation` Skill quick validator：通过。
- 生成评估 YAML：解析通过。
- `qa-auto plan-run --framework pytest`：在 `uv run --offline` 本地环境中只读验证，返回精确 argv、项目根、900 秒 timeout、确认 side effects、稳定 scope digest，runner 可发现；未执行该预览命令所展示的测试副作用。
- 插件 cachebuster：`0.1.0+codex.20260815022939`，由 `plugin-creator` helper 更新；未手改 marketplace，当前未声称完成 marketplace 重装。
- PingCode 写入：0 次。本轮没有请求或持久化 Token、client secret、Cookie 或 Authorization header。

## Phase 3 退出条件判断

未达到完整退出条件。本地成功、失败、跳过、超时、取消和 runner error 已准确、独立、可追溯；但“准确回传”中的 live PingCode 部分仍缺少可见测试库、专用测试资源、企业实际状态字典、计划/执行/附件契约和幂等 live 证据。在这些外部条件完成前，生产回传继续禁用。
