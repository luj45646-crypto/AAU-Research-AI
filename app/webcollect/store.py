# -*- coding: utf-8 -*-
"""采集任务状态持久化（规格书第八节："任务状态须持久化，不能只依赖 session_state"）。

设计取舍（**只满足断点续采的最小状态记录**）
------------------------------------------
规格书第八节明确写着"**不增加复杂后台管理体系**"。所以这里刻意**不做**：
- 不做通用任务队列 / 调度器 / 进度事件总线；
- 不做独立进程 / 后台线程常驻；
- 不引入 ORM，直接用 ``sqlite3`` + 三条表。

只做三件事，对应三个必须跨"页面刷新/进程重启"存活的集合：

===================  ==========================================================
``task``             一次采集任务的身份、参数快照、真实计数、停止原因
``visited_page``     已访问过的网页（断点续采时**不再重访**）
``found_file``       已发现的文件（含状态、SHA-256、来源溯源、导入结果）
===================  ==========================================================

⚠️ 落库位置
-----------
默认落在 ``config.data_dir()/webcollect.db`` —— **用户数据目录**，
与正式知识库的 ``index/`` 同处，但**是独立文件**。
"采集状态"与"知识库内容"必须物理分开：采集状态是可丢弃的过程记录，
知识库内容是不可再生的资产。混在一起会让"清空采集状态"变成一件危险的事。
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import config

# ---------------------------------------------------------------- 状态常量

#: 任务状态。
TASK_PENDING = "pending"        # 已创建，尚未开始
TASK_SCANNING = "scanning"      # 正在发现
TASK_READY = "ready"            # 扫描完成，等待人工确认
TASK_IMPORTING = "importing"    # 正在导入
TASK_DONE = "done"              # 全部完成
TASK_STOPPED = "stopped"        # 被风控/用户/异常停止（可恢复）
TASK_FAILED = "failed"

#: 文件状态（一条 ``found_file`` 的生命周期）。
FILE_DISCOVERED = "discovered"  # 已发现，未下载
FILE_DOWNLOADED = "downloaded"  # 已下载并校验通过，待导入
FILE_IMPORTED = "imported"      # 已成功进入知识库
FILE_DUPLICATE = "duplicate"    # 内容重复（任务内 / 跨任务 / 已在库）
FILE_UNSUPPORTED = "unsupported"  # 类型/格式不支持（含"出于安全不采集"，如实标注）
FILE_FAILED = "failed"          # 下载或导入失败
#: ⚠️ 预留状态，**当前没有任何写入点**。"用户未勾选"不落库：勾选集合就是
#: 导入调用传入的 ``urls``，未选中的部分是算出来的（见 ``pipeline.import_selected``）。
#: 保留常量是为了让"未选中"在结果结构里有名字，且**避免与 UNSUPPORTED 混用** ——
#: 真实站点实测踩过这个坑：学校官网首页的 ``ipcheck*.jsp`` 被记成"未选中"，
#: 读者会误以为是自己没勾，而真实原因是"脚本类文件根本不采集"。
#: 安全边界的表现必须叫"不支持"。
FILE_SKIPPED = "skipped"        # 用户未勾选（仅出现在导入结果，不落库）
FILE_STALE = "stale"            # 库里已有，但内容已变化（待更新）

#: 需要**明确区分**的"已在库"判据来源（供界面如实展示"为什么判为重复"）。
DUP_SOURCE_TASK = "task"        # 本次任务内（同一次扫描里的另一条 URL）
DUP_SOURCE_HISTORY = "history"  # 历史采集任务（同一采集库里导入过）
DUP_SOURCE_KB = "kb"            # 正式知识库里已有同名文件

_SCHEMA = """
CREATE TABLE IF NOT EXISTS task (
    task_id       TEXT PRIMARY KEY,
    entry_url     TEXT NOT NULL,
    scope_json    TEXT NOT NULL DEFAULT '{}',
    policy_json   TEXT NOT NULL DEFAULT '{}',
    status        TEXT NOT NULL DEFAULT 'pending',
    stop_reason   TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    pages_visited INTEGER NOT NULL DEFAULT 0,
    pages_failed  INTEGER NOT NULL DEFAULT 0,
    files_found   INTEGER NOT NULL DEFAULT 0,
    files_downloaded INTEGER NOT NULL DEFAULT 0,
    files_imported   INTEGER NOT NULL DEFAULT 0,
    files_duplicate  INTEGER NOT NULL DEFAULT 0,
    files_failed     INTEGER NOT NULL DEFAULT 0,
    bytes_downloaded INTEGER NOT NULL DEFAULT 0,
    note          TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS visited_page (
    task_id    TEXT NOT NULL,
    url        TEXT NOT NULL,
    -- kind 区分"内容页"与"sitemap/robots 这类辅助请求"。
    -- 界面要展示**真实**的"已访问页数"（规格书第三条），
    -- 把 sitemap 也算进去会让数字虚高、与用户看到的清单对不上。
    kind       TEXT NOT NULL DEFAULT 'page',
    status     TEXT NOT NULL DEFAULT '',
    http_status INTEGER,
    ok         INTEGER NOT NULL DEFAULT 0,
    message    TEXT NOT NULL DEFAULT '',
    title      TEXT NOT NULL DEFAULT '',
    at         TEXT NOT NULL,
    PRIMARY KEY (task_id, url)
);

CREATE TABLE IF NOT EXISTS found_file (
    task_id     TEXT NOT NULL,
    url         TEXT NOT NULL,
    filename    TEXT NOT NULL DEFAULT '',
    ext         TEXT NOT NULL DEFAULT '',
    from_page   TEXT NOT NULL DEFAULT '',
    size_bytes  INTEGER,
    content_type TEXT NOT NULL DEFAULT '',
    status      TEXT NOT NULL DEFAULT 'discovered',
    sha256      TEXT NOT NULL DEFAULT '',
    dup_of      TEXT NOT NULL DEFAULT '',
    dup_source  TEXT NOT NULL DEFAULT '',
    doc_id      TEXT NOT NULL DEFAULT '',
    chunks      INTEGER NOT NULL DEFAULT 0,
    import_message TEXT NOT NULL DEFAULT '',
    temp_path   TEXT NOT NULL DEFAULT '',
    etag        TEXT NOT NULL DEFAULT '',
    last_modified TEXT NOT NULL DEFAULT '',
    at          TEXT NOT NULL,
    PRIMARY KEY (task_id, url)
);

CREATE INDEX IF NOT EXISTS idx_found_sha ON found_file (sha256);
CREATE INDEX IF NOT EXISTS idx_found_status ON found_file (task_id, status);
"""


#: 覆盖采集状态库位置的环境变量（与项目既有 ``DB_PATH`` 覆盖风格一致）。
#: 存在的理由：界面测试（``tests/app_test.py``）只隔离了历史库 ``DB_PATH``，
#: 若不隔离本库，一次"只是打开页面"的测试就会在**真实数据目录**里新建
#: ``webcollect.db`` —— 交付库必须干净，测试不得往生产目录写任何东西。
ENV_DB_PATH = "WEBC_DB_PATH"


def default_db_path() -> Path:
    """采集状态库的默认位置（可被 ``WEBC_DB_PATH`` 覆盖，测试用）。"""
    override = os.environ.get(ENV_DB_PATH, "").strip()
    if override:
        return Path(override)
    return config.data_dir() / "webcollect.db"


def now() -> str:
    return datetime.now().astimezone().replace(microsecond=0).isoformat()


def new_task_id() -> str:
    """任务标识。

    用"时间戳 + 短随机"而不是纯序号：任务标识会出现在 ``temp/`` 目录名、
    日志与界面 URL 里，纯序号在多进程/多标签页下容易撞车，而撞车的后果是
    **两个任务的临时文件互相踩**。
    """
    return f"wc{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"


class StoreError(RuntimeError):
    """采集状态库操作失败。"""


class CollectorStore:
    """采集任务的持久化状态（**可用内存库做测试**）。

    ``path`` 传 ``":memory:"`` 即内存库 —— 测试必须用它，绝不碰用户正式状态库。
    """

    def __init__(self, path: str | Path | None = None):
        self.path = str(path if path is not None else default_db_path())
        self._memory = self.path == ":memory:"
        #: 内存库必须**长期持有同一个连接**，否则每次 connect 都是新库。
        self._shared: sqlite3.Connection | None = None
        if self._memory:
            self._shared = self._connect()
        self._init_schema()

    # ---- 连接 ----

    def _connect(self) -> sqlite3.Connection:
        if self._shared is not None:
            return self._shared
        p = Path(self.path)
        p.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(p), timeout=15.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA busy_timeout=15000")
        except sqlite3.DatabaseError:
            pass
        return conn

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            conn.executescript(_SCHEMA)
            conn.commit()
        except sqlite3.DatabaseError as exc:
            raise StoreError(f"初始化采集状态库失败：{exc}") from exc

    def close(self) -> None:
        if self._shared is not None:
            try:
                self._shared.close()
            except sqlite3.DatabaseError:
                pass
            self._shared = None

    def __enter__(self) -> "CollectorStore":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # ---- 任务 ----

    def create_task(self, entry_url: str, *, scope: dict | None = None,
                    policy: dict | None = None, task_id: str | None = None) -> str:
        tid = task_id or new_task_id()
        ts = now()
        conn = self._connect()
        with conn:
            conn.execute(
                "INSERT OR REPLACE INTO task (task_id, entry_url, scope_json,"
                " policy_json, status, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?)",
                (tid, entry_url, json.dumps(scope or {}, ensure_ascii=False),
                 json.dumps(policy or {}, ensure_ascii=False),
                 TASK_PENDING, ts, ts))
        return tid

    def get_task(self, task_id: str) -> dict | None:
        conn = self._connect()
        row = conn.execute("SELECT * FROM task WHERE task_id=?",
                           (task_id,)).fetchone()
        if row is None:
            return None
        d = dict(row)
        for k in ("scope_json", "policy_json"):
            try:
                d[k[:-5]] = json.loads(d.pop(k) or "{}")
            except (ValueError, TypeError):
                d[k[:-5]] = {}
        return d

    def list_tasks(self, *, limit: int = 20) -> list[dict]:
        conn = self._connect()
        rows = conn.execute(
            "SELECT task_id, entry_url, status, created_at, updated_at,"
            " pages_visited, files_found, files_imported, stop_reason"
            " FROM task ORDER BY created_at DESC LIMIT ?", (int(limit),)).fetchall()
        return [dict(r) for r in rows]

    def latest_unfinished(self) -> dict | None:
        """最近一个**未完成**的任务（供"刷新后恢复现场"）。"""
        conn = self._connect()
        row = conn.execute(
            "SELECT * FROM task WHERE status IN (?,?,?)"
            " ORDER BY created_at DESC LIMIT 1",
            (TASK_SCANNING, TASK_READY, TASK_IMPORTING)).fetchone()
        return dict(row) if row else None

    def update_task(self, task_id: str, **fields) -> None:
        """更新任务字段（**只允许白名单列**，避免拼出意外的 SQL）。"""
        allowed = {
            "status", "stop_reason", "pages_visited", "pages_failed",
            "files_found", "files_downloaded", "files_imported",
            "files_duplicate", "files_failed", "bytes_downloaded", "note",
        }
        sets, vals = [], []
        for k, v in fields.items():
            if k not in allowed:
                continue
            sets.append(f"{k}=?")
            vals.append(v)
        if not sets:
            return
        sets.append("updated_at=?")
        vals.append(now())
        vals.append(task_id)
        conn = self._connect()
        with conn:
            conn.execute(f"UPDATE task SET {', '.join(sets)} WHERE task_id=?",
                         tuple(vals))

    def update_task_scope(self, task_id: str, scope: dict) -> None:
        """**只**更新 ``scope_json`` 一列（供归属登记使用）。

        为什么要单独一个方法而不是加进 :meth:`update_task` 的白名单：
        ``update_task`` 的白名单是"扫描进度类"数值列，混入 JSON 列会让
        那条 SQL 的类型语义变脏；而本方法语义单一（整体替换 scope 结构），
        调用方也只有"登记归属会话"一处。

        ⚠️ 归属写在**已有的** ``scope_json`` 列里（新键 ``owner_sid``），
        **没有改表结构**（``store.py`` 表结构属项目红线）：
        既有消费方只读 ``entry_host`` / ``bases`` / ``text`` 等键，
        多一个键对它们完全透明。历史行该键缺失 → 视为"无归属"，
        由界面层判为"不显示"（偏安全）。
        """
        conn = self._connect()
        with conn:
            conn.execute(
                "UPDATE task SET scope_json=?, updated_at=? WHERE task_id=?",
                (json.dumps(scope or {}, ensure_ascii=False), now(), task_id),
            )

    def bump_task(self, task_id: str, **deltas) -> None:
        """把计数**累加**（并发/多轮扫描下比"读改写"更稳，不会丢计数）。"""
        allowed = {"pages_visited", "pages_failed", "files_found",
                   "files_downloaded", "files_imported", "files_duplicate",
                   "files_failed", "bytes_downloaded"}
        sets, vals = [], []
        for k, v in deltas.items():
            if k not in allowed or not v:
                continue
            sets.append(f"{k}={k}+?")
            vals.append(int(v))
        if not sets:
            return
        sets.append("updated_at=?")
        vals.append(now())
        vals.append(task_id)
        conn = self._connect()
        with conn:
            conn.execute(f"UPDATE task SET {', '.join(sets)} WHERE task_id=?",
                         tuple(vals))

    def recount_task(self, task_id: str) -> dict:
        """按实际明细**重算**任务计数（界面显示的真实来源）。

        为什么不直接用累加值：界面要展示"发现 / 成功下载 / 成功导入 / 重复
        跳过 / 失败数及原因"（规格书第三条第 5 点），这些数字必须与清单**逐条
        对得上**。累加值在一次重试或重复点击后可能虚高，故以明细为准。
        """
        conn = self._connect()
        rows = conn.execute(
            "SELECT status, COUNT(*) AS n, COALESCE(SUM(size_bytes),0) AS sz"
            " FROM found_file WHERE task_id=? GROUP BY status", (task_id,)).fetchall()
        by = {r["status"]: int(r["n"]) for r in rows}
        total_bytes = sum(int(r["sz"] or 0) for r in rows)
        # ⚠️ 只统计 kind='page' 的：sitemap/robots 是辅助请求，不是"访问的网页"。
        # 把它们算进去会让界面数字虚高，与清单对不上（规格书第三条要求真实状态）。
        pages = conn.execute(
            "SELECT COUNT(*) AS n FROM visited_page"
            " WHERE task_id=? AND kind='page'",
            (task_id,)).fetchone()
        pages_failed = conn.execute(
            "SELECT COUNT(*) AS n FROM visited_page"
            " WHERE task_id=? AND kind='page' AND ok=0",
            (task_id,)).fetchone()
        out = {
            "files_found": sum(by.values()),
            "files_downloaded": by.get(FILE_DOWNLOADED, 0)
                                + by.get(FILE_IMPORTED, 0) + by.get(FILE_STALE, 0),
            "files_imported": by.get(FILE_IMPORTED, 0),
            "files_duplicate": by.get(FILE_DUPLICATE, 0),
            "files_unsupported": by.get(FILE_UNSUPPORTED, 0),
            "files_failed": by.get(FILE_FAILED, 0),
            "files_skipped": by.get(FILE_SKIPPED, 0),
            "pages_visited": int(pages["n"] if pages else 0),
            "pages_failed": int(pages_failed["n"] if pages_failed else 0),
            "bytes_downloaded": total_bytes,
            "by_status": by,
        }
        self.update_task(task_id, **{k: v for k, v in out.items()
                                     if k not in ("by_status", "files_unsupported",
                                                  "files_skipped")})
        return out

    # ---- 网页 ----

    def is_page_visited(self, task_id: str, url: str) -> bool:
        conn = self._connect()
        row = conn.execute(
            "SELECT 1 FROM visited_page WHERE task_id=? AND url=?",
            (task_id, url)).fetchone()
        return row is not None

    def mark_page(self, task_id: str, url: str, *, status: str, ok: bool,
                  http_status: int | None = None, message: str = "",
                  title: str = "", kind: str = "page") -> None:
        conn = self._connect()
        with conn:
            conn.execute(
                "INSERT OR REPLACE INTO visited_page"
                " (task_id, url, kind, status, http_status, ok, message, title, at)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (task_id, url, kind, status, http_status, 1 if ok else 0,
                 message[:500], title[:300], now()))

    def visited_pages(self, task_id: str, *, kind: str | None = "page") -> list[dict]:
        """已访问记录。``kind=None`` 取全部（含 sitemap 等辅助请求）。"""
        conn = self._connect()
        if kind is None:
            return [dict(r) for r in conn.execute(
                "SELECT * FROM visited_page WHERE task_id=? ORDER BY at",
                (task_id,)).fetchall()]
        return [dict(r) for r in conn.execute(
            "SELECT * FROM visited_page WHERE task_id=? AND kind=? ORDER BY at",
            (task_id, kind)).fetchall()]

    # ---- 文件 ----

    def upsert_file(self, task_id: str, url: str, **fields) -> None:
        """写入/更新一条文件记录（**不覆盖未提供的字段**）。

        "不覆盖未提供字段"很重要：发现阶段只登记 URL 与来源页，
        下载阶段再补 size/sha256 —— 如果这里用整行 REPLACE，
        后一次写入会把前一次发现到的 ``from_page`` 抹掉，溯源就断了。
        """
        conn = self._connect()
        row = conn.execute(
            "SELECT * FROM found_file WHERE task_id=? AND url=?",
            (task_id, url)).fetchone()
        cols = {"filename", "ext", "from_page", "size_bytes", "content_type",
                "status", "sha256", "dup_of", "dup_source", "doc_id", "chunks",
                "import_message", "temp_path", "etag", "last_modified"}
        if row is None:
            data = {k: v for k, v in fields.items() if k in cols}
            data.setdefault("status", FILE_DISCOVERED)
            # ⚠️ 只插入**非空**字段，让 schema 的 DEFAULT 生效：
            # 否则一次 "只给 sha256" 的调用会把 status 写成空字符串，
            # 使这条记录既不属于任何状态、也选不中、也统计不到。
            data = {k: v for k, v in data.items() if v is not None and v != ""}
            data.setdefault("status", FILE_DISCOVERED)
            keys = ["task_id", "url", "at"] + list(data.keys())
            vals = [task_id, url, now()] + list(data.values())
            with conn:
                conn.execute(
                    f"INSERT INTO found_file ({','.join(keys)})"
                    f" VALUES ({','.join('?' * len(keys))})", tuple(vals))
            return
        sets, vals = [], []
        for k, v in fields.items():
            if k in cols:
                sets.append(f"{k}=?")
                vals.append(v)
        if not sets:
            return
        sets.append("at=?")
        vals.append(now())
        vals.extend([task_id, url])
        with conn:
            conn.execute(f"UPDATE found_file SET {', '.join(sets)}"
                         " WHERE task_id=? AND url=?", tuple(vals))

    def get_file(self, task_id: str, url: str) -> dict | None:
        conn = self._connect()
        row = conn.execute(
            "SELECT * FROM found_file WHERE task_id=? AND url=?",
            (task_id, url)).fetchone()
        return dict(row) if row else None

    def list_files(self, task_id: str, *, status: str | None = None) -> list[dict]:
        conn = self._connect()
        if status:
            rows = conn.execute(
                "SELECT * FROM found_file WHERE task_id=? AND status=?"
                " ORDER BY ext, filename", (task_id, status)).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM found_file WHERE task_id=? ORDER BY ext, filename",
                (task_id,)).fetchall()
        return [dict(r) for r in rows]

    def find_by_sha(self, sha256: str, *, exclude_task: str | None = None,
                    within_task: str | None = None) -> list[dict]:
        """按内容指纹查找历史记录（跨任务去重用）。"""
        conn = self._connect()
        sql = ("SELECT task_id, url, filename, status, doc_id FROM found_file"
               " WHERE sha256=? AND sha256<>''")
        vals: list = [sha256]
        if within_task:
            sql += " AND task_id=?"
            vals.append(within_task)
        if exclude_task:
            sql += " AND task_id<>?"
            vals.append(exclude_task)
        sql += " AND status IN (?,?)"
        vals.extend([FILE_IMPORTED, FILE_DOWNLOADED])
        return [dict(r) for r in conn.execute(sql, tuple(vals)).fetchall()]

    def imported_filenames(self) -> set[str]:
        """**历史采集已导入**的文件名集合（供"是否已在库"提示）。

        ⚠️ 这只是**提示性**判据，权威判据是 :func:`app.kb.indexed_files`
        （正式索引里的真实文件名）。两者都要看：前者说明"是我们采集来的"，
        后者说明"此刻真的在库里"（可能已被用户从库里移除）。
        """
        conn = self._connect()
        rows = conn.execute(
            "SELECT DISTINCT filename FROM found_file WHERE status=?",
            (FILE_IMPORTED,)).fetchall()
        return {str(r["filename"]) for r in rows if r["filename"]}

    def delete_task(self, task_id: str) -> None:
        """删除一个任务及其明细（**不动知识库，不动临时文件**）。"""
        conn = self._connect()
        with conn:
            conn.execute("DELETE FROM found_file WHERE task_id=?", (task_id,))
            conn.execute("DELETE FROM visited_page WHERE task_id=?", (task_id,))
            conn.execute("DELETE FROM task WHERE task_id=?", (task_id,))

    def stats(self) -> dict:
        """库级统计（供界面显示与诊断）。"""
        conn = self._connect()
        t = conn.execute("SELECT COUNT(*) AS n FROM task").fetchone()
        f = conn.execute("SELECT COUNT(*) AS n FROM found_file").fetchone()
        p = conn.execute("SELECT COUNT(*) AS n FROM visited_page").fetchone()
        return {"tasks": int(t["n"]), "files": int(f["n"]),
                "pages": int(p["n"]), "path": self.path}


@dataclass
class FileRow:
    """界面用的文件清单行（**从库里读出来，再由界面渲染**）。

    单独定义它而不是直接传 dict：界面要显示"是否已在库""重复原因"
    "能不能导入"这类**派生字段**，把这些计算固定在一处，界面就不会
    各算各的（此前项目里出现过"显示 0、实际很多"这类口径不一致的缺陷）。
    """

    url: str
    filename: str
    ext: str
    from_page: str
    size_bytes: int | None
    status: str
    sha256: str = ""
    dup_of: str = ""
    dup_source: str = ""
    doc_id: str = ""
    chunks: int = 0
    import_message: str = ""
    content_type: str = ""
    extra: dict = field(default_factory=dict)

    @property
    def selectable(self) -> bool:
        """能否被勾选导入（已在库/重复/不支持的默认不勾）。"""
        return self.status in (FILE_DISCOVERED, FILE_DOWNLOADED,
                               FILE_STALE, FILE_FAILED)

    @property
    def in_kb(self) -> bool:
        return self.status in (FILE_IMPORTED, FILE_DUPLICATE) and bool(
            self.doc_id or self.dup_source == DUP_SOURCE_KB)

    def status_text(self) -> str:
        """中文状态文案（界面直接用，不在界面里堆 if-else）。"""
        return {
            FILE_DISCOVERED: "待下载",
            FILE_DOWNLOADED: "已下载 · 待导入",
            FILE_IMPORTED: "已导入知识库",
            FILE_DUPLICATE: "重复 · 已跳过",
            FILE_UNSUPPORTED: "类型不支持",
            FILE_FAILED: "失败",
            FILE_SKIPPED: "未选中",
            FILE_STALE: "内容已变化",
        }.get(self.status, self.status)


__all__ = [
    "TASK_PENDING", "TASK_SCANNING", "TASK_READY", "TASK_IMPORTING",
    "TASK_DONE", "TASK_STOPPED", "TASK_FAILED",
    "FILE_DISCOVERED", "FILE_DOWNLOADED", "FILE_IMPORTED", "FILE_DUPLICATE",
    "FILE_UNSUPPORTED", "FILE_FAILED", "FILE_SKIPPED", "FILE_STALE",
    "DUP_SOURCE_TASK", "DUP_SOURCE_HISTORY", "DUP_SOURCE_KB",
    "CollectorStore", "StoreError", "FileRow", "default_db_path", "new_task_id",
    "now",
]
