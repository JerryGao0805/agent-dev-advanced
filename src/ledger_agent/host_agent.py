"""阶段 4：通用助手 host。循环自己手写（结构同阶段 1），工具全部来自 MCP server（tool_hub.py）。

和阶段 1 的区别：
- host 不知道「记账」：system prompt 只有通用角色和日期，具体规则来自各 server 的 instructions。
  这个模块不 import tools.py / db.py（有测试检查）；删除、修改的确认来自 ledger server 的 elicitation。
- 工具名是 server__tool，由 ToolHub 路由回对应的 server。
- 不开 eager_input_streaming：工具来自任意 server，不一定自己校验参数；不开时 API 至少保证参数是合法 JSON，
  循环里也就不需要「JSON 解析失败就重试」的分支。eager 是 Anthropic 专有的，第 3 步的 adapter 也用不上。

第 3 步会把这里直接调用 Anthropic 的部分（_request_params、_stream_response、读 block.type）移到 adapter 后面，
循环本身保留。
"""

from collections.abc import Callable
from datetime import date

import anthropic

from .agent import (
    CACHE_TTL,
    EFFORT,
    FALLBACK_BETA,
    MAX_TOKENS,
    MAX_TOOL_ROUNDS,
    MODEL,
    SERVER_FALLBACK_MODELS,
    _history_content,
    _stream_response,
    date_context,
)
from .display import show_tool_result, warn
from .tool_hub import LOG_DIR, ServerSpec, ToolHub, load_server_specs
from .usage import UsageTracker

HOST_ROLE = (
    "你是用户的个人助手，通过工具帮用户完成任务。"
    "工具来自若干服务，工具名的前缀就是服务名；各服务的使用说明附在下面，用到某个服务的工具时要遵守它的说明。"
)


def build_host_system_prompt(instructions: dict[str, str], today: date | None = None) -> str:
    """通用角色 + 日期 + 各 server 的说明。在会话开始时生成一次，整个会话不变（缓存前缀）。"""
    parts = [HOST_ROLE, date_context(today)]
    parts += [f"## {name} 服务的说明\n{text}" for name, text in instructions.items()]
    return "\n\n".join(parts)


def _request_params(system: str, tools: list[dict], messages: list) -> dict:
    """和阶段 1 的 _request_params 相同（自动缓存、adaptive thinking、effort、回退），只是工具来自 hub。"""
    params = dict(
        model=MODEL,
        max_tokens=MAX_TOKENS,
        system=system,
        messages=messages,
        thinking={"type": "adaptive", "display": "summarized"},
        output_config={"effort": EFFORT},
        cache_control={"type": "ephemeral", "ttl": CACHE_TTL},
    )
    if tools:  # 所有 server 都没连上时不带 tools
        params["tools"] = tools
    if MODEL in SERVER_FALLBACK_MODELS:
        params.update(betas=[FALLBACK_BETA], fallbacks="default")
    return params


def run_turn(
    client: anthropic.Anthropic,
    messages: list,
    user_input: str,
    system: str,
    *,
    hub: ToolHub,
    usage: UsageTracker,
) -> None:
    """处理一次用户输入，结构和阶段 1 的 run_turn 一样。

    不变量也一样：没有以 end_turn 结束就撤销整轮（del messages[turn_start:]），messages 始终是合法的历史；
    同一轮的所有工具结果放进同一条 user 消息；max_tokens / refusal 时绝不执行工具。
    """
    turn_start = len(messages)
    messages.append({"role": "user", "content": user_input})

    try:
        for _ in range(MAX_TOOL_ROUNDS):
            response = _stream_response(client, _request_params(system, hub.tools, messages), usage)
            content = _history_content(response.content)
            messages.append({"role": "assistant", "content": content})

            if response.stop_reason == "tool_use":
                tool_results = []
                for block in content:
                    if block.type != "tool_use":
                        continue
                    # 确认（如果需要）由 server 通过 elicitation 发起，hub 在主线程里问用户
                    result, is_error = hub.call(block.name, block.input)
                    show_tool_result(result if isinstance(result, str) else f"[{len(result)} 个内容块]", is_error)
                    tool_results.append({
                        "type": "tool_result",
                        "tool_use_id": block.id,
                        "content": result,
                        "is_error": is_error,
                    })
                if not tool_results:
                    warn("stop_reason 是 tool_use，但回复里没有可执行的工具调用，本轮已撤销。")
                    del messages[turn_start:]
                    return
                messages.append({"role": "user", "content": tool_results})
                continue

            if response.stop_reason == "end_turn":
                return

            if response.stop_reason == "max_tokens":
                warn("模型输出达到 max_tokens 上限被截断，本轮已撤销。")
            elif response.stop_reason == "refusal":
                warn("模型拒绝了这个请求，本轮已撤销。")
            else:
                warn(f"未处理的 stop_reason：{response.stop_reason}，本轮已撤销。")
            del messages[turn_start:]
            return

        warn(f"一轮内请求超过 {MAX_TOOL_ROUNDS} 次仍未结束，本轮已撤销。")
        del messages[turn_start:]

    except BaseException:
        del messages[turn_start:]
        raise


class HostSession:
    """阶段 4 的会话：接口和其他 Session 一样，另外多一个 close()（关闭各 server 的连接和子进程）。"""

    label = "通用助手 host（阶段 4）"

    def __init__(
        self,
        client: anthropic.Anthropic,
        *,
        confirm: Callable[[str], bool],
        usage: UsageTracker,
        specs: dict[str, ServerSpec] | None = None,
        log_dir=LOG_DIR,
    ) -> None:
        problems: dict[str, str] = {}
        if specs is None:
            specs, problems = load_server_specs()
        self._client = client
        self._usage = usage
        self._hub = ToolHub(specs, confirm=confirm, warn=warn, log_dir=log_dir)
        try:
            self._hub.start()
        except BaseException:
            self._hub.close()
            raise
        self.system = build_host_system_prompt(self._hub.instructions)
        self.messages: list = []

        connected = [name for name in specs if name not in self._hub.failed]
        notes = [f"已连接的工具服务：{', '.join(connected) or '无'}（共 {len(self._hub.tools)} 个工具；日志在 {log_dir}）"]
        notes += [f"⚠ 工具服务 {name} 未启用：{why}" for name, why in {**problems, **self._hub.failed}.items()]
        self.startup_notes = tuple(notes)

    def run_turn(self, user_input: str) -> None:
        run_turn(self._client, self.messages, user_input, self.system, hub=self._hub, usage=self._usage)

    def reset(self) -> None:
        self.messages.clear()

    def close(self) -> None:
        self._hub.close()
