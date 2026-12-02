"""PDF 解析服务（PyMuPDF）。

关键行为：
- 全程 `stream=` 内存解析，不落盘；
- 无文本层的扫描版 / 图片型 PDF 明确标记 requires_ocr，正文置空，绝不伪造识别结果；
- 加密、损坏、空页文档给出可读错误；原始异常只进日志。
"""

from __future__ import annotations

import logging

import pymupdf

from app.utils.errors import (
    CORRUPT_FILE,
    ENCRYPTED_FILE,
    PDF_PARSE_FAILED,
    ToolError,
)

logger = logging.getLogger(__name__)

# 平均每页可提取字符低于该阈值，判定为"无可检索文本层"
MIN_CHARS_PER_PAGE = 20
MAX_RETURN_CHARS = 200_000
_METADATA_KEYS = (
    "title", "author", "subject", "keywords", "creator",
    "producer", "creationDate", "modDate", "format", "encryption",
)


def _clean_metadata(raw: dict | None) -> dict:
    """只回传白名单字段，去空值并限长，避免把任意 PDF 内部数据原样吐出。"""
    out: dict = {}
    if not isinstance(raw, dict):
        return out
    for key in _METADATA_KEYS:
        value = raw.get(key)
        if value is None or value == "":
            continue
        out[key] = str(value).strip()[:200]
    return out


def parse_pdf(data: bytes, filename: str, size_bytes: int) -> dict:
    """解析 PDF，返回结构化 JSON 可序列化字典。"""
    try:
        doc = pymupdf.open(stream=data, filetype="pdf")
    except Exception as exc:
        logger.warning("PDF open failed for %s: %s", filename, exc)
        raise ToolError(
            CORRUPT_FILE,
            "PDF 无法打开，文件可能已损坏或不是标准 PDF，请重新导出后上传。",
        )

    try:
        if doc.needs_pass or doc.is_encrypted:
            raise ToolError(
                ENCRYPTED_FILE,
                "PDF 已加密或受密码保护，本服务不处理加密文档，请解密后重试。",
            )

        page_count = doc.page_count
        if page_count == 0:
            raise ToolError(CORRUPT_FILE, "PDF 不包含任何页面。")

        pages: list[dict] = []
        total_chars = 0
        for index in range(page_count):
            try:
                text = (doc[index].get_text("text") or "").strip()
            except Exception as exc:
                logger.warning("PDF page %s extraction failed: %s", index + 1, exc)
                raise ToolError(PDF_PARSE_FAILED, "PDF 页面文本提取失败，文件可能部分损坏。")
            char_count = len(text)
            total_chars += char_count
            pages.append(
                {
                    "page": index + 1,
                    "char_count": char_count,
                    "has_text_layer": char_count >= MIN_CHARS_PER_PAGE,
                    "text": text,
                }
            )

        avg_chars = total_chars / page_count
        # 任一页缺文本层都提示；整体平均过低则判定为扫描版
        requires_ocr = avg_chars < MIN_CHARS_PER_PAGE
        pages_without_text = [p["page"] for p in pages if not p["has_text_layer"]]

        full_text = "\n\n".join(p["text"] for p in pages if p["text"])
        truncated = False
        if len(full_text) > MAX_RETURN_CHARS:
            full_text = full_text[:MAX_RETURN_CHARS]
            truncated = True

        result = {
            "filename": filename,
            "size_bytes": size_bytes,
            "page_count": page_count,
            "metadata": _clean_metadata(doc.metadata),
            "text_char_count": total_chars,
            "average_chars_per_page": round(avg_chars, 1),
            "pages": pages,
            "text": "" if requires_ocr else full_text,
            "text_truncated": truncated,
            "requires_ocr": requires_ocr,
            "pages_without_text_layer": pages_without_text,
            "message": None,
        }

        if requires_ocr:
            result["message"] = (
                "未检测到可检索的文本层，判定为扫描版 / 图片型 PDF。"
                "本服务不执行 OCR，也不会生成推测性正文；请先用 OCR 工具转成可检索 PDF 后再上传。"
            )
        elif pages_without_text:
            result["message"] = (
                f"第 {', '.join(map(str, pages_without_text))} 页缺少文本层，"
                "这些页可能是扫描图片，返回的正文不包含其内容。"
            )
        elif truncated:
            result["message"] = "正文超过返回长度上限，已截断。"

        logger.info(
            "PDF parsed: file=%s pages=%s chars=%s ocr_required=%s",
            filename, page_count, total_chars, requires_ocr,
        )
        return result
    finally:
        doc.close()
