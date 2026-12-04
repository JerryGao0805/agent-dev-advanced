# ledger-agent

一个个人记账 agent（学习项目）：用自然语言记账、查账、统计，数据存在本地 SQLite。同时提供一个 **MCP server**，任何支持 MCP 的 agent（比如 Claude Code）都可以直接使用这本账。

## 在你的 agent 里使用账本（MCP server）

server 通过 stdio 运行，在你自己的电脑上读写你自己的账本，**不调用任何模型，也不联网**。

```bash
# 直接运行（需要 uv）
uvx --from git+https://github.com/JerryGao0805/agent-dev-advanced ledger-mcp

# 注册到 Claude Code（所有项目可用）
claude mcp add --scope user ledger -- uvx --from git+https://github.com/JerryGao0805/agent-dev-advanced ledger-mcp

# 在源码目录里开发时
claude mcp add --scope user ledger -- uv run --directory /path/to/repo ledger-mcp
```

提供的工具：`add_expense`（记一笔）、`query_expenses`（查询）、`summarize_expenses`（按分类 / 日期统计）、`delete_expense`（删除）、`update_expense`（修改）。

**删除和修改需要客户端支持 elicitation**：执行前，server 会通过客户端向你展示「将删除 #3：2026-12-03 交通 12.00 元「地铁」」这样的预览，你同意后才执行。客户端没有声明 elicitation 能力时，这两个工具会拒绝执行并返回说明，其他工具照常可用。这条规则由 server 的代码强制执行，不依赖模型或客户端是否「记得先问」。MCP 协议 2025-11-25（elicitation 请求）和 2026-07-28（多轮请求 MRTR）都支持。

数据位置：默认 `~/.ledger-agent/ledger.db`，用环境变量 `LEDGER_DB_PATH` 可以换成别的文件（注册时加 `-e LEDGER_DB_PATH=...`）。

## 终端里的记账 agent

```bash
uv run ledger            # 阶段 1：手写 agent 循环（需要 Anthropic API 凭证，会花钱）
uv run ledger --runner   # 阶段 2：Tool Runner + 服务端线程
uv run ledger --managed  # 阶段 3：Managed Agents
uv run pytest            # 测试（不调 API，不花钱）
```

和 MCP server 默认用同一本账：在 Claude Code 里记的账，在 REPL 里也查得到。
