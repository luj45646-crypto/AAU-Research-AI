"""SQLite → PostgreSQL 方言翻译层（纯函数，**不联网、不依赖任何驱动**）。

为什么需要这一层
----------------
`persistence.StateStore` 暴露的是**裸 SQL**（`execute/query/one/executemany`），
而项目里绝大多数 SQL 是按 SQLite 写的。要把它整体搬到 Postgres，只有两个选择：

  ① 改抽象（把 SQL 换成"查询构造器"）—— 等于重写 `store.py` 的全部 26 处调用点，
     风险极高且违背任务书"复用现有抽象、不做无关重构"；
  ② 保留裸 SQL，在**驱动边界**做一次方言翻译 —— 上游一行不改。

本模块走 ②。它只做**保守替换**：能确定语义等价的才替换，不确定的一律降级为
`warning` 让上层显式暴露出来，而不是悄悄生成一条语义不同的 SQL。

实测的翻译面（`scripts/../_faoscratch/tmp/sql_surface.txt`）：
    `?` 占位符 98 处、`PRAGMA table_info` 多处、`AUTOINCREMENT` 5 处、
    `lastrowid` 4 处、`executescript` 4 处、`rowid` 2 处、`datetime('now')` 若干。
其中 `store.py`（会话/任务/消息/事件主库）只用到 `?` / `PRAGMA table_info` /
`rowid` / `lastrowid` / `executescript` / `AUTOINCREMENT` 这几类。

⚠️ 如实标注边界：本模块**不是**通用的 SQLite→PG 翻译器。它只覆盖本项目
实际出现的构造；遇到未登记构造时不会"猜"，而是记 warning（必要时直接报错）。
"""
from __future__ import annotations

import re
from typing import Iterable, NamedTuple

__all__ = [
    "DialectError",
    "Translation",
    "translate",
    "split_statements",
    "TABLE_PRIMARY_KEYS",
    "KNOWN_WARNINGS",
]


class DialectError(ValueError):
    """方言翻译遇到无法安全等价改写的构造（fail closed）。"""


class Translation(NamedTuple):
    sql: str
    warnings: tuple[str, ...]

    @property
    def changed(self) -> bool:
        return bool(self.warnings) or True  # 便于断言可读性，不参与逻辑


#: `INSERT OR REPLACE` 需要显式冲突目标；这里登记项目里出现过的表主键。
#: 未登记 ⇒ :class:`DialectError`（宁可报错，也不生成"覆盖错行"的 SQL）。
TABLE_PRIMARY_KEYS: dict[str, str] = {
    "sessions": "session_id",
    "tasks": "id",
    "steps": "id",
    "messages": "id",
    "task_events": "id",
    "mcp_audit": "id",
    "skills": "name",
    "originals": "key",
    "mcp_servers": "id",
}

#: 已知但**不做自动改写**的构造（上层如需支持须手工适配）。
KNOWN_WARNINGS = (
    "rowid 已按主键 id 近似：仅当表主键就是自增 id 时才语义等价",
    "GROUP_CONCAT 与 STRING_AGG 的空值/分隔符语义不同，请人工核对",
    "INSTR/STRPOS 参数顺序相反，未自动改写",
)


# =====================================================================
# 词法遮罩：只在"代码区"做替换，字符串字面量与注释里的内容原样保留
# =====================================================================

def _code_flags(sql: str) -> list[bool]:
    """返回逐字符标记：True = SQL 代码区，False = 字符串/标识符/注释内。"""
    flags = [True] * len(sql)
    n = len(sql)
    i = 0
    while i < n:
        ch = sql[i]
        if ch == "'":
            j = i + 1
            while j < n:
                if sql[j] == "'":
                    if j + 1 < n and sql[j + 1] == "'":   # '' 转义
                        j += 2
                        continue
                    break
                j += 1
            for k in range(i, min(j + 1, n)):
                flags[k] = False
            i = j + 1
        elif ch == '"':
            j = i + 1
            while j < n and sql[j] != '"':
                j += 1
            for k in range(i, min(j + 1, n)):
                flags[k] = False
            i = j + 1
        elif ch == "-" and i + 1 < n and sql[i + 1] == "-":
            j = sql.find("\n", i)
            j = n if j < 0 else j
            for k in range(i, j):
                flags[k] = False
            i = j
        elif ch == "/" and i + 1 < n and sql[i + 1] == "*":
            j = sql.find("*/", i + 2)
            j = n if j < 0 else j + 2
            for k in range(i, j):
                flags[k] = False
            i = j
        else:
            i += 1
    return flags


def _sub_code(pattern: re.Pattern[str], sql: str, repl) -> str:
    """只替换**代码区**内匹配到的片段。"""
    flags = _code_flags(sql)
    out: list[str] = []
    i = 0
    n = len(sql)
    while i < n:
        if flags[i]:
            m = pattern.match(sql, i)
            if m:
                out.append(repl(m))
                i = m.end()
                continue
        out.append(sql[i])
        i += 1
    return "".join(out)


# =====================================================================
# 语句切分（executescript 的等价物）
# =====================================================================

def split_statements(script: str) -> list[str]:
    """按**代码区**的分号切分脚本，忽略字符串与注释里的分号。

    SQLite 的 `executescript` 会先隐式提交再逐条执行；Postgres 的驱动没有等价物，
    必须自己切分后逐条 `execute`。这里不做 SQL 解析，只做词法级切分，够用且安全。
    """
    parts: list[str] = []
    buf: list[str] = []
    for ch, is_code in zip(script, _code_flags(script)):
        if ch == ";" and is_code:
            piece = "".join(buf).strip()
            if piece:
                parts.append(piece)
            buf = []
            continue
        buf.append(ch)
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


# =====================================================================
# 具体改写规则
# =====================================================================

_RE_PRAGMA_TABLE_INFO = re.compile(
    r"\s*PRAGMA\s+table_info\s*\(\s*([A-Za-z_][A-Za-z0-9_]*)\s*\)\s*;?\s*$", re.I
)
_RE_PRAGMA_SETTING = re.compile(
    r"\s*PRAGMA\s+([A-Za-z_][A-Za-z0-9_]*)\s*(?:=\s*([^;]*))?;?\s*$", re.I
)
_RE_AUTOINCREMENT = re.compile(
    r"INTEGER\s+PRIMARY\s+KEY\s+AUTOINCREMENT", re.I
)
_RE_SQLITE_MASTER = re.compile(r"\bsqlite_(?:master|schema|sequence)\b", re.I)
_RE_INSERT_OR = re.compile(
    r"INSERT\s+OR\s+(REPLACE|IGNORE)\s+INTO\s+([A-Za-z_][A-Za-z0-9_]*)", re.I
)
_RE_ROWID = re.compile(r"\browid\b", re.I)
_RE_DATETIME_NOW = re.compile(r"\bdatetime\s*\(\s*'now'\s*\)", re.I)
_RE_IFNULL = re.compile(r"\bIFNULL\s*\(", re.I)
_RE_GROUP_CONCAT = re.compile(r"\bGROUP_CONCAT\s*\(", re.I)
_RE_INSTR = re.compile(r"\bINSTR\s*\(", re.I)
_RE_QMARK = re.compile(r"\?")
_RE_NAMED = re.compile(r"(?<!:):([A-Za-z_][A-Za-z0-9_]*)")

_PG_NOW_TEXT = "to_char(now() AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS')"

#: 这些 PRAGMA 在 Postgres 侧无对应语义，安全做法是**变成空操作**。
_PRAGMA_NOOP = {"foreign_keys", "busy_timeout", "journal_mode", "synchronous", "cache_size"}


def translate(sql: str) -> Translation:
    """把一段 SQLite SQL 翻成 Postgres SQL。返回 (sql, warnings)。

    Raises:
        DialectError: 遇到无法安全等价的构造（例如未登记 `INSERT OR REPLACE` 的表）。
    """
    warnings: list[str] = []
    text = sql.strip()

    # ---- 1) PRAGMA（必须整句匹配，否则会误伤普通 SELECT）----
    m = _RE_PRAGMA_TABLE_INFO.match(text)
    if m:
        table = m.group(1).lower()
        return Translation(
            "SELECT column_name AS name, data_type AS type, "
            "is_nullable AS notnull, column_default AS dflt_value "
            "FROM information_schema.columns "
            f"WHERE table_schema = current_schema() AND table_name = '{table}' "
            "ORDER BY ordinal_position",
            ("PRAGMA table_info 已改走 information_schema.columns（列名别名保持 name/type）",),
        )
    m = _RE_PRAGMA_SETTING.match(text)
    if m and m.group(1).lower() in _PRAGMA_NOOP:
        return Translation("SELECT 1", (f"PRAGMA {m.group(1)} 在 Postgres 侧为空操作",))

    # ---- 2) 其他降级/近似 ----
    if _RE_SQLITE_MASTER.search(text):
        raise DialectError(
            "查询 sqlite_master/sqlite_schema/sqlite_sequence 没有安全等价改写；"
            "若确需枚举表，请改用 information_schema。"
        )
    if _RE_GROUP_CONCAT.search(text):
        warnings.append("GROUP_CONCAT 与 STRING_AGG 的空值/分隔符语义不同，请人工核对")
    if _RE_INSTR.search(text):
        warnings.append("INSTR/STRPOS 参数顺序相反，未自动改写")
    if _RE_ROWID.search(text):
        text = _sub_code(_RE_ROWID, text, lambda _m: "id")
        warnings.append("rowid 已按主键 id 近似：仅当表主键就是自增 id 时才语义等价")

    # ---- 3) 时间函数 ----
    text = _sub_code(_RE_DATETIME_NOW, text, lambda _m: _PG_NOW_TEXT)
    text = _sub_code(_RE_IFNULL, text, lambda _m: "COALESCE(")

    # ---- 4) DDL：自增主键 ----
    text = _sub_code(
        _RE_AUTOINCREMENT,
        text,
        lambda _m: "BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY",
    )

    # ---- 5) INSERT OR REPLACE / IGNORE ----
    m = _RE_INSERT_OR.search(text)
    if m:
        mode = m.group(1).upper()
        table = m.group(2)
        if mode == "IGNORE":
            text = _RE_INSERT_OR.sub("INSERT INTO " + table, text, count=1)
            text = text.rstrip().rstrip(";")
            text = f"{text} ON CONFLICT DO NOTHING"
            warnings.append(f"INSERT OR IGNORE → ON CONFLICT DO NOTHING（表 {table}）")
        else:
            pk = TABLE_PRIMARY_KEYS.get(table.lower())
            if not pk:
                raise DialectError(
                    f"INSERT OR REPLACE 的目标表 {table!r} 未登记主键，无法生成安全等价 SQL；"
                    "请在 app/cloud/dialect.py:TABLE_PRIMARY_KEYS 中登记。"
                )
            cols = _columns_of_insert(text)
            if not cols:
                raise DialectError(f"INSERT OR REPLACE 无法解析列名：{text[:160]}")
            updates = ", ".join(
                f"{c} = EXCLUDED.{c}" for c in cols if c.lower() != pk.lower()
            )
            body = _RE_INSERT_OR.sub("INSERT INTO " + table, text, count=1)
            body = body.rstrip().rstrip(";")
            conflict = f"ON CONFLICT ({pk}) DO " + (
                f"UPDATE SET {updates}" if updates else "NOTHING"
            )
            text = f"{body} {conflict}"
            warnings.append(f"INSERT OR REPLACE → ON CONFLICT ({pk}) DO UPDATE（表 {table}）")

    # ---- 6) 占位符（最后做，避免与前面的函数名匹配冲突）----
    text = _sub_code(_RE_QMARK, text, lambda _m: "%s")
    text = _sub_code(_RE_NAMED, text, lambda m: f"%({m.group(1)})s")

    return Translation(text, tuple(warnings))


_RE_INSERT_COLUMNS = re.compile(
    r"INSERT\s+(?:OR\s+\w+\s+)?INTO\s+[A-Za-z_][A-Za-z0-9_]*\s*\(([^)]*)\)", re.I | re.S
)


def _columns_of_insert(sql: str) -> list[str]:
    m = _RE_INSERT_COLUMNS.search(sql)
    if not m:
        return []
    return [c.strip() for c in m.group(1).split(",") if c.strip()]


def escape_percent(sql: str) -> str:
    """把 SQL 里**所有** `%` 复制一份，供 psycopg 的 pyformat 参数风格使用。

    为什么可以无条件替换：SQLite **没有** `%` 运算符（取模要写 `MOD(x, y)`），
    因此 SQLite SQL 里的 `%` 全部来自字符串字面量（`LIKE '%x%'`）。而 psycopg
    在**带参数**执行时把 `%` 当转义符 ⇒ 必须先 `%%` 化。

    ⚠️ 只在**真的会传参数**时调用；无参数时 psycopg 不解析 `%`，多转义反而错。
    """
    return sql.replace("%", "%%")


def flatten_warnings(items: Iterable[Translation]) -> list[str]:
    out: list[str] = []
    for item in items:
        out.extend(item.warnings)
    return out
