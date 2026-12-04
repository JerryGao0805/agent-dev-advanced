"""SQLite 存储层：只负责存取数据，不包含任何 LLM 逻辑。

金额在数据库里以「整数分」存储（amount_cents），对外接口统一使用「元」。
这样 SUM 等统计永远是精确的整数运算，不会出现 0.1 + 0.2 != 0.3 的浮点误差。
"""

import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Iterator

CATEGORIES = ["餐饮", "交通", "购物", "娱乐", "居住", "医疗", "学习", "其他"]

# 默认账本放在用户主目录下，和代码装在哪里无关：在源码目录里跑的 REPL 和装成包的 MCP server 用同一本账。
# （以前由 __file__ 推出项目根目录，装成包以后会指到 site-packages 附近，重装就丢数据。）
DEFAULT_DB_PATH = Path.home() / ".ledger-agent" / "ledger.db"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS expenses (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    amount_cents INTEGER NOT NULL,
    category     TEXT    NOT NULL,
    note         TEXT    NOT NULL DEFAULT '',
    date         TEXT    NOT NULL,  -- YYYY-MM-DD
    created_at   TEXT    NOT NULL
)
"""


def get_db_path() -> Path:
    """数据库路径：环境变量 LEDGER_DB_PATH 优先（测试用它指向临时文件）。"""
    return Path(os.environ.get("LEDGER_DB_PATH", DEFAULT_DB_PATH))


@contextmanager
def _connect() -> Iterator[sqlite3.Connection]:
    path = get_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute(_SCHEMA)
        yield conn
        conn.commit()
    finally:
        conn.close()


def _cents_to_yuan(cents: int) -> float:
    return round(cents / 100, 2)


def _row_to_dict(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "date": row["date"],
        "category": row["category"],
        "amount": _cents_to_yuan(row["amount_cents"]),
        "note": row["note"],
    }


def add_expense(amount_cents: int, category: str, note: str, date: str) -> dict:
    """插入一笔支出，返回新记录。"""
    with _connect() as conn:
        cur = conn.execute(
            "INSERT INTO expenses (amount_cents, category, note, date, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (amount_cents, category, note, date, datetime.now().isoformat(timespec="seconds")),
        )
        row = conn.execute("SELECT * FROM expenses WHERE id = ?", (cur.lastrowid,)).fetchone()
    return _row_to_dict(row)


def get_expense(expense_id: int) -> dict | None:
    """按 id 取一条记录，不存在返回 None。"""
    with _connect() as conn:
        row = conn.execute("SELECT * FROM expenses WHERE id = ?", (expense_id,)).fetchone()
    return _row_to_dict(row) if row else None


def delete_expense(expense_id: int) -> dict | None:
    """删除一条记录，返回被删除的记录；不存在返回 None。"""
    with _connect() as conn:
        row = conn.execute("SELECT * FROM expenses WHERE id = ?", (expense_id,)).fetchone()
        if row is None:
            return None
        conn.execute("DELETE FROM expenses WHERE id = ?", (expense_id,))
    return _row_to_dict(row)


# 允许修改的列（白名单）：SET 子句里的列名只能来自这里，值一律走参数
_UPDATABLE = {"amount_cents", "category", "note", "date"}


def update_expense(expense_id: int, changes: dict) -> dict | None:
    """修改一条记录的部分字段，返回修改后的记录；不存在返回 None。"""
    unknown = set(changes) - _UPDATABLE
    if unknown or not changes:
        raise ValueError(f"不可修改的字段：{sorted(unknown) or '（空）'}")
    columns = sorted(changes)
    assignments = ", ".join(f"{col} = ?" for col in columns)
    with _connect() as conn:
        cur = conn.execute(
            f"UPDATE expenses SET {assignments} WHERE id = ?",
            (*(changes[col] for col in columns), expense_id),
        )
        if cur.rowcount == 0:
            return None
        row = conn.execute("SELECT * FROM expenses WHERE id = ?", (expense_id,)).fetchone()
    return _row_to_dict(row)


def query_expenses(
    start_date: str | None = None,
    end_date: str | None = None,
    category: str | None = None,
    keyword: str | None = None,
    limit: int = 20,
) -> dict:
    """按条件查询明细。

    records 最多 limit 条（按日期倒序）；count / total 统计的是「全部」匹配记录，
    这样即使明细被截断，模型拿到的合计也是准确的。
    """
    clauses, params = [], []
    if start_date:
        clauses.append("date >= ?")
        params.append(start_date)
    if end_date:
        clauses.append("date <= ?")
        params.append(end_date)
    if category:
        clauses.append("category = ?")
        params.append(category)
    if keyword:
        clauses.append("note LIKE ?")
        params.append(f"%{keyword}%")
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""

    with _connect() as conn:
        rows = conn.execute(
            f"SELECT * FROM expenses {where} ORDER BY date DESC, id DESC LIMIT ?",
            (*params, limit),
        ).fetchall()
        agg = conn.execute(
            f"SELECT COUNT(*) AS n, COALESCE(SUM(amount_cents), 0) AS cents FROM expenses {where}",
            params,
        ).fetchone()

    return {
        "records": [_row_to_dict(r) for r in rows],
        "count": agg["n"],
        "total": _cents_to_yuan(agg["cents"]),
        "truncated": agg["n"] > len(rows),
    }


# group_by 取值 -> SQL 分组表达式（白名单映射，绝不把用户输入直接拼进 SQL）
_GROUP_EXPR = {
    "category": "category",
    "day": "date",
    "month": "substr(date, 1, 7)",
}


def summarize_expenses(start_date: str, end_date: str, group_by: str) -> dict:
    """统计 [start_date, end_date] 区间内的支出，按分类 / 天 / 月分组汇总。"""
    expr = _GROUP_EXPR[group_by]
    # 按分类时金额从高到低排，按时间分组时按时间顺序排
    order = "total_cents DESC" if group_by == "category" else "grp ASC"

    with _connect() as conn:
        rows = conn.execute(
            f"SELECT {expr} AS grp, SUM(amount_cents) AS total_cents, COUNT(*) AS n "
            f"FROM expenses WHERE date BETWEEN ? AND ? GROUP BY grp ORDER BY {order}",
            (start_date, end_date),
        ).fetchall()

    total_cents = sum(r["total_cents"] for r in rows)
    return {
        "start_date": start_date,
        "end_date": end_date,
        "group_by": group_by,
        "groups": [
            {"group": r["grp"], "total": _cents_to_yuan(r["total_cents"]), "count": r["n"]}
            for r in rows
        ],
        "total": _cents_to_yuan(total_cents),
        "count": sum(r["n"] for r in rows),
    }
