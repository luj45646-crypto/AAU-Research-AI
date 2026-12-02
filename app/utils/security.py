"""API Key 鉴权。

安全约定：
1. 密钥只从系统环境变量 `AHAU_API_KEY` 读取，绝不硬编码、绝不打入日志、绝不回传客户端；
2. 使用 `hmac.compare_digest` 做常量时间比较，避免比较过程泄露密钥信息；
3. 服务端未配置密钥时“失败关闭”：直接拒绝工具接口，而不是放行；
4. 通过 FastAPI 的 `APIKeyHeader` 暴露安全方案，OpenAPI 中声明为 apiKey / header / X-API-Key，
   使 Dify 导入接口定义后能识别鉴权要求。
"""

from __future__ import annotations

import hmac
import logging
import os

from fastapi import Security
from fastapi.security import APIKeyHeader

from app.utils.errors import AUTH_NOT_CONFIGURED, UNAUTHORIZED, ToolError

logger = logging.getLogger(__name__)

API_KEY_ENV_VAR = "AHAU_API_KEY"
API_KEY_HEADER = "X-API-Key"

# auto_error=False：缺头时不抛 FastAPI 自带的 403，而是交给我们返回统一的 401 JSON。
_api_key_header = APIKeyHeader(
    name=API_KEY_HEADER,
    scheme_name=API_KEY_HEADER,
    description="由环境变量 AHAU_API_KEY 配置的服务访问密钥。",
    auto_error=False,
)


def configured_key() -> str | None:
    """读取并规整环境变量中的密钥；未配置或为空视为未配置。"""
    raw = os.environ.get(API_KEY_ENV_VAR)
    if raw is None:
        return None
    raw = raw.strip()
    return raw or None


def _deny_missing_header() -> ToolError:
    return ToolError(
        UNAUTHORIZED,
        "缺少或无效的 API Key，请在 X-API-Key 请求头中提供有效密钥。",
        status_code=401,
    )


async def require_api_key(api_key: str | None = Security(_api_key_header)) -> None:
    """工具接口鉴权依赖。校验失败抛 ToolError，由全局处理器统一转成安全 JSON。"""
    expected = configured_key()

    # 服务端未配置密钥：失败关闭，拒绝服务（不暴露内部细节，也不打印任何密钥）。
    if expected is None:
        logger.error("%s is not configured; tool endpoints are closed", API_KEY_ENV_VAR)
        raise ToolError(
            AUTH_NOT_CONFIGURED,
            "服务端未配置访问密钥，已拒绝该请求，请联系管理员。",
            status_code=503,
        )

    if not api_key:
        logger.info("tool request rejected: missing %s header", API_KEY_HEADER)
        raise _deny_missing_header()

    # 常量时间比较（按字节比较，兼容非 ASCII 密钥，避免 TypeError 与提前返回）。
    if not hmac.compare_digest(api_key.encode("utf-8"), expected.encode("utf-8")):
        logger.info("tool request rejected: invalid API key")
        raise _deny_missing_header()
