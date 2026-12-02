"""持久化三 Port（阶段 2 冻结接口，只实现本地后端）。

依据《阶段0-D》第三、四章与《阶段0-B》D3 裁决：
  · `StateStore`  —— P0 关系数据（对话、Skill、授权、审计）；
  · `BlobStore`   —— P0 二进制原件（用户上传的知识库文件）；
  · `DerivedStore`—— P1 可重建派生物（索引类大文件）。
业务模块今后只经这三个入口访问数据；**本阶段不切换既有 4 处 `sqlite3.connect`**
（那属于阶段 4 的收口），新增代码一律走这里。

云端与本地的关系（写在代码里，避免以后有人"顺手"改成云端）
------------------------------------------------------
`requirements.txt` 明示"不含 Docker、FastAPI/HTTP 层、Redis、向量数据库"，
数据库只用标准库 `sqlite3`。D3 已裁决：**阶段 1–3 零新增依赖**，Postgres 与
对象存储的供应商选型推迟到阶段 4。因此：

  · 本文件**只实现本地后端**（SQLite + 本地目录）；
  · 云端实现属于阶段 4 的既定交付物，**不是**阶段 2 的遗漏；
  · 谁要在这里 import `psycopg`/`boto3`，就是在推翻 D3。

连接策略（为什么每次操作都开关连接）
--------------------------------
Streamlit 每个浏览器标签是一个独立 ScriptRunner 线程，而 `sqlite3` 的连接
**不保证跨线程安全**。共享一个长连接需要处处加锁，代价与出错率都高于
"每次操作开关一次连接"（SQLite 打开文件 ≈ 几十微秒，比一次 `mkdir` 还便宜）。
需要多条语句原子生效时用 :meth:`LocalStateStore.transaction`，它在事务期间
**独占一条连接**，语义清晰且不会与其它线程互踩。

刻意**不使用 WAL**：与 `store.py:188` 同一理由 —— 备份/分享机制按整份文件
拷贝处理数据库，WAL 下会漏掉尚未 checkpoint 的已提交事务。
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import tempfile
import threading
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from typing import Any, Iterator, Mapping, Protocol, runtime_checkable

import config
from app.utils.safe_paths import safe_join

#: `scoped()` 语句里的 owner 占位符（见 `_ScopedStateStore._bind`）。
OWNER_PLACEHOLDER = "{owner}"

#: 合法表名（标识符不能用参数绑定，只能白名单校验）。
_TABLE_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _safe_table_name(table: str) -> str:
    """表名白名单校验。

    表名无法用参数绑定（SQLite 不支持标识符占位），只能在这里把关；
    少了这一步，``insert_owned("x; DROP TABLE ...")`` 就是一条注入路径。
    这不是"防君子"的检查：表名在插入路径上是拼接进 SQL 的字符串。
    """
    text = (table or "").strip()
    if not _TABLE_NAME_RE.match(text):
        raise ValueError(f"非法表名：{table!r}")
    return text

#: 事务内同一连接允许短暂并发吗？不允许 —— 连接本身不跨线程共享。
_SQLITE_TIMEOUT = 10.0


# =====================================================================
# Port 定义（接口冻结：阶段 4 的云端实现必须满足同一组方法）
# =====================================================================

@runtime_checkable
class StateStore(Protocol):
    """P0 关系数据。"""

    backend: str

    def execute(self, sql: str, params: tuple | dict = ()) -> int: ...
    def executemany(self, sql: str, rows: list[tuple]) -> None: ...
    def query(self, sql: str, params: tuple | dict = ()) -> list[tuple]: ...
    def one(self, sql: str, params: tuple | dict = ()) -> tuple | None: ...
    # --- P3 追加（不改变上面 6 个方法的语义；本地与云端实现共用同一组契约测试）---
    # 为什么必须追加这三个：`store.py` 的主库调用点用到 sqlite3 的
    # `execute().fetchall()`（要列名）、`Cursor.lastrowid`、`Connection.executescript`。
    # 不把这三种能力提到 Port 上，`store.py` 就只能继续绑死 SQLite。
    def rows(self, sql: str, params: tuple | dict = ()) -> tuple[list[str], list[tuple]]: ...
    def insert(self, sql: str, params: tuple | dict = ()) -> int: ...
    def script(self, script_sql: str) -> None: ...
    def ping(self) -> str: ...
    def transaction(self): ...
    def scoped(self, owner_id: str) -> "StateStore": ...


@runtime_checkable
class BlobStore(Protocol):
    """P0 二进制原件（内容哈希为键，天然幂等去重）。"""

    def put(self, key: str, data: bytes, *, content_type: str | None = None) -> str: ...
    def get(self, key: str) -> bytes: ...
    def exists(self, key: str) -> bool: ...
    def delete(self, key: str) -> None: ...


@runtime_checkable
class DerivedStore(Protocol):
    """P1 可重建派生物（丢了能重建，重建要花时间和额度）。"""

    def put(self, name: str, path_or_bytes) -> str: ...
    def get(self, name: str) -> bytes: ...
    def drop_all(self) -> None: ...


# =====================================================================
# StateStore · 本地 SQLite
# =====================================================================

class LocalStateStore:
    """SQLite 实现。连接按操作开关；`transaction()` 期间独占一条连接。"""

    backend = "local-sqlite"

    def __init__(self, db_path: str | Path, *, conn: sqlite3.Connection | None = None):
        self.db_path = Path(db_path)
        # conn 非空 = 处于事务中，生命周期由 transaction() 负责。
        self._conn = conn

    # ---- 连接 ----

    def _open(self) -> sqlite3.Connection:
        try:
            config.ensure_dir(self.db_path.parent)
        except OSError:
            pass
        try:
            conn = sqlite3.connect(self.db_path, timeout=_SQLITE_TIMEOUT)
        except sqlite3.OperationalError:
            # 目录在运行期被删（ensure_dir 记忆化后不会再建）⇒ 真建一次再连。
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(self.db_path, timeout=_SQLITE_TIMEOUT)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 10000")
        return conn

    def _run(self, sql: str, params, mode: str):
        own = self._conn is None
        conn = self._open() if own else self._conn
        try:
            cur = conn.execute(sql, params)
            if mode == "all":
                result = [tuple(row) for row in cur.fetchall()]
            elif mode == "one":
                row = cur.fetchone()
                result = tuple(row) if row is not None else None
            else:
                result = int(cur.rowcount)
            if own:
                conn.commit()
            return result
        except Exception:
            if own:
                conn.rollback()
            raise
        finally:
            if own:
                conn.close()

    # ---- Port 方法 ----

    def execute(self, sql: str, params: tuple | dict = ()) -> int:
        return self._run(sql, params, "count")

    def executemany(self, sql: str, rows: list[tuple]) -> None:
        own = self._conn is None
        conn = self._open() if own else self._conn
        try:
            conn.executemany(sql, rows)
            if own:
                conn.commit()
        except Exception:
            if own:
                conn.rollback()
            raise
        finally:
            if own:
                conn.close()

    def query(self, sql: str, params: tuple | dict = ()) -> list[tuple]:
        return self._run(sql, params, "all")

    def one(self, sql: str, params: tuple | dict = ()) -> tuple | None:
        return self._run(sql, params, "one")

    # ---- 追加方法（P3）：sqlite3 三个原生能力的 Port 化等价物 ----

    def rows(self, sql: str, params: tuple | dict = ()) -> tuple[list[str], list[tuple]]:
        own = self._conn is None
        conn = self._open() if own else self._conn
        try:
            cur = conn.execute(sql, params)
            names = [d[0] for d in (cur.description or [])]
            result = [tuple(row) for row in cur.fetchall()]
            if own:
                conn.commit()
            return names, result
        except Exception:
            if own:
                conn.rollback()
            raise
        finally:
            if own:
                conn.close()

    def insert(self, sql: str, params: tuple | dict = ()) -> int:
        own = self._conn is None
        conn = self._open() if own else self._conn
        try:
            cur = conn.execute(sql, params)
            new_id = int(cur.lastrowid or 0)
            if own:
                conn.commit()
            return new_id
        except Exception:
            if own:
                conn.rollback()
            raise
        finally:
            if own:
                conn.close()

    def script(self, script_sql: str) -> None:
        own = self._conn is None
        conn = self._open() if own else self._conn
        try:
            conn.executescript(script_sql)
            if own:
                conn.commit()
        except Exception:
            if own:
                conn.rollback()
            raise
        finally:
            if own:
                conn.close()

    def ping(self) -> str:
        self._run("SELECT 1", (), "one")
        return f"sqlite:{self.db_path}"

    @contextmanager
    def transaction(self) -> Iterator["LocalStateStore"]:
        """同一连接内的一组写入：全部成功才提交，任一异常整组回滚。"""
        if self._conn is not None:
            # 已在事务里 ⇒ 复用（不嵌套新连接，否则内层提交会提前落盘）
            yield self
            return
        conn = self._open()
        try:
            tx = LocalStateStore(self.db_path, conn=conn)
            yield tx
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def scoped(self, owner_id: str) -> "StateStore":
        if not (owner_id or "").strip():
            raise ValueError("owner_id 不能为空：空归属会让过滤条件形同虚设")
        return _ScopedStateStore(self, owner_id.strip())


class _ScopedStateStore:
    """强制带 owner 过滤的视图。

    语句**必须**含 ``{owner}`` 占位符，例如::

        scoped.query("SELECT id FROM skills WHERE {owner} AND enabled = 1")

    它会被替换成 ``owner_id = :owner``，并把当前 owner 绑到 ``:owner`` 上。

    为什么用占位符而不是解析 SQL 自动注入：解析任意 SQL 去判断"该不该加
    owner 条件"是这类守卫里最容易出错的做法（子查询、别名、`INSERT ... SELECT`
    都可能被漏判），而漏判的后果是**越权读到别人的数据**。占位符把不变式
    变成"源码里看得见的一行"，漏写就直接报错（fail closed）。

    参数约定：占位符用的是 sqlite 的**命名参数**，故 scoped 语句的参数请用
    ``dict``（``{"id": ...}``）；传空元组也可以，传非空元组会直接报错，
    避免"位置参数与命名参数混用"这种静默错位。
    """

    def __init__(self, base: "StateStore", owner_id: str):
        self._base = base
        self.owner_id = owner_id

    @property
    def backend(self) -> str:
        # 归属视图是**包装**而不是独立后端：如实暴露底层后端（云端为 postgres），
        # 否则健康页会把"云端 + owner 过滤"显示成 local，误导运维判断。
        return f"{getattr(self._base, 'backend', 'local')}#scoped"

    def _bind(self, sql: str, params) -> tuple[str, dict]:
        if OWNER_PLACEHOLDER not in sql:
            raise ValueError(
                "scoped 语句必须含 {owner} 占位符（否则等于没有归属过滤）："
                f"{sql[:120]}"
            )
        bound: dict[str, Any] = {"owner": self.owner_id}
        if isinstance(params, Mapping):
            bound.update(params)
        elif params:
            raise ValueError("scoped 语句请用命名参数（dict），不要用位置参数")
        return sql.replace(OWNER_PLACEHOLDER, "owner_id = :owner"), bound

    def execute(self, sql: str, params: tuple | dict = ()) -> int:
        prepared, bound = self._bind(sql, params)
        return self._base.execute(prepared, bound)

    def insert_owned(self, table: str, values: Mapping[str, Any]) -> int:
        """以**当前归属**插入一行（阶段 2A′ · 写入路径守卫）。

        为什么必须单独给一个方法：``{owner}`` 占位符在 ``INSERT ... VALUES`` 里无解
        （替换后是 ``owner_id = :owner``，不是合法的值表达式），于是调用方只能
        自己拼 ``owner_id`` —— 那正是"外部值混进来"的入口。这里改成由服务端
        **强制**写入当前归属：调用方连传 owner 的机会都没有，传了不一致的值直接拒绝。

        与 :meth:`execute` 的分工：
          · 读 / UPDATE / DELETE → ``execute``（必须带 ``{owner}``，条件里就有归属）；
          · INSERT → 本方法（归属由服务端填，不接受外部指定）。
        """
        payload = dict(values)
        given = payload.get("owner_id")
        if given is not None and given != self.owner_id:
            raise PermissionError(
                f"insert_owned 拒绝写入他人归属：收到 {given!r}，当前 {self.owner_id!r}"
            )
        payload["owner_id"] = self.owner_id
        columns = ", ".join(payload.keys())
        placeholders = ", ".join(f":{key}" for key in payload.keys())
        sql = f"INSERT INTO {_safe_table_name(table)} ({columns}) VALUES ({placeholders})"
        return self._base.execute(sql, payload)

    def executemany(self, sql: str, rows: list[tuple]) -> None:
        raise ValueError("scoped 视图不支持 executemany：请逐条 execute 以逐个校验归属")

    def query(self, sql: str, params: tuple | dict = ()) -> list[tuple]:
        prepared, bound = self._bind(sql, params)
        return self._base.query(prepared, bound)

    def one(self, sql: str, params: tuple | dict = ()) -> tuple | None:
        prepared, bound = self._bind(sql, params)
        return self._base.one(prepared, bound)

    def rows(self, sql: str, params: tuple | dict = ()) -> tuple[list[str], list[tuple]]:
        prepared, bound = self._bind(sql, params)
        return self._base.rows(prepared, bound)

    def insert(self, sql: str, params: tuple | dict = ()) -> int:
        # 刻意不提供：裸 INSERT 会绕过归属强制。写入口只有 insert_owned。
        raise ValueError("scoped 视图不支持裸 insert：请用 insert_owned（归属由服务端填）")

    def script(self, script_sql: str) -> None:
        # 脚本里没有 {owner} 可绑：归属由发起方在 DDL/DML 里显式带上，
        # 这里不做替换（否则会静默改写任意脚本，比"不支持"危险得多）。
        raise ValueError("scoped 视图不支持 script：请用基座 store 执行建表脚本")

    def ping(self) -> str:
        return self._base.ping()

    def transaction(self):
        return self._base.transaction()

    def scoped(self, owner_id: str) -> "StateStore":
        if owner_id.strip() != self.owner_id:
            raise ValueError("不能再切换到别的归属：scoped 视图不可改变归属")
        return self


# =====================================================================
# BlobStore · 本地目录（内容哈希为键）
# =====================================================================

#: 内容哈希键的文件名形态：32 位十六进制 + 可选扩展名。
_CONTENT_ADDRESSED = re.compile(r"^[0-9a-f]{32}(\.[A-Za-z0-9]+)?$")


def blob_key(owner_id: str, data: bytes, ext: str = "") -> str:
    """按《阶段0-D》的 Key 规范生成键：``kb/{owner_id}/{sha256[:32]}.{ext}``。

    用**内容哈希**而不是文件名，解决两件事：
      · 幂等去重 —— 同一份内容重复上传只会占用一份存储对象（Q1 裁决）；
      · 同名不同内容 —— 两个不同的哈希键并存，不会互相覆盖。

    ⚠️ 注意与**索引去重**的区别：索引侧仍按**文件名**去重（``app/kb.py:603``
    的 ``prepare_append``），本阶段刻意不动它 —— 改去重键等于改检索结果。

    ⚠️ 扩展名一律**转小写**（阶段 5 · 5-1）：Windows 的路径比较不区分大小写，
    Linux 区分。若照抄上传文件里的大小写，同一份内容传 ``a.PDF`` 与 ``a.pdf``
    在 Windows 上合成一个对象、在 Linux 上却是两个 —— "同样两次操作、两个平台
    两种结果"是最难查的一类差异（本地永远复现不出来）。键里只留小写，键的
    字节形态就与平台无关了。
    """
    suffix = ext if ext.startswith(".") or not ext else "." + ext
    suffix = re.sub(r"[^A-Za-z0-9.]", "", suffix).lower()[:10]
    digest = sha256(data).hexdigest()[:32]
    return f"kb/{owner_id.strip()}/{digest}{suffix}"


class LocalBlobStore:
    """本地目录实现。写入经临时文件 + ``os.replace`` 原子替换。"""

    backend = "local-dir"

    def __init__(self, root: str | Path):
        self.root = Path(root)

    def path_for(self, key: str) -> Path:
        """键 → 绝对路径。越界（``..``/绝对路径/盘符）即 ``ValueError``。"""
        return safe_join(self.root, key)

    def put(self, key: str, data: bytes, *, content_type: str | None = None) -> str:
        target = self.path_for(key)
        # 内容哈希键：同键即同内容（SHA256），故已存在就不必重写 —— 这正是
        # "相同内容复用存储对象"。非内容键不适用（同名可能不同内容）。
        if _CONTENT_ADDRESSED.match(target.name) and target.exists():
            return key
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(
            f"{target.name}.tmp{os.getpid()}_{threading.get_ident()}"
        )
        try:
            tmp.write_bytes(data)
            os.replace(tmp, target)      # 原子：读者永远看不到半个文件
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass
        return key

    def get(self, key: str) -> bytes:
        return self.path_for(key).read_bytes()

    def exists(self, key: str) -> bool:
        return self.path_for(key).is_file()

    def delete(self, key: str) -> None:
        try:
            self.path_for(key).unlink()
        except FileNotFoundError:
            pass


# =====================================================================
# DerivedStore · 本地目录（P1 可重建派生物）
# =====================================================================

_MANIFEST_NAME = "_manifest.json"


class LocalDerivedStore:
    """本地目录实现。受管文件名记在 ``_manifest.json``，`drop_all()` 只删清单内文件。

    为什么要有清单：派生目录里将来会与"权威原件"共存（例如同一 data 目录下
    既有 `derived/` 又有 `blobs/`）。`drop_all()` 若无脑 `rmtree`，一次误调用
    就能把 P0 原件一起删掉。清单把"我能删什么"变成可审计的事实。
    """

    backend = "local-dir"

    def __init__(self, root: str | Path):
        self.root = Path(root)

    # ---- 清单 ----

    def _manifest_path(self) -> Path:
        return self.root / _MANIFEST_NAME

    def _load_manifest(self) -> dict:
        try:
            return json.loads(self._manifest_path().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"names": []}

    def _save_manifest(self, manifest: dict) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        target = self._manifest_path()
        tmp = target.with_name(target.name + f".tmp{threading.get_ident()}")
        tmp.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, target)

    # ---- Port 方法 ----

    def put(self, name: str, path_or_bytes) -> str:
        target = safe_join(self.root, name)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(
            f"{target.name}.tmp{os.getpid()}_{threading.get_ident()}"
        )
        try:
            if isinstance(path_or_bytes, (bytes, bytearray)):
                tmp.write_bytes(bytes(path_or_bytes))
            else:
                with open(path_or_bytes, "rb") as src, open(tmp, "wb") as dst:
                    while True:
                        chunk = src.read(1 << 20)
                        if not chunk:
                            break
                        dst.write(chunk)
            os.replace(tmp, target)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass
        manifest = self._load_manifest()
        names = set(manifest.get("names") or [])
        names.add(str(name).replace("\\", "/"))
        manifest["names"] = sorted(names)
        self._save_manifest(manifest)
        return name

    def get(self, name: str) -> bytes:
        return safe_join(self.root, name).read_bytes()

    def drop_all(self) -> None:
        """只删清单登记过的文件（绝不整目录删除）。"""
        manifest = self._load_manifest()
        for name in manifest.get("names") or []:
            try:
                safe_join(self.root, name).unlink()
            except (FileNotFoundError, ValueError, OSError):
                continue
        self._save_manifest({"names": []})


# =====================================================================
# 后端选择与环境校验（阶段 4-1）
#
# 这一节解决的是**生产事故的典型形态**，不是"以后再说的抽象"：
#
#   ① 有人按文档把后端切成 `postgres` 但实现还没接 ⇒ 若不拦，
#      `_selected_backend()` 一放行，进程会**静默地用本地盘跑生产**；
#   ② 部署到临时卷（容器重启即清空 / Streamlit Cloud 的临时目录）
#      却不自知 ⇒ 用户第二天发现"资料全没了"，而日志里一个错都没有。
#
# 两者的共同点是**没有报错**。故这里一律 **fail closed**：
# 认不出的后端直接拒；生产环境下探测到临时卷也直接拒，且必须
# 显式设 `AHAU_ALLOW_VOLATILE_STORAGE=1` 才放行（显式放行 = 有据可查）。
#
# ⚠️ 如实标注能力边界：`is_volatile_path()` 是**路径启发式**（比对系统
# 临时目录前缀），它能拦住"最常见的那类事故"，但**不能证明**磁盘持久性
# （外部挂载点、网络盘它看不出来）。它不是"持久性保证"，只是"明显的坑不踩"。
# =====================================================================

#: 已批准的持久化后端。
#:
#: 阶段 0-B D3 曾裁决"Postgres 供应商暂缓选型"，故当时只批准 local。**P3 阶段
#: 该前置条件已满足**：交付形态确定为"Streamlit Cloud 公网体验版"，供应商选定
#: Supabase（Postgres + S3 兼容 Storage），云端三 Port 实现落在 `app/cloud/`。
#: 据此把 `postgres` 加入批准清单 —— 但批准 ≠ 放行：缺配置时依然 **fail closed**
#: （见 `_guard_storage`），且"生产 + 本地后端"这条拦截**不受影响**。
APPROVED_BACKENDS: tuple[str, ...] = ("local", "postgres")

_BACKEND_ALIASES = {
    "local": "local",
    "sqlite": "local",
    "local-sqlite": "local",
    # Supabase 就是托管 Postgres；`supabase` 作为别名而非独立后端，
    # 避免出现"两个名字 = 两套实现"的分叉。
    "postgres": "postgres",
    "postgresql": "postgres",
    "pg": "postgres",
    "supabase": "postgres",
}

#: 后端选择开关。
ENV_BACKEND = "AHAU_PERSIST_BACKEND"
#: 部署环境标记（`production`/`prod` 视为生产）。
ENV_DEPLOY = "AHAU_DEPLOY_ENV"
#: 显式放行"生产 + 临时卷"（明知故犯时必须写明理由，故做成显式开关）。
ENV_ALLOW_VOLATILE = "AHAU_ALLOW_VOLATILE_STORAGE"
#: 显式放行"生产 + 本地后端"（阶段 5 新增，**与上一个是两个不同的"明知故犯"**：
#: 一个说"我知道这块盘不持久"，另一个说"我知道这不是批准的外部存储"。
#: 合成一个开关会让报告里分不清当事人到底认了哪一条）。
ENV_ALLOW_LOCAL = "AHAU_ALLOW_LOCAL_IN_PRODUCTION"

_PRODUCTION_VALUES = ("production", "prod", "online")


class PersistenceConfigError(RuntimeError):
    """持久化配置不可用。

    **fail closed** 用：宁可让调用点立刻失败并说清原因，
    也不静默退回本地/临时存储（那会变成"跑得挺好、数据没了"）。
    """


def _truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in ("1", "true", "yes", "on")


def selected_backend() -> str:
    """当前生效的持久化后端。

    Raises:
        PersistenceConfigError: 环境变量给了一个**未获批准**的后端。
            刻意不"降级到 local 并打条日志"：生产环境里那条日志没人看。
    """
    raw = (os.environ.get(ENV_BACKEND) or "local").strip().lower()
    if raw not in _BACKEND_ALIASES:
        raise PersistenceConfigError(
            f"{ENV_BACKEND}={raw!r} 不是已批准的持久化后端。"
            f"已批准：{', '.join(APPROVED_BACKENDS)}"
            "（postgres 的别名：postgresql / pg / supabase）。"
            "本实现不会退回本地盘（那会让生产环境把数据悄悄写到临时卷上）。"
            "配置键与部署步骤见 docs/competition-readiness/DEPLOY_SECRETS.md。"
        )
    return _BACKEND_ALIASES[raw]


def is_production() -> bool:
    """是否处于生产部署环境。

    判据（阶段 5 收紧，**声明优先**）：

    1. 显式声明：``AHAU_DEPLOY_ENV`` 属于 ``production/prod/online`` ⇒ 生产；
       显式声明为 其它值（如 ``development``）⇒ **非生产**，即便跑在容器里
       （"声明优先"让本地/CI 想跑非生产形态时不必去骗探测器）；
    2. 未声明但探测到**容器/云运行环境** ⇒ 按生产对待。
       为什么：这正是最危险的形态 —— 有人把应用丢进容器就跑，容器本地盘
       不持久、而我们又"没被告知是生产"，于是没有任何一道闸会响。
       任务书 §"生产环境禁止静默回退到临时 SQLite 或本地对象目录"要拦的
       就是这种"没人宣称过、但数据真的会丢"的情况。
    """
    declared = (os.environ.get(ENV_DEPLOY) or "").strip().lower()
    if declared:
        return declared in _PRODUCTION_VALUES
    return in_container()


def _container_markers() -> tuple[str, ...]:
    """标准容器标志文件（不依赖任何**特定平台**的环境变量）。"""
    return ("/.dockerenv", "/run/.containerenv")


def in_container() -> bool:
    """是否运行在容器里（Docker/Podman/K8s 的通行标志）。

    ⚠️ 如实标注能力边界：本判据依据标准容器标志文件与 ``/proc/1/cgroup``，
    本机（Windows，无 Docker/WSL）**无法实测**，其分支逻辑由注入式单测覆盖
    （``tests/cloud_prod_test.py``）。生产上若探不到，仍可由
    ``AHAU_DEPLOY_ENV=production`` 显式声明兜住 —— 两道判据互为补充。
    """
    if os.name != "posix":
        return False
    for marker in _container_markers():
        try:
            if os.path.exists(marker):
                return True
        except OSError:
            continue
    try:
        text = Path("/proc/1/cgroup").read_text(errors="replace").lower()
    except OSError:
        return False
    return any(token in text for token in ("docker", "kubepods", "containerd", "podman"))


def container_ephemeral_reason(path: str | Path) -> str:
    """容器本地盘 ⇒ 返回原因；挂载进来的持久卷 ⇒ 空串。

    判据是**文件系统事实**而不是猜测：容器本地盘与根文件系统**同一个设备**
    （``st_dev`` 相同），而挂进去的持久卷是另一个设备。因此

      · 能拦住"Streamlit Cloud 默认形态"（数据写在容器本地盘，重建即清空）；
      · **不会**把"已经挂了持久卷"误判成易失 —— 守门人把该拦的放过去叫漏，
        把好的拦下来叫挡，两种错都要避免。
    """
    if os.name != "posix" or not in_container():
        return ""
    try:
        root_dev = os.stat("/").st_dev
        target_dev = os.stat(Path(path)).st_dev
    except OSError:
        return ""
    if target_dev != root_dev:
        return ""
    return "位于容器本地盘（与根文件系统同一设备；容器重建即清空）"


def deploy_environment() -> str:
    """部署形态标签（供健康页/报告如实展示）：``local`` / ``container``。

    ⚠️ 这是**形态**，不是"是否生产"（后者见 :func:`is_production`）：
    本地开发与 CI 都在 ``local``；容器里跑既可能是生产也可能是演练。
    """
    return "container" if in_container() else "local"


def volatile_reason(path: str | Path) -> str:
    """路径落在临时卷上时返回原因，否则返回空串（启发式，见本节开头标注）。"""
    try:
        target = Path(path).resolve()
    except (OSError, ValueError):
        return ""
    reason = container_ephemeral_reason(target)
    if reason:
        return reason
    roots: list[str] = []
    try:
        roots.append(tempfile.gettempdir())
    except (OSError, ValueError):
        pass
    for name in ("TEMP", "TMP", "TMPDIR"):
        value = os.environ.get(name)
        if value:
            roots.append(value)
    for root in roots:
        try:
            resolved = Path(root).resolve()
        except (OSError, ValueError):
            continue
        if target == resolved or resolved in target.parents:
            return f"位于系统临时目录 {resolved}"
    return ""


def local_backend_in_production_reason() -> str:
    """生产环境却用本地后端 ⇒ 返回原因（阶段 5 · 5-2），否则空串。

    为什么这条要单独存在、不能靠"临时卷探测"代替：**容器本地盘不是临时目录**。
    ``/home/appuser/.config/...`` 既不在 `/tmp` 下、也不是只读，路径探测对它
    无话可说 —— 但它照样"容器重建即清空"。换句话说，上一节拦的是"明显的坑"，
    这一条拦的是"生产环境根本没有用批准的外部存储"这个**配置事实**
    （任务书：所有持久状态必须落在阶段 4 批准并接入的外部数据库与对象存储）。
    """
    if not is_production():
        return ""
    if _truthy(os.environ.get(ENV_ALLOW_LOCAL)):
        return ""
    try:
        backend = selected_backend()
    except PersistenceConfigError:
        return ""                      # 后端本身不合法：由 selected_backend 的报错说清
    if backend != "local":
        return ""
    return (
        "生产环境必须使用已批准的外部数据库与对象存储，当前后端是 local"
        f"（数据落在 {config.data_dir()}，容器/实例重建即丢失）"
    )


def storage_environment() -> dict[str, Any]:
    """存储环境体检（**只读**，不抛异常；供界面/测试/报告使用）。

    返回字段：
        backend / deploy_env / is_production / data_dir / db_path
        volatile / volatile_reason / override / allowed / ok / message
    """
    import store as _store            # 延迟导入：见 get_state_store() 的说明

    db_path = Path(_store.db_path())
    data_dir = Path(config.data_dir())
    reason_db = volatile_reason(db_path.parent)
    reason_data = volatile_reason(data_dir)
    reason = reason_db or reason_data
    override = _truthy(os.environ.get(ENV_ALLOW_VOLATILE))
    production = is_production()
    try:
        backend = selected_backend()
    except PersistenceConfigError as exc:
        return {
            "backend": os.environ.get(ENV_BACKEND, ""),
            "deploy_env": os.environ.get(ENV_DEPLOY, ""),
            "is_production": production,
            "data_dir": str(data_dir),
            "db_path": str(db_path),
            "volatile": bool(reason),
            "volatile_reason": reason,
            "override": override,
            "allowed": False,
            "ok": False,
            "message": str(exc),
        }
    # 两条互不替代的拦截（阶段 5）：① 生产用了本地后端 ② 生产落在易失卷。
    backend_reason = local_backend_in_production_reason()
    blocked_volatile = bool(reason) and production and not override
    blocked_backend = bool(backend_reason)
    allowed = not (blocked_volatile or blocked_backend)
    blocked_by = [name for name, hit in
                  (("backend", blocked_backend), ("volatile", blocked_volatile)) if hit]
    if blocked_backend:
        message = (
            f"{backend_reason} ⇒ 已拒绝启动。"
            f"见《阶段4》报告 §H.4 的 D-1/D-2（外部存储供应商尚未裁决，"
            f"本实现不会假装已经接入）；若确为演练/临时演示，"
            f"显式设 {ENV_ALLOW_LOCAL}=1。"
        )
    elif blocked_volatile:
        message = (
            f"生产环境（{ENV_DEPLOY}={os.environ.get(ENV_DEPLOY, '')}）的存储位于临时卷："
            f"{reason} ⇒ 容器重启即丢数据，已拒绝启动。"
            f"要么改用持久卷，要么（明知故犯时）显式设 {ENV_ALLOW_VOLATILE}=1。"
        )
    elif reason:
        message = f"存储位于临时卷（{reason}）；非生产环境，仅提示。"
    else:
        message = ""
    return {
        "backend": backend,
        "deploy_env": os.environ.get(ENV_DEPLOY, ""),
        "environment": deploy_environment(),
        "is_production": production,
        "data_dir": str(data_dir),
        "db_path": str(db_path),
        "volatile": bool(reason),
        "volatile_reason": reason,
        "override": override,
        "local_override": _truthy(os.environ.get(ENV_ALLOW_LOCAL)),
        "backend_reason": backend_reason,
        "blocked_by": blocked_by,
        "allowed": allowed,
        "ok": allowed,
        "message": message,
    }


def assert_durable_storage(path: str | Path | None = None) -> None:
    """生产环境 ⇒ 必须"外部存储 + 持久路径"，否则拒绝（**fail closed**）。

    阶段 5 收紧：除了原有的"临时卷"判据，还要求**生产下不得使用本地后端**
    （容器本地盘既不是临时目录、也不是持久存储，用临时卷判据拦不住它）。

    Args:
        path: 要校验的路径；缺省校验"数据根目录"。
    """
    if not is_production():
        return
    backend_reason = local_backend_in_production_reason()
    if backend_reason:
        raise PersistenceConfigError(
            f"{backend_reason}。外部存储尚未接入（阻塞 D-1/D-2），"
            f"本实现选择**拒绝提供服务**而不是静默把生产数据写到容器本地盘；"
            f"演练时若确需如此，请显式设 {ENV_ALLOW_LOCAL}=1（会记入报告）。"
        )
    probed = Path(path) if path is not None else Path(config.data_dir())
    reason = volatile_reason(probed)
    if not reason or _truthy(os.environ.get(ENV_ALLOW_VOLATILE)):
        return
    raise PersistenceConfigError(
        f"生产环境（{ENV_DEPLOY}）下存储路径不可持久：{probed} {reason}。"
        f"容器/实例重启后用户数据会丢失，故拒绝提供服务；"
        f"若确为有意为之，请显式设 {ENV_ALLOW_VOLATILE}=1（会记入报告）。"
    )


def uses_external_backend() -> bool:
    """当前是否在用**外部**（非本地盘）后端。

    给 `store._connect()` 判断"要不要走 Port 适配层"用。刻意直接问
    `selected_backend()`（而不是缓存），因为测试会在运行时改环境变量。
    """
    return selected_backend() != "local"


def cloud_missing_keys() -> list[str]:
    """云端后端缺哪些**配置键**（只出键名，绝不出值）。"""
    from app.cloud import config as cloud_config    # 延迟导入：本机不装 SDK 也能 import

    return cloud_config.missing_pg_keys() + cloud_config.missing_s3_keys()


def _guard_storage(path: str | Path) -> None:
    """工厂统一入口守卫。

    两条**互不替代**的拦截：
      · 本地后端 ⇒ 沿用"生产 + 易失路径"的 fail closed（原有行为，逐字不变）；
      · 外部后端 ⇒ 校验**配置齐全**（缺键即拒绝）。外部存储没有"落没落在临时卷"
        这一问题（数据根本不写本地盘），因此不对它套用路径判据 —— 那不是收紧，
        而是把一条无关的判据硬套上去，只会产生"看起来拦住了、其实拦错了"的假信号。
    """
    backend = selected_backend()
    if backend == "postgres":
        missing = cloud_missing_keys()
        if missing:
            raise PersistenceConfigError(
                "已选择外部后端 postgres，但配置不全，缺少键："
                + "、".join(missing)
                + "。本实现**拒绝回退到本地盘**（那会把生产数据写到容器临时卷上）。"
                "请在部署环境的 Secrets 中补齐后重启；"
                "配置键清单见 docs/competition-readiness/DEPLOY_SECRETS.md。"
            )
        return
    assert_durable_storage(path)


# =====================================================================
# 工厂（进程内单例）
# =====================================================================

_state_store: LocalStateStore | None = None
_blob_store: LocalBlobStore | None = None
_derived_store: LocalDerivedStore | None = None


def get_state_store() -> LocalStateStore:
    """P0 关系数据（历史库：与 `store.db_path()` **同源**）。

    ⚠️ 为什么要向 `store` 取路径（2B 前置修复）：历史库的**唯一切换开关是
    `DB_PATH`**（`store.db_path()` 读它；`tests/app_test.py`、`tests/persistence_test.py`
    与新增的 `tests/skill_test.py` 都靠它换库）。此前这里写死 `config.db_file()`，
    会同时造成两个后果：

    1. **分裂**：设了 `DB_PATH` 后，会话落在 A 库、而 Skill 等新数据落在 B 库；
    2. **测试污染生产库**：用 `DB_PATH` 隔离了历史库的测试，仍会往真实
       `data/history.db` **写**（2B 的 Skill 启停正是写入路径）—— 这是红线。

    延迟导入 `store` 是为了不让 `import persistence` 顺带触发 `store` 的
    旧库迁移副作用（`store` 模块级会 `_migrate_legacy_db`）。
    """
    global _state_store
    if _state_store is None:
        if uses_external_backend():
            _guard_storage(config.data_dir())
            from app.cloud import build_state_store   # 延迟导入：本机不必装 psycopg

            _state_store = build_state_store()
        else:
            import store as _store          # 延迟导入：见 docstring 末段
            path = _store.db_path()
            _guard_storage(Path(path).parent)      # 4-1：后端/持久性 fail closed
            _state_store = LocalStateStore(path)
    return _state_store


def get_blob_store() -> LocalBlobStore:
    """P0 二进制原件（`data_dir()/blobs`）。"""
    global _blob_store
    if _blob_store is None:
        if uses_external_backend():
            _guard_storage(config.data_dir())
            from app.cloud import build_blob_store

            _blob_store = build_blob_store()
        else:
            root = config.data_dir() / "blobs"
            _guard_storage(config.data_dir())      # 4-1：后端/持久性 fail closed
            _blob_store = LocalBlobStore(root)
    return _blob_store


def get_derived_store() -> LocalDerivedStore:
    """P1 派生物（`data_dir()/derived`）。"""
    global _derived_store
    if _derived_store is None:
        if uses_external_backend():
            _guard_storage(config.data_dir())
            from app.cloud import build_derived_store

            _derived_store = build_derived_store()
        else:
            root = config.data_dir() / "derived"
            _guard_storage(config.data_dir())      # 4-1：后端/持久性 fail closed
            _derived_store = LocalDerivedStore(root)
    return _derived_store


def reset_singletons() -> None:
    """测试用：清掉单例（让下一处调用按当前配置重建）。"""
    global _state_store, _blob_store, _derived_store
    _state_store = _blob_store = _derived_store = None
