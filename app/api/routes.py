"""HTTP 路由：健康检查、PDF 解析、Excel 检查。

统一约定：
- 成功响应：`{"success": true, ...业务字段}`
- 失败响应：`{"success": false, "error": {"code": ..., "message": ...}}`
- 对外错误文案固定，不拼接异常对象；异常细节只写服务端日志
- 每次请求 finally 关闭 UploadFile，让 Starlette 的 SpooledTemporaryFile 即时释放
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, File, UploadFile
from fastapi.responses import JSONResponse

from app.services import excel_service, pdf_service
from app.utils.errors import ToolError, internal_error
from app.utils.file_validation import read_upload, validate_upload
from app.utils.security import require_api_key

logger = logging.getLogger(__name__)
router = APIRouter()


def _ok(payload: dict) -> dict:
    return {"success": True, **payload}


def _fail(error: ToolError) -> JSONResponse:
    return JSONResponse(
        status_code=error.status_code,
        content={"success": False, "error": error.to_dict()},
    )


async def _close_upload(file: UploadFile) -> None:
    try:
        await file.close()
    except Exception:
        logger.debug("closing upload stream failed", exc_info=True)


@router.get(
    "/health",
    summary="健康检查",
    description="公开接口，仅返回最少状态信息，不依赖任何外部资源，不携带任何配置或版本细节。",
    responses={200: {"description": "服务正常"}},
)
async def health() -> dict:
    return {"status": "ok"}


@router.post(
    "/tools/pdf/parse",
    summary="解析 PDF",
    description=(
        "上传 PDF，提取逐页文本、页数与基础元数据。"
        "扫描版/图片型 PDF 会明确返回 requires_ocr=true 且正文为空，不执行 OCR、不伪造正文。"
    ),
    dependencies=[Depends(require_api_key)],
    responses={
        200: {"description": "解析成功"},
        401: {"description": "缺少或错误的 API Key（X-API-Key）"},
        503: {"description": "服务端未配置访问密钥，已拒绝服务"},
    },
)
async def parse_pdf(file: UploadFile = File(..., description="PDF 文件（.pdf，上限 50 MB）")):
    logger.info("POST /tools/pdf/parse received: %s", getattr(file, "filename", "unknown"))
    try:
        try:
            data = await read_upload(file, "pdf")
            meta = validate_upload(file.filename, data, "pdf")
            return _ok(pdf_service.parse_pdf(data, meta["filename"], meta["size_bytes"]))
        finally:
            await _close_upload(file)
    except ToolError as exc:
        logger.info("PDF request rejected: code=%s detail=%s", exc.code, exc.message)
        return _fail(exc)
    except Exception:
        logger.exception("Unexpected error in /tools/pdf/parse")
        return _fail(internal_error())


@router.post(
    "/tools/excel/inspect",
    summary="检查 Excel / CSV",
    description=(
        "上传 .xlsx 或 .csv，返回工作表名称、列名、数据行数、缺失值统计与数据预览。"
        "不执行宏或公式，含宏工作簿直接拒绝。"
    ),
    dependencies=[Depends(require_api_key)],
    responses={
        200: {"description": "检查成功"},
        401: {"description": "缺少或错误的 API Key（X-API-Key）"},
        503: {"description": "服务端未配置访问密钥，已拒绝服务"},
    },
)
async def inspect_excel(file: UploadFile = File(..., description="Excel/CSV 文件（.xlsx 或 .csv，上限 50 MB）")):
    logger.info("POST /tools/excel/inspect received: %s", getattr(file, "filename", "unknown"))
    try:
        try:
            data = await read_upload(file, "excel")
            meta = validate_upload(file.filename, data, "excel")
            return _ok(
                excel_service.inspect_excel(
                    data, meta["filename"], meta["size_bytes"], meta["extension"]
                )
            )
        finally:
            await _close_upload(file)
    except ToolError as exc:
        logger.info("Excel request rejected: code=%s detail=%s", exc.code, exc.message)
        return _fail(exc)
    except Exception:
        logger.exception("Unexpected error in /tools/excel/inspect")
        return _fail(internal_error())
