"""云端后端配置解析与**凭据脱敏**。

配置优先级复用 ``config.get``（进程环境变量 → 外置配置文件 → 项目 `.env` →
Streamlit secrets）。这样本地开发可以直接用 `.env`，云端只需在 Streamlit
secrets 里填同样的键名，代码一行不改。

⚠️ 本模块的两条红线：
  ① **绝不把凭据值写进任何返回值/异常文本**——错误信息里只允许出现"键名"；
  ② 连接串在日志/诊断里一律经 :func:`scrub` 处理，密码段替换为 ``***``。
     （``tests/cloud_prod_test.py`` 已有"错误文本出现凭据值即算失败"的口径，
       本模块的抬头函数与之同源。）
"""
from __future__ import annotations

import re

import config

__all__ = [
    "ENV_PG_DSN",
    "PG_DSN_ALIASES",
    "S3_ENDPOINT_KEYS",
    "pg_dsn",
    "s3_settings",
    "missing_pg_keys",
    "missing_s3_keys",
    "redact",
    "scrub",
    "settings_report",
]

#: 完整 DSN（首选）。
ENV_PG_DSN = "AHAU_PG_DSN"
#: 兼容写法：Supabase 控制台直接给出的连接串。
PG_DSN_ALIASES = ("AHAU_PG_DSN", "SUPABASE_DB_URL", "DATABASE_URL")

ENV_PG_HOST = "AHAU_PG_HOST"
ENV_PG_PORT = "AHAU_PG_PORT"
ENV_PG_DB = "AHAU_PG_DB"
ENV_PG_USER = "AHAU_PG_USER"
ENV_PG_PASSWORD = "AHAU_PG_PASSWORD"

S3_ENDPOINT_KEYS = ("AHAU_S3_ENDPOINT", "AHAU_S3_REGION", "AHAU_S3_BUCKET")
S3_CRED_KEYS = ("AHAU_S3_ACCESS_KEY", "AHAU_S3_SECRET_KEY")

_URL_PASSWORD = re.compile(r"(?P<scheme>[a-z0-9+]+://[^:/@\s]+):(?P<secret>[^@/\s]+)@", re.I)


def _get(name: str) -> str:
    try:
        return (config.get(name) or "").strip()
    except Exception:                                    # noqa: BLE001
        return ""


def redact(value: str) -> str:
    """把一个凭据值折叠成不可复原的短标记（保留长度量级，便于排查"填错没填"）。"""
    text = (value or "").strip()
    if not text:
        return ""
    if len(text) <= 4:
        return "***"
    return f"***({len(text)} 位)"


def scrub(text: str) -> str:
    """把文本里可能出现的凭据形态擦掉（DSN 密码段、已知密钥值）。

    为什么按"形态"擦而不是按"值"擦：异常文本可能来自驱动内部（把整条 DSN 原样
    回显），而我们未必能枚举出全部值。形态匹配（``scheme://user:pass@``）能兜住
    最常见也最危险的那一种。
    """
    out = _URL_PASSWORD.sub(
        lambda m: f"{m.group('scheme')}:***@", (text or "")
    )
    for name in (ENV_PG_PASSWORD, *S3_CRED_KEYS):
        value = _get(name)
        if value and len(value) >= 4:
            out = out.replace(value, "***")
    return out


def pg_dsn() -> str:
    """返回 Postgres 连接串；未配置时返回空串（由调用方决定是否报错）。"""
    for name in PG_DSN_ALIASES:
        value = _get(name)
        if value:
            return value
    host = _get(ENV_PG_HOST)
    if not host:
        return ""
    user = _get(ENV_PG_USER)
    password = _get(ENV_PG_PASSWORD)
    port = _get(ENV_PG_PORT) or "5432"
    db = _get(ENV_PG_DB) or "postgres"
    auth = ""
    if user:
        auth = f"{user}:{password}@" if password else f"{user}@"
    return f"postgresql://{auth}{host}:{port}/{db}"


def missing_pg_keys() -> list[str]:
    """返回缺失的**键名**（不返回值），供 fail closed 的报错文案使用。"""
    if any(_get(n) for n in PG_DSN_ALIASES):
        return []
    if not _get(ENV_PG_HOST):
        return [f"{ENV_PG_DSN}（或 {ENV_PG_HOST}/{ENV_PG_USER}/{ENV_PG_PASSWORD}）"]
    missing = [n for n in (ENV_PG_USER, ENV_PG_PASSWORD) if not _get(n)]
    return missing


def s3_settings() -> dict[str, str]:
    """对象存储（S3 兼容）配置。Supabase Storage 即 S3 兼容端点。"""
    return {
        "endpoint": _get("AHAU_S3_ENDPOINT"),
        "region": _get("AHAU_S3_REGION") or "us-east-1",
        "bucket": _get("AHAU_S3_BUCKET"),
        "access_key": _get("AHAU_S3_ACCESS_KEY"),
        "secret_key": _get("AHAU_S3_SECRET_KEY"),
    }


#: 内部字段名 → 真实配置键名。报错必须给**键名**（运维照着去填），
#: 给内部字段名（`endpoint`/`bucket`）等于没说清该配哪个键。
_S3_FIELD_TO_KEY = {
    "endpoint": "AHAU_S3_ENDPOINT",
    "bucket": "AHAU_S3_BUCKET",
    "access_key": "AHAU_S3_ACCESS_KEY",
    "secret_key": "AHAU_S3_SECRET_KEY",
}


def missing_s3_keys() -> list[str]:
    settings = s3_settings()
    return [
        _S3_FIELD_TO_KEY[field]
        for field in ("endpoint", "bucket", "access_key", "secret_key")
        if not settings.get(field)
    ]


def settings_report() -> dict[str, object]:
    """**只出键名与是否已配置**，绝不回流任何值。供 DEPLOY_CHECK / 健康页使用。"""
    pg_missing = missing_pg_keys()
    s3_missing = missing_s3_keys()
    return {
        "pg": {
            "configured": not pg_missing,
            "missing_keys": pg_missing,
            "dsn_present": bool(pg_dsn()),
        },
        "object_store": {
            "configured": not s3_missing,
            "missing_keys": s3_missing,
            "endpoint_present": bool(s3_settings().get("endpoint")),
            "bucket_present": bool(s3_settings().get("bucket")),
        },
    }
