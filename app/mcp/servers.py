"""MCP Server 连接的**配置结构**与校验（阶段 3A）。

设计要点（对应负责人下达的 R1–R8 与 3A 验收）
--------------------------------------------
1. **默认拒绝**：``enabled`` 默认 ``False`` —— 新建的 Server 在用户显式启用前
   **不参与任何连接与调用**。这与 Skill 的"新建即关闭"同一口径（2B）。
2. **配置即数据**：本模块只描述"怎么连"，**不含任何 I/O** —— 便于离线测试，
   也让存储（config.json / store.db）成为可替换的细节。
3. **凭据不落日志**：``headers`` 可能带 ``Authorization`` 之类的令牌，
   故提供 :meth:`McpServerConfig.redacted` 用于展示/上报，**永不**打印原值。
4. **URL 校验前置**：只允许 ``http`` / ``https``，且**拒绝** URL 内嵌用户名口令
   （``http://user:pass@host``）—— 凭据必须放 ``headers``，否则会进日志与历史。
5. **传输可扩展**：``transport`` 支持 ``"http"``（Streamable HTTP，阶段 3A）与
   ``"stdio"``（本地子进程，阶段 3E）；两者都经 :mod:`app.mcp.transport` 的
   同一层薄适配进入会话逻辑，会话侧**不需要知道**用的是哪一种。
   stdio 的 ``command`` / ``args`` 在此层做**前置校验**：命令里混进整条命令行
   （``"npx -y xxx"``）是最常见的手抄错误，而"不起 shell"的实现只会报
   "找不到可执行文件" —— 两种故障长得完全不一样，必须在这里就分开。
6. **授权也是配置**（阶段 3B）：``enabled`` 是 **Server 级**授权，
   ``allow_tools`` 是 **工具级**授权，两者**都默认拒绝、都不由远端内容决定**。
   授权与"怎么连"是两件事，因此 :meth:`fingerprint` **不含** ``allow_tools``
   —— 改授权不该把已经建好的连接踢掉。
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from app.mcp.errors import McpConfigError
from app.mcp.names import SEPARATOR, check_segment

#: 支持的传输方式：``http``（远程端点）/ ``stdio``（本地子进程）。
TRANSPORTS = ("http", "stdio")

#: Server 名称允许的字符。
#:
#: ⚠️ 阶段 3B 起**收紧了**：原先允许 ``.``，但 Server 名会成为本地工具名
#: ``mcp__<server>__<tool>`` 的一段，而通道对 function name 只允许
#: ``[A-Za-z0-9_-]``。留一个 ``.`` 在这里，就会在**注册工具时**才炸，
#: 或者被迫在生成名字时做**不可逆**的字符替换（把两个 Server 塌成同一个）。
#: 因此把校验前移到配置层：不合法在**存配置时**就报错。
_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

#: 名称里**不允许**的双下划线（它是 MCP 工具名的分隔符，留着会歧义）。
_NAME_SEP = SEPARATOR


@dataclass
class McpServerConfig:
    """一台 MCP Server 的连接配置（纯数据）。"""

    name: str
    url: str = ""
    transport: str = "http"
    headers: dict[str, str] = field(default_factory=dict)
    #: 默认关闭 —— 用户显式启用后才参与连接（默认拒绝）。
    enabled: bool = False
    #: **工具级**授权白名单（远端**原始**工具名）。空 = 一个都不授权（默认拒绝）。
    #:
    #: 为什么不用"启用 Server 即授权其全部工具"：那等于把授权粒度放大到
    #: "一个远端服务想加什么工具就加什么工具"，用户在界面上根本来不及看。
    #: 故本实现的策略是 **Server 授权 ∧ 工具显式列入**，两个条件都要满足，
    #: Server 授权**不会**自动代替工具授权。
    #:
    #: ⚠️ 这份名单**只来自本配置**，绝不采信 MCP Server 返回值里的任何"权限"字段
    #: —— 远端说"我有权调用"不构成授权。
    allow_tools: tuple[str, ...] = ()
    connect_timeout: float = 10.0
    read_timeout: float = 30.0
    #: stdio：可执行文件（绝对路径，或在 ``PATH`` 里能解析到的名字）。
    command: str = ""
    #: stdio：**逐项**参数（不是一整条命令行；实现不起 shell）。
    args: list[str] = field(default_factory=list)

    # ------------------------------------------------------------------ 校验
    def validate(self) -> "McpServerConfig":
        """校验并**返回自身**（便于链式调用）；不合法即抛 :class:`McpConfigError`。"""
        if not isinstance(self.name, str) or not _NAME_RE.match(self.name):
            raise McpConfigError(
                f"Server 名称不合法：{self.name!r}（只允许字母/数字/_.-，长度 1–64）")
        if _NAME_SEP in self.name:
            raise McpConfigError(
                f"Server 名称不得包含 {_NAME_SEP!r}（它是 MCP 工具名的分隔符）：{self.name!r}")
        if self.transport not in TRANSPORTS:
            raise McpConfigError(
                f"不支持的传输方式：{self.transport!r}（可选 {TRANSPORTS}）")
        for label, value in (("connect_timeout", self.connect_timeout),
                             ("read_timeout", self.read_timeout)):
            if not isinstance(value, (int, float)) or isinstance(value, bool) or value <= 0:
                raise McpConfigError(f"{label} 必须为正数：{value!r}")
        if self.transport == "http":
            self._validate_url()
        else:
            self._validate_stdio()
        self._validate_headers()
        self._validate_allow_tools()
        return self

    def _validate_stdio(self) -> None:
        """stdio 命令校验：**拒绝**手抄错误，不做静默清洗。

        这里要挡住三类真实的错：
        1. 空命令（忘填）；
        2. 把**整条命令行**塞进 command（``"npx -y @scope/server"``）—— 本实现
           不起 shell，只会报"找不到可执行文件"，用户会完全看不懂；
        3. argv 里出现 ``NUL``（内核层面就是非法的，POSIX 直接 ``ValueError``）。
        顺带把 ``args`` 归一成 ``list[str]``，避免下游 ``Popen`` 抛出不带上下文的错误。
        """
        command = self.command if isinstance(self.command, str) else ""
        if not command.strip():
            raise McpConfigError("stdio 传输必须提供 command（可执行文件，不是整条命令行）")
        if command != command.strip():
            raise McpConfigError(
                f"command 首尾不得有空白：{self.command!r}（空白不会被执行层去掉）")
        if "\x00" in command:
            raise McpConfigError("command 不得包含 NUL 字符")
        if (" " in command or "\t" in command) and not os.path.isabs(command):
            raise McpConfigError(
                f"command 只能是可执行文件本身，不能是整条命令行：{command!r}；"
                "请把后面的内容拆到 args 里（本实现不起 shell，不会替你切分）")
        if isinstance(self.args, str):              # 常见误用：把命令行尾巴当字符串
            raise McpConfigError("args 必须是逐项参数序列（如 ['-y','pkg']），不能是字符串")
        cleaned: list[str] = []
        for raw in self.args:
            if not isinstance(raw, str):
                raise McpConfigError(f"args 的每一项都必须是字符串：{raw!r}")
            if "\x00" in raw:
                raise McpConfigError("args 不得包含 NUL 字符")
            if not raw:
                raise McpConfigError("args 不得包含空字符串项")
            cleaned.append(raw)
        self.command = command
        self.args = cleaned
        self._validate_headers()
        self._validate_allow_tools()
        return self

    def _validate_allow_tools(self) -> None:
        """工具级白名单：**拒绝**非法名（不做任何静默清洗），重复项去重。"""
        if isinstance(self.allow_tools, str):      # 常见误用：把逗号串当序列
            raise McpConfigError(
                "allow_tools 必须是名称序列（如 ['search','fetch']），不能是字符串")
        cleaned: list[str] = []
        for raw in self.allow_tools:
            name = check_segment("工具", raw)      # 非法即抛 McpConfigError
            if name not in cleaned:
                cleaned.append(name)
        self.allow_tools = tuple(cleaned)

    def _validate_url(self) -> None:
        url = str(self.url or "").strip()
        if not url:
            raise McpConfigError("http 传输必须提供 url")
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https"):
            raise McpConfigError(
                f"URL 协议必须是 http/https：{self.url!r}")
        if not parts.hostname:
            raise McpConfigError(f"URL 缺少主机名：{self.url!r}")
        if parts.username or parts.password:
            raise McpConfigError(
                "URL 中不得内嵌用户名/口令（凭据请放 headers，避免进日志与历史）")

    def _validate_headers(self) -> None:
        if not isinstance(self.headers, dict):
            raise McpConfigError("headers 必须是字符串到字符串的映射")
        for key, value in self.headers.items():
            if not isinstance(key, str) or not isinstance(value, str):
                raise McpConfigError("headers 的键与值都必须是字符串")

    # ------------------------------------------------------------------ 展示
    #: 需要掩码的敏感头（小写；子串匹配）。
    _SENSITIVE = ("authorization", "cookie", "token", "key", "secret", "password")

    def redacted(self) -> dict[str, Any]:
        """供展示/上报的安全副本：敏感头只留**掩码**，绝不回显原值。"""
        return {
            "name": self.name,
            "url": self.url,
            "transport": self.transport,
            "enabled": self.enabled,
            "allow_tools": list(self.allow_tools),
            "connect_timeout": self.connect_timeout,
            "read_timeout": self.read_timeout,
            "headers": {
                key: ("***" if any(tok in key.lower() for tok in self._SENSITIVE)
                      else value)
                for key, value in self.headers.items()
            },
            "command": self.command,
            "args": list(self.args),
        }

    # ------------------------------------------------------------------ 授权
    #: 本阶段实行的授权策略（**写在这里，避免各调用点各判一套**）：
    #:   · Server 级：``enabled`` 为真才算授权；
    #:   · 工具级：``allow_tools`` 显式列入才算授权；
    #:   · 两者**都**要满足 —— Server 授权**不**自动代替工具授权；
    #:   · 默认拒绝：新配置的 ``enabled=False``、``allow_tools=()``，
    #:     因此"什么都不做"= 什么都不暴露（这是刻意的，不是漏配）。
    @property
    def server_authorized(self) -> bool:
        """Server 级授权（= 是否允许连接与发现）。"""
        return bool(self.enabled)

    def allows_tool(self, remote_name: str) -> bool:
        """该**远端原始工具名**是否被授权暴露给模型。"""
        return self.server_authorized and remote_name in set(self.allow_tools)

    def authorized_tools(self) -> tuple[str, ...]:
        """已授权的远端工具名（保持配置顺序）。"""
        return tuple(self.allow_tools) if self.server_authorized else ()

    # ------------------------------------------------------------ 序列化
    def to_dict(self) -> dict[str, Any]:
        """完整序列化（**含**凭据）—— 只用于落盘，不得用于日志。"""
        return {
            "name": self.name,
            "url": self.url,
            "transport": self.transport,
            "headers": dict(self.headers),
            "enabled": bool(self.enabled),
            "allow_tools": list(self.allow_tools),
            "connect_timeout": float(self.connect_timeout),
            "read_timeout": float(self.read_timeout),
            "command": self.command,
            "args": list(self.args),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "McpServerConfig":
        """从落盘结构还原并**校验**（不合法即抛 :class:`McpConfigError`）。"""
        if not isinstance(data, dict):
            raise McpConfigError("Server 配置必须是对象")
        known = {"name", "url", "transport", "headers", "enabled", "allow_tools",
                 "connect_timeout", "read_timeout", "command", "args"}
        unknown = set(data) - known
        if unknown:
            raise McpConfigError(f"未知配置字段：{sorted(unknown)}")
        cfg = cls(
            name=str(data.get("name", "")),
            url=str(data.get("url", "")),
            transport=str(data.get("transport", "http")),
            headers=dict(data.get("headers") or {}),
            enabled=bool(data.get("enabled", False)),
            # 缺省 = 空白名单（默认拒绝）；旧配置没有这个键也能安全读入。
            allow_tools=tuple(data.get("allow_tools") or ()),
            connect_timeout=data.get("connect_timeout", 10.0),
            read_timeout=data.get("read_timeout", 30.0),
            command=str(data.get("command", "")),
            args=list(data.get("args") or []),
        )
        return cfg.validate()

    def fingerprint(self) -> str:
        """**连接参数**的指纹（含凭据）—— 变了就必须丢弃缓存的连接。

        ⚠️ 刻意**排除** ``allow_tools``：授权不是连接参数。改一次授权就把连接
        踢掉、逼着重握手，纯属自找抖动（还会在界面上表现为"改个开关就重连"）。
        授权变化由 :class:`app.mcp.registry.McpToolRegistry` 单独同步 —— 它
        只增删登记表里的条目，**不碰**连接。
        """
        import json
        import hashlib
        payload_dict = self.to_dict()
        payload_dict.pop("allow_tools", None)
        payload = json.dumps(payload_dict, sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]
