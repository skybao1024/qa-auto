# ADR-0015：v2 仅使用 Codex App Browser 执行 Web/API 自动化

- 状态：Accepted
- 日期：2026-08-21

## 背景

QA Auto 的核心执行能力来自 Codex App 内置浏览器及其 Playwright API。此前实现又引入本地
Playwright Python 依赖、浏览器二进制下载、独立执行器和本地托管浏览器分支，不仅增加安装
失败点，也会让后续设计误以为 QA Auto 应拥有第二套浏览器生命周期。API v1 又被路由到本地
HTTP 客户端，进一步分裂了观察、接管、证据和多会话模型。

## 决策

1. `codex_in_app_browser` 是 QA Auto v2 唯一执行面；配置不得声明浏览器引擎或后台模式。
2. QA Auto 包不依赖 Playwright Python 包，不安装、下载、探测或启动任何浏览器二进制。
3. Web v1 和 API v1 都由 `browser:control-in-app-browser` 的文档化 `tab.playwright` API 执行。
4. 本地 MCP 只负责冻结计划、Origin/风险校验、用例分片、严格观察结果验收、证据持久化和报告。
5. 并行分片由不同的 Codex App Browser 标签页/会话执行；受控状态分片仍按 wave 串行。
6. 批量提交必须包含每个精确 shard 的 `observed_outcome`。工具不得在缺少观察结果时自行执行或
   回退到系统浏览器、Shell、独立 HTTP 客户端或生成的 Playwright 源码。
7. 用户直接停止或接管 Browser 会话即可终止执行；QA Auto 不保留独立浏览器进程取消工具。
8. v1 用户自带 Playwright 命令 profile 仅作为显式 legacy runner 兼容输入保留，不构成 v2 依赖。

## 备选方案

1. 保留本地独立浏览器作为无人值守选项：拒绝。它会重新引入下载、版本和双执行面问题。
2. Web 使用 Browser、API 使用 HTTPX：拒绝。它会形成两套会话、证据和接管语义。
3. 在 MCP 中接受任意 Playwright/JavaScript：拒绝。它破坏冻结 DSL 与最小权限边界。

## 后果

- 插件安装不再受浏览器 CDN、二进制大小或本地浏览器版本影响。
- Web/API 的可见进度、用户接管、Origin 约束和多会话调度共享一个执行模型。
- MCP 的 execute 工具变成严格的观察结果提交边界，不能声称自己启动了浏览器。
- 所有终态结果与失败证据仍统一写入 `qa-tests/runs/<run-id>/`。
- Codex App Browser 不可用时，测试必须明确阻塞；不得静默回退。
- legacy runner 仍可执行项目自带命令，但不得被 v2 自动化流程自动选择。
