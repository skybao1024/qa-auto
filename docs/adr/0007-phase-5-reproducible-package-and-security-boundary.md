# ADR 0007：Phase 5 可复现插件包与安全边界

- 状态：Accepted
- 日期：2026-08-15
- 基线：`docs/development-plan.md` Approved / v1.1

## 背景

Phase 4 已实现本地失败草稿和精确回归，但当前目录不是 Git repository，也没有已配置 marketplace 条目指向本源码。PUL / PulseBox 仍是唯一 PingCode allowlist，TestHub 可见测试库为 0，`test_library_id` 未配置，任何 PingCode 写契约都没有新增实测依据。Phase 5 因此必须把“本地可分发和可恢复”与“已安装、已发布、live 可写”明确分开。

## 决策

1. 正式插件安装单元是一个显式 staging 目录，只包含 manifest、bundled MCP 配置、Skills、Python runtime、锁文件、README 和 Phase 5 运维文档；不复制项目 `qa-auto.yaml`、`.qa-auto/`、测试、缓存、覆盖率、`.env` 或凭据材料。
2. staging 生成前执行 manifest/MCP/Python 版本与入口检查、路径/符号链接检查和高置信秘密扫描。每个文件保存 SHA-256 与大小，并对有序文件清单生成整包 digest。
3. staging 使用同一文件系统内的临时目录和原子 rename；不覆盖既有目标。ZIP 只作确定性运输与恢复载体，使用固定时间戳和权限，不作为 marketplace 的直接安装参数。
4. ZIP 恢复拒绝绝对路径、`..`、符号链接、多根目录和额外文件；恢复后必须重跑 checksum 与插件预检。损坏或不完整包不能执行。
5. runner 环境秘密检查从精确键扩展到子串策略，阻止带业务前缀的 Token/API key/session/private-key 变量。脱敏覆盖 Bearer/Basic、认证/Cookie/API-key header、query 和 assignment 形式。
6. Prompt injection 不作为“文本分类后放行”的问题处理。所有远端标题、描述、评论、步骤和建议理由始终是数据；只有本地稳定 ID、配置 allowlist、预览 digest 和显式确认能影响工具、命令或权限。
7. live PingCode 写工具继续不注册；现有 disabled adapter 和 0-write contract 不因打包阶段改变。Phase 5 不新增 live 查询。
8. marketplace 只允许通过 `plugin-creator` helper/CLI 管理。只有读回 marketplace 并确认其解析路径指向正在修改的源码时，才允许按 cachebuster 流程重装；否则记录阻塞。
9. 卸载必须区分插件文件、项目运行数据和 Keychain 连接。删除连接只能通过显式 `qa-auto disconnect`；插件卸载不能隐式删除报告或改变 PingCode 资源。

## 后果

- 可以在没有 marketplace、Git 或 PingCode 写权限的情况下证明本地包内容、完整性和恢复行为。
- 运输 ZIP 可用于受控交付，但团队安装仍需要管理员提供实际 marketplace 和干净测试机验收。
- 当前只能声称 Phase 5 本地工程完成度提升；不能声称已安装、已重装、已发布、已通过 10 分钟新用户验收或完成任何 live PingCode 写入。
