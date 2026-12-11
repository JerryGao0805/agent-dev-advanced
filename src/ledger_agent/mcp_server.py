"""账本的 MCP server：把 tools.py 里的工具通过 MCP（stdio）提供给任何 agent，比如 Claude Code。

用 mcp v2 的低层 Server，工具定义直接用 TOOL_SCHEMAS，执行直接用 execute_tool：
低层 Server 不校验参数、handler 抛异常会变成模型看不到内容的 -32603，
正好对上 tools.py 的约定——校验全靠自己，execute_tool 永不抛异常，错误作为 is_error 结果交给模型。

确认门和 REPL 共用 confirmation_preview()，只是「问用户」换成了 elicitation：
- server 没法直接和人说话，只能请 client 去问。没声明 elicitation 的 client，删除 / 修改一律拒绝——
  光靠模型自己，永远触发不了这两个操作。不按 clientInfo 设白名单，因为名字是 client 自己报的。
- 旧协议（≤2025-11-25）：handler 里 await 一个推给 client 的 elicitation/create 请求。
- 2026-07-28 协议（MRTR）：没有 server 主动发起的请求。第一次调用返回 InputRequiredResult，
  client 问完用户，带着回答和原样带回的 request_state 重新调用同一个工具。
- 两种协议下，用户同意后都要重新生成预览，和用户看到的那份核对：确认期间记录被改了就不执行。

stdio 下 stdout 是协议通道（stdio_server() 运行期间会把 fd 1 指到 stderr），日志只写 stderr，且不记金额、备注。
"""

import hashlib
import json
import logging
import sys

import anyio
import mcp.types as types
from mcp.server.lowlevel import Server
from mcp.server.request_state import RequestStateBoundary, RequestStateSecurity
from mcp.server.stdio import stdio_server
from mcp.types.version import MODERN_PROTOCOL_VERSIONS

from .agent import SYSTEM_RULES
from .tools import REJECTED_BY_USER, TOOL_SCHEMAS, confirmation_preview, execute_tool

SERVER_NAME = "ledger"

logger = logging.getLogger("ledger_agent.mcp_server")

NO_CONFIRMATION_SUPPORT = (
    "此客户端不支持 elicitation，无法向用户确认，未执行。"
    "请告知用户：删除和修改需要在支持确认的客户端（如 Claude Code）或 ledger REPL 里操作。"
)
CONFIRMATION_FAILED = "向用户确认时出错，未执行。请告知用户稍后重试。"
CHANGED_DURING_CONFIRMATION = "确认期间参数或记录发生了变化，未执行。请重新查询后再操作。"

# 只要用户点「同意 / 拒绝」，不收集任何字段
_CONFIRM_FORM: types.ElicitRequestedSchema = {"type": "object", "properties": {}}
# MRTR 里这次确认请求的 key，client 的回答用同一个 key 带回来
_CONFIRM_KEY = "confirm"


def _result(text: str, is_error: bool) -> types.CallToolResult:
    return types.CallToolResult(content=[types.TextContent(type="text", text=text)], is_error=is_error)


def _can_confirm(ctx) -> bool:
    """client 声明了 form 模式的 elicitation。按规范，空的 elicitation 对象等同于只支持 form。"""
    caps = ctx.session.client_capabilities
    elicitation = caps.elicitation if caps is not None else None
    return elicitation is not None and (elicitation.form is not None or elicitation.url is None)


def _digest(name: str, args: dict, preview: str) -> str:
    """把用户的「同意」绑定到（工具、参数、预览）上。预览由数据库当前内容生成，所以记录变了摘要也会变。"""
    blob = json.dumps([name, args, preview], ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()


async def _list_tools(ctx, params) -> types.ListToolsResult:
    # 只取三个字段：TOOL_SCHEMAS 里阶段 1 专用的 eager_input_streaming 不属于 MCP 的工具定义
    return types.ListToolsResult(
        tools=[types.Tool(name=s["name"], description=s["description"], input_schema=s["input_schema"]) for s in TOOL_SCHEMAS]
    )


async def _call_tool(ctx, params: types.CallToolRequestParams) -> types.CallToolResult | types.InputRequiredResult:
    name, args = params.name, params.arguments or {}
    modern = ctx.protocol_version in MODERN_PROTOCOL_VERSIONS
    logger.info("tools/call %s（协议 %s，elicitation：%s）", name, ctx.protocol_version, _can_confirm(ctx))

    gate = confirmation_preview(name, args)
    if gate is None:
        return _result(*execute_tool(name, args))
    preview, is_error = gate
    if is_error:  # 参数不合法、记录不存在：直接交给模型，不打扰用户
        return _result(preview, True)
    if not _can_confirm(ctx):
        return _result(NO_CONFIRMATION_SUPPORT, True)

    if modern:
        reply = (params.input_responses or {}).get(_CONFIRM_KEY)
        if reply is None or params.request_state is None:
            # 第一轮：请 client 去问用户。request_state 由 SDK 的 RequestStateBoundary 加密并绑定到这次调用
            return types.InputRequiredResult(
                input_requests={
                    _CONFIRM_KEY: types.ElicitRequest(
                        params=types.ElicitRequestFormParams(message=preview, requested_schema=_CONFIRM_FORM)
                    )
                },
                request_state=_digest(name, args, preview),
            )
        # 重试：preview 是刚才按数据库当前内容重新生成的，和用户当时看到的不一致就不执行
        if params.request_state != _digest(name, args, preview):
            return _result(CHANGED_DURING_CONFIRMATION, True)
    else:
        try:
            reply = await ctx.session.elicit_form(preview, _CONFIRM_FORM, related_request_id=ctx.request_id)
        except Exception:  # client 回了错误或断开：当作没确认
            logger.exception("elicitation 失败")
            return _result(CONFIRMATION_FAILED, True)
        if reply.action == "accept" and confirmation_preview(name, args) != (preview, False):
            return _result(CHANGED_DURING_CONFIRMATION, True)

    if getattr(reply, "action", None) != "accept":  # decline 和 cancel 都不执行
        return _result(REJECTED_BY_USER, True)
    return _result(*execute_tool(name, args))


def build_server() -> Server:
    server = Server(SERVER_NAME, instructions=SYSTEM_RULES, on_list_tools=_list_tools, on_call_tool=_call_tool)
    # 规范要求把 client 带回来的 request_state 当作可能被篡改的数据。这个中间件给它加密，
    # 并绑定方法、工具名、参数和过期时间（10 分钟）；进程内随机密钥，重启后旧的确认请求失效。
    server.middleware.append(RequestStateBoundary(RequestStateSecurity.ephemeral(), default_audience=SERVER_NAME))
    return server


async def _serve() -> None:
    server = build_server()
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


def main() -> None:
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(asctime)s %(name)s %(message)s")
    anyio.run(_serve)


if __name__ == "__main__":  # host 的默认配置用 python -m ledger_agent.mcp_server 启动
    main()
