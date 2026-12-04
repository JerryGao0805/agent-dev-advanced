"""工具层：给模型看的工具定义（JSON Schema）+ 真正执行工具的代码。

模型只能看到 TOOL_SCHEMAS 里的 name / description / input_schema，
它完全依靠 description 判断「什么时候该调用哪个工具」，所以描述要写清楚触发条件。

execute_tool 是模型和真实世界之间的边界：模型给出的参数不可信，必须在这里校验。
开启 eager_input_streaming 后服务端不再替我们校验参数，这里的校验就是唯一一道关。
"""

import json
from datetime import date as _date

from . import db

# 「需要先查 id」和「系统会自动确认」这两段话，删除和修改工具共用
_NEEDS_ID = (
    "需要记录的 id：如果还不知道 id，先用 query_expenses 查出来；"
    "如果有多笔记录都可能匹配，先问用户是哪一笔，不要猜。"
)
_AUTO_CONFIRM = (
    "调用后系统会自动向用户展示这笔记录并请求确认，你不需要在对话里再问一遍「确定吗」。"
    "如果结果显示用户拒绝了，告诉用户未执行即可，不要重试。"
)

TOOL_SCHEMAS = [
    {
        "name": "add_expense",
        "description": (
            "记录一笔支出。当用户描述了一笔已经发生的花费时调用，"
            "例如「午饭35」「昨天打车花了28块」。"
            "如果一句话里包含多笔支出，对每一笔分别调用一次。返回新记录（含 id）。"
        ),
        # 流式请求里，让工具参数一边生成一边推送，不必等服务端缓冲校验完整个参数
        "eager_input_streaming": True,
        "input_schema": {
            "type": "object",
            "properties": {
                "amount": {
                    "type": "number",
                    "description": "金额，单位：元，必须大于 0，例如 35 或 12.5",
                },
                "category": {
                    "type": "string",
                    "enum": db.CATEGORIES,
                    "description": "支出分类。拿不准时用「其他」",
                },
                "note": {
                    "type": "string",
                    "description": "简短备注，例如「午饭」「打车去公司」",
                },
                "date": {
                    "type": "string",
                    "description": "支出发生的日期，格式 YYYY-MM-DD。省略则默认为今天",
                },
            },
            "required": ["amount", "category", "note"],
        },
    },
    {
        "name": "query_expenses",
        "description": (
            "查询支出明细记录。当用户想看「具体是哪几笔账」时调用，"
            "例如「今天记了什么」「上周买了哪些东西」「找一下和咖啡有关的记录」。"
            "所有参数都是可选的过滤条件。返回匹配的记录（按日期倒序，最多 limit 条，每条含 id），"
            "以及全部匹配记录的总笔数 count 和总金额 total。"
            "如果用户只关心合计数字或分类占比，优先使用 summarize_expenses。"
        ),
        "eager_input_streaming": True,
        "input_schema": {
            "type": "object",
            "properties": {
                "start_date": {
                    "type": "string",
                    "description": "起始日期（含），格式 YYYY-MM-DD",
                },
                "end_date": {
                    "type": "string",
                    "description": "结束日期（含），格式 YYYY-MM-DD",
                },
                "category": {
                    "type": "string",
                    "enum": db.CATEGORIES,
                    "description": "只看某个分类",
                },
                "keyword": {
                    "type": "string",
                    "description": "在备注中模糊匹配的关键词",
                },
                "limit": {
                    "type": "integer",
                    "description": "最多返回多少条明细，默认 20，最大 200",
                },
            },
            "required": [],
        },
    },
    {
        "name": "summarize_expenses",
        "description": (
            "汇总一段时间内的支出合计，可按分类、按天或按月分组。"
            "当用户问「一共花了多少」「各类占多少」「每天/每月花了多少」时调用；"
            "需要对比两个时间段时，对每个时间段各调用一次。"
            "金额由数据库精确计算，请直接使用返回的数字，不要自己重新计算。"
        ),
        "eager_input_streaming": True,
        "input_schema": {
            "type": "object",
            "properties": {
                "start_date": {
                    "type": "string",
                    "description": "起始日期（含），格式 YYYY-MM-DD",
                },
                "end_date": {
                    "type": "string",
                    "description": "结束日期（含），格式 YYYY-MM-DD",
                },
                "group_by": {
                    "type": "string",
                    "enum": ["category", "day", "month"],
                    "description": "分组方式：category=按分类，day=按天，month=按月",
                },
            },
            "required": ["start_date", "end_date", "group_by"],
        },
    },
    {
        "name": "delete_expense",
        "description": (
            "删除一笔已记录的支出。当用户明确要求删除某笔记录时调用，"
            "例如「删掉刚才那笔午饭」「昨天那笔打车记错了，删了吧」。"
            + _NEEDS_ID + _AUTO_CONFIRM
        ),
        "eager_input_streaming": True,
        "input_schema": {
            "type": "object",
            "properties": {
                "id": {"type": "integer", "description": "要删除的记录 id"},
            },
            "required": ["id"],
        },
    },
    {
        "name": "update_expense",
        "description": (
            "修改一笔已记录的支出的金额、分类、备注或日期。当用户要求更正某笔记录时调用，"
            "例如「把打车那笔改成 30」「午饭那笔的分类应该是娱乐」。"
            "只传需要修改的字段，至少传一个。"
            + _NEEDS_ID + _AUTO_CONFIRM
        ),
        "eager_input_streaming": True,
        "input_schema": {
            "type": "object",
            "properties": {
                "id": {"type": "integer", "description": "要修改的记录 id"},
                "amount": {"type": "number", "description": "新金额，单位：元，必须大于 0"},
                "category": {"type": "string", "enum": db.CATEGORIES, "description": "新分类"},
                "note": {"type": "string", "description": "新备注"},
                "date": {"type": "string", "description": "新日期，格式 YYYY-MM-DD"},
            },
            "required": ["id"],
        },
    },
]


class ToolInputError(ValueError):
    """模型传来的参数不合法。错误信息会原样返回给模型，让它自己修正。"""


# ---------- 参数校验 ----------

def _require_date(tool_input: dict, field: str) -> str:
    value = tool_input.get(field)
    if value is None:
        raise ToolInputError(f"缺少必填参数 {field}")
    return _parse_date(value, field)


def _optional_date(tool_input: dict, field: str) -> str | None:
    value = tool_input.get(field)
    return None if value is None else _parse_date(value, field)


def _parse_date(value: object, field: str) -> str:
    if not isinstance(value, str):
        raise ToolInputError(f"{field} 必须是 YYYY-MM-DD 格式的字符串，收到：{value!r}")
    try:
        return _date.fromisoformat(value).isoformat()
    except ValueError:
        raise ToolInputError(f"{field} 必须是 YYYY-MM-DD 格式的日期，收到：{value!r}") from None


def _optional_category(tool_input: dict) -> str | None:
    category = tool_input.get("category")
    if category is not None and category not in db.CATEGORIES:
        raise ToolInputError(f"category 必须是 {db.CATEGORIES} 之一，收到：{category!r}")
    return category


def _optional_str(tool_input: dict, field: str) -> str | None:
    # 不用 str() 强转：参数被截断或类型错了，要报错让模型重来，而不是悄悄存一个怪字符串
    value = tool_input.get(field)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ToolInputError(f"{field} 必须是字符串，收到：{value!r}")
    return value.strip()


def _require_str(tool_input: dict, field: str) -> str:
    value = _optional_str(tool_input, field)
    if value is None:
        raise ToolInputError(f"缺少必填参数 {field}")
    return value


def _parse_amount(value: object) -> int:
    """校验金额（元）并换算成整数分。"""
    # bool 是 int 的子类，要单独排除
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ToolInputError(f"amount 必须是数字，收到：{value!r}")
    if value <= 0:
        raise ToolInputError(f"amount 必须大于 0，收到：{value}。本工具只记录支出。")
    return round(value * 100)


def _parse_id(tool_input: dict) -> int:
    value = tool_input.get("id")
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ToolInputError(f"id 必须是正整数，收到：{value!r}")
    return value


def _require_existing(expense_id: int) -> dict:
    record = db.get_expense(expense_id)
    if record is None:
        raise ToolInputError(f"不存在 id 为 {expense_id} 的记录，请先用 query_expenses 查询正确的 id")
    return record


def _parse_update(tool_input: dict) -> tuple[int, dict]:
    """解析 update_expense 的参数 → (id, 要修改的列)。生成确认预览和真正执行都用它，
    保证用户在预览里看到的，就是之后真正会写进数据库的。"""
    expense_id = _parse_id(tool_input)
    changes: dict = {}
    if tool_input.get("amount") is not None:
        changes["amount_cents"] = _parse_amount(tool_input["amount"])
    if (category := _optional_category(tool_input)) is not None:
        changes["category"] = category
    if (note := _optional_str(tool_input, "note")) is not None:
        changes["note"] = note
    if (new_date := _optional_date(tool_input, "date")) is not None:
        changes["date"] = new_date
    if not changes:
        raise ToolInputError("至少要提供 amount、category、note、date 中的一个要修改的字段")
    return expense_id, changes


# ---------- 工具实现 ----------

def _add_expense(tool_input: dict) -> dict:
    amount_cents = _parse_amount(tool_input.get("amount"))
    category = _optional_category(tool_input)
    if category is None:
        raise ToolInputError("缺少必填参数 category")
    note = _require_str(tool_input, "note")
    expense_date = _optional_date(tool_input, "date") or _date.today().isoformat()

    return db.add_expense(
        amount_cents=amount_cents,
        category=category,
        note=note,
        date=expense_date,
    )


def _query_expenses(tool_input: dict) -> dict:
    start = _optional_date(tool_input, "start_date")
    end = _optional_date(tool_input, "end_date")
    if start and end and start > end:
        raise ToolInputError(f"start_date（{start}）不能晚于 end_date（{end}）")

    limit = tool_input.get("limit", 20)
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ToolInputError(f"limit 必须是正整数，收到：{limit!r}")

    return db.query_expenses(
        start_date=start,
        end_date=end,
        category=_optional_category(tool_input),
        keyword=_optional_str(tool_input, "keyword") or None,
        limit=min(limit, 200),
    )


def _summarize_expenses(tool_input: dict) -> dict:
    start = _require_date(tool_input, "start_date")
    end = _require_date(tool_input, "end_date")
    if start > end:
        raise ToolInputError(f"start_date（{start}）不能晚于 end_date（{end}）")

    group_by = tool_input.get("group_by")
    if group_by not in ("category", "day", "month"):
        raise ToolInputError(f"group_by 必须是 category / day / month 之一，收到：{group_by!r}")

    return db.summarize_expenses(start, end, group_by)


def _delete_expense(tool_input: dict) -> dict:
    expense_id = _parse_id(tool_input)
    deleted = db.delete_expense(expense_id)
    if deleted is None:
        raise ToolInputError(f"不存在 id 为 {expense_id} 的记录")
    return {"deleted": deleted}


def _update_expense(tool_input: dict) -> dict:
    expense_id, changes = _parse_update(tool_input)
    before = _require_existing(expense_id)
    after = db.update_expense(expense_id, changes)
    if after is None:
        raise ToolInputError(f"不存在 id 为 {expense_id} 的记录")
    return {"before": before, "after": after}


_HANDLERS = {
    "add_expense": _add_expense,
    "query_expenses": _query_expenses,
    "summarize_expenses": _summarize_expenses,
    "delete_expense": _delete_expense,
    "update_expense": _update_expense,
}


# ---------- 危险操作的确认预览 ----------

def _format_record(r: dict) -> str:
    return f"#{r['id']}：{r['date']} {r['category']} {r['amount']:.2f} 元「{r['note']}」"


def _describe_delete(tool_input: dict) -> str:
    record = _require_existing(_parse_id(tool_input))
    return f"将删除 {_format_record(record)}"


_FIELD_LABELS = [("amount_cents", "金额"), ("category", "分类"), ("note", "备注"), ("date", "日期")]


def _describe_update(tool_input: dict) -> str:
    expense_id, changes = _parse_update(tool_input)
    record = _require_existing(expense_id)
    old = {**record, "amount_cents": f"{record['amount']:.2f}"}
    new = {**changes}
    if "amount_cents" in new:
        new["amount_cents"] = f"{new['amount_cents'] / 100:.2f}"
    diffs = [f"{label} {old[col]} → {new[col]}" for col, label in _FIELD_LABELS if col in new]
    return f"将修改 {_format_record(record)}\n    " + "；".join(diffs)


# 有 describer 的工具 = 需要用户确认的工具
_DESCRIBERS = {
    "delete_expense": _describe_delete,
    "update_expense": _describe_update,
}


def requires_confirmation(name: str) -> bool:
    return name in _DESCRIBERS


# 用户在确认环节拒绝时交给模型的结果（阶段 1、阶段 2 共用）
REJECTED_BY_USER = "用户拒绝了此操作，未执行。请告知用户，不要重试。"


# ---------- 对外入口 ----------

def _call_safely(fn, tool_input: object) -> tuple[object, str | None]:
    """调用 fn(tool_input)，把所有异常转成给模型看的错误文字。返回 (结果, 错误文字或 None)。"""
    if not isinstance(tool_input, dict):
        return None, f"参数错误：工具参数必须是 JSON 对象，收到：{tool_input!r}"
    try:
        return fn(tool_input), None
    except ToolInputError as e:
        return None, f"参数错误：{e}"
    except Exception as e:  # 工具自身的 bug 或数据库错误：报告给模型，而不是让整个 agent 崩溃
        return None, f"工具执行失败：{type(e).__name__}: {e}"


def execute_tool(name: str, tool_input: dict) -> tuple[str, bool]:
    """执行一个工具，返回 (给模型看的结果文本, 是否出错)。

    这里永远不抛异常：任何错误都转成文字交给模型（对应 tool_result 的 is_error=True），
    模型看到错误后通常会自己修正参数重试，或者向用户解释。
    """
    handler = _HANDLERS.get(name)
    if handler is None:
        return f"错误：不存在名为 {name!r} 的工具", True
    result, error = _call_safely(handler, tool_input)
    if error is not None:
        return error, True
    return json.dumps(result, ensure_ascii=False), False


def describe_action(name: str, tool_input: dict) -> tuple[str, bool]:
    """为需要确认的工具生成给「人」看的预览，返回 (预览文字, 是否出错)。

    和 execute_tool 一样永不抛异常。参数不合法或记录不存在时返回错误——
    调用方据此直接把错误交给模型，根本不会进入确认环节，更不会执行。
    """
    describer = _DESCRIBERS.get(name)
    if describer is None:
        return f"错误：工具 {name!r} 没有确认预览", True
    preview, error = _call_safely(describer, tool_input)
    if error is not None:
        return error, True
    return preview, False


def confirmation_preview(name: str, tool_input: dict) -> tuple[str, bool] | None:
    """确认门的判断部分：None 表示不需要确认，否则返回 (预览或错误文字, 是否出错)。

    三个阶段的 run_tool_with_confirmation 和 MCP server 都从这里判断，区别只在「怎么问用户」：
    REPL 调用 confirm()，MCP server 通过 elicitation 请客户端去问。
    """
    if not requires_confirmation(name):
        return None
    return describe_action(name, tool_input)


def run_tool_with_confirmation(name: str, tool_input: dict, confirm) -> tuple[str, bool]:
    """确认门 + 执行，返回 (给模型看的结果, 是否出错)。三个阶段共用。

    确认由代码强制执行，而不是靠 prompt 让模型「记得先问」。危险工具先生成预览：预览出错（参数不合法、记录不存在）就直接把错误交给模型，不打扰用户；
    用户拒绝就返回 REJECTED_BY_USER；只有用户同意才执行。
    """
    gate = confirmation_preview(name, tool_input)
    if gate is not None:
        preview, is_error = gate
        if is_error:
            return preview, True
        if not confirm(preview):
            return REJECTED_BY_USER, True
    return execute_tool(name, tool_input)


def custom_tool_definitions() -> list[dict]:
    """阶段 3（Managed Agents）的自定义工具定义：和 TOOL_SCHEMAS 内容相同，三个版本给模型看的工具一致。

    区别只有格式：加上 "type": "custom"，只保留自定义工具有的三个字段。TOOL_SCHEMAS 里阶段 1 专用的
    eager_input_streaming 不带过去（参数由服务端拼好后整个放进 agent.custom_tool_use 事件里）；
    以后阶段 1 再加别的请求选项，也不会混进带版本的 agent 配置。
    """
    return [
        {"type": "custom", "name": s["name"], "description": s["description"], "input_schema": s["input_schema"]}
        for s in TOOL_SCHEMAS
    ]
