# ADR 0010：声明式 Web DSL 与固定 Chromium

- 状态：Accepted
- 日期：2026-08-15
- 基线：`docs/qa-auto-v2-prd.md`

## 背景

普通测试人员需要从需求生成并执行可审核的 Web 自动化，而不维护 Playwright 源码。直接生成或接收 JavaScript、Python、Shell 或动态模块会把外部需求/页面文本连接到主机代码执行面；多浏览器矩阵又会在 MVP 尚未证明证据和恢复语义前扩大分发与兼容成本。

## 决策

用户自动化资产固定为版本化 `qa-auto.web/v1`。Schema 只接受 `navigate`、`click`、`fill`、`select`、`check`、`uncheck`、`press`、`wait_for`、`expect_visible`、`expect_hidden`、`expect_text`、`expect_value`、`expect_url` 和 `screenshot`，并要求稳定 step ID、超时及失败截图策略。

定位器优先使用 role/name、label、placeholder、test ID，CSS 是受限后备。DSL 明确禁止任意 JavaScript、`evaluate`、Python、Shell、动态 import、任意文件写入和可执行 Playwright 片段。Playwright 只在内部白名单编译器之后调用，不生成普通用户必须维护的源文件。

MVP 浏览器固定为 Chromium，默认 headless、串行执行，每次运行创建独立 Browser Context。headed 仅可作为受控诊断配置。Sprint 0 不增加 Playwright 依赖、不安装或运行浏览器。

## 备选方案

- 生成 `.spec.ts`：灵活但形成任意代码执行和维护负担，拒绝。
- 只保留临时浏览器动作流：缺少可审计、可版本控制资产，拒绝。
- Chromium/Firefox/WebKit 矩阵：增加打包和 flaky 变量，MVP 拒绝。
- 使用系统默认浏览器：版本不可控，证据不可复现，拒绝。

## 后果

自动化资产可做严格 Schema 验证、diff 和授权摘要；能力扩展必须通过新 DSL 版本和契约测试。部分高级页面交互在 v1 中不可表达，应返回能力不足，不能通过脚本逃逸。后续 runner 必须再次做动作、Origin 和 secret 引用验证，不能只信生成阶段。
