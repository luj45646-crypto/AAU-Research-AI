"""Skill 元数据、启停、正文按需加载与**目录导入**（阶段 2B / 2b）。

一句话：Skill 就是"一段可启用的工作说明"，**新建即关闭**，用户手动开启后才
可能进提示词。本模块只负责**读/写 `skills` 表**与**解析 `skills/` 目录**，
**不做执行、不注册工具**。

2b 新增能力
-----------
· **带工具的 Skill**：Skill 可携带若干 :class:`ToolBinding`（`tool/when/how/result`），
  只进入**提示词文本**，**不**调用 `register_tool()`、**不**改 `TOOL_REGISTRY`；
  "声明某个工具" ≠ "获得该工具的权限"，工具调用仍走 `_exec_step` 的校验与授权。
· **`skills/` 目录导入**：`<根>/skills/<目录名>/SKILL.md`（最简 front matter，
  **不引 YAML**）→ 校验 → 入 `skills` 表；导入**不等于启用**（默认关闭）。

边界（《阶段0-C》1.2 + 《阶段2-最小实施方案》§十、§十二）
------------------------------------------------
· **`has_scripts=True` 一律拒载**：既不可启用，也不进 :func:`discover`，正文也
  取不到（R1：禁止第三方脚本）。目录导入时"存在 `scripts/` 或可执行文件"即置位。
· **归属只能由服务端决定**（§8.3）：读走 `scoped(owner)`，写走 `insert_owned()`
  与 `scoped(owner).execute(...)`。外部传进来的 `owner_id` 只是"被校验的上报值"，
  一律先过 :func:`identity.assert_owner`，不一致即 `PermissionError`。
· 只标准库 + 既有 `persistence` / `identity` / `store` / `parser` / `safe_paths`，
  **不新增任何第三方依赖**。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Iterable, Sequence

import config
import identity
import parser
import persistence
import store
from app.utils.safe_paths import safe_join, split_safe_segments

#: 技能名上限（超长名字进常驻清单会把预算挤光，属输入错误而非运行期问题）。
MAX_NAME_CHARS = 64
#: 常驻描述上限：契约规定 description 是"**仅一行**"的常驻提示词。
MAX_DESC_CHARS = 200
#: 正文上限：防止一行 10 万字的"技能"把库与预算同时撑爆。
MAX_BODY_CHARS = 20_000
#: 单个触发词的最短长度：单字触发词（如"表"）会在任何任务上命中，等于常开。
MIN_TRIGGER_CHARS = 2

#: 默认的导入目录名（项目根下）。可用环境变量 `AHAU_SKILLS_DIR` 覆盖（测试隔离用）。
SKILLS_DIRNAME = "skills"
#: 每个技能目录的入口文件名。
SKILL_ENTRY = "SKILL.md"
#: 判定"带脚本"的扩展名（目录里出现任一即 `has_scripts=1`，R1 拒载）。
_SCRIPT_SUFFIXES = (".py", ".sh", ".ps1", ".bat", ".cmd", ".exe", ".js", ".rb", ".pl")
#: 判定"带脚本"的子目录名。
_SCRIPT_DIRNAME = "scripts"

#: 显式列名（**不用 `SELECT *`**：列顺序是这里的契约，加列时逼着改这一行）。
_COLUMNS = ("id, owner_id, name, version, description, triggers_json, "
            "source, enabled, has_scripts, tools_json, origin")


class SkillNotFound(LookupError):
    """按 id 找不到（或不属于当前归属）的 Skill。

    为什么与 :class:`PermissionError` 分开：**找不到**与**不许动**是两回事，
    界面文案与测试断言都不一样；混成一个异常会让"归属隔离生效"这件事无法举证。
    """


class SkillImportError(ValueError):
    """目录导入时"这份内容不是合法 Skill"（与"找不到 / 不许动"是两回事）。

    为什么单独一个类型：导入报告要把"结构不合法"与"权限被拒"分开展示，
    混成一个异常会让"到底哪里不合法"没法在界面上说清楚。
    """


@dataclass(frozen=True)
class ToolBinding:
    """Skill 对**某个已登记 native 工具**的使用说明（2b）。

    ⚠️ 它只是**文本声明**：告诉模型"什么情况下用哪个工具、怎么用、怎么读结果"。
    它**不**登记工具、**不**授予权限 —— 模型仍按原协议发调用，仍过 `_exec_step`
    的参数校验 / 授权 / 结果体积与结构判定。"声明"与"授权"是两条线。
    """

    tool: str
    when: str = ""
    how: str = ""
    result: str = ""

    def to_dict(self) -> dict:
        return {"tool": self.tool, "when": self.when,
                "how": self.how, "result": self.result}


@dataclass(frozen=True)
class SkillMeta:
    """Skill 元数据（**不含正文**：正文只在 :func:`load_body` 按需取）。"""

    skill_id: str
    owner_id: str
    name: str
    version: str
    description: str
    triggers: tuple[str, ...]
    source: str
    enabled: bool
    has_scripts: bool
    tools: tuple[ToolBinding, ...] = ()
    origin: str = ""

    @property
    def refused(self) -> bool:
        """是否被拒载（带脚本）。界面据此显示"已拒载"而不是"已停用"。"""
        return self.has_scripts

    @property
    def tool_names(self) -> tuple[str, ...]:
        """声明的工具名（去重保序）—— 界面与提示词都用它，避免两处各造一份。"""
        out: list[str] = []
        for binding in self.tools:
            if binding.tool and binding.tool not in out:
                out.append(binding.tool)
        return tuple(out)


@dataclass
class ImportReport:
    """一次目录导入的结果（**如实记录四种结局**，不静默吞掉任何一条）。"""

    created: list[str] = field(default_factory=list)
    updated: list[str] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)
    rejected: list[tuple[str, str]] = field(default_factory=list)

    @property
    def total(self) -> int:
        return (len(self.created) + len(self.updated) + len(self.unchanged)
                + len(self.conflicts) + len(self.rejected))

    def to_dict(self) -> dict:
        return {"created": list(self.created), "updated": list(self.updated),
                "unchanged": list(self.unchanged), "conflicts": list(self.conflicts),
                "rejected": [{"name": n, "reason": r} for n, r in self.rejected]}


def native_tool_names() -> tuple[str, ...]:
    """已登记的 native 工具名（**单一来源**：`parser.TOOL_REGISTRY`）。

    为什么从这里取而不是抄一份常量：抄一份就会出现"Skill 声明了工具，而
    工具其实已经被改名/移除"的漂移 —— 那正是我们要在导入时就拦下的东西。
    """
    return tuple(name for name, entry in parser.TOOL_REGISTRY.items()
                 if entry.kind == "native")


# =====================================================================
# 内部工具
# =====================================================================

def _scoped(owner_id: str | None = None):
    """当前归属的范围化状态库（本模块**每个对外函数的第一行**）。

    为什么在工厂里顺手 `store.init_db()`：`skills` 表由 `store` 的 schema 建，
    而 `skills` 表的库路径又必须与 `store.db_path()` 同源（见
    `persistence.get_state_store` 的注释）。不初始化就会出现"库里没这张表"的
    假故障 —— 与 `store` 自己的口径保持一致：每个对外函数先保证表存在。
    """
    store.init_db()
    owner = identity.get_owner_id() if owner_id is None else identity.assert_owner(owner_id)
    return persistence.get_state_store().scoped(owner)


def _collapse(text: object) -> str:
    """把多行文本压成一行（**只折叠空白，不删字**）。

    常驻清单的每条是 ``- 名称：描述``，描述里带换行会把清单排版冲散。
    这里**不做截断**：超长内容由 `skill_runtime` 的预算整条跳过并如实上报，
    静默截断会留下"看起来完整其实残缺"的说明（同 §8.1 的口径）。
    """
    return " ".join(str(text or "").split())


def _triggers(raw: object) -> tuple[str, ...]:
    """解析 `triggers_json`：坏数据当空处理，绝不让一行脏数据炸掉整个清单。"""
    if isinstance(raw, str):
        try:
            loaded = json.loads(raw)
        except (ValueError, TypeError):
            return ()
    else:
        loaded = raw
    if not isinstance(loaded, (list, tuple)):
        return ()
    out: list[str] = []
    for item in loaded:
        text = str(item or "").strip()
        if text and text not in out:
            out.append(text)
    return tuple(out)


def _bindings(raw: object) -> tuple[ToolBinding, ...]:
    """解析 `tools_json`：坏数据当空处理，绝不让一行脏数据炸掉整条清单。"""
    if isinstance(raw, str):
        try:
            loaded = json.loads(raw)
        except (ValueError, TypeError):
            return ()
    else:
        loaded = raw
    if not isinstance(loaded, (list, tuple)):
        return ()
    out: list[ToolBinding] = []
    for item in loaded:
        if isinstance(item, ToolBinding):
            out.append(item)
            continue
        if not isinstance(item, dict):
            continue
        tool = _collapse(item.get("tool"))
        if not tool:
            continue
        out.append(ToolBinding(
            tool=tool,
            when=_collapse(item.get("when")),
            how=_collapse(item.get("how")),
            result=_collapse(item.get("result")),
        ))
    return tuple(out)


def _validate_bindings(items: object) -> tuple[ToolBinding, ...]:
    """写入 / 导入入口的校验：工具名必须是**已登记**的 native 工具。

    为什么在入口就拒、而不是"存下来等渲染时过滤"：Skill **不能发明工具**。
    存一个不存在的工具名，等于往提示词里塞一条"去调用某个并不存在的东西"的
    指令 —— 模型照做就是一次必然失败的调用。故宁可在这里明确报错。
    """
    allowed = set(native_tool_names())
    bindings = _bindings(items)
    for binding in bindings:
        if binding.tool not in allowed:
            raise ValueError(
                f"Skill 声明了未登记的工具：{binding.tool!r}"
                f"（可选：{sorted(allowed)}）")
    return bindings


def _content_hash(*, name: str, version: str, description: str, triggers,
                  body: str, tools) -> str:
    """内容指纹（**不是签名**）：只用于目录导入的重复识别。

    规范化：字段定序、数组去重排序、去首尾空白 —— 于是"改个换行/顺序"不会被
    误判成新内容，而"正文改一个字"一定变。（它不防篡改，也不防伪装；那要等
    阶段的签名/扫描，见 §12.6。）
    """
    payload = json.dumps({
        "name": _collapse(name),
        "version": _collapse(version) or "1.0",
        "description": _collapse(description),
        "triggers": sorted({str(t).strip() for t in triggers if str(t).strip()}),
        "body": str(body or "").strip(),
        "tools": [t.to_dict() if isinstance(t, ToolBinding) else dict(t)
                  for t in tools],
    }, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _meta(row: Sequence) -> SkillMeta:
    (sid, owner, name, version, desc, trig, source, enabled, has_scripts,
     tools_json, origin) = tuple(row)[:11]
    return SkillMeta(
        skill_id=str(sid or ""),
        owner_id=identity.normalize_owner(owner),
        name=_collapse(name),
        version=_collapse(version),
        description=_collapse(desc),
        triggers=_triggers(trig),
        source=_collapse(source) or "user",
        enabled=bool(enabled),
        has_scripts=bool(has_scripts),
        tools=_bindings(tools_json),
        origin=_collapse(origin),
    )


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


# =====================================================================
# 读侧
# =====================================================================

def list_skills(owner_id: str | None = None) -> list[SkillMeta]:
    """当前归属下的**全部** Skill（含未启用与被拒载的）。

    给设置页用：用户要能看见"我有这个东西，但它没启用 / 被拒载"，
    只列启用项会让人以为技能凭空消失。
    """
    rows = _scoped(owner_id).query(
        f"SELECT {_COLUMNS} FROM skills WHERE {{owner}} ORDER BY name")
    return [_meta(r) for r in rows]


def discover(owner_id: str | None = None) -> list[SkillMeta]:
    """**可注入**的 Skill：`enabled=1` 且 `has_scripts=0`。

    这是提示词侧唯一的取数口：拒载项在这里就被挡掉，运行时无需再判一次
    （判据单一，避免两处口径漂移）。
    """
    rows = _scoped(owner_id).query(
        f"SELECT {_COLUMNS} FROM skills WHERE {{owner}} "
        "AND enabled = 1 AND has_scripts = 0 ORDER BY name")
    return [_meta(r) for r in rows]


def load_body(skill_id: str, owner_id: str | None = None) -> str:
    """按需取正文。取不到（不存在 / 非本归属 / 被拒载）一律返回空串。

    契约签名是 ``load_body(skill_id)``；`owner_id` 是可选的上报值，
    传了就必须等于当前归属（否则 `PermissionError`），因此本函数
    **不可能**读出他人的正文：跨归属就是 `{owner}` 命中 0 行 → 空串。
    """
    row = _scoped(owner_id).one(
        f"SELECT body_text FROM skills WHERE {{owner}} AND id = :sid "
        "AND has_scripts = 0", {"sid": skill_id})
    return str(row[0] or "") if row else ""


def match(task: str, metas: Iterable[SkillMeta]) -> list[SkillMeta]:
    """关键词匹配：**不确定就返回空**。

    规则（刻意保守，两种错法的代价不对称）：
      · 任务里**直接写了技能名** → 一定命中（这是"显式指定优先"的落法）；
      · 否则要求触发词出现在任务文本里（不区分大小写），命中 1 个即算；
      · 长度 < `MIN_TRIGGER_CHARS` 的触发词**忽略**：单字触发词（"表""图"）
        在任何任务上都会命中，等于给提示词常开 3000 token 的正文；
      · 落空 / 文本为空 → `[]`（宁可漏注入，也不误注入）。

    ⚠️ 这是**关键词**而不是语义匹配：漏命中是保守的（技能没被用上），
    误命中是昂贵的（白烧预算）。所以宁可漏。
    """
    text = (task or "").lower()
    if not text.strip():
        return []
    hits: list[SkillMeta] = []
    for meta in metas:
        if not meta.enabled or meta.has_scripts:
            continue
        if meta.name and meta.name.lower() in text:
            hits.append(meta)
            continue
        for trigger in meta.triggers:
            if len(trigger) >= MIN_TRIGGER_CHARS and trigger.lower() in text:
                hits.append(meta)
                break
    return hits


# =====================================================================
# 写侧（一律经 assert_owner / insert_owned）
# =====================================================================

def _validate_content(name: str, description: str, body: str,
                      tools: object = ()) -> tuple[str, str, str, tuple[ToolBinding, ...]]:
    """名称 / 用途 / 正文 / 工具声明的公共校验（`create` 与目录导入共用一份）。

    为什么收成一份：两处各写一遍校验，迟早出现"文本框拦得住、目录导不进拦"的
    口径漂移 —— 而 `description` 与正文都是要进**系统提示词**的东西。
    """
    clean_name = _collapse(name)
    clean_desc = _collapse(description)
    clean_body = str(body or "").strip()
    if not clean_name:
        raise ValueError("技能名称不能为空")
    if len(clean_name) > MAX_NAME_CHARS:
        raise ValueError(f"技能名称过长（上限 {MAX_NAME_CHARS} 字）")
    if not clean_desc:
        raise ValueError("技能描述不能为空（它会进常驻提示词，模型靠它判断是否展开）")
    if len(clean_desc) > MAX_DESC_CHARS:
        raise ValueError(f"技能描述过长（上限 {MAX_DESC_CHARS} 字，常驻提示词只放一行）")
    if not clean_body:
        raise ValueError("技能正文不能为空")
    if len(clean_body) > MAX_BODY_CHARS:
        raise ValueError(f"技能正文过长（上限 {MAX_BODY_CHARS} 字）")
    return clean_name, clean_desc, clean_body, _validate_bindings(tools)


def _insert_skill(*, name: str, description: str, body: str,
                  triggers: Iterable[str], version: str, tools,
                  source: str, origin: str, has_scripts: bool,
                  owner_id: str | None = None) -> str:
    """落一行 Skill（**默认关闭**）。`create_user_skill` 与目录导入共用。

    校验调用方先做（本函数只负责写）；`has_scripts` 由导入路径传入，
    文本框路径恒为 `False`。
    """
    clean_triggers = [str(t or "").strip() for t in triggers]
    clean_triggers = [t for t in clean_triggers if t]
    bindings = _validate_bindings(tools)
    skill_id = "sk_" + uuid.uuid4().hex[:16]
    now = _now()
    digest = _content_hash(name=name, version=version, description=description,
                          triggers=clean_triggers, body=body, tools=bindings)
    try:
        _scoped(owner_id).insert_owned("skills", {
            "id": skill_id,
            "name": _collapse(name),
            "version": _collapse(version) or "1.0",
            "description": _collapse(description),
            "triggers_json": json.dumps(clean_triggers, ensure_ascii=False),
            "body_text": str(body or "").strip(),
            "source": _collapse(source) or "user",
            "enabled": 0,            # **新建即关闭**：与建表的 DEFAULT 0 同一个口径
            "has_scripts": 1 if has_scripts else 0,
            "tools_json": json.dumps([b.to_dict() for b in bindings],
                                     ensure_ascii=False),
            "content_hash": digest,
            "origin": _collapse(origin),
            "created_at": now,
            "updated_at": now,
        })
    except sqlite3.IntegrityError as exc:
        # UNIQUE(owner_id, name)：同名是**用户输入错误**，不是系统故障。
        raise ValueError(f"已存在同名技能：{_collapse(name)}") from exc
    return skill_id


def create_user_skill(name: str, description: str, *, body: str,
                      triggers: Iterable[str] = (), version: str = "1.0",
                      tools: Iterable = (), origin: str = "") -> str:
    """新建一个**未启用**的用户技能，返回 `skill_id`。

    校验在这里做而不是交给数据库：`description` 进的是**系统提示词**，
    空描述或 200 字以上的描述不是"数据问题"而是"提示词问题"，必须在入口拒掉。
    `tools` 是可选的工具使用声明（见 :class:`ToolBinding`）——**只进提示词文本**。
    """
    clean_name, clean_desc, clean_body, bindings = _validate_content(
        name, description, body, tools)
    return _insert_skill(name=clean_name, description=clean_desc, body=clean_body,
                         triggers=triggers, version=version, tools=bindings,
                         source="user", origin=origin, has_scripts=False)


def enable(owner_id: str | None, skill_id: str, on: bool = True) -> None:
    """启用 / 停用。带脚本的 Skill **拒绝启用**（`PermissionError`）。

    为什么"拒载"用 `PermissionError` 而不是"静默跳过"：静默会让用户以为
    开关坏了；这正是 R1 要的**显式拒绝**。
    """
    view = _scoped(owner_id)
    row = view.one("SELECT has_scripts FROM skills WHERE {owner} AND id = :sid",
                   {"sid": skill_id})
    if row is None:
        raise SkillNotFound(f"没有找到该 Skill（或不属于当前归属）：{skill_id}")
    if on and bool(row[0]):
        raise PermissionError(
            "该 Skill 含脚本（has_scripts=1），第一版一律拒载、禁止启用"
        )
    view.execute("UPDATE skills SET enabled = :on, updated_at = :now "
                 "WHERE {owner} AND id = :sid",
                 {"on": 1 if on else 0, "now": _now(), "sid": skill_id})


def delete_user_skill(skill_id: str, owner_id: str | None = None) -> int:
    """删除，返回**实际删除行数**（跨归属必然为 0：`{owner}` 命中不到）。"""
    return _scoped(owner_id).execute(
        "DELETE FROM skills WHERE {owner} AND id = :sid", {"sid": skill_id})


def seed_builtin_skill(name: str, description: str, *, body: str,
                       triggers: Iterable[str] = (), version: str = "1.0",
                       owner_id: str | None = None) -> str | None:
    """写入一条**内置**技能（`source="builtin"`，同样**默认不启用**）。

    为什么需要它：第一版没有 `skills/` 目录导入，内置技能只能这样登记；
    它们和用户技能一样要手动开启，**不会**因为"内置"就自动进提示词。
    已存在同名（本归属）时返回 `None`（幂等：重复点"导入内置"不会报错）。
    """
    owner = identity.get_owner_id() if owner_id is None else identity.assert_owner(owner_id)
    store.init_db()
    view = persistence.get_state_store().scoped(owner)
    exists = view.one("SELECT id FROM skills WHERE {owner} AND name = :name",
                      {"name": _collapse(name)})
    if exists:
        return None
    existing = create_user_skill(name, description, body=body,
                                 triggers=triggers, version=version)
    # 来源标记要如实：内置技能不是用户创建的，界面与提示词都要看得出区别。
    view.execute("UPDATE skills SET source = 'builtin' WHERE {owner} AND id = :sid",
                 {"sid": existing})
    return existing


def update_user_skill(skill_id: str, *, name: str | None = None,
                      description: str | None = None, body: str | None = None,
                      triggers: Iterable[str] | None = None,
                      version: str | None = None,
                      tools: Iterable | None = None,
                      owner_id: str | None = None) -> None:
    """改内容（**不改启用态**）。字段为 `None` 即不动。

    为什么单独留一个入口：改了正文却忘了重新评估预算是最常见的坑，
    故本函数的职责边界写死为"只动内容"，启停一律走 :func:`enable`。
    改了内容后**重算 `content_hash`**：否则"手工编辑过的技能"会继续带着
    旧指纹，再导入时被误判成"内容没变"（那是静默覆盖的前身）。
    """
    fields: dict[str, object] = {}
    if name is not None:
        clean = _collapse(name)
        if not clean or len(clean) > MAX_NAME_CHARS:
            raise ValueError(f"技能名称不合法（1~{MAX_NAME_CHARS} 字）")
        fields["name"] = clean
    if description is not None:
        clean_desc = _collapse(description)
        if not clean_desc or len(clean_desc) > MAX_DESC_CHARS:
            raise ValueError(f"技能描述不合法（1~{MAX_DESC_CHARS} 字，仅一行）")
        fields["description"] = clean_desc
    if body is not None:
        clean_body = str(body).strip()
        if not clean_body or len(clean_body) > MAX_BODY_CHARS:
            raise ValueError(f"技能正文不合法（1~{MAX_BODY_CHARS} 字）")
        fields["body_text"] = clean_body
    if triggers is not None:
        fields["triggers_json"] = json.dumps(
            [t for t in (str(x or "").strip() for x in triggers) if t],
            ensure_ascii=False)
    if tools is not None:
        fields["tools_json"] = json.dumps(
            [b.to_dict() for b in _validate_bindings(tools)], ensure_ascii=False)
    if version is not None:
        fields["version"] = _collapse(version) or "1.0"
    if not fields:
        return
    fields["updated_at"] = _now()
    assignments = ", ".join(f"{key} = :{key}" for key in fields)
    view = _scoped(owner_id)
    try:
        changed = view.execute(
            f"UPDATE skills SET {assignments} WHERE {{owner}} AND id = :sid",
            {**fields, "sid": skill_id})
    except sqlite3.IntegrityError as exc:
        raise ValueError("已存在同名技能") from exc
    if not changed:
        raise SkillNotFound(f"没有找到该 Skill（或不属于当前归属）：{skill_id}")
    # 逐列显式取（不用索引下标）：列顺序一改，下标版会静默算错指纹。
    row = view.one(
        "SELECT name, version, description, triggers_json, body_text, tools_json "
        "FROM skills WHERE {owner} AND id = :sid", {"sid": skill_id})
    if row:
        n, v, d, tj, bt, toolsj = tuple(row)[:6]
        digest = _content_hash(name=n or "", version=v or "",
                               description=d or "", triggers=_triggers(tj),
                               body=bt or "", tools=_bindings(toolsj))
        view.execute("UPDATE skills SET content_hash = :h "
                     "WHERE {owner} AND id = :sid", {"h": digest, "sid": skill_id})


# =====================================================================
# skills/ 目录导入（阶段 2b）
# =====================================================================

#: 单个 `SKILL.md` 的体积上限：超了直接拒，不把"任意大文件"读进内存。
_MAX_SKILL_FILE_BYTES = 200_000


def skills_root() -> Path:
    """约定的导入根目录：默认 `<项目根>/skills`。

    为什么留一个环境变量（`AHAU_SKILLS_DIR`）：测试要能造"合法 / 非法 / 带脚本"
    三类样例，不能往真项目根里塞脏数据。生产默认值不变。
    """
    override = os.environ.get("AHAU_SKILLS_DIR", "").strip()
    if override:
        return Path(override)
    return Path(config.project_root()) / SKILLS_DIRNAME


def _front_matter(text: str) -> tuple[dict[str, str], str]:
    """解析最简 front matter（**不引 YAML**）：`---` 包围的 `key: value`。

    返回 (元数据字典, 正文)。围栏缺失 / 未闭合即 :class:`SkillImportError` ——
    结构不合法的东西不该"当成没有元数据、正文照收"。
    """
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        raise SkillImportError(f"{SKILL_ENTRY} 必须以 `---` front matter 开头")
    meta: dict[str, str] = {}
    end: int | None = None
    for idx in range(1, len(lines)):
        raw = lines[idx]
        if raw.strip() == "---":
            end = idx
            break
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if ":" not in stripped:
            raise SkillImportError(
                f"front matter 第 {idx + 1} 行缺少 `key: value`：{raw!r}")
        key, _, value = stripped.partition(":")
        key = key.strip().lower()
        if not key:
            raise SkillImportError(f"front matter 第 {idx + 1} 行 key 为空")
        meta[key] = value.strip()
    if end is None:
        raise SkillImportError("front matter 未闭合（缺少结尾的 `---`）")
    return meta, "\n".join(lines[end + 1:]).strip()


def parse_skill_doc(text: str) -> dict:
    """把一份 `SKILL.md` 文本解析成**已校验**的字段（非法即 `SkillImportError`）。

    校验口径与文本框路径共用 :func:`_validate_content` —— 只有一份长度/必填规则，
    免得"界面拦得住、目录导得进"。
    """
    meta, body = _front_matter(text)
    name = meta.get("name", "").strip()
    description = meta.get("description", "").strip()
    if not name:
        raise SkillImportError("缺少必填字段 `name`")
    if not description:
        raise SkillImportError("缺少必填字段 `description`")
    version = meta.get("version", "").strip() or "1.0"
    triggers = [t.strip() for t in re.split(r"[,，]", meta.get("triggers", ""))
                if t.strip()]
    tools: object = ()
    raw_tools = meta.get("tools", "").strip()
    if raw_tools:
        try:
            loaded = json.loads(raw_tools)
        except (ValueError, TypeError) as exc:
            raise SkillImportError(f"`tools` 不是合法 JSON：{exc}") from exc
        if not isinstance(loaded, list):
            raise SkillImportError("`tools` 必须是 JSON 数组")
        for idx, item in enumerate(loaded):
            if not isinstance(item, dict) or not str(item.get("tool", "")).strip():
                raise SkillImportError(f"`tools[{idx}]` 必须是含非空 `tool` 的对象")
        tools = loaded
    if not body:
        raise SkillImportError("正文为空（front matter 之下必须有内容）")
    try:
        name, description, body, bindings = _validate_content(
            name, description, body, tools)
    except ValueError as exc:  # 含"声明了未登记的工具"
        raise SkillImportError(str(exc)) from exc
    return {"name": name, "version": version, "description": description,
            "triggers": triggers, "body": body,
            "tools": [b.to_dict() for b in bindings]}


def _has_scripts(directory: Path) -> bool:
    """目录里是否带脚本：有 `scripts/` 子目录，或任何可执行扩展名的文件。

    宁可误判（把 `x.py` 当脚本）也不放过：R1 的口径是"**存在即拒载**"。
    """
    for child in directory.rglob("*"):
        if child.is_dir() and child.name.lower() == _SCRIPT_DIRNAME:
            return True
        if child.is_file() and child.suffix.lower() in _SCRIPT_SUFFIXES:
            return True
    return False


def load_skill_dir(path: str | Path) -> dict:
    """校验并读取**一个**技能目录（非法即 `SkillImportError`，不落库）。

    路径逃逸的第一道闸：目录名必须是**安全单段**（经 `app.utils.safe_paths`，
    挡掉 `..` / 分隔符 / 盘符 / UNC / NUL）。
    """
    directory = Path(path)
    if not directory.is_dir():
        raise SkillImportError(f"不是目录：{directory}")
    dirname = directory.name
    try:
        segments = split_safe_segments(dirname)
    except ValueError as exc:
        raise SkillImportError(f"目录名不安全，拒绝导入：{dirname!r}（{exc}）") from exc
    if len(segments) != 1 or segments[0] != dirname:
        raise SkillImportError(f"目录名不是安全单段，拒绝导入：{dirname!r}")
    entry = directory / SKILL_ENTRY
    if not entry.is_file():
        raise SkillImportError(f"缺少入口文件 {SKILL_ENTRY}")
    try:
        if entry.stat().st_size > _MAX_SKILL_FILE_BYTES:
            raise SkillImportError(
                f"{SKILL_ENTRY} 过大（上限 {_MAX_SKILL_FILE_BYTES} 字节）")
        text = entry.read_text(encoding="utf-8")
    except OSError as exc:
        raise SkillImportError(f"读取 {SKILL_ENTRY} 失败：{exc}") from exc
    except UnicodeDecodeError as exc:
        raise SkillImportError(f"{SKILL_ENTRY} 不是 UTF-8 文本：{exc}") from exc
    doc = parse_skill_doc(text)
    doc["has_scripts"] = _has_scripts(directory)
    doc["origin"] = f"{SKILLS_DIRNAME}/{dirname}"
    return doc


def scan_skills_dir(root: str | Path | None = None) -> list[dict]:
    """扫描导入根目录（**只读，不落库**）。

    返回 `[{dir, doc}]`（可导入）或 `[{dir, error}]`（结构不合法 / 越界）。
    单个坏目录只记它自己，不连累其余目录 —— 一次导入要能"能进的进、不能进的
    说清为什么"。
    """
    base = Path(root) if root is not None else skills_root()
    if not base.is_dir():
        return []
    found: list[dict] = []
    for child in sorted(base.iterdir(), key=lambda p: p.name.lower()):
        if not child.is_dir() or child.name.startswith("."):
            continue
        try:
            safe_join(base, child.name)  # 越界即抛 ValueError
            doc = load_skill_dir(child)
        except (ValueError, SkillImportError) as exc:
            found.append({"dir": child.name, "error": str(exc)})
            continue
        found.append({"dir": child.name, "doc": doc})
    return found


def _overwrite_skill(view, skill_id: str, doc: dict, digest: str) -> None:
    """覆盖同名技能的内容，**保留 id 与启用态**。

    为什么保留启用态：启用/停用是**用户的意图**，导入只是一次内容更新，
    不该顺手把用户关掉的技能又打开（那会让"导入"变成隐式启用）。
    """
    view.execute(
        "UPDATE skills SET version = :version, description = :description, "
        "triggers_json = :triggers_json, body_text = :body_text, "
        "tools_json = :tools_json, has_scripts = :has_scripts, "
        "source = 'imported', origin = :origin, content_hash = :content_hash, "
        "updated_at = :updated_at WHERE {owner} AND id = :sid",
        {"version": doc["version"], "description": doc["description"],
         "triggers_json": json.dumps(doc["triggers"], ensure_ascii=False),
         "body_text": doc["body"],
         "tools_json": json.dumps(doc["tools"], ensure_ascii=False),
         "has_scripts": 1 if doc["has_scripts"] else 0,
         "origin": doc["origin"], "content_hash": digest,
         "updated_at": _now(), "sid": skill_id})


def _doc_digest(doc: dict) -> str:
    """一份已解析文档的内容指纹（与入库时同一口径）。"""
    return _content_hash(name=doc["name"], version=doc["version"],
                         description=doc["description"], triggers=doc["triggers"],
                         body=doc["body"], tools=doc["tools"])


def import_from_dir(root: str | Path | None = None, *, overwrite: bool = False,
                    owner_id: str | None = None) -> ImportReport:
    """把 `skills/` 下的技能导入**当前归属**（默认关闭、默认不覆盖）。

    四种结局如实记录（`created/updated/unchanged/conflicts/rejected`）；
    同名不同内容**默认只报冲突、不静默覆盖** —— 覆盖是不可逆的内容丢失，
    必须是显式选择（`overwrite=True`）。

    **同一批里多个目录声明同名技能**也一并处理：内容一致当一条；内容不一致
    整组记为冲突、**不动库**。否则"后扫到的目录覆盖先扫到的"，导入结果会
    取决于目录名的排序 —— 那是运气，不是规则。
    """
    report = ImportReport()
    view = _scoped(owner_id)
    groups: dict[str, list[dict]] = {}
    for item in scan_skills_dir(root):
        if "error" in item:
            report.rejected.append((item["dir"], item["error"]))
            continue
        groups.setdefault(item["doc"]["name"], []).append(item["doc"])
    for name, docs in groups.items():
        if len(docs) > 1 and len({_doc_digest(d) for d in docs}) > 1:
            report.conflicts.append(name)   # 同批同名且内容不一致 ⇒ 不猜，报冲突
            continue
        doc = docs[0]
        digest = _doc_digest(doc)
        row = view.one("SELECT id, content_hash FROM skills "
                       "WHERE {owner} AND name = :name", {"name": name})
        if row is None:
            _insert_skill(name=name, description=doc["description"],
                          body=doc["body"], triggers=doc["triggers"],
                          version=doc["version"], tools=doc["tools"],
                          source="imported", origin=doc["origin"],
                          has_scripts=doc["has_scripts"], owner_id=owner_id)
            report.created.append(name)
            continue
        existing_id = str(tuple(row)[0] or "")
        existing_hash = str(tuple(row)[1] or "")
        if existing_hash and existing_hash == digest:
            report.unchanged.append(name)
            continue
        if not overwrite:
            report.conflicts.append(name)
            continue
        _overwrite_skill(view, existing_id, doc, digest)
        report.updated.append(name)
    return report
