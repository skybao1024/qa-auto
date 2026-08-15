# Phase 2：测试用例生成与同步

状态：本地/mock/contract 工程范围完成；真实 TestHub 资源与写入契约待外部配置，未达到 Phase 2 完整退出条件。

## 已实现

- `qa-auto.case` v1 Pydantic schema：稳定 `local_case_id`、`source_refs`、标题、P0–P3、测试类型、前置条件、有序步骤/预期、标签、自动化候选和 `unknowns`。
- Unicode/空白归一化、来源与标签排序、确定性 canonical JSON、SHA-256 内容指纹和初始稳定 ID；持久化后内容编辑不重算 ID。
- 项目内 `qa-cases/**/*.case.yaml` 资产格式、指纹校验、重复 ID 检查、大小限制、相对路径和 symlink escape 防护。
- create/update/skip/conflict 预览；未映射同标题、远端丢失、缺少远端基线、远端变化和双方变化均安全冲突。
- SQLite 本地/远端用例映射、稳定幂等账本、逐操作 pending/applied/failed 状态和审计边界；同一操作不能换请求哈希或幂等键。
- PingCode 用例 schema、`GET /v1/testhub/cases/{id}` 读取及 `GET /v1/testhub/cases` 的 0-based 分页。官方未公开稳定的测试库 query 参数，因此按响应 `library.id` 本地过滤。
- 只读 MCP `preview_case_sync`，同时验证配置项目、配置测试库及测试库远端可见性；输出不包含远端正文或秘密。
- 生产 `DisabledCaseSyncAdapter`：即使确认摘要匹配也阻止 live 写并记录审计。MCP 不注册 `apply_case_sync`；mock-contract 预览也不能 apply。
- `generate-test-cases` Skill 已对齐真实 schema、资产路径、`preview_case_sync` 和当前写入禁用边界。
- 生成质量评估清单第一版位于 `evals/generate-test-cases-v1.yaml`。

## 安全与恢复验证

- 重复同步预览：双方等于上次基线时为 skip，不产生 create。
- 远端变化：远端单改或双方变化均为 conflict。
- 路径穿越：绝对路径、`..`、错误后缀和 symlink escape 均拒绝。
- Prompt injection：外部文本只作为 schema 数据/哈希输入，不改变工具、路径或权限。
- 部分失败准备：逐操作状态可从 SQLite 恢复；重试必须保持相同 action、请求哈希和幂等键。
- 写入禁用：生产适配器对摘要不匹配和契约未验证分别审计，均不调用 PingCode。

## 2026-08-15 真实只读验证

- Client Credentials：connected。
- 项目列表：49 个可见项目；`PUL / PulseBox` 唯一精确匹配并已切换为本地 allowlist 目标。
- TestHub 测试库：接口成功，0 个可见资源。
- 本地 `test_library_id`：未配置。
- PingCode 写入：0 次。

结论：最小外部阻塞是目标测试库未进入企业应用可见数据范围，或企业尚无可见测试库。后续只需用户提供测试库名称供只读选择，或调整应用数据范围；不要在聊天提供 `client_secret`。

## 本地用例与 PingCode 的关系

PingCode 不是本地用例生成、保存、评审或执行的前置条件。本地 `qa-auto.case` 资产是项目事实源，可以在没有测试库和测试计划时独立使用。PingCode TestHub 同步用于集中管理、计划、结果和工作项关联；当前作为待外部配置的可选集成保持禁用。由于 Approved v1.1 的 Phase 2 完整退出条件仍包含幂等同步到 TestHub，仅使用本地用例不会关闭该里程碑，但不阻塞继续开发 Phase 3 的本地 Runner 与报告能力。

## 验证命令与结果

```bash
.venv/bin/ruff check .
.venv/bin/mypy src
.venv/bin/pytest --cov=qa_auto --cov-report=term-missing
.venv/bin/python spikes/pingcode_phase0.py check-contract
.venv/bin/python spikes/pingcode_phase0.py mock
.venv/bin/python /path/to/plugin-creator/scripts/validate_plugin.py .
```

2026-08-15 最终结果：Ruff 通过；mypy（Python 3.12 target）通过；77 tests passed；branch coverage 89.30%；Phase 0 contract/mock 通过；插件 validator 通过；评估 YAML 解析通过。插件 cachebuster 已按 `plugin-creator` 更新为 `0.1.0+codex.20260815013738`。当前没有指向本项目的已配置 marketplace 条目，因此未手改 marketplace，也未声称完成重装。Mock/contract 通过只证明本地策略可执行，不表示 live TestHub 同步成功。

## Phase 2 退出条件判断

未达到。已完成“从证据生成/保存资产并给出确定性同步预览”的本地工程门禁；仍缺少一个可见测试库、真实读取用例、用户确认后的专用资源 live 幂等同步，以及重复 live 执行不重复创建的证据。当前不得把 Phase 2 描述为完整完成。
