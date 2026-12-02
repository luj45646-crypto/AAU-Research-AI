# -*- coding: utf-8 -*-
"""URL 安全校验（网站采集的**第一道闸门**）。

本模块的定位
------------
本项目此前**没有任何 SSRF 防护**：``app/utils/security.py`` 只管 API Key，
``app/seed.py`` 的 ``check_download_url`` 只做「域名白名单 + HTTPS + 默认端口」，
且它的白名单是**写死的种子域名**。网站采集是"用户给什么网址就可能访问什么"，
威胁面完全不同，故安全校验单独成模块（规格书第五条第 4 点）。

三道闸门（**缺一不可，且必须同时成立**）
---------------------------------------
1. **URL 形态**：协议只能是 HTTP/HTTPS；不允许 userinfo（``user@host`` 是
   凭据走私的常见手法）；不允许反斜杠/空白/控制字符混进主机名；端口只能是
   80/443（测试可传入显式白名单端口集）。
2. **站点范围**：主机必须落在本次任务的允许集合内 —— 入口主机本身、
   显式追加的主机，以及（可选）它们的**下级子域**。**绝不允许"同一注册域的
   兄弟站点"**：入口是 ``a.edu.cn`` 时 ``b.edu.cn`` 必须被拒。
3. **解析后地址**：主机名解析出的**每一个** IP 都必须是**公网地址**
   （``ipaddress.is_global``）。私有网段、环回、链路本地、云元数据
   ``169.254.169.254``、NAT64 等一律拒绝。

为什么必须"解析后再校验"（防 DNS rebinding）
-------------------------------------------
只校验主机名的字符串是**不够的**：攻击者可以让 ``evil.example.com`` 在
第一次解析时给出公网 IP（骗过校验），在真正连接时给出 ``127.0.0.1``。
本模块的对策是**先解析、校验全部结果、再把连接钉死在已校验的那个 IP 上**
（见 :func:`resolve_public_target` 与 ``fetch`` 模块的 pinned 连接）。
本模块只负责"解析 + 判定 + 给出可连接的固定 IP"，**不发起连接**。

⚠️ 私有地址放行开关的边界
------------------------
:data:`PRIVATE_ALLOW_ENV` 与 ``private_allowlist`` 参数**只为本地模拟网站
测试而存在**。它要求调用方**显式列出**被放行的确切主机/IP，而不是一个
"允许内网"的布尔开关 —— 这样即使别处代码有 bug，也不可能顺手把
``169.254.169.254`` 放进来（它不在任何测试的名单里）。
"""
from __future__ import annotations

import ipaddress
import os
import socket
from dataclasses import dataclass, field
from urllib.parse import urlsplit

#: 允许的协议。**只允许 HTTP/HTTPS**（规格书第五条第 4 点）。
ALLOWED_SCHEMES = ("http", "https")

#: 允许的端口。生产默认只放 80/443；测试可通过 ``allowed_ports`` 传入
#: 本地模拟服务器的随机端口。
DEFAULT_ALLOWED_PORTS = (80, 443)

#: 协议 → 默认端口。
_SCHEME_PORT = {"http": 80, "https": 443}

#: 云服务元数据地址（**必须显式拒绝**）。虽然它们通常落在链路本地/保留网段，
#: 已被 ``is_global`` 挡掉，但这里单独列出并给出**可读的拒绝原因**：
#: 命中它时错在"有人想读云凭据"，不是普通的"域名不在范围内"。
CLOUD_METADATA_ADDRESSES = frozenset({
    "169.254.169.254",          # AWS / Azure / GCP / 阿里云 / 腾讯云 通用
    "169.254.170.2",            # AWS ECS task metadata
    "100.100.100.200",          # 阿里云元数据
    "fd00:ec2::254",            # AWS IPv6 元数据
    "metadata.google.internal",  # GCP 主机名形态
})

#: 单标签主机名（``localhost`` / ``intranet`` 这类没有点的名字）。
#: 一律拒绝：它们不可能是公网站点，且可能被 DNS 搜索域后缀补全成内网地址。
_BLOCKED_HOSTNAMES = frozenset({
    "localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback",
    "metadata", "metadata.google.internal", "instance-data",
})

#: 内网/保留用途的**主机名后缀**。这些后缀 RFC 明确保留给私有用途，
#: 不可能对应公网站点。
_BLOCKED_HOST_SUFFIXES = (
    ".localhost", ".local", ".localhost.localdomain", ".localdomain",
    ".internal", ".intranet", ".corp", ".home", ".home.arpa", ".lan",
    ".private", ".test", ".invalid", ".example", ".onion",
)

#: 环境变量：置为 ``1`` 时才承认 ``private_allowlist``。
#: **生产部署不设它**；它存在的意义是让"本地模拟网站"的自动化测试能跑，
#: 同时让"生产误开内网"这件事需要两个开关同时打开、且留痕。
PRIVATE_ALLOW_ENV = "AHAU_WEBCOLLECT_ALLOW_PRIVATE"

#: 环境变量：额外放行的端口（逗号分隔）。**同样只在 ``PRIVATE_ALLOW_ENV=1``
#: 时生效**，用途是本地模拟站的端到端测试（模拟站跑在高位端口）。
ALLOWED_PORTS_ENV = "AHAU_WEBCOLLECT_ALLOW_PORTS"


class UrlRejected(ValueError):
    """URL 未通过安全校验。

    携带 ``reason``（给用户看的中文说明）与 ``tag``（机器可读的分类，
    便于测试逐类断言、也便于界面把拒绝原因归类统计）。
    """

    def __init__(self, reason: str, tag: str = "rejected"):
        super().__init__(reason)
        self.reason = reason
        self.tag = tag


# ---------------------------------------------------------------- IP 判定


def _as_ip(text: str):
    """把字符串解析成 IP 对象（处理 IPv4-mapped IPv6）；不是 IP 则返回 None。"""
    try:
        ip = ipaddress.ip_address(text)
    except ValueError:
        return None
    # ``::ffff:127.0.0.1`` 这类 v4-mapped 地址若只看 IPv6 属性会漏判，
    # 必须先还原成 IPv4 再判。
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    return ip


def classify_ip(ip_text: str) -> tuple[bool, str]:
    """:返回 ``(是否可访问, 拒绝原因)``。

    判定顺序刻意从"最具体的坏"到"最一般的坏"，让拒绝原因可读：
    用户看到"目标是云元数据地址"比看到"目标不是公网地址"有用得多。
    """
    if str(ip_text).lower() in CLOUD_METADATA_ADDRESSES:
        return False, "目标是云服务元数据地址（可能用于窃取云凭据），已拒绝"

    ip = _as_ip(ip_text)
    if ip is None:
        return False, f"无法解析为 IP 地址：{ip_text}"

    # 顺序：越具体的越先报，让原因可读。
    for label, flag in (
        ("未指定地址（0.0.0.0 / ::）", "is_unspecified"),
        ("环回地址", "is_loopback"),
        ("链路本地地址", "is_link_local"),
        ("组播地址", "is_multicast"),
        ("私有地址", "is_private"),
        ("保留地址", "is_reserved"),
    ):
        try:
            if bool(getattr(ip, flag)):
                return False, f"目标是{label}（{ip}），已拒绝"
        except AttributeError:  # pragma: no cover - 老版本 Python 无该属性
            continue

    # 兜底总闸：``is_global`` 是 IANA 分派口径的"可在公网路由"判定，
    # 覆盖 100.64/10（运营商 NAT）、192.0.0.0/24、198.18/15（基准测试）、
    # 240/4、2002::/16（6to4）、64:ff9b::/96（NAT64）等上面没单列的范围。
    try:
        if not bool(ip.is_global):
            return False, f"目标 {ip} 不是公网可路由地址（疑似内网/保留网段），已拒绝"
    except AttributeError:  # pragma: no cover
        pass
    return True, ""


# ---------------------------------------------------------------- 主机名判定


def normalize_host(host: str) -> str:
    """主机名归一：去首尾空白与尾点、转小写。

    尾点必须去掉 —— ``localhost.`` 与 ``localhost`` 是同一个目标，
    但字符串比较会漏判（这是绕过黑名单的经典手法）。
    """
    h = (host or "").strip().rstrip(".").lower()
    return h


def classify_hostname(host: str) -> tuple[bool, str]:
    """对**主机名本身**（未解析）做形态校验。"""
    h = normalize_host(host)
    if not h:
        return False, "地址缺少主机名"
    if len(h) > 253:
        return False, "主机名过长，已拒绝"
    if h in _BLOCKED_HOSTNAMES:
        return False, f"不允许访问 {h}（本机/元数据类主机名）"
    for suffix in _BLOCKED_HOST_SUFFIXES:
        if h.endswith(suffix):
            return False, f"不允许访问 {h}（{suffix} 属保留用途的私有后缀）"
    if " " in h or "\t" in h:
        return False, "主机名含空白字符，已拒绝"
    # 单标签（无点）主机名：不可能是公网站点，且可能被 DNS 搜索域补全。
    if "." not in h and _as_ip(h) is None:
        return False, (f"不允许访问单标签主机名 {h}"
                       "（可能被 DNS 搜索域补全为内网地址）")
    return True, ""


def resolve_public_target(host: str, port: int, *,
                          allowed_private: set[str] | None = None
                          ) -> list[str]:
    """解析主机名并校验**每一个**返回的 IP，全部通过才放行。

    **为什么"每一个"而不是"第一个"**：DNS 返回多条记录时，攻击者可以把
    公网 IP 与内网 IP 混在一起，赌我们只校验第一条、却连到另一条。
    要么全过，要么整体拒绝。

    返回**已校验**的 IP 列表（调用方应把连接钉死在其中一个上，
    从而消除"解析与连接之间被改写"的时间窗）。
    解析失败抛 :class:`UrlRejected`。
    """
    h = normalize_host(host)
    ok, why = classify_hostname(h)
    if not ok:
        raise UrlRejected(why, "hostname")

    allow = {normalize_host(x) for x in (allowed_private or set())}
    literal = _as_ip(h)
    if literal is not None:
        # 主机名本身就是 IP：无需解析，直接判。
        if h in allow:
            return [h]
        ok, why = classify_ip(str(literal))
        if not ok:
            raise UrlRejected(why, "ip")
        return [str(literal)]

    if h in allow:
        # 测试台账里的主机名（例如本地模拟站）不解析也能放行。
        try:
            infos = socket.getaddrinfo(h, port, proto=socket.IPPROTO_TCP)
        except OSError as exc:
            raise UrlRejected(f"域名 {h} 解析失败：{exc}", "dns") from exc
        return sorted({str(i[4][0]) for i in infos}) or [h]

    try:
        infos = socket.getaddrinfo(h, port, proto=socket.IPPROTO_TCP)
    except OSError as exc:
        raise UrlRejected(f"域名 {h} 解析失败：{exc}", "dns") from exc
    ips = sorted({str(i[4][0]) for i in infos})
    if not ips:
        raise UrlRejected(f"域名 {h} 未解析出任何地址", "dns")

    bad: list[str] = []
    for ip in ips:
        ok_ip, why_ip = classify_ip(ip)
        if not ok_ip:
            bad.append(f"{ip}：{why_ip}")
    if bad:
        raise UrlRejected(
            f"域名 {h} 指向不允许访问的地址 —— " + "；".join(bad),
            "ip",
        )
    return ips


# ---------------------------------------------------------------- 站点范围


@dataclass(frozen=True)
class SiteScope:
    """本次采集允许访问的**网站范围**。

    规格书要求"默认整个网站、但必须严格限制跨域"。本类就是这个"范围"的
    唯一权威定义，发现层每提取到一个链接都要拿它过一遍。

    允许集合 = 入口主机 + ``extra_hosts``（用户显式追加）
    + （``allow_subdomains`` 时）上述每个主机的**下级子域**。

    ⚠️ **子域匹配不等于"同注册域"**：``.endswith("." + base)`` 保证
    ``lib.ahau.edu.cn`` 在 ``ahau.edu.cn`` 范围内，而 ``other.edu.cn``
    与 ``ahau.edu.cn`` 互为兄弟，**不会**被放行。
    """

    entry_host: str
    extra_hosts: tuple[str, ...] = ()
    allow_subdomains: bool = True
    #: 未显式指定范围时的补充：入口主机是 ``www.x.edu.cn`` 形态时，
    #: 把父域 ``x.edu.cn`` 也纳入范围。**为什么需要**：学校官网入口几乎
    #: 总带 ``www.``，而站内链接大量指向裸域 ``x.edu.cn`` 及其子域；
    #: 不补这一步会导致"扫完首页就没了"的假结果。这是一条**明确且可见**
    #: 的放宽规则（界面会列出最终允许的主机），不是隐式通配。
    include_parent_of_www: bool = True

    @property
    def bases(self) -> tuple[str, ...]:
        """参与匹配的基础主机集合（已归一、去重、保持稳定顺序）。"""
        out: list[str] = []
        entry = normalize_host(self.entry_host)
        if entry:
            out.append(entry)
            if (self.include_parent_of_www and entry.startswith("www.")
                    and entry.count(".") >= 2):
                parent = entry[4:]
                if parent:
                    out.append(parent)
        for h in self.extra_hosts:
            hh = normalize_host(h)
            if hh:
                out.append(hh)
        # 去重且保序（Python 3.7+ dict 保序）
        return tuple(dict.fromkeys(out))

    def contains(self, host: str) -> bool:
        """该主机是否在范围内。"""
        h = normalize_host(host)
        if not h:
            return False
        for base in self.bases:
            if h == base:
                return True
            if self.allow_subdomains and h.endswith("." + base):
                return True
        return False

    def describe(self) -> str:
        """给用户看的范围说明（界面直接展示，避免"我到底扫了哪些站"说不清）。"""
        bases = self.bases or ("（未设置）",)
        text = "、".join(f"{b} 及其子域" if self.allow_subdomains else b
                         for b in bases)
        return text


# ---------------------------------------------------------------- URL 校验


@dataclass
class UrlTarget:
    """一条**已通过全部校验**、可安全连接的 URL。"""

    url: str
    scheme: str
    host: str
    port: int
    path: str
    #: 已解析并校验过的 IP；连接时应钉死其中一个，**不要重新解析**。
    ips: list[str] = field(default_factory=list)
    #: 主机名本身就是 IP 时为 True（此时不再做 DNS 解析，也就不存在 rebinding）。
    literal_ip: bool = False


def _split_netloc(netloc: str) -> None:
    """对 netloc 做形态体检（**在 urlparse 之前**，因为 urlparse 会容错消化它们）。"""
    if "\\" in netloc:
        # 某些解析器把 ``\`` 当 ``/``，会让 ``http://a.com\.evil.com`` 这类
        # 地址在不同组件间产生歧义。
        raise UrlRejected("地址中不允许出现反斜杠", "malformed")
    for ch in netloc:
        if ord(ch) < 0x20 or ord(ch) == 0x7F:
            raise UrlRejected("地址中含控制字符，已拒绝", "malformed")
    if any(c.isspace() for c in netloc):
        raise UrlRejected("地址中含空白字符，已拒绝", "malformed")


def validate_url(url: str, *, scope: SiteScope | None = None,
                 allowed_ports: tuple[int, ...] | None = None,
                 require_https: bool = True,
                 allowed_private: set[str] | None = None,
                 resolve: bool = True) -> UrlTarget:
    """把 URL 校验成一个 :class:`UrlTarget`；不通过抛 :class:`UrlRejected`。

    参数
    ----
    - ``scope``：站点范围。传 ``None`` 表示**只做通用安全校验**（用于校验
      用户输入的入口地址本身 —— 此时范围还没建立）。
    - ``allowed_ports``：允许的端口。默认 :data:`DEFAULT_ALLOWED_PORTS`；
      本地模拟站测试传入随机端口。
    - ``require_https``：是否强制 HTTPS。入口地址**不强制**（很多学校官网
      仍是 http，但会自动跳转），**跟随链接时强制与否由调用方决定**。
      下载文件时调用方应传 ``True``（除非目标是同一 http 站点的相对路径）。
    - ``allowed_private``：**仅供本地模拟站测试**，见模块 docstring。
    - ``resolve``：是否做 DNS 解析（``False`` 时只做形态校验，用于纯文本
      处理场景，如批量过滤清单，避免每个链接都去解析一次）。
    """
    raw = (url or "").strip()
    if not raw:
        raise UrlRejected("地址为空", "empty")
    if any(ord(ch) < 0x20 for ch in raw):
        raise UrlRejected("地址中含控制字符，已拒绝", "malformed")

    try:
        parts = urlsplit(raw)
    except ValueError as exc:
        raise UrlRejected(f"地址无法解析：{exc}", "malformed") from exc

    scheme = (parts.scheme or "").lower()
    if scheme not in ALLOWED_SCHEMES:
        raise UrlRejected(
            f"只允许 http/https 协议（当前为「{scheme or '无协议'}」），已拒绝",
            "scheme")
    if require_https and scheme != "https":
        raise UrlRejected(f"该用途要求 HTTPS（当前为 {scheme}），已拒绝", "scheme")
    if parts.username or parts.password:
        raise UrlRejected("地址中不允许携带用户名/密码（凭据走私），已拒绝",
                          "userinfo")

    netloc = parts.netloc or ""
    _split_netloc(netloc)

    try:
        host = parts.hostname or ""
    except ValueError as exc:
        raise UrlRejected(f"主机名非法：{exc}", "malformed") from exc
    host = normalize_host(host)
    if not host:
        raise UrlRejected("地址缺少主机名", "hostname")

    # ---- 端口：默认只放 80/443 ----
    try:
        port = parts.port
    except ValueError:
        raise UrlRejected("端口非法或超出范围，已拒绝", "port") from None
    port = int(port) if port is not None else _SCHEME_PORT[scheme]
    allowed = tuple(int(p) for p in (allowed_ports or DEFAULT_ALLOWED_PORTS))
    if port not in allowed:
        raise UrlRejected(
            f"仅允许标准端口 {'/'.join(str(p) for p in allowed)}，"
            f"当前为 {port}，已拒绝", "port")

    # ---- 站点范围 ----
    if scope is not None and not scope.contains(host):
        raise UrlRejected(
            f"{host} 不在本次允许采集的范围内（{scope.describe()}），已拒绝",
            "offscope")

    literal = _as_ip(host) is not None
    ips: list[str] = []
    if resolve:
        ips = resolve_public_target(host, port, allowed_private=allowed_private)

    # 规范化 URL：去掉 fragment（服务端看不到它，留着只会让同一资源被去重成两条）
    path = parts.path or "/"
    query = f"?{parts.query}" if parts.query else ""
    clean = f"{scheme}://{parts.netloc}{path}{query}"
    return UrlTarget(url=clean, scheme=scheme, host=host, port=port,
                     path=path + query, ips=ips, literal_ip=literal)


# ---------------------------------------------------------------- 测试开关


def private_allow_from_env() -> set[str]:
    """读取"私有地址放行"名单（**仅测试环境使用**）。

    必须同时满足两件事才会生效：
    1. 环境变量 :data:`PRIVATE_ALLOW_ENV` 置为 ``1``；
    2. 变量里列出的确切主机/IP。

    生产部署不设该变量 —— 于是 ``private_allowlist`` 连传都不会被承认。
    """
    if os.environ.get(PRIVATE_ALLOW_ENV, "").strip() != "1":
        return set()
    raw = os.environ.get(PRIVATE_ALLOW_ENV + "_HOSTS", "")
    return {normalize_host(x) for x in raw.split(",") if x.strip()}


def allowed_ports_from_env() -> tuple[int, ...] | None:
    """读取"额外放行端口"（**仅测试环境使用**，界面级端到端测试需要）。

    为什么需要它：界面路径（``views/web_collect.py``）内部自建
    :class:`~app.webcollect.pipeline.Collector`，调用方**没法**从外部注入
    ``allowed_ports``。而本地模拟站跑在高位端口上，要端到端验证
    "点扫描 → 真实 HTTP → 落库 → 刷新后仍在"这条链路，就必须有办法
    让界面那侧也认得这个端口。

    与 :func:`private_allow_from_env` 同样的双保险：**必须**把
    :data:`PRIVATE_ALLOW_ENV` 置为 ``1``，端口才被承认。生产部署不设该
    变量，于是函数恒返回 ``None``，端口限制回到默认的 80/443。
    """
    if os.environ.get(PRIVATE_ALLOW_ENV, "").strip() != "1":
        return None
    raw = os.environ.get(ALLOWED_PORTS_ENV, "")
    ports: list[int] = []
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        try:
            port = int(item)
        except ValueError:
            continue
        if 1 <= port <= 65535:
            ports.append(port)
    return tuple(ports) or None


__all__ = [
    "ALLOWED_SCHEMES", "DEFAULT_ALLOWED_PORTS", "CLOUD_METADATA_ADDRESSES",
    "PRIVATE_ALLOW_ENV", "ALLOWED_PORTS_ENV", "UrlRejected", "UrlTarget",
    "SiteScope", "classify_ip", "classify_hostname", "normalize_host",
    "resolve_public_target", "validate_url", "private_allow_from_env",
    "allowed_ports_from_env",
]
