# -*- coding: utf-8 -*-
"""采集编排：扫描 → 清单 → 人工确认 → **复用既有导入管线**（规格书第三/六/七条）。

本模块是整个功能里唯一"把网站与知识库连起来"的地方，因此纪律最严：

三件**绝不做**的事
------------------
1. **绝不在扫描阶段写正式索引**（规格书第七条第 3 点）。
   扫描只做两件事：发现 URL、下载到临时目录。向量化与索引提交**只在
   用户确认之后**发生。
2. **绝不自建向量库或关键词索引**（规格书第七条）。
   入库一律走 :func:`app.kb.ingest_files` —— 它内部即
   ``build_index(append=True)`` → ``prepare_append``（写前体检 + 同名去重）
   → ``_commit_index``（备份 + 原子替换 + FTS 同步）。
3. **绝不删除/覆盖已有资料**（规格书第七条第 2 点）。
   本模块**没有任何删除知识库内容的代码路径**；``FILE_STALE``（内容变化）
   只标注状态，不自动移除旧内容（规格书第六条明确要求）。

去重的两个层次（规格书第六条）
------------------------------
- **同一任务内**：下载后算 SHA-256，若本次任务里已出现过同哈希，标
  ``duplicate``，**不再下载第二次**、更不重复 Embedding。
- **跨任务**：在采集状态库里按 SHA-256 查历史记录；命中即跳过。
- **与正式库**：比对 :func:`app.kb.indexed_files` 的文件名（权威判据）。
  ⚠️ 这里有一个必须说清的**局限**：``kb`` 的索引元数据只有 5 个字段
  （``doc_id/filename/page/chunk_index/text``），**没有内容哈希**。
  所以"库里已有同名文件"只能证明**同名**，不能证明**同内容**。
  本模块据此的处置是：**同名 → 标为待确认的重复，默认不勾选，
  但允许用户手动勾上**（因为"同名不同内容"确实存在，比如学校每年更新的
  招生简章）。真正的"同名同内容"要等元数据加上哈希后才能自动判定。
"""
from __future__ import annotations

import hashlib
import os
import re
import time
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path

from app.webcollect import discover, fetch, safety
from app.webcollect.fetch import CrawlPolicy, Fetcher
from app.webcollect.safety import SiteScope
from app.webcollect.store import (
    DUP_SOURCE_HISTORY, DUP_SOURCE_KB, DUP_SOURCE_TASK,
    FILE_DISCOVERED, FILE_DOWNLOADED, FILE_DUPLICATE, FILE_FAILED,
    FILE_IMPORTED, FILE_STALE, FILE_UNSUPPORTED,
    TASK_DONE, TASK_READY, TASK_SCANNING, TASK_STOPPED, CollectorStore,
)
#: ⚠️ ``FILE_SKIPPED``（"用户未勾选"）刻意**不**在这里导入 —— 它不是一个
#: 会落库的状态。"未勾选"完全由导入调用时传入的 ``urls`` 集合表达，
#: 结果结构里的 ``skipped`` 列表就是按集合差算出来的（见 ``import_selected``）。
#: 一旦某处把 ``FILE_SKIPPED`` 写进 found_file，界面上就会出现一个
#: 永远为 0、却让人以为"有东西没选中"的统计口径。

#: 临时目录名（落在用户数据目录下，与正式索引分开）。
TEMP_DIR_NAME = "webcollect_tmp"

#: 允许下载的 MIME 前缀（"不信任扩展名"的第一层 —— 第二层是魔数校验）。
_OK_MIME_PREFIXES = (
    "application/pdf", "application/x-pdf",
    "text/plain", "text/markdown", "text/x-markdown",
    "application/msword",
    "application/vnd.openxmlformats-officedocument.",
    "application/vnd.ms-", "application/zip", "application/octet-stream",
)

#: 同名文件清理用的安全字符集（**不信任服务器给的文件名**）。
_UNSAFE_NAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def temp_root() -> Path:
    import config
    return config.data_dir() / TEMP_DIR_NAME


def safe_filename(name: str, *, fallback: str = "download") -> str:
    """把服务端给的文件名净化成**安全的本地文件名**。

    规格书第五条第 4 点："临时路径须安全校验"。这里做三件事：
    剥离任何路径成分（防 `../../`）、去掉非法字符（防 Windows 写不出）、
    限长并处理保留名（防 `CON`/`NUL` 之类在 Windows 上莫名失败）。
    """
    base = urllib.parse.unquote(name or "").replace("\\", "/")
    base = base.rsplit("/", 1)[-1]
    base = _UNSAFE_NAME.sub("_", base).strip().strip(".")
    if not base:
        base = fallback
    stem, dot, ext = base.rpartition(".")
    if not dot:
        stem, ext = base, ""
    # Windows 保留设备名
    if stem.upper() in {"CON", "PRN", "AUX", "NUL", "COM1", "COM2", "COM3",
                        "COM4", "LPT1", "LPT2", "LPT3"}:
        stem = f"_{stem}"
    keep_stem = stem[:80] or fallback
    keep_ext = ("." + ext[:12]) if ext else ""
    return keep_stem + keep_ext


def filename_from_url(url: str) -> str:
    """从 URL **路径末段**推断文件名（不看 Content-Disposition）。

    2026-11-30 修正：旧文档字符串写的是「优先 Content-Disposition」，但本函数
    只拿到一个 URL，**根本无从读取响应头**——这是把愿望写成了实现。
    响应头那条路由 :func:`filename_from_disposition` +
    :func:`_name_from_disposition` 负责，两条路各司其职。
    """
    p = urllib.parse.urlsplit(url)
    seg = urllib.parse.unquote(p.path.rsplit("/", 1)[-1])
    if not seg or "." not in seg:
        # 没有扩展名的路径：用最后一节（扩展名由调用方按响应头/真实格式决定）
        seg = seg or "index"
    return safe_filename(seg)


#: RFC 6266 / RFC 5987 的两种写法：
#:   ``filename*=UTF-8''%E5%B9%B4%E6%8A%A5.pdf``（带字符集，百分号编码）
#:   ``filename="年度报告.pdf"`` 或 ``filename=report.pdf``
_DISPO_STAR = re.compile(r"filename\*\s*=\s*([^']*)'([^']*)'([^;]+)", re.IGNORECASE)
_DISPO_PLAIN = re.compile(r'filename\s*=\s*"([^"]*)"'
                          r"|filename\s*=\s*([^;]+)", re.IGNORECASE)


def filename_from_disposition(header: str) -> str:
    """从 ``Content-Disposition`` 里取出文件名；取不到就返回空串（**不猜、不编**）。

    为什么值得做：``/download?id=7`` 这类下载接口的 URL 末段没有扩展名，而
    :func:`verify_actual_format` 要求**扩展名与真实内容一致**，于是服务器明明
    在响应头里给了 ``filename="年度报告.pdf"``，一份正确的 PDF 却会被判成
    「内容实际是 PDF，但扩展名是 (无)」而拒收。信息本来就在手上。

    **安全性**：本函数只负责"取出来"，**不负责"信任"**。返回值必须再过
    :func:`safe_filename`（调用方 :func:`_name_from_disposition` 已如此），
    否则一个 ``filename="../../evil.sh"`` 就能把文件写到临时目录之外。
    这里刻意**只**解 ``filename*`` 的百分号编码（RFC 5987 要求），
    ``filename=`` 原样返回——旧式服务器会自行编码普通文件名，
    那一步交给 :func:`safe_filename` 里已有的 unquote 处理。
    """
    if not header:
        return ""
    m = _DISPO_STAR.search(header)
    if m:
        charset = (m.group(1) or "").strip() or "utf-8"
        # group(2) 是语言标记（如 zh-CN），对文件名没有影响，故不使用
        try:
            return urllib.parse.unquote(m.group(3).strip(), encoding=charset,
                                        errors="replace").strip()
        except (LookupError, ValueError):
            # 服务器写了个不认识的字符集名：退回 UTF-8，而不是抛错终止整轮采集
            return urllib.parse.unquote(m.group(3).strip(),
                                        encoding="utf-8", errors="replace").strip()
    m = _DISPO_PLAIN.search(header)
    if m:
        return (m.group(1) if m.group(1) is not None else (m.group(2) or "")).strip()
    return ""


def sha256_of(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_of_file(path: str | Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for blk in iter(lambda: fh.read(1 << 20), b""):
            h.update(blk)
    return h.hexdigest()


# ---------------------------------------------------------------- 真实格式


#: 魔数表（"检查实际格式，不信任扩展名"，规格书第五条第 4 点第 5 项）。
_MAGIC: tuple[tuple[bytes, str], ...] = (
    (b"%PDF", "pdf"),
    (b"PK\x03\x04", "zip"),      # docx/xlsx/pptx 都是 zip 容器，需再细分
    (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1", "ole"),  # 旧版 doc/xls/ppt
    (b"{\\rtf", "rtf"),
)

#: 文本类的"像不像 HTML"判据。**必须在文本判定之前用**：
#: 否则 ``<html>not a pdf</html>`` 会被判成"合法文本"而放行 —— 这正是
#: 把 ``.pdf`` 改名成 HTML 的最常见伪装形态。
_HTML_MARKERS = (b"<!doctype", b"<html", b"<head", b"<body", b"<meta",
                 b"<title", b"<div", b"<?xml")


def verify_actual_format(data: bytes, claimed_ext: str) -> tuple[bool, str, str]:
    """**按内容判定真实格式**，返回 ``(是否可用, 真实格式, 说明)``。

    规格书要求"不信任扩展名，检查实际格式"。这里对第一版支持的格式逐一判定，
    并**明确区分三种结论**：

    - 可用（真实格式与扩展名相符，或可正确识别）；
    - 格式与扩展名不符（记 ``mismatch``，**不导入**并如实告知）；
    - 无法识别（记 ``unknown``，不猜）。

    为什么要自己写而不是用 ``python-magic``：本项目**零新增依赖**的约束，
    且这几种格式的魔数足够稳定，几十行就能覆盖。
    """
    if not data:
        return False, "empty", "内容为空"
    real = _sniff(data)
    ext = (claimed_ext or "").lower()

    if real == "pdf":
        if ext != ".pdf":
            return False, "pdf", f"内容实际是 PDF，但扩展名是 {ext or '(无)'}"
        return True, "pdf", ""

    if real == "zip":
        kind = _sniff_ooxml(data)
        if kind == "docx":
            if ext != ".docx":
                return False, "docx", f"内容实际是 Word 文档(.docx)，但扩展名是 {ext}"
            return True, "docx", ""
        if kind == "macro":
            # ⚠️ 含宏文档：**明文拒绝**（规格书第五条第 4 点："不执行程序/宏/脚本"）
            return False, "macro", ("检测到含宏（VBA）的 Office 文档，"
                                    "出于安全原因不予导入")
        if kind == "xlsx":
            # 2026-11-22：xlsx 已具备解析能力（openpyxl → 行文本，不污染检索）。
            # 扩展名不符仍按"格式不符"处理，不迁就扩展名。
            if ext != ".xlsx":
                return False, "xlsx", f"内容实际是 Excel 工作簿(.xlsx)，但扩展名是 {ext}"
            return True, "xlsx", ""
        if kind == "pptx":
            if ext != ".pptx":
                return False, "pptx", f"内容实际是 PowerPoint(.pptx)，但扩展名是 {ext}"
            return True, "pptx", ""
        return False, "zip", "内容是压缩包（非支持的文档格式），已跳过"

    if real == "ole":
        # 2026-11-22：旧版二进制 Office 已具备解析能力（自研 CFB + 各格式记录解析）。
        # ⚠️ 必须**按内容**再判一次子类型：`.doc` 里装 Workbook 流的真实存在，
        # 只信扩展名会给出错误的能力判断。
        sub = _sniff_ole_subtype(data)
        if sub == "broken":
            # 签名是 CFB 但结构坏了 → 该份失败（不是"这类格式不支持"）
            return False, "broken", "复合文档结构损坏，无法解析"
        if sub == "ole":
            return False, "ole", ("内容是旧版 Office 二进制格式，"
                                  "但内部结构既非 Word/Excel/PowerPoint，仅登记不导入")
        want = {"doc": ".doc", "xls": ".xls", "ppt": ".ppt"}[sub]
        if ext in (want, ".rtf"):
            # 扩展名与内容同类即可放行。**不强制字节级一致**：97-2003 时代
            # .doc/.xls/.ppt 的扩展名存在历史混用，内容判型才是权威依据。
            return True, sub, ""
        return False, sub, f"内容实际是旧版 {sub.upper()} 文档，但扩展名是 {ext}"

    if real == "rtf":
        # RTF 富文本：可提取纯文本入库（官网上 .doc 里装 RTF 很常见）
        if ext in (".rtf", ".doc", ""):
            return True, "rtf", ""
        return False, "rtf", f"内容实际是 RTF 富文本，但扩展名是 {ext}"

    # ---- HTML 伪装检查：**必须早于文本判定** ----
    if _looks_like_html(data):
        if ext in (".html", ".htm", ".xhtml", ""):
            return True, "html", ""
        return False, "html", (f"内容实际是网页(HTML)，但扩展名是 {ext}"
                               "——可能是登录/拦截页或被改名的假文件，已拒绝")

    # 文本类：无魔数，靠"能否解码 + 是否含大量二进制"判断
    if ext in (".txt", ".md"):
        if _looks_like_text(data):
            return True, "text", ""
        return False, "binary", "内容不是可识别的文本（疑似二进制文件被改名）"
    if ext in (".csv",):
        # 2026-11-22：CSV 已可解析入库（行转文本）。仍做基本可读性判定，
        # 防止把二进制文件改名成 .csv 混进来。
        if _looks_like_text(data):
            return True, "csv", ""
        return False, "binary", "内容不是可识别的文本（疑似二进制文件改名成 .csv）"
    if ext in discover.UNSUPPORTED_REASON:
        return False, ext.lstrip("."), discover.UNSUPPORTED_REASON[ext]

    if _looks_like_text(data):
        return True, "text", ""
    return False, "unknown", f"无法识别的文件格式（扩展名 {ext or '(无)'}）"


def _looks_like_html(data: bytes) -> bool:
    """粗判是否 HTML。

    **只认"开头就是 HTML 标记"**，不做全文搜索 —— 理由见下：
    ``.md`` / ``.txt`` 里完全可能出现 ``<div>`` 这样的示例代码，全文搜索会把
    正常的文本资料误判成伪装 HTML 而拒之门外。而真正的 HTML 文件（包括被
    改名成 ``.pdf`` 的那种）**几乎总以 ``<!doctype`` 或 ``<html`` 开头**
    （前面最多有 BOM 与空白）。收紧到"开头"，误杀风险远小于漏判风险。
    """
    head = data[:4096].lstrip(b"\xef\xbb\xbf\r\n\t ").lower()
    return any(head.startswith(m) for m in _HTML_MARKERS)


def _sniff_ole_subtype(data: bytes) -> str:
    """判定 CFB 复合文档的内部子类型：``doc`` / ``xls`` / ``ppt`` / ``ole`` / ``broken``。

    **按内容（内部流名）判型**，不看扩展名 —— 采集来的文件扩展名不可信：
    ``.doc`` 里装 ``Workbook`` 流的真实情况存在。实现复用
    :mod:`app.utils.office_text`（与解析层共用同一判据，杜绝两处口径漂移）。

    返回值 ``broken`` 表示"签名是 CFB 但结构损坏"——它与 ``ole``（结构完好、
    只是类型不认识）**语义不同**，调用方据此区分「该份失败」与「能力不支持」。
    """
    try:
        from app.utils.office_text import cfb_readable, sniff_ole_kind
        kind = sniff_ole_kind(data)
        if kind == "ole" and not cfb_readable(data):
            return "broken"
        return kind or "ole"
    except Exception:  # noqa: BLE001 - 判型失败按"未知 ole"处理，不猜
        return "ole"


UNSUPPORTED_MSG_XLSX = ("Excel 工作簿(.xlsx) 是二维表，切块会污染检索，"
                        "本版本不导入知识库")
UNSUPPORTED_MSG_CSV = "CSV 是二维表，切块会污染检索，本版本不导入知识库"


def _sniff(data: bytes) -> str:
    for magic, name in _MAGIC:
        if data.startswith(magic):
            return name
    return ""


def _sniff_ooxml(data: bytes) -> str:
    """在 zip 容器里找标志性路径，区分 docx / xlsx / pptx。"""
    import io
    import zipfile
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            names = {n.lower() for n in zf.namelist()}
            if any(n.startswith("vbaproject.bin") or n.endswith("vbaproject.bin")
                   for n in names):
                return "macro"
            if "word/document.xml" in names:
                return "docx"
            if "xl/workbook.xml" in names:
                return "xlsx"
            if "ppt/presentation.xml" in names:
                return "pptx"
    except Exception:  # noqa: BLE001 - 损坏的 zip
        return ""
    return ""


def _looks_like_text(data: bytes) -> bool:
    """粗判是否文本：无 NUL 字节，且能在 utf-8/gb18030 下解码。"""
    sample = data[:65536]
    if b"\x00" in sample:
        return False
    for enc in ("utf-8", "gb18030"):
        try:
            sample.decode(enc)
            return True
        except UnicodeDecodeError:
            continue
    # 只看截断会不会切在多字节字符中间：允许最后一小段解不出
    try:
        sample[:-4].decode("utf-8")
        return True
    except UnicodeDecodeError:
        return False


# ---------------------------------------------------------------- 扫描编排


@dataclass
class ScanReport:
    """一次扫描的真实结果（**全部取自数据库明细，不是累加臆测**）。"""

    task_id: str
    entry_url: str
    status: str
    pages_visited: int = 0
    pages_failed: int = 0
    files_found: int = 0
    stop_reason: str = ""
    policy: dict = field(default_factory=dict)
    scope_text: str = ""
    page_errors: list[dict] = field(default_factory=list)
    unsupported: list[dict] = field(default_factory=list)
    sitemaps: list[str] = field(default_factory=list)
    robots_note: str = ""


class Collector:
    """网站采集器（**面向一次任务**）。

    生命周期::

        c = Collector(store=..., policy=...)
        c.start(entry_url, allow_subdomains=True)   # 建任务
        rep = c.scan()                              # 发现 + 下载到临时目录
        # —— 用户在这里看清单、勾选 ——
        res = c.import_selected(urls)               # 复用 kb.ingest_files
    """

    def __init__(self, *, store: CollectorStore | None = None,
                 policy: CrawlPolicy | None = None,
                 allowed_private: set[str] | None = None,
                 allowed_ports: tuple[int, ...] | None = None,
                 require_https: bool = False,
                 on_event=None):
        self.store = store or CollectorStore()
        self.policy = (policy or CrawlPolicy()).clamped()
        #: **仅供本地模拟站测试**：见 :mod:`app.webcollect.safety` 的说明。
        #: 生产路径下它恒为空集（环境变量未设）。
        self.allowed_private = set(allowed_private or safety.private_allow_from_env())
        #: 未显式给出时回落到环境变量（**同样只在测试开关打开时生效**）。
        #: 这样界面（自建 Collector，调用方注入不进来）与测试走的是**同一个
        #: 端口来源**，不会出现"界面那侧漏认端口"的两套口径。
        self.allowed_ports = (allowed_ports if allowed_ports is not None
                              else safety.allowed_ports_from_env())
        self.require_https = require_https
        self._on_event = on_event
        self.task_id: str = ""
        self.scope: SiteScope | None = None
        self.fetcher: Fetcher | None = None
        #: 本次任务内已见过的内容指纹 → 首次出现的 URL（任务内去重）
        self._seen_sha: dict[str, str] = {}

    # ---- 事件 ----

    def _emit(self, kind: str, **info) -> None:
        if self._on_event is None:
            return
        try:
            self._on_event(kind, info)
        except Exception:  # noqa: BLE001
            pass

    # ---- 启动 ----

    def start(self, entry_url: str, *, allow_subdomains: bool = True,
              extra_hosts: list[str] | None = None,
              include_parent_of_www: bool = True) -> str:
        """建立任务并确定**站点范围**。

        ⚠️ 入口 URL 也要过安全校验 —— 规格书第五条第 4 点明确要求
        "不要因为目标网站是学校官网就跳过安全检查"。
        此时范围还没建立（``scope=None``），只做通用安全校验。
        """
        target = safety.validate_url(
            entry_url, allowed_ports=self.allowed_ports,
            require_https=self.require_https, resolve=True,
            allowed_private=self.allowed_private)

        self.scope = SiteScope(
            entry_host=target.host,
            extra_hosts=tuple(extra_hosts or ()),
            allow_subdomains=bool(allow_subdomains),
            include_parent_of_www=bool(include_parent_of_www),
        )
        self.task_id = self.store.create_task(
            target.url,
            scope={"entry_host": target.host,
                   "bases": list(self.scope.bases),
                   "allow_subdomains": bool(allow_subdomains),
                   "extra_hosts": list(extra_hosts or ()),
                   "text": self.scope.describe()},
            policy=self.policy.as_dict(),
        )
        self.store.update_task(self.task_id, status=TASK_SCANNING)
        self.fetcher = Fetcher(
            self.policy, scope=self.scope, on_event=self._on_event,
            allowed_ports=self.allowed_ports,
            require_https=self.require_https)
        self._emit("started", task_id=self.task_id, entry_url=target.url,
                   scope=self.scope.describe())
        return self.task_id

    # ---- 扫描 ----

    def scan(self, *, max_pages: int | None = None,
             max_files: int | None = None) -> ScanReport:
        """执行发现阶段：robots → sitemap → 入口页 → 递归站内页 → 提文件链接。

        **本方法绝不动正式索引**：只往临时目录下载文件（且默认**只登记不下载**，
        由 :meth:`download_selected` 单独驱动），因此扫描阶段即便中断也不会
        在知识库里留下任何痕迹。
        """
        if not self.task_id or self.fetcher is None or self.scope is None:
            raise RuntimeError("必须先调用 start() 建立任务")
        p = self.policy
        page_cap = int(max_pages if max_pages is not None
                       else min(p.max_pages, discover_hard_pages()))
        file_cap = int(max_files if max_files is not None
                       else min(p.max_files, discover_hard_files()))
        rep = ScanReport(task_id=self.task_id, entry_url="", status=TASK_SCANNING,
                         policy=p.as_dict(), scope_text=self.scope.describe())
        task = self.store.get_task(self.task_id) or {}
        entry = str(task.get("entry_url") or "")
        rep.entry_url = entry

        # ---- 1. robots.txt（**先读它，再决定能不能抓**）----
        robots_text, robots_found = self._load_robots(entry, rep)
        if self.policy.respect_robots:
            if robots_found:
                delay = discover.robots_crawl_delay(robots_text[0])
                if delay and delay > self.policy.max_delay:
                    # robots 的 Crawl-delay 是对我们的明确要求，**只允许更慢**
                    self.fetcher.policy.max_delay = min(
                        max(delay, self.fetcher.policy.min_delay), 30.0)
                    self.fetcher.policy.min_delay = min(
                        self.fetcher.policy.min_delay,
                        self.fetcher.policy.max_delay)
                    rep.robots_note = (f"robots.txt 要求 Crawl-delay={delay:g} 秒，"
                                       "已按其放慢抓取")
            else:
                rep.robots_note = "未读到 robots.txt（按无规则处理，但仍保持温和间隔）"

        # ---- 2. sitemap：**队列化处理**，因为 sitemap 索引会展开出新的 sitemap ----
        # ⚠️ 必须用队列：若先固定列表再遍历，索引型 sitemap 展开出的子 sitemap
        # 就永远不会被读到（这是先写一版时真实存在过的缺陷）。
        sm_candidates = list(rep.sitemaps)
        if robots_found:
            sm_candidates += discover.robots_sitemaps(robots_text[0], entry)
        sm_candidates += discover.default_sitemap_candidates(entry)

        sm_queue: list[str] = []
        sm_seen: set[str] = set()
        for sm in sm_candidates:
            if sm not in sm_seen:
                sm_seen.add(sm)
                sm_queue.append(sm)
        sitemap_pages: list[str] = []
        sm_budget = 10          # sitemap 自身也耗配额，给一个明确上限
        while sm_queue and sm_budget > 0:
            sm = sm_queue.pop(0)
            rep.sitemaps.append(sm)
            sm_budget -= 1
            for loc in self._read_sitemap(sm, rep):
                if loc.endswith(".xml") or loc.endswith(".xml.gz"):
                    if loc not in sm_seen:
                        sm_seen.add(loc)
                        sm_queue.append(loc)
                elif loc not in sitemap_pages:
                    sitemap_pages.append(loc)

        # ---- 3. 队列初始化：sitemap 里的页面 + 入口页 + 入口目录页 ----
        queue: list[str] = []
        seen_queued: set[str] = set()

        def _enqueue(url: str) -> None:
            if url and url not in seen_queued:
                seen_queued.add(url)
                queue.append(url)

        for loc in sitemap_pages:
            _enqueue(loc)
        _enqueue(entry)
        # 入口目录（``/``）也排一次：很多站点的资料挂在首页导航下的目录页
        parts = urllib.parse.urlsplit(entry)
        root = f"{parts.scheme}://{parts.netloc}/"
        if root != entry:
            _enqueue(root)

        # ---- 3. 递归访问（广度优先，**并发 1、逐页间隔**）----
        pages_done = 0
        files_registered = 0
        started = time.monotonic()

        while queue:
            if self.fetcher.stopped_reason:
                break
            if pages_done >= page_cap:
                self.store.update_task(
                    self.task_id, stop_reason=f"已达本次页面上限 {page_cap} 页")
                rep.stop_reason = f"已达本次页面上限 {page_cap} 页"
                break
            if time.monotonic() - started > p.max_total_seconds:
                self.fetcher.stop(f"已超过总运行时长上限 {p.max_total_seconds:.0f} 秒")
                break
            if files_registered >= file_cap:
                self.store.update_task(
                    self.task_id, stop_reason=f"已达本次文件上限 {file_cap} 个")
                rep.stop_reason = f"已达本次文件上限 {file_cap} 个"
                break

            url = queue.pop(0)
            if self.store.is_page_visited(self.task_id, url):
                continue
            if self.policy.respect_robots and not discover.robots_allows(
                    discover.parse_robots(robots_text[0]) if robots_found else None,
                    url, user_agent=fetch.USER_AGENT):
                self.store.mark_page(self.task_id, url, status="robots_disallowed",
                                     ok=False,
                                     message="robots.txt 不允许抓取该路径，已跳过")
                continue

            res = self.fetcher.fetch(url, want="html",
                                     allowed_private=self.allowed_private)
            pages_done += 1
            ok = res.ok and self._is_html(res)
            title = ""
            if ok:
                page = discover.parse_html(res.body)
                title = page.title
                cands = discover.classify_links(url, page.links,
                                                in_scope=self.scope.contains)
                for cand in cands:
                    if cand.kind == "file":
                        if self.store.get_file(self.task_id, cand.url) is None:
                            files_registered += 1
                            self.store.upsert_file(
                                self.task_id, cand.url,
                                filename=filename_from_url(cand.url),
                                ext=cand.ext, from_page=url,
                                status=(FILE_UNSUPPORTED
                                        if cand.ext in discover.UNSUPPORTED_REASON
                                        else FILE_DISCOVERED))
                            if cand.ext in discover.UNSUPPORTED_REASON:
                                self.store.upsert_file(
                                    self.task_id, cand.url,
                                    import_message=discover.UNSUPPORTED_REASON[cand.ext])
                    elif cand.kind == "page":
                        _enqueue(cand.url)
                    elif cand.kind == "dangerous":
                        # 可执行/脚本/压缩包：**只登记不下载**（不执行程序/宏/脚本）
                        #
                        # ⚠️ 状态用 FILE_UNSUPPORTED 而不是 FILE_SKIPPED。
                        # 两者在界面上分别是「不支持」与「未选中」，语义完全不同：
                        #   · 不支持 = 系统能力边界，**不是用户的决定**；
                        #   · 未选中 = 用户勾选行为。
                        # 真实站点实测暴露过这个混用：学校官网首页有 3 个
                        # ``ipcheck*.jsp``，被记成「未选中」，读者会以为
                        # "是我没勾它"，而真实原因是"脚本类型根本不采集"。
                        # 这正是规格书反复强调的"如实"。
                        if self.store.get_file(self.task_id, cand.url) is None:
                            self.store.upsert_file(
                                self.task_id, cand.url,
                                filename=filename_from_url(cand.url),
                                ext=cand.ext, from_page=url,
                                status=FILE_UNSUPPORTED,
                                import_message="出于安全原因不采集该类型"
                                               "（可执行/脚本/压缩包/媒体/含宏）")
                    # offscope 不登记为文件：它是"越范围"，记在事件里即可
                    elif cand.kind == "offscope":
                        self._emit("offscope", url=cand.url, from_page=url)

            self.store.mark_page(
                self.task_id, url,
                status=res.outcome if not ok else "ok",
                ok=ok, http_status=res.status, title=title,
                message=res.message or "")
            if not ok:
                rep.page_errors.append({
                    "url": url, "outcome": res.outcome,
                    "status": res.status, "message": res.message,
                })
            self._emit("page", url=url, ok=ok, outcome=res.outcome,
                       pages_done=pages_done, files=files_registered)

        # ---- 4. 收尾：真实计数（以明细为准）----
        counts = self.store.recount_task(self.task_id)
        rep.pages_visited = counts["pages_visited"]
        rep.pages_failed = counts["pages_failed"]
        rep.files_found = counts["files_found"]
        rep.unsupported = [
            {"url": f["url"], "filename": f["filename"], "ext": f["ext"],
             "reason": f["import_message"]}
            for f in self.store.list_files(self.task_id, status=FILE_UNSUPPORTED)
        ]
        stop = self.fetcher.stopped_reason or rep.stop_reason
        if stop:
            rep.stop_reason = stop
            rep.status = TASK_STOPPED
            self.store.update_task(self.task_id, status=TASK_STOPPED,
                                   stop_reason=stop)
        else:
            rep.status = TASK_READY
            self.store.update_task(self.task_id, status=TASK_READY,
                                   stop_reason="")
        self._emit("scan_done", **{k: v for k, v in counts.items()
                                   if k != "by_status"},
                   stop_reason=rep.stop_reason)
        return rep

    # ---- 下载 ----

    def download_selected(self, urls: list[str] | None = None) -> dict:
        """把选中的候选文件下载到**临时目录**并做真实格式校验。

        ``urls=None`` 表示"全部状态为待下载的文件"。
        **本步骤不碰知识库**（规格书第七条第 3 点）。
        """
        if not self.task_id or self.fetcher is None:
            raise RuntimeError("必须先调用 start() 建立任务")
        todo = [f for f in self.store.list_files(self.task_id)
                if f["status"] in (FILE_DISCOVERED, FILE_STALE)]
        if urls is not None:
            want = set(urls)
            todo = [f for f in todo if f["url"] in want]

        d = temp_root() / self.task_id
        d.mkdir(parents=True, exist_ok=True)
        out = {"downloaded": 0, "duplicate": 0, "unsupported": 0,
               "failed": 0, "bytes": 0, "details": []}

        for row in todo:
            if self.fetcher.stopped_reason:
                break
            url = row["url"]
            claimed_ext = row["ext"] or discover.extension_of(url)
            if claimed_ext in discover.UNSUPPORTED_REASON:
                self.store.upsert_file(
                    self.task_id, url, status=FILE_UNSUPPORTED,
                    import_message=discover.UNSUPPORTED_REASON[claimed_ext])
                out["unsupported"] += 1
                continue

            res = self.fetcher.fetch(url, want="file",
                                     accept="application/pdf,application/octet-stream,"
                                            "*/*",
                                     allowed_private=self.allowed_private)
            if not res.ok:
                self.store.upsert_file(
                    self.task_id, url, status=FILE_FAILED,
                    import_message=(res.message or res.outcome)[:300])
                out["failed"] += 1
                out["details"].append({"url": url, "ok": False,
                                       "reason": res.message or res.outcome})
                continue

            data = res.body
            digest = sha256_of(data)

            # ---- 任务内内容级去重（**同哈希只保留第一条**）----
            first = self._seen_sha.get(digest)
            if first is not None and first != url:
                self.store.upsert_file(
                    self.task_id, url, status=FILE_DUPLICATE,
                    sha256=digest, dup_of=first, dup_source=DUP_SOURCE_TASK,
                    size_bytes=len(data),
                    import_message=f"与本次任务内的 {first} 内容完全相同，"
                                   "已跳过（不重复 Embedding）")
                out["duplicate"] += 1
                out["details"].append({"url": url, "ok": True,
                                       "reason": "任务内重复，已跳过"})
                continue

            # ---- 跨任务历史去重 ----
            hist = self.store.find_by_sha(digest, exclude_task=self.task_id)
            if hist:
                prev = hist[0]
                self.store.upsert_file(
                    self.task_id, url, status=FILE_DUPLICATE, sha256=digest,
                    dup_of=prev["url"], dup_source=DUP_SOURCE_HISTORY,
                    size_bytes=len(data),
                    import_message=(f"与历史采集任务（{prev['task_id']}）已处理的 "
                                    f"{prev['filename']} 内容完全相同，已跳过"))
                self._seen_sha[digest] = url
                out["duplicate"] += 1
                out["details"].append({"url": url, "ok": True,
                                       "reason": "历史任务重复，已跳过"})
                continue

            # ---- 文件名：先定名，再据此校正扩展名 ----
            # 顺序很关键：``verify_actual_format`` 要求**扩展名与内容一致**，
            # 而 ``/download?id=7`` 这类接口的 URL 末段没有扩展名。服务器通常
            # 已在 ``Content-Disposition`` 里给了真实文件名，先取它，再用它的
            # 扩展名去补 ``claimed_ext``，否则一份正确的 PDF 会被判成
            # 「内容实际是 PDF，但扩展名是 (无)」。仅在 URL 没给扩展名时补，
            # **不覆盖** URL 已声明的扩展名——那属于"名不符实"，仍应被识破。
            fname = _name_from_disposition(res, url)
            if not claimed_ext:
                claimed_ext = os.path.splitext(fname)[1].lower()

            # ---- 真实格式校验（**不信任扩展名**）----
            usable, real, why = verify_actual_format(data, claimed_ext)
            if not usable:
                # 走到这里说明：格式不符（mismatch）／损坏／确属不支持／含宏。
                # 2026-11-22：Office 六类（doc/xls/xlsx/ppt/pptx/csv）与 RTF
                # **已具备解析能力**，因此**不再**把它们当作"能力不支持"。
                # 现在仍归为「不支持」的三类，语义都是系统能力/安全边界：
                #   · ``macro`` —— 含宏，出于安全不解析（不是解析不了）；
                #   · ``zip``   —— 压缩包，本就不采集内部内容；
                #   · ``ole``   —— 是合法复合文档，但内部流名不属 Word/Excel/PPT
                #                  （签名对得上说明文件本身没坏，属"类型不认识"）。
                # 其余（mismatch / binary / html / unknown 等）一律记「失败」，
                # 因为它们表示"这份文件与实际声明不符或已损坏"，属**该份失败**，
                # 而非"这类格式不支持" —— 两者在界面上必须分开，不能混为一谈。
                hard_unsupported = real in ("macro", "zip", "ole")
                self.store.upsert_file(
                    self.task_id, url, filename=fname,
                    size_bytes=len(data), sha256=digest,
                    status=(FILE_UNSUPPORTED if hard_unsupported else FILE_FAILED),
                    content_type=res.content_type,
                    import_message=why or "格式校验未通过")
                if hard_unsupported:
                    out["unsupported"] += 1
                else:
                    out["failed"] += 1
                out["details"].append({"url": url, "ok": False, "reason": why})
                continue

            # ---- 落临时目录（**先写 .part 再原子改名**）----
            target = _unique_path(d, fname)
            tmp = target.with_name(target.name + ".part")
            try:
                tmp.write_bytes(data)
                os.replace(tmp, target)
            except OSError as exc:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
                self.store.upsert_file(
                    self.task_id, url, status=FILE_FAILED,
                    import_message=f"写入临时文件失败：{exc}")
                out["failed"] += 1
                continue

            self._seen_sha[digest] = url
            self.store.upsert_file(
                self.task_id, url, filename=target.name, size_bytes=len(data),
                sha256=digest, status=FILE_DOWNLOADED, temp_path=str(target),
                content_type=res.content_type,
                etag=_hdr(res, "etag"), last_modified=_hdr(res, "last-modified"),
                import_message="")
            out["downloaded"] += 1
            out["bytes"] += len(data)
            out["details"].append({"url": url, "ok": True, "reason": ""})

        self.store.recount_task(self.task_id)
        self._emit("download_done", **{k: v for k, v in out.items()
                                       if k != "details"})
        return out

    # ---- 导入（复用既有管线）----

    def import_selected(self, urls: list[str], *, on_progress=None) -> dict:
        """把选中的文件**经现有导入管线**入库（规格书第七条）。

        三步，每步都**先验证**再继续：

        1. **写前体检**（:func:`app.kb.inspect_index`）：索引自身若已不一致，
           在不一致的基础上再追加只会雪上加霜 → 立即拒绝并如实说明。
        2. **标记 + 备份**：由 :func:`app.kb.ingest_files` 内部的
           ``_commit_index`` 完成（统一备份 + 原子替换 + FTS 同步）。
        3. **逐份复核**：导入后按真实索引内容核对，避免"接口说成功、
           实际没进去"。

        **失败只影响本份**：返回的 ``failed`` 逐条列出原因，其余文件照常入库，
        索引不会被破坏（``ingest_files`` 内部对失败组不写入）。
        """
        if not self.task_id:
            raise RuntimeError("必须先调用 start() 建立任务")

        from app import kb

        # ---- 1. 索引体检：不一致就停手 ----
        info = kb.inspect_index()
        if info.get("exists") and not info.get("consistent"):
            return {"ok": False, "reason_code": "index_inconsistent",
                    "message": f"知识库索引当前不一致，已停止导入以免加剧问题："
                               f"{info.get('message') or info.get('problem')}",
                    "imported": [], "failed": [], "skipped": [],
                    "duplicate": [], "total_chunks": info.get("vector_rows") or 0}

        # ---- 2. 取出待导入的明细，逐份做**入库前**的最后核对 ----
        rows = [self.store.get_file(self.task_id, u) for u in urls]
        rows = [r for r in rows if r]
        ready: list[tuple[dict, Path]] = []
        skipped: list[dict] = []
        duplicate: list[dict] = []
        kb_names = set()
        try:
            kb_names = {str(x) for x in kb.indexed_files()}
        except Exception:  # noqa: BLE001 - 读不到就按"不知道"处理，不编造
            kb_names = set()

        for row in rows:
            url = row["url"]
            path = Path(row["temp_path"] or "")
            if row["status"] == FILE_IMPORTED:
                skipped.append({"url": url, "filename": row["filename"],
                                "reason": "本次任务中已导入，跳过"})
                continue
            if row["status"] in (FILE_DUPLICATE,):
                duplicate.append({"url": url, "filename": row["filename"],
                                  "reason": row["import_message"] or "内容重复"})
                continue
            if row["status"] == FILE_UNSUPPORTED:
                skipped.append({"url": url, "filename": row["filename"],
                                "reason": row["import_message"] or "类型不支持"})
                continue
            if not path or not path.exists():
                # 还没下载：先下再导，避免用户点了"导入"却什么也没发生
                got = self.download_selected([url])
                row = self.store.get_file(self.task_id, url) or row
                path = Path(row["temp_path"] or "")
                if not path or not path.exists():
                    skipped.append({
                        "url": url, "filename": row["filename"],
                        "reason": (row["import_message"]
                                   or f"未能取得文件（下载结果：{got['failed']} 失败）")})
                    continue
            # ⚠️ 与正式库重复：**只提示，不擅自丢弃**（同名不一定同内容）
            if row["filename"] in kb_names:
                self.store.upsert_file(
                    self.task_id, url, status=FILE_DUPLICATE,
                    dup_source=DUP_SOURCE_KB, doc_id=row["filename"],
                    import_message="知识库里已有同名文件。同名不等于同内容"
                                   "（索引元数据无内容哈希），"
                                   "如需覆盖请在知识库页手动上传。")
                duplicate.append({"url": url, "filename": row["filename"],
                                  "reason": "知识库已有同名文件"})
                continue
            ready.append((row, path))

        if not ready:
            self.store.recount_task(self.task_id)
            return {"ok": True, "imported": [], "failed": [],
                    "skipped": skipped, "duplicate": duplicate,
                    "total_chunks": kb.chunk_count(),
                    "message": "没有需要导入的文件。"}

        # ---- 3. 交给**既有管线**（单次调用便于整体备份与一致性核验）----
        items = [(row["filename"], path.read_bytes()) for row, _ in ready]
        by_name = {row["filename"]: row for row, _ in ready}
        for row, _ in ready:
            self.store.upsert_file(self.task_id, row["url"], status=FILE_DOWNLOADED,
                                   import_message="正在导入…")
        try:
            report = kb.ingest_files(items, on_progress=on_progress)
        except Exception as exc:  # noqa: BLE001 - 嵌入通道不可用等
            for row, _ in ready:
                self.store.upsert_file(
                    self.task_id, row["url"], status=FILE_FAILED,
                    import_message=f"入库失败：{str(exc)[:200]}")
            self.store.recount_task(self.task_id)
            return {"ok": False, "reason_code": "ingest_failed",
                    "message": f"导入失败：{str(exc)[:200]}",
                    "imported": [], "failed": [{"filename": r["filename"],
                                                "reason": str(exc)[:200]}
                                               for r, _ in ready],
                    "skipped": skipped, "duplicate": duplicate,
                    "total_chunks": kb.chunk_count()}

        failed = report.get("failed") or []
        failed_names = {str(f.get("name")) for f in failed}
        imported: list[dict] = []
        for name, _ in items:
            row = by_name.get(name)
            if row is None:
                continue
            if name in failed_names:
                reason = next((str(f.get("reason") or "") for f in failed
                               if str(f.get("name")) == name), "未知原因")
                self.store.upsert_file(self.task_id, row["url"],
                                       status=FILE_FAILED,
                                       import_message=reason[:300])
                continue
            self.store.upsert_file(
                self.task_id, row["url"], status=FILE_IMPORTED,
                doc_id=name, import_message="已入库")
            imported.append({"url": row["url"], "filename": name})

        # ---- 4. 导入后复核（**不信接口自述，回头看索引**）----
        total = kb.chunk_count()
        try:
            names_now = {str(x) for x in kb.indexed_files()}
        except Exception:  # noqa: BLE001
            names_now = set()
        missing = [d["filename"] for d in imported
                   if d["filename"] not in names_now]
        counts = self.store.recount_task(self.task_id)
        self.store.update_task(
            self.task_id,
            status=(TASK_DONE if not failed and not missing else TASK_READY),
            stop_reason="")
        self._emit("import_done", imported=len(imported),
                   failed=len(failed), total=total)

        result = {
            "ok": not failed and not missing,
            "imported": imported,
            "failed": [{"filename": str(f.get("name")),
                        "reason": str(f.get("reason") or "")} for f in failed],
            "skipped": skipped,
            "duplicate": duplicate,
            "total_chunks": total,
            "counts": counts,
            "verified_missing": missing,
            "message": "",
        }
        if missing:
            result["message"] = ("部分文件已提交但未在索引中找到，"
                                 f"可能是索引读取延迟：{'、'.join(missing[:3])}")
        return result

    # ---- 内部工具 ----

    def _is_html(self, res: fetch.FetchResult) -> bool:
        """该响应是否可当作 HTML 页面来解析。

        ⚠️ 两层判据**都要**：
        1. Content-Type 说是 HTML —— 有的站点把 ``text/html`` 写错成
           ``application/octet-stream``，所以这一层单独用会漏；
        2. 正文里出现 HTML 结构标记 —— 有的站点（尤其老官网）**完全不发**
           Content-Type，只看第一层会把整站判成"非页面"从而一页不扫。

        两层都不满足 → 不是 HTML（可能是直接给了一个 PDF 的链接）。
        """
        ctype = (res.content_type or "").lower()
        head = res.body[:2048].lower()
        marker = (b"<html" in head or b"<!doctype" in head or b"<head" in head
                  or b"<body" in head or b"<div" in head or b"<meta" in head)
        if "html" in ctype or "xml" in ctype:
            return bool(marker) or ctype.startswith("text/html")
        return bool(marker and res.body)

    def _load_robots(self, entry: str, rep: ScanReport) -> tuple[list[str], bool]:
        """读 robots.txt。返回 ``([文本], 是否读到)``。

        ⚠️ 关键：**读不到 robots.txt ≠ 允许一切**。这里如实记录"未读到"，
        并在抓取间隔上保持温和（不因为"没规则"就放开）。真正的授权判定
        仍以站点范围 + IP 校验为准。
        """
        parts = urllib.parse.urlsplit(entry)
        url = f"{parts.scheme}://{parts.netloc}/robots.txt"
        res = self.fetcher.fetch(url, want="html",
                                 allowed_private=self.allowed_private)
        if res.ok:
            return [res.body.decode("utf-8", errors="replace")], True
        if res.outcome == fetch.OUTCOME_NOT_FOUND:
            return [], False
        return [], False

    def _read_sitemap(self, url: str, rep: ScanReport) -> list[str]:
        """读一个 sitemap 并返回其中**站内**的 URL 列表。

        只下 sitemap、不递归 sitemap 索引（避免"索引套索引"把页面配额吃光）。
        站外 URL 直接丢弃（跨域限制）。
        """
        res = self.fetcher.fetch(url, want="html",
                                 allowed_private=self.allowed_private)
        self.store.mark_page(
            self.task_id, url,
            status="sitemap", kind="sitemap",
            ok=bool(res.ok and (b"<urlset" in res.body or b"<sitemapindex" in res.body)),
            http_status=res.status, message=res.message or "",
            title="sitemap")
        if not res.ok:
            return []
        text = res.body.decode("utf-8", errors="replace")
        if discover.looks_like_sitemap_index(text):
            # 索引型：把里面的 sitemap 地址交回调用方**继续入队读取**
            # （不能在这里只 append 到 rep.sitemaps 就算了 —— 那样它们
            # 永远不会被真正读到）
            return [loc for loc in discover.extract_sitemap_locs(text, limit=50)
                    if loc.endswith(".xml") or loc.endswith(".xml.gz")]
        out: list[str] = []
        for loc in discover.extract_sitemap_locs(text):
            host = (urllib.parse.urlsplit(loc).hostname or "").lower()
            if not self.scope or not self.scope.contains(host):
                continue
            if discover.should_skip_path(loc):
                continue
            out.append(loc)
        return out


# ---- 小工具 ----

def _hdr(res: fetch.FetchResult, name: str) -> str:
    """从 FetchResult 取响应头。

    2026-11-30：``content-disposition`` 已由 :mod:`fetch` 原样透传，故这里返回真值。
    其余头（ETag / Last-Modified 等）**仍**如实返回空串而不是编造值——
    它们要用于增量判定还需在 :mod:`fetch` 里透传，属已知限制，
    **不假装已经拿到**。
    """
    if name.lower() == "content-disposition":
        return res.content_disposition or ""
    return ""


def _name_from_disposition(res: fetch.FetchResult, url: str) -> str:
    """文件名：**优先响应头 Content-Disposition，其次 URL 末段**。

    两者都要过 :func:`safe_filename`：响应头来自外部，必须按不可信输入处理。
    """
    from_header = filename_from_disposition(_hdr(res, "content-disposition"))
    return safe_filename(from_header) if from_header else filename_from_url(url)


def _unique_path(directory: Path, filename: str) -> Path:
    """给临时文件找一个不冲突的路径（同名不同 URL 的情况真实存在）。"""
    path = directory / filename
    if not path.exists():
        return path
    stem, ext = os.path.splitext(filename)
    for i in range(1, 500):
        cand = directory / f"{stem}__{i}{ext}"
        if not cand.exists():
            return cand
    return directory / f"{stem}__{int(time.time())}{ext}"


def discover_hard_pages() -> int:
    return fetch._HARD_MAX_PAGES


def discover_hard_files() -> int:
    return fetch._HARD_MAX_FILES


def cleanup_temp(task_id: str | None = None, *, keep_bytes: bool = False) -> dict:
    """清理临时目录（**只删我们自己的临时文件**）。

    ``task_id=None`` 时清理整个采集临时根目录。删除前会确认目标路径确实
    位于 :func:`temp_root` 之下 —— 绝不因为传参错误而删掉别处的东西。
    """
    root = temp_root()
    target = (root / task_id) if task_id else root
    try:
        resolved = target.resolve()
        base = root.resolve()
    except OSError:
        return {"removed": 0, "bytes": 0, "path": str(target), "ok": False,
                "message": "路径无法解析"}
    if base not in resolved.parents and resolved != base:
        return {"removed": 0, "bytes": 0, "path": str(resolved), "ok": False,
                "message": "拒绝清理：目标不在采集临时目录内"}
    if keep_bytes:
        return {"removed": 0, "bytes": 0, "path": str(resolved), "ok": True,
                "message": "已跳过（keep_bytes=True）"}
    removed = 0
    total = 0
    if resolved.exists():
        for p in sorted(resolved.rglob("*"), reverse=True):
            try:
                if p.is_file():
                    total += p.stat().st_size
                    p.unlink()
                    removed += 1
                elif p.is_dir():
                    p.rmdir()
            except OSError:
                continue
        try:
            if resolved != base:
                resolved.rmdir()
        except OSError:
            pass
    return {"removed": removed, "bytes": total, "path": str(resolved), "ok": True,
            "message": f"已清理 {removed} 个临时文件（{total / 1048576:.1f} MB）"}


__all__ = [
    "Collector", "ScanReport", "safe_filename", "filename_from_url",
    "filename_from_disposition",
    "sha256_of", "sha256_of_file", "verify_actual_format", "temp_root",
    "cleanup_temp", "TEMP_DIR_NAME",
]
