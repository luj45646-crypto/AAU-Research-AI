"""MCP Server 配置与授权的**权威持久化**读写（阶段 3D）。

它在整个体系里的位置
--------------------
``app/mcp/servers.py``   —— 纯数据与校验（"怎么连" + 授权判据），零 I/O；
:mod:`app.mcp.secrets`   —— 凭据（headers 值）的存储边界；
**本模块**               —— 把上面两者落到 ``mcp_servers`` / ``mcp_audit`` 两张表；
:mod:`app.mcp.service`   —— 生产运行时（连接 + 登记 + 界面），只经本模块读写。

为什么走 ``persistence`` 而不是 ``sqlite3``
-------------------------------------------
``persistence.py`` 的头注写得很清楚："业务模块今后只经这三个入口访问数据……
新增代码一律走这里"。其中 :meth:`StateStore.scoped` 会**强制**每条 SQL 都带
``{owner}`` 占位符（少了就直接 ``ValueError``），写入走 ``insert_owned()``
由服务端决定归属 —— 归属隔离不是靠"每个调用点记得加条件"，而是靠接口形状。

三条硬口径
----------
1. **默认拒绝**：新建的 Server ``enabled=0``、``allow_tools=[]``，
   必须由用户显式启用并逐个授权工具。
2. **连接配置与授权分开写**：:func:`save_server` 只管"怎么连"，
   **绝不**顺手改 ``enabled`` / ``allow_tools`` —— 授权变更一律走
   :func:`set_enabled` / :func:`set_allow_tools` / :func:`grant_tool` /
   :func:`revoke_tool`，每条都留审计痕。否则"改个地址"就能悄悄改授权，
   事后无法核对（任务书 §5 的审计要求会因此形同虚设）。
3. **凭据不落库**：``headers`` 的值经 :mod:`app.mcp.secrets` 存配置存储；
   本表只存 ``header_names_json`` / ``has_secrets``。任何一行读出来都不含凭据。

对外异常契约（**调用方只需认这三种**）
-------------------------------------
· :class:`~app.mcp.errors.McpConfigError` —— 用户填的东西不合法（含重名）；
· :class:`ServerNotFound`                 —— 按 id 找不到（或不属于当前归属）；
· :class:`PermissionError`                —— 显式传了与当前归属不符的 ``owner_id``。

刻意**不**混入 ``ValueError`` / ``sqlite3.*``：界面按类型决定"显示成表单错误"
还是"显示成系统异常"，三类以上就得在调用点猜。
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import identity
import persistence
import store
from app.mcp import secrets
from app.mcp.errors import McpConfigError
from app.mcp.names import check_segment
from app.mcp.servers import McpServerConfig

#: 表名（集中在此，避免字符串散落各处拼错）。
TABLE = "mcp_servers"
AUDIT_TABLE = "mcp_audit"

#: 显式列名（**不用 ``SELECT *``**：列顺序是这里的契约，加列时逼着改这一行）。
#:
#: ⚠️ 为什么是"名字元组"而不是一串 SQL 文本：``persistence`` 的
#: ``query()/one()`` 返回的是**普通 tuple**（见 ``persistence._run`` 里
#: ``tuple(row)``），只能按下标取。若把列名写成一段字符串，读行时就只能用
#: 魔数下标 —— 列顺序一改就**静默取错字段**。这里用名字表 + ``dict(zip(...))``
#: 把"列顺序"和"取值"绑在同一个常量上，加列时两边一起改、改漏了直接 KeyError。
_COLUMNS = ("id", "owner_id", "name", "url", "transport", "command", "args_json",
            "enabled", "allow_tools_json", "header_names_json", "has_secrets",
            "connect_timeout", "read_timeout", "created_at", "updated_at",
            "last_sync_at", "last_ok", "last_error")

_COLS_SQL = ", ".join(_COLUMNS)

#: 审计动作名（**稳定字符串**，测试与界面按它判读；取值不得随意改）。
A_CREATE = "create"
A_UPDATE = "update"
A_DELETE = "delete"
A_ENABLE = "enable"
A_DISABLE = "disable"
A_GRANT = "grant_tool"
A_REVOKE = "revoke_tool"
A_SET_TOOLS = "set_allow_tools"
A_SYNC = "sync"

#: 审计保留条数上限（超出即裁掉最旧的）。审计是"事后核对"用的，不是无限账本；
#: 不给上限会让库随每次同步无限增长。
AUDIT_KEEP = 2000


class ServerNotFound(LookupError):
    """按 id 找不到（或不属于当前归属）的 MCP Server。

    为什么与 ``PermissionError`` 分开：**找不到**与**不许动**是两回事，
    界面文案与测试断言都不一样（与 ``skill_manager.SkillNotFound`` 同一口径）。
    """


@dataclass(frozen=True)
class ServerRecord:
    """一台 Server 的**库内事实**（连接配置 + 授权 + 最近同步结果）。

    ``config`` 里的 ``headers`` 是**已从凭据存储合并回来**的值 ——
    只在"要连接"或"要掩码展示"时用；**任何**展示/上报都必须走
    :meth:`redacted`，不得直接 ``to_dict()``。
    """

    server_id: str
    owner_id: str
    config: McpServerConfig
    header_names: tuple[str, ...] = ()
    has_secrets: bool = False
    created_at: str = ""
    updated_at: str = ""
    last_sync_at: str = ""
    #: ``None`` = 还没同步过（**不是** "同步失败"，二者在界面上必须能分开）。
    last_ok: bool | None = None
    last_error: str = ""

    @property
    def name(self) -> str:
        return self.config.name

    @property
    def enabled(self) -> bool:
        return bool(self.config.enabled)

    @property
    def allow_tools(self) -> tuple[str, ...]:
        return tuple(self.config.allow_tools)

    def redacted(self) -> dict[str, Any]:
        """供界面/上报的安全副本：凭据只给掩码，且**标明**配了哪几个头。"""
        data = self.config.redacted()
        data.update({
            "server_id": self.server_id,
            "header_names": list(self.header_names),
            "has_secrets": bool(self.has_secrets),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "last_sync_at": self.last_sync_at,
            "last_ok": self.last_ok,
            "last_error": self.last_error,
        })
        return data


# =====================================================================
# 内部工具
# =====================================================================
def _now_iso() -> str:
    """带毫秒的时间戳（与 ``store._now_iso`` 同格式，两侧同源好比较）。"""
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


def _owner(owner_id: str | None) -> str:
    """取值入口：写路径经 ``assert_owner`` 校验，读路径用当前归属。"""
    if owner_id is None:
        return identity.require_owner()
    return identity.assert_owner(owner_id)


def _view(owner_id: str):
    """取**带归属过滤**的 StateStore 视图（先保证表存在）。"""
    store.init_db()
    return persistence.get_state_store().scoped(owner_id)


def _dumps(value) -> str:
    return json.dumps(value, ensure_ascii=False)


def _loads_list(raw: str | None) -> list[str]:
    """读 JSON 数组列；坏数据一律当**空列表**（默认拒绝，不是默认放行）。"""
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    return [str(x) for x in data]


def _as_dict(row) -> dict[str, Any]:
    """``SELECT {_COLS_SQL}`` 的行 → 按列名取值（唯一允许的行访问方式）。"""
    return dict(zip(_COLUMNS, tuple(row)))


def _row_config(row: dict[str, Any]) -> McpServerConfig:
    """库行 → :class:`McpServerConfig`（凭据从凭据存储合并回来并**重新校验**）。"""
    return McpServerConfig.from_dict({
        "name": row["name"] or "",
        "url": row["url"] or "",
        "transport": row["transport"] or "http",
        "headers": secrets.load(str(row["id"])),
        "enabled": bool(row["enabled"]),
        "allow_tools": _loads_list(row["allow_tools_json"]),
        "connect_timeout": row["connect_timeout"] or 10.0,
        "read_timeout": row["read_timeout"] or 30.0,
        "command": row["command"] or "",
        "args": _loads_list(row["args_json"]),
    })


def _record(row) -> ServerRecord:
    data = _as_dict(row)
    last_ok = data["last_ok"]
    return ServerRecord(
        server_id=str(data["id"]),
        owner_id=str(data["owner_id"] or ""),
        config=_row_config(data),
        header_names=tuple(_loads_list(data["header_names_json"])),
        has_secrets=bool(data["has_secrets"]),
        created_at=str(data["created_at"] or ""),
        updated_at=str(data["updated_at"] or ""),
        last_sync_at=str(data["last_sync_at"] or ""),
        last_ok=(None if last_ok is None else bool(last_ok)),
        last_error=str(data["last_error"] or ""),
    )


# =====================================================================
# 审计
# =====================================================================
def audit(owner_id: str | None, action: str, *, server_id: str = "",
          server_name: str = "", detail: dict | None = None) -> None:
    """写一条审计记录（**只在成功变更之后**调用，绝不记凭据值）。

    审计写失败**不得**让业务变更失败：变更已生效却因为记不上账而报错，
    会把"实际状态"和"界面告诉你的事"弄成两回事（比缺一条审计更坏）。
    故这里吞掉异常 —— 本函数不参与任何业务判定。
    """
    try:
        owner = _owner(owner_id)
        view = _view(owner)
        view.insert_owned(AUDIT_TABLE, {
            "owner_id": owner,
            "server_id": server_id,
            "server_name": server_name,
            "action": action,
            "detail_json": _dumps(detail or {}),
            "created_at": _now_iso(),
        })
        _trim_audit(view)
    except Exception:                                          # noqa: BLE001
        return


def _trim_audit(view) -> None:
    """裁掉最旧的审计行（只保留最近 :data:`AUDIT_KEEP` 条）。"""
    row = view.one(f"SELECT COUNT(*) FROM {AUDIT_TABLE} WHERE {{owner}}", {})
    total = int(row[0]) if row else 0
    if total <= AUDIT_KEEP:
        return
    view.execute(
        f"DELETE FROM {AUDIT_TABLE} WHERE {{owner}} AND id IN ("
        f"  SELECT id FROM {AUDIT_TABLE} WHERE {{owner}} "
        f"  ORDER BY id ASC LIMIT :n)",
        {"n": total - AUDIT_KEEP},
    )


def audit_log(owner_id: str | None = None, *, limit: int = 50) -> list[dict[str, Any]]:
    """最近 ``limit`` 条审计（最新在前），供界面"授权审计"分区显示。"""
    try:
        view = _view(_owner(owner_id))
        rows = view.query(
            f"SELECT id, server_id, server_name, action, detail_json, created_at "
            f"FROM {AUDIT_TABLE} WHERE {{owner}} ORDER BY id DESC LIMIT :n",
            {"n": max(1, int(limit))})
    except Exception:                                          # noqa: BLE001
        return []
    out = []
    for row in rows:
        rid, sid, sname, action, detail_json, created_at = tuple(row)[:6]
        try:
            detail = json.loads(detail_json or "{}")
        except (TypeError, ValueError):
            detail = {}
        out.append({
            "id": int(rid),
            "server_id": str(sid or ""),
            "server_name": str(sname or ""),
            "action": str(action or ""),
            "detail": detail if isinstance(detail, dict) else {},
            "created_at": str(created_at or ""),
        })
    return out


# =====================================================================
# 读
# =====================================================================
def scan_servers(owner_id: str | None = None
                 ) -> tuple[list[ServerRecord], list[dict[str, str]]]:
    """一次查询拿到「**可用**记录」+「坏行」。

    为什么坏行要单独返回、而不是直接抛异常或静默丢掉：
      · 直接抛 ⇒ 库里有**一行**不合法（外部改动、或将来 transport 取值改了名），
        整个管理页就白屏 —— 用户连"哪一行坏了"都看不到；
      · 静默丢 ⇒ 用户以为这台 Server 凭空消失，而它其实还在库里。
    所以坏行**不参与连接与授权**（默认拒绝），但必须被如实列出来。
    """
    rows = _view(_owner(owner_id)).query(
        f"SELECT {_COLS_SQL} FROM {TABLE} WHERE {{owner}} ORDER BY name ASC", {})
    good: list[ServerRecord] = []
    broken: list[dict[str, str]] = []
    for row in rows:
        try:
            good.append(_record(row))
        except Exception as exc:                               # noqa: BLE001
            data = _as_dict(row)
            broken.append({
                "server_id": str(data.get("id") or ""),
                "name": str(data.get("name") or ""),
                "reason": f"{type(exc).__name__}: {exc}"[:200],
            })
    return good, broken


def list_servers(owner_id: str | None = None) -> list[ServerRecord]:
    """当前归属下的**可用** Server（按名字排序，稳定可测）。

    坏行见 :func:`scan_servers`（管理页要显示它们，运行时则一律跳过）。
    """
    return scan_servers(owner_id)[0]


def get_server(server_id: str, owner_id: str | None = None) -> ServerRecord:
    """按 id 取（**归属不符即当作不存在**，不泄露"别人有这么一台"）。"""
    sid = (server_id or "").strip()
    if not sid:
        raise ServerNotFound("缺少 server_id")
    view = _view(_owner(owner_id))
    row = view.one(f"SELECT {_COLS_SQL} FROM {TABLE} WHERE {{owner}} AND id = :id",
                   {"id": sid})
    if row is None:
        raise ServerNotFound(f"找不到 MCP Server：{sid}")
    return _record(row)


def find_by_name(name: str, owner_id: str | None = None) -> ServerRecord | None:
    """按名字取（找不到返回 ``None``；同名唯一由 ``UNIQUE(owner_id, name)`` 保证）。"""
    key = (name or "").strip()
    if not key:
        return None
    view = _view(_owner(owner_id))
    row = view.one(f"SELECT {_COLS_SQL} FROM {TABLE} WHERE {{owner}} AND name = :n",
                   {"n": key})
    return _record(row) if row is not None else None


def revision(owner_id: str | None = None) -> str:
    """配置/授权的**变更令牌**（供运行时判断"要不要重新同步"）。

    由 ``(条数, 最新 updated_at)`` 派生：新建/删除改条数，任何配置或授权
    变更都经 :func:`_touch` 推进 ``updated_at``（毫秒精度）。
    ⚠️ :func:`record_sync` **刻意不动** ``updated_at`` —— 同步结果不是配置
    变更；若动了这里，每次同步都会推进令牌，下一次判断又要求同步（自我触发的死循环）。
    """
    try:
        view = _view(_owner(owner_id))
        row = view.one(f"SELECT COUNT(*), MAX(updated_at) "
                       f"FROM {TABLE} WHERE {{owner}}", {})
    except Exception:                                          # noqa: BLE001
        return ""
    if row is None:
        return "0"
    count, latest = tuple(row)[:2]
    return f"{int(count or 0)}|{latest or ''}"


# =====================================================================
# 写（连接配置）
# =====================================================================
def _touch(view, server_id: str, extra_sql: str = "",
           params: dict | None = None) -> int:
    """推进 ``updated_at`` 并把 ``extra_sql`` 一并写入（**配置写路径唯一入口**）。"""
    sql = (f"UPDATE {TABLE} SET updated_at = :now{extra_sql} "
           f"WHERE {{owner}} AND id = :id")
    payload = dict(params or {})
    payload.update({"now": _now_iso(), "id": server_id})
    return view.execute(sql, payload)


def save_server(cfg: McpServerConfig, *, server_id: str = "",
                owner_id: str | None = None) -> ServerRecord:
    """新建或更新一台 Server 的**连接配置**。

    ``server_id`` 为空 = 新建：
      · 生成 UUID 主键；
      · ``enabled`` 强制 ``False``、``allow_tools`` 强制空 —— **新建即关闭**，
        授权必须由用户经授权入口显式给出（见模块头注口径 1/2）；
      · 凭据经 :mod:`app.mcp.secrets` 存配置存储，库里只留表头名。

    非空 = 更新：只改"怎么连"（地址/传输/超时/命令/凭据），
    ``enabled`` 与 ``allow_tools`` **原样保留** —— 授权变更一律走授权入口，
    否则改个地址就能悄悄改授权，审计就失去意义。

    名字与**别的** Server 重名时抛 :class:`~app.mcp.errors.McpConfigError`
    （不把 sqlite 的原始异常 —— 那句英文里带着表名列名 —— 抛给界面）。
    """
    owner = _owner(owner_id)
    view = _view(owner)
    cfg.validate()
    headers = secrets.validate_headers(cfg.headers)
    names = sorted(headers)

    if not server_id:
        sid = uuid.uuid4().hex
        secrets.save(sid, headers)
        try:
            view.insert_owned(TABLE, {
                "id": sid,
                "owner_id": owner,
                "name": cfg.name,
                "url": cfg.url,
                "transport": cfg.transport,
                "command": cfg.command,
                "args_json": _dumps(list(cfg.args)),
                "enabled": 0,                       # 新建即关闭（**不可**由入参覆盖）
                "allow_tools_json": _dumps([]),     # 默认拒绝：一个都不授权
                "header_names_json": _dumps(names),
                "has_secrets": 1 if names else 0,
                "connect_timeout": float(cfg.connect_timeout),
                "read_timeout": float(cfg.read_timeout),
                "created_at": _now_iso(),
                "updated_at": _now_iso(),
                "last_sync_at": None,
                "last_ok": None,
                "last_error": "",
            })
        except sqlite3.IntegrityError as exc:
            # 同名由 UNIQUE(owner_id, name) 拦下。**转成可读 ValueError**：
            # 原始异常是英文的 "UNIQUE constraint failed: mcp_servers.owner_id,
            # mcp_servers.name"，直接冒到界面上用户看不懂，还会把表名列名漏出去。
            secrets.clear(sid)                      # 落库失败 → 别留孤儿凭据
            raise McpConfigError(f"已存在同名的 MCP Server：{cfg.name!r}") from exc
        except Exception:
            secrets.clear(sid)                      # 落库失败 → 别留孤儿凭据
            raise
        audit(owner, A_CREATE, server_id=sid, server_name=cfg.name,
              detail={"url": cfg.url, "transport": cfg.transport,
                      "header_names": names, "enabled": False, "allow_tools": []})
        return get_server(sid, owner)

    sid = server_id.strip()
    current = get_server(sid, owner)                # 归属校验在这里
    conflict = find_by_name(cfg.name, owner)
    if conflict is not None and conflict.server_id != sid:
        raise McpConfigError(f"已存在同名的 MCP Server：{cfg.name!r}")
    secrets.save(sid, headers)
    _touch(view, sid,
           ", name = :name, url = :url, transport = :transport, command = :command,"
           " args_json = :args, header_names_json = :hnames, has_secrets = :hasec,"
           " connect_timeout = :ct, read_timeout = :rt",
           {"name": cfg.name, "url": cfg.url, "transport": cfg.transport,
            "command": cfg.command, "args": _dumps(list(cfg.args)),
            "hnames": _dumps(names), "hasec": 1 if names else 0,
            "ct": float(cfg.connect_timeout), "rt": float(cfg.read_timeout)})
    audit(owner, A_UPDATE, server_id=sid, server_name=cfg.name,
          detail={"before": {"name": current.name, "url": current.config.url},
                  "after": {"name": cfg.name, "url": cfg.url,
                            "header_names": names}})
    return get_server(sid, owner)


def delete_server(server_id: str, owner_id: str | None = None) -> bool:
    """删除 Server（**连带清掉凭据**；已登记的工具由运行时随后撤回）。

    归属不符的 id ⇒ :class:`ServerNotFound`（与 :func:`get_server` 同一口径：
    "当作不存在"，而不是"存在但不许删" —— 后者等于确认了别人有这么一台）。
    真删掉返回 ``True``。
    """
    owner = _owner(owner_id)
    rec = get_server(server_id, owner)
    view = _view(owner)
    affected = view.execute(f"DELETE FROM {TABLE} WHERE {{owner}} AND id = :id",
                            {"id": rec.server_id})
    secrets.clear(rec.server_id)
    if affected:
        audit(owner, A_DELETE, server_id=rec.server_id, server_name=rec.name,
              detail={"enabled": rec.enabled, "allow_tools": list(rec.allow_tools)})
    return bool(affected)


def record_sync(server_id: str, *, ok: bool, error: str = "",
                owner_id: str | None = None) -> None:
    """记下**最近一次同步**的如实结果（供界面显示）。

    ⚠️ **不动** ``updated_at``（见 :func:`revision` 的说明）。
    ⚠️ 记进 ``last_error`` 的文本已过 :func:`secrets.redact_text` 兜底：
    远端可能把收到的 ``Authorization`` 回显进错误信息里。
    """
    owner = _owner(owner_id)
    try:
        safe = secrets.redact_text(error, server_id)[:500]
        _view(owner).execute(
            f"UPDATE {TABLE} SET last_sync_at = :at, last_ok = :ok, last_error = :err "
            f"WHERE {{owner}} AND id = :id",
            {"at": _now_iso(), "ok": 1 if ok else 0, "err": safe, "id": server_id})
    except Exception:                                          # noqa: BLE001
        return


# =====================================================================
# 写（授权：每条都留审计痕）
# =====================================================================
def set_enabled(server_id: str, enabled: bool,
                owner_id: str | None = None) -> ServerRecord:
    """Server 级授权（启停）。停用即"这台不参与连接与调用"。"""
    owner = _owner(owner_id)
    rec = get_server(server_id, owner)
    want = bool(enabled)
    if rec.enabled != want:
        _touch(_view(owner), rec.server_id, ", enabled = :v",
               {"v": 1 if want else 0})
        audit(owner, A_ENABLE if want else A_DISABLE, server_id=rec.server_id,
              server_name=rec.name,
              detail={"enabled": want, "allow_tools": list(rec.allow_tools)})
    return get_server(rec.server_id, owner)


def _clean_tool_names(names: list[str] | tuple[str, ...]) -> list[str]:
    """规范化工具名列表：逐个校验合法性、去重、保序。"""
    cleaned: list[str] = []
    for raw in names:
        name = check_segment("工具", raw)
        if name not in cleaned:
            cleaned.append(name)
    return cleaned


def _write_allow_tools(owner: str, rec: ServerRecord,
                       cleaned: list[str]) -> None:
    """把工具白名单**写进库**（不记审计 —— 审计由各入口按自己的动作名记）。

    为什么把"写"和"记账"拆开：三个入口（整体替换 / 单授 / 单撤）的**效果**都是
    改这一列，但审计动作名必须**各不相同**。早先的实现让 ``grant_tool`` 直接
    复用 ``set_allow_tools``，结果撤销/授权在审计里全成了 ``set_allow_tools``，
    事后核对时根本分不出"谁单独授了 echo"。这里改成"一次写、各自记账"。
    """
    _touch(_view(owner), rec.server_id, ", allow_tools_json = :v",
           {"v": _dumps(cleaned)})


def set_allow_tools(server_id: str, names: list[str] | tuple[str, ...],
                    owner_id: str | None = None) -> ServerRecord:
    """整体替换工具级白名单（去重、保序、逐个校验名字合法性）。

    :func:`grant_tool` / :func:`revoke_tool` 的**批量**版本：一次性把界面上的
    多选框结果落库，审计记一条 ``set_allow_tools``（前后对照）。
    """
    owner = _owner(owner_id)
    rec = get_server(server_id, owner)
    cleaned = _clean_tool_names(names)
    before = list(rec.allow_tools)
    if before != cleaned:
        _write_allow_tools(owner, rec, cleaned)
        audit(owner, A_SET_TOOLS, server_id=rec.server_id, server_name=rec.name,
              detail={"before": before, "after": cleaned})
    return get_server(rec.server_id, owner)


def grant_tool(server_id: str, remote_name: str,
               owner_id: str | None = None) -> ServerRecord:
    """授权**一个**远端工具（已授权则原样返回，不重复记账）。"""
    owner = _owner(owner_id)
    rec = get_server(server_id, owner)
    name = check_segment("工具", remote_name)
    if name in rec.allow_tools:
        return rec
    cleaned = [*rec.allow_tools, name]
    _write_allow_tools(owner, rec, cleaned)
    audit(owner, A_GRANT, server_id=rec.server_id, server_name=rec.name,
          detail={"tool": name, "allow_tools": cleaned})
    return get_server(rec.server_id, owner)


def revoke_tool(server_id: str, remote_name: str,
                owner_id: str | None = None) -> ServerRecord:
    """撤销**一个**远端工具的授权（撤销后模型侧立即不可调用）。

    未授权的名字原样返回（不抛错、不记账）：界面上的"撤销"按钮可能因为
    列表刷新时差被点到已经撤过的项，那不是错误。
    """
    owner = _owner(owner_id)
    rec = get_server(server_id, owner)
    name = (remote_name or "").strip()
    if name not in rec.allow_tools:
        return rec
    cleaned = [n for n in rec.allow_tools if n != name]
    _write_allow_tools(owner, rec, cleaned)
    audit(owner, A_REVOKE, server_id=rec.server_id, server_name=rec.name,
          detail={"tool": name, "remaining": cleaned})
    return get_server(rec.server_id, owner)
