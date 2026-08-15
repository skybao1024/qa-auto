# ADR-0002：最小 OAuth Broker 与本机连接边界

- 状态：Superseded by ADR-0003
- 日期：2026-08-14
- 基线：`docs/development-plan.md` v1.0

> 该方案随 2026-08-14 用户确认的内部 Client Credentials 模式停止采用。保留本文仅用于记录历史决策，不再构成实现要求。

## 决策

Broker 只创建 5 分钟以内的一次性登录会话、校验精确 redirect URI 与随机 `state`、使用 Secret Provider 读取 PingCode `client_secret`、交换授权码，并经 claim secret 向发起登录的本机客户端交付一次 Token。Token 被领取后立即从会话存储删除。

插件端将 access/refresh token 写入 OS Keychain；SQLite 只记录 `keychain://` 引用、用户/企业 ID、scope、过期时间和状态。业务 API 由本地 MCP 直接调用 PingCode，Broker 不作为日常 API 代理。

Phase 1 的进程内会话存储只用于单实例试点；生产 Broker 必须替换为带 TTL 和原子领取的 Redis/KV。公开文档未证实 PKCE 前，不能把 PKCE 当成唯一保护；实测支持后增加 S256。

## 安全性质

- Broker 回调 HTML、健康检查、日志和异常不返回 Token。
- Broker 默认关闭 Uvicorn access log，避免回调 URL 中的一次性授权码进入日志；生产反向代理也必须关闭或脱敏 query logging。
- `client_secret` 只由 Broker 的 Secret Provider 获取，插件 CLI/MCP 没有对应配置项。
- claim secret 只在会话创建响应中交付，服务端仅保存其 SHA-256 摘要。
- 错误 state、重复 callback、重复 claim、过期 session 和非 allowlist redirect URI 均被拒绝。
- Token 撤销接口仍处于 Phase 0 live 阻塞；本机 disconnect 只删除 Keychain Token，不虚构远端撤销成功。
- refresh token 的公开契约不需要 `client_secret`，因此刷新由本地连接层直连 PingCode；刷新失败立即转为 `reauth_required`，不会继续发送过期 access token。
