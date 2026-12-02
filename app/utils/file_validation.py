"""上传文件校验。

安全约定：
1. 扩展名白名单 + 魔数/包结构双重校验，防止改后缀绕过；
2. 分块读取并在超过上限时立即中断，避免大文件整体进内存；
3. 只回传净化后的文件名（不含任何路径），错误消息为固定文案，绝不拼接服务器路径或原始异常；
4. 含宏工作簿（vbaProject.bin）直接拒绝；zip 解压膨胀做上限保护；
5. 本服务不把上传内容写入磁盘，业务层用 BytesIO / stream 在内存中解析。
"""

from __future__ import annotations

import io
import zipfile
from pathlib import PurePosixPath

import config as _config
from fastapi import UploadFile

from app.utils.errors import (
    CORRUPT_FILE,
    EMPTY_FILE,
    FILE_TOO_LARGE,
    INVALID_FILE_CONTENT,
    INVALID_FILE_TYPE,
    ToolError,
)

# ---- 限制 ----
# 统一单文件上限（PDF / Excel / CSV / DOCX / 纯文本一致）：
# 口径统一成"单文件 50 MB"，用户只需记一个数。经配置层读取
# （``MAX_UPLOAD_MB``，见 config.py），便于按机器内存与资料规模调整，
# 不必改代码。**50 MB 是「临时处理」路径的口径**——对话框粘贴的资料要秒级出结果；
# 知识库入库（大量文件、可慢）走另一条更有耐心的路径，但同样受此单文件上限约束
# （见 app.py 侧栏「知识库投喂」）。
MAX_UPLOAD_MB = max(1, _config.get_int("MAX_UPLOAD_MB", 50))
MAX_PDF_BYTES = MAX_UPLOAD_MB * 1024 * 1024      # PDF
MAX_EXCEL_BYTES = MAX_UPLOAD_MB * 1024 * 1024    # .xlsx / .csv
# 解压膨胀上限：压缩包炸弹保护。取压缩上限的 5 倍——留足正常大工作簿的余量，
# 又不至于让 50 MB 的压缩包解出几百 MB 把内存打满（16 GB 机器的现实约束）。
MAX_UNCOMPRESSED_BYTES = MAX_UPLOAD_MB * 5 * 1024 * 1024
READ_CHUNK = 64 * 1024

PDF_EXTENSIONS = frozenset({".pdf"})
EXCEL_EXTENSIONS = frozenset({".xlsx", ".csv"})
# 明确拒绝：含宏 / 旧二进制格式 / 可执行文件
BLOCKED_EXTENSIONS = frozenset(
    {".xlsm", ".xlsb", ".xls", ".exe", ".dll", ".bat", ".cmd", ".ps1", ".js", ".vbs"}
)

_KIND_LABEL = {"pdf": "PDF 文件", "excel": "Excel/CSV 文件"}


def safe_filename(name: str | None) -> str:
    """取纯文件名，剥离 Windows/Unix 路径、控制字符并限长。"""
    if not name:
        return "upload"
    base = PurePosixPath(name.replace("\\", "/")).name
    base = "".join(ch for ch in base if ch.isprintable())
    base = base.strip()
    return base[:120] or "upload"


def _extension_of(filename: str) -> str:
    return PurePosixPath(filename).suffix.lower()


async def read_upload(file: UploadFile, kind: str) -> bytes:
    """分块读取上传内容，超限立即中断。调用方负责 finally 中 close()。"""
    max_bytes = MAX_PDF_BYTES if kind == "pdf" else MAX_EXCEL_BYTES
    label = _KIND_LABEL.get(kind, "文件")
    chunks: list[bytes] = []
    total = 0
    try:
        while True:
            chunk = await file.read(READ_CHUNK)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ToolError(
                    FILE_TOO_LARGE,
                    f"{label}超过 {max_bytes // (1024 * 1024)} MB 大小上限，已被拒绝。",
                    status_code=413,
                )
            chunks.append(chunk)
    except ToolError:
        raise
    except Exception:
        raise ToolError(CORRUPT_FILE, "读取上传文件失败，请重新上传。")
    if total == 0:
        raise ToolError(EMPTY_FILE, "上传文件为空，请检查后重新上传。")
    return b"".join(chunks)


def _check_pdf_magic(data: bytes) -> None:
    if not data.lstrip(b"\r\n\t \x00")[:5] == b"%PDF-":
        raise ToolError(
            INVALID_FILE_CONTENT,
            "文件内容不是有效的 PDF（未检测到 PDF 文件头），请确认文件未损坏且后缀正确。",
        )


def _check_xlsx_package(data: bytes) -> None:
    if data[:4] not in (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08"):
        raise ToolError(
            INVALID_FILE_CONTENT,
            "文件内容不是有效的 .xlsx 工作簿，请确认文件未损坏且后缀正确。",
        )
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            names = zf.namelist()
            if "xl/workbook.xml" not in names:
                raise ToolError(
                    INVALID_FILE_CONTENT,
                    "该文件是 ZIP 包但不是 Excel 工作簿，请另存为 .xlsx 后重试。",
                )
            if any(n.lower().endswith("vbaproject.bin") for n in names):
                raise ToolError(
                    INVALID_FILE_TYPE,
                    "检测到含宏（VBA）工作簿。本服务禁止处理宏文件，请另存为 .xlsx 后重试。",
                )
            if sum(info.file_size for info in zf.infolist()) > MAX_UNCOMPRESSED_BYTES:
                raise ToolError(
                    FILE_TOO_LARGE,
                    "工作簿解压后数据量过大，已被拒绝。",
                    status_code=413,
                )
    except zipfile.BadZipFile:
        raise ToolError(INVALID_FILE_CONTENT, "文件不是有效的 .xlsx 工作簿（ZIP 结构损坏）。")


def _check_csv_content(data: bytes) -> None:
    if b"\x00" in data[:4096]:
        raise ToolError(INVALID_FILE_CONTENT, "CSV 文件内容不是可识别的文本。")
    sample = data[:8192]
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            sample.decode(encoding)
            return
        except UnicodeDecodeError:
            continue
    raise ToolError(INVALID_FILE_CONTENT, "CSV 文件编码无法识别，请另存为 UTF-8 或 GBK 编码。")


def validate_upload(filename: str | None, data: bytes, kind: str) -> dict:
    """校验上传文件，返回净化后的元信息。失败抛 ToolError。"""
    safe_name = safe_filename(filename)
    ext = _extension_of(safe_name)
    label = _KIND_LABEL.get(kind, "文件")

    if ext in BLOCKED_EXTENSIONS:
        raise ToolError(
            INVALID_FILE_TYPE,
            f"不支持 .{ext.lstrip('.')} 格式：含宏或旧版格式出于安全原因不予处理，"
            f"{'请另存为 .xlsx 或 .csv。' if kind == 'excel' else '请上传标准 PDF。'}",
        )

    allowed = PDF_EXTENSIONS if kind == "pdf" else EXCEL_EXTENSIONS
    if ext not in allowed:
        expected = "、".join(sorted(allowed))
        raise ToolError(
            INVALID_FILE_TYPE,
            f"不支持的文件类型 .{ext.lstrip('.') or '(无扩展名)'}，{label}仅支持 {expected}。",
        )

    if kind == "pdf":
        _check_pdf_magic(data)
    elif ext == ".xlsx":
        _check_xlsx_package(data)
    else:
        _check_csv_content(data)

    return {"filename": safe_name, "extension": ext, "size_bytes": len(data)}
