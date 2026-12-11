"""阶段 4 的循环：假的 Anthropic client（test_agent.FakeClient）+ 进程内真实的 ledger MCP server。不花钱。

重点是「host 和工具解耦」：host 的代码不 import tools.py / db.py，记账规则来自 server 的 instructions，
删除的确认来自 server 的 elicitation。
"""

import ast
import json
from pathlib import Path

import anthropic
import httpx2
import pytest
from test_agent import FakeClient, reply, text, tool_use

from ledger_agent import agent, db, host_agent, tool_hub
from ledger_agent.host_agent import HOST_ROLE, HostSession
from ledger_agent.mcp_server import build_server
from ledger_agent.tool_hub import ServerSpec
from ledger_agent.usage import UsageTracker

LUNCH = {"amount": 35, "category": "餐饮", "note": "午饭", "date": "2026-11-20"}


@pytest.fixture(autouse=True)
def temp_db(tmp_path, monkeypatch):
    monkeypatch.setenv("LEDGER_DB_PATH", str(tmp_path / "test.db"))


@pytest.fixture
def make_session(tmp_path):
    sessions = []

    def make(responses, confirm=lambda preview: pytest.fail(f"不应该请求确认：{preview}")):
        client = FakeClient(responses)
        usage = UsageTracker()
        specs = {"ledger": ServerSpec(build_server(), ask_before_call=False)}
        session = HostSession(client, confirm=confirm, usage=usage, specs=specs, log_dir=tmp_path / "logs")
        sessions.append(session)
        usage.start_turn()
        return session, client

    yield make
    for session in sessions:
        session.close()


def test_host_code_does_not_import_tools_or_db():
    """阶段 4 只能通过 MCP 使用工具：host_agent.py、tool_hub.py 不能直接 import tools / db。"""
    for module in (host_agent, tool_hub):
        tree = ast.parse(Path(module.__file__).read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and (node.level > 0 or (node.module or "").startswith("ledger_agent")):
                modules = [(node.module or "").split(".")[-1]] + [alias.name for alias in node.names]
            elif isinstance(node, ast.Import):
                modules = [a.name.split(".")[-1] for a in node.names if a.name.startswith("ledger_agent")]
            else:
                continue
            assert not {"tools", "db"} & set(modules), f"{module.__name__} 直接 import 了 {modules}"


def test_request_uses_hub_tools_and_server_instructions(make_session):
    session, client = make_session([reply("end_turn", text("你好"))])
    session.run_turn("你好")
    request = client.requests[0]
    assert [t["name"] for t in request["tools"]][0] == "ledger__add_expense"
    assert all("eager_input_streaming" not in t for t in request["tools"])
    # 通用角色 + ledger 的规则；没有阶段 1 的「记账助手」角色
    assert request["system"].startswith(HOST_ROLE)
    assert "## ledger 服务的说明\n" + agent.SYSTEM_RULES in request["system"]
    assert agent._ROLE not in request["system"]
    assert request["cache_control"] == {"type": "ephemeral", "ttl": agent.CACHE_TTL}


def test_tool_call_round_trip_through_mcp(make_session):
    session, client = make_session([
        reply("tool_use", tool_use("t1", "ledger__add_expense", LUNCH)),
        reply("end_turn", text("记好了")),
    ])
    session.run_turn("午饭 35")
    result = client.requests[1]["messages"][-1]["content"]
    assert result[0]["tool_use_id"] == "t1" and result[0]["is_error"] is False
    assert json.loads(result[0]["content"])["note"] == "午饭"
    assert db.get_expense(1)["amount"] == 35.0
    assert [m["role"] for m in session.messages] == ["user", "assistant", "user", "assistant"]


@pytest.mark.parametrize("accept", [True, False])
def test_delete_confirmation_comes_from_the_server(make_session, accept):
    lunch = db.add_expense(3500, "餐饮", "午饭", "2026-11-20")
    seen = []
    session, client = make_session(
        [reply("tool_use", tool_use("t1", "ledger__delete_expense", {"id": lunch["id"]})), reply("end_turn", text("好"))],
        confirm=lambda preview: seen.append(preview) or accept,
    )
    session.run_turn("删掉午饭")
    assert seen == [f"[ledger] 将删除 #{lunch['id']}：2026-11-20 餐饮 35.00 元「午饭」"]
    assert (db.get_expense(lunch["id"]) is None) is accept
    assert client.requests[1]["messages"][-1]["content"][0]["is_error"] is not accept


@pytest.mark.parametrize("stop_reason", ["max_tokens", "refusal"])
def test_abnormal_stop_rolls_back_and_never_runs_tools(make_session, stop_reason):
    session, _ = make_session([reply(stop_reason, tool_use("t1", "ledger__add_expense", LUNCH))])
    session.run_turn("午饭 35")
    assert session.messages == []
    assert db.query_expenses()["count"] == 0


def test_api_error_rolls_back_and_propagates(make_session):
    error = anthropic.APIConnectionError(request=httpx2.Request("POST", "https://api.anthropic.com"))
    session, _ = make_session([error])
    with pytest.raises(anthropic.APIConnectionError):
        session.run_turn("你好")
    assert session.messages == []


def test_reset_keeps_tools_and_system(make_session):
    session, client = make_session([reply("end_turn", text("a")), reply("end_turn", text("b"))])
    session.run_turn("1")
    session.reset()
    session.run_turn("2")
    first, second = client.requests
    assert first["tools"] == second["tools"] and first["system"] == second["system"]
    assert second["messages"] == [{"role": "user", "content": "2"}]
