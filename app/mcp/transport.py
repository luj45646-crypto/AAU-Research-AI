"""传输适配层（阶段 3A：Streamable HTTP；阶段 3E：stdio 子进程管道）。

为什么要有这一层，而不是把 ``urlopen`` 写进 :mod:`app.mcp.client`
------------------------------------------------------------------
MCP 有两种传输：**Streamable HTTP**（远程端点）与 **stdio**（本地子进程管道）。
若把细节写进会话逻辑，"再加一种传输"就会变成"把会话逻辑改写成两个分支" ——
那是重构，不是扩展。故此处钉住**极薄的传输契约**：会话只管 JSON-RPC 语义，
传输只管"把一条消息送出去、把响应拿回来"。

层次划分（阶段 3E 补 stdio 时验证过这个划分是对的）
----------------------------------------------------
本模块**只做传输**：怎么把一行 JSON 送出去、怎么把属于本请求的那一条拿回来。
"什么时候启动子进程、什么时候杀掉它"属于**连接生命周期**，那在 :mod:`app.mcp.manager`
（缓存/作废/重连）与 :mod:`app.mcp.client`（握手/保活）里；stdio 只是把这些
动作落到"一个真实进程"上，**没有**把生命周期语义搬进传输层。

零新依赖（D3 裁决）
------------------
全仓 HTTP 一律用标准库 ``urllib.request``（``app/seed.py`` / ``share.py`` /
``app/webcollect/fetch.py`` 均是），``requirements.txt`` 也明示"仅列所需"
且**不含** ``mcp`` SDK。因此本模块**不 import** 任何第三方 HTTP 客户端。

关于 SSE（``text/event-stream``）
--------------------------------
Streamable HTTP 允许服务端对一条 POST **要么**回 ``application/json``（单个
JSON-RPC 响应），**要么**回 ``text/event-stream``（若干事件，其中一条是本请求
的响应）。本实现按规格同时接受两者：POST 后读完整响应，若是 SSE 就逐事件解析、
取 ``id`` 匹配的那一条。**不**建立长连接 GET 流——最小实现不需要服务端推送。
"""

from __future__ import annotations

import json
import os
import queue
import shutil
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Protocol, runtime_checkable

from app.mcp.errors import (
    McpConnectError, McpProtocolError, McpTimeoutError, McpUnsupportedTransport,
)
from app.mcp.servers import McpServerConfig

#: 客户端声明的可接受响应类型（规格要求两者都声明）。
ACCEPT = "application/json, text/event-stream"

#: 每次 ``recv`` 读多少字节（分块读是为了**能在块与块之间检查总时限**）。
HTTP_READ_CHUNK_BYTES = 64 * 1024

#: **总时限**相对单次读取超时的倍数（阶段 5 · 5-4）。
#:
#: 为什么不是另开一个配置项：云端只暴露"一个超时"给用户调（``timeout``），
#: 而 socket 超时管的是"每一次读取"。总时限取它的倍数，语义是
#: "一次调用允许多轮往返，但不许无限轮" —— 既不会把正常的流式 SSE 掐断，
#: 也不会让"每半秒吐一字节"的对端把工作线程永远吊住。
HTTP_TOTAL_TIMEOUT_MULTIPLIER = 4.0

#: 总时限的下限（秒）：避免把 ``timeout`` 设得很小的部署压成亚秒级总界。
HTTP_TOTAL_TIMEOUT_FLOOR_SECONDS = 5.0


def _total_timeout(timeout: float) -> float:
    """单次读取超时 ⇒ 一次调用的总时限（秒）。"""
    return max(float(timeout) * HTTP_TOTAL_TIMEOUT_MULTIPLIER,
               HTTP_TOTAL_TIMEOUT_FLOOR_SECONDS)


@runtime_checkable
class Transport(Protocol):
    """传输契约：送一条 JSON-RPC 消息，必要时取回一条响应。"""

    #: 服务端在 initialize 响应里下发的会话号（无则空串）。
    session_id: str
    #: 已协商的协议版本（initialize 之后非空；用于 ``MCP-Protocol-Version`` 头）。
    protocol_version: str

    def post(self, message: dict, *, timeout: float,
             expect_response: bool) -> dict | None:
        """送出 ``message``；``expect_response`` 为假时忽略响应体（通知）。"""
        ...

    def close(self) -> None:
        """释放资源（HTTP 无状态，此处为**幂等空操作**）。"""
        ...


def _parse_sse(body: str) -> list[dict]:
    """从 ``text/event-stream`` 文本里取出所有 ``data:`` 载荷（JSON）。

    规格：事件之间以**空行**分隔；``data:`` 可多行、拼接时用 ``\\n``。
    非 JSON 的载荷（如注释/心跳）**忽略**，不抛错——服务端有权发心跳。
    """
    events: list[dict] = []
    data_lines: list[str] = []

    def flush() -> None:
        if not data_lines:
            return
        raw = "\n".join(data_lines)
        data_lines.clear()
        try:
            obj = json.loads(raw)
        except (ValueError, TypeError):
            return                      # 心跳 / 注释 / 非 JSON：按规格忽略
        if isinstance(obj, dict):
            events.append(obj)

    for line in body.splitlines():
        if line == "":
            flush()
            continue
        if line.startswith("data:"):
            data_lines.append(line[5:].lstrip(" "))
        # 其它字段（event:/id:/retry:/注释）本最小实现不需要
    flush()
    return events


class HttpTransport:
    """Streamable HTTP 传输（标准库实现，零新依赖）。"""

    def __init__(self, url: str, *, headers: dict[str, str] | None = None,
                 session_id: str = "", protocol_version: str = "",
                 opener=None) -> None:
        self.url = url
        self._headers = dict(headers or {})
        self.session_id = session_id
        self.protocol_version = protocol_version
        #: 允许注入 opener（测试用；生产走默认 opener）。
        self._opener = opener

    # ------------------------------------------------------------------ 内部
    def _request_headers(self) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": ACCEPT,
            # 可识别 UA —— 让服务端管理员知道谁在连（与 webcollect 同一口径）。
            "User-Agent": "AHAU-ResearchAI-MCPClient/1.0 (+academic use)",
        }
        headers.update(self._headers)
        if self.protocol_version:
            headers["MCP-Protocol-Version"] = self.protocol_version
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        return headers

    def _open(self, request: urllib.request.Request, timeout: float):
        if self._opener is not None:                     # 测试可注入
            return self._opener.open(request, timeout=timeout)
        return urllib.request.urlopen(request, timeout=timeout)   # noqa: S310

    def _read_bounded(self, resp, *, deadline: float, timeout: float) -> bytes:
        """分块读响应体，**逐块检查总时限**。

        为什么要自己数总时长（阶段 5 · 5-4）：``urlopen(timeout=)`` 的超时是
        **每一次 socket 操作**的上界。遇到一个"每半秒吐一个字节"的对端，每次
        recv 都在超时前返回，于是整个调用可以无限期挂着 —— 云端容器里这就是
        一个卡死的工作线程（既不报错也不放资源）。stdio 传输一直有总时限
        （``_await`` 的 deadline），HTTP 侧此前**没有**，这里补齐。

        连接/单次读取由 socket 超时（``timeout``）界定；**总时长**由其倍数
        （:data:`HTTP_TOTAL_TIMEOUT_MULTIPLIER`）界定 —— 两个界各有各的用：
        前者拦"连不上/对端不动"，后者拦"对端一直动个不停"。

        ⚠️ 如实说明这个界的**实际强度**：deadline 只在**两次 read 之间**检查，
        而单次 ``read`` 自身最长会等 ``timeout``。所以一次调用真正的最坏耗时是
        ``总时限 + timeout``（不是硬实时中断）。要做到硬中断必须"另起线程 +
        超时后丢弃它"，那会带来线程泄漏 —— 这里选择**可预测的上界**而不是
        更强但会漏线程的中断。
        """
        total = _total_timeout(timeout)
        chunks: list[bytes] = []
        while True:
            if time.monotonic() > deadline:
                raise McpTimeoutError(
                    f"MCP 请求总时长超时（已超过 {total:g}s；"
                    f"单次读取超时 {timeout:g}s，实际耗时上界为两者之和）")
            try:
                chunk = resp.read(HTTP_READ_CHUNK_BYTES)
            except (socket.timeout, TimeoutError) as exc:
                raise McpTimeoutError(f"MCP 读取超时（{timeout:g}s）") from exc
            if not chunk:
                return b"".join(chunks)
            chunks.append(chunk)

    # ------------------------------------------------------------------ 发送
    def post(self, message: dict, *, timeout: float,
             expect_response: bool) -> dict | None:
        body = json.dumps(message, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            self.url, data=body, headers=self._request_headers(), method="POST")
        deadline = time.monotonic() + _total_timeout(timeout)
        try:
            with self._open(request, timeout) as resp:
                status = getattr(resp, "status", 200) or 200
                # 会话号在 initialize 的响应头里下发（后续请求要带上）。
                sid = resp.headers.get("Mcp-Session-Id") if resp.headers else None
                if sid:
                    self.session_id = sid
                if not expect_response or status == 202:
                    self._read_bounded(resp, deadline=deadline, timeout=timeout)   # 排空
                    return None
                ctype = (resp.headers.get("Content-Type") or "") if resp.headers else ""
                raw = self._read_bounded(resp, deadline=deadline, timeout=timeout)
        except urllib.error.HTTPError as exc:                     # 对端有响应但是错
            raise McpConnectError(
                f"MCP 端点返回 HTTP {exc.code}", status=int(exc.code)) from exc
        except (McpConnectError, McpProtocolError, McpTimeoutError):
            raise
        except (socket.timeout, TimeoutError) as exc:
            raise McpTimeoutError(f"MCP 请求超时（{timeout}s）") from exc
        except urllib.error.URLError as exc:                       # 连不上
            reason = getattr(exc, "reason", exc)
            if isinstance(reason, (socket.timeout, TimeoutError)):
                raise McpTimeoutError(f"MCP 请求超时（{timeout}s）") from exc
            raise McpConnectError(f"无法连接 MCP 端点：{reason}") from exc
        except OSError as exc:
            raise McpConnectError(f"无法连接 MCP 端点：{exc}") from exc

        text = raw.decode("utf-8", errors="replace")
        if not text.strip():
            return None
        if "text/event-stream" in ctype.lower():
            events = _parse_sse(text)
            if not events:
                raise McpProtocolError("SSE 响应中没有任何 JSON-RPC 消息")
            # 流里可能混有服务端**通知**（无 id）；本请求的响应带 id ⇒ 取最后一条带 id 的。
            responses = [e for e in events if "id" in e]
            return responses[-1] if responses else events[-1]
        try:
            obj = json.loads(text)
        except ValueError as exc:
            # 响应体是**远端原文**（不可信）⇒ 只放进 ``remote_message``，
            # 不混进异常消息（阶段 3C 收尾 P1-1）。
            raise McpProtocolError("响应不是合法 JSON",
                                   remote_message=text[:200]) from exc
        if not isinstance(obj, dict):
            raise McpProtocolError("响应不是 JSON-RPC 对象",
                                   remote_message=text[:200])
        return obj

    def close(self) -> None:
        """HTTP 无状态：无连接可关（幂等空操作）。"""
        return None


#: 子进程 stderr 只保留末尾这么多字节（诊断用；它不是数据通道）。
STDIO_STDERR_TAIL_BYTES = 4_096

#: ``close()`` 先 terminate 再等这么久，仍不退就 kill。
STDIO_KILL_GRACE_SECONDS = 5.0

#: ``close()`` 关管道前，给读取线程排空"最后几行日志"的时间窗口。
#: 进程已死、数据就在管道缓冲里 ⇒ 正常情况是**立刻**读完，这个上限只是兜底。
STDIO_DRAIN_SECONDS = 0.5

#: Windows 上 ``npx`` / ``uvx`` 之类是**批处理包装器**，必须交给命令解释器加载。
#: 只对这两种后缀做桥接（POSIX 上 ``npx`` 本身就是可执行脚本，不需要）。
_SHELL_LOADER_SUFFIXES = (".cmd", ".bat")

#: JSON-RPC 标准错误码：方法未实现。用于回绝服务端→客户端的反向请求。
JSONRPC_METHOD_NOT_FOUND = -32601

#: 传给 :meth:`StdioTransport.post` 的内部哨兵：读取线程遇到了坏行。
_BAD_LINE = object()


class StdioTransport:
    """stdio 传输：把 MCP Server 作为**本地子进程**跑，走 stdin/stdout 的换行分隔 JSON。

    规格要点（MCP stdio）
    ---------------------
    · 一条消息 = 一行 JSON（``\\n`` 结尾，UTF-8），不带 Content-Length 之类的头；
    · 子进程的 **stdout 是数据通道**，**stderr 是日志通道**（只能诊断，不能当数据）；
    · 客户端发 ``initialize`` → 子进程里的 Server 回响应 → 之后才 ``ping``/``tools/*``。

    安全姿态（本仓"默认拒绝"的延伸）
    ---------------------------------
    1. **不起 shell**：``shell=False``，命令与参数以**列表**形式交给内核；
       配置里的字符串**不会**被解释成命令语法（没有 ``|`` / ``;`` / 通配符展开）。
    2. 唯一例外是 Windows 的 ``.cmd`` / ``.bat`` 包装器（``npx`` / ``uvx`` 就是这种）：
       它们**无法**被直接 exec，只能经 ``cmd.exe /c`` 加载。这是"要能跑 npm 生态"
       与"不起 shell"之间不得不做的取舍，故**限定后缀**并在文档中显式承认。
    3. 子进程 stderr 是**对端原文**（不可信）⇒ 只放进异常的 ``remote_message``，
       绝不拼进异常消息（与阶段 3C 收尾 P1-1 同一口径）。
    4. 子进程默认**继承**父进程环境（``PATH`` / ``PATHEXT`` / ``SYSTEMROOT``
       不可见就根本起不来），而 MCP 凭据**从不进** ``os.environ``
       —— :func:`app.mcp.secrets.save` 刻意用 ``env=False`` 落盘，正是为了
       不让凭据被子进程（以及本项目 PDF/OCR 派生的子进程）继承。
       需要更严的隔离时，调用方可显式传 ``env=`` 只给最小环境。

    超时语义（M-6：不产生重复副作用）
    ---------------------------------
    超时**不等于**没执行：请求可能已经送到、副作用可能已经发生。故超时后本实现
    **绝不自动重发**，而是把子进程**杀掉**（避免它的迟到响应被下一条请求误配），
    并抛 :class:`McpTimeoutError` 让上层如实上报。要重试只能由**人**决定。

    并发语义（本实现**串行化**一条传输上的请求，如实标注）
    -----------------------------------------------------
    同一条 stdio 传输上**一次只允许一个请求在途**（:attr:`_io_lock`）。两个线程
    同时调用 :meth:`post` 时，后到的会**排队**而不是并发下发。理由是一个真缺陷：
    若允许并发，B 的响应可能先到而被 A 的 ``_await`` 读走并**留档**到 ``_extra``，
    而 B 的 ``_await`` 只认 inbox —— B 就会一路等到**超时**（而超时还要杀进程，
    于是一个只需排队的调用被放大成"整条会话报废"）。串行化让"请求 ↔ 响应"
    的配对在结构上不可能错位：留档里的响应一定是**已废弃**的请求留下的。
    ⚠️ 代价是慢调用会挡住同一 Server 的健康探测（``ping``）。这在阶段 3 是
    可接受的最小实现；真要并发需按请求各建一个等待队列（本阶段不做）。

    子进程死亡语义（**不自动重启**，而是判废）
    -----------------------------------------
    子进程死了（崩溃 / 被杀 / 自己退出）不代表"再起一个就完事"：新进程**没有收到
    过** ``initialize``，会话却还记着旧进程的 ``serverInfo``。悄悄重启 = 对一个
    未握手的 Server 发请求。故这里一律判废（``McpConnectError``），由上层把会话
    标记为不可用并**重建**（重建会重新握手）。
    """

    def __init__(self, command: str, args: list[str] | None = None, *,
                 cwd: str | None = None,
                 env: dict[str, str] | None = None) -> None:
        self.command = command
        self.args = list(args or [])
        self.cwd = cwd
        self.env = env
        self.session_id = ""
        self.protocol_version = ""
        #: 子进程 stderr 的**末尾**若干字节（诊断用，供 ``health``/错误详情展示）。
        self.stderr_tail_text = ""
        #: 收到过多少条服务端**通知**（无 id）。
        self.notifications_seen = 0
        #: 收到过多少条服务端→客户端**反向请求**（本阶段一律回 -32601）。
        self.reverse_requests_seen = 0

        self._proc: subprocess.Popen | None = None
        self._readers: list[threading.Thread] = []   # 读线程（close 时等它们排空）
        self._inbox: queue.Queue = queue.Queue()
        self._extra: dict[Any, dict] = {}   # 乱序到达的响应，等它的请求来取
        self._stderr_buf = bytearray()
        self._broken = ""                   # 非空 ⇒ 传输已不可用
        self._closed = False
        self._lock = threading.RLock()      # 可重入：_fail() 会回调 close()
        self._write_lock = threading.Lock()  # 保证"一次写 = 一整行"，不交错
        #: 一条传输上**只有一个请求在途**（见类文档"并发语义"）：写 + 等配成一原子。
        self._io_lock = threading.Lock()

    # ------------------------------------------------------------------ 诊断
    @property
    def proc(self) -> subprocess.Popen | None:
        """当前（或**最近一个**）子进程句柄，供诊断与测试使用。

        为什么 ``close()`` 之后**保留**这个引用：关掉子进程后最该被检查的一件事
        就是"它真的死了吗"（无僵尸）。把句柄抹成 ``None`` 等于把唯一的证据扔掉，
        调用方就只能"相信"我们回收了 —— 而 "相信" 不是验证。
        """
        return self._proc

    # ------------------------------------------------------------------ 启动
    @staticmethod
    def resolve_argv(command: str, args: list[str]) -> list[str]:
        """把配置里的命令解析成**可直接 exec 的 argv**（不做字符串拼接）。

        返回的列表已经过三道处理：找到真实可执行文件 → 批处理包装器桥接 →
        原样带上用户参数。找不到可执行文件时抛 :class:`McpConnectError` 并把
        原因说清楚（"命令不存在"和"命令存在但起不来"是两种完全不同的故障）。
        """
        resolved = command if os.path.isabs(command) else shutil.which(command)
        if not resolved:
            raise McpConnectError(
                f"找不到 stdio 可执行文件：{command!r}（请填绝对路径或确认它在 PATH 里）")
        if os.path.splitext(resolved)[1].lower() in _SHELL_LOADER_SUFFIXES:
            comspec = os.environ.get("COMSPEC") or "cmd.exe"
            return [comspec, "/c", resolved, *args]
        return [resolved, *args]

    def _ensure_started(self) -> None:
        """惰性启动子进程（幂等）。失败一律抛 :class:`McpConnectError`。

        判定顺序**不能**换：先看"这条传输还能不能用"（已判废 / 已关闭 ——
        两者都是**终态**，即便进程恰好还在世也不能接着跑），再看"进程还在不在"。
        反过来的话，一个 terminate 被忽略的子进程会让 ``_ensure_started``
        直接放行，随后写进**已关闭的 stdin**，故障以"管道已关闭"的面目出现，
        把真正的原因（传输已关闭）掩盖掉。
        """
        if self._broken:
            raise McpConnectError(self._broken)
        if self._closed:
            raise McpConnectError("stdio 传输已关闭")
        if self._proc is not None:
            if self._proc.poll() is None:
                return
            # 子进程已经死了 —— 这里**绝不能**悄悄换一个新的起来。
            # 原因不是"省一次启动"，而是**正确性**：新进程从没收到过 ``initialize``，
            # 而 ``McpSession`` 手上的 ``_initialized`` 还是 True、``serverInfo`` 还是
            # 旧进程的。换个进程继续用，等于对一个没握手的 Server 发 ``ping``/
            # ``tools/call`` —— 这在协议上是非法的，且故障会以"对端说未知方法"
            # 这种**指错方向**的面目出现。正确做法：判废 ⇒ 上层把会话标记为不可用
            # 并重建（重建会走完整握手，``serverInfo`` 也随之刷新）。
            self._fail("stdio 子进程已退出（崩溃或被杀）")
            raise McpConnectError(self._broken, remote_message=self.stderr_tail_text)
        argv = self.resolve_argv(self.command, self.args)
        creationflags = 0
        if os.name == "nt":                       # 别弹出黑窗（GUI 场景）
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            self._proc = subprocess.Popen(       # noqa: S603 —— argv 列表、shell=False
                argv, shell=False,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                cwd=self.cwd, env=self.env, creationflags=creationflags,
                close_fds=True)
        except OSError as exc:
            raise McpConnectError(f"无法启动 stdio 子进程 {argv[0]!r}：{exc}") from exc
        # 记住读取线程：``close()`` 要靠它们**排空**最后几行 stderr（"崩溃前说了
        # 什么"是诊断里最值钱的一句），排完再关管道。
        for target, name in ((self._read_stdout, "mcp-stdio-out"),
                             (self._read_stderr, "mcp-stdio-err")):
            thread = threading.Thread(target=target, daemon=True, name=name)
            self._readers.append(thread)
            thread.start()

    # ------------------------------------------------------------------ 读取线程
    def _read_stdout(self) -> None:
        """把 stdout 逐行解析后投进 ``_inbox``；EOF/IO 错误投哨兵 ``None``。"""
        proc = self._proc
        assert proc is not None and proc.stdout is not None
        try:
            for raw in iter(proc.stdout.readline, b""):
                line = raw.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    self._inbox.put((_BAD_LINE, line[:200]))
                    continue
                if not isinstance(obj, dict):
                    self._inbox.put((_BAD_LINE, line[:200]))
                    continue
                if "method" in obj:                       # 服务端发来的消息
                    if obj.get("id") is None:
                        self.notifications_seen += 1      # 通知：丢掉（本阶段不需要）
                    else:
                        self.reverse_requests_seen += 1
                        try:
                            self._reject_reverse_request(obj)
                        except McpConnectError:
                            # 回绝的回写失败 ⇒ 传输已判废（并发 close 时属正常收尾）。
                            # 这里**必须**吞掉：异常逃出读线程只会打印一段无人
                            # 处理的栈（线程死掉本身不影响结果，噪声却会污染回归日志）。
                            pass
                    continue
                if "id" in obj:
                    self._inbox.put((obj.get("id"), obj))
                    continue
                self._inbox.put((_BAD_LINE, line[:200]))
        except (OSError, ValueError):
            pass
        finally:
            self._inbox.put(None)                         # EOF 哨兵

    def _read_stderr(self) -> None:
        """持续排空 stderr（**必须排**：满了会卡死子进程），只留末尾若干字节。

        ⚠️ 必须用 ``read1`` 而不是 ``read(n)``：``BufferedReader.read(n)`` 的语义是
        "**凑满 n 字节**或到 EOF 才返回"，而 stderr 是管道、日志又是稀疏来的 ⇒
        日志会一直攒在管道里读不出来，只有子进程退出（EOF）才吐出来。那等于
        "崩溃的那一句遗言丢了、运行期的日志全丢"，而且是**静默**丢（进程没卡、
        没报错，只是诊断信息永远为空）。``read1`` 是"有多少读多少"。
        """
        proc = self._proc
        assert proc is not None and proc.stderr is not None
        try:
            while True:
                chunk = proc.stderr.read1(1024)
                if not chunk:
                    break
                self._stderr_buf.extend(chunk)
                if len(self._stderr_buf) > STDIO_STDERR_TAIL_BYTES:
                    del self._stderr_buf[:len(self._stderr_buf) - STDIO_STDERR_TAIL_BYTES]
                self.stderr_tail_text = self._stderr_buf.decode("utf-8", errors="replace")
        except (OSError, ValueError):
            pass

    def _reject_reverse_request(self, obj: dict) -> None:
        """回绝服务端→客户端的反向请求（本阶段不实现 sampling / roots）。

        为什么要回：JSON-RPC 里"请求"是要回应的；若不回，子进程可能一直等，
        表现为"整条会话卡住"。回一个标准错误码比沉默更诚实，也不会误报成超时。
        """
        reply = {"jsonrpc": "2.0", "id": obj.get("id"),
                 "error": {"code": JSONRPC_METHOD_NOT_FOUND,
                           "message": "本客户端不支持该方法"}}
        self._write_line(reply)

    # ------------------------------------------------------------------ 写
    def _write_line(self, message: dict) -> None:
        """把一条 JSON-RPC 消息写成一整行（不与其他写交错）。失败即判废。"""
        proc = self._proc
        if proc is None or proc.stdin is None:
            self._fail("stdio 子进程不可用")
            raise McpConnectError(self._broken)
        payload = (json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8")
        with self._write_lock:
            try:
                proc.stdin.write(payload)
                proc.stdin.flush()
            except (BrokenPipeError, OSError, ValueError) as exc:
                self._fail(f"stdio 子进程管道已关闭：{exc}")
                raise McpConnectError(self._broken,
                                      remote_message=self.stderr_tail_text) from exc

    def _fail(self, reason: str) -> None:
        """标记传输不可用并**立即回收子进程**（不留僵尸、不留半死会话）。"""
        if not self._broken:
            self._broken = reason
        self.close()

    # ------------------------------------------------------------------ 发送
    def post(self, message: dict, *, timeout: float,
             expect_response: bool) -> dict | None:
        request_id = message.get("id") if expect_response else None
        # 锁序：``_io_lock`` → ``_lock``（``_lock`` 永远最后拿、只翻标志；持有
        # ``_lock`` 的代码不回头等 ``_io_lock``，故不成环）。见类文档"并发语义"。
        with self._io_lock:
            if self._broken:
                raise McpConnectError(self._broken, remote_message=self.stderr_tail_text)
            if expect_response and request_id is not None:
                cached = self._extra.pop(request_id, None)
                if cached is not None:          # 极少数乱序场景：响应先到了
                    return cached
            with self._lock:
                self._ensure_started()
            self._write_line(message)
            if not expect_response:
                return None
            return self._await(request_id, timeout)

    def _await(self, request_id: Any, timeout: float) -> dict:
        """等到**属于本次请求**的那一条响应；超时即判废并抛错（M-6：不重发）。"""
        deadline = time.monotonic() + max(0.0, float(timeout))
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self._fail(f"stdio 请求超时（{timeout}s）：子进程未在期限内响应")
                raise McpTimeoutError(self._broken,
                                      remote_message=self.stderr_tail_text)
            try:
                item = self._inbox.get(timeout=remaining)
            except queue.Empty:
                continue
            if item is None:                    # EOF：子进程退出/崩溃
                self._fail("stdio 子进程已退出（stdout 已关闭）")
                raise McpConnectError(self._broken,
                                      remote_message=self.stderr_tail_text)
            got_id, obj = item
            if got_id is _BAD_LINE:
                raise McpProtocolError("stdio 子进程发出了非 JSON-RPC 的一行",
                                       remote_message=str(obj))
            if got_id == request_id:
                return obj
            # 别的 id = **已废弃**请求的迟到响应（超时前的一条、或报错后剩的一条）。
            # 留档是为了不静默丢证据（上限 64 条，防对端狂刷撑爆内存），
            # 但绝不拿它当本次结果 —— 用错结果比报错危险得多。
            if isinstance(got_id, (int, str)) and len(self._extra) < 64:
                self._extra[got_id] = obj

    # ------------------------------------------------------------------ 关闭
    def close(self) -> None:
        """回收子进程（**幂等**）：先关 stdin 让它自然退，再 terminate，最后 kill。

        为什么要三级：只 ``terminate`` 有可能被忽略（子进程自己装了信号处理），
        只 ``kill`` 会不给它清理临时文件的机会。中间留 ``STDIO_KILL_GRACE_SECONDS``。
        """
        with self._lock:
            if self._closed:
                return
            self._closed = True
            # 刻意**不**把 ``self._proc`` 置空：句柄是"是否留有僵尸"的唯一证据
            # （见 :attr:`proc`）。``_closed`` 已挡住后续复用，留着它没有副作用。
            proc = self._proc
        if proc is None:
            return
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except (OSError, ValueError):
            pass
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=STDIO_KILL_GRACE_SECONDS)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                    proc.wait(timeout=STDIO_KILL_GRACE_SECONDS)
                except (subprocess.TimeoutExpired, OSError):
                    pass
            except OSError:
                pass
        # 进程已经不会再说话了，但**最后几行 stderr 可能还没被读走**：
        # stderr 是另一条管道、另一个线程在读，读到的时机与"我们发现它死了"
        # 没有任何先后保证。给一个短窗口让它们排空，否则"子进程崩溃"的错误里
        # 就会缺少那句最该被看到的遗言（而这正是用户唯一能拿到线索的地方）。
        # ⚠️ 不能 join 自己：``_fail`` 可能正是在读线程里触发的。
        for thread in self._readers:
            if thread is not threading.current_thread():
                thread.join(timeout=STDIO_DRAIN_SECONDS)
        for stream in (proc.stdout, proc.stderr):
            try:
                if stream is not None:
                    stream.close()
            except (OSError, ValueError):
                pass


def make_transport(config: McpServerConfig, **kwargs: Any) -> Transport:
    """按配置造传输。http → :class:`HttpTransport`；stdio → :class:`StdioTransport`。"""
    if config.transport == "http":
        return HttpTransport(config.url, headers=config.headers, **kwargs)
    if config.transport == "stdio":
        return StdioTransport(config.command, config.args)
    raise McpUnsupportedTransport(f"未知传输方式：{config.transport!r}")
