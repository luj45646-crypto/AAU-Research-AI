"""MCP 生产运行时（阶段 3D）：界面与 Agent 之间**唯一**的 MCP 门面。

本阶段之前的状态（如实记录）
----------------------------
``McpConnectionManager`` 与 ``McpToolRegistry`` 在此之前**只被测试构造过**：
生产代码里没有任何一处 new 出它们，Server 配置也没有任何持久化。
也就是说 MCP 能力在阶段 3A–3C 是"通了、但没接线"。本模块就是那根线。

四层各管什么（不要越界调用）
----------------------------
======================  ==========================================
``server_store``        库是**唯一权威**：配置 + 授权 + 审计
``config_source``       把库接成 Manager 的读穿透源
``manager`` / ``registry``  连接池与登记表（内存缓存，可被随时刷新）
**本模块**              变更编排：先写库 → 立即生效 → 如实回报
======================  ==========================================

"立即生效"的三条路径（任务书 3D-3）
----------------------------------
1. **撤销工具 / 停用 / 删除** ⇒ :meth:`McpToolRegistry.drop_by_remote` /
   :meth:`~McpToolRegistry.withdraw`，**不联网**、当场摘掉登记项。
   即便库写得成功而登记表没动，执行侧还有第二道：``call.py`` 的
   ``check_authorization(manager.config(server), ...)`` 每次都穿透读库，
   照样拒。**两层都失效才可能漏**。
2. **授权工具 / 启用 Server / 改连接配置** ⇒ 需要知道远端有哪些工具、
   契约长什么样，所以要走一次 ``sync()``（会联网）。联网失败**不算"已生效"**：
   结果如实回给界面（"已授权，但同步失败：…"），绝不在界面写"已授权可调用"。
3. **跨进程** ⇒ 库是权威，另一个进程改完，本进程下一次调用自己就会看到
   （见 ``tests/mcp_service_test.py`` 的跨进程用例）。
"""

from __future__ import annotations

import threading
from typing import Any, Iterable

import identity
from app.mcp import config_source, server_store
from app.mcp.config_source import PersistentConfigSource
from app.mcp.discovery import DiscoveryResult, discover_tools
from app.mcp.manager import McpConnectionManager
from app.mcp.registry import McpToolRegistry, SyncResult
from app.mcp.server_store import ServerRecord
from app.mcp.servers import McpServerConfig

#: 进程内运行时（Streamlit 是"单进程多会话"）。
#:
#: ⚠️ 阶段 5（5-3）**按归属分域**：这里原来是一份全局单例，连接池、工具登记表、
#: 授权版本被**所有会话**共用。单工作区（``owner`` 恒 ``ws-local``）下看不出问题，
#: 多用户下就是"A 的 MCP 连接与已授权工具被 B 复用"——任务书 §6 明确禁止
#: "将一个用户的 MCP Server 连接配置复用于另一个用户"。
#: 键是 :func:`identity.get_owner_id()`；**同一归属内仍只建一份**（复用价值不变）。
_LOCK = threading.RLock()
_MANAGERS: dict[str, McpConnectionManager] = {}
_REGISTRIES: dict[str, McpToolRegistry] = {}
_SOURCE: PersistentConfigSource | None = None
#: 归属 -> 上次成功全量同步时的库版本（见 :func:`ensure_synced`）
_SYNCED: dict[str, str | None] = {}
#: ``atexit`` 只登记一次（见 :func:`_ensure_atexit`）
_ATEXIT_DONE = False


def _scope(owner: str | None = None) -> str:
    """当前作用域键（归属）。显式传入优先，否则问 :mod:`identity`。"""
    if owner is not None:
        return str(owner)
    try:
        return str(identity.get_owner_id())
    except Exception:                                          # noqa: BLE001
        return ""


# =====================================================================
# 运行时装配
# =====================================================================
def _ensure_atexit() -> None:
    """尽力登记一次退出释放（**不假设**宿主一定会调用它）。

    任务书 §5.3 要求"不假定 Streamlit Cloud 一定调用某个退出钩子"：
    所以这里只做**兜底**，真正的释放路径是 :func:`reset_runtime`
    （登出/切换归属/测试显式调用）与 ``manager`` 自身的连接失效逻辑。
    ``atexit`` 在"进程被 SIGKILL / 容器被销毁"时不会执行 —— 那也无所谓：
    HTTP 无状态、stdio 子进程会随进程组退出。
    """
    global _ATEXIT_DONE
    if _ATEXIT_DONE:
        return
    _ATEXIT_DONE = True
    try:
        import atexit
        atexit.register(reset_runtime)
    except Exception:                                          # noqa: BLE001
        pass


def get_manager(owner: str | None = None) -> McpConnectionManager:
    """取**该归属**的运行时 Manager（已装权威配置源，读配置即穿透到库）。"""
    global _SOURCE
    key = _scope(owner)
    _ensure_atexit()
    with _LOCK:
        manager = _MANAGERS.get(key)
        if manager is None:
            # 配置源本身是**归属无关**的（它读的是整个库）⇒ 进程内共用一份。
            if _SOURCE is None:
                _SOURCE = config_source.get_source()
            manager = McpConnectionManager(config_provider=_SOURCE.load)
            _MANAGERS[key] = manager
        return manager


def get_registry(owner: str | None = None) -> McpToolRegistry:
    """取**该归属**的运行时 Registry（与 :func:`get_manager` 共用同一个 Manager）。"""
    key = _scope(owner)
    with _LOCK:
        registry = _REGISTRIES.get(key)
        if registry is None:
            registry = McpToolRegistry(get_manager(key))
            _REGISTRIES[key] = registry
        return registry


def reset_runtime(owner: str | None = None) -> None:
    """弃掉运行时、**撤回已登记工具**并**关闭连接**（登出/切换归属/测试用）。

    :param owner: 只重置该归属；``None`` = 全部归属（``atexit`` 与测试用）。

    为什么必须撤回而不是直接丢引用：登记表 ``parser.TOOL_REGISTRY`` 是**全局**
    的，丢掉 Registry 对象不会把已经登记进去的条目带走 —— 那些条目会带着旧的
    owner 闭包留在表里，成为"上一个会话留下的幽灵工具"。

    为什么必须 ``close_all()``（阶段 5 新增）：丢引用**不等于**关资源。
    stdio 会话背后是一个真实子进程，丢弃管理器会让它一直挂着；HTTP 会话也
    握着连接池。这是"资源生命周期"最容易被漏掉的一处 —— 对象没人用 ≠ 资源已释放。
    """
    global _SOURCE
    with _LOCK:
        if owner is None:
            keys = sorted(set(_MANAGERS) | set(_REGISTRIES) | set(_SYNCED))
        else:
            keys = [_scope(owner)]
        for key in keys:
            registry = _REGISTRIES.pop(key, None)
            manager = _MANAGERS.pop(key, None)
            _SYNCED.pop(key, None)
            if registry is not None:
                try:
                    registry.withdraw_all()
                except Exception:                              # noqa: BLE001
                    pass
            if manager is not None:
                try:
                    manager.close_all()
                except Exception:                              # noqa: BLE001
                    pass
        if owner is None:
            _SOURCE = None
            config_source.reset_source()


# =====================================================================
# 配置变更（先写库，再让变更及时生效）
# =====================================================================
def save_server(*, name: str, url: str = "", transport: str = "http",
                headers: dict[str, str] | None = None,
                command: str = "", args: Iterable[str] = (),
                connect_timeout: float = 10.0, read_timeout: float = 30.0,
                server_id: str = "") -> ServerRecord:
    """新建/更新一台 Server 的**连接配置**（授权不变，见 :mod:`app.mcp.server_store`）。

    ``headers`` 的三种含义（**界面靠它避免"改地址要重填密钥"**）：
      · ``None``  —— 保持库里的凭据不变（更新时的默认）；
      · ``{}``    —— 显式清空凭据；
      · 非空字典  —— 整份替换。
    新建时 ``None`` 等同 ``{}``（本来就没有旧凭据可保持）。
    """
    sid = (server_id or "").strip()
    if headers is None:
        if sid:
            headers = dict(server_store.get_server(sid).config.headers)
        else:
            headers = {}
    cfg = McpServerConfig.from_dict({
        "name": name, "url": url, "transport": transport, "headers": dict(headers),
        "command": command, "args": list(args),
        "connect_timeout": float(connect_timeout),
        "read_timeout": float(read_timeout),
    })
    before = server_store.find_by_name(name) if sid else None
    rec = server_store.save_server(cfg, server_id=sid)
    # 名字改了 ⇒ 旧名字的登记项必须撤掉（否则模型看得见一台"已经不存在的 Server"）
    if before is not None and before.name != rec.name:
        get_registry().withdraw(before.name)
    _resync_one(rec.name)
    return rec


def delete_server(server_id: str) -> bool:
    """删除 Server：**先摘工具、再删库**（顺序反了会留下撤不掉的幽灵条目）。"""
    rec = server_store.get_server(server_id)
    get_registry().withdraw(rec.name)
    ok = server_store.delete_server(rec.server_id)
    if ok:
        _forget_synced_revision()
    return ok


def set_enabled(server_id: str, enabled: bool) -> ServerRecord:
    """Server 级授权（启停）。停用 ⇒ 当场摘掉全部工具，**不联网**。"""
    rec = server_store.set_enabled(server_id, enabled)
    if not rec.enabled:
        get_registry().withdraw(rec.name)
    else:
        _resync_one(rec.name)
    _forget_synced_revision()
    return rec


def set_allow_tools(server_id: str, names: list[str]) -> ServerRecord:
    """整体替换工具白名单（界面的多选框）；撤销部分当场摘掉、**不联网**。"""
    rec = server_store.get_server(server_id)
    before = set(rec.allow_tools)
    updated = server_store.set_allow_tools(server_id, names)
    revoked = before - set(updated.allow_tools)
    if revoked:
        get_registry().drop_by_remote(updated.name, revoked)
    if set(updated.allow_tools) - before:
        _resync_one(updated.name)      # 新授权要发现契约，必须联一次网
    _forget_synced_revision()
    return updated


def grant_tool(server_id: str, remote_name: str) -> ServerRecord:
    """授权一个远端工具：写库 ⇒ 同步一次（要拿到该工具的契约才能登记）。"""
    updated = server_store.grant_tool(server_id, remote_name)
    _resync_one(updated.name)
    _forget_synced_revision()
    return updated


def revoke_tool(server_id: str, remote_name: str) -> ServerRecord:
    """撤销一个远端工具的授权：写库 ⇒ **当场**从登记表摘掉（不联网）。"""
    updated = server_store.revoke_tool(server_id, remote_name)
    get_registry().drop_by_remote(updated.name, [remote_name])
    _forget_synced_revision()
    return updated


# =====================================================================
# 同步
# =====================================================================
def sync_server(server_id: str, *, force: bool = False) -> SyncResult:
    """同步**一台** Server（连接 → 发现 → 按授权过滤 → 登记）。"""
    rec = server_store.get_server(server_id)
    result = get_registry().sync(rec.name)
    _note_result(rec, result)
    return result


def ensure_synced(*, force: bool = False) -> list[SyncResult]:
    """按**库版本**判断要不要全量同步（供页面渲染 / 任务开始前调用）。

    为什么要判版本：全量同步会连所有已启用的 Server。每次页面重绘都连一遍
    既慢又吵（对端会看到一串无谓的连接），但不判又会出现"库改了、模型看不见"。
    所以用 :func:`app.mcp.server_store.revision` 当令牌：**只在库真的变了之后**
    才同步一次。

    返回 ``[]`` 表示"版本没变，跳过"（不是失败）。
    """
    key = _scope()
    with _LOCK:
        try:
            rev = server_store.revision()
        except Exception:                                      # noqa: BLE001
            rev = None
        if not force and rev is not None and rev == _SYNCED.get(key):
            return []
        results = get_registry(key).sync_all()
        _SYNCED[key] = rev
    _note_results(results)
    return results


def _resync_one(server_name: str) -> SyncResult | None:
    """尽力同步一台；失败**不抛**（授权已写库，同步失败要如实显示而不是崩）。

    联网失败时 ``sync()`` 内部会撤回该 Server 的工具 —— 这正是我们要的：
    宁可看不见，也不要"模型看得见却调不通"的幽灵工具。
    """
    try:
        result = get_registry().sync(server_name)
    except Exception as exc:                                   # noqa: BLE001
        return SyncResult(server_name, ok=False, error=f"{type(exc).__name__}: {exc}")
    rec = server_store.find_by_name(server_name)
    if rec is not None:
        _note_result(rec, result)
    return result


def _note_result(rec: ServerRecord, result: SyncResult) -> None:
    server_store.record_sync(rec.server_id, ok=result.ok, error=result.error)


def _note_results(results: list[SyncResult]) -> None:
    by_name = {rec.name: rec for rec in server_store.list_servers()}
    for result in results:
        rec = by_name.get(result.server)
        if rec is not None:
            server_store.record_sync(rec.server_id, ok=result.ok, error=result.error)


def _forget_synced_revision(owner: str | None = None) -> None:
    """授权/配置刚变过 ⇒ 下次 :func:`ensure_synced` 必须真的同步一次。

    ``owner=None`` ⇒ **清掉全部归属**的令牌：配置/授权是**工作区级**的改动，
    影响的是所有归属的可见工具集，只清自己那一格会让别的归属继续拿旧令牌跳过同步。
    """
    with _LOCK:
        if owner is None:
            _SYNCED.clear()
        else:
            _SYNCED.pop(_scope(owner), None)


# =====================================================================
# 界面用只读视图（**一律不含凭据**）
# =====================================================================
def inspect(server_id: str) -> dict[str, Any]:
    """连接该 Server 并列出**远端全部工具**及其授权状态（界面"详情"用）。

    ⚠️ 未授权的工具也列出来（用户得先看见才能勾选授权），
    但只回名字/描述/风险，**不含**任何凭据。
    """
    rec = server_store.get_server(server_id)
    if not rec.enabled:
        return {"ok": False, "error": "未启用（默认拒绝）—— 先启用再同步", "tools": []}
    manager = get_manager()
    session, why = manager.ensure(rec.name)
    if session is None:
        return {"ok": False, "error": why, "tools": []}
    found: DiscoveryResult = discover_tools(session)
    if not found.ok:
        return {"ok": False, "error": found.error, "tools": [],
                "skipped": [dict(s) for s in found.skipped]}
    tools = [{
        "remote_name": spec.remote_name,
        "local_name": spec.local_name,
        "description": spec.description,
        "risk": spec.risk,
        "authorized": rec.config.allows_tool(spec.remote_name),
    } for spec in found.tools]
    return {"ok": True, "error": "", "tools": tools, "pages": found.pages,
            "skipped": [dict(s) for s in found.skipped]}


def overview() -> dict[str, Any]:
    """管理页顶部总览：库里的 Server、内存登记表、坏行、读源错误。

    **不粉饰**：``invalid_rows`` 与 ``provider_error`` 都如实带上，
    它们分别代表"有一行配置坏了"与"上次读库失败过"。
    """
    records, broken = server_store.scan_servers()
    registry = get_registry()
    reg_status = registry.status()
    return {
        "servers": [rec.redacted() for rec in records],
        "invalid_rows": broken,
        "provider_error": get_manager().provider_error,
        "registered_total": reg_status["registered_total"],
        "registered": reg_status["servers"],
        "enabled_servers": sum(1 for rec in records if rec.enabled),
        "authorized_tools": sum(len(rec.allow_tools) for rec in records),
        "owner": identity.owner_label() if hasattr(identity, "owner_label") else "",
    }


def audit_tail(limit: int = 30) -> list[dict[str, Any]]:
    """最近授权变更（界面"授权审计"分区）。"""
    try:
        return server_store.audit_log(limit=limit)
    except Exception:                                          # noqa: BLE001
        return []
