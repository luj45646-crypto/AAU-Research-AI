"""云端三 Port 实现：Postgres StateStore + S3 兼容 BlobStore/DerivedStore。

设计约束（任务书 D1 / P3-1）
---------------------------
* **不改变** `persistence.StateStore/BlobStore/DerivedStore` 的既有语义，只做新增：
  - `StateStore` 追加 `rows()` / `insert()` / `script()` / `ping()` 四个方法
    （前三个是 sqlite3 `execute().fetchall() / lastrowid / executescript` 的等价物，
     第四个是健康检查；本地实现同样补齐，两者共享同一组契约测试）；
* 驱动**延迟导入**：`psycopg` / `boto3` 只在真正建连时 import。
  本机默认只跑本地后端，因此不装云端 SDK 也能通过全部测试；
* 凭据只出现在 :mod:`app.cloud.config` 解析出的连接参数里，异常文本一律经
  ``config.scrub`` 擦洗（`tests/cloud_prod_test.py` 的"文本泄凭据即失败"口径）。

⚠️ 如实标注能力边界：本机（Windows，无 Docker）**没有可用的 Postgres/对象存储**，
因此这三个实现的"联网行为"无法在本地实测。已实测的是：方言翻译、端口适配层、
配置与脱敏、工厂分派、守卫分支（同一个假后端跑同一组契约测试）。**真实连通性
由 `scripts/DEPLOY_CHECK.py` 在云端执行后才算验证。**
"""
from __future__ import annotations

import threading
from contextlib import contextmanager
from typing import Any, Iterator

from app.cloud import config as cloud_config
from app.cloud import dialect

#: 每个线程一条可复用的**自动提交**连接（说明见 `PostgresStateStore._acquire`）。
_THREAD_LOCAL = threading.local()

#: 形如"连接被服务端掐断"的异常：值得丢弃缓存连接重试一次。
_CONN_ERROR_NAMES = frozenset(
    {"OperationalError", "InterfaceError", "ConnectionException", "ConnectionTimeout"}
)
_CONN_ERROR_HINTS = (
    "server closed the connection",
    "connection already closed",
    "connection reset",
    "ssl connection has been closed",
    "terminating connection",
    "connection refused",
)


def _looks_like_conn_error(exc: BaseException) -> bool:
    if type(exc).__name__ in _CONN_ERROR_NAMES:
        return True
    text = str(exc).lower()
    return any(hint in text for hint in _CONN_ERROR_HINTS)

__all__ = [
    "CloudConfigError",
    "PostgresStateStore",
    "S3BlobStore",
    "S3DerivedStore",
    "require_psycopg",
    "require_boto3",
]


class CloudConfigError(RuntimeError):
    """云端后端不可用（缺依赖 / 缺配置 / 连不上）。文案必须**不含凭据值**。"""


def require_psycopg():
    try:
        import psycopg  # type: ignore
    except ImportError as exc:                       # pragma: no cover - 本机未安装
        raise CloudConfigError(
            "云端 Postgres 后端需要 psycopg（psycopg[binary]）。"
            "本机开发无需安装；请在部署环境执行 "
            "`pip install \"psycopg[binary]\"`（或加入部署依赖清单）。"
        ) from exc
    return psycopg


def require_boto3():
    try:
        import boto3  # type: ignore
    except ImportError as exc:                       # pragma: no cover - 本机未安装
        raise CloudConfigError(
            "对象存储后端需要 boto3（S3 兼容协议，Supabase Storage 亦适用）。"
            "本机开发无需安装；请在部署环境执行 `pip install boto3`。"
        ) from exc
    return boto3


# =====================================================================
# StateStore · PostgreSQL
# =====================================================================

class PostgresStateStore:
    """`StateStore` 的 Postgres 实现（驱动：psycopg 3）。

    与本地实现共用同一组语义：
      * 独立调用 = 一条自动提交的连接；
      * `transaction()` 期间独占一条非自动提交连接，异常整组回滚。
    """

    backend = "postgres"

    def __init__(self, dsn: str, *, conn: Any | None = None):
        if not dsn:
            raise CloudConfigError(
                "缺少 Postgres 连接配置：" + "、".join(cloud_config.missing_pg_keys())
            )
        self.dsn = dsn
        self._conn = conn
        self.warnings: list[str] = []

    # ---- 连接 ----
    #
    # 为什么要有线程内连接缓存：`store.py` 的每个对外函数都是「开连接 → 一两条 SQL
    # → 关连接」的形态，一页渲染要调 5–15 次；若每次真开一条 PG 连接，光三次握手
    # 就是几十毫秒（云数据库还有网络 RTT）。本地 SQLite 建连 ≈ 微秒级，所以那边
    # "每次开一个新连接"是合理的；Postgres 不是。故这里对**非事务**路径复用一条
    # 线程内连接，并在连接失效时**丢弃重连一次**（缓存连接变陈旧是必然会发生的事，
    # 不重试就会把"连接被服务端掐了"暴露成一次业务失败）。

    @staticmethod
    def _drop_cached() -> None:
        conn = getattr(_THREAD_LOCAL, "conn", None)
        if conn is not None:
            try:
                conn.close()
            except Exception:                        # noqa: BLE001
                pass
        _THREAD_LOCAL.conn = None
        _THREAD_LOCAL.dsn = None

    def _connect_fresh(self):
        psycopg = require_psycopg()
        try:
            return psycopg.connect(self.dsn, autocommit=True)
        except Exception as exc:                     # noqa: BLE001 - 擦了凭据再抛
            raise CloudConfigError(
                f"无法连接 Postgres：{cloud_config.scrub(str(exc))}"
            ) from None

    def _acquire(self):
        """取一条可用连接（事务中优先用事务连接）。"""
        if self._conn is not None:
            return self._conn
        cached = getattr(_THREAD_LOCAL, "conn", None)
        if cached is not None and getattr(_THREAD_LOCAL, "dsn", None) == self.dsn:
            if not getattr(cached, "closed", False):
                return cached
        self._drop_cached()
        conn = self._connect_fresh()
        _THREAD_LOCAL.conn = conn
        _THREAD_LOCAL.dsn = self.dsn
        return conn

    def _call(self, work):
        """在连接上执行 `work(conn)`；缓存连接失效时重连重试一次。"""
        try:
            return work(self._acquire())
        except Exception as exc:                     # noqa: BLE001
            if self._conn is None and _looks_like_conn_error(exc):
                self._drop_cached()
                return work(self._acquire())
            raise

    def _prepare(self, sql: str, params) -> str:
        # 带参数时先把字面量里的 % 双写（SQLite 无 % 运算符，见 dialect.escape_percent）
        raw = dialect.escape_percent(sql) if params else sql
        prepared, warnings = dialect.translate(raw)
        for item in warnings:
            if item not in self.warnings:
                self.warnings.append(item)
        return prepared

    def _run(self, sql: str, params, mode: str):
        def work(conn):
            with conn.cursor() as cur:
                cur.execute(self._prepare(sql, params), params or None)
                if mode == "all":
                    return [tuple(row) for row in cur.fetchall()]
                if mode == "one":
                    row = cur.fetchone()
                    return tuple(row) if row is not None else None
                if mode == "rows":
                    names = [d.name for d in (cur.description or [])]
                    return names, [tuple(row) for row in cur.fetchall()]
                return int(cur.rowcount)

        return self._call(work)

    # ---- Port 方法（与 LocalStateStore 同名同义）----

    def execute(self, sql: str, params: tuple | dict = ()) -> int:
        return self._run(sql, params, "count")

    def executemany(self, sql: str, rows: list[tuple]) -> None:
        prepared = self._prepare(sql, rows[0] if rows else ())

        def work(conn):
            with conn.cursor() as cur:
                cur.executemany(prepared, rows)

        return self._call(work)

    def query(self, sql: str, params: tuple | dict = ()) -> list[tuple]:
        return self._run(sql, params, "all")

    def one(self, sql: str, params: tuple | dict = ()) -> tuple | None:
        return self._run(sql, params, "one")

    # ---- 追加方法（P3 新增，本地实现同步补齐）----

    def rows(self, sql: str, params: tuple | dict = ()) -> tuple[list[str], list[tuple]]:
        """返回 (列名, 行)。给 `store.py` 的 DB-API 适配层用（`row["col"]` 需要列名）。"""
        return self._run(sql, params, "rows")

    def insert(self, sql: str, params: tuple | dict = ()) -> int:
        """执行 INSERT 并返回新行主键（`sqlite3.Cursor.lastrowid` 的等价物）。"""
        prepared = self._prepare(sql, params)
        if "returning" not in prepared.lower():
            prepared = prepared.rstrip().rstrip(";") + " RETURNING id"

        def work(conn):
            with conn.cursor() as cur:
                cur.execute(prepared, params or None)
                row = cur.fetchone()
                return int(row[0]) if row and row[0] is not None else 0

        return self._call(work)

    def script(self, script_sql: str) -> None:
        """逐条执行脚本（`sqlite3.Connection.executescript` 的等价物）。

        为什么不用驱动的多语句执行：它**不接受参数**且自成一事务语义，与 SQLite 的
        executescript 行为不同。这里显式切分后逐条执行，全部成功才算成功。
        """
        statements = [
            dialect.translate(statement)[0]
            for statement in dialect.split_statements(script_sql)
        ]

        def work(conn):
            with conn.cursor() as cur:
                for prepared in statements:
                    cur.execute(prepared)

        return self._call(work)

    def ping(self) -> str:
        """连通性自检（DEPLOY_CHECK 用）。返回可展示的简短描述。"""
        self._run("SELECT 1", (), "one")
        _names, rows = self.rows("SELECT current_database() AS db", ())
        db = rows[0][0] if rows else "?"
        return f"postgres:{db}"

    @contextmanager
    def transaction(self) -> Iterator["PostgresStateStore"]:
        if self._conn is not None:
            yield self
            return
        psycopg = require_psycopg()
        try:
            conn = psycopg.connect(self.dsn, autocommit=False)
        except Exception as exc:                     # noqa: BLE001
            raise CloudConfigError(
                f"无法连接 Postgres：{cloud_config.scrub(str(exc))}"
            ) from None
        try:
            yield PostgresStateStore(self.dsn, conn=conn)
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def scoped(self, owner_id: str) -> "Any":
        """归属视图：复用本地实现的同一套守卫（后端无关）。"""
        from persistence import _ScopedStateStore     # 延迟导入避免环

        if not (owner_id or "").strip():
            raise ValueError("owner_id 不能为空：空归属会让过滤条件形同虚设")
        return _ScopedStateStore(self, owner_id.strip())


# =====================================================================
# BlobStore / DerivedStore · S3 兼容对象存储
# =====================================================================

def _s3_client():
    settings = cloud_config.s3_settings()
    missing = cloud_config.missing_s3_keys()
    if missing:
        raise CloudConfigError("缺少对象存储配置键：" + "、".join(missing))
    boto3 = require_boto3()
    return boto3.client(
        "s3",
        endpoint_url=settings["endpoint"],
        region_name=settings["region"],
        aws_access_key_id=settings["access_key"],
        aws_secret_access_key=settings["secret_key"],
    )


class S3BlobStore:
    """P0 二进制原件：内容哈希为键 ⇒ 天然幂等去重（与本地语义一致）。

    键形态沿用 `persistence.blob_key()`：``kb/{owner}/{sha256[:32]}.{ext}``。
    """

    backend = "s3"

    def __init__(self, bucket_prefix: str = "blobs/"):
        self.prefix = bucket_prefix if bucket_prefix.endswith("/") else bucket_prefix + "/"

    def _key(self, key: str) -> str:
        return self.prefix + key.lstrip("/")

    def put(self, key: str, data: bytes, *, content_type: str | None = None) -> str:
        client = _s3_client()
        settings = cloud_config.s3_settings()
        extra = {"ContentType": content_type} if content_type else {}
        client.put_object(
            Bucket=settings["bucket"], Key=self._key(key), Body=data, **extra
        )
        return key

    def get(self, key: str) -> bytes:
        client = _s3_client()
        settings = cloud_config.s3_settings()
        try:
            obj = client.get_object(Bucket=settings["bucket"], Key=self._key(key))
        except Exception as exc:                     # noqa: BLE001
            raise FileNotFoundError(
                f"对象不存在：{key}（{cloud_config.scrub(str(exc))}）"
            ) from None
        return obj["Body"].read()

    def exists(self, key: str) -> bool:
        client = _s3_client()
        settings = cloud_config.s3_settings()
        try:
            client.head_object(Bucket=settings["bucket"], Key=self._key(key))
            return True
        except Exception:                            # noqa: BLE001
            return False

    def delete(self, key: str) -> None:
        client = _s3_client()
        settings = cloud_config.s3_settings()
        client.delete_object(Bucket=settings["bucket"], Key=self._key(key))

    def ping(self) -> str:
        client = _s3_client()
        settings = cloud_config.s3_settings()
        client.head_bucket(Bucket=settings["bucket"])
        return f"s3:{settings['bucket']}"


class S3DerivedStore:
    """P1 派生物：丢了能重建，但重建要花时间和额度 ⇒ 同样要落外部存储。

    与本地实现一致，`drop_all()` **只删本前缀下登记过的对象**，不做整桶删除。
    """

    backend = "s3"

    def __init__(self, bucket_prefix: str = "derived/"):
        self.prefix = bucket_prefix if bucket_prefix.endswith("/") else bucket_prefix + "/"

    def _key(self, name: str) -> str:
        return self.prefix + name.lstrip("/")

    def put(self, name: str, path_or_bytes) -> str:
        client = _s3_client()
        settings = cloud_config.s3_settings()
        if isinstance(path_or_bytes, (bytes, bytearray)):
            body: Any = bytes(path_or_bytes)
        else:
            with open(path_or_bytes, "rb") as fh:
                body = fh.read()
        client.put_object(Bucket=settings["bucket"], Key=self._key(name), Body=body)
        return name

    def get(self, name: str) -> bytes:
        client = _s3_client()
        settings = cloud_config.s3_settings()
        obj = client.get_object(Bucket=settings["bucket"], Key=self._key(name))
        return obj["Body"].read()

    def drop_all(self) -> None:
        client = _s3_client()
        settings = cloud_config.s3_settings()
        token = None
        while True:
            kwargs = {"Bucket": settings["bucket"], "Prefix": self.prefix}
            if token:
                kwargs["ContinuationToken"] = token
            page = client.list_objects_v2(**kwargs)
            keys = [{"Key": item["Key"]} for item in page.get("Contents", [])]
            if keys:
                client.delete_objects(Bucket=settings["bucket"], Delete={"Objects": keys})
            if not page.get("IsTruncated"):
                break
            token = page.get("NextContinuationToken")

    def ping(self) -> str:
        client = _s3_client()
        settings = cloud_config.s3_settings()
        client.head_bucket(Bucket=settings["bucket"])
        return f"s3-derived:{settings['bucket']}"
