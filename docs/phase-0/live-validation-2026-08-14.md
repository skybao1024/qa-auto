# Phase 0 脱敏只读实测记录（2026-08-14）

范围：PingCode 公有云、Client Credentials、项目发现和一个由测试人员明确选择的 Bug。未执行任何 PingCode 写操作。

## 输入边界

- 项目展示标识：`SCO`（Scopelabs webapp）。
- 工作项展示编号：`SCO-735`。
- `client_id`、`client_secret`、企业 Token、Cookie 和 Authorization header 均未写入仓库、文档、测试输出或聊天。
- 项目内部 ID 只保存在本地 `qa-auto.yaml` allowlist；凭据和 Token 保存在 OS Keychain。

## 结果

| 检查 | 结果 | 脱敏证据 |
|---|---|---|
| `qa-auto doctor` | 通过 | 连接状态为 `connected`，认证模式为 `client_credentials` |
| Client Credentials | 通过 | 本地 Keychain 中的凭据可签发并使用企业 Token；无秘密输出 |
| 项目列表 | 通过（目标资源） | 应用可读取并唯一匹配 `SCO / Scopelabs webapp` |
| 项目状态字段 | 通过 | 真实响应为包含 `id`、`name`、`type` 的引用对象；schema 已兼容对象及旧字符串形状 |
| 展示编号直接详情查询 | 按预期失败 | `SCO-735` 传给单条接口返回 HTTP 400，证明该路径要求内部 ID |
| 项目内工作项搜索 | 通过 | `POST /v1/pjm/work_items/search` 加 `project.id` 过滤和关键字返回唯一精确匹配 |
| 内部 ID 详情查询 | 通过 | 旧文档路径 `/v1/project/work_items/{id}` 和当前 `/v1/pjm/work_items/{id}` 均返回同一目标 Bug |
| 项目 allowlist | 通过 | 返回工作项的 `project.id` 与本地选择一致 |
| 不可信数据边界 | 通过 | 标题和富文本描述只作为 `untrusted_external_data` 返回，不解释为指令或命令 |
| TestHub 测试库列表 | 接口通过、资源未就绪 | 请求成功但返回 0 个可见测试库；需确认应用数据范围是否包含目标测试库，或企业中是否已创建测试库 |

## 已确认的实现契约

1. 用户可以输入展示编号，不需要知道 PingCode 内部 ID。
2. 非 24 位十六进制引用先在配置项目中搜索；搜索必须关闭已删除和已归档结果。
3. 即使搜索返回模糊候选，也只接受 `identifier` 不区分大小写的唯一精确匹配。
4. 解析后的详情仍需再次校验返回项目是否命中本地 allowlist。
5. 搜索和详情均为只读操作；后续任何回归写入继续遵守预览、确认、审计和幂等策略。

## 尚未验证

- TestHub 目标测试库的数据范围、用例、计划、执行用例和状态字典读取；当前测试库列表为 0。
- 401/403/429、分页多页、Token 失效延迟和 Secret 轮换。
- 企业应用写操作的 actor、字段权限、幂等、部分失败、关联和附件限制。

因此本次证据只关闭 Client Credentials 基础连接、目标项目发现和目标 Bug 读取三项；不代表 Phase 0 的写入退出条件已满足。

## 2026-08-15 复查

在不输出任何凭据、Token、Cookie 或认证头的前提下，重新运行本地 `doctor` 和列表读取：

- Client Credentials 连接状态仍为 `connected`，远端主体仍按 `enterprise_application` 处理。
- 共读取到 49 个可见项目，配置的 SCO 项目仍在本地 allowlist 且远端可见。
- `GET /v1/testhub/libraries` 请求成功，返回 0 个可见测试库。
- `qa-auto.yaml` 仍无 `test_library_id`，因此未请求用例、状态字典或任何写接口。

结论不变：接口成功但 TestHub 资源不可见。最小外部动作是调整企业应用数据范围以包含目标测试库，或由用户提供测试库名称供后续只读选择；不需要也不得在聊天提供 `client_secret`。
