# -*- coding: utf-8 -*-
"""发现层：robots.txt / sitemap.xml / HTML 链接提取（规格书第四条）。

**零新增依赖**：本机实测 ``lxml`` / ``beautifulsoup4`` / ``html5lib`` 均未安装，
故 HTML 解析用标准库 :class:`html.parser.HTMLParser`。规格书第八节要求
"用成熟轻量 HTTP 与 HTML 解析，优先复用已有依赖"——标准库正是最成熟的
那一档，且**不引入任何新依赖**。

本模块只做"从已有内容里取出候选链接/文件"，**不发起网络请求**、
不做安全判定（安全判定统一在 :mod:`app.webcollect.safety`）。
这样职责单一，也便于单测：可以喂一段固定 HTML 断言解析结果。
"""
from __future__ import annotations

import re
import urllib.parse
import urllib.robotparser
from dataclasses import dataclass
from html.parser import HTMLParser

#: 站点采集关注的**文件类型**（规格书第四条）。
#:
#: ⚠️ 这里区分"能发现"与"能入库"两件事：
#: - **能入库**（有解析器）：见 :data:`IMPORTABLE_EXTS` —— 由
#:   ``app.utils.office_text.SUPPORTED_EXTS`` ∪ ``{pdf,txt,md}`` 派生，
#:   是**能力事实**而非清单装饰。
#: - **只能发现、不能入库**：见 :data:`UNSUPPORTED_REASON`（当前为空，
#:   即规格书列出的 10 类常见格式**本机全部可解析入库**）。
SUPPORTED_EXTS = (
    ".pdf", ".docx", ".doc", ".xlsx", ".xls", ".pptx", ".ppt",
    ".txt", ".md", ".csv", ".rtf",
)

#: **实际可进入知识库**的扩展名（与 :func:`app.kb.chunk_upload` 能力一致）。
#: ⚠️ 这是"能力事实"，不是"配置"——不得为了让清单好看而在这里加东西；
#: 反过来，**实现支持了就应当在这里体现**，否则用户会看到"能解析却标不支持"。
def _importable_exts() -> frozenset[str]:
    """从解析层**派生**可入库扩展名（单一来源，杜绝与实现漂移）。"""
    from app.utils.office_text import SUPPORTED_EXTS as _office
    return frozenset({".pdf", ".txt", ".md"}) | frozenset(_office)


IMPORTABLE_EXTS = _importable_exts()

#: 认识但**本机无解析能力**的扩展名 → 给用户看的原因。
#: 2026-11-22：Office 六类（doc/xls/xlsx/ppt/pptx/csv）已全部实现解析，
#: 因此本表**清空**（保留结构：将来若出现"能发现但确实解析不了"的类型，
#: 仍在此登记，并在 :func:`app.webcollect.pipeline.verify_actual_format`
#: 等处如实标注 —— 不得假装成功）。
UNSUPPORTED_REASON: dict[str, str] = {}

#: 明确**不采集**的扩展名（可执行/脚本/压缩包/媒体）。
#: "文件只作数据，不执行程序/宏/脚本"（规格书第五条第 4 点）：
#: 最省事也最可靠的做法是**根本不下这些类型**。
DANGEROUS_EXTS = frozenset({
    ".exe", ".dll", ".so", ".dylib", ".bat", ".cmd", ".ps1", ".sh", ".py",
    ".js", ".jsp", ".php", ".asp", ".aspx", ".jar", ".msi", ".scr", ".com",
    ".vbs", ".wsf", ".hta", ".cpl", ".reg", ".apk", ".dmg", ".iso",
    ".zip", ".rar", ".7z", ".tar", ".gz", ".bz2", ".xz",
    ".docm", ".xlsm", ".pptm",   # 含宏格式
    ".mp4", ".avi", ".mov", ".mp3", ".wav", ".mkv", ".flv",
    ".jpg", ".jpeg", ".png", ".gif", ".bmp", ".svg", ".webp", ".ico",
    ".ttf", ".woff", ".woff2", ".eot",
})

#: 页面类扩展名（这些是"网页"，走递归发现，不算"文件"）。
PAGE_EXTS = frozenset({"", ".html", ".htm", ".shtml", ".xhtml",
                       ".php", ".asp", ".aspx", ".jsp", ".cgi", ".do"})

#: 明显的非内容路径片段（日历/标签/搜索/打印页等）。采集它们只会白白增加
#: 目标站负担，且几乎不会产出资料。
_SKIP_PATH_PATTERNS = (
    re.compile(r"/(?:search|query|find)[/?]", re.I),
    re.compile(r"[?&](?:s|q|keyword|wd)=", re.I),
    re.compile(r"/(?:login|logout|signin|signup|register|password)\b", re.I),
    re.compile(r"/(?:print|share|comment|reply|rss|feed)\b", re.I),
    re.compile(r"/(?:tag|tags|category|categories|archive|archives)/", re.I),
    re.compile(r"/(?:wp-admin|wp-login|administrator)\b", re.I),
    re.compile(r"[?&](?:page|p)=\d+", re.I),
    re.compile(r"/\d{4}/\d{2}/\d{2}/", re.I),   # 日期归档页
    re.compile(r"(?:calendar|events?)\?", re.I),
    re.compile(r"\.(?:css|js|json|xml|rss|atom)(?:$|\?)", re.I),
)


class _LinkExtractor(HTMLParser):
    """从 HTML 里抽出 ``href`` / ``src`` 候选链接。

    为什么不用正则：HTML 里 ``<a href=...>`` 的引号可省、属性顺序可变、
    注释里也可能有"假链接"。标准库的 ``HTMLParser`` 能正确处理这些，
    代码量也不比正则多。
    """

    #: 需要取链接的标签 → 属性。``a`` 是主路径；``iframe``/``frame`` 常承载
    #: 真实内容页；``link`` 只在 ``rel=alternate`` 时可能是资料索引。
    _TAGS = {
        "a": "href", "area": "href", "frame": "src", "iframe": "src",
        "embed": "src", "object": "data", "source": "src",
    }

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links: list[str] = []
        self.title_parts: list[str] = []
        self._in_title = False
        #: 页面 ``<base href>`` —— 有它时相对链接要以它为基准解析。
        self.base_href = ""
        self._skip_depth = 0  # 在 script/style 内

    def handle_starttag(self, tag: str, attrs) -> None:  # noqa: D102
        t = tag.lower()
        if t in ("script", "style", "noscript"):
            self._skip_depth += 1
            return
        if t == "title":
            self._in_title = True
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if t == "base" and not self.base_href:
            self.base_href = attr_map.get("href", "")
        key = self._TAGS.get(t)
        if key:
            val = attr_map.get(key, "").strip()
            if val:
                self.links.append(val)

    def handle_startendtag(self, tag: str, attrs) -> None:  # noqa: D102
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag: str) -> None:  # noqa: D102
        t = tag.lower()
        if t in ("script", "style", "noscript"):
            self._skip_depth = max(0, self._skip_depth - 1)
        elif t == "title":
            self._in_title = False

    def handle_data(self, data: str) -> None:  # noqa: D102
        if self._in_title and data:
            self.title_parts.append(data.strip())


@dataclass
class ParsedPage:
    """一页 HTML 的解析结果（**纯文本产物，无网络行为**）。"""

    title: str
    links: list[str]
    #: 已按 ``<base>`` 解析、去 fragment、去重后的绝对/相对原样链接
    html_bytes: int = 0


def parse_html(body: bytes, *, encoding: str | None = None) -> ParsedPage:
    """解析一段 HTML，返回标题与链接（原样，未做站点判定）。"""
    if not body:
        return ParsedPage(title="", links=[], html_bytes=0)
    enc = encoding or sniff_charset(body) or "utf-8"
    try:
        text = body.decode(enc, errors="ignore")
    except LookupError:
        text = body.decode("utf-8", errors="ignore")
    parser = _LinkExtractor()
    try:
        parser.feed(text)
        parser.close()
    except Exception:  # noqa: BLE001 - 畸形 HTML 不该让采集崩掉
        pass
    base = parser.base_href
    seen: set[str] = set()
    out: list[str] = []
    for raw in parser.links:
        link = raw.strip()
        if not link or link.startswith("#"):
            continue
        if link.lower().startswith(("javascript:", "mailto:", "tel:",
                                    "data:", "vbscript:")):
            continue
        if base:
            link = urllib.parse.urljoin(base, link)
        # 去 fragment：``#a`` 与 ``#b`` 是同一份资源
        link = urllib.parse.urldefrag(link)[0]
        if not link or link in seen:
            continue
        seen.add(link)
        out.append(link)
    title = " ".join(parser.title_parts).strip()
    return ParsedPage(title=title, links=out, html_bytes=len(body))


#: HTML ``<meta charset>`` / ``http-equiv`` 的简易识别。
_META_CHARSET = re.compile(
    rb"""<meta[^>]+charset\s*=\s*["']?\s*([A-Za-z0-9_\-]+)""", re.I)


def sniff_charset(body: bytes) -> str | None:
    """从 HTML 头部嗅探字符集（不联网、不猜内容）。

    中文站点大量使用 ``gb2312`` / ``gbk`` / ``gb18030``。若不解码正确，
    提取出的中文文件名与链接里会出现替换字符，后续匹配就全错了。
    """
    head = body[:4096]
    m = _META_CHARSET.search(head)
    if m:
        enc = m.group(1).decode("ascii", errors="ignore").lower()
        # gb2312 是 gbk 的子集，遇到它直接升级到 gb18030，覆盖更全。
        if enc in ("gb2312", "gbk"):
            return "gb18030"
        return enc
    return None


# ---------------------------------------------------------------- 链接分类


def path_of(url: str) -> str:
    """取 URL 的路径部分（不含 query）。"""
    try:
        return urllib.parse.urlsplit(url).path or "/"
    except ValueError:
        return "/"


def extension_of(url: str) -> str:
    """取 URL 路径的扩展名（小写、含点）。**不含 query**。

    为什么不用 ``os.path.splitext`` 直接切整个 URL：``a.pdf?ver=2`` 会被
    切出 ``.pdf?ver=2``，于是所有带版本参数的 PDF 都会被判成未知类型。
    这正是"信息响应里带 ?v=2 就认不出 PDF"这类真实站点的常见形态。
    """
    p = path_of(url)
    base = p.rsplit("/", 1)[-1]
    if "." not in base:
        return ""
    return "." + base.rsplit(".", 1)[-1].lower()


def looks_like_file(url: str) -> bool:
    """该 URL 是否指向一个**候选文件**（按扩展名初判）。

    注意：扩展名只是**初筛**。规格书第五条第 4 点要求"不信任扩展名、
    检查实际格式"——真正的判定在下载后按魔数与 MIME 复核（见
    :func:`app.webcollect.pipeline.verify_actual_format`）。
    """
    ext = extension_of(url)
    if ext in DANGEROUS_EXTS:
        return False
    return ext in SUPPORTED_EXTS


def is_page(url: str) -> bool:
    """该 URL 是否可能是**网页**（走递归发现）。"""
    ext = extension_of(url)
    if ext in DANGEROUS_EXTS or ext in SUPPORTED_EXTS:
        return False
    if ext in PAGE_EXTS:
        return True
    # 无扩展名的路径（``/news/``）通常是页面 —— 学校官网极常见。
    return ext == ""


def should_skip_path(url: str) -> bool:
    """明显不该抓的路径（搜索/登录/归档/资源文件）——省对方带宽，也省我们时间。"""
    target = url
    for pat in _SKIP_PATH_PATTERNS:
        if pat.search(target):
            return True
    return False


@dataclass
class Candidate:
    """一个候选链接及其归类（发现层的输出单元）。"""

    url: str
    kind: str          # "file" | "page" | "other"
    ext: str = ""
    #: 发现的来源页（用于溯源："这个文件是从哪一页找到的"）
    from_page: str = ""
    #: 链接原文（可能是相对路径，用于展示"来源网页上的写法"）
    raw: str = ""


def classify_links(page_url: str, links: list[str], *,
                   in_scope) -> list[Candidate]:
    """把一页上提取到的链接归类。

    ``in_scope(host) -> bool``：站点范围判定（由 :class:`safety.SiteScope`
    提供）。**跨域链接在这里被标为 ``other`` 并保留原因**，而不是静默丢弃 ——
    规格书第三条要求清单里能看出"来源网页"，也需要能解释"为什么某些站内
    引用的资源没被采集"（因为它在别的域上）。
    """
    out: list[Candidate] = []
    seen: set[str] = set()
    for raw in links:
        try:
            absolute = urllib.parse.urljoin(page_url, raw)
        except ValueError:
            continue
        parts = urllib.parse.urlsplit(absolute)
        if parts.scheme not in ("http", "https"):
            continue
        host = (parts.hostname or "").lower()
        abs_clean = urllib.parse.urldefrag(absolute)[0]
        if not abs_clean or abs_clean in seen:
            continue
        seen.add(abs_clean)

        if not in_scope(host):
            out.append(Candidate(url=abs_clean, kind="offscope",
                                 ext=extension_of(abs_clean),
                                 from_page=page_url, raw=raw))
            continue
        ext = extension_of(abs_clean)
        if ext in DANGEROUS_EXTS:
            out.append(Candidate(url=abs_clean, kind="dangerous", ext=ext,
                                 from_page=page_url, raw=raw))
            continue
        if looks_like_file(abs_clean):
            out.append(Candidate(url=abs_clean, kind="file", ext=ext,
                                 from_page=page_url, raw=raw))
            continue
        if is_page(abs_clean) and not should_skip_path(abs_clean):
            out.append(Candidate(url=abs_clean, kind="page", ext=ext,
                                 from_page=page_url, raw=raw))
            continue
        out.append(Candidate(url=abs_clean, kind="other", ext=ext,
                             from_page=page_url, raw=raw))
    return out


# ---------------------------------------------------------------- robots


def parse_robots(text: str, *, user_agent: str = "*"):
    """解析 robots.txt，返回一个可直接询问的对象。

    用标准库 :class:`urllib.robotparser.RobotFileParser`（成熟、无新依赖），
    但**把解析好的内容喂进去**而不让它自己去抓 —— 抓取统一走
    :class:`app.webcollect.fetch.Fetcher`，才能带上我们的 UA、限速与安全校验。

    返回 ``None`` 表示"没有有效规则"（此时按"允许"处理，但**保守起见**：
    调用方应把"抓不到 robots.txt"记为 ``未知`` 而不是 ``允许`` 的证据）。
    """
    if not text or not text.strip():
        return None
    rp = urllib.robotparser.RobotFileParser()
    rp.parse(text.splitlines())
    return rp


def robots_allows(rp, url: str, *, user_agent: str = "*") -> bool:
    """该 URL 是否被 robots 允许**我们**抓（含 Crawl-delay / Request-rate）。"""
    if rp is None:
        return True
    try:
        return bool(rp.can_fetch(user_agent, url))
    except Exception:  # noqa: BLE001 - 解析异常时保守放行由调用方记账
        return True


def robots_crawl_delay(rp, *, user_agent: str = "*") -> float | None:
    """robots 声明的 ``Crawl-delay``（秒）。**它是对我们的明确要求，必须尊重**。"""
    if rp is None:
        return None
    try:
        d = rp.crawl_delay(user_agent)
        return float(d) if d else None
    except Exception:  # noqa: BLE001
        return None


# ---------------------------------------------------------------- 站点地图


_LOC_RE = re.compile(r"<loc\b[^>]*>(.*?)</loc>", re.I | re.S)
_SITEMAP_INDEX_RE = re.compile(r"<sitemapindex\b", re.I)
_SITEMAP_HINT_RE = re.compile(r"^sitemap[^/]*(?:\.xml(?:\.gz)?)?$", re.I)


def looks_like_sitemap_index(xml_text: str) -> bool:
    """是 sitemap **索引**（里面装的是别的 sitemap，不是页面）吗。"""
    return bool(_SITEMAP_INDEX_RE.search(xml_text or ""))


def extract_sitemap_locs(xml_text: str, *, limit: int = 5000) -> list[str]:
    """从 sitemap.xml 里取出所有 ``<loc>``。

    刻意用正则而不是 XML 解析器：沿途见过不少 sitemap 带**未声明的命名空间**
    或直接用 ``&`` 当分隔符，严格 XML 解析会直接失败，而正则拿得到 URL。
    sitemap 的结构太简单（只有 url/sitemap 两种条目 + loc/lastmod），
    正则足够。**上限保护**：单个 sitemap 可能列几万条，全取会撑爆列表。
    """
    out: list[str] = []
    for m in _LOC_RE.finditer(xml_text or ""):
        raw = m.group(1).strip()
        if not raw:
            continue
        # 实体还原（&amp; 是 sitemap 里最常见的转义）
        raw = (raw.replace("&amp;", "&").replace("&lt;", "<")
               .replace("&gt;", ">").replace("&quot;", '"')
               .replace("&#39;", "'"))
        out.append(urllib.parse.urldefrag(raw)[0])
        if len(out) >= limit:
            break
    return out


def default_sitemap_candidates(base_url: str) -> list[str]:
    """入口站常见的 sitemap 位置（按常见度排序）。**不猜更多**。"""
    p = urllib.parse.urlsplit(base_url)
    root = f"{p.scheme}://{p.netloc}"
    return [f"{root}/sitemap.xml", f"{root}/sitemap_index.xml",
            f"{root}/sitemap.xml.gz", f"{root}/sitemap/sitemap.xml"]


def robots_sitemaps(text: str, base_url: str) -> list[str]:
    """从 robots.txt 的 ``Sitemap:`` 行取出 sitemap 地址（可能多条）。"""
    out: list[str] = []
    for line in (text or "").splitlines():
        line = line.strip()
        if line.lower().startswith("sitemap:"):
            val = line.split(":", 1)[1].strip()
            if val:
                out.append(urllib.parse.urljoin(base_url, val))
    return out


__all__ = [
    "SUPPORTED_EXTS", "IMPORTABLE_EXTS", "UNSUPPORTED_REASON", "DANGEROUS_EXTS",
    "PAGE_EXTS", "ParsedPage", "Candidate", "parse_html", "sniff_charset",
    "path_of", "extension_of", "looks_like_file", "is_page", "should_skip_path",
    "classify_links", "parse_robots", "robots_allows", "robots_crawl_delay",
    "extract_sitemap_locs", "looks_like_sitemap_index",
    "default_sitemap_candidates", "robots_sitemaps",
]
