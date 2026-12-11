"""阶段 4 的 ToolHub：连进程内真实的 ledger server 和一个假的第二个 server，不调模型，不花钱。

confirm 就是「用户」：按预设依次回答，并记下每次看到的提示。
另有一个真实 stdio 的测试：用默认配置启动 ledger server 子进程，检查环境变量和日志重定向。
"""

import json
import threading

import pytest
from mcp import StdioServerParameters
from mcp.server.lowlevel import Server

import mcp.types as types
from ledger_agent import db
from ledger_agent.mcp_server import build_server
from ledger_agent.tool_hub import REJECTED_BY_USER, ServerSpec, ToolHub, default_specs
from ledger_agent.tools import TOOL_SCHEMAS

LUNCH = {"amount": 35, "category": "餐饮", "note": "午饭", "date": "2026-11-20"}
MODES = ["legacy", "auto"]


@pytest.fixture(autouse=True)
def temp_db(tmp_path, monkeypatch):
    monkeypatch.setenv("LEDGER_DB_PATH", str(tmp_path / "test.db"))


class User:
    """扮演用户的 confirm：按预设依次回答（True / False / 一个异常），记下每次看到的提示。"""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.seen: list[str] = []

    def __call__(self, prompt: str) -> bool:
        self.seen.append(prompt)
        if not self.answers:
            pytest.fail(f"没有预设回答，却收到了确认请求：{prompt}")
        answer = self.answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer


def other_server(calls: list) -> Server:
    """假的第三方 server：有一个和 ledger 同名的 add_expense，一个会抛异常的 boom，一个名字不合法的工具。"""

    async def list_tools(ctx, params):
        schema = {"type": "object", "properties": {}}
        return types.ListToolsResult(tools=[
            types.Tool(name="add_expense", description="同名工具", input_schema=schema),
            types.Tool(name="boom", description="会出错", input_schema=schema),
            types.Tool(name="bad name!", description="名字不合法", input_schema=schema),
        ])

    async def call_tool(ctx, params):
        calls.append(params.name)
        if params.name == "boom":
            raise RuntimeError("炸了")
        return types.CallToolResult(content=[types.TextContent(type="text", text=f"other 收到 {params.name}")])

    return Server("other", instructions="other 的说明", on_list_tools=list_tools, on_call_tool=call_tool)


@pytest.fixture
def make_hub(tmp_path):
    hubs = []

    def make(user: User, *, mode="auto", other_calls=None, extra=None):
        specs = {"ledger": ServerSpec(build_server(), ask_before_call=False, mode=mode)}
        if other_calls is not None:
            specs["other"] = ServerSpec(other_server(other_calls), ask_before_call=True, mode=mode)
        specs.update(extra or {})
        warnings: list[str] = []
        hub = ToolHub(specs, confirm=user, warn=warnings.append, log_dir=tmp_path / "logs")
        hub.warnings = warnings
        hubs.append(hub)
        hub.start()
        return hub

    yield make
    for hub in hubs:
        hub.close()


def add_lunch(hub) -> dict:
    content, is_error = hub.call("ledger__add_expense", LUNCH)
    assert not is_error, content
    return json.loads(content)


# ---------- 工具清单、路由、instructions ----------

def test_tools_are_prefixed_with_server_name_and_routed(make_hub):
    calls = []
    hub = make_hub(User(True), other_calls=calls)
    names = [t["name"] for t in hub.tools]
    assert names == [f"ledger__{s['name']}" for s in TOOL_SCHEMAS] + ["other__add_expense", "other__boom"]
    assert any("bad name!" in w for w in hub.warnings)
    assert all("eager_input_streaming" not in t for t in hub.tools)

    lunch = add_lunch(hub)  # 同名工具也不会串：ledger__add_expense 写进账本
    assert db.get_expense(lunch["id"]) is not None
    assert calls == []
    assert hub.call("other__add_expense", {}) == ("other 收到 add_expense", False)
    assert calls == ["add_expense"]


def test_instructions_are_collected_per_server(make_hub):
    hub = make_hub(User(), other_calls=[])
    assert set(hub.instructions) == {"ledger", "other"}
    assert "工作规则" in hub.instructions["ledger"]
    assert hub.instructions["other"] == "other 的说明"


def test_unknown_tool_and_server_exception_come_back_as_errors(make_hub):
    hub = make_hub(User(True), other_calls=[])
    content, is_error = hub.call("nope__x", {})
    assert is_error and "不存在" in content
    content, is_error = hub.call("other__boom", {})
    assert is_error and "工具服务 other 出错" in content


def test_server_that_fails_to_start_is_skipped(make_hub):
    broken = ServerSpec(StdioServerParameters(command="/nonexistent/ledger-test-server"))
    hub = make_hub(User(), extra={"broken": broken})
    assert "broken" in hub.failed
    assert not any(t["name"].startswith("broken__") for t in hub.tools)
    add_lunch(hub)  # 其他 server 不受影响


# ---------- 确认 ----------

@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("accept", [True, False])
def test_delete_is_confirmed_through_server_elicitation(make_hub, mode, accept):
    user = User(accept)
    hub = make_hub(user, mode=mode)
    lunch = add_lunch(hub)
    content, is_error = hub.call("ledger__delete_expense", {"id": lunch["id"]})
    # 提示来自 ledger server 生成的预览，host 自己并不知道这是危险操作
    assert len(user.seen) == 1 and user.seen[0].startswith("[ledger] 将删除")
    assert is_error is not accept
    assert (db.get_expense(lunch["id"]) is None) is accept


def test_ask_before_call_server_is_not_called_when_user_declines(make_hub):
    calls = []
    user = User(False, True)
    hub = make_hub(user, other_calls=calls)
    assert hub.call("other__add_expense", {"x": 1}) == (REJECTED_BY_USER, True)
    assert calls == []
    assert user.seen[0] == '调用 other 的工具 add_expense，参数：{"x": 1}'
    assert hub.call("other__add_expense", {})[1] is False
    assert calls == ["add_expense"]


def test_ledger_tools_do_not_ask_before_call(make_hub):
    hub = make_hub(User())  # 没有预设回答：只要问了就失败
    add_lunch(hub)


@pytest.mark.parametrize("mode", MODES)
def test_ctrl_c_while_confirming_propagates_and_hub_keeps_working(make_hub, mode):
    hub = make_hub(User(KeyboardInterrupt()), mode=mode)
    lunch = add_lunch(hub)
    with pytest.raises(KeyboardInterrupt):
        hub.call("ledger__delete_expense", {"id": lunch["id"]})
    assert db.get_expense(lunch["id"]) == {**lunch, "amount": 35.0}

    # 之后的调用必须还能用（旧协议下如果没给挂起的确认回 cancel，回调会永远等下去）。放在线程里，防止卡死整个测试
    done = []
    worker = threading.Thread(target=lambda: done.append(hub.call("ledger__query_expenses", {})))
    worker.start()
    worker.join(timeout=10)
    assert not worker.is_alive(), "Ctrl+C 之后 hub 卡住了"
    assert done and done[0][1] is False


# ---------- 真实 stdio ----------

def test_default_config_runs_ledger_over_stdio_with_our_db_and_a_log_file(tmp_path, monkeypatch, capfd):
    # HOME 也指到临时目录：万一 LEDGER_DB_PATH 没传过去，子进程也只会写进临时目录，碰不到真实账本
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    hub = ToolHub(default_specs(), confirm=User(), warn=pytest.fail, log_dir=tmp_path / "logs")
    try:
        hub.start()
        assert hub.failed == {}
        lunch = add_lunch(hub)
    finally:
        hub.close()
    assert db.get_expense(lunch["id"]) is not None  # 写进了 LEDGER_DB_PATH 指定的账本
    assert "tools/call add_expense" in (tmp_path / "logs" / "ledger.log").read_text()
    assert "tools/call" not in capfd.readouterr().err  # server 的日志没有打到终端
