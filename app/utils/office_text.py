"""Office 文档文本提取（标准库实现，零第三方依赖）。

覆盖格式
========
::

    .docx  →  复用 app.utils.docx_text（原有能力）
    .xlsx  →  OOXML（ZIP + XML）：sharedStrings + 各 sheet 单元格
    .pptx  →  OOXML（ZIP + XML）：各 slide 的 <a:t> 文本
    .csv   →  标准库 csv + 编码探测
    .doc   →  CFB/OLE2 → FIB → piece table（Word 97-2003）
    .xls   →  CFB/OLE2 → BIFF8（SST 共享字符串 + 单元格记录）
    .ppt   →  CFB/OLE2 → PowerPoint Document 流内的 TextAtom 记录
    （.doc 内容实为 RTF 时，走 RTF 纯文本抽取 —— 官网上很常见）

设计取舍
========
1. **只做"文本提取"，不做版式还原**。目标是让资料能进知识库被检索，
   不是把 Excel 渲染成表、把 PPT 还原成幻灯片。
2. **表格转成可读文本行**（``A | B | C``）而不是原始字节流。
   原实现把整张二维表直接切块会污染检索；转成"行文本"后既能检索，
   又保留行列语义。
3. **宁可失败也不编造**：解析不出来就抛 :class:`OfficeError`，
   由上层如实告知"这份文件未能提取文本"，**绝不**返回半截乱码当真。
4. 体积与解压展开量双上限（与 :mod:`app.utils.docx_text` 同口径），
   防"小压缩包解出巨量文本"的 zip 炸弹；CFB 侧的上限在 :mod:`app.utils.cfb`。

注意：本模块**不做**文件类型/魔数校验（除 RTF 兜底判定外），调用方需先完成校验。
"""
from __future__ import annotations

import csv
import io
import re
import struct
import zipfile
from xml.etree import ElementTree as ET

import config as _config
from app.utils.cfb import CfbError, CfbFile, is_cfb

#: 单文件体积上限，**与 PDF / DOCX / 上传口统一**（配置键 ``MAX_UPLOAD_MB``）。
MAX_OFFICE_BYTES = max(1, _config.get_int("MAX_UPLOAD_MB", 50)) * 1024 * 1024
#: 解压后总展开量上限（防 zip 炸弹），取压缩上限的 5 倍（与 docx_text 同源）。
MAX_UNCOMPRESSED_BYTES = MAX_OFFICE_BYTES * 5
#: 单份文件提取出的文本字符上限（防"解压不大但文本爆炸"的样本）。
MAX_TEXT_CHARS = 8_000_000
#: 单元格/段落数量上限。
MAX_ROWS = 200_000
MAX_CELLS = 2_000_000

#: 扩展名 → 内部格式名。``.rtf`` 也收：官网上 ``.doc`` 里装 RTF 很常见，
#: 而独立的 ``.rtf`` 文件同样应当能进知识库。
_EXT_KIND = {
    ".docx": "docx", ".xlsx": "xlsx", ".pptx": "pptx",
    ".doc": "doc", ".xls": "xls", ".ppt": "ppt",
    ".csv": "csv", ".rtf": "rtf",
}

#: 能走本模块解析的扩展名（供上层做能力声明，避免与实现漂移）。
SUPPORTED_EXTS = frozenset(_EXT_KIND)

_SSML_MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_PML_MAIN = "http://schemas.openxmlformats.org/presentationml/2006/main"
_DML_MAIN = "http://schemas.openxmlformats.org/drawingml/2006/main"


class OfficeError(Exception):
    """Office 提取失败的统一异常，带稳定 ``code`` 供上层转换为安全文案。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


# ==========================================================================
# 对外入口
# ==========================================================================
def sniff_ole_kind(data: bytes) -> str:
    """判定 CFB 复合文档的**实际**子类型：``doc`` / ``xls`` / ``ppt`` / ``ole`` / ``""``。

    为什么按流名而不是扩展名：采集到的文件扩展名不可信（规格书第五条），
    ``.doc`` 里装 ``Workbook`` 流的情况真实存在。

    - ``""``          —— 不是 CFB（签名不符）；
    - ``doc/xls/ppt`` —— 内部流名可识别；
    - ``ole``         —— 是合法 CFB，但内部流名不属这三种（**类型不认识**，
      属"能力边界"而非"文件损坏"）。
    """
    if not is_cfb(data):
        return ""
    try:
        with CfbFile(data) as cfb:
            names = set(cfb.stream_names())
    except CfbError:
        return "ole"
    if "WordDocument" in names:
        return "doc"
    if "Workbook" in names or "Book" in names:
        return "xls"
    if "PowerPoint Document" in names:
        return "ppt"
    return "ole"


def cfb_readable(data: bytes) -> bool:
    """CFB 结构是否**可解析**（用于区分"类型不认识"与"文件已损坏"）。

    与 :func:`sniff_ole_kind` 共用同一个 :class:`app.utils.cfb.CfbFile`，
    不复制解析逻辑，避免两处判据漂移。
    """
    if not is_cfb(data):
        return False
    try:
        with CfbFile(data) as cfb:
            cfb.stream_names()
        return True
    except CfbError:
        return False


def looks_like_rtf(data: bytes) -> bool:
    """``.doc`` 里装 RTF 的情况（官网常见）——按 ``{\\rtf`` 开头判定。"""
    return bool(data) and data.lstrip(b"\r\n\t \x00")[:5] == b"{\\rtf"


def supported_kind(name: str, data: bytes) -> str:
    """给出该文件**实际**能走的解析通道名；不支持返回 ``""``。

    ``.doc`` / ``.xls`` / ``.ppt`` 是"扩展名不可信"的重灾区，一律**以内容为准**：
    例如 ``.doc`` 里实际是 RTF 或 xlsx 的情况真实存在，按内容重新判型。

    ⚠️ 判型顺序（不可颠倒）：
    1. 先看**内容**能否直接判出（CFB → 子类型；OOXML zip → docx/xlsx/pptx）——
       这样"叫 .doc 实为 xlsx"也能被正确识别；
    2. 再看 RTF（按 ``{\\rtf`` 开头）；
    3. 最后才回落到扩展名。
    """
    # ---- 1) 内容判型优先 ----
    if is_cfb(data):
        sniffed = sniff_ole_kind(data)          # doc / xls / ppt / ole
        # ``ole`` = 是合法 CFB 但内部流名不属三种 → 类型不认识，不硬判
        return sniffed if sniffed in ("doc", "xls", "ppt") else ""
    if data[:2] == b"PK":
        kind = _sniff_ooxml_kind(data)          # docx / xlsx / pptx / ""
        if kind:
            return kind
    if looks_like_rtf(data):
        return "rtf"

    # ---- 2) 内容判不出，谨慎回落到扩展名 ----
    # ⚠️ 二进制三兄弟（doc/xls/ppt）**必须**由内容确认才能交棒：它们没有可靠
    # 的"非魔数"特征，一个纯文本文件改名为 .doc 是常见伪装。回落给它们会让
    # 上层拿着错误的能力判断去解析，最后抛一个与事实不符的"结构损坏"。
    ext = _ext_of(name)
    kind = _EXT_KIND.get(ext, "")
    if kind in ("doc", "xls", "ppt"):
        return ""
    return kind


def _sniff_ooxml_kind(data: bytes) -> str:
    """在 zip 容器里按标志性路径判 OOXML 子类型。"""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            names = {n.lower() for n in zf.namelist()}
    except Exception:  # noqa: BLE001 - 损坏的 zip
        return ""
    if "word/document.xml" in names:
        return "docx"
    if "xl/workbook.xml" in names:
        return "xlsx"
    if "ppt/presentation.xml" in names:
        return "pptx"
    return ""


def extract_office_text(name: str, data: bytes) -> str:
    """按真实格式提取文本。失败抛 :class:`OfficeError`。

    ``code`` 取值：
    - ``FILE_TOO_LARGE``       体积或解压展开量超限
    - ``INVALID_FILE_CONTENT`` 结构损坏 / 不是该格式 / 加密
    - ``UNSUPPORTED_TYPE``     本模块不认识该扩展名
    - ``EMPTY_CONTENT``        解析成功但没提取到任何文本

    ⚠️ **所有内部异常（含 :class:`app.utils.cfb.CfbError`）都在此收口**转成
    :class:`OfficeError`：调用方（界面、采集管线）只认一种异常类型，不必
    知道底层是 CFB 还是 XML 出的错 —— 这是"错误口径单一来源"。
    """
    if not data:
        raise OfficeError("EMPTY_CONTENT", "文件内容为空。")
    kind = supported_kind(name, data)
    if not kind:
        raise OfficeError("UNSUPPORTED_TYPE",
                          f"不支持的文档类型：{_ext_of(name) or '(无扩展名)'}。")

    try:
        if kind == "docx":
            from app.utils.docx_text import DocxError, extract_docx_text
            try:
                text = extract_docx_text(data)
            except DocxError as exc:
                raise OfficeError(exc.code, exc.message)
        elif kind == "xlsx":
            text = _extract_xlsx(data)
        elif kind == "pptx":
            text = _extract_pptx(data)
        elif kind == "csv":
            text = _extract_csv(data)
        elif kind == "doc":
            text = _extract_doc(data)
        elif kind == "xls":
            text = _extract_xls(data)
        elif kind == "ppt":
            text = _extract_ppt(data)
        elif kind == "rtf":
            text = _extract_rtf(data)
        else:  # pragma: no cover - supported_kind 已穷举
            raise OfficeError("UNSUPPORTED_TYPE", f"不支持的文档类型：{kind}。")
    except OfficeError:
        raise
    except CfbError as exc:
        # CFB 层异常统一转成 OfficeError，调用方只看一种类型
        raise OfficeError(exc.code, f"复合文档解析失败：{exc.message}") from exc
    except Exception as exc:  # noqa: BLE001 - 兜底：任何解析异常都转成稳定错误
        raise OfficeError("INVALID_FILE_CONTENT",
                          f"文档解析失败：{type(exc).__name__}: {str(exc)[:80]}") from exc

    text = (text or "").strip()
    if not text:
        raise OfficeError("EMPTY_CONTENT",
                          "该文档未提取到可用的文字内容（可能是纯图片/纯表格线）。")
    if len(text) > MAX_TEXT_CHARS:
        text = text[:MAX_TEXT_CHARS]
    return text


# ==========================================================================
# 通用小工具
# ==========================================================================
def _ext_of(name: str) -> str:
    base = (name or "").replace("\\", "/").rsplit("/", 1)[-1]
    return ("." + base.rsplit(".", 1)[-1].lower()) if "." in base else ""


def _local(tag: str) -> str:
    """剥掉 XML 命名空间，只留本地名（``{ns}t`` → ``t``）。"""
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _open_zip(data: bytes):
    """打开 ZIP 并做体积/解压膨胀双上限校验。返回 ZipFile（调用方负责 close）。"""
    if len(data) > MAX_OFFICE_BYTES:
        raise OfficeError("FILE_TOO_LARGE",
                          f"文件超过 {MAX_OFFICE_BYTES // (1024 * 1024)} MB 上限，请拆分后重试。")
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise OfficeError("INVALID_FILE_CONTENT", "文件不是有效的 Office 文档（ZIP 结构损坏）。")
    except Exception as exc:  # noqa: BLE001 - 加密等异常
        raise OfficeError("INVALID_FILE_CONTENT", f"文件无法作为 ZIP 打开：{str(exc)[:60]}")
    try:
        total = sum(info.file_size for info in zf.infolist())
    except Exception:  # noqa: BLE001
        total = 0
    if total > MAX_UNCOMPRESSED_BYTES:
        zf.close()
        raise OfficeError("FILE_TOO_LARGE",
                          "文档解压后数据量过大（疑似压缩炸弹），已被拒绝。")
    return zf


def _safe_xml(blob: bytes):
    """安全解析 XML：**先拒绝含 DTD/实体声明的文档**（防实体扩展攻击）。"""
    head = blob[:4096]
    if b"<!DOCTYPE" in head or b"<!ENTITY" in head:
        raise OfficeError("INVALID_FILE_CONTENT",
                          "文档包含 XML 实体声明，出于安全原因不予解析。")
    try:
        return ET.fromstring(blob)
    except ET.ParseError as exc:
        raise OfficeError("INVALID_FILE_CONTENT", f"文档 XML 结构损坏：{str(exc)[:60]}")


def _decode_text(data: bytes) -> str:
    """文本类内容的编码探测：utf-8-sig → gb18030 → cp1252 → latin-1。"""
    if data[:3] == b"\xef\xbb\xbf":
        return data[3:].decode("utf-8", errors="replace")
    for enc in ("utf-8", "gb18030", "cp1252"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1", errors="replace")


def _rows_to_text(rows: list[list[str]]) -> str:
    """二维行 → 可读文本：行内用 `` | `` 连接，跳过全空行。"""
    lines: list[str] = []
    for row in rows:
        cells = [("" if c is None else str(c)).strip().replace("\n", " ")
                 for c in row]
        while cells and not cells[-1]:
            cells.pop()
        if not cells:
            continue
        lines.append(" | ".join(cells))
        if len(lines) >= MAX_ROWS:
            break
    return "\n".join(lines)


# ==========================================================================
# xlsx / pptx（OOXML）
# ==========================================================================
def _read_shared_strings(zf: zipfile.ZipFile) -> list[str]:
    """读 xl/sharedStrings.xml：每个 ``<si>`` 里的所有 ``<t>`` 拼接。"""
    try:
        blob = zf.read("xl/sharedStrings.xml")
    except KeyError:
        return []
    root = _safe_xml(blob)
    out: list[str] = []
    for si in root:
        if _local(si.tag) != "si":
            continue
        parts: list[str] = []
        for node in si.iter():
            if _local(node.tag) == "t" and node.text:
                parts.append(node.text)
        out.append("".join(parts))
    return out


def _col_index(ref: str) -> int:
    """``"BC12"`` → 列索引（A=1, B=2, …, BC=55）。"""
    idx = 0
    for ch in ref:
        if ch.isalpha():
            idx = idx * 26 + (ord(ch.upper()) - 64)
        else:
            break
    return idx


def _sheet_parts(zf: zipfile.ZipFile) -> list[tuple[str, str]]:
    """按工作簿顺序返回 ``[(表名, zip 内路径), ...]``。"""
    try:
        wb = _safe_xml(zf.read("xl/workbook.xml"))
    except KeyError:
        return []
    rels: dict[str, str] = {}
    try:
        rroot = _safe_xml(zf.read("xl/_rels/workbook.xml.rels"))
        for rel in rroot:
            rid = rel.get("Id") or ""
            target = rel.get("Target") or ""
            if rid:
                rels[rid] = target.lstrip("/")
    except KeyError:
        pass
    sheets: list[tuple[str, str]] = []
    ns_rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    for node in wb.iter():
        if _local(node.tag) != "sheet":
            continue
        title = node.get("name") or "Sheet"
        rid = node.get(f"{{{ns_rel}}}id") or node.get("id") or ""
        target = rels.get(rid, "")
        if not target:
            continue
        if not target.startswith("xl/"):
            target = "xl/" + target
        sheets.append((title, target))
    if sheets:
        return sheets
    # 兜底：workbook.xml 缺 rels 时按文件名顺序取
    names = [n for n in zf.namelist() if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", n)]
    return [(f"Sheet{i}", n) for i, n in enumerate(sorted(names, key=_num_in), 1)]


def _num_in(path: str) -> int:
    m = re.search(r"(\d+)\.xml$", path)
    return int(m.group(1)) if m else 0


def _extract_xlsx(data: bytes) -> str:
    with _open_zip(data) as zf:
        if "xl/workbook.xml" not in zf.namelist():
            raise OfficeError("INVALID_FILE_CONTENT",
                              "该文件是 ZIP 包但不是 Excel 工作簿，请另存为 .xlsx 后重试。")
        shared = _read_shared_strings(zf)
        blocks: list[str] = []
        total_cells = 0
        for title, path in _sheet_parts(zf):
            try:
                blob = zf.read(path)
            except KeyError:
                continue
            root = _safe_xml(blob)
            rows: list[list[str]] = []
            for row_node in root.iter():
                if _local(row_node.tag) != "row":
                    continue
                cells: dict[int, str] = {}
                for c in row_node:
                    if _local(c.tag) != "c":
                        continue
                    total_cells += 1
                    if total_cells > MAX_CELLS:
                        break
                    ctype = c.get("t") or ""
                    ref = c.get("r") or ""
                    value = ""
                    if ctype == "inlineStr":
                        parts = [n.text or "" for n in c.iter() if _local(n.tag) == "t"]
                        value = "".join(parts)
                    else:
                        vnode = None
                        for n in c:
                            if _local(n.tag) == "v":
                                vnode = n
                                break
                        raw = (vnode.text or "") if vnode is not None else ""
                        if ctype == "s":
                            try:
                                value = shared[int(raw)]
                            except (ValueError, IndexError):
                                value = raw
                        elif ctype == "b":
                            value = "TRUE" if raw == "1" else "FALSE"
                        elif ctype == "e":
                            value = raw
                        else:
                            value = raw
                    if value.strip():
                        cells[_col_index(ref)] = value
                if cells:
                    width = max(cells)
                    rows.append([cells.get(i, "") for i in range(1, width + 1)])
                if len(rows) >= MAX_ROWS:
                    break
            block = _rows_to_text(rows)
            if block:
                blocks.append(f"【工作表：{title}】\n{block}")
    return "\n\n".join(blocks)


def _extract_pptx(data: bytes) -> str:
    with _open_zip(data) as zf:
        if "ppt/presentation.xml" not in zf.namelist():
            raise OfficeError("INVALID_FILE_CONTENT",
                              "该文件是 ZIP 包但不是 PowerPoint 演示文稿。")
        names = zf.namelist()
        slides = [n for n in names if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)]
        notes = [n for n in names if re.fullmatch(r"ppt/notesSlides/notesSlide\d+\.xml", n)]
        blocks: list[str] = []
        for i, path in enumerate(sorted(slides, key=_num_in), 1):
            text = _pptx_texts(zf, path)
            if text:
                blocks.append(f"【第 {i} 页】\n{text}")
        for i, path in enumerate(sorted(notes, key=_num_in), 1):
            text = _pptx_texts(zf, path)
            if text:
                blocks.append(f"【第 {i} 页备注】\n{text}")
    return "\n\n".join(blocks)


def _pptx_texts(zf: zipfile.ZipFile, path: str) -> str:
    try:
        root = _safe_xml(zf.read(path))
    except KeyError:
        return ""
    out: list[str] = []
    for node in root.iter():
        if _local(node.tag) == "t" and node.text and node.text.strip():
            out.append(node.text.strip())
    return "\n".join(out)


# ==========================================================================
# csv
# ==========================================================================
def _extract_csv(data: bytes) -> str:
    if len(data) > MAX_OFFICE_BYTES:
        raise OfficeError("FILE_TOO_LARGE",
                          f"文件超过 {MAX_OFFICE_BYTES // (1024 * 1024)} MB 上限。")
    text = _decode_text(data)
    try:
        rows = list(csv.reader(io.StringIO(text)))
    except csv.Error as exc:
        raise OfficeError("INVALID_FILE_CONTENT", f"CSV 结构无法解析：{str(exc)[:60]}")
    return _rows_to_text(rows)


# ==========================================================================
# .doc（CFB + FIB + piece table）
# ==========================================================================
def _fib_table_stream(cfb: CfbFile, wd: bytes) -> bytes:
    flags = struct.unpack_from("<H", wd, 10)[0]
    if (flags >> 8) & 1:
        raise OfficeError("INVALID_FILE_CONTENT",
                          "该 Word 文档已加密，无法提取文本。")
    name = "1Table" if (flags >> 9) & 1 else "0Table"
    return cfb.read_stream(name) or cfb.read_stream("1Table") or cfb.read_stream("0Table") or b""


def _extract_doc(data: bytes) -> str:
    with CfbFile(data) as cfb:
        wd = cfb.read_stream("WordDocument")
        if not wd:
            raise OfficeError("INVALID_FILE_CONTENT", "文档缺少 WordDocument 数据流。")
        ident = struct.unpack_from("<H", wd, 0)[0]
        if ident not in (0xA5EC, 0xA5DC):
            raise OfficeError("INVALID_FILE_CONTENT", "WordDocument 头部标识不符，文件可能已损坏。")
        n_fib = struct.unpack_from("<H", wd, 2)[0]
        tbl = _fib_table_stream(cfb, wd)

    fc_clx, lcb_clx = _locate_clx(wd, tbl)
    if lcb_clx <= 0:
        raise OfficeError("INVALID_FILE_CONTENT", "未找到正文索引（piece table），无法提取。")
    clx = tbl[fc_clx:fc_clx + lcb_clx]
    if len(clx) < lcb_clx:
        raise OfficeError("INVALID_FILE_CONTENT", "正文索引越界，文件可能已损坏。")

    text = _read_pieces(wd, clx)
    cleaned = _clean_word_text(text)
    if not cleaned.strip() and n_fib > 0:
        raise OfficeError("EMPTY_CONTENT", "该 Word 文档未提取到文字内容。")
    return cleaned


def _locate_clx(wd: bytes, tbl: bytes) -> tuple[int, int]:
    """按 Word 97 FIB 布局定位 ``fcClx/lcbClx``（FibRgFcLcb97 的第 33 对）。"""
    if len(wd) < 154:
        return 0, 0
    csw = struct.unpack_from("<H", wd, 32)[0]
    off = 34 + csw * 2
    if off + 2 > len(wd):
        return 0, 0
    cslw = struct.unpack_from("<H", wd, off)[0]
    off = off + 2 + cslw * 4
    if off + 2 > len(wd):
        return 0, 0
    cb = struct.unpack_from("<H", wd, off)[0]
    fc_base = off + 2
    if cb <= 33:
        return 0, 0
    if fc_base + 33 * 8 + 8 > len(wd):
        return 0, 0
    fc_clx, lcb_clx = struct.unpack_from("<II", wd, fc_base + 33 * 8)
    if lcb_clx == 0 or fc_clx + lcb_clx > len(tbl):
        return 0, 0
    return fc_clx, lcb_clx


def _read_pieces(wd: bytes, clx: bytes) -> str:
    """解析 CLX → PlcPcd → 按 piece 取文本（压缩 piece 为 8-bit，否则 UTF-16）。"""
    i = 0
    plc: bytes | None = None
    while i < len(clx):
        tag = clx[i]
        if tag == 1:                      # Prc（属性）→ 跳过
            if i + 3 > len(clx):
                break
            cb = struct.unpack_from("<H", clx, i + 1)[0]
            i += 3 + cb
            continue
        if tag == 2:                      # Pcdt → PlcPcd
            if i + 5 > len(clx):
                break
            lcb = struct.unpack_from("<I", clx, i + 1)[0]
            if lcb < 4 or i + 5 + lcb > len(clx):
                break
            plc = clx[i + 5:i + 5 + lcb]
            break
        break
    if plc is None:
        raise OfficeError("INVALID_FILE_CONTENT", "正文索引结构无法解析（缺少 piece table）。")

    n = (len(plc) - 4) // 12
    if n <= 0:
        return ""
    cps = [struct.unpack_from("<I", plc, k * 4)[0] for k in range(n + 1)]
    out: list[str] = []
    for k in range(n):
        base = (n + 1) * 4 + k * 8
        if base + 8 > len(plc):
            break
        _flags, fc, _prm = struct.unpack_from("<HIH", plc, base)
        compressed = bool(fc & 0x40000000)
        real_fc = fc & 0x3FFFFFFF
        n_chars = cps[k + 1] - cps[k]
        if n_chars <= 0 or real_fc > len(wd):
            continue
        if compressed:
            seg = wd[real_fc:real_fc + n_chars]
            out.append(seg.decode("cp1252", errors="replace"))
        else:
            seg = wd[real_fc:real_fc + n_chars * 2]
            out.append(seg.decode("utf-16-le", errors="replace"))
    return "".join(out)


# Word 文本里的控制字符：\x07 单元格/行结束，\x0c 分页，\x0b 软换行，
# \x13/\x14/\x15 域代码分界，\x01/\x02 图片占位，\x08 绘制对象。
_WORD_CTRL = {
    0x07: "\n", 0x0B: "\n", 0x0C: "\n", 0x0D: "\n",
    0x13: "", 0x14: "", 0x15: "",
}


def _clean_word_text(text: str) -> str:
    """清洗 Word 控制字符与域代码，保留可读正文。"""
    buf: list[str] = []
    for ch in text:
        code = ord(ch)
        if ch in ("\r", "\n", "\t"):
            buf.append("\n" if ch == "\r" else ch)
        elif code in _WORD_CTRL:
            buf.append(_WORD_CTRL[code])
        elif code < 0x20:
            continue
        else:
            buf.append(ch)
    out = "".join(buf)
    out = re.sub(r"[ \t]+\n", "\n", out)
    out = re.sub(r"\n{3,}", "\n\n", out)
    return out


# ==========================================================================
# .xls（CFB + BIFF8）
# ==========================================================================
def _biff_records(stream: bytes):
    """按 BIFF 记录切分，产出 ``(record_id, payload)``。"""
    off = 0
    n = 0
    size = len(stream)
    while off + 4 <= size:
        rid, sz = struct.unpack_from("<HH", stream, off)
        off += 4
        if off + sz > size:
            break
        yield rid, stream[off:off + sz]
        off += sz
        n += 1
        if n > 400_000:
            break


def _sst_strings(records: list[tuple[int, bytes]]) -> list[str]:
    """解析 BIFF8 共享字符串表（SST + 其后的 CONTINUE），返回字符串列表。"""
    segs: list[bytes] = []
    started = False
    for rid, payload in records:
        if rid == 0x00FC or rid == 0x0193:      # SST / EXTSST
            if rid == 0x0193:
                continue
            segs = [payload]
            started = True
        elif started and rid == 0x003C:          # CONTINUE
            segs.append(payload)
        elif started:
            break
    if not segs:
        return []

    total = struct.unpack_from("<I", segs[0], 0)[0] if len(segs[0]) >= 8 else 0
    unique = struct.unpack_from("<I", segs[0], 4)[0] if len(segs[0]) >= 8 else 0
    limit = min(unique or total, 500_000)

    seg_i = 0
    pos = 8                                  # 跳过 SST 头部的两个计数

    def _next_seg() -> bool:
        nonlocal seg_i, pos
        if seg_i + 1 >= len(segs):
            return False
        seg_i += 1
        pos = 0
        return True

    out: list[str] = []
    for _ in range(limit):
        # ---- 读 cch(2) + grbit(1) ----
        while pos + 3 > len(segs[seg_i]):
            if not _next_seg():
                return out
        cch = struct.unpack_from("<H", segs[seg_i], pos)[0]
        grbit = segs[seg_i][pos + 2]
        pos += 3
        high = bool(grbit & 0x01)
        rich = bool(grbit & 0x08)
        ext = bool(grbit & 0x04)

        n_runs = 0
        cb_ext = 0
        if rich:
            while pos + 2 > len(segs[seg_i]):
                if not _next_seg():
                    return out
            n_runs = struct.unpack_from("<H", segs[seg_i], pos)[0]
            pos += 2
        if ext:
            while pos + 4 > len(segs[seg_i]):
                if not _next_seg():
                    return out
            cb_ext = struct.unpack_from("<I", segs[seg_i], pos)[0]
            pos += 4

        # ---- 读字符串本体（可能跨 CONTINUE，每段开头重读一个编码字节）----
        chars: list[str] = []
        remaining = cch
        while remaining > 0:
            avail = len(segs[seg_i]) - pos
            if avail <= 0:
                if not _next_seg():
                    break
                high = bool(segs[seg_i][pos] & 0x01)
                pos += 1
                continue
            if high:
                take = min(remaining, avail // 2)
                if take <= 0:
                    if not _next_seg():
                        break
                    high = bool(segs[seg_i][pos] & 0x01)
                    pos += 1
                    continue
                chars.append(segs[seg_i][pos:pos + take * 2].decode("utf-16-le",
                                                                    errors="replace"))
                pos += take * 2
            else:
                take = min(remaining, avail)
                chars.append(segs[seg_i][pos:pos + take].decode("cp1252",
                                                                errors="replace"))
                pos += take
            remaining -= take
            if remaining > 0:
                if not _next_seg():
                    break
                if pos < len(segs[seg_i]):
                    high = bool(segs[seg_i][pos] & 0x01)
                    pos += 1
        out.append("".join(chars))

        if rich and n_runs:
            pos += n_runs * 4
        if ext and cb_ext:
            pos += cb_ext
        while pos > len(segs[seg_i]):
            pos -= len(segs[seg_i])
            if not _next_seg():
                break
    return out


#: RK 数值的"除以 100"标志。
_RK_100 = 100.0


def _rk_value(rk: int) -> str:
    """解码 RK 数值（单元格里的紧凑数字格式）。

    RK 的位布局：bit0=是否除以 100，bit1=是否整数，
    **其余 30 位是 IEEE754 双精度的最高 30 位**（低 34 位为 0）。
    """
    rk &= 0xFFFFFFFF
    is_int = bool(rk & 0x02)
    div100 = bool(rk & 0x01)
    if is_int:
        val = float(rk >> 2)
    else:
        # ⚠️ 不能直接把 (rk>>2) 当 32 位整数用：它是双精度的**高 30 位**，
        # 需要左移 34 位补齐低 34 个 0 才能喂给 struct 解出正确数值。
        hi30 = rk >> 2
        bits = hi30 << 34
        val = struct.unpack("<d", struct.pack("<Q", bits))[0]
    if div100:
        val /= _RK_100
    if val == int(val) and abs(val) < 1e15:
        return str(int(val))
    return f"{val:g}"


def _extract_xls(data: bytes) -> str:
    with CfbFile(data) as cfb:
        stream = cfb.read_stream("Workbook") or cfb.read_stream("Book")
    if not stream:
        raise OfficeError("INVALID_FILE_CONTENT", "Excel 文件缺少 Workbook 数据流。")

    records = list(_biff_records(stream))
    if not records:
        raise OfficeError("INVALID_FILE_CONTENT", "Excel 数据流为空或结构损坏。")
    first_id = records[0][0]
    if first_id not in (0x0809, 0x0009):
        raise OfficeError("INVALID_FILE_CONTENT", "Excel 数据流起始记录异常。")

    sst = _sst_strings(records)
    sheets = _xls_sheets(records, sst)
    if not sheets:
        # 没有单元格记录时（如仅有 SST），退化为直接输出 SST 内容
        if sst:
            return "\n".join(s for s in sst if s.strip())
        raise OfficeError("EMPTY_CONTENT", "该 Excel 文件未提取到文字内容。")

    blocks: list[str] = []
    for idx, (title, rows) in enumerate(sheets, 1):
        block = _rows_to_text(rows)
        if block:
            blocks.append(f"【工作表：{title or f'Sheet{idx}'}】\n{block}")
    return "\n\n".join(blocks)


def _xls_sheets(records: list[tuple[int, bytes]], sst: list[str]) -> list[tuple[str, list[list[str]]]]:
    """遍历 BIFF 记录，按工作表聚合单元格为二维行。"""
    # BOUNDSHEET(0x0085) 记录在 globals 区，给出各表名（顺序与数据流一致）
    names: list[str] = []
    for rid, payload in records:
        if rid == 0x0085 and len(payload) >= 8:
            try:
                cch = payload[6]
                flags = payload[7]
                nbytes = cch * 2 if (flags & 0x01) else cch
                raw = payload[8:8 + nbytes]
                names.append(raw.decode("utf-16-le" if (flags & 0x01) else "cp1252",
                                        errors="replace"))
            except Exception:  # noqa: BLE001
                names.append("")

    sheets: list[tuple[str, list[list[str]]]] = []
    cur_rows: dict[int, dict[int, str]] = {}
    sheet_no = 0
    cells_seen = 0

    def _flush():
        nonlocal cur_rows
        if cur_rows:
            ordered = []
            for r in sorted(cur_rows):
                cells = cur_rows[r]
                width = max(cells) if cells else 0
                ordered.append([cells.get(i, "") for i in range(1, width + 1)])
            title = names[sheet_no - 1] if 0 < sheet_no <= len(names) else f"Sheet{sheet_no}"
            sheets.append((title, ordered))
        cur_rows = {}

    for rid, payload in records:
        if rid == 0x0809 and len(payload) >= 4:
            # BOF：dt=0x0010 表示 worksheet 子流开始
            dt = struct.unpack_from("<H", payload, 2)[0]
            if dt == 0x0010:
                sheet_no += 1
                cur_rows = {}
            continue
        if rid == 0x000A:      # EOF
            continue
        if rid == 0x00FD and len(payload) >= 10:      # LABELSST
            row, col, _xf, isst = struct.unpack_from("<HHHI", payload, 0)
            if 0 <= isst < len(sst):
                cur_rows.setdefault(row + 1, {})[col + 1] = sst[isst]
        elif rid == 0x0204 and len(payload) >= 8:     # LABEL（BIFF5 兼容）
            row, col, _xf, cch = struct.unpack_from("<HHHH", payload, 0)
            flags = payload[8] if len(payload) > 8 else 0
            nbytes = cch * 2 if (flags & 0x01) else cch
            raw = payload[9:9 + nbytes]
            cur_rows.setdefault(row + 1, {})[col + 1] = raw.decode(
                "utf-16-le" if (flags & 0x01) else "cp1252", errors="replace")
        elif rid == 0x027E and len(payload) >= 10:    # RK
            row, col, _xf, rk = struct.unpack_from("<HHHI", payload, 0)
            cur_rows.setdefault(row + 1, {})[col + 1] = _rk_value(rk)
        elif rid == 0x0203 and len(payload) >= 14:    # NUMBER
            row, col, _xf, num = struct.unpack_from("<HHHd", payload, 0)
            cur_rows.setdefault(row + 1, {})[col + 1] = (
                str(int(num)) if num == int(num) and abs(num) < 1e15 else f"{num:g}")
        elif rid == 0x00BD and len(payload) >= 6:     # MULRK
            row, col_first = struct.unpack_from("<HH", payload, 0)
            body = payload[4:-2]
            for k in range(0, len(body) - 5, 6):
                _x, rk = struct.unpack_from("<HI", body, k)
                cur_rows.setdefault(row + 1, {})[col_first + k // 6 + 1] = _rk_value(rk)
        elif rid == 0x0205 and len(payload) >= 8:     # BOOLERR
            row, col, _xf, val = struct.unpack_from("<HHHB", payload, 0)
            cur_rows.setdefault(row + 1, {})[col + 1] = "TRUE" if val else "FALSE"
        elif rid == 0x0207 and len(payload) >= 3:     # STRING（公式结果）
            pass
        else:
            continue
        cells_seen += 1
        if cells_seen > MAX_CELLS:
            break

    _flush()
    return sheets


# ==========================================================================
# .ppt（CFB + PowerPoint Document 记录树）
# ==========================================================================
def _extract_ppt(data: bytes) -> str:
    with CfbFile(data) as cfb:
        stream = cfb.read_stream("PowerPoint Document")
    if not stream:
        raise OfficeError("INVALID_FILE_CONTENT", "PowerPoint 文件缺少演示文稿数据流。")

    # ⚠️ **只取 Slide(1006) 容器的文本**，不取 MainMaster(1016) / SlideLayout(1008)。
    # 后两者是母版与版式里的**占位提示语**（"单击以编辑标题文本格式"等），
    # 每份 97-2003 演示文稿都带这几句 —— 若一并提取，会往知识库里灌入
    # 大量与资料内容无关的模板文字，污染检索（实测 p.ppt 中占 138 字里的 100 字）。
    slides: list[list[str]] = []
    _ppt_collect_slides(stream, slides, 0, False)
    blocks: list[str] = []
    for i, texts in enumerate(slides, 1):
        uniq: list[str] = []
        seen: set[str] = set()
        for t in texts:
            for piece in t.replace("\r", "\n").split("\n"):
                s = piece.strip()
                if not s or s in seen:
                    continue
                seen.add(s)
                uniq.append(s)
        if uniq:
            blocks.append(f"【第 {i} 页】\n" + "\n".join(uniq))
    return "\n\n".join(blocks)


def _ppt_collect_slides(buf: bytes, out: list[list[str]], depth: int,
                        in_slide: bool) -> None:
    """遍历记录树，把每个 ``Slide`` 容器内的 TextAtom 聚成一个列表。

    ``in_slide`` 记录"当前是否已进入某个 Slide 容器"——**进入后便一路透传**，
    这样嵌套在 Slide 更深层容器里的正文也能被收上来。
    """
    off = 0
    n = len(buf)
    guard = 0
    while off + 8 <= n:
        ver_inst, rtype, rlen = struct.unpack_from("<HHI", buf, off)
        ver = ver_inst & 0x0F
        body = buf[off + 8:off + 8 + rlen]
        if len(body) < rlen:
            break
        if rtype == 1006 and ver == 15:               # Slide 容器
            texts: list[str] = []
            out.append(texts)
            _ppt_collect_slides(body, out, depth + 1, True)
            # 该 Slide 内部已单独成组，跳过下面的通用递归，避免重复收集
        elif in_slide:
            if rtype in (4000, 4008) and rlen > 0:    # TextChars / TextBytes
                try:
                    text = (body.decode("utf-16-le") if rtype == 4000
                            else body.decode("cp1252", errors="replace"))
                except UnicodeDecodeError:
                    text = body.decode("utf-16-le", errors="replace")
                if text.strip() and out:
                    out[-1].append(text)
            elif ver == 15 and depth < 16 and rlen > 0:
                _ppt_collect_slides(body, out, depth + 1, True)
        elif ver == 15 and depth < 8 and rlen > 0:
            # 尚未进入 Slide：继续向下找（Document / 其它容器）
            _ppt_collect_slides(body, out, depth + 1, False)
        off += 8 + rlen
        guard += 1
        if guard > 300_000:
            return


# ==========================================================================
# RTF（.doc 伪装常见）—— 简化纯文本抽取
# ==========================================================================
def _extract_rtf(data: bytes) -> str:
    """从 RTF 抽取纯文本。

    **刻意简化**：只处理 ``\\'hh`` 转义、``\\uN`` Unicode 与分组，跳过
    字体表/颜色表/图片等目标组。目的只是让官网上的 RTF 资料可被检索，
    不追求完整还原排版。
    """
    if len(data) > MAX_OFFICE_BYTES:
        raise OfficeError("FILE_TOO_LARGE", "RTF 文件超过体积上限。")
    text = data.decode("latin-1", errors="replace")
    return _rtf_to_text(text)


#: 这些目标组的内容不是正文，直接跳过（按 MS-RTF 的 destination 规则）。
_RTF_SKIP_DEST = {
    "fonttbl", "colortbl", "stylesheet", "info", "pict", "object",
    "themedata", "colorschememapping", "latentstyles", "datastore",
    "header", "footer", "footnote", "annotation", "bkmkstart", "bkmkend",
    "listtable", "listoverridetable", "rsidtbl", "generator", "filetbl",
    "xmlnstbl", "mmathPr", "fldinst",
}


def _rtf_to_text(src: str) -> str:
    out: list[str] = []
    i = 0
    n = len(src)
    depth = 0
    skip_depth = -1
    while i < n:
        ch = src[i]
        if ch == "\\":
            if i + 1 >= n:
                break
            nxt = src[i + 1]
            if nxt == "*":                       # \* 跳过未知目标组
                if skip_depth < 0:
                    skip_depth = depth
                i += 2
                continue
            if nxt == "'":                       # \'hh 单字节（当前代码页，取 cp1252）
                hexs = src[i + 2:i + 4]
                try:
                    out.append(bytes([int(hexs, 16)]).decode("cp1252"))
                except ValueError:
                    pass
                i += 4
                continue
            if nxt == "u":                       # \uN  Unicode 码点
                j = i + 2
                sign = 1
                if j < n and src[j] == "-":
                    sign = -1
                    j += 1
                num = ""
                while j < n and src[j].isdigit():
                    num += src[j]
                    j += 1
                if num:
                    code = sign * int(num)
                    if code < 0:
                        code += 65536
                    out.append(chr(code))
                # 跳过 \uN 之后的可选替代字符（\ucN 指定数量，默认 1）
                if j < n and src[j] == " ":
                    j += 1
                j += 1
                i = j
                continue
            if nxt in "\\{}":                    # 转义的字面字符
                out.append(nxt)
                i += 2
                continue
            # 控制字：收集字母，后接可选数字与分隔空格
            j = i + 1
            word = ""
            while j < n and src[j].isalpha():
                word += src[j]
                j += 1
            param = ""
            if j < n and (src[j] == "-" or src[j].isdigit()):
                while j < n and (src[j] == "-" or src[j].isdigit()):
                    param += src[j]
                    j += 1
            if j < n and src[j] == " ":
                j += 1
            if word in _RTF_SKIP_DEST and skip_depth < 0:
                skip_depth = depth
            elif word in ("par", "line", "sect", "row"):
                if skip_depth < 0:
                    out.append("\n")
            elif word == "tab":
                if skip_depth < 0:
                    out.append("\t")
            elif word == "cell":
                if skip_depth < 0:
                    out.append(" | ")
            i = j
            continue
        if ch == "{":
            depth += 1
            i += 1
            continue
        if ch == "}":
            if skip_depth >= 0 and depth <= skip_depth:
                skip_depth = -1
            depth -= 1
            i += 1
            continue
        if ch == "\r" or ch == "\n":
            i += 1
            continue
        if skip_depth < 0:
            out.append(ch)
        i += 1

    text = "".join(out)
    text = re.sub(r"[ \t]{2,}", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


__all__ = [
    "MAX_OFFICE_BYTES", "OfficeError", "SUPPORTED_EXTS", "cfb_readable",
    "extract_office_text", "looks_like_rtf", "sniff_ole_kind", "supported_kind",
]
