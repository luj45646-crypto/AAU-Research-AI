"""把「库」接成 Manager 的**权威配置源**（阶段 3D 的读穿透层）。

为什么需要这一层（而不是让 Manager 直接 import server_store）
------------------------------------------------------------
``app/mcp/manager.py`` 是**纯连接池**：它的构造参数是"一组配置"，
不认数据库。这条边界要保住，否则测试里造一个 Manager 就得先起一个库。
所以这里做适配：把 :mod:`app.mcp.server_store` 的库行**每次都重新读一遍**，
喂给 Manager 的 ``config_provider`` 钩子。

"撤销即时生效"就是靠这里成立的
------------------------------
``call.py`` 的授权判定写的是 ``manager.config(server)``（**执行时现取**，
不是登记时快照）。Manager 装上本模块提供的 provider 后，每次取配置都会
走到这里读一次库 —— 于是：

  · 撤销工具授权 ⇒ ``allow_tools`` 里没了 ⇒ ``check_authorization`` 当场拒绝；
  · 停用 Server   ⇒ ``enabled=False``      ⇒ 当场 ``E_SERVER_DISABLED``；
  · 删除 Server   ⇒ 配置里没有这台        ⇒ 当场当作未登记。

**不需要重启、不需要重新登录、也不依赖界面把内存里的东西改掉** ——
界面改完库，执行侧下一次调用自己就会看到。

坏行与读失败
------------
· **坏行**（列内容不合法、外部被人改过）：跳过，记进 :attr:`invalid`，
  由界面如实列出 —— 它不参与连接，但用户必须能看见"有这么一行，坏在哪"。
· **读失败**（库被锁、磁盘抖动）：向上抛，由 Manager 的 ``_refresh`` 兜底
  （保持现状、不清空），避免一次 IO 抖动被放大成"工具全部消失"。
"""

from __future__ import annotations

from typing import Any

from app.mcp.servers import McpServerConfig

#: 进程内的当前配置源（Streamlit 是单进程多会话，故用模块级单例；
#: 测试用 :func:`reset_source` 清掉）。
_SOURCE: "PersistentConfigSource | None" = None


class PersistentConfigSource:
    """从 ``mcp_servers`` 表读配置（**每个请求都重新读**，不做内存缓存）。

    刻意**不缓存**：缓存的失效时机就是"撤销授权的那一刻"，
    而那正是最不能出错的地方 —— 省下的那次 sqlite 本地读（微秒级）
    换不来"撤销一定要生效"这个保证。
    """

    def __init__(self) -> None:
        #: 跳过的不合法行：``[{"server_id":…, "name":…, "reason":…}]``
        self.invalid: list[dict[str, str]] = []
        #: 最近一次读库失败的原因（``""`` = 没失败过）
        self.last_error = ""

    def load(self) -> list[McpServerConfig]:
        """Manager 的 ``config_provider`` 要的就是这个签名（零参数）。"""
        from app.mcp import server_store         # 延迟 import：避免模块级环
        records, broken = server_store.scan_servers()
        self.invalid = list(broken)
        self.last_error = ""
        return [rec.config for rec in records]

    def describe(self) -> dict[str, Any]:
        """供界面显示的如实状态（坏行不能只躺在日志里）。"""
        return {"invalid_rows": list(self.invalid), "last_error": self.last_error}


def install_source(source: "PersistentConfigSource | None" = None) -> PersistentConfigSource:
    """装配（或重置）进程内的配置源，并返回它。"""
    global _SOURCE
    _SOURCE = source or PersistentConfigSource()
    return _SOURCE


def get_source() -> PersistentConfigSource:
    """取当前配置源（没有就先装一个）。"""
    if _SOURCE is None:
        return install_source()
    return _SOURCE


def reset_source() -> None:
    """清掉单例（测试用；生产代码不该调）。"""
    global _SOURCE
    _SOURCE = None
