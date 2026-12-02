"""MCP 工具发现：``tools/list`` → **已校验**的内部统一工具描述（阶段 3B）。

本模块只做一件事：把**远端说的**工具列表，变成**我们信得过的**工具描述。
不碰登记表、不碰授权、不碰连接 —— 那三件事分别归 registry / servers / manager。

"远端说的"为什么不能直接用
--------------------------
MCP Server 是外部输入。它的 ``tools/list`` 里可能混着：缺名字的条目、
自相矛盾的 ``inputSchema``（``required`` 指向不存在的属性）、通道接受不了的
参数类型、几万个参数、重复的工具名。这些若直接进登记表，后果不是"报个错"
那么轻——**模型会按一份错误的契约去调用工具**，而错误契约比没有工具更坏。

因此这里的口径是：**逐项校验，不合格的**整条跳过并**记录原因**（绝不静默），
只要有任何一项让整份列表**不完整**（分页超限），就**整份拒绝**，不登记半个花名册。

⚠️ 本模块**不做授权判断**：授权是 :class:`app.mcp.servers.McpServerConfig`
的事，由 :class:`app.mcp.registry.McpToolRegistry` 在登记前过滤。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable

from app.mcp.client import McpSession
from app.mcp.errors import McpError, error_text
from app.mcp.names import McpToolNameError, local_tool_name

#: 分页安全上限。**不是性能旋钮**：它防的是"远端用 nextCursor 把我们拖死"。
#: 触顶即视为列表**不完整** ⇒ 整份拒绝（见 :func:`discover_tools`）。
MAX_PAGES = 20

#: 单个工具的参数个数上限（超了整条跳过）。防"远端塞 5000 个参数进提示词"。
MAX_PARAMS = 50

#: 描述长度上限（超出即**截断并在描述里标注**，不静默）。
MAX_TOOL_DESC = 500
MAX_PARAM_DESC = 200

#: ``inputSchema`` 里我们认得的 JSON Schema 类型。
SUPPORTED_TYPES = ("string", "number", "integer", "boolean", "array", "object")

#: 契约类型 → 判定函数。**全项目唯一一处**类型判定（发现阶段校验 ``enum``、
#: 调用阶段校验实参，用的必须是同一套口径，否则"登记的契约"与"执行时的校验"
#: 会悄悄分叉 —— 那正是"模型按一份错误契约调用工具"的成因）。
#:
#: ``bool`` 必须在 ``int`` 之前排除：Python 里 ``True`` 也是 ``int``，
#: 少了 ``not isinstance(v, bool)``，``a=True`` 会被当成合法的整数参数。
TYPE_CHECKS: dict[str, Callable[[Any], bool]] = {
    "string": lambda v: isinstance(v, str),
    "boolean": lambda v: isinstance(v, bool),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "array": lambda v: isinstance(v, list),
    "object": lambda v: isinstance(v, dict),
}

_WS_RE = re.compile(r"\s+")


@dataclass(frozen=True)
class McpToolSpec:
    """**已校验**的 MCP 工具描述（内部统一格式，与 native 同形状）。"""

    server: str
    remote_name: str
    local_name: str
    description: str
    #: 参数契约，形状同 ``TOOL_SPECS[x]["params"]``：
    #: ``{名: {type, desc, required}}``，远端声明了取值域时**多一个** ``enum``
    #: （见 :func:`translate_input_schema`）。调用侧的参数校验只认这份契约。
    params: dict[str, dict[str, Any]] = field(default_factory=dict)
    #: 风险分级：远端工具天然是"对外发起调用"，一律 ``net``（保守取值）。
    risk: str = "net"
    #: 描述被截断过（**必须能被看见**，否则等于"远端说了一大堆我们只传了一小截"）。
    desc_truncated: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "server": self.server,
            "remote_name": self.remote_name,
            "local_name": self.local_name,
            "description": self.description,
            "params": {k: dict(v) for k, v in self.params.items()},
            "risk": self.risk,
            "desc_truncated": self.desc_truncated,
        }


@dataclass
class DiscoveryResult:
    """一次发现的**如实**结果（含被跳过的条目与原因，便于界面/诊断）。"""

    server: str
    tools: tuple[McpToolSpec, ...] = ()
    #: 被跳过的条目：``{"name": str, "reason": str}``。
    skipped: tuple[dict[str, str], ...] = ()
    pages: int = 0
    ok: bool = True
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "server": self.server,
            "ok": self.ok,
            "error": self.error,
            "pages": self.pages,
            "tools": [t.to_dict() for t in self.tools],
            "skipped": [dict(s) for s in self.skipped],
        }


# ---------------------------------------------------------------------------
def _error_text(exc: Exception) -> str:
    """把异常转成**原因可见**的文本（错误码 + 远端原文）。

    为什么非要把属性塞进文本：``McpProtocolError`` 把 ``code`` 与 ``remote_message``
    存成属性，而属性在跨层传递（发现 → 同步 → 界面/日志）时**极易丢掉**，最后只剩
    一句"工具发现失败"。错误码是唯一可操作的信息（``-32601`` = 对端不支持，
    ``-32603`` = 对端内部错），远端原文则是排查时唯一的现场证据 —— 所以在这一层就
    把它们拼进文本，让"如实上报"不依赖调用方记得去读属性。
    """
    return error_text(exc)


def _clean_text(value: object, limit: int) -> tuple[str, bool]:
    """折叠空白并按上限截断，返回 ``(文本, 是否截断)``。

    为什么"截断 + 标注"而不是"超限就跳过"：描述只是给人/模型看的说明，
    截断它不会让调用**投错对象**（参数契约才是投错对象的源头，那里超限即跳过）。
    但截断必须**看得见** —— 静默截断会让人以为远端只写了这么点。
    """
    text = _WS_RE.sub(" ", str(value or "")).strip()
    if len(text) <= limit:
        return text, False
    return text[:limit].rstrip() + f"…（原描述 {len(text)} 字符，已截断）", True


def _resolve_type(prop: dict[str, Any]) -> str | None:
    """把一个 JSON Schema 属性映射成本项目认的类型；不支持即返回 ``None``。

    两种常见写法都接受（否则会把大量正常 Server 挡在门外）：
      · ``"type": "string"``；
      · ``"type": ["string", "null"]``（可空）⇒ 取第一个非 ``null`` 的。
    """
    raw = prop.get("type")
    if raw is None:
        return "string"          # 与 native `_build_params` 的缺省口径一致
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, str) and item != "null":
                return item if item in SUPPORTED_TYPES else None
        return None
    return raw if isinstance(raw, str) and raw in SUPPORTED_TYPES else None


def _resolve_enum(pname: str, ptype: str, raw: object) -> tuple[list[Any] | None, str]:
    """把 JSON Schema 的 ``enum`` 收进契约；不合法返回 ``(None, 原因)``。

    为什么值得收：取值范围是**契约的一部分**。远端写着 ``enum: ["daily","weekly"]``
    而我们丢掉它，模型就可能传 ``"hourly"`` —— 一次注定失败的外部调用，还白白
    惊动了对端。丢掉它等于把"能不能调对"全押在模型的自觉上。

    为什么不引入完整 JSON Schema 校验器：那是一个大依赖（且规范远比这里需要的宽），
    与"零新依赖 + 最小实现"的阶段纪律冲突。因此**只收能自证一致的部分**：
    ``enum`` 必须是非空数组，且每个取值都符合它自己声明的类型 —— 自相矛盾的
    契约（``{"type": "integer", "enum": ["a"]}``）当场拒绝，不登记半个坏工具。
    """
    if not isinstance(raw, list) or not raw:
        return None, f"参数 `{pname}` 的 enum 必须是非空数组"
    checker = TYPE_CHECKS.get(ptype)
    if checker is None:                                # pragma: no cover - 类型已先校验
        return None, f"参数 `{pname}` 的类型 {ptype!r} 无法校验 enum"
    bad = [v for v in raw if not checker(v)]
    if bad:
        return None, (f"参数 `{pname}` 的 enum 取值与声明类型 {ptype} 不符："
                      f"{bad[:3]!r}")
    return list(raw), ""


def translate_input_schema(schema: object) -> tuple[dict[str, dict[str, Any]] | None, str]:
    """MCP ``inputSchema`` → 内部参数契约；不合法返回 ``(None, 原因)``。

    为什么返回"原因"而不是抛异常：不合格是**常态**（外部输入），调用方需要
    逐条记录"这个工具为什么没进来"，而不是让一台 Server 的一个坏工具把整次
    发现打挂。
    """
    if schema is None:
        return {}, ""                      # 缺省 = 无参数（不是错误）
    if not isinstance(schema, dict):
        return None, f"inputSchema 必须是对象，收到 {type(schema).__name__}"
    stype = schema.get("type")
    if stype not in (None, "object"):
        return None, f"inputSchema.type 必须是 object，收到 {stype!r}"
    properties = schema.get("properties")
    if properties is None:
        properties = {}
    if not isinstance(properties, dict):
        return None, f"inputSchema.properties 必须是对象，收到 {type(properties).__name__}"
    if len(properties) > MAX_PARAMS:
        return None, f"参数个数 {len(properties)} 超过上限 {MAX_PARAMS}"

    required_raw = schema.get("required")
    if required_raw is None:
        required: list[str] = []
    elif isinstance(required_raw, list) and all(isinstance(x, str) for x in required_raw):
        required = list(required_raw)
    else:
        return None, "inputSchema.required 必须是字符串数组"

    # `required` 指向不存在的属性 = 契约自相矛盾（与 `assert_registry_consistent`
    # 的 ④ 同一条纪律：宁可现在拒，也不要等模型调用时才发现）。
    dangling = [r for r in required if r not in properties]
    if dangling:
        return None, f"required 指向不存在的参数：{sorted(dangling)}"

    params: dict[str, dict[str, Any]] = {}
    for pname, prop in properties.items():
        if not isinstance(pname, str) or not pname.strip():
            return None, f"参数名不合法：{pname!r}"
        if not isinstance(prop, dict):
            return None, f"参数 `{pname}` 的定义必须是对象"
        ptype = _resolve_type(prop)
        if ptype is None:
            return None, f"参数 `{pname}` 的类型不受支持：{prop.get('type')!r}"
        desc, _ = _clean_text(prop.get("description"), MAX_PARAM_DESC)
        entry: dict[str, Any] = {"type": ptype, "desc": desc,
                                 "required": pname in required}
        if prop.get("enum") is not None:
            # 只在远端**真的**声明了取值域时才多这一个键：契约形状对既有工具
            # 逐字段不变（native 与绝大多数 MCP 工具的参数契约一个字节都没动）。
            values, why = _resolve_enum(pname, ptype, prop.get("enum"))
            if values is None:
                return None, why
            entry["enum"] = values
        params[pname] = entry
    return params, ""


def _validate_item(server: str, item: object) -> tuple[McpToolSpec | None, str, str]:
    """校验一条工具：返回 ``(描述, 名字, 跳过原因)``（三者中恰好一个有意义）。"""
    if not isinstance(item, dict):
        return None, "", f"工具条目必须是对象，收到 {type(item).__name__}"
    raw_name = item.get("name")
    if not isinstance(raw_name, str) or not raw_name.strip():
        return None, "", f"工具缺 name 或 name 非字符串：{raw_name!r}"
    name = raw_name.strip()

    try:
        local = local_tool_name(server, name)
    except McpToolNameError as exc:
        return None, name, str(exc)

    params, why = translate_input_schema(item.get("inputSchema"))
    if params is None:
        return None, name, why

    desc, truncated = _clean_text(item.get("description"), MAX_TOOL_DESC)
    if not desc:
        # ⚠️ 这不是"挑剔"：`tool_schemas()` 的口径是"没描述 = 尚未准备好暴露"，
        # 于是缺描述的工具登记了也**永远不会**被模型看见。与其留下一个
        # "在登记表里、却谁也看不见"的幽灵工具，不如现在就**明确拒收**。
        return None, name, "缺 description（无描述的工具无法暴露给模型）"

    return (McpToolSpec(server=server, remote_name=name, local_name=local,
                        description=desc, params=params, desc_truncated=truncated),
            name, "")


def discover_tools(session: McpSession, *, max_pages: int = MAX_PAGES) -> DiscoveryResult:
    """拉取并校验该会话所属 Server 的**完整**工具列表（自动翻页）。

    "完整"是硬要求：只拿到第一页就登记，会让模型以为"这台 Server 就这么几个
    工具"，进而把"没这个工具"当成"不存在这种能力"。因此：
      · 有 ``nextCursor`` 就继续拉；
      · 页数触顶 ⇒ ``ok=False`` 且 **不返回任何工具**（宁可什么都没有，
        也不要一份看起来完整、其实缺一半的花名册）。
    """
    server = session.name
    specs: list[McpToolSpec] = []
    skipped: list[dict[str, str]] = []
    seen: set[str] = set()
    cursor: str | None = None
    pages = 0

    while True:
        params: dict[str, Any] = {"cursor": cursor} if cursor else {}
        try:
            result = session.call("tools/list", params)
        except McpError as exc:                      # 含超时 / 协议错 / 连接错
            return DiscoveryResult(server=server, skipped=tuple(skipped),
                                   pages=pages, ok=False, error=_error_text(exc))
        pages += 1
        if not isinstance(result, dict):
            return DiscoveryResult(server=server, skipped=tuple(skipped), pages=pages,
                                   ok=False, error="tools/list 的 result 必须是对象")
        raw_tools = result.get("tools")
        if raw_tools is None:
            return DiscoveryResult(server=server, skipped=tuple(skipped), pages=pages,
                                   ok=False, error="tools/list 响应缺少 tools 字段")
        if not isinstance(raw_tools, list):
            return DiscoveryResult(
                server=server, skipped=tuple(skipped), pages=pages, ok=False,
                error=f"tools 必须是数组，收到 {type(raw_tools).__name__}")

        for item in raw_tools:
            spec, name, why = _validate_item(server, item)
            if spec is None:
                skipped.append({"name": name or "?", "reason": why})
                continue
            if spec.remote_name in seen:
                # 同名重复：**保留首条并记录**，绝不静默覆盖（覆盖会让"调用哪个"
                # 取决于响应顺序，那是随机的）。
                skipped.append({"name": spec.remote_name,
                                "reason": "本次列表内重复出现（保留首条）"})
                continue
            seen.add(spec.remote_name)
            specs.append(spec)

        next_cursor = result.get("nextCursor")
        if next_cursor in (None, ""):
            break
        if not isinstance(next_cursor, str):
            return DiscoveryResult(server=server, skipped=tuple(skipped), pages=pages,
                                   ok=False, error="nextCursor 必须是字符串")
        if pages >= max_pages:
            return DiscoveryResult(
                server=server, skipped=tuple(skipped), pages=pages, ok=False,
                error=(f"分页超过上限 {max_pages} 页，工具列表**不完整**，"
                       "已拒绝登记（宁可什么都不登记，也不要半份花名册）"))
        cursor = next_cursor

    return DiscoveryResult(server=server, tools=tuple(specs), skipped=tuple(skipped),
                           pages=pages, ok=True)
