"""MCP 工具的**本地命名空间**（阶段 3B）。

为什么必须自己造命名空间
------------------------
MCP 是外部的、多来源的：两台 Server 各有一个 ``search`` 是完全正常的事。
若直接用远端名登记，后登记的那个会把先登记的**静默覆盖**掉 —— 于是模型看到的
工具描述与真正被调用的实现就不是同一个东西了，而这种错在界面上完全看不出来。

规则（**可逆、可测**）
----------------------
``mcp__<server>__<tool>``

  · 前缀 ``mcp__`` 保证**绝不可能**撞上 8 个 native 工具（它们的名字不含 ``__``）；
  · ``__`` 是分隔符，因此 Server 名、工具名、以及 native 工具名都**不得含 ``__``**
    （含则**明确报错**，绝不做猜测式切分）；
  · 分隔符只出现两次 ⇒ :func:`parse_local_tool_name` 能**精确**还原
    ``(server, 远端工具名)``，调用时不会投错 Server；
  · 总长受通道限制（:data:`MAX_TOOL_NAME_CHARS`），超长**明确报错**而不是悄悄截断
    —— 截断会让两个不同的远端工具塌成同一个名字，那是最难查的一类错。

⚠️ 命名空间解决的是"**互不覆盖**"，不是"**可信**"：远端工具能不能被模型看见、
能不能被执行，由授权（:meth:`app.mcp.servers.McpServerConfig.allows_tool`）
与执行侧的独立校验决定，与本模块无关。
"""

from __future__ import annotations

import re

from app.mcp.errors import McpConfigError

#: 本地工具名的前缀。native 工具名不含 ``__``，因此这个前缀天然互斥。
LOCAL_PREFIX = "mcp__"

#: Server 名与工具名之间的分隔符。
SEPARATOR = "__"

#: 单段名称允许的字符（同时也是通道对 function name 的要求：只允许 ``[A-Za-z0-9_-]``）。
SEGMENT_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

#: 本地工具名的长度上限（多数通道对 function name 的限制是 64）。
MAX_TOOL_NAME_CHARS = 64


class McpToolNameError(McpConfigError):
    """本地工具名无法生成（非法字符 / 含分隔符 / 超长 / 冲突）。

    刻意继承 :class:`McpConfigError`：它属于"配置或远端数据不合法"这一类，
    调用方据此把它当作**不可重试**的错误如实上报。
    """


def check_segment(label: str, text: object) -> str:
    """校验名称的一段（Server 名或工具名），返回原文；不合法即抛错。"""
    if not isinstance(text, str) or not SEGMENT_RE.match(text):
        raise McpToolNameError(
            f"{label}名不合法：{text!r}（只允许字母/数字/_/-，长度 1–64）")
    if SEPARATOR in text:
        raise McpToolNameError(
            f"{label}名不得包含 {SEPARATOR!r}（它是命名空间的分隔符）：{text!r}")
    return text


def local_tool_name(server: str, tool: str) -> str:
    """``(Server, 远端工具名)`` → 本地工具名；不合法/超长即**明确报错**。

    纯函数、无状态：同样的输入永远得到同样的名字（这正是"可测"的前提）。
    """
    check_segment("Server", server)
    check_segment("工具", tool)
    local = f"{LOCAL_PREFIX}{server}{SEPARATOR}{tool}"
    if len(local) > MAX_TOOL_NAME_CHARS:
        raise McpToolNameError(
            f"本地工具名超长（{len(local)} > {MAX_TOOL_NAME_CHARS}）：{local!r}"
            "（请缩短 Server 名或远端工具名；本实现**不截断**，"
            "截断会让两个不同的工具塌成同一个名字）")
    return local


def parse_local_tool_name(local: str) -> tuple[str, str] | None:
    """本地工具名 → ``(server, 远端工具名)``；不是本命名空间的名字则返回 ``None``。"""
    if not isinstance(local, str) or not local.startswith(LOCAL_PREFIX):
        return None
    body = local[len(LOCAL_PREFIX):]
    if SEPARATOR not in body:
        return None
    server, _, tool = body.partition(SEPARATOR)
    if not server or not tool:
        return None
    return server, tool


def is_local_tool_name(local: object) -> bool:
    """该名字是否属于 MCP 命名空间（**只认前缀与结构，不查登记表**）。"""
    return parse_local_tool_name(local) is not None  # type: ignore[arg-type]
