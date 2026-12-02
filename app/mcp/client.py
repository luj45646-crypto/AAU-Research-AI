"""一条 MCP 会话：握手 / 能力协商 / 保活 / 调用（阶段 3A）。

会话负责的是 **JSON-RPC 语义**，传输细节交给 :mod:`app.mcp.transport`。

握手顺序（规格）
----------------
1. 客户端发 ``initialize``（带 ``protocolVersion`` / ``capabilities`` / ``clientInfo``）；
2. 服务端回它支持的版本与能力；**版本不一致且不在支持列表 ⇒ 拒绝**（不猜测）；
3. 客户端发 ``notifications/initialized``（通知，无 id）；
4. 之后才能 ``ping`` / ``tools/list`` / ``tools/call``。

错误语义（供上层决策）
----------------------
  · 连不上 → :class:`McpConnectError`（可重连）；
  · 超时   → :class:`McpTimeoutError`（可重试）；
  · 对端 JSON-RPC 报错 / id 不匹配 / 版本不支持 → :class:`McpProtocolError`
    （**重试与重连都无用**，必须如实上报）。
"""

from __future__ import annotations

import time
from typing import Any, Callable

from app.mcp.errors import (
    McpConnectError, McpProtocolError, McpTimeoutError, error_text,
)
from app.mcp.servers import McpServerConfig
from app.mcp.transport import Transport, make_transport

#: 本客户端优先声明的协议版本（实现依据该版规格）。
PROTOCOL_VERSION = "2025-06-18"

#: 同时接受的旧版本（版本协商时用）。
SUPPORTED_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")

#: 客户端身份（服务端可见；不含任何敏感信息）。
CLIENT_INFO = {"name": "ahau-research-ai", "version": "1.0"}


class McpSession:
    """与一台 MCP Server 的一条会话（**不负责缓存**，缓存见 manager）。"""

    def __init__(self, config: McpServerConfig, *,
                 transport: Transport | None = None,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.config = config
        self.transport = transport if transport is not None else make_transport(config)
        self._clock = clock
        self._next_id = 0
        self._initialized = False
        self.server_info: dict[str, Any] = {}
        self.capabilities: dict[str, Any] = {}
        self.negotiated_version = ""
        self.last_error = ""
        #: 最近一次成功的往返时间（用于健康上报，便于排查"卡"还是"死"）。
        self.last_latency_ms = 0

    # ------------------------------------------------------------------ 元信息
    @property
    def name(self) -> str:
        return self.config.name

    @property
    def is_initialized(self) -> bool:
        return self._initialized

    def _new_id(self) -> int:
        self._next_id += 1
        return self._next_id

    # ------------------------------------------------------------------ 发送
    def _send(self, method: str, params: dict | None, *,
              timeout: float, expect_response: bool) -> dict | None:
        message: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        request_id: int | None = None
        if expect_response:
            request_id = self._new_id()
            message["id"] = request_id
        if params is not None:
            message["params"] = params
        started = self._clock()
        try:
            payload = self.transport.post(message, timeout=timeout,
                                          expect_response=expect_response)
        except (McpConnectError, McpTimeoutError, McpProtocolError) as exc:
            self.last_error = str(exc)
            # 传输层故障 ⇒ 会话不再可用，必须让上层重连而不是继续用。
            if isinstance(exc, (McpConnectError, McpTimeoutError)):
                self._initialized = False
            raise
        self.last_latency_ms = int((self._clock() - started) * 1000)
        if not expect_response:
            self.last_error = ""
            return None
        if payload is None:
            raise McpProtocolError(f"{method}：对端未返回任何响应")
        if payload.get("jsonrpc") not in (None, "2.0"):
            raise McpProtocolError(f"{method}：响应 jsonrpc 字段非法：{payload.get('jsonrpc')!r}")
        got_id = payload.get("id")
        if got_id != request_id:
            raise McpProtocolError(
                f"{method}：响应 id 不匹配（期望 {request_id}，收到 {got_id!r}）")
        if "error" in payload and payload["error"] is not None:
            err = payload["error"] or {}
            code = err.get("code") if isinstance(err, dict) else None
            msg = err.get("message") if isinstance(err, dict) else str(err)
            # ``msg`` 是**远端原文**（不可信）⇒ 移出异常消息，只放进
            # ``remote_message``：它必须经"不可信"标记后才允许进入 Agent
            # 上下文或用户可见的失败结果（阶段 3C 收尾 P1-1）。
            raise McpProtocolError(
                f"{method} 被对端拒绝（JSON-RPC 错误码 {code}）",
                code=code, remote_message=str(msg))
        result = payload.get("result")
        self.last_error = ""
        if result is None:
            return {}
        if not isinstance(result, dict):
            raise McpProtocolError(f"{method}：result 必须是对象，收到 {type(result).__name__}")
        return result

    def call(self, method: str, params: dict | None = None, *,
             timeout: float | None = None) -> dict:
        """发一条**请求**并返回 ``result``（协议层错误在此抛出）。"""
        return self._send(method, params, timeout=timeout or self.config.read_timeout,
                          expect_response=True) or {}

    def notify(self, method: str, params: dict | None = None, *,
               timeout: float | None = None) -> None:
        """发一条**通知**（无 id、无响应）。"""
        self._send(method, params, timeout=timeout or self.config.connect_timeout,
                   expect_response=False)

    # ------------------------------------------------------------------ 生命周期
    def connect(self, *, timeout: float | None = None) -> dict:
        """握手 + 能力协商；成功返回服务端 ``serverInfo``，失败抛分类异常。

        幂等：已握手成功则**直接返回**缓存的 ``serverInfo``（这就是"连接复用"的
        一半——另一半在 manager 的缓存里）。
        """
        if self._initialized:
            return self.server_info
        result = self.call("initialize", {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {"roots": {"listChanged": False}},
            "clientInfo": dict(CLIENT_INFO),
        }, timeout=timeout or self.config.connect_timeout)

        version = str(result.get("protocolVersion") or "")
        if version not in SUPPORTED_VERSIONS:
            raise McpProtocolError(
                f"服务端协议版本不受支持：{version!r}（本端支持 {SUPPORTED_VERSIONS}）")
        caps = result.get("capabilities")
        if caps is not None and not isinstance(caps, dict):
            raise McpProtocolError("initialize 响应 capabilities 必须是对象")
        info = result.get("serverInfo")
        if info is not None and not isinstance(info, dict):
            raise McpProtocolError("initialize 响应 serverInfo 必须是对象")

        self.negotiated_version = version
        self.capabilities = dict(caps or {})
        self.server_info = dict(info or {})
        # 协商出的版本要发给后续请求（``MCP-Protocol-Version`` 头）。
        self.transport.protocol_version = version
        # 规格：握手后必须发 initialized 通知，服务端才认为会话就绪。
        self.notify("notifications/initialized", timeout=timeout or self.config.connect_timeout)
        self._initialized = True
        return self.server_info

    def ping(self, *, timeout: float | None = None) -> bool:
        """保活探测：成功返回 True；任何失败返回 False 并把原因写进 ``last_error``。"""
        if not self._initialized:
            return False
        try:
            self.call("ping", {}, timeout=timeout or self.config.connect_timeout)
        except Exception as exc:                                  # noqa: BLE001
            # 用 error_text 而非 str(exc)：远端原文现在存在 remote_message 属性里
            # （P1-1），只拼 str(exc) 会把对端到底说了什么丢掉。
            self.last_error = error_text(exc)
            self._initialized = False
            return False
        return True

    def close(self) -> None:
        """关闭会话（幂等）。"""
        try:
            self.transport.close()
        finally:
            self._initialized = False
