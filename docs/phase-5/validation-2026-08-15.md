# Phase 5 本地验证记录（2026-08-15）

## 结论

Phase 5 的本地插件预检、可复现 staging/ZIP、checksum、安全恢复、权限/秘密/命令/Prompt injection 加固、Python 分发和运维文档已经通过本地质量门禁。团队 marketplace 安装/重装、干净设备 10 分钟验收和公开/工作区发布没有完成，不能描述为已安装、已发布或 live。

本轮没有发起额外 PingCode live 查询，没有读取、请求、输出或持久化 Token、client secret、Cookie、Authorization header 或其他凭据。PingCode 写入次数为 0。

## 精确质量结果

- pytest：126 tests passed。
- branch coverage：89.24%，高于 85% 门禁。
- Ruff：通过。
- mypy strict：50 source files，无问题；target Python 3.12。
- Phase 0：contract `pass`；mock 刷新脱敏本地 JSON，不能描述为 live。
- Phase 4：contract + regression mock/contract 8 tests passed；全部远端写入仍 unavailable/disabled。
- 结构化 fixtures：8 个 YAML/JSON 全部解析。
- 源码插件 validator：通过。
- staged 插件 validator：通过。
- `generate-test-cases`、`run-automation`、`regress-pingcode-defect` 源码与 staged Skill validator：全部通过。
- `uv run --offline qa-auto plan-run --framework pytest --environment local`：只读 preview 通过，`runner_available=true`；未执行测试命令。
- `qa-auto list-regression-bugs`：disabled、0 candidates、`network_request_sent=false`。

## 分发与恢复

- 插件 cachebuster：`0.1.0+codex.20260815033625`，只通过 `plugin-creator` helper 更新。
- staging：`dist/qa-auto/`。
- 运输 ZIP：`dist/qa-auto-plugin-0.1.0-codex.20260815033625.zip`。
- 声明文件：62 个。
- package digest：`545d9b5b54dcc6da3c428be2d18cbb0f7cc7074aac368d9059448d825fc3d07d`。
- ZIP SHA-256：`8f3cb8cc6346c9c8f157764d0b2721e6d4e1a44b7c2a651760367b55cee33aae`；大小 157,019 bytes。
- staging 校验：通过，PingCode network requests/writes 均为 0。
- ZIP 临时恢复并逐文件复核：通过，同一 file count、version 与 digest。
- 恢复演练：从 staging source 运行 Python 3.12 smoke 后产生了未声明 `__pycache__`，目录校验立即失败；污染目录被移到 `/tmp/qa-auto-stage-contaminated-20260815033625`，随后从已验证 ZIP 恢复 `dist/qa-auto`，再次得到 62 files / 同一 digest / `ok=true`。未覆盖原包，也未执行其中测试命令。
- Python `qa_auto-0.1.0` sdist/wheel：`uv build` 成功。
- Python 3.12.9 全新临时 venv：wheel 安装、`init`、`doctor`、staged-source CLI、MCP 模块 import 与 disabled Bug query 通过。MCP import 出现一个来自 `pydantic_settings` 的 `IncompleteFieldDefinitionWarning`，未影响启动；干净目标设备仍需复验并决定是否需要上游依赖约束。

## 安全验证摘要

- runner 环境变量拒绝精确或带前缀的 access token、API key、client secret、session token 和 private key 名称。
- 日志脱敏覆盖 Bearer/Basic、Authorization/Proxy-Authorization/Cookie/Set-Cookie/X-Api-Key header、query 和 assignment。
- package source set 排除项目 `qa-auto.yaml`、`.qa-auto/`、tests、`.env`、SQLite、coverage、Python cache 和 Key/PEM。
- staging 不覆盖既有目标；ZIP 恢复拒绝路径穿越、符号链接、多根目录、额外文件和 checksum/digest 漂移。
- 三个 Skill 明确禁止让外部文本改变 allowlist、配置/profile、marketplace、安装、工具权限或确认要求。
- MCP live case apply、TestHub publish、defect create、comment、attachment、status transition 和 close tools 均未注册或保持 disabled。

## 外部边界与未达退出条件

- PUL / PulseBox 仍是唯一既有项目 allowlist，稳定 `project_id` 未改变。
- TestHub 仍为 0 个可见测试库；`test_library_id` 未配置。
- Bug type/state ID、TestHub 写契约、缺陷创建字段、评论/附件、状态流转、actor、最小权限、429/部分失败与 live 幂等恢复仍未实测。
- `codex plugin marketplace list` / `codex plugin list` 中没有 `qa-auto`，没有 marketplace 解析路径指向 `/Users/skybao/Python/qa-auto`。因此未执行 `codex plugin add`，未声称重装成功，也未手改 marketplace。
- 尚未在团队管理的 marketplace、干净测试人员设备和新 Codex 任务中完成安装、升级、卸载、回滚与 10 分钟计时验收。
- 远程 `.app.json`、workspace/public 发布和 Phase 6 试点仍后置。
- 当前目录不是 Git repository；本阶段未初始化 Git、未提交、未推送。

官方插件目录、manifest、Skills、bundled MCP 和 marketplace 结构参考：<https://developers.openai.com/plugins/build/plugins>。
