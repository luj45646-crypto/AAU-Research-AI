"""MCP 客户端的错误分类（稳定、可识别）。

为什么要分类而不是一律 ``RuntimeError``
--------------------------------------
上层（Agent 循环 / 管理界面）要据**错误种类**做不同的事：

  · :class:`McpConfigError`    —— 配置本身不合法：改配置，重试无用；
  · :class:`McpConnectError`   —— 连不上 / 握手被拒：可重连；
  · :class:`McpTimeoutError`   —— 超时：可重试，且要能区分于"服务器说不行"；
  · :class:`McpProtocolError`  —— 协议层不合法（JSON-RPC error / id 不匹配 /
    版本不支持）：**重试无用**，重连也救不了，必须如实暴露；
  · :class:`McpToolError`      —— 工具**执行**失败（3C）：是业务结果，不是传输故障；
  · :class:`McpUnsupportedTransport` —— 配置里的传输方式本端不认识
    （``http`` / ``stdio`` 均已实现；此异常只给**未知/未实现**的第三种留位）。

⚠️ 这些异常都继承 ``RuntimeError``（而非 ``Exception`` 的旁支），
以保证既有 "except Exception" 兜底仍能捕获——不改变现有调用方的容错语义。
"""

from __future__ import annotations


class McpError(RuntimeError):
    """MCP 相关错误基类。

    ``remote_message``（阶段 3C 收尾 P1-1）：异常里**来自远端**的原文片段。
    它与异常消息（``str(exc)``，只放本端可判读的成因）刻意分开存放——
    远端文本属**不可信内容**，渲染进 Agent 上下文前必须单独标记；
    一旦混进消息文本里就再也分不出来了。本端自行构造的异常保持空串。
    """

    #: 来自远端 MCP Server 的原文片段（**不可信**）；本端异常为空串。
    remote_message: str = ""


class McpConfigError(McpError):
    """配置不合法（缺字段 / 协议不允许 / 超时非正数 …）。"""


class McpConnectError(McpError):
    """无法建立连接，或连接被对端拒绝。"""

    def __init__(self, message: str, *, status: int | None = None,
                 remote_message: str = "") -> None:
        super().__init__(message)
        #: HTTP 状态码（若因 HTTP 层失败）；供上层如实上报。
        self.status = status
        self.remote_message = remote_message


class McpTimeoutError(McpError):
    """请求超时。

    ⚠️ 为什么超时错误也要能带 ``remote_message``（阶段 3E 补 stdio 时暴露）：
    超时最需要现场证据，而 stdio 的现场证据在**子进程的 stderr** 里
    （"它到底在干什么/卡在哪"）。若此处不接 ``remote_message``，
    ``StdioTransport`` 抛超时就得丢掉 stderr 尾巴——或者更糟，
    调用点为了带上尾巴而写成 ``McpTimeoutError(msg, remote_message=...)``，
    在**运行时**才炸出 ``TypeError``：一个本该如实上报的"超时"，
    被降级成"参数写错的崩溃"，是最坏的一种故障（错误类型本身就是假的）。
    """

    def __init__(self, message: str, *, remote_message: str = "") -> None:
        super().__init__(message)
        self.remote_message = remote_message


class McpProtocolError(McpError):
    """协议层不合法（JSON-RPC error、响应 id 不匹配、版本不支持 …）。"""

    def __init__(self, message: str, *, code: int | None = None,
                 remote_message: str = "") -> None:
        super().__init__(message)
        #: JSON-RPC error.code（若来自对端错误对象）。
        self.code = code
        self.remote_message = remote_message


class McpToolError(McpError):
    """工具执行失败（``isError=true`` 或传输中断导致的调用失败）。"""


class McpUnsupportedTransport(McpError):
    """配置里的传输方式本端不认识（``http`` / ``stdio`` 都已实现，见 transport.py）。"""


class McpServerDisabled(McpError):
    """Server 未启用（**默认拒绝**）—— 用户显式启用前不得连接、不得调用。"""


def error_text(exc: BaseException) -> str:
    """把异常整理成**原因可见**的一句话（错误码 + 远端原文）。

    为什么非要把属性塞进文本：``code`` 与 ``remote_message`` 都是**属性**，而属性在
    跨层传递（发现 → 同步 → 界面/日志）时极易丢掉，最后只剩一句"调用失败"。
    错误码是唯一可操作的信息（``-32601`` = 对端不支持，``-32603`` = 对端内部错）；
    远端原文则是排查时唯一的现场证据。

    **警示**：``remote_message`` 属**不可信内容**（远端自己写的）。本函数只负责
    "别丢诊断信息"，凡是要展示给用户或送进 Agent 上下文的地方，必须另行按
    "外部返回的数据"标注（阶段 3C 收尾 P1-1 见 ``call.render_step``）。
    """
    text = f"{type(exc).__name__}: {exc}"
    code = getattr(exc, "code", None)
    if code is not None and str(code) not in text:
        text += f"（JSON-RPC 错误码 {code}）"
    remote = str(getattr(exc, "remote_message", "") or "")
    if remote:
        text += f"｜远端原文：{remote}"
    return _redacted(text)


def _redacted(text: str) -> str:
    """最后一道脱敏（阶段 5 · 5-5）：凭据值不得出现在任何错误文本里。

    为什么挂在**这一个**函数上：``error_text`` 是全部上报路径的唯一漏斗
    （连接池的 ``last_error``、登记表的同步错误、``call.py`` 的失败文案、
    界面与日志都从这里出）。远端完全可能把收到的 ``Authorization`` 回显进
    错误响应里，而在这一层做替换，比在每个调用点各记一次"要脱敏"可靠得多。

    ⚠️ 延迟导入是**刻意的**：``secrets`` 模块反向依赖本模块（要抛
    ``McpConfigError``），模块级导入会成环。这里只在真正整理错误文本时
    才去问它一次（不热：错误路径本就低频）。
    """
    try:
        from app.mcp import secrets as mcp_secrets
        return mcp_secrets.redact_any(text)
    except Exception:                                          # noqa: BLE001
        return text
