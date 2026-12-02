# -*- coding: utf-8 -*-
"""温和抓取层（规格书第五条第 1/2/3 点）。

与 ``app/seed.py::download_file`` 的关系
---------------------------------------
**刻意不复用**，三个原因（不是"重写一遍"，是威胁模型不同）：

1. ``seed.download_file`` 的 UA **伪装成 Chrome**（``Mozilla/5.0 ... Chrome/120``）。
   规格书第五条第 2 点明确写着"使用清晰可识别的 User-Agent"、
   "不伪装成浏览器绕过限制"。⚠️ 本模块用可识别 UA（含产品名与联系说明），
   **不得照抄旧实现**。
2. 它的域名白名单是**写死的种子域名**，这里需要"用户给定的站点 + 其子域"。
3. 它没有 DNS rebinding 防护（只校验主机名字符串）。

三个核心机制
-----------
**① DNS 钉死（防 rebinding）**：``safety.validate_url`` 解析并校验完 IP 后，
本模块**直接连到那个已校验的 IP**，而不是再让 ``socket`` 去解析一次。
否则存在一个时间窗：校验时解析到公网 IP、连接时解析到 ``127.0.0.1``。
实现方式是覆盖 ``http.client`` 连接的 ``_create_connection``，
TLS 的 SNI 与证书校验仍用主机名（不降级 TLS 安全性）。

**② 逐跳复查重定向**：每一跳的 ``Location`` 都要**重新过一遍完整校验**
（协议/端口/主机名/IP/站点范围），并**重新钉死到新解析的 IP**。
最多 :data:`MAX_REDIRECTS` 跳。

**③ 明确的自停条件**：连续被拒（403 / 429 / 验证码 / 登录要求）达到
:attr:`CrawlPolicy.max_consecutive_blocks` 次即**停止整个网站任务**，
而不是换个 URL 继续试 —— 规格书第 3 点明确要求"持续访问拒绝应自动停止"。
"""
from __future__ import annotations

import http.client
import random
import socket
import ssl
import time
import urllib.error
import urllib.parse
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime

from app.webcollect import safety
from app.webcollect.safety import SiteScope, UrlRejected

#: 单次重定向跳数上限。
MAX_REDIRECTS = 5

#: 可识别的 User-Agent —— **不伪装成浏览器**（规格书第五条第 2 点）。
#: 格式遵循惯例：``产品/版本 (+说明URL) 用途``。
#: 说明里写明用途与"自动化采集"身份，网站管理员据此可识别与联系。
USER_AGENT = ("AHAU-ResearchAI-KBCollector/1.0 "
              "(+automated knowledge-base collection for academic use; "
              "contact: site administrator of the deploying institution)")

#: 抓取时优先请求的 MIME（不是"只接受"——很多站点不写 Content-Type）。
ACCEPT_DEFAULT = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.5"

#: 允许的 MIME 前缀（用于"不信任扩展名、看实际格式"的判定）。
ALLOWED_MIME_PREFIXES = (
    "application/pdf",
    "application/xml", "text/xml",
    "application/xhtml", "text/html",
    "text/plain", "text/markdown",
    "application/msword",
    "application/vnd.openxmlformats-officedocument",
    "application/vnd.ms-excel", "application/vnd.ms-powerpoint",
    "application/vnd.openxmlformats-officedocument.presentationml",
    "application/vnd.openxmlformats-officedocument.wordprocessingml",
    "application/vnd.openxmlformats-officedocument.spreadsheetml",
    "application/octet-stream",
)

#: 命中这些片段说明"不是文件内容，而是登录/验证/拦截页"。
_LOGIN_HINTS = ("login", "signin", "sign-in", "logon", "auth", "sso",
                "passport", "cas/login", "user/login")
_CAPTCHA_HINTS = ("captcha", "verify", "challenge", "seccode",
                  "geetest", "recaptcha", "hcaptcha", "slider")
_BLOCK_HINTS = ("访问被拒绝", "拒绝访问", "forbidden", "access denied",
                "您的访问", "安全验证", "人机验证", "请开启JavaScript")


class FetchBlocked(RuntimeError):
    """抓取被目标站点拒绝（403/429/验证码/登录要求）。

    单独成一类是为了让编排层能**计数并自停**：连续若干次被拒就停止任务，
    而不是一直重试（规格书第五条第 3 点）。
    """


@dataclass
class CrawlPolicy:
    """温和抓取策略（规格书第五条第 1 点）。

    ⚠️ **参数可调但不得无限制放开** —— 每一项都有硬上限（``_HARD_*``），
    ``clamped()`` 会把用户/配置传入的值夹到上限内。这样即使配置被误改成
    "并发 64、不限速"，实际行为仍然温和。
    """

    #: 同站请求间隔（秒）。默认 1.0~2.0 之间随机，避免完全规律的节奏。
    min_delay: float = 1.0
    max_delay: float = 2.0
    #: 同站同时进行的任务数。第一版固定 1（规格书："并发默认 1"）。
    concurrency: int = 1
    #: 单次任务的页面上限。
    max_pages: int = 200
    #: 单次任务的文件量上限。
    max_files: int = 50
    #: 单文件大小上限（字节）。默认取项目统一的 50 MB。
    max_file_bytes: int = 50 * 1024 * 1024
    #: **单页面**大小上限（字节）。HTML 页不该有几十 MB；超限即当作异常截断。
    max_page_bytes: int = 4 * 1024 * 1024
    #: 单次任务总运行时长上限（秒）。
    max_total_seconds: float = 900.0
    #: 单次请求超时（秒）。
    timeout: float = 20.0
    #: 网络类错误（超时、连接重置）的重试次数。
    max_retries: int = 2
    #: 连续被拒多少次即停止整个网站任务。
    max_consecutive_blocks: int = 5
    #: 是否遵守 robots.txt（**不允许关闭**，保留字段只为测试可注入 parser）。
    respect_robots: bool = True
    #: 单次任务累计下载字节上限（"下载也须受频率与总流量限制"）。
    max_total_bytes: int = 300 * 1024 * 1024
    #: 遇到 429 时，``Retry-After`` 超过此秒数就**不等待**，直接停止该站任务。
    #: （无限等待会占着任务不放，且老师机房里没人看着。）
    max_retry_after: float = 60.0

    def clamped(self) -> "CrawlPolicy":
        """把各参数夹进硬上限，返回新对象（不原地改）。"""
        d = CrawlPolicy()
        lo, hi = sorted((float(self.min_delay), float(self.max_delay)))
        p = CrawlPolicy(
            min_delay=min(max(lo, _HARD_MIN_DELAY), _HARD_MAX_DELAY),
            max_delay=min(max(hi, _HARD_MIN_DELAY), _HARD_MAX_DELAY),
            concurrency=1,
            max_pages=max(1, min(int(self.max_pages), _HARD_MAX_PAGES)),
            max_files=max(1, min(int(self.max_files), _HARD_MAX_FILES)),
            max_file_bytes=max(1, min(int(self.max_file_bytes),
                                      _HARD_MAX_FILE_BYTES)),
            max_page_bytes=max(64 * 1024, min(int(self.max_page_bytes),
                                              _HARD_MAX_PAGE_BYTES)),
            max_total_seconds=max(30.0, min(float(self.max_total_seconds),
                                            _HARD_MAX_TOTAL_SECONDS)),
            timeout=max(3.0, min(float(self.timeout), _HARD_MAX_TIMEOUT)),
            max_retries=max(0, min(int(self.max_retries), _HARD_MAX_RETRIES)),
            max_consecutive_blocks=max(1, min(int(self.max_consecutive_blocks),
                                              _HARD_MAX_CONSEC_BLOCKS)),
            respect_robots=bool(self.respect_robots),
            max_total_bytes=max(1024 * 1024, min(int(self.max_total_bytes),
                                                 _HARD_MAX_TOTAL_BYTES)),
            max_retry_after=max(0.0, min(float(self.max_retry_after),
                                         _HARD_MAX_RETRY_AFTER)),
        )
        # 延迟下限不能小于硬下限：即便用户把两个值都填 0，也要有间隔。
        p.min_delay = max(p.min_delay, _HARD_MIN_DELAY)
        p.max_delay = max(p.max_delay, p.min_delay)
        return p

    def delay(self) -> float:
        """本次请求前应等待的秒数（含随机抖动）。"""
        lo, hi = self.min_delay, max(self.min_delay, self.max_delay)
        return lo if hi <= lo else random.uniform(lo, hi)

    def as_dict(self) -> dict:
        return {
            "min_delay": self.min_delay, "max_delay": self.max_delay,
            "concurrency": self.concurrency, "max_pages": self.max_pages,
            "max_files": self.max_files, "max_file_bytes": self.max_file_bytes,
            "max_page_bytes": self.max_page_bytes,
            "max_total_seconds": self.max_total_seconds, "timeout": self.timeout,
            "max_retries": self.max_retries,
            "max_consecutive_blocks": self.max_consecutive_blocks,
            "max_total_bytes": self.max_total_bytes,
            "max_retry_after": self.max_retry_after,
        }


# ---- 硬上限（**不可通过配置放开**）----
_HARD_MIN_DELAY = 1.0
_HARD_MAX_DELAY = 10.0
_HARD_MAX_PAGES = 200
_HARD_MAX_FILES = 50
_HARD_MAX_FILE_BYTES = 200 * 1024 * 1024
_HARD_MAX_PAGE_BYTES = 16 * 1024 * 1024
_HARD_MAX_TOTAL_SECONDS = 1800.0
_HARD_MAX_TIMEOUT = 60.0
_HARD_MAX_RETRIES = 3
_HARD_MAX_CONSEC_BLOCKS = 20
_HARD_MAX_TOTAL_BYTES = 1024 * 1024 * 1024
_HARD_MAX_RETRY_AFTER = 300.0


# ---------------------------------------------------------------- 结果类型

#: 结果分类（机器可读）。**界面按这个分类统计"失败或受限页数"**。
OUTCOME_OK = "ok"
OUTCOME_FORBIDDEN = "forbidden"        # 403：受限资源，不绕过
OUTCOME_NOT_FOUND = "not_found"        # 404：记录失效链接后跳过
OUTCOME_RATE_LIMITED = "rate_limited"  # 429：遵守 Retry-After
OUTCOME_SERVER_ERROR = "server_error"  # 5xx：有限重试 + 退避
OUTCOME_TIMEOUT = "timeout"            # 超时：有限重试
OUTCOME_NETWORK = "network"            # 网络不可达
OUTCOME_LOGIN_REQUIRED = "login_required"
OUTCOME_CAPTCHA = "captcha"
OUTCOME_TOO_LARGE = "too_large"
OUTCOME_TOO_MANY_REDIRECTS = "too_many_redirects"
OUTCOME_REJECTED = "rejected"          # 安全校验拒绝
OUTCOME_ROBOTS = "robots_disallowed"   # robots.txt 不允许
OUTCOME_ERROR = "error"

#: 需要"计为被拒并可能触发自停"的分类。
BLOCKING_OUTCOMES = frozenset({
    OUTCOME_FORBIDDEN, OUTCOME_RATE_LIMITED,
    OUTCOME_LOGIN_REQUIRED, OUTCOME_CAPTCHA,
})

#: 值得有限重试的分类。
#: ⚠️ ``OUTCOME_RATE_LIMITED``（429）**在内**：规格书第 3 点要求"429 遵守
#: ``Retry-After`` 暂停"——暂停之后是要重试的，不是一见到 429 就整站停摆。
#: 真正会让任务停下来的，是"连续被拒达到上限"（见 :meth:`Fetcher.fetch`）。
RETRYABLE_OUTCOMES = frozenset({
    OUTCOME_SERVER_ERROR, OUTCOME_TIMEOUT, OUTCOME_NETWORK,
    OUTCOME_RATE_LIMITED,
})


@dataclass
class FetchResult:
    """一次抓取的完整结果（成功或失败都返回**对象**，不靠 None 表达失败）。"""

    url: str
    outcome: str
    ok: bool = False
    status: int | None = None
    body: bytes = b""
    final_url: str = ""
    content_type: str = ""
    content_length: int | None = None
    retry_after: float | None = None
    message: str = ""
    attempts: int = 0
    elapsed: float = 0.0
    #: 原样透传的 ``Content-Disposition`` 响应头（空串 = 服务器没给）。
    #: 只管搬运、不做解析：解析放在 :mod:`app.webcollect.pipeline`，因为那里
    #: 才有文件名清洗（``safe_filename``），两者分开才不会出现"解析了但没消毒"。
    content_disposition: str = ""
    #: 重定向链（用于溯源与展示，界面可显示"由哪跳到哪"）
    redirects: list[str] = field(default_factory=list)

    @property
    def blocking(self) -> bool:
        """该结果是否属于"被拒绝"（用于连续被拒自停计数）。"""
        return self.outcome in BLOCKING_OUTCOMES

    @property
    def retryable(self) -> bool:
        return self.outcome in RETRYABLE_OUTCOMES


# ---------------------------------------------------------------- 钉死连接


def _make_pinned_connection(host: str, port: int, ip: str, *, timeout: float,
                            scheme: str, context=None):
    """建一个**连到固定 IP、但对主机名做 TLS 校验**的连接对象。

    关键：``_create_connection`` 被替换成"永远连 ``ip``"。
    ``HTTPSConnection`` 仍用 ``host`` 做 SNI 与证书校验 —— **TLS 安全级别
    不因本改动下降**；被约束的只是"TCP 连到哪"。
    """
    def _pinned(address, tmo, source_address=None):
        return socket.create_connection((ip, address[1]), tmo, source_address)

    if scheme == "https":
        conn = http.client.HTTPSConnection(
            host, port, timeout=timeout, context=context)
    else:
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
    conn._create_connection = _pinned  # type: ignore[assignment]
    return conn


def _default_tls_context():
    """默认 TLS 上下文：**强制证书校验**，不允许降级到未验证模式。"""
    ctx = ssl.create_default_context()
    ctx.check_hostname = True
    ctx.verify_mode = ssl.CERT_REQUIRED
    return ctx


# ---------------------------------------------------------------- 单次请求


@dataclass
class _Attempt:
    """一次 HTTP 请求尝试的原始结果（内部类型）。"""

    outcome: str
    status: int | None = None
    body: bytes = b""
    final_url: str = ""
    content_type: str = ""
    content_length: int | None = None
    retry_after: float | None = None
    message: str = ""
    content_disposition: str = ""
    redirects: list[str] = field(default_factory=list)


def _read_limited(resp, limit: int) -> tuple[bytes, bool]:
    """分块读取，超限即停。返回 ``(数据, 是否超限)``。

    不用 ``resp.read()``：那会先把整个响应体读进内存，既无法在执行中退出，
    也拿不到"已收多少"的中间状态（大文件会把 16 GB 机器吃满）。
    """
    buf = bytearray()
    while True:
        blk = resp.read(64 * 1024)
        if not blk:
            break
        buf.extend(blk)
        if len(buf) > limit:
            return bytes(buf[:limit + 1]), True
    return bytes(buf), False


def _parse_retry_after(value: str | None) -> float | None:
    """解析 ``Retry-After``（支持秒数与 HTTP-date 两种形态）。"""
    if not value:
        return None
    v = value.strip()
    if v.isdigit():
        return float(v)
    try:
        dt = parsedate_to_datetime(v)
    except (TypeError, ValueError):
        return None
    if dt is None:
        return None
    from datetime import datetime, timezone
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return max(0.0, (dt - datetime.now(timezone.utc)).total_seconds())


def _looks_like_login_or_captcha(url: str, body: bytes,
                                 content_type: str) -> str:
    """启发式识别"返回的是登录页/验证页而非目标内容"。

    只在**内容类型是 HTML 且状态是 200** 时调用 —— 若对方直接返回 403，
    已经由状态码分类了。返回 ``"login"`` / ``"captcha"`` / ``"block"`` / ``""``。
    """
    if "html" not in (content_type or "").lower():
        return ""
    low_url = (url or "").lower()
    for hint in _LOGIN_HINTS:
        if hint in low_url:
            return "login"
    for hint in _CAPTCHA_HINTS:
        if hint in low_url:
            return "captcha"
    # 只嗅头部 64 KB：整页解码既慢又可能踩到编码坑。
    text = body[:65536].decode("utf-8", errors="ignore").lower()
    for hint in _CAPTCHA_HINTS:
        if hint in text:
            return "captcha"
    for hint in _BLOCK_HINTS:
        if hint in text:
            return "block"
    # 登录表单特征：有 password 输入框 + 少量正文
    if "<input" in text and 'type="password"' in text.replace("'", '"'):
        return "login"
    return ""


def _single_attempt(target: safety.UrlTarget, *, policy: CrawlPolicy,
                    accept: str, extra_headers: dict | None = None,
                    want: str = "html",
                    scope: SiteScope | None = None,
                    allowed_ports: tuple[int, ...] | None = None,
                    allowed_private: set[str] | None = None) -> _Attempt:
    """发起一次 HTTP 请求（**内部已含逐跳重定向的完整复查**）。

    ``want`` 只影响 ``Accept`` 头与大小上限（``"html"`` 用页面上限、
    ``"file"`` 用文件上限）；**不影响校验强度**。
    """
    limit = policy.max_page_bytes if want == "html" else policy.max_file_bytes
    headers = {
        # ⚠️ 可识别 UA —— 不伪装浏览器（规格书第五条第 2 点）
        "User-Agent": USER_AGENT,
        "Accept": accept,
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.6",
        "Accept-Encoding": "identity",  # 不请求压缩：避免解压膨胀绕过大小上限
        "Connection": "close",
    }
    if extra_headers:
        headers.update(extra_headers)

    context = _default_tls_context()
    current = target
    redirects: list[str] = []

    for hop in range(MAX_REDIRECTS + 1):
        ip_list = list(current.ips) or []
        if not ip_list:
            # 未解析（resolve=False 的场景不应走到这里）；保守拒绝。
            return _Attempt(OUTCOME_REJECTED, message="目标地址未通过解析校验")
        last_exc: Exception | None = None
        conn = None
        for ip in ip_list:
            try:
                conn = _make_pinned_connection(
                    current.host, current.port, ip, timeout=policy.timeout,
                    scheme=current.scheme,
                    context=context if current.scheme == "https" else None)
                # Host 头带端口（非默认端口时必须带，否则虚拟主机路由会错）
                host_header = current.host
                default = 443 if current.scheme == "https" else 80
                if current.port != default:
                    host_header = f"{current.host}:{current.port}"
                conn.putrequest("GET", current.path or "/",
                                skip_host=True, skip_accept_encoding=True)
                conn.putheader("Host", host_header)
                for k, v in headers.items():
                    conn.putheader(k, v)
                conn.endheaders()
                resp = conn.getresponse()
                break
            except (OSError, ssl.SSLError, http.client.HTTPException) as exc:
                last_exc = exc
                try:
                    if conn is not None:
                        conn.close()
                except Exception:  # noqa: BLE001
                    pass
                conn = None
                continue
        if conn is None:
            return _Attempt(_classify_exception(last_exc),
                            message=_exception_message(last_exc),
                            redirects=redirects)

        try:
            status = int(resp.status)
            headers_map = {k.lower(): v for k, v in resp.getheaders()}
            ctype = headers_map.get("content-type", "")
            clen_raw = (headers_map.get("content-length") or "").strip()
            clen = int(clen_raw) if clen_raw.isdigit() else None

            # ---- 重定向：**逐跳完整复查 + 重新钉死 IP** ----
            if status in (301, 302, 303, 307, 308):
                loc = headers_map.get("location", "")
                if not loc:
                    return _Attempt(OUTCOME_ERROR, status=status,
                                    message=f"HTTP {status} 但响应未给出 Location",
                                    redirects=redirects)
                if hop >= MAX_REDIRECTS:
                    return _Attempt(OUTCOME_TOO_MANY_REDIRECTS, status=status,
                                    message=f"重定向超过 {MAX_REDIRECTS} 跳，已中止",
                                    redirects=redirects)
                nxt = urllib.parse.urljoin(current.url, loc)
                try:
                    # ⚠️ 关键：重定向目标必须**重新过全套校验**（含 DNS 解析），
                    # 不能只比较主机名字符串。``scope`` 此时也必须带上 ——
                    # 否则一次 302 就能把采集带出授权范围（跨域/进内网）。
                    new_target = safety.validate_url(
                        nxt, scope=scope,
                        allowed_ports=allowed_ports,
                        require_https=False, resolve=True,
                        allowed_private=allowed_private)
                except UrlRejected as exc:
                    return _Attempt(OUTCOME_REJECTED, status=status,
                                    message=f"重定向目标不被允许：{exc.reason}",
                                    redirects=redirects)
                redirects.append(nxt)
                current = new_target
                continue

            # ---- 各类错误状态 ----
            if status == 429:
                ra = _parse_retry_after(headers_map.get("retry-after"))
                return _Attempt(OUTCOME_RATE_LIMITED, status=status,
                                retry_after=ra,
                                message=("对方限流（HTTP 429）"
                                         + (f"，要求等待 {ra:.0f} 秒" if ra else "")),
                                redirects=redirects)
            if status in (401, 403):
                return _Attempt(OUTCOME_FORBIDDEN, status=status,
                                message=(f"HTTP {status}：对方拒绝访问该资源"
                                         "（受限资源，不尝试绕过）"),
                                redirects=redirects)
            if status == 404 or status == 410:
                return _Attempt(OUTCOME_NOT_FOUND, status=status,
                                message=f"HTTP {status}：链接已失效，跳过",
                                redirects=redirects)
            if status >= 500:
                return _Attempt(OUTCOME_SERVER_ERROR, status=status,
                                message=f"HTTP {status}：服务端错误",
                                redirects=redirects)
            if status != 200:
                return _Attempt(OUTCOME_ERROR, status=status,
                                message=f"HTTP {status}：未预期的响应状态",
                                redirects=redirects)

            # ---- 长度声明先判一次（避免下到一半才发现超标）----
            if clen is not None and clen > limit:
                return _Attempt(OUTCOME_TOO_LARGE, status=status,
                                content_length=clen,
                                message=(f"资源声明大小 {clen / 1048576:.1f} MB，"
                                         f"超过上限 {limit / 1048576:.0f} MB"),
                                redirects=redirects)

            body, overflow = _read_limited(resp, limit)
            if overflow:
                return _Attempt(OUTCOME_TOO_LARGE, status=status,
                                content_length=clen,
                                message=(f"资源超过上限 {limit / 1048576:.0f} MB，"
                                         "已中断下载"),
                                redirects=redirects)
            if clen is not None and len(body) != clen:
                return _Attempt(OUTCOME_NETWORK, status=status,
                                content_length=clen,
                                message=(f"传输被截断：声明 {clen} 字节，"
                                         f"实收 {len(body)} 字节"),
                                redirects=redirects)
            if not body:
                return _Attempt(OUTCOME_ERROR, status=status,
                                message="响应内容为空", redirects=redirects)

            # ---- 登录/验证页识别（仅 HTML 且 200 时）----
            sniff = _looks_like_login_or_captcha(current.url, body, ctype)
            if sniff == "captcha":
                return _Attempt(OUTCOME_CAPTCHA, status=status,
                                message="对方要求人机验证，已停止（不尝试绕过）",
                                redirects=redirects)
            if sniff == "login":
                return _Attempt(OUTCOME_LOGIN_REQUIRED, status=status,
                                message="该页面要求登录，已停止（不尝试绕过）",
                                redirects=redirects)
            if sniff == "block":
                return _Attempt(OUTCOME_FORBIDDEN, status=status,
                                message="响应内容像是访问被拦页面，已停止",
                                redirects=redirects)

            return _Attempt(OUTCOME_OK, status=status, body=body,
                            final_url=current.url, content_type=ctype,
                            content_length=clen, redirects=redirects,
                            content_disposition=headers_map.get(
                                "content-disposition", ""))
        finally:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass

    return _Attempt(OUTCOME_TOO_MANY_REDIRECTS, message="重定向次数过多")


def _classify_exception(exc: Exception | None) -> str:
    if exc is None:
        return OUTCOME_NETWORK
    if isinstance(exc, (socket.timeout, TimeoutError)):
        return OUTCOME_TIMEOUT
    if isinstance(exc, ssl.SSLCertVerificationError):
        return OUTCOME_ERROR
    if isinstance(exc, ssl.SSLError):
        return OUTCOME_NETWORK
    return OUTCOME_NETWORK


def _exception_message(exc: Exception | None) -> str:
    if exc is None:
        return "网络请求失败"
    if isinstance(exc, socket.timeout) or isinstance(exc, TimeoutError):
        return "请求超时（网络不稳定或对方响应慢）"
    if isinstance(exc, ssl.SSLCertVerificationError):
        return f"TLS 证书校验失败：{exc.verify_message or exc}"
    if isinstance(exc, ssl.SSLError):
        return f"TLS 握手失败：{str(exc)[:100]}"
    return f"{type(exc).__name__}: {str(exc)[:120]}"


# ---------------------------------------------------------------- 对外接口


class Fetcher:
    """**同一站点范围内**的抓取器：承担限速、重试、被拒自停计数。

    为什么要把限速状态放在对象里而不是函数里：同站间隔必须**跨请求**累计，
    否则每调一次函数都"第一次请求，立即发出"，等于没有间隔。
    """

    def __init__(self, policy: CrawlPolicy, *, scope: SiteScope | None = None,
                 on_event=None, clock=None, sleeper=None,
                 allowed_ports: tuple[int, ...] | None = None,
                 require_https: bool = False):
        self.policy = policy.clamped()
        self.scope = scope
        self._on_event = on_event
        self._clock = clock or time.monotonic
        self._sleep = sleeper or time.sleep
        #: 是否强制 HTTPS。**默认 False**：规格书只要求"只允许 HTTP/HTTPS"，
        #: 未要求强制 HTTPS，而大量学校官网入口仍是 http（会 301 到 https）。
        #: 强制 HTTPS 会把它们整体拒之门外。安全性不依赖这一项 —— 真正兜底的是
        #: IP 白名单式判定（``is_global``）与站点范围。
        self.require_https = bool(require_https)
        #: 允许的端口。生产**不传** → :data:`safety.DEFAULT_ALLOWED_PORTS`
        #: （只 80/443）；本地模拟站测试显式传入随机端口。
        self.allowed_ports = (tuple(int(p) for p in allowed_ports)
                              if allowed_ports else None)
        self._last_at: float | None = None
        self.consecutive_blocks = 0
        self.total_bytes = 0
        self.requests = 0
        self.started_at = self._clock()
        self.stopped_reason = ""

    # ---- 内部 ----

    def _elapsed(self) -> float:
        return self._clock() - self.started_at

    def _budget_left(self) -> bool:
        return self._elapsed() < self.policy.max_total_seconds

    def _pace(self) -> None:
        """同站请求间隔（温和策略的核心）。"""
        if self._last_at is not None:
            wait = self.policy.delay() - (self._clock() - self._last_at)
            if wait > 0:
                self._sleep(wait)
        self._last_at = self._clock()

    def _emit(self, kind: str, **info) -> None:
        if self._on_event is None:
            return
        try:
            self._on_event(kind, info)
        except Exception:  # noqa: BLE001 - 回调失败不影响抓取
            pass

    # ---- 对外 ----

    def stop(self, reason: str) -> None:
        """记录停止原因（后续请求一律直接返回 stopped）。"""
        if not self.stopped_reason:
            self.stopped_reason = reason
            self._emit("stopped", reason=reason)

    def fetch(self, url: str, *, want: str = "html",
              accept: str = ACCEPT_DEFAULT,
              allowed_private: set[str] | None = None,
              total_bytes_left: int | None = None) -> FetchResult:
        """抓取一个 URL。**所有失败都以 :class:`FetchResult` 返回，不抛异常。**

        ``want``：``"html"``（页面）或 ``"file"``（候选文件）。
        ``total_bytes_left``：本次任务剩余的流量预算（由编排层维护）。
        """
        t0 = self._clock()
        if self.stopped_reason:
            return FetchResult(url=url, outcome=OUTCOME_ERROR, ok=False,
                               message=f"任务已停止：{self.stopped_reason}",
                               elapsed=self._clock() - t0)
        if not self._budget_left():
            self.stop(f"已超过总运行时长上限 {self.policy.max_total_seconds:.0f} 秒")
            return FetchResult(url=url, outcome=OUTCOME_ERROR, ok=False,
                               message=self.stopped_reason,
                               elapsed=self._clock() - t0)

        # ---- 校验（协议/端口/主机名/IP/站点范围 + DNS 解析）----
        try:
            target = safety.validate_url(
                url, scope=self.scope, allowed_ports=self.allowed_ports,
                require_https=self.require_https,
                allowed_private=allowed_private, resolve=True)
        except UrlRejected as exc:
            return FetchResult(url=url, outcome=OUTCOME_REJECTED, ok=False,
                               message=exc.reason, elapsed=self._clock() - t0)

        attempts = 0
        last: _Attempt | None = None
        max_tries = 1 + self.policy.max_retries
        while attempts < max_tries:
            attempts += 1
            self._pace()
            last = _single_attempt(target, policy=self.policy, accept=accept,
                                   want=want, scope=self.scope,
                                   allowed_ports=self.allowed_ports,
                                   allowed_private=allowed_private)
            self.requests += 1
            self._emit("request", url=url, outcome=last.outcome,
                       status=last.status, attempt=attempts)
            if last.outcome == OUTCOME_OK:
                break
            if last.outcome not in RETRYABLE_OUTCOMES:
                break
            if attempts < max_tries:
                if last.outcome == OUTCOME_RATE_LIMITED:
                    # ---- 429：遵守 Retry-After 暂停（规格书第五条第 3 点）----
                    ra = last.retry_after
                    if ra is not None and ra > self.policy.max_retry_after:
                        # 要求等待太久：不做无限等待，交给下面的"自停"逻辑收尾。
                        break
                    wait = (ra if ra is not None else self.policy.delay())
                    self._emit("rate_limited_pause", url=url,
                               wait=round(wait, 2), retry_after=ra,
                               attempt=attempts)
                    self._sleep(max(0.0, wait))
                else:
                    # 指数退避 + 抖动（规格书第五条第 3 点"有限重试 + 退避"）
                    back = min(2.0 ** (attempts - 1), 8.0) + random.uniform(0, 0.5)
                    self._emit("retry", url=url, outcome=last.outcome,
                               wait=round(back, 2), attempt=attempts)
                    self._sleep(back)

        result = FetchResult(
            url=url,
            outcome=last.outcome if last else OUTCOME_ERROR,
            ok=bool(last and last.outcome == OUTCOME_OK),
            status=last.status if last else None,
            body=last.body if last else b"",
            final_url=(last.final_url if last else "") or url,
            content_type=last.content_type if last else "",
            content_length=last.content_length if last else None,
            retry_after=last.retry_after if last else None,
            content_disposition=last.content_disposition if last else "",
            message=last.message if last else "未知错误",
            attempts=attempts,
            elapsed=self._clock() - t0,
            redirects=list(last.redirects) if last else [],
        )

        # ---- 流量累计 + 总流量上限 ----
        if result.ok:
            self.total_bytes += len(result.body)
            cap = total_bytes_left if total_bytes_left is not None else None
            if self.total_bytes > self.policy.max_total_bytes:
                self.stop(f"累计下载已达总流量上限 "
                          f"{self.policy.max_total_bytes / 1048576:.0f} MB")
            elif cap is not None and self.total_bytes > cap:
                self.stop("本次任务剩余流量预算已用尽")

        # ---- 连续被拒 → 自停（规格书第五条第 3 点）----
        # ⚠️ 语义必须精确：429 是"暂停后再试"，**单次** 429 不足以停站；
        # 只有当它已经重试过、仍然被拒（或要求等待过久）时才计入自停。
        if result.blocking:
            self.consecutive_blocks += 1
            if result.outcome == OUTCOME_RATE_LIMITED:
                ra = result.retry_after
                if ra is not None and ra > self.policy.max_retry_after:
                    self.stop(f"对方要求等待 {ra:.0f} 秒（超过上限 "
                              f"{self.policy.max_retry_after:.0f} 秒），已停止该网站任务")
                elif self.consecutive_blocks >= self.policy.max_consecutive_blocks:
                    self.stop(f"连续 {self.consecutive_blocks} 次被限流"
                              "（HTTP 429，每次都遵守了 Retry-After 仍被拒），"
                              "已自动停止该网站任务")
            elif result.outcome in (OUTCOME_LOGIN_REQUIRED, OUTCOME_CAPTCHA):
                # 登录/验证码是**硬墙**：不绕过，直接停（规格书第五条第 2/3 点）
                self.stop(f"{result.message}；已停止该网站任务（不尝试绕过登录/验证码）")
            elif self.consecutive_blocks >= self.policy.max_consecutive_blocks:
                self.stop(f"连续 {self.consecutive_blocks} 次被拒绝访问，"
                          "已自动停止该网站任务（不继续重试）")
        elif result.outcome == OUTCOME_REJECTED:
            # 安全校验拒绝**不计入被拒**：那是我们主动挡下的，不是对方拒绝。
            pass
        elif result.ok:
            # 只在**成功**时重置计数。中间夹着 404 之类的个别失败不算"不持续"，
            # 但一次成功说明对方仍在正常服务我们。
            self.consecutive_blocks = 0

        return result


__all__ = [
    "USER_AGENT", "MAX_REDIRECTS", "CrawlPolicy", "Fetcher", "FetchResult",
    "FetchBlocked", "OUTCOME_OK", "OUTCOME_FORBIDDEN", "OUTCOME_NOT_FOUND",
    "OUTCOME_RATE_LIMITED", "OUTCOME_SERVER_ERROR", "OUTCOME_TIMEOUT",
    "OUTCOME_NETWORK", "OUTCOME_LOGIN_REQUIRED", "OUTCOME_CAPTCHA",
    "OUTCOME_TOO_LARGE", "OUTCOME_TOO_MANY_REDIRECTS",
    "OUTCOME_REJECTED", "OUTCOME_ERROR",
    "BLOCKING_OUTCOMES", "RETRYABLE_OUTCOMES", "ACCEPT_DEFAULT",
]
