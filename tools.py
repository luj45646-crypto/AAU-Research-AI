"""工具接入层：把 PDF/Excel 解析函数包装成主控可调的工具。

复用第一阶段已验证的解析逻辑（`app/services/*`），不改动其核心代码：
- parse_pdf(data, filename, size_bytes) → 真实页数、文本、元数据
- inspect_excel(data, filename, size_bytes, extension) → 真实统计值

本层职责：
- 根据扩展名分发到正确工具；
- 复用 validate_upload 做安全校验（魔数/宏/大小/空文件）；
- Excel 额外挂接 stats.py 的统计审查（描述统计 / 分组比较 / 质量提示）；
- 方案预审（protocol）：从 PDF / TXT / MD 中取出方案正文交给 protocol_review.py，
  预审本身是纯规则判定，不调用模型；
- 统一返回 (工具名, 结构化结果或错误字典)，供主控注入模型。
"""
from __future__ import annotations

import re

import config as _config

from app.services.pdf_service import parse_pdf
from app.utils.docx_text import DocxError, extract_docx_text
from app.utils.errors import ToolError
from app.utils.file_validation import validate_upload

PDF_EXTS = {".pdf"}
EXCEL_EXTS = {".xlsx", ".csv"}
TEXT_EXTS = {".txt", ".md"}

#: 方案预审额外支持的扩展名（Office / 表格 / RTF）。
#: **从解析能力表派生**，杜绝"这里能解析、那里说不支持"的口径漂移。
def _office_ok_exts() -> tuple[str, ...]:
    from app.utils.office_text import SUPPORTED_EXTS
    return tuple(sorted(SUPPORTED_EXTS))


_OFFICE_OK_EXTS = _office_ok_exts()

# 纯文本方案的读取上限（避免超大文件整体进内存）。
# **与 PDF/Excel/DOCX 统一**为同一口径（配置键 ``MAX_UPLOAD_MB``，默认 50 MB）。
MAX_TEXT_BYTES = max(1, _config.get_int("MAX_UPLOAD_MB", 50)) * 1024 * 1024


def detect_tool(filename: str) -> str | None:
    """按扩展名识别该用哪个工具。"""
    name = (filename or "").lower()
    if name.endswith(".pdf"):
        return "pdf"
    if name.endswith((".xlsx", ".csv")):
        return "excel"
    return None


def _attach_statistics(result: dict, data: bytes, extension: str) -> dict:
    """给 Excel 解析结果补上统计审查（描述统计/分组比较/质量提示）。

    统计全部由 pandas/scipy 真实计算；任何失败都只跳过统计，不影响解析结果。
    """
    try:
        import io

        import pandas as pd

        import stats as stats_module

        if extension == ".csv":
            from app.services.excel_service import _decode_csv
            frame = pd.read_csv(io.StringIO(_decode_csv(data)))
        else:
            frame = pd.read_excel(io.BytesIO(data), engine="openpyxl")

        result["statistics"] = stats_module.analyze(frame)
    except Exception as exc:  # noqa: BLE001 - 统计失败不应让整个工具报错
        result["statistics"] = {"error": f"统计审查未能完成：{str(exc)[:80]}"}
    return result


def _decode_text(data: bytes) -> str:
    """按常见中文编码解码纯文本，全部失败则报错（不猜测、不静默替换成乱码）。"""
    for encoding in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise ToolError("INVALID_FILE_CONTENT", "文本编码无法识别，请另存为 UTF-8 或 GBK 编码。")


def _extract_docx_text(data: bytes) -> str:
    """从 .docx 提取正文（复用共享模块，统一体积/解压上限与错误码）。

    只解析正文段落，不解析表格、批注与页眉页脚；提取范围由调用方在 note 中说明。
    实现与知识库入库链路**共用同一函数**（``app.utils.docx_text``），
    避免"两处各写一份解析逻辑、修了一个漏了另一个"（L40 缺陷的教训）。
    """
    try:
        return extract_docx_text(data)
    except DocxError as exc:
        raise ToolError(exc.code, exc.message)


def extract_protocol_text(filename: str, data: bytes) -> dict:
    """取出方案正文，供 protocol_review 审查。

    支持 .pdf / .docx / .txt / .md，以及 **.doc / .xls / .xlsx / .ppt / .pptx /
    .csv / .rtf**（2026-11-22 起复用 :mod:`app.utils.office_text`，与知识库
    入库路径**同一套解析器**——同一份文件两条路径给不同答案正是本项目
    反复踩过的"口径漂移"坑，L42/L43 已吃过教训）。

    - PDF 无文本层时如实返回 requires_ocr，不伪造正文；
    - 非支持格式返回明确错误；
    - 不落盘，全程内存解析。
    """
    name = (filename or "").lower()

    if name.endswith(".pdf"):
        # 与 pdf 工具走同一套校验：魔数不符 / 加密 / 空文件都在此拦下
        meta = validate_upload(filename, data, "pdf")
        result = parse_pdf(data, meta["filename"], meta["size_bytes"])
        text = result.get("text") or ""
        return {
            "success": True,
            "filename": result.get("filename"),
            "source": "pdf",
            "text": text,
            "char_count": len(text),
            "requires_ocr": bool(result.get("requires_ocr")),
            "note": result.get("message"),
        }

    if name.endswith(".docx"):
        text = _extract_docx_text(data)
        return {
            "success": True,
            "filename": filename,
            "source": "docx",
            "text": text,
            "char_count": len(text),
            "requires_ocr": False,
            "note": "已提取正文段落；文档中的表格、批注与页眉页脚未纳入检查。",
        }

    if name.endswith((".txt", ".md")):
        if len(data) > MAX_TEXT_BYTES:
            return {
                "success": False,
                "code": "FILE_TOO_LARGE",
                "message": f"文本文件超过 {MAX_TEXT_BYTES // (1024 * 1024)} MB 上限，请拆分后重试。",
            }
        text = _decode_text(data)
        return {
            "success": True,
            "filename": filename,
            "source": name.rsplit(".", 1)[-1],
            "text": text,
            "char_count": len(text),
            "requires_ocr": False,
            "note": None,
        }

    # ---- Office / 表格 / RTF：复用共享解析器（与入库路径同源）----
    if name.endswith(tuple(_OFFICE_OK_EXTS)):
        from app.utils.office_text import OfficeError, extract_office_text
        try:
            text = extract_office_text(filename, data)
        except OfficeError as exc:
            return {"success": False, "code": exc.code, "message": exc.message}
        note = None
        if name.endswith((".xlsx", ".xls", ".csv")):
            note = ("表格按行提取为文本（列以「 | 」分隔）；"
                    "单元格内的公式、格式与图表未纳入检查。")
        return {
            "success": True,
            "filename": filename,
            "source": name.rsplit(".", 1)[-1],
            "text": text,
            "char_count": len(text),
            "requires_ocr": False,
            "note": note,
        }

    return {
        "success": False,
        "code": "INVALID_FILE_TYPE",
        "message": ("方案预审支持 PDF / DOCX / DOC / XLSX / XLS / PPTX / PPT / "
                    "CSV / RTF / TXT / MD；其他格式请先另存为以上格式。"),
    }


#: 页码规格：单页 `3` 或区间 `1-5`，逗号分隔（`1-5,8`）。
_PAGE_SPEC_RE = re.compile(r"^\s*(\d+)\s*(?:-\s*(\d+))?\s*$")


def parse_page_spec(spec: str, page_count: int) -> tuple[list[int], str]:
    """把 ``"1-5,8"`` 解析成 1-based 页号列表，返回 ``(页号, 错误描述)``。

    **错误时不回退成"解析全文"**：静默降级会让模型以为拿到了它要的那几页，
    而实际拿到的是整份文档 —— 与"拒绝要说清楚"是同一条原则的两面。
    规格非法、或完全落在文档范围外，都算错误。
    """
    spec = (spec or "").strip()
    if not spec:
        return [], ""
    picked: set[int] = set()
    for part in spec.split(","):
        if not part.strip():
            continue
        matched = _PAGE_SPEC_RE.match(part)
        if not matched:
            return [], (f"页码规格「{spec}」无法识别：请用 1-5 或 1-5,8 这种写法")
        start = int(matched.group(1))
        end = int(matched.group(2) or start)
        if start < 1 or end < start:
            return [], (f"页码范围「{part.strip()}」不合法（需 1 ≤ 起始 ≤ 结束）")
        for page in range(start, min(end, page_count) + 1):
            picked.add(page)
    pages = sorted(p for p in picked if 1 <= p <= page_count)
    if not pages:
        return [], (f"页码范围 {spec} 超出文档范围（共 {page_count} 页）")
    return pages, ""


def filter_pdf_pages(result: dict, spec: str) -> tuple[dict, str]:
    """只保留指定页码的解析结果（阶段 2A′：大 PDF 按页分段取用）。

    保留 ``page_count`` 为**文档总页数**、另加 ``pages_selected`` 标明本次取了哪些页：
    模型因此知道"还有多少页没看"，不会把"这次只取了 3 页"误读成"文档只有 3 页"。
    """
    pages = result.get("pages") or []
    total = int(result.get("page_count") or len(pages) or 0)
    selected, err = parse_page_spec(spec, total)
    if err:
        return result, err
    if not selected:
        return result, ""
    wanted = set(selected)
    kept = [p for p in pages if int(p.get("page") or 0) in wanted]
    if not kept:
        return result, f"页码范围 {spec} 未命中任何可解析页（共 {total} 页）"
    out = dict(result)
    out["pages"] = kept
    out["pages_selected"] = selected
    out["page_count"] = total
    return out, ""


def run_tool(filename: str, data: bytes, pages: str | None = None) -> tuple[str, dict]:
    """执行工具，返回 (工具名, 结果字典)。

    结果字典含 success 字段；失败时含 code/message（安全文案，不含路径）。
    """
    tool = detect_tool(filename)
    if tool is None:
        return "none", {
            "success": False,
            "code": "INVALID_FILE_TYPE",
            "message": "不支持的文件类型，仅支持 PDF / XLSX / CSV。",
        }

    try:
        meta = validate_upload(filename, data, tool)
        if tool == "pdf":
            result = parse_pdf(data, meta["filename"], meta["size_bytes"])
            # 阶段 2A′：给了页码就只交这几页（不给 = 全文，行为与改造前逐字相同）。
            if pages:
                result, page_err = filter_pdf_pages(result, pages)
                if page_err:
                    raise ToolError("INVALID_PAGE_RANGE", page_err)
        else:
            # ⚠️ 2026-11-29 首屏提速：``inspect_excel`` 原在本模块**顶层**导入，
            # 而 ``excel_service`` 顶层又 ``import pandas``（冷启动 ≈ 1.1 s）+
            # openpyxl —— 于是"打开首页"要为"上传 Excel"付这笔钱。
            # 改成**用到才导入**：只有真的走 Excel 工具时才付（语义逐字不变）。
            from app.services.excel_service import inspect_excel  # noqa: PLC0415

            result = inspect_excel(data, meta["filename"], meta["size_bytes"], meta["extension"])
            result = _attach_statistics(result, data, meta["extension"])
        return tool, {"success": True, **result}
    except ToolError as exc:
        return tool, {"success": False, "code": exc.code, "message": exc.message}
    except Exception as exc:  # noqa: BLE001 - 不向模型/界面泄露原始异常
        return tool, {
            "success": False, "code": "INTERNAL_ERROR",
            "message": "文件处理时发生内部错误，请稍后重试。",
        }


def run_protocol(filename: str, data: bytes) -> dict:
    """方案预审：取出正文 → 跑确定性检查清单。

    预审**不调用模型**，全部由 protocol_review.py 的关键词规则判定，
    因此同一份方案每次结果一致，且每条结论都能指出命中了哪句话。
    """
    import protocol_review

    try:
        extracted = extract_protocol_text(filename, data)
    except ToolError as exc:
        return {"success": False, "code": exc.code, "message": exc.message}
    except Exception:  # noqa: BLE001 - 不向界面泄露原始异常（可能含本地路径）
        return {
            "success": False, "code": "INTERNAL_ERROR",
            "message": "方案文本提取失败，请确认文件未损坏后重试。",
        }

    if not extracted.get("success"):
        return extracted

    text = extracted.get("text") or ""
    if extracted.get("requires_ocr") or not text.strip():
        return {
            "success": False,
            "code": "NO_TEXT_LAYER",
            "message": (
                "该 PDF 未检测到可检索文本层（扫描版/图片型），"
                "无法进行方案预审。请先用 OCR 转成可检索 PDF 后再上传。"
            ),
        }

    result = protocol_review.review(text)
    return {
        "success": True,
        "kind": "protocol",
        "filename": extracted.get("filename"),
        "source": extracted.get("source"),
        "note": extracted.get("note"),
        "review": result.to_dict(),
        "summary": protocol_review.summary_line(result),
        "caveats": protocol_review.caveats(result),
    }
