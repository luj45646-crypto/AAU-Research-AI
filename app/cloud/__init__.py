"""云端持久化后端包（P3）。

对外只暴露三个工厂，具体实现按需延迟导入 —— 本机不装 `psycopg`/`boto3` 时，
`import app.cloud` 依然成立，只是调用工厂会给出"缺依赖/缺配置"的明确报错。

    from app.cloud import build_state_store, build_blob_store, build_derived_store

设计见 :mod:`app.cloud.stores` 抬头说明。
"""
from __future__ import annotations

from app.cloud import config as cloud_config
from app.cloud.stores import (
    CloudConfigError,
    PostgresStateStore,
    S3BlobStore,
    S3DerivedStore,
)

__all__ = [
    "CloudConfigError",
    "PostgresStateStore",
    "S3BlobStore",
    "S3DerivedStore",
    "build_state_store",
    "build_blob_store",
    "build_derived_store",
    "describe",
]


def build_state_store(dsn: str | None = None) -> PostgresStateStore:
    return PostgresStateStore(dsn or cloud_config.pg_dsn())


def build_blob_store() -> S3BlobStore:
    return S3BlobStore("blobs/")


def build_derived_store() -> S3DerivedStore:
    return S3DerivedStore("derived/")


def describe() -> dict:
    """配置体检（只出键名与布尔，不含任何凭据值）。"""
    return cloud_config.settings_report()
