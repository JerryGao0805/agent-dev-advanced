"""阶段 4 的工具侧：host 通过 MCP client 连接各个 server，把它们的工具汇总给模型，并把调用路由回去。

host 不知道任何具体工具：工具清单、使用说明（instructions）、危险操作的确认，全部来自 server。
所以这个模块和 host_agent.py 都不直接 import tools.py / db.py（有测试检查）。

线程模型：MCP SDK 是 async 的，而循环和 REPL 是同步的。用 anyio 的 blocking portal 在后台线程里跑事件循环，
各个 Client 都活在那里；主线程通过 portal 发起调用。
**和人的交互只在主线程进行**：server 请求确认（elicitation）时，回调运行在事件循环线程里，它把请求放进队列，
等主线程问完用户再继续。如果在后台线程里直接 input()，按 Ctrl+C 只会打断主线程，后台那个 input()
会一直挂着，把用户下一次输入的内容吞掉。

两种协议走同一个回调：旧协议（≤2025-11-25）是 server 主动推送 elicitation/create；
2026-07-28 是 server 返回 InputRequiredResult，由 SDK 的 Client 调用回调后自动重试（MRTR）。
"""

import json
import os
import queue
import re
import sys
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any

import anyio
import anyio.from_thread
import mcp.types as types
from anthropic.lib.tools.mcp import UnsupportedMCPValueError, mcp_content
from mcp import Client, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.server.lowlevel import Server

HOST_DIR = Path.home() / ".ledger-agent"
LOG_DIR = HOST_DIR / "logs"

# 工具名在 Anthropic API 里的限制（保守地按 64 个字符）。server 名和工具名用两个下划线拼接
_TOOL_NAME = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
_SEPARATOR = "__"

MAX_RESULT_CHARS = 20_000  # 第三方工具可能返回很长的内容，截断以免一次调用把上下文和费用撑爆

REJECTED_BY_USER = "用户拒绝了这次工具调用，未执行。请告知用户，不要重试。"


@dataclass
class ServerSpec:
    """一个要连接的 server。

    target：StdioServerParameters（正式运行，启动子进程），或者进程内的 Server（测试用）。
    ask_before_call：每次调用前由 host 先问用户。第三方 server 默认要问；
        自己的 ledger server 会通过 elicitation 自己确认危险操作，不用再多问一次。
    mode：协议协商方式，"auto" 优先 2026-07-28；测试里用 "legacy" 测旧协议。
    """

    target: StdioServerParameters | Server
    ask_before_call: bool = True
    mode: str = "auto"


@dataclass
class _Question:
    """一次 elicitation：事件循环线程放进队列，主线程填好 answer 后 set event。"""

    server: str
    params: types.ElicitRequestParams
    event: anyio.Event = field(default_factory=anyio.Event)
    answer: types.ElicitResult | None = None


# ---------- 配置 ----------

def config_path() -> Path:
    return Path(os.environ.get("LEDGER_HOST_CONFIG", HOST_DIR / "mcp.json"))


def default_specs() -> dict[str, ServerSpec]:
    """没有配置文件时：只连自己的 ledger server。

    SDK 启动子进程时只传 HOME、PATH 等几个「安全」的环境变量，LEDGER_DB_PATH 不会自动带过去，
    必须显式传，否则 server 会悄悄用默认位置的账本。
    """
    env = {"LEDGER_DB_PATH": os.environ["LEDGER_DB_PATH"]} if "LEDGER_DB_PATH" in os.environ else None
    params = StdioServerParameters(command=sys.executable, args=["-m", "ledger_agent.mcp_server"], env=env)
    return {"ledger": ServerSpec(params, ask_before_call=False)}


def load_server_specs() -> tuple[dict[str, ServerSpec], dict[str, str]]:
    """读配置，返回 (要连接的 server, 配置有问题的 server → 原因)。

    格式和 Claude Code / Claude Desktop 的 mcpServers 一样，另外多一个可选的 ask_before_call（默认 true）：
        {"mcpServers": {"ledger": {"command": "...", "args": [...], "env": {...}, "ask_before_call": false}}}
    """
    path = config_path()
    if not path.exists():
        return default_specs(), {}
    specs, problems = {}, {}
    for name, cfg in json.loads(path.read_text()).get("mcpServers", {}).items():
        if "command" not in cfg:
            problems[name] = "只支持 stdio 方式（配置里要有 command）"
            continue
        params = StdioServerParameters(command=cfg["command"], args=cfg.get("args", []), env=cfg.get("env"))
        specs[name] = ServerSpec(params, ask_before_call=cfg.get("ask_before_call", True))
    return specs, problems


# ---------- 结果转换 ----------

def _truncate(text: str) -> str:
    if len(text) <= MAX_RESULT_CHARS:
        return text
    return text[:MAX_RESULT_CHARS] + f"\n…（结果太长，已截断，原文 {len(text)} 字符）"


def _convert(result: types.CallToolResult) -> tuple[str | list, bool]:
    """MCP 的工具结果 → tool_result 的 content。全是文字就拼成一个字符串，否则转成 Anthropic 的内容块。

    mcp_content() 是 Anthropic 专有的格式转换，第 3 步要移到 Anthropic adapter 里。
    """
    if all(isinstance(c, types.TextContent) for c in result.content):
        text = "\n".join(c.text for c in result.content)
        if not text and result.structured_content is not None:
            text = json.dumps(result.structured_content, ensure_ascii=False)
        return _truncate(text) or "（工具没有返回内容）", result.is_error
    blocks = []
    for content in result.content:
        try:
            block = dict(mcp_content(content))
        except UnsupportedMCPValueError:
            block = {"type": "text", "text": f"[不支持的内容类型：{content.type}]"}
        if block["type"] == "text":
            block["text"] = _truncate(block["text"])
        blocks.append(block)
    return blocks, result.is_error


# ---------- ToolHub ----------

class ToolHub:
    """管理所有 server 连接：start() 连接并汇总工具，call() 路由调用，close() 关闭。

    start() 之后 tools、instructions 在整个会话里不变（缓存前缀要求 tools 和 system 不变），
    server 之后发来的 tools/list_changed 一律忽略。
    """

    def __init__(
        self,
        specs: dict[str, ServerSpec],
        *,
        confirm: Callable[[str], bool],
        warn: Callable[[str], None],
        log_dir: Path = LOG_DIR,
    ) -> None:
        self._specs = specs
        self._confirm = confirm
        self._warn = warn
        self._log_dir = log_dir
        self._stack = ExitStack()
        self._portal: anyio.from_thread.BlockingPortal | None = None
        self._clients: dict[str, Client] = {}
        self._routes: dict[str, tuple[str, str]] = {}  # 给模型看的工具名 → (server, server 里的工具名)
        self._questions: queue.Queue[_Question] = queue.Queue()
        self.tools: list[dict] = []
        self.instructions: dict[str, str] = {}
        self.failed: dict[str, str] = {}  # 启动失败的 server → 原因

    # ----- 生命周期 -----

    def start(self) -> None:
        self._portal = self._stack.enter_context(anyio.from_thread.start_blocking_portal())
        for name, spec in self._specs.items():
            try:
                self._connect(name, spec)
            except Exception as e:  # 一个 server 起不来，不影响其他 server
                self.failed[name] = f"{type(e).__name__}: {e}"

    def _connect(self, name: str, spec: ServerSpec) -> None:
        target: Any = spec.target
        if isinstance(target, StdioServerParameters):
            # server 的 stderr 写进日志文件，否则会直接打在 REPL 终端里
            self._log_dir.mkdir(parents=True, exist_ok=True)
            errlog = self._stack.enter_context(open(self._log_dir / f"{name}.log", "a", encoding="utf-8"))
            target = stdio_client(target, errlog=errlog)
        client = Client(target, mode=spec.mode, elicitation_callback=partial(self._on_elicit, name))
        client = self._stack.enter_context(self._portal.wrap_async_context_manager(client))
        listed = self._portal.call(client.list_tools).tools
        self._clients[name] = client
        if client.instructions:
            self.instructions[name] = client.instructions
        for tool in listed:
            full_name = f"{name}{_SEPARATOR}{tool.name}"
            if not _TOOL_NAME.match(full_name) or full_name in self._routes:
                self._warn(f"跳过 {name} 的工具 {tool.name!r}：名字不合法或和已有工具重名")
                continue
            self._routes[full_name] = (name, tool.name)
            self.tools.append({"name": full_name, "description": tool.description or "", "input_schema": tool.input_schema})

    def close(self) -> None:
        """退出所有 Client（SDK 会关 stdin、再 SIGTERM / SIGKILL 结束子进程），关掉 portal。可以重复调用。"""
        self._stack.close()

    # ----- 调用 -----

    def call(self, name: str, args: dict) -> tuple[str | list, bool]:
        """调用一个工具，返回 (tool_result 的 content, 是否出错)。在主线程调用；除了 Ctrl+C 永不抛异常。"""
        route = self._routes.get(name)
        if route is None:
            return f"错误：不存在名为 {name!r} 的工具", True
        server, tool = route
        if self._specs[server].ask_before_call:
            args_text = json.dumps(args, ensure_ascii=False)
            if not self._confirm(f"调用 {server} 的工具 {tool}，参数：{args_text}"):
                return REJECTED_BY_USER, True

        future = self._portal.start_task_soon(self._clients[server].call_tool, tool, args)
        try:
            result = self._wait(future)
        except KeyboardInterrupt:
            future.cancel()  # 取消事件循环里的调用；已经在 server 上执行了的，不会回滚（和阶段 1 一样）
            raise
        except Exception as e:  # MCPError、连接断开、server 进程退出……都交给模型，不让 agent 崩溃
            return f"工具服务 {server} 出错：{type(e).__name__}: {e}", True
        return _convert(result)

    def _wait(self, future):
        """等调用完成，期间在主线程处理 elicitation。带超时轮询队列，保证 Ctrl+C 随时能打断。"""
        while True:
            try:
                question = self._questions.get(timeout=0.05)
            except queue.Empty:
                if future.done():
                    return future.result()
                continue
            self._answer(question)

    def _answer(self, question: _Question) -> None:
        try:
            question.answer = self._render(question)
        except BaseException:
            # 在确认提示时按了 Ctrl+C：给挂起的确认回 cancel。call() 随后还会取消整个调用任务，
            # 而 SDK 取消调用时也会取消这个回调，所以两道保护任一都够；这里显式回答，不依赖 SDK 的取消传播。
            # 两道都没有时，回调会永远等下去（变异测试验证过：hub 卡住）。
            question.answer = types.ElicitResult(action="cancel")
            raise
        finally:
            self._portal.call(question.event.set)

    def _render(self, question: _Question) -> types.ElicitResult:
        """在主线程里问用户。只支持「没有字段的表单」，也就是一次是 / 否确认。"""
        params = question.params
        if isinstance(params, types.ElicitRequestFormParams) and not params.requested_schema.get("properties"):
            accepted = self._confirm(f"[{question.server}] {params.message}")
            return types.ElicitResult(action="accept" if accepted else "decline")
        self._warn(f"{question.server} 请求填写表单或打开链接，阶段 4 暂不支持，已拒绝：{params.message}")
        return types.ElicitResult(action="decline")

    async def _on_elicit(self, server: str, context, params: types.ElicitRequestParams) -> types.ElicitResult:
        """elicitation 回调（运行在事件循环线程）：交给主线程去问，等它回答。"""
        question = _Question(server, params)
        self._questions.put(question)
        await question.event.wait()
        return question.answer
