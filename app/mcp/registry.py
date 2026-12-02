"""把 MCP 工具同步进**既有** Tool Registry 的唯一入口（阶段 3B）。

为什么要有这么一层，而不是让调用点各自 ``register_tool``
--------------------------------------------------------
登记表是**全局共享**的。若允许多处直接写，就必然出现：刷新时忘了撤旧的、
一台 Server 的失败把另一台的条目清掉、手工测试留下的条目再也下不来。
这些都属于"状态不一致"，而且在界面上完全看不出来（模型照样看得见工具）。
所以本模块是**唯一**会为非 native 条目调用 ``register_tool`` /
``unregister_tool`` 的地方，并且每次同步都做三件事：

1. **差分**：目标集合 vs 当前集合 → 只增删真正变了的（重复刷新 = 零操作）；
2. **事务**：一批要么全生效、要么全回滚，绝不留下半份状态；
3. **自检**：同步完立刻回头查一遍"授权过的工具是不是真的对模型可见"，
   不可见就当作失败回滚 —— "登记了却谁也看不见"是最典型的静默失效。

安全边界（三条硬规矩）
----------------------
  · 只增删 ``kind="mcp"`` **且** ``owner_id`` 等于本 Server 的条目
    ⇒ native 与其它 Server 的条目**不可能**被本 Server 的操作误伤；
  · 授权在**登记前**过滤（未授权 = 压根不进登记表，于是不可能进 schema）；
  · 连接不可用 / 发现失败 ⇒ **撤回该 Server 的全部工具**（不留"看起来还在"的
    幽灵工具：模型看得见却调不通，比看不见更坏）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

import identity
import parser
from app.mcp.call import contract_fingerprint, make_tool_handler
from app.mcp.client import McpSession
from app.mcp.discovery import DiscoveryResult, McpToolSpec, discover_tools
from app.mcp.errors import McpError
from app.mcp.manager import McpConnectionManager


@dataclass
class SyncResult:
    """一次同步的**如实**结果。"""

    server: str
    ok: bool
    added: tuple[str, ...] = ()
    removed: tuple[str, ...] = ()
    unchanged: int = 0
    skipped: tuple[dict[str, str], ...] = ()
    pages: int = 0
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "server": self.server, "ok": self.ok,
            "added": list(self.added), "removed": list(self.removed),
            "unchanged": self.unchanged,
            "skipped": [dict(s) for s in self.skipped],
            "pages": self.pages, "error": self.error,
        }


class McpToolRegistry:
    """一台会话管理器 + 一张"Server → 已登记工具"的映射。"""

    def __init__(self, manager: McpConnectionManager, *,
                 discover: Callable[..., DiscoveryResult] = discover_tools,
                 owner_source: Callable[[], str] = identity.require_owner) -> None:
        self._manager = manager
        self._discover = discover
        #: 归属只从可信来源取（阶段 2 的 `identity`）；测试可注入以构造跨归属场景。
        self._owner_source = owner_source
        #: server -> {local_name: McpToolSpec}（**我们登记的**那些，用于精确撤回）
        self._by_server: dict[str, dict[str, McpToolSpec]] = {}
        self._fingerprints: dict[str, str] = {}
        self._last_error: dict[str, str] = {}
        #: server -> **注册时刻**的 owner。调用时要拿它和当时的归属比对，
        #: 所以它必须被记住，而不是每次现算（现算等于"永远自洽"，校验就成了摆设）。
        self._owners: dict[str, str] = {}

    # ----------------------------------------------------------------- 查询
    def tools_of(self, server: str) -> list[McpToolSpec]:
        return list(self._by_server.get(server, {}).values())

    def local_names(self) -> list[str]:
        """当前登记的**全部** MCP 本地工具名（按 Server 顺序，稳定可测）。"""
        out: list[str] = []
        for specs in self._by_server.values():
            out.extend(specs)
        return out

    def spec(self, local_name: str) -> McpToolSpec | None:
        for specs in self._by_server.values():
            if local_name in specs:
                return specs[local_name]
        return None

    def server_of(self, local_name: str) -> str | None:
        spec = self.spec(local_name)
        return spec.server if spec else None

    def last_error(self, server: str) -> str:
        return self._last_error.get(server, "")

    def status(self) -> dict[str, Any]:
        return {
            "registered_total": sum(len(v) for v in self._by_server.values()),
            "servers": {
                name: {
                    "registered": sorted(specs),
                    "error": self._last_error.get(name, ""),
                }
                for name, specs in self._by_server.items()
            },
        }

    # ----------------------------------------------------------------- 撤回
    def withdraw(self, server: str) -> tuple[str, ...]:
        """撤回该 Server 登记的**全部**工具；返回真正被撤下的名字。

        三重保险，确保绝不误伤：
          ① 名字只从**本 Server 的映射**里取（不是"遍历登记表找 mcp 条目"）；
          ② 撤回前核对条目的 ``kind`` 与 ``owner_id``；
          ③ 即便前两条都被绕过，``unregister_tool`` 本身拒绝 native。
        """
        previous = self._by_server.pop(server, {})
        removed: list[str] = []
        for local in previous:
            entry = parser.TOOL_REGISTRY.get(local)
            if entry is None:
                continue
            if entry.kind != "mcp" or entry.owner_id != server:
                continue                 # ② 不是我们的条目 ⇒ 一碰都不碰
            if parser.unregister_tool(local):
                removed.append(local)
        self._fingerprints.pop(server, None)
        self._owners.pop(server, None)       # 撤下工具 ⇒ 注册时归属一并作废
        return tuple(removed)

    def withdraw_all(self) -> tuple[str, ...]:
        removed: list[str] = []
        for server in list(self._by_server):
            removed.extend(self.withdraw(server))
        return tuple(removed)

    def drop_by_remote(self, server: str, remote_names: Any) -> tuple[str, ...]:
        """按**远端名**撤下该 Server 已登记的工具；**本动作不联网**。

        为什么必须有不联网的撤回路径：任务书 3D-3 要求"撤销授权后模型侧
        **立即**不可调用"，而"立即"不能依赖对端还活着 —— 对端连不上时，
        我们照样得把它的工具从登记表里摘掉。若这里改走 ``sync()``（要连一次
        才能拿到工具清单），那"撤销"在断网/服务挂掉时就会变成**静默失效**：
        模型仍看得见一个已经不该再有的工具。

        与 :meth:`withdraw` 同一套三重保险（只动本 Server 的、``kind=="mcp"``
        且 ``owner_id`` 相符的条目），故不可能误伤 native 或别的 Server。
        """
        want = {str(n) for n in remote_names}
        specs = self._by_server.get(server) or {}
        removed: list[str] = []
        for local in [n for n, spec in specs.items() if spec.remote_name in want]:
            entry = parser.TOOL_REGISTRY.get(local)
            if entry is None:
                specs.pop(local, None)
                continue
            if entry.kind != "mcp" or entry.owner_id != server:
                continue                 # 不是我们的条目 ⇒ 一碰都不碰
            if parser.unregister_tool(local):
                removed.append(local)
            specs.pop(local, None)
        if specs:
            self._by_server[server] = specs
        else:
            self._by_server.pop(server, None)
            self._fingerprints.pop(server, None)
            self._owners.pop(server, None)
        return tuple(removed)

    # ----------------------------------------------------------------- 同步
    def sync(self, server: str) -> SyncResult:
        """连接 → 发现 → 授权过滤 → 差分 →（事务）应用 → 自检。"""
        cfg = self._manager.config(server)
        if cfg is None:
            return SyncResult(server, ok=False, removed=self.withdraw(server),
                              error="未配置的 MCP Server")
        if not cfg.server_authorized:
            # 停用 ⇒ 工具**必须**一起下架（否则"停用的 Server 仍在给模型供工具"）。
            self._last_error[server] = "未启用（默认拒绝）"
            return SyncResult(server, ok=False, removed=self.withdraw(server),
                              error="未启用（默认拒绝）")

        sess, why = self._manager.ensure(server)
        if sess is None:
            self._last_error[server] = why
            return SyncResult(server, ok=False, removed=self.withdraw(server), error=why)

        discovered = self._discover(sess)
        if not discovered.ok:
            self._last_error[server] = discovered.error
            return SyncResult(server, ok=False, skipped=discovered.skipped,
                              pages=discovered.pages, removed=self.withdraw(server),
                              error=discovered.error)

        # ---- 授权过滤：**登记前**过滤，未授权者压根不进登记表 ----
        skipped = list(discovered.skipped)
        targets: dict[str, McpToolSpec] = {}
        for spec in discovered.tools:
            if not cfg.allows_tool(spec.remote_name):
                skipped.append({"name": spec.remote_name, "reason": "未授权（默认拒绝）"})
                continue
            if spec.local_name in targets:
                skipped.append({"name": spec.remote_name,
                                "reason": f"本地名冲突（{spec.local_name} 已被占用）"})
                continue
            targets[spec.local_name] = spec

        self._last_error[server] = ""
        return self._apply(server, cfg.fingerprint(), targets,
                           skipped=tuple(skipped), pages=discovered.pages)

    def sync_all(self) -> list[SyncResult]:
        """同步全部已配置的 Server，并**顺带清掉**已从配置里消失的 Server。"""
        results = [self.sync(cfg.name) for cfg in self._manager.configs()]
        known = {cfg.name for cfg in self._manager.configs()}
        for server in list(self._by_server):
            if server not in known:
                results.append(SyncResult(server, ok=False,
                                          removed=self.withdraw(server),
                                          error="Server 已从配置中移除"))
        return results

    # --------------------------------------------------------------- 内部
    def _contract_now(self, local_name: str) -> str:
        """**调用时刻**该本地名对应的契约指纹；未登记返回空串。

        这是给执行侧的"登记表现值"。返回空串（而不是抛异常）让执行侧能把
        "已经不登记了"和"还是登记着、但契约变了"分成两个不同的稳定错误码。
        """
        spec = self.spec(local_name)
        return contract_fingerprint(spec) if spec is not None else ""

    def _entry(self, server: str, spec: McpToolSpec, owner: str,
               fingerprint: str) -> parser.ToolEntry:
        """造一条 MCP 登记项：handler 是**正式**调用闭环（3C）。

        "注册时刻的事实"随 handler 一起钉住：``owner``（归属）、``fingerprint``
        （当时该 Server 的连接配置指纹）、``contract``（当时的参数契约指纹）；
        外加一个**只能现查**的回调 ``current_contract`` —— "登记表里还是不是我
        当初那份"必须去读登记表，任何"我们自己记着的值"都无法回答它。
        除它之外一律**比对**而非现算：现算等于"自己和自己比"，校验就成了摆设。
        """
        local = spec.local_name
        return parser.ToolEntry(
            name=local, kind="mcp", risk=spec.risk,
            handler=make_tool_handler(
                manager=self._manager, spec=spec, owner=owner,
                config_fingerprint=fingerprint,
                contract=contract_fingerprint(spec),
                # 默认参数把名字**在定义时**绑住：闭包变量会被循环改写，
                # 不绑就会出现"所有 handler 都盯着最后一个工具名"的经典错。
                current_contract=(lambda name=local: self._contract_now(name)),
                owner_source=self._owner_source),
            owner_id=server, desc=spec.description, params=spec.params,
        )

    def _registration_owner(self, server: str, *, reset: bool) -> str:
        """取该 Server 的**注册时** owner。

        ``reset``（首次登记 / 连接参数变了）时从可信来源重新取；否则**沿用**已记住
        的那个 —— 沿用让"归属变了但尚未重新登记"这件事在调用时**能被发现**
        （比对失败即拒），而不是每次现算、把校验变成永远自洽的摆设。
        """
        if reset or server not in self._owners:
            self._owners[server] = self._owner_source()
        return self._owners[server]

    def _apply(self, server: str, fingerprint: str, targets: dict[str, McpToolSpec],
               *, skipped: tuple[dict[str, str], ...], pages: int) -> SyncResult:
        previous = self._by_server.get(server, {})
        stored_fp = self._fingerprints.get(server)
        stale = stored_fp not in (None, fingerprint)
        if stale:
            # 连接参数变了（地址/凭据/超时）⇒ 旧映射一律作废：远端工具集可能
            # 已经完全不同，"增量更新"会留下对不上号的残骸。
            previous = {}
        owner = self._registration_owner(server, reset=stale or stored_fp is None)

        to_add = [n for n, s in targets.items() if previous.get(n) != s]
        to_remove = [n for n in previous if n not in targets]
        unchanged = [n for n in targets if previous.get(n) == targets[n]]

        applied_add: list[str] = []
        try:
            for local in to_remove:
                parser.unregister_tool(local)
            for local in to_add:
                spec = targets[local]
                parser.register_tool(self._entry(server, spec, owner, fingerprint))
                applied_add.append(local)
            # 自检：**授权过**的工具必须真的对模型可见
            visible = {s["function"]["name"] for s in parser.tool_schemas()}
            invisible = sorted(n for n in targets if n not in visible)
            if invisible:
                raise RuntimeError(f"登记后仍不可见（schema 未包含）：{invisible}")
        except Exception as exc:                                  # noqa: BLE001
            # 回滚：撤销本次新增，并把被删掉的**原样补回**，回到同步前的状态。
            # 指纹用本次的：`previous` 非空只发生在**未过期**（stale=False）时，
            # 而那时 stored_fp 与本次 fingerprint 本就相等。
            for local in applied_add:
                parser.unregister_tool(local)
            for local, spec in previous.items():
                parser.register_tool(self._entry(server, spec, owner, fingerprint))
            if previous:
                self._by_server[server] = dict(previous)
            else:
                self._by_server.pop(server, None)
            reason = f"{type(exc).__name__}: {exc}"
            self._last_error[server] = reason
            return SyncResult(server, ok=False, skipped=skipped, pages=pages,
                              error=f"登记失败已回滚：{reason}")

        if targets:
            self._by_server[server] = dict(targets)
        else:
            self._by_server.pop(server, None)
        self._fingerprints[server] = fingerprint
        return SyncResult(server, ok=True, added=tuple(to_add),
                          removed=tuple(to_remove), unchanged=len(unchanged),
                          skipped=skipped, pages=pages)
