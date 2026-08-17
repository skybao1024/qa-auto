# Phase 5：插件打包、安装、升级、回滚与故障排查

该文档聚焦可复现的工程化发布链路，不是业务测试逻辑。

## 1) 目标

- 生成可恢复的插件分发包（含校验清单）
- 验证打包产物完整性与签名（校验清单）
- 在不同机器和会话中保持可重复安装
- 支持回滚，避免“升级失败即不可恢复”风险

## 2) 安装前检查清单

在 `qa-auto` 仓库根执行：

```bash
uv run --offline qa-auto package-check --plugin-root .
```

该命令会检查：

- `.codex-plugin/plugin.json`
- `.mcp.json`
- `README.md`
- `docs/phase-5/README.md`
- `pyproject.toml`
- `uv.lock`
- 必要源码集合（`skills/`、`src/qa_auto/`）

检查失败时先修复再继续，避免把坏包分发到 marketplace。

## 3) 生成分发包（staged + zip）

```bash
uv run --offline qa-auto package-plugin --plugin-root . --output-dir dist
```

命令输出包含：

- `dist/qa-auto`（staged 目录）
- `dist/qa-auto-plugin-<version>.zip`（可传输归档）

### 3.1 deterministic（确定性）要求

- 同一源码树反复打包结果应一致
- 归档内包含 `PACKAGE-CHECKSUMS.json` 与 `package_digest`
- 恶意文件（`.env`、密钥、Cookie、符号链接、路径逃逸）会被拒绝

## 4) 安装前验真（最容易忽略的环节）

```bash
uv run --offline qa-auto verify-plugin-package dist/qa-auto-plugin-<version>.zip
```

通过验真后再进入安装/升级步骤。

## 5) 安装与升级建议（避免手改配置）

1. 不要手改 `marketplace.json`
2. 把验真通过的副本放入固定目录（每次升级只替换该目录）
3. 指向同一 marketplace 源，执行“重装”
4. 用 `uv run --offline qa-auto package-check --plugin-root .` 再次核对新路径中的 manifest 与目录结构

## 6) 回滚策略

推荐保留最近两个通过验真的分发副本：

1. 生产异常时，先切回最近稳定副本并重启 Codex 会话
2. 比对失败包与上一个成功包的 `PACKAGE-CHECKSUMS.json`
3. 保留失败日志与 CLI 输出，便于复现问题

## 7) 故障排查清单

### 7.1 安装失败

检查项：
- `.codex-plugin/plugin.json` 是否可读
- `.mcp.json` 是否可读
- `qa-auto` 与 `qa-auto-mcp` 入口是否存在
- 目录权限是否可读写

### 7.2 MCP 无法启动

检查项：
- `mcpServers.qa-auto.command` 是否为 `uv`
- args 是否包含 `run --project . qa-auto-mcp`
- `QA_AUTO_PROJECT_ROOT` 是否被错误覆盖

### 7.3 分发后行为异常

检查项：
- 验证 `dist/` 与 marketplace 目录同版本号
- 是否误删 `PACKAGE-CHECKSUMS.json`
- 是否混用了源码目录和分发副本
- 是否遗漏 `qa-auto/local` 的 `--project-path` 切换

## 8) 参考

- [插件配置](../.codex-plugin/plugin.json)
- [MCP 配置](../.mcp.json)
- [CLI 命令手册（主 README）](../../README.md)
