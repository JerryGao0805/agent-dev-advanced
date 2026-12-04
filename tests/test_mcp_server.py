"""MCP server 的测试：真实的 mcp SDK client 在进程内连 server，不调用模型，不花钱。

两种协议都测：
- mode="legacy"：旧的 initialize 握手，server 在 handler 里主动推送 elicitation/create；
- mode="auto"：连进程内的 Server 时走 2026-07-28 协议，server 返回 InputRequiredResult，
  client 自动调用 elicitation_callback，再带着回答重试（MRTR）。

elicitation_callback 就是「用户」：按预设回答 accept / decline / cancel，并记下看到的预览。
不传 callback 的 client 不会声明 elicitation 能力。
"""

import json

import anyio
import pytest
from mcp import Client
from mcp.shared.exceptions import MCPError

import mcp.types as types
from ledger_agent import db
from ledger_agent.mcp_server import CHANGED_DURING_CONFIRMATION, NO_CONFIRMATION_SUPPORT, build_server
from ledger_agent.tools import REJECTED_BY_USER, TOOL_SCHEMAS

LEGACY, MODERN = "legacy", "auto"
MODES = [LEGACY, MODERN]

DELETE = ("delete_expense", {"id": 1})
UPDATE = ("update_expense", {"id": 1, "amount": 38})


@pytest.fixture(autouse=True)
def temp_db(tmp_path, monkeypatch):
    monkeypatch.setenv("LEDGER_DB_PATH", str(tmp_path / "test.db"))


@pytest.fixture
def lunch():
    return db.add_expense(3500, "餐饮", "午饭", "2026-11-20")


class User:
    """扮演用户的 elicitation_callback：按预设回答，记下每次看到的预览。before_answer 用来模拟确认期间别处改了账本。"""

    def __init__(self, action: str, before_answer=None):
        self.action = action
        self.before_answer = before_answer
        self.seen: list[str] = []

    async def __call__(self, context, params: types.ElicitRequestParams) -> types.ElicitResult:
        self.seen.append(params.message)
        if self.before_answer is not None:
            self.before_answer()
        return types.ElicitResult(action=self.action)


def call(mode: str, name: str, args: dict, user: User | None = None) -> types.CallToolResult:
    async def go():
        kwargs = {} if user is None else {"elicitation_callback": user}
        async with Client(build_server(), mode=mode, **kwargs) as client:
            return await client.call_tool(name, args)

    return anyio.run(go)


def text(result: types.CallToolResult) -> str:
    return result.content[0].text


# ---------- 工具清单和普通工具 ----------

def test_tool_list_is_tool_schemas_without_eager_streaming():
    async def go():
        async with Client(build_server()) as client:
            return (await client.list_tools()).tools

    tools = anyio.run(go)
    assert [(t.name, t.description, t.input_schema) for t in tools] == [
        (s["name"], s["description"], s["input_schema"]) for s in TOOL_SCHEMAS
    ]
    assert all("eager_input_streaming" not in t.model_dump(by_alias=True) for t in tools)


@pytest.mark.parametrize("mode", MODES)
def test_add_expense_needs_no_confirmation(mode):
    result = call(mode, "add_expense", {"amount": 35, "category": "餐饮", "note": "午饭", "date": "2026-11-20"})
    assert not result.is_error, text(result)
    assert json.loads(text(result))["amount"] == 35.0
    assert db.get_expense(1) is not None


@pytest.mark.parametrize("mode", MODES)
def test_bad_arguments_come_back_as_tool_error_not_protocol_error(mode):
    result = call(mode, "add_expense", {"amount": "abc", "category": "餐饮", "date": "2026-11-20"})
    assert result.is_error
    assert "参数错误" in text(result)


# ---------- 确认门 ----------

@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("tool", [DELETE, UPDATE])
def test_accept_runs_the_tool_after_showing_the_preview(mode, tool, lunch):
    user = User("accept")
    result = call(mode, *tool, user=user)
    assert not result.is_error, text(result)
    assert len(user.seen) == 1 and "午饭" in user.seen[0]
    if tool is DELETE:
        assert db.get_expense(lunch["id"]) is None
    else:
        assert db.get_expense(lunch["id"])["amount"] == 38.0


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("action", ["decline", "cancel"])
@pytest.mark.parametrize("tool", [DELETE, UPDATE])
def test_decline_or_cancel_does_not_run_the_tool(mode, action, tool, lunch):
    result = call(mode, *tool, user=User(action))
    assert result.is_error
    assert text(result) == REJECTED_BY_USER
    assert db.get_expense(lunch["id"]) == lunch


@pytest.mark.parametrize("mode", MODES)
def test_preview_error_goes_to_the_model_without_asking(mode):
    user = User("accept")
    result = call(mode, "delete_expense", {"id": 999}, user=user)
    assert result.is_error
    assert "不存在" in text(result)
    assert user.seen == []


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("tool", [DELETE, UPDATE])
def test_client_without_elicitation_is_refused(mode, tool, lunch):
    result = call(mode, *tool)
    assert result.is_error
    assert text(result) == NO_CONFIRMATION_SUPPORT
    assert db.get_expense(lunch["id"]) == lunch


@pytest.mark.parametrize("mode", MODES)
def test_record_changed_while_confirming_is_not_deleted(mode, lunch):
    # 用户看到的是 35 元的午饭；在他点「同意」之前，别处把它改成了 99 元
    user = User("accept", before_answer=lambda: db.update_expense(lunch["id"], {"amount_cents": 9900}))
    result = call(mode, *DELETE, user=user)
    assert result.is_error
    assert text(result) == CHANGED_DURING_CONFIRMATION
    assert db.get_expense(lunch["id"])["amount"] == 99.0


# ---------- 2026-07-28（MRTR）专有 ----------

def first_round_then_retry(first_args: dict, retry_args: dict):
    """手动走一遍 MRTR：第一轮拿到 InputRequiredResult，再带着「同意」和 request_state 用 retry_args 重试。"""

    async def go():
        async with Client(build_server(), elicitation_callback=User("accept")) as client:
            first = await client.session.call_tool("delete_expense", first_args, allow_input_required=True)
            assert isinstance(first, types.InputRequiredResult)
            try:
                return await client.session.call_tool(
                    "delete_expense",
                    retry_args,
                    input_responses={"confirm": types.ElicitResult(action="accept")},
                    request_state=first.request_state,
                    allow_input_required=True,
                )
            except MCPError as e:  # 在 async with 里接住：出了 Client 会被 task group 包成 ExceptionGroup
                return e

    return anyio.run(go)


def test_request_state_is_sealed_not_the_plain_digest(lunch):
    async def go():
        async with Client(build_server(), elicitation_callback=User("accept")) as client:
            return await client.session.call_tool("delete_expense", {"id": lunch["id"]}, allow_input_required=True)

    first = anyio.run(go)
    assert isinstance(first, types.InputRequiredResult)
    assert first.request_state.startswith("v1.")  # RequestStateBoundary 加密后的格式；明文摘要是 64 位十六进制
    assert db.get_expense(lunch["id"]) == lunch


def test_retry_with_different_arguments_is_rejected(lunch):
    other = db.add_expense(1200, "交通", "地铁", "2026-11-20")
    # 用户确认的是删 1 号，重试时换成 2 号：request_state 绑定了参数，SDK 的 RequestStateBoundary 直接拒绝
    error = first_round_then_retry({"id": lunch["id"]}, {"id": other["id"]})
    assert isinstance(error, MCPError) and "requestState" in str(error)
    assert db.get_expense(lunch["id"]) == lunch
    assert db.get_expense(other["id"]) == other


def test_retry_with_same_arguments_and_accept_deletes(lunch):
    result = first_round_then_retry({"id": lunch["id"]}, {"id": lunch["id"]})
    assert not result.is_error, text(result)
    assert db.get_expense(lunch["id"]) is None
