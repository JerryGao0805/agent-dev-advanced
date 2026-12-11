# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## 项目定位

这是一个**学习 agent 开发**的项目：一个个人记账 agent，用自然语言记账、查账、统计，数据存在本地 SQLite。按阶段推进：

1. **阶段 1**：直接调用 Messages API，**手写 agent 循环**（`agent.py`）。学习目标是弄懂循环的每一步，所以不要把它替换成 SDK 的 Tool Runner。
   - 最小版：核心循环 + 增 / 查 / 统计三个工具。✅
   - 扎实版：流式输出（自己处理底层事件）、删除 / 修改前由代码请用户确认、token 用量与费用统计。✅
   - Prompt caching：自动缓存（请求顶层 `cache_control`），`/usage` 显示缓存读 / 写、命中率和节省比例。✅
2. **阶段 2**：用 Tool Runner + 服务端线程把同样的功能重写一遍（`runner_agent.py`、`runner_tools.py`），和阶段 1 并存，用 `--runner` 切换。✅
3. **阶段 3**：用 Managed Agents 再实现一遍（`managed_agent.py`），循环跑在服务端，工具仍在本地执行，用 `--managed` 切换。代码和离线测试已完成；真实 API 下还有几件事待确认，见「阶段 3 额外的不变量」末尾。
4. **阶段 4**：通用助手 host（`host_agent.py` + `tool_hub.py`），用 `--host` 切换。循环按阶段 1 的结构手写，但**工具全部通过 MCP 获得**，host 本身不知道「记账」：记账规则来自 ledger server 的 instructions，删改的确认来自它的 elicitation。代码和离线测试已完成，真实 API 下的手动验证待做。

四个版本要同时保留，不要用一个覆盖另一个。对比见文末的「阶段对照」。

另有一个 **MCP server**（`mcp_server.py`，命令 `ledger-mcp`）：把同样的工具通过 MCP（stdio）提供给 Claude Code 等任何 agent，自己不调模型。2026-12-04 在 Claude Code 里手动验证通过。

**后续路线**（为了避免被一家模型厂商锁定）：① MCP server ✅ → ② 阶段 4 host 通过 MCP 使用工具 ✅ → ③ 阶段 4 的模型调用放到 model adapter 后面，先只实现 Anthropic → ④ 接第二家。「避免锁定」指每段对话只用一家模型、下次可以换，不支持对话中途换；所以历史保留厂商原始格式，由 adapter 负责。锁定与否取决于**循环和历史在谁手里**：阶段 2、3 把循环交给了 Anthropic，阶段 4 必须自己写。MCP SDK（`mcp` 包，Linux Foundation 旗下项目）和模型厂商无关，可以放心用。

## 常用命令

```bash
uv run ledger                                   # 启动终端 REPL，阶段 1 手写循环（需要 API 凭证，会花钱）
uv run ledger --runner                          # 同一个 REPL，阶段 2：Tool Runner + 服务端线程
uv run ledger --managed                         # 同一个 REPL，阶段 3：Managed Agents（首次运行会在服务端创建 environment、agent、session）
uv run ledger --host                            # 同一个 REPL，阶段 4：通用助手 host，工具来自 MCP server（配置 ~/.ledger-agent/mcp.json，没有就只连 ledger）
uv run ledger-mcp                               # 以 stdio 启动账本的 MCP server（等客户端连接；不调模型，不花钱）
uv run pytest                                   # 全部测试（不调 API，不花钱）
uv run pytest tests/test_tools.py::test_query_filters   # 单个测试
LEDGER_DB_PATH=/tmp/x.db uv run ledger          # 换一个数据库文件运行
sqlite3 ~/.ledger-agent/ledger.db "select * from expenses" # 直接查看账本
claude mcp add --scope user ledger -- uv run --directory <仓库路径> ledger-mcp   # 在 Claude Code 里注册 MCP server
```

**账本默认在 `~/.ledger-agent/ledger.db`**，和代码装在哪里无关：REPL 和 MCP server（包括装成包的）默认用同一本账；`LEDGER_DB_PATH` 优先。以前默认在仓库的 `data/` 下（由 `__file__` 推出，装成包后会指到 site-packages 附近），2026-12-03 复制到了新位置，`data/` 里的旧文件只是备份。

REPL 内命令：`/usage`（token 用量和费用明细）、`/messages`（原始对话历史）、`/reset`（清空对话历史，不影响账本和统计；阶段 3 会**永久删除**服务端的旧 session）、`/quit`。

阶段 3 把 environment、agent、session 的 ID 存在账本旁边的 `managed.json`（默认 `~/.ledger-agent/managed.json`）。删掉这个文件，下次启动就会在服务端重新创建一套。服务端的对象可以在 Console 查看和删除：https://platform.claude.com/sessions。

凭证由 SDK 自动解析：`ANTHROPIC_API_KEY`、`ANTHROPIC_AUTH_TOKEN`，或 `ant auth login` 保存的 profile。**注意：`env -u ANTHROPIC_API_KEY uv run ledger` 并不能模拟「没有凭证」，SDK 仍会读到 profile 并发出真实请求，会花钱。** 真正没有凭证时，SDK 在发请求时抛出 `TypeError`（不是 `AuthenticationError`），`main.py` 会单独捕获它。

## 架构

`main.py` 根据命令行开关选择 `LoopSession`（阶段 1，默认）、`RunnerSession`（阶段 2，`--runner`）、`ManagedSession`（阶段 3，`--managed`）或 `HostSession`（阶段 4，`--host`）。接口相同（阶段 4 另有 `close()`，REPL 退出时在 `finally` 里调用）：`label`、`startup_notes`（启动时额外打印的说明，只有阶段 3 非空）、`run_turn(user_input)`、`reset()`、`messages`。REPL 的命令、每轮的用量行都共用；异常处理链在 `_run_reporting_errors()` 里，启动、每一轮、`/reset`、`/messages` 都经过它（阶段 3 在这几处都会访问 API）。

**阶段 1 的数据流**：`LoopSession` → `agent.run_turn()`（手写循环）→ `_stream_response()` 调用 `client.beta.messages.stream()`，交给 `display.StreamPrinter` 边收边打印 → 模型返回 `tool_use` → `tools.run_tool_with_confirmation()`：如果是危险工具，先 `describe_action()` 生成预览，再通过 `confirm()` 问用户 → `tools.execute_tool()`（校验参数并分发）→ `db.py`（SQL）→ 结果包装成 `tool_result` → 回到循环再次请求模型。

**阶段 2 的数据流**：`RunnerSession.run_turn()` → 先 `thread.fork()` 存档 → `thread.append(用户消息)` → `thread.tool_runner(stream=True)` 每次迭代给出一个流 → `StreamPrinter` 打印 → 如果 `stop_reason == "tool_use"`，在循环体里调用 `runner.generate_tool_call_response()`。这时 runner 调用 `runner_tools` 里的工具函数，函数里先过确认门，再转给阶段 1 的 `execute_tool`；结果被缓存，runner 不会再执行一遍。之后 runner 自己把结果发回去。第一次请求是 `thread: create`，带完整的 system 和 tools；之后是 `thread: continue`，只发新增的消息。

**阶段 3 的数据流**：`ManagedSession` 构造时先同步控制面：environment 和 agent 没有就创建，agent 每次启动都 `agents.update` 一次（配置没变时服务端不生成新版本）；然后接着 `managed.json` 里的 session，或者新建一个。`run_turn()` → **先**打开 `sessions.events.stream(event_deltas=[agent.message, agent.thinking])`，**再** `events.send([user.message, system.message(日期，仅本次启动的第一轮)])` → 逐个处理事件：`event_start` / `event_delta` / `agent.message` 交给 `display.SessionPrinter` 打印；`agent.custom_tool_use` → `tools.run_tool_with_confirmation()`（确认门 + `execute_tool`，在本地执行）→ 立刻 `send(user.custom_tool_result)`；`session.usage` 记下累计用量；`session.status_idle` 的 `stop_reason` 不是 `requires_action` 时本轮结束。最后用「本轮最后一个快照 − 本轮开始时的快照」记进 `UsageTracker`。

三个版本都会把用量记进 `UsageTracker`：阶段 1、2 每次请求一条，阶段 3 每轮一条（合计）。

**MCP server 的数据流**：`build_server()` 用 mcp v2 的低层 `Server`，挂上 `RequestStateBoundary` 中间件。`tools/list` 直接由 `TOOL_SCHEMAS` 生成。`tools/call` 的处理是 `_call_tool()`：
1. `tools.confirmation_preview()` 判断要不要确认。不需要就直接 `execute_tool`；预览出错就把错误交给模型。
2. 需要确认时，客户端没声明 elicitation 就拒绝（`NO_CONFIRMATION_SUPPORT`）。
3. 声明了的，按协议分两种：
   - 旧协议（≤2025-11-25）：`await ctx.session.elicit_form(预览)`，同意后重新生成预览核对一遍。
   - 2026-07-28 协议：第一次调用返回 `InputRequiredResult`，`request_state` 是（工具、参数、预览）的摘要；客户端带着回答重试时，重新生成预览并核对摘要。
4. 同意才 `execute_tool`。所有结果都包成 `CallToolResult(is_error=...)`。

**阶段 4 的数据流**：
1. `HostSession` 构造时：`tool_hub.load_server_specs()` 读 `~/.ledger-agent/mcp.json`（`LEDGER_HOST_CONFIG` 优先；没有就用 `default_specs()`，只有 ledger，用 `python -m ledger_agent.mcp_server` 启动）。然后 `ToolHub.start()`：在后台线程起一个 anyio blocking portal，逐个连接 server（stdio 子进程的 stderr 写进 `~/.ledger-agent/logs/<name>.log`），`list_tools` 汇总成 `server__tool` 形式的工具清单，收集各 server 的 `instructions`。最后用 `build_host_system_prompt()` 生成 system：通用角色 + 日期 + 各 server 的说明。
2. `run_turn()`（结构同阶段 1）：`_request_params(system, hub.tools, messages)` → `agent._stream_response()` → `agent._history_content()` → 遇到 `tool_use` 就 `hub.call(name, input)`。
3. `hub.call()`：查路由表 → 如果这个 server 是 `ask_before_call`，先 `confirm()` 一次 → `portal.start_task_soon(client.call_tool)` → 主线程轮询一个队列，直到调用完成。期间 server 发来的 elicitation（旧协议是 server 主动推送，2026 协议由 SDK 的 MRTR 驱动，两者走同一个回调）被回调放进队列，主线程用 `confirm()` 问用户，再把答案交回去。结果用 `_convert()` 转成 tool_result 的 content。

分层：
- `db.py` 只负责存储，没有 LLM 逻辑。
- `tools.py` 放阶段 1 给模型看的 `TOOL_SCHEMAS`，以及三个版本共用的校验、执行、确认预览（`describe_action`）、`REJECTED_BY_USER`。确认门只有一份：`confirmation_preview()` 判断要不要确认、预览是什么，`run_tool_with_confirmation()`（三个版本共用）和 MCP server 都调用它，区别只在怎么问用户；阶段 3 的工具定义由 `custom_tool_definitions()` 从 `TOOL_SCHEMAS` 生成。
- `agent.py` 放阶段 1 的循环和 system prompt（`build_system_prompt()` 带日期；`build_system_prompt_without_date()` 给阶段 3 用，两者只差日期那一段），以及共用的配置常量（`MODEL`、`EFFORT`、`CACHE_TTL`、`SERVER_FALLBACK_MODELS`……）。
- `runner_agent.py` 放阶段 2 的 `RunnerSession`；`runner_tools.py` 放阶段 2 用 `@beta_tool` 定义的工具。
- `managed_agent.py` 放阶段 3 的 `ManagedSession`：控制面（environment / agent / session 的生命周期、`managed.json`）和数据面（事件处理、中断、用量）。
- `host_agent.py` 放阶段 4 的循环、system prompt（`HOST_ROLE` + 日期 + 各 server 的说明）和 `HostSession`。复用 `agent.py` 的常量、`_stream_response`、`_history_content`、`date_context`，**不 import `tools.py` / `db.py`**。
- `tool_hub.py` 放 `ToolHub`（连接、汇总、路由、elicitation 渲染、关闭）和配置读取。同样不 import `tools.py` / `db.py`。
- `mcp_server.py` 放 MCP server：工具清单、确认门的 elicitation 版本（两种协议）、stdio 入口 `main()`。只依赖 `tools.py` 和 `agent.SYSTEM_RULES`（作为 server 的 `instructions`，不带角色和日期）。
- `display.py` 放共用的终端显示：阶段 1、2 的 `StreamPrinter`，阶段 3 的 `SessionPrinter`，以及 `show_tool_result`、`warn` 等。
- `usage.py` 放价格表（含阶段 3 的运行时间价格 `RUNTIME_USD_PER_HOUR`）和用量统计。
- `main.py` 放 REPL、`LoopSession`，以及注入给三个版本的 `confirm` 回调。

### 必须保持的不变量

- **`messages` 始终是合法的对话历史。** 如果 `run_turn` 没有以 `end_turn` 结束（报错、`max_tokens`、`refusal`、超过轮数、JSON 连续解析失败、Ctrl+C），就执行 `del messages[turn_start:]` 撤销整轮。否则下一次请求会因为缺少配对的 `tool_result`，或者出现空的 assistant 消息而返回 400。撤销只回滚 messages，不回滚数据库。
- **把模型回复经过 `_history_content()` 后完整追加进历史**，包括 thinking（含 signature）和 tool_use 块，不能只存文字。唯一的例外是**中途回退**：最后一个 `fallback` 块之前的 thinking、redacted_thinking、tool_use 要去掉（也不执行），`fallback` 块本身留在原位。
- **同一轮里所有工具的结果放进同一条 user 消息**，每个结果用 `tool_use_id` 和对应的调用配对。
- **`execute_tool` 和 `describe_action` 永远不抛异常。** 参数错误、工具 bug 都返回 `(错误文字, True)`，作为 `is_error` 的结果交给模型，让模型自己修正参数重试。
- **确认由代码强制执行，不靠 prompt。** 有 describer 的工具（`_DESCRIBERS`：`delete_expense`、`update_expense`）在 `run_tool_with_confirmation()` 里必须先过 `confirm()`。预览出错时直接把错误交给模型，不询问用户，也不执行。预览和执行共用同一个解析函数（比如 `_parse_update`），保证用户看到的就是会被执行的。工具 description 里告诉模型"系统会自动确认"，避免模型在对话里再问一遍。
- **阶段 1 的所有工具都开了 `eager_input_streaming`，所以服务端不再校验参数。** 校验全靠 `tools.py`：字符串字段不能用 `str()` 强转，非 dict 的输入要拒绝。遇到 `max_tokens` 或 `refusal` 时绝不执行工具。SDK 解析不了 JSON 时会在迭代 stream 时抛 `ValueError`，循环有上限地重新请求；只捕获 `ValueError`，API 错误照常上抛。
- **缓存前缀在整个会话里必须保持不变。** 用的是自动缓存：`_request_params` 在请求顶层加 `cache_control`，服务端把断点放在最后一个块上并自动后移，`messages` 和 `system` 里不打任何标记。前缀按 tools → system → messages 拼接，工具定义、system prompt、thinking 配置、effort 只要在会话中途变了，后面的缓存就全部失效。所以 system prompt 只在启动时生成一次，里面不能放每次请求都会变的内容（比如精确时间）。已知限制：`/reset` 或撤销一轮之后，工具和 system 那部分不会命中缓存，因为只有最后一块写过缓存。如果在意，可以在 system 上再加一个显式断点。
- **用量统计和对话历史是两本账。** 被撤销的轮次照样计入 `UsageTracker`。流已开始但中途失败的请求只计次数（`record_unfinished`），因为拿不到准确用量。
- **`TOOL_SCHEMAS` 和 `_HANDLERS` 必须一一对应**，`test_every_schema_has_a_handler` 会检查这一点。
- **金额在数据库里存成整数分**（`amount_cents`），对外统一用元。所有统计都在 SQL 里完成，system prompt 也要求模型不要自己算。
- **SQL 只用参数化查询。** `group_by` 通过 `_GROUP_EXPR` 白名单映射成 SQL 表达式；`update_expense` 的 SET 列名只能来自 `_UPDATABLE` 白名单。绝不能把模型的输入直接拼进 SQL。

#### 阶段 2 额外的不变量

- **撤销本轮靠 `fork()` 存档。** 服务端线程只能往后追加，所以 `RunnerSession.run_turn` 开始前先 `checkpoint = thread.fork()`。最后一条回复不是 `end_turn`（包括 `max_tokens`、`refusal`、达到 `max_iterations` 时停在 `tool_use`），或者中途出现异常，就执行 `self.thread = checkpoint`。存档没有 `previous_message_id`，所以下一轮会重新 `create` 线程，把完整历史上传一次。
- **只有 `stop_reason == "tool_use"` 时，才在循环体里调用 `runner.generate_tool_call_response()`。** runner 自己调用它之前会检查 stop_reason，但我们手动调用时它不检查：被 `max_tokens` 截断的工具调用也会被执行。截断的参数常常仍然能解析成合法对象，参数校验拦不住。
- **`runner_tools` 里，预期内的失败一律抛 `ToolError`**，包括参数不合法、记录不存在、用户拒绝。runner 会把 `ToolError` 的文字原样作为 `is_error` 结果交给模型；抛其他异常时，SDK 还会用 `log.exception` 在终端打出整段堆栈。pydantic 的校验错误由 `ReadableErrorsTool` 转成具体字段和原因，否则模型只会收到 `Invalid arguments for function X`。
- **数值参数一律 `strict=True`。** pydantic 默认的宽松模式会把字符串 `"35"`，甚至 `True`（等于 1.0 元）当成金额接受，和阶段 1 的行为不一致。
- **两个版本给模型看的工具必须一样**：名称、描述、参数、必填项都一致。改阶段 1 的 `TOOL_SCHEMAS` 时，要同步改 `runner_tools.py` 的 docstring 和函数签名，`test_generated_schemas_match_stage_1` 会检查这一点。工具函数体不写业务逻辑，统一通过 `_dispatch` 转给 `execute_tool`。
- **阶段 2 不开 `eager_input_streaming`。** 开了之后，坏掉的 JSON 会在流式输出中途抛 `ValueError`。runner 里要恢复，就得重跑这一轮，而这一轮里已经执行过的工具会再执行一遍，造成重复记账。关掉之后由服务端校验 JSON；我们的工具参数都很短，用户感觉不到区别。
- **线程里固定不变的字段**：`system`、`tools`、`model`、`thinking`、`output_config`、顶层 `cache_control`、beta 集合。要改其中任何一个，只能新建线程（`_new_thread()`）。

#### 阶段 3 额外的不变量

- **不撤销。** session 的历史只能往后加，没有回退操作（只有 retrieve / list / update / archive / delete）。阶段 1、2 撤销主要是为了让历史保持合法（不留没配对的 `tool_use`），这件事现在由服务端负责，所以出错时只打印警告。
- **session 停在 `requires_action`（等工具结果）时，`user.message` 会返回 400。** 所以任何时候离开一轮，都不能留下没回复的 `agent.custom_tool_use`：
  - 正常情况下，收到调用就执行并立刻回复（不等 `requires_action` 的 idle）。
  - Ctrl+C（包括在确认提示时按）：在**同一次** `send` 里先给没回复的调用发 `is_error` 结果（`INTERRUPTED_RESULT`），再发 `user.interrupt`。
  - 启动时接着旧 session，如果最后一个 `session.status_idle` 停在 `requires_action`，同样按「未执行」回复掉再中断（`STALE_RESULT`）。
- **先打开流，再发送事件。** 流只推送打开之后的事件。中断后等待 session 停下，用的是**新开的**流（原来的流可能正是在读取时被 Ctrl+C 打断的），同样要在发送中断之前打开。等待是尽力而为：`DRAIN_TIMEOUT` 秒没有事件、出错、再按一次 Ctrl+C 都不再等；但发送中断本身失败要照常抛出。
- **日期不进 agent 配置。** agent 是带版本的服务端对象，system 里写了日期，每天都会产生一个新版本。日期在每次启动后的第一轮用 `system.message` 发送（对同一请求里的这一轮和之后所有轮次生效）；`/reset` 之后要重新发。**每个请求最多一个 `system.message`，必须是最后一个事件，并且紧跟在它附带的 `user.message` / `user.tool_result` / `user.custom_tool_result` 后面**（SDK 类型 `beta_managed_agents_system_message_event_params.py` 的说明里写着；放在 `user.message` 前面会返回 400，真实 API 实测过）。`FakeManagedAPI` 也按这条规则返回 400。`build_system_prompt_without_date()` 必须和 `build_system_prompt()` 只差日期那一段，`test_stage_3_prompt_is_the_same_rules_without_the_date` 会检查。
- **session 创建时就固定了 agent 版本**，之后只能改 tools 和 mcp_servers，不能改 system 或 model。改了工具描述或规则后，旧 session 仍然用旧版本；启动时会提示用 `/reset` 换成新配置。
- **三个版本给模型看的工具一致。** 阶段 3 的工具定义由 `custom_tool_definitions()` 从 `TOOL_SCHEMAS` 生成：加 `"type": "custom"`，去掉 `eager_input_streaming`（自定义工具没有这个字段）。工具执行和确认门复用 `run_tool_with_confirmation()`。
- **用量是累计快照。** `session.usage` 在每次进入 idle 之前发一次，内容是整个 session 的累计值；本轮用量 = 本轮最后一个快照 − 本轮开始时的快照（接着旧 session 时，起点是 `retrieve` 拿到的累计值）。累计值里没有每次请求的明细：模型请求次数靠数 `span.model_request_end`，Haiku 的长提示分档按「每次请求的平均大小」近似。（`span.model_request_end.model_usage` 其实带着每次请求的 token 数，只是没有缓存写入的 5m/1h 拆分；目前没用它，用快照差值的好处是中途漏掉事件也不丢账，差值会算进下一轮。）`list_cost` 四舍五入到美分，Haiku 一轮常常是 0，所以费用自己算：token 费 + 运行时间 × `RUNTIME_USD_PER_HOUR`（$0.08/小时，只算 `running` 状态，等确认时的 idle 不计费）。
- **逐字显示以完整消息为准。** `event_delta` 是尽力而为，服务端忙时可能只发前半段。`SessionPrinter` 按 `(event_id, index)` 记下已打印的字数，完整的 `agent.message` 到达时只补打剩下的部分。`agent.thinking` 不带思考内容，只显示「思考中…」；完整记录（包括思考）在 Console 的 session 页面。
- **服务端的数据会一直保留**，直到删除 session。对话内容（金额、备注）存在 Anthropic 的服务器上；`/reset` 会永久删除旧 session。

真实 API 下还没确认的事（用户运行 `uv run ledger --managed` 后再更新这里）：只有自定义工具时是否也会启动沙箱、每轮 `active_seconds` 大约多少；服务端额外加了多少输入 token；Ctrl+C 那套流程在真实服务端上的表现；Haiku 5.5 下逐字预览是否稳定。

#### MCP server 额外的不变量

- **光靠模型自己，永远触发不了删除或修改。** 必须有一个声明了 elicitation 的客户端代为回答"同意"。没声明的客户端调用危险工具时返回 `is_error`，并说明原因。不隐藏工具，否则模型只能说"我没有删除功能"。也不按 `clientInfo` 设白名单，因为名字是客户端自己报的，任何程序都能冒充。客户端声明了 elicitation 却自动回答"同意"（比如 Claude Code 的 Elicitation hook），那是机器主人自己的选择。
- **不信任工具注解，也不用两步工具。** `destructiveHint` 这类注解只是提示。规范明确说客户端不该根据不可信 server 的注解做决定，所以安全不能靠它。"先预览、再确认"拆成两个工具也不行，那样是模型在替自己确认。
- **同意绑定到用户看到的预览上。** 用户点"同意"之后，要用数据库的当前内容重新生成预览，和用户看到的那份比对，不一致就不执行（`CHANGED_DURING_CONFIRMATION`）。比如确认期间 REPL 改了这条记录，用户同意删除的就已经不是现在这条了。
- **`request_state` 由 SDK 加密，不能去掉 `RequestStateBoundary`。** 规范要求 server 把客户端带回来的 `request_state` 当成可能被篡改的数据。低层 `Server` 默认不保护它，要自己挂这个中间件。它用 AES-GCM 加密，绑定方法、工具名、参数和过期时间（10 分钟）；密钥是进程内随机生成的，server 重启后旧的确认请求就失效。重试时换了参数，SDK 直接返回 -32602。我们自己算的摘要主要防"确认期间记录变了"。
- **handler 不抛异常。** 低层 `Server` 会把异常变成 -32603，模型看不到原因。所以工具错误一律作为 `is_error` 结果返回；elicitation 本身失败（客户端回了错误或断开）当作没确认。
- **stdout 只用于协议。** `stdio_server()` 运行期间会把 fd 1 指到 stderr，误写的 print 不会弄坏协议。日志写 stderr，只记工具名、协议版本、客户端能不能确认，**不记金额和备注**。
- **工具清单只取 `name`、`description`、`input_schema` 三个字段。** 阶段 1 专用的 `eager_input_streaming` 不属于 MCP 的工具定义。

#### 阶段 4 额外的不变量

- **host 只能通过 MCP 使用工具。** `host_agent.py`、`tool_hub.py` 不直接 import `tools.py` / `db.py`，`test_host_code_does_not_import_tools_or_db` 用 AST 检查这一点。host 不知道哪些工具危险：ledger 的删改确认由 server 通过 elicitation 发起。（间接 import 不算：`host_agent.py` 用了 `agent.py` 的常量和流式函数，而 `agent.py` 自己 import 了 `tools.py`。第 3 步把模型调用移进 adapter 时可以顺便断开。）
- **和人的交互只在主线程。** elicitation 回调运行在 portal 的事件循环线程里，只负责把请求放进队列、等待答案；`input()` 一律在主线程调用。如果在后台线程里 `input()`，Ctrl+C 只会打断主线程，后台的 `input()` 会把用户下一次输入的内容吞掉。主线程等结果时带超时轮询队列，保证 Ctrl+C 随时能打断。
- **Ctrl+C 有两道保护，任一都够用。** 一是给挂起的确认回 `cancel`（`_answer`），二是取消调用任务（`call()` 里的 `future.cancel()`），SDK 取消调用时也会取消它引发的 elicitation 回调。两道都去掉，hub 会卡住，`test_ctrl_c_while_confirming_propagates_and_hub_keeps_working` 能抓到；只去掉其中一道，测试抓不到（真实 stdio 的旧协议下也验证过，行为没有差别）。
- **工具清单和 system 在整个会话里不变**（缓存前缀）。`start()` 时取一次，`/reset` 只清空历史；server 之后发来的 `tools/list_changed` 一律忽略。
- **工具名一律是 `server__tool`**，必须符合 `^[a-zA-Z0-9_-]{1,64}$`（保守地按 64 字符算）。不合法或重名的工具打印警告后跳过。加 server 不会改变已有工具的名字。
- **`hub.call()` 除了 Ctrl+C 永不抛异常。** 工具不存在、MCPError、连接断开、server 进程退出，都作为 `is_error` 结果返回，历史始终合法。启动失败的 server 被跳过，不影响其他 server。
- **第三方 server 默认每次调用前问一次**（`ask_before_call`，配置里默认 `true`），不信任注解。默认配置里的 ledger 是 `false`：它自己会通过 elicitation 确认删改，不用再多问一次。
- **SDK 启动 stdio 子进程时，只传 HOME、LOGNAME、PATH、SHELL、TERM、USER 这几个环境变量**，配置里的 `env` 叠加在这些之上。所以 `default_specs()` 必须显式传 `LEDGER_DB_PATH`，否则 server 会悄悄用默认位置的账本。真实 stdio 的那个测试会把 HOME 也指到临时目录，这样即使变异测试去掉了这一步，也碰不到真实账本。
- **server 的 stderr 不能进终端。** `Client(StdioServerParameters)` 固定把 stderr 输出到终端，所以要自己构造 `stdio_client(params, errlog=日志文件)` 再交给 `Client`。
- **不开 `eager_input_streaming`。** 工具来自任意 server，不一定自己校验参数；不开时 API 至少保证参数是合法 JSON。eager 是 Anthropic 专有的，第 3 步的 adapter 也用不上它。
- **第 2 步不支持的**：elicitation 中带字段的表单和 url 模式（打印警告后返回 decline）、`tools/list_changed`、HTTP 传输的 server。

### 测试方式

- `tests/test_tools.py` 直接调用 `execute_tool` / `describe_action`，相当于模拟模型发来一个 `tool_use`。
- `tests/test_agent.py` 的 `FakeClient` 提供 `beta.messages.stream`，把预设回复拆成 start / delta / stop 事件推送，并混入 SDK 派生的 `text` / `thinking` / `input_json` 事件，用来检查不会重复打印。`BrokenStream` 模拟流到一半失败。`confirm` 和 `usage` 由测试注入。
- `tests/test_usage.py` 测计价，包括回退时按 `usage.iterations` 分模型计价。
- **阶段 2 的循环在 SDK 里面，所以用"真实 SDK + 假服务器"来测。** `tests/sse.py` 的 `FakeAPI` 用 `httpx2.MockTransport` 构造一个真实的 `anthropic.Anthropic`（SDK 2.x 用的是 `httpx2`，不是 `httpx`），按顺序返回手写的 SSE 回复，并记录每次请求的请求体和请求头。runner、thread helper、流式解析都是真实代码在跑。`test_runner_tools.py` 直接调用 `tool.call(input)`；`test_runner_agent.py` 测整个会话，包括 create 和 continue 请求的形状、撤销、确认等。
- **阶段 3 同样用真实 SDK + 假服务端。** `tests/sse.py` 的 `FakeManagedAPI` 按「方法 + 路径」分发（agents、environments、sessions、events 的发送 / 列表 / 流），事件流按顺序预先写好，配合 `agent_message`、`custom_tool_use`、`idle`、`usage_snapshot`、`message_preview` 等构造函数。流的内容不依赖我们发了什么，所以 `test_managed_agent.py` 主要检查**我们发出去的请求**：`api.sent()` 是每次 `events.send` 的事件列表，`api.calls(方法, 路径后缀)` 查某类请求，`api.requests` 的顺序可以检查「先开流再发送」。
- **MCP server 用真实的 mcp client 在进程内连接来测**（`tests/test_mcp_server.py`）。`Client(build_server(), mode="legacy")` 走旧协议；默认的 `mode="auto"` 连进程内的 server 时走 2026-07-28 协议。
  - 测试里的 `User` 就是 `elicitation_callback`：按预设回答 accept / decline / cancel，记下看到的预览，还能在回答前改数据库，模拟"确认期间记录被改"。不传 callback 的 client 不会声明 elicitation。
  - 想手动走 MRTR，用 `client.session.call_tool(..., allow_input_required=True)`。注意：`call_tool` 抛出的 `MCPError` 要在 `async with Client` 里面接住，出了 `with` 会被 task group 包成 `ExceptionGroup`。
  - 进程内的 2026 协议不经过 JSON-RPC 编码。真实 stdio 的路径由 `test_tool_hub.py` 的 stdio 测试覆盖（2026 协议）；旧协议走 stdio 只手动测过。
  - 7 处保护都做过变异测试：没声明 elicitation 就拒绝、预览出错不询问、拒绝或取消不执行、MRTR 核对摘要、旧协议同意后重新核对、出错不抛异常、`request_state` 加密。
- **阶段 4 用"假的 Anthropic client + 真实的 MCP server"来测。**
  - `tests/test_tool_hub.py`：hub 连进程内的 ledger（`build_server()`）和一个假的 `other` server（有一个和 ledger 同名的工具、一个会抛异常的工具、一个名字不合法的工具，`ask_before_call=True`）。`User` 扮演 `confirm`：按预设依次回答 True、False 或抛出一个异常。另有一个真实 stdio 的测试：用 `default_specs()` 启动子进程，检查 `LEDGER_DB_PATH` 确实传了过去、日志写进了文件、终端里没有 server 的输出。
  - `tests/test_host_agent.py`：直接用 `from test_agent import FakeClient, reply, tool_use, text`，配合进程内的 ledger server 测完整的一轮，以及 AST 检查。
  - 变异测试验证过：默认配置不传 `LEDGER_DB_PATH`、忽略 `ask_before_call`、不问用户就同意 elicitation、工具名不加前缀、出错时不撤销本轮、`max_tokens` 时也执行工具、host 直接 import `db`、Ctrl+C 两道保护都去掉。
- **用变异测试检查测试本身是否有效**：把一处保护故意改坏，确认有测试失败，再改回来。阶段 3 的 13 处关键保护（中断时回复悬挂的调用、拒绝时标 `is_error`、只补打没打印的部分、用最后一个快照、先开流再发送、日期只发一次、启动时处理悬挂调用、运行时间计费……）都这样验证过。
- **测试危险路径时，要用完整合法的参数。** 比如测"被截断的工具调用不执行"，如果给的参数本身就缺字段，工具会因为校验失败而不执行，测试就算去掉了真正的保护也照样通过。
- 所有测试都用 `monkeypatch.setenv("LEDGER_DB_PATH", tmp_path/...)` 隔离数据库。

## SDK 和模型注意事项（anthropic 2.x；当前模型 Claude Haiku 5.5）

模型由 `agent.py` 的 `MODEL` 常量决定，当前是 `claude-haiku-5-5`。想换回 Opus，改成 `claude-opus-5-5` 即可；回退参数和价格表都已经按模型区分。

- 用的是 `client.beta.messages.stream`，不是非 beta 接口。原因是服务端拒绝回退 `fallbacks="default"` 需要 beta 头 `server-side-fallback-2026-07-01`，而非 beta 接口没有 `fallbacks` 参数。**只有 `SERVER_FALLBACK_MODELS` 里的模型（Opus 5.5）才会带上 `fallbacks` 和 beta 头。Haiku 5.5 没有服务端回退**，官方要求不要发这个参数：发 `"default"` 时，被拒绝的请求仍然是拒绝；发模型列表会返回 400。Haiku 的拒绝由循环里的 `refusal` 分支处理。
- **遍历 beta stream 时，SDK 会同时推送底层事件和派生事件**（`text`、`thinking`、`input_json`、`signature` 等）。显示逻辑只处理 `content_block_start` / `content_block_delta` / `content_block_stop`，否则内容会打印两遍。SDK 推送的 `content_block_stop` 带有 `content_block`，也就是拼好的完整块。最终回复用 `stream.get_final_message()` 获取。
- `fallback` 块的属性是 `from_` 和 `to`（`from` 是 Python 关键字）。
- **用量**：`usage.output_tokens` 是计费总数，已经包含思考 token，`output_tokens_details.thinking_tokens` 是其中的拆分，可能为 None。**开了缓存后，`usage.input_tokens` 只统计缓存断点之后的部分**，完整输入 = `cache_read_input_tokens + cache_creation_input_tokens + input_tokens`。缓存写入按 `usage.cache_creation.ephemeral_5m_input_tokens` / `ephemeral_1h_input_tokens` 分别计价。5 分钟写入是原价的 1.25 倍，1 小时写入是 2 倍；缓存读取在 Haiku 5.5 上是 0.1 倍，在 Opus 5.5 上是 0.05 倍。**Haiku 5.5 按提示长度分两档计价**：一个请求的提示（**包括缓存读和缓存写**）超过 100K tokens 时，这个请求的所有 token（包括输出）都按高一档计价（$0.50 / $2.50，标准档是 $0.10 / $0.50）。每个请求单独判断。`PRICES_PER_MTOK` 里用 `long_prompt` 表示这一档。Haiku 一次请求的费用常常不到 $0.001，所以显示时小于 $0.01 的金额保留 6 位小数。流式时，缓存用量在 `message_start` 里。发生回退时，顶层 usage 只统计最后那次尝试，按 `usage.iterations` 逐项计价才准确。价格在 `usage.py` 的 `PRICES_PER_MTOK`，来自官方价格页，改动前要重新核对。
- **thinking**：两个模型都只支持 adaptive thinking，用 `output_config.effort` 控制思考深度，默认都是 `medium`。**Haiku 5.5 默认不返回思考内容**（thinking 块的文字为空，只有 signature），所以必须设置 `display: "summarized"` 才能在终端看到推理摘要。`{"type": "disabled"}` 在 Haiku 5.5 上只有 effort 为 high 或更低时才接受，在 Opus 5.5 上一律返回 400。这里两个都不用。简单请求时模型可能完全不思考（`thinking_tokens` 为 0）。
- **强制调用工具**：Opus 5.5 不支持（`tool_choice` 设为 `any` 或 `tool` 返回 400）。Haiku 5.5 支持，但强制时会跳过 thinking。这里一律用 `auto`，靠工具的 description 和 system prompt 引导。
- **thinking 块和对话前缀绑定在一起**：把 thinking 块发回 API 时，它之前的 `system`、`tools` 和 `messages` 必须和生成它时完全一样，否则可能返回 400。所以对话历史只能在末尾追加，不能修改前面的内容。撤销本轮只删除末尾一整轮，符合这个要求。
- `stop_reason` 有 8 种取值（见 `anthropic/types/beta/beta_stop_reason.py`），循环里有兜底分支处理其余情况。
- **Tool Runner 和线程**（SDK 2.14 的源码在 `anthropic/lib/tools/_beta_runner.py` 和 `anthropic/lib/threads/`）：
  - `client.beta.messages.thread(**create 的参数)` 创建会话对象，创建时不发请求。
  - 会话对象的方法：`append()` 把消息排进下一轮；`tool_runner(stream=, max_iterations=)` 在线程上跑工具循环；`messages` 是完整历史；`fork()` 复制一份，没有 `previous_message_id`。
  - runner 每次迭代先把回复交给调用方，循环体执行完才去执行工具。
  - beta 头 `message-threads-2026-08-12` 由 helper 自动加上。
  - 线程空闲 5 分钟后过期，helper 会自动重发完整历史。
  - 线程不改变计费，也不会自动缓存。
- 不确定 SDK 参数时，直接查 `.venv/lib/python3.12/site-packages/anthropic/` 里的类型定义，或者用 `inspect.signature` 检查。2.x 的接口可能和 1.x 的文档不一样。
- **Managed Agents**（SDK 2.14：`client.beta.agents`、`client.beta.environments`、`client.beta.sessions`、`client.beta.sessions.events`；beta 头 `managed-agents-2026-04-01` 由 SDK 自动加上）：
  - agent 的 `model` 用对象形式设置 effort：`{"id": MODEL, "effort": EFFORT}`。agent 配置里没有 thinking 参数。
  - 自定义工具：`{"type": "custom", name, description, input_schema}`。收到 `agent.custom_tool_use`（`id`、`name`、`input`），回复 `user.custom_tool_result`（`custom_tool_use_id` 填事件的 `id`，不是 `toolu_` 开头的 id；还有 `content`、`is_error`）。可以收到调用就回复，不用等 `requires_action` 的 idle；同一个调用回复两次，第二次无效。
  - `session.status_idle.stop_reason.type`：`end_turn`、`requires_action`（带 `event_ids`）、`retries_exhausted`、`budget_reached`。被拒绝时看 `stop_details.type == "refusal"`。被 `user.interrupt` 中断的那一轮也以 `end_turn` 结束。
  - `events.stream(session_id, event_deltas=[...])` 的预览事件是 `event_start`（`event.type`、`event.id`）和 `event_delta`（`event_id`、`delta.index`、`delta.content.text`），格式和 Messages API 的流式事件不同。SDK 的 SSE 解析会跳过没有 `event:` 行的事件。
  - `events.list(session_id, order=, types=, limit=)` 是分页的，直接遍历返回值会自动翻页。
  - 流里收到 idle 之后，`sessions.retrieve()` 的 `status` 可能还要过一会儿才变；在那之前删除 session 会返回 400（`_wait_until_not_running()`）。
  - 参考：skill 里的 `shared/managed-agents-*.md` 和 `python/managed-agents/README.md`，以及文档 https://platform.claude.com/docs/en/managed-agents/overview 。

## 阶段对照

| 功能 | 阶段 1：手写循环（`agent.py`） | 阶段 2：Tool Runner + 线程（`runner_agent.py`） | 阶段 3：Managed Agents（`managed_agent.py`） | 阶段 4：通用助手 host（`host_agent.py` + `tool_hub.py`） |
|---|---|---|---|---|
| 循环在哪里跑 | 自己写 `run_turn` | SDK 里（`thread.tool_runner()`），仍在本进程 | **Anthropic 服务端**，本进程只处理事件 | 自己写 `run_turn`（结构同阶段 1） |
| 对话历史 | 自己维护 `messages`，每次请求发送全部 | 服务端线程，之后只发新增消息；空闲 5 分钟过期，helper 自动重发 | 服务端 session，**一直保存到删除**；重启 REPL 能接着聊 | 同阶段 1 |
| `tool_use_id` 配对、截断时不执行工具 | 自己写 | SDK 负责（手动调用时要自己查 stop_reason） | 服务端负责 | 自己写（同阶段 1） |
| 工具定义 | 手写 JSON Schema（`TOOL_SCHEMAS`） | 由类型注解和 docstring 生成，要补 `strict=True` 和可读的校验错误 | `TOOL_SCHEMAS` 改成 `type: custom`，存在服务端的 agent 配置里（带版本） | 各 MCP server 的 `tools/list`，名字加 `server__` 前缀；不开 eager |
| 工具在哪里执行 | 本进程 | 本进程（runner 调用工具函数） | 本进程（收到 `agent.custom_tool_use` 后执行，再发回结果） | **MCP server 子进程**（hub 按名字路由） |
| 危险操作确认（都调用 `run_tool_with_confirmation`） | 循环里 | 工具函数里（`_dispatch`） | 事件处理里（`_run_custom_tool`） | **server 通过 elicitation 发起**，hub 在主线程用 `confirm()` 问；第三方 server 另有 `ask_before_call` |
| 撤销本轮 | `del messages[turn_start:]` | `fork()` 存档，失败时换回；下一轮重传完整历史 | **做不到**，也不需要：历史合法由服务端保证 | 同阶段 1 |
| 中断（Ctrl+C） | 撤销本轮 | 撤销本轮 | 先回复悬挂的工具调用，再发 `user.interrupt`，等它停下 | 撤销本轮；挂起的确认回 cancel，并取消调用任务 |
| 流式显示 | 自己处理 `content_block_*` 事件（`StreamPrinter`） | 同阶段 1 | 另一套事件格式（`SessionPrinter`）；**看不到思考内容** | 同阶段 1 |
| 缓存 | 自己加顶层 `cache_control` | 同阶段 1 | 服务端自动做 | 同阶段 1（工具清单和 system 在启动时固定） |
| 用量和费用 | 每次请求的 `usage` | 同阶段 1 | session 的**累计快照**，自己算差值；另加运行时间费 $0.08/小时 | 同阶段 1 |
| 服务端状态的生命周期 | 无 | 线程（自动过期，不用管） | environment、agent（版本）、session 都要管：创建、更新、恢复、删除，ID 存在 `managed.json` | 各 server 子进程：启动时连接，退出时 `close()` |
| 循环部分的代码量（去掉空行、注释、文档字符串） | `agent.py` 134 行 | `runner_agent.py` 83 行 | `managed_agent.py` 291 行（控制面 80、事件处理 121、`/messages` 28） | `host_agent.py` 125 行 + `tool_hub.py` 169 行（同一统计方法下 `agent.py` 是 126 行） |

结论：
- **阶段 2** 省掉的是"循环 + 历史 + 配对"这些固定流程，代码量大约是阶段 1 的六成。确认、撤销、用量、显示这类和具体应用相关的逻辑仍要自己写，而且有几处要特别注意（阶段 2 不变量）。
- **阶段 3** 把循环、历史、配对、截断处理、缓存全交给了服务端，但在这个项目里代码反而最多。多出来的是两类新工作：一是**管理服务端的长期对象**（environment、带版本的 agent、可恢复的 session）；二是**事件协议**（十几种事件，加上 `requires_action` 时不能发新消息这条规则带来的中断和恢复处理）。它的优势（云沙箱、长时间运行、异步任务、对话持久化）在一个工具全在本地、一问一答的记账 REPL 里大多用不上。
- **阶段 4** 的循环和阶段 1 几乎一样，多出来的代码都在 `tool_hub.py`：连接和关闭 server、路由，以及把 async 的 MCP SDK 接进同步的循环（portal 线程、主线程交互、Ctrl+C）。换来的是 host 和工具彻底分开：加工具只需要加 server，host 一行都不用改。
- 四个阶段不变的部分：账本在本地 SQLite，危险操作的确认由代码强制执行（阶段 1–3 在本进程，阶段 4 在 ledger server 里）。抽象层越高，交出去的是"怎么调度"，留下的始终是"能做什么、要不要做"。
