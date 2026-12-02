"""FastAPI 应用入口：日志、全局异常处理、OpenAPI 文档。

启动：
    .\\.venv\\Scripts\\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
文档：
    http://127.0.0.1:8000/docs    http://127.0.0.1:8000/openapi.json
"""

from __future__ import annotations

import logging
import os

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from app import __service__, __version__
from app.api.routes import router
from app.utils.errors import ToolError
from config import APP_NAME_EN

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
)
logger = logging.getLogger("app.main")

# /docs、/redoc 只用于本地调试：默认关闭，避免随 Cloudflare Tunnel 暴露到公网；
# 需要本地调试时设置环境变量 AHAU_ENABLE_DOCS=1 再启动。
_DOCS_ENABLED = os.environ.get("AHAU_ENABLE_DOCS", "").strip().lower() in {"1", "true", "yes", "on"}

app = FastAPI(
    title=f"{__service__} API",
    version=__version__,
    description=(
        f"{APP_NAME_EN} 第一阶段 Python 工具服务。"
        "提供健康检查、PDF 文本提取、Excel/CSV 数据检查三个接口。"
        "上传文件全程内存处理、不落盘，不执行宏或代码。"
        "工具接口需在 X-API-Key 请求头中携带密钥。"
    ),
    docs_url="/docs" if _DOCS_ENABLED else None,
    redoc_url="/redoc" if _DOCS_ENABLED else None,
    openapi_url="/openapi.json",
)


@app.exception_handler(ToolError)
async def handle_tool_error(request: Request, exc: ToolError) -> JSONResponse:
    """把 ToolError（含鉴权依赖抛出的）统一转成安全的 JSON 响应，不泄露内部细节。"""
    logger.info(
        "ToolError on %s %s: code=%s status=%s",
        request.method,
        request.url.path,
        exc.code,
        exc.status_code,
    )
    return JSONResponse(
        status_code=exc.status_code,
        content={"success": False, "error": exc.to_dict()},
        headers={"WWW-Authenticate": "X-API-Key"} if exc.status_code == 401 else None,
    )


@app.exception_handler(RequestValidationError)
async def handle_validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
    # 不把 FastAPI 的原始校验细节（可能含内部对象/路径）返回给调用方
    logger.info("Request validation failed on %s %s", request.method, request.url.path)
    return JSONResponse(
        status_code=422,
        content={
            "success": False,
            "error": {
                "code": "INVALID_REQUEST",
                "message": "请求参数不合法：请使用 multipart/form-data 上传名为 file 的文件字段。",
            },
        },
    )


app.include_router(router, tags=["tools"])
logger.info("%s v%s initialized", __service__, __version__)
