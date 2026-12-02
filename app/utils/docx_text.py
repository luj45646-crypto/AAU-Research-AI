"""DOCX 正文提取（标准库实现，零第三方依赖）。

.docx 本质是 ZIP 包，正文在 word/document.xml。本模块只做一件事：
把段落文本取出来，供方案预审与知识库入库共用。

设计取舍：
- 不引入 python-docx（符合"零成本本地部署"约束）；
- 只解析正文段落，**不解析表格、批注、页眉页脚**——调用方需在结果中如实说明范围；
- 体积与解压展开量双上限，防止"小压缩包解压出巨量文本"的 zip 炸弹。

注意：本模块只负责提取，不做文件类型/魔数校验；调用方需先完成上传校验。
"""
from __future__ import annotations

import io
import re
import zipfile
from xml.sax.saxutils import unescape

import config as _config

# 压缩包体积上限。**与 PDF/Excel/文本统一**（口径：单文件 50 MB，见
# ``app/utils/file_validation.py`` 同一配置键 ``MAX_UPLOAD_MB``）。
MAX_UPLOAD_MB = max(1, _config.get_int("MAX_UPLOAD_MB", 50))
MAX_DOCX_BYTES = MAX_UPLOAD_MB * 1024 * 1024
# 解压后总展开量上限（防 zip 炸弹；单条 document.xml 也受此约束）。
# 取压缩上限的 5 倍，与 file_validation 的 xlsx 解压上限同源同量级。
MAX_DOCX_UNCOMPRESSED_BYTES = MAX_UPLOAD_MB * 5 * 1024 * 1024


class DocxError(Exception):
    """DOCX 提取失败的统一异常，带稳定 code 供上层转换为安全文案。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def extract_docx_text(data: bytes) -> str:
    """从 .docx 字节流提取正文段落文本。

    失败时抛 DocxError，code 取值：
    - FILE_TOO_LARGE        体积或解压展开量超限
    - INVALID_FILE_CONTENT  不是有效 ZIP / 不是 Word 文档 / 结构损坏 / 加密
    """
    if len(data) > MAX_DOCX_BYTES:
        raise DocxError(
            "FILE_TOO_LARGE",
            f"DOCX 文件超过 {MAX_DOCX_BYTES // (1024 * 1024)} MB 上限，请拆分后重试。",
        )

    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            names = zf.namelist()
            if "word/document.xml" not in names:
                raise DocxError(
                    "INVALID_FILE_CONTENT",
                    "该文件是 ZIP 包但不是 Word 文档，请另存为 .docx 后重试。",
                )
            total_uncompressed = sum(info.file_size for info in zf.infolist())
            if total_uncompressed > MAX_DOCX_UNCOMPRESSED_BYTES:
                raise DocxError(
                    "FILE_TOO_LARGE",
                    "DOCX 解压后数据量过大（疑似压缩炸弹），已被拒绝。",
                )
            declared = zf.getinfo("word/document.xml").file_size
            if declared > MAX_DOCX_UNCOMPRESSED_BYTES:
                raise DocxError("FILE_TOO_LARGE", "DOCX 正文解压后过大，已被拒绝。")
            xml = zf.read("word/document.xml").decode("utf-8", errors="ignore")
    except zipfile.BadZipFile:
        raise DocxError("INVALID_FILE_CONTENT", "文件不是有效的 .docx 文档（ZIP 结构损坏）。")
    except RuntimeError as exc:
        # zipfile 对加密/损坏条目可能抛 RuntimeError（如 "Bad password"）
        raise DocxError("INVALID_FILE_CONTENT", f"DOCX 无法解压：{str(exc)[:60]}")

    # 段落标记 </w:p> 与换行 <w:br/> 都视为换行；<w:tab/> 视为空格
    xml = re.sub(r"<w:tab\s*/>", " ", xml)
    xml = re.sub(r"<w:br\s*/>", "\n", xml)
    paragraphs = re.split(r"</w:p>", xml)
    lines: list[str] = []
    for para in paragraphs:
        # ⚠️ 开标签必须是 <w:t> 或 <w:t ...>（t 后为 ">" 或空白），
        # **不能**写成 `<w:t[^>]*>`——那会把表格标签 <w:tc> / <w:tcPr> / <w:tr>
        # 及 <w:tblStyle> 误当成文本开标签（t 后多出 c/r/b 也被 [^>]* 放行），
        # 于是 `.*?</w:t>` 会跨标签一路吞掉中间的表格 XML 属性，
        # 把「表格结构」当成「正文」——
        # 实测 2026-04 检查通报：7638 个 <w:tc> vs 2555 个真 <w:t>，正文被污染。
        texts = re.findall(r"<w:t(?: [^>]*)?>(.*?)</w:t>", para, re.DOTALL)
        line = unescape("".join(texts)).strip()
        if line:
            lines.append(line)
    return "\n".join(lines)
