"""连接管理：缓存复用 / 健康检查 / 断线重连（阶段 3A）。

三个必须由**一处**统一负责的事（否则各调用点会各写一套、行为漂移）
-------------------------------------------------------------------
1. **连接缓存复用**：同一台 Server 在一轮任务里只握手一次。缓存键是
   ``(name, 配置指纹)`` —— 配置一改，指纹变，旧连接**立即作废**，
   避免"改了地址还在用旧会话"这种最难查的错。
2. **健康检查**：``ping`` 带**冷却窗口**（默认 15s），避免界面每次重绘都探测；
   ``force=True`` 才无视冷却（用于"手动触发连接检查"）。
3. **断线重连**：失败后按**指数退避**（base 1s，封顶 60s）安排下次可用时刻；
   退避期内不再发起新连接，避免对端坏了还被打成雪崩。

默认拒绝
--------
``enabled=False`` 的 Server **一律拒绝连接**（:class:`McpServerDisabled`），
且不进入任何缓存。这是"Server 与 Tool 授权默认拒绝"的第一道闸。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Callable

from app.mcp.client import McpSession
from app.mcp.errors import (
    McpConnectError, McpError, McpServerDisabled, McpTimeoutError, error_text,
)
from app.mcp.servers import McpServerConfig

#: 健康检查冷却窗口（秒）：窗口内重复调用直接返回上次结论。
HEALTH_INTERVAL = 15.0

#: 重连退避：base 与封顶（秒）。
BACKOFF_BASE = 1.0
BACKOFF_CAP = 60.0


@dataclass
class ServerStatus:
    """一台 Server 的**如实**状态（界面与上层据此决策，不得粉饰）。"""

    name: str
    enabled: bool
    transport: str
    connected: bool = False
    initialized: bool = False
    healthy: bool = False
    version: str = ""
    last_error: str = ""
    last_latency_ms: int = 0
    retry_in: float = 0.0
    tools: int = 0
    server_info: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name, "enabled": self.enabled, "transport": self.transport,
            "connected": self.connected, "initialized": self.initialized,
            "healthy": self.healthy, "version": self.version,
            "last_error": self.last_error, "last_latency_ms": self.last_latency_ms,
            "retry_in": round(self.retry_in, 1), "tools": self.tools,
            "server_info": dict(self.server_info),
        }


class McpConnectionManager:
    """一组 Server 的连接池（**不持有授权状态**；授权见 3B/3C）。"""

    def __init__(self, configs: list[McpServerConfig] | None = None, *,
                 session_factory: Callable[[McpServerConfig], McpSession] = McpSession,
                 clock: Callable[[], float] = time.monotonic,
                 config_provider: Callable[[], list[McpServerConfig]] | None = None) -> None:
        self._factory = session_factory
        self._clock = clock
        self._configs: dict[str, McpServerConfig] = {}
        self._sessions: dict[str, McpSession] = {}
        self._fingerprints: dict[str, str] = {}
        #: name -> {"ok": bool, "at": float, "error": str}
        self._health: dict[str, dict[str, Any]] = {}
        #: name -> {"attempts": int, "next_at": float}
        self._backoff: dict[str, dict[str, Any]] = {}
        #: **权威配置源**（阶段 3D）：非空时每次读配置都先问它一次，
        #: 于是"撤销授权 / 停用 / 删除 Server"**无需重启**就生效。
        self._provider = config_provider
        self._provider_sig: tuple = ()
        self._provider_error = ""
        if configs:
            self.set_servers(configs)

    # ------------------------------------------------------------- 权威配置源
    def set_provider(self, provider: Callable[[], list[McpServerConfig]] | None) -> None:
        """装上/卸下**权威配置源**（阶段 3D：库是唯一权威，内存只是缓存）。

        装上之后，:meth:`config` / :meth:`configs` 每次调用都先问一次权威源，
        于是"撤销授权 / 停用 / 删除 Server"**当场生效**，不需要重启或重新登录。
        """
        self._provider = provider
        self._provider_sig = ()

    @property
    def provider_error(self) -> str:
        """最近一次读权威源失败的原因（``""`` = 没失败过）。供界面如实显示。"""
        return self._provider_error

    def _refresh(self) -> None:
        """从权威源拉一次配置（**每次读配置前调用**）。

        这是"撤销即时生效"的实现点：执行侧（``call.py`` 的
        ``check_authorization(manager.config(server), ...)``）每次调用都会走到这里，
        所以授权判定用的是**库里的当前行**，不是可能过期的内存快照。

        读失败时**保持现状、不清空**：读库临时失败（锁、磁盘抖动）若被当成
        "用户把所有 Server 删了"，一次 IO 抖动就会被放大成"工具全部消失"。
        保持现状也**不是放行** —— 授权判定仍按内存里那份（与上次成功读取一致）走，
        真正收紧的是运行时的重同步，而不是这里的兜底。
        """
        if self._provider is None:
            return
        try:
            incoming = list(self._provider())
        except Exception as exc:                               # noqa: BLE001
            self._provider_error = f"{type(exc).__name__}: {exc}"[:200]
            return
        self._provider_error = ""
        # 签名里**必须**带上 enabled 与 allow_tools：这两者是授权，
        # 而 ``fingerprint()`` 刻意不含 allow_tools（改授权不该踢掉已建好的连接）。
        # 若只比指纹，改授权就驱动不了 ``set_servers``，内存里的白名单会一直是旧的。
        sig = tuple((cfg.name, cfg.fingerprint(), bool(cfg.enabled),
                     tuple(cfg.allow_tools)) for cfg in incoming)
        if sig != self._provider_sig:
            self.set_servers(incoming)
            self._provider_sig = sig

    # ------------------------------------------------------------- 配置集合
    def set_servers(self, configs: list[McpServerConfig]) -> None:
        """整体替换配置集合；被移除或**参数变更**的 Server 的缓存连接立即作废。"""
        incoming = {}
        for cfg in configs:
            cfg.validate()
            incoming[cfg.name] = cfg
        for name in list(self._sessions):
            if name not in incoming:
                self.close(name)
            elif self._fingerprints.get(name) != incoming[name].fingerprint():
                self.close(name)          # 配置变了 ⇒ 旧会话作废
        for name in list(self._configs):
            if name not in incoming:
                self._health.pop(name, None)
                self._backoff.pop(name, None)
        self._configs = incoming

    def upsert_server(self, config: McpServerConfig) -> None:
        config.validate()
        existing = self._configs.get(config.name)
        if existing is not None and self._fingerprints.get(config.name) != config.fingerprint():
            self.close(config.name)
        self._configs[config.name] = config

    def remove_server(self, name: str) -> None:
        self.close(name)
        self._configs.pop(name, None)
        self._health.pop(name, None)
        self._backoff.pop(name, None)

    def configs(self) -> list[McpServerConfig]:
        self._refresh()
        return list(self._configs.values())

    def config(self, name: str) -> McpServerConfig | None:
        self._refresh()
        return self._configs.get(name)

    def authorization_config(self, name: str) -> tuple[McpServerConfig | None, str]:
        """**授权判定**用的配置视图：读不到权威源就拒绝（fail closed）。

        为什么和 :meth:`config`（展示/重同步视图）分开：两者的正确行为**相反**。

          · 展示视图（界面、状态页、重同步）：读库临时失败时沿用上次成功的快照
            —— 否则一次 IO 抖动就会被放大成"用户的工具全消失"，那是误报；
          · 判定视图（本方法）：**无法确认授权状态就不许放行**（任务书 §5.4：
            "存储不可用且无法确认授权状态，一律拒绝；不得退回到只看内存缓存
            然后放行"）。

        内存快照在"上次读成功"的意义上是**过去**的授权；用户完全可能刚刚
        收紧了白名单或停用了 Server，而这次读失败恰好把它藏了起来。
        把"不确定"当成"和上次一样"，就是把撤销动作变成静默失效。

        Returns:
            ``(cfg, "")`` 正常；``(None, 原因)`` 表示**授权状态无法确认**，
            调用方必须按拒绝处理（不能当成"这台 Server 不存在"——
            那是另一回事，错因文案会骗人）。
        """
        self._refresh()
        if self._provider_error:
            return None, (
                f"无法确认 MCP 授权状态（读取配置失败：{self._provider_error}）"
                "—— 取证不到当前授权，本次调用按默认拒绝处理，不沿用上次快照")
        return self._configs.get(name), ""

    def is_enabled(self, name: str) -> bool:
        self._refresh()
        cfg = self._configs.get(name)
        return bool(cfg and cfg.enabled)

    # ----------------------------------------------------------------- 连接
    def session(self, name: str) -> McpSession | None:
        """**已就绪**的缓存会话（未握手成功不算），供调用路径零成本取用。"""
        sess = self._sessions.get(name)
        return sess if (sess is not None and sess.is_initialized) else None

    def _require_config(self, name: str) -> McpServerConfig:
        self._refresh()          # 连接前再问一次权威源（停用/删除当场生效）
        if self._provider_error:
            # 与 authorization_config 同一口径：授权状态确认不了就不连
            # （否则"判定说拒绝、连接却成功"会留下一个没人用的会话，
            #  更糟的是它看起来像"其实允许了"）。
            raise McpError(
                f"无法确认 MCP 授权状态（读取配置失败：{self._provider_error}）"
                "—— 默认拒绝，不沿用上次快照")
        cfg = self._configs.get(name)
        if cfg is None:
            raise McpError(f"未配置的 MCP Server：{name!r}")
        if not cfg.enabled:
            raise McpServerDisabled(f"MCP Server 未启用（默认拒绝）：{name!r}")
        return cfg

    def _backoff_remaining(self, name: str) -> float:
        info = self._backoff.get(name)
        if not info:
            return 0.0
        return max(0.0, float(info.get("next_at", 0.0)) - self._clock())

    def _note_failure(self, name: str, exc: Exception) -> None:
        info = self._backoff.setdefault(name, {"attempts": 0, "next_at": 0.0})
        info["attempts"] = int(info.get("attempts", 0)) + 1
        delay = min(BACKOFF_CAP, BACKOFF_BASE * (2 ** (info["attempts"] - 1)))
        info["next_at"] = self._clock() + delay
        self._health[name] = {"ok": False, "at": self._clock(), "error": str(exc)}

    def _clear_failure(self, name: str) -> None:
        """握手成功 = **清掉失败痕迹**，但**不**冒充"已探活"。

        连接成功只说明"握得上手"，不等于"探过活"；若在此写健康时间戳，
        首次 ``health()`` 会直接吃缓存、根本不 ping —— 那是粉饰，不是检查。
        """
        self._backoff.pop(name, None)
        self._health.pop(name, None)

    def _note_probe(self, name: str, *, ok: bool, error: str = "") -> None:
        """记录**一次真实探活**的结果（只有 ``health`` 会写这里）。"""
        self._health[name] = {"ok": ok, "at": self._clock(), "error": error}

    def connect(self, name: str, *, force: bool = False) -> McpSession:
        """取一条**已握手**的会话：有则复用，无则新建。失败抛分类异常。

        :param force: 无视退避窗口强行重连（供"手动触发连接检查"）。
        """
        cfg = self._require_config(name)
        cached = self.session(name)
        if cached is not None:
            return cached
        if not force:
            remaining = self._backoff_remaining(name)
            if remaining > 0:
                raise McpConnectError(
                    f"MCP Server {name!r} 处于重连退避中（约 {remaining:.0f}s 后重试）")
        # 丢弃任何"存在但未就绪"的残留会话，避免复用半死连接。
        stale = self._sessions.pop(name, None)
        if stale is not None:
            stale.close()
        sess = self._factory(cfg)
        try:
            sess.connect()
        except Exception as exc:                                  # noqa: BLE001
            self._note_failure(name, exc)
            try:
                sess.close()
            except Exception:                                     # noqa: BLE001
                pass
            raise
        self._sessions[name] = sess
        self._fingerprints[name] = cfg.fingerprint()
        self._clear_failure(name)
        return sess

    def ensure(self, name: str, *, force: bool = False) -> tuple[McpSession | None, str]:
        """``connect`` 的**不抛异常**版本：返回 ``(会话, 错误文本)``。

        调用路径（Agent 循环）不该被连接问题打断 —— 拿到 ``(None, 原因)``
        即如实降级，把原因交给上层展示。
        """
        try:
            return self.connect(name, force=force), ""
        except (McpError, McpTimeoutError) as exc:
            return None, error_text(exc)

    def close(self, name: str) -> None:
        sess = self._sessions.pop(name, None)
        if sess is not None:
            sess.close()
        self._fingerprints.pop(name, None)

    def close_all(self) -> None:
        for name in list(self._sessions):
            self.close(name)

    # ----------------------------------------------------------------- 健康
    def health(self, name: str, *, force: bool = False) -> dict[str, Any]:
        """探测健康（``ping``）；冷却窗口内直接返回上次结论。"""
        self._refresh()
        cfg = self._configs.get(name)
        if cfg is None:
            return {"ok": False, "reason": f"未配置的 MCP Server：{name!r}", "cached": False}
        if not cfg.enabled:
            return {"ok": False, "reason": "未启用（默认拒绝）", "cached": False}
        last = self._health.get(name)
        if not force and last and (self._clock() - float(last.get("at", 0.0))) < HEALTH_INTERVAL:
            return {"ok": bool(last.get("ok")), "reason": str(last.get("error") or ""),
                    "cached": True}
        try:
            sess = self.connect(name, force=force)
        except (McpError, McpTimeoutError) as exc:
            return {"ok": False, "reason": error_text(exc), "cached": False}
        ok = sess.ping()
        if ok:
            self._note_probe(name, ok=True)
            return {"ok": True, "reason": "", "cached": False}
        reason = sess.last_error or "ping 失败"
        self._note_failure(name, McpError(reason))
        self.close(name)                 # ping 失败的会话不再复用，下次重建
        return {"ok": False, "reason": reason, "cached": False}

    def heal(self, name: str) -> bool:
        """显式重连（断线恢复）：丢弃旧会话、无视退避再连一次。"""
        self.close(name)
        try:
            self.connect(name, force=True)
        except (McpError, McpTimeoutError):
            return False
        return True

    def check_all(self, *, force: bool = False) -> list[dict[str, Any]]:
        return [self.health(cfg.name, force=force)
                for cfg in self.configs() if cfg.enabled]

    # ----------------------------------------------------------------- 上报
    def status(self, name: str) -> ServerStatus:
        self._refresh()
        cfg = self._configs.get(name)
        enabled = bool(cfg and cfg.enabled)
        sess = self._sessions.get(name)
        initialized = bool(sess and sess.is_initialized)
        health = self._health.get(name) or {}
        tools = 0
        server_info: dict[str, Any] = {}
        version = ""
        latency = 0
        if sess is not None:
            server_info = dict(sess.server_info)
            version = sess.negotiated_version
            latency = sess.last_latency_ms
            tools = len(getattr(sess, "tools", []) or [])
        # 诚实口径：**探过活**就以探测为准；只握过手就如实说"已连接但未探活"。
        if not enabled:
            healthy = False
        elif health:
            healthy = bool(health.get("ok"))
        else:
            healthy = initialized
        return ServerStatus(
            name=name,
            enabled=enabled,
            transport=(cfg.transport if cfg else ""),
            connected=initialized,
            initialized=initialized,
            healthy=healthy,
            version=version,
            last_error=str(health.get("error") or (sess.last_error if sess else "")),
            last_latency_ms=latency,
            retry_in=self._backoff_remaining(name),
            tools=tools,
            server_info=server_info,
        )

    def status_report(self) -> list[dict[str, Any]]:
        """全部 Server 的如实状态清单（含未启用的，界面要能显示"已停用"）。"""
        return [self.status(cfg.name).to_dict() for cfg in self.configs()]
