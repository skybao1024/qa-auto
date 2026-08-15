# Phase 0：PingCode API 可行性 Spike

状态：公开契约与本地验证准备完成；Client Credentials、项目列表和目标 Bug 读取已完成首轮只读实测，其余测试企业实测待执行。

本目录记录公开文档事实、尚未证实的企业级语义和可重放验证方法。Mock 通过只表示 QA Auto 的契约、防护和错误策略可执行，不表示 PingCode 测试企业已经通过验收。

## 已由公开文档确认

- 公有云根地址为 `https://open.pingcode.com`，业务 API 使用企业 Bearer Token。
- Client Credentials 使用 `GET /v1/auth/token?grant_type=client_credentials...` 签发企业 Token；公开文档记录有效期为 30 天，删除应用或重置 Secret 会使 Token 失效。
- 项目、测试库、测试用例、测试计划、执行用例、执行结果字典、工作项、关联读取和附件上传端点存在。
- 列表通用分页从 `page_index=0` 开始，`page_size` 最大为 100。
- 每个使用者每分钟最多 200 次请求；429 返回错误码 `100038`，等待秒数来自 `x-pc-retry-after`。
- 批量操作通用错误码说明单批最多 100 项。

机器可读清单位于 `contracts/pingcode/phase0-contract.json`。

2026-08-14 的脱敏只读记录位于 `live-validation-2026-08-14.md`。实测确认展示编号不能直接传给单条工作项接口；插件必须先使用项目范围内的搜索接口解析内部 ID，并对 `identifier` 做精确匹配。

## 不允许推断的契约

- 企业 Token 没有独立刷新/撤销端点；到期重新签发，失效通过删除应用或重置 Secret，具体延迟必须实测。
- 公开文档中只确认了 `GET /v1/relations/{relation_id}`；创建测试计划到工作项关联的写端点和 body 仍待确认。
- 企业实际执行结果字典、步骤状态、执行历史、附件 `principal_type`、文件限制和精确权限均待实测。
- 创建接口页面给出了示例字段，但不能据此把所有示例字段认定为必填字段。
- 企业 Token 不区分用户身份；PingCode 活动记录的具体 actor 展示和应用数据范围必须实测。

## 本地执行

```bash
python3 spikes/pingcode_phase0.py check-contract
python3 spikes/pingcode_phase0.py mock
```

Mock 报告写入 `docs/phase-0/generated/mock-validation.json`，不包含凭据。

只读实测可以使用临时 access token：

```bash
cp spikes/pingcode.live.example.json spikes/pingcode.live.json
PINGCODE_ACCESS_TOKEN='<set-only-in-local-shell>' \
  python3 spikes/pingcode_phase0.py live-read \
  --config spikes/pingcode.live.json \
  --output /tmp/qa-auto-pingcode-live-read.json
```

不要把 Token 粘贴到聊天、配置文件或 shell history。推荐在临时交互 shell 中通过不回显输入导出，完成后立即 `unset PINGCODE_ACCESS_TOKEN`。`spikes/pingcode.live.json` 已被 `.gitignore` 排除，并且只能保存非敏感资源 ID。

也可以直接验证 Client Credentials；`client_secret` 由脚本隐藏提示，不进入参数或报告：

```bash
python3 spikes/pingcode_phase0.py live-auth --client-id '<non-secret-client-id>'
python3 spikes/pingcode_phase0.py live-read \
  --client-id '<non-secret-client-id>' \
  --config spikes/pingcode.live.json \
  --output /tmp/qa-auto-pingcode-live-read.json
```

默认 `check_testhub=false`，因此只验证项目和已配置的 `work_item_id`；待应用增加 TestHub 只读权限后再改为 `true`。正式插件的 `get_work_item_context` 支持直接输入 `SCO-735` 一类展示编号，并且只在 `qa-auto.yaml` 配置的项目中解析。

写入 Spike 仅限专用测试企业，且需要环境变量和确认短语双重门禁。脚本不会尝试公开契约缺失的关联写入，也不会删除或关闭资源。

## 最小外部配置

公开契约和 mock 测试不需要任何外部配置。执行真实 Phase 0 时只需：

- PingCode Client Credentials 应用的 `client_id`（非秘密）。
- `client_secret` 只在 Spike 隐藏提示或正式 CLI 隐藏提示中输入；不发送到聊天、不写入本仓库或 `.env`。
- 正式插件把 `client_id`、`client_secret` 和企业 Token 保存到 OS Keychain；Spike 只在当前进程内使用输入值。
- 专用测试企业中的项目、测试库、套件、用例类型、计划类型、测试执行人/负责人、Bug 类型/状态等非敏感 ID；这些用户字段不代表 API 调用身份。
- 从目标测试库结果字典读取并人工确认的 run/step 状态值；live Spike 不内置企业状态猜测。

## Phase 0 门禁判断

已满足进入 Phase 1 的本地准备条件：公开契约已记录、未知项未伪造、dry-run/mock 与 live 脚本可执行、安全门禁存在。Client Credentials 连接、项目发现、展示编号解析和单条 Bug 读取已通过目标企业只读实测。完整 Phase 0 退出条件仍未满足，因为企业 Token 失效延迟、审计 actor、TestHub 字典、关联写入、状态映射、权限和附件限制缺少测试企业实测证据。Phase 1 可以继续推进；任何 PingCode 写入语义在实测前保持适配器级可配置状态。
