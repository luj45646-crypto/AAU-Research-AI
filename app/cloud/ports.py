"""`store.py` 的 DB-API 适配层：把 `StateStore` 伪装成 `sqlite3.Connection`。

为什么要这一层
--------------
`store.py` 是会话/任务/消息/事件的**主库**，26 处调用点全是::

    with _connect() as conn:
        conn.execute("... ? ...", (a, b))
        conn.executescript(_SCHEMA)
        cur.lastrowid
        for row in conn.execute("PRAGMA table_info(tasks)"): row["name"]

它**没有**走三 Port 抽象。若云端只实现 Port 而不动它，就会出现"Skill 在云端、
会话还在容器本地盘"的分裂 —— 刷新即丢历史，正是任务书要拦的形态。

两个方案里选了后者：
  ① 把 26 处调用点逐条改写成 Port 方法 —— 改动面大、回归风险高；
  ② 保持调用点一行不改，只在 `_connect()` 这一处**换成适配器** —— 单点、可回滚。

本模块是 ② 的适配器：它把 sqlite3 用到的那一小撮行为（`execute/executemany/
executescript/lastrowid/行按列名取值`）映射到 `StateStore` 的方法上。

⚠️ 刻意**只**实现 sqlite3 在本项目里**确实用到**的子集，不追求 DB-API 完整兼容。
"""
from __future__ import annotations

from typing import Any, Iterable, Sequence

__all__ = ["Row", "PortCursor", "PortConnection"]


class Row:
    """同时支持 `row["col"]` 与 `row[0]` 的行对象（对齐 `sqlite3.Row`）。"""

    __slots__ = ("_names", "_values", "_index")

    def __init__(self, names: Sequence[str], values: Sequence[Any]):
        self._names = tuple(names)
        self._values = tuple(values)
        self._index = {name: i for i, name in enumerate(self._names)}

    def __getitem__(self, key):
        if isinstance(key, str):
            try:
                return self._values[self._index[key]]
            except KeyError:
                raise IndexError(f"no such column: {key}") from None
        return self._values[key]

    def __iter__(self):
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)

    def keys(self) -> tuple[str, ...]:
        return self._names

    def __eq__(self, other: object) -> bool:
        if isinstance(other, Row):
            return self._values == other._values and self._names == other._names
        if isinstance(other, (tuple, list)):
            return self._values == tuple(other)
        return NotImplemented

    def __repr__(self) -> str:
        return f"Row({dict(zip(self._names, self._values))!r})"


class PortCursor:
    """`sqlite3.Cursor` 的最小子集。"""

    __slots__ = ("_rows", "rowcount", "lastrowid", "description", "_pos")

    def __init__(
        self,
        rows: Iterable[Row] = (),
        *,
        rowcount: int = -1,
        lastrowid: int | None = None,
        names: Sequence[str] = (),
    ):
        self._rows = list(rows)
        self.rowcount = rowcount
        self.lastrowid = lastrowid
        self.description = tuple((name, None, None, None, None, None, None) for name in names)
        self._pos = 0

    def fetchall(self) -> list[Row]:
        out = self._rows[self._pos:]
        self._pos = len(self._rows)
        return out

    def fetchone(self) -> Row | None:
        if self._pos >= len(self._rows):
            return None
        row = self._rows[self._pos]
        self._pos += 1
        return row

    def __iter__(self):
        while True:
            row = self.fetchone()
            if row is None:
                return
            yield row

    def close(self) -> None:
        self._rows = []


class PortConnection:
    """把 `StateStore` 当 `sqlite3.Connection` 用。

    事务语义刻意简单：**每次 execute 即提交**（与 `LocalStateStore` 的独立调用
    一致）。`commit()/rollback()` 保留为空操作，避免调用方以为有跨语句事务而写出
    错误假设 —— 需要真事务请用 `store.transaction()`。
    """

    def __init__(self, store):
        self._store = store

    # ---- sqlite3.Connection 子集 ----

    def execute(self, sql: str, params: Any = ()) -> PortCursor:
        head = sql.lstrip()[:6].upper()
        if head.startswith("INSERT"):
            new_id = self._store.insert(sql, params or ())
            return PortCursor(rowcount=1, lastrowid=new_id)
        names, rows = self._store.rows(sql, params or ())
        return PortCursor(
            (Row(names, values) for values in rows),
            rowcount=len(rows),
            names=names,
        )

    def executemany(self, sql: str, rows: list[tuple]) -> None:
        self._store.executemany(sql, list(rows))

    def executescript(self, script_sql: str) -> None:
        self._store.script(script_sql)

    def commit(self) -> None:      # autocommit 语义下为空操作
        return None

    def rollback(self) -> None:
        return None

    def close(self) -> None:
        return None

    def __enter__(self) -> "PortConnection":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        self.close()
        return False
