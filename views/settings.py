"""系统设置页：模型通道配置、科研审查口径说明、系统维护。

为什么独立成页
--------------
改造前「配置模型通道」是一个侧栏折叠面板，「科研审查口径」是另一个折叠区，
和上传控件、历史列表挤在同一条竖排里——使用者要找一个开关得先在
"一屏控件"里翻。本页把"系统级"的设置单独收拢：

    ① 模型通道（对话 + 嵌入）：状态总览与更换入口；
    ② 科研审查口径：ResearchGuard 到底查什么、可信度分级怎么算；
    ②b 技能（Skill）：启停、新建、正文预览（阶段 2B 新增的**真实设置项**）；
    ②c MCP Server：外部工具接入的启停、工具级授权、同步与审计（阶段 3D）；
    ③ 维护：数据落点、清空会话、重置；以及**部署与运行状态**（阶段 5 新增的
      只读诊断入口，见 :func:`_runtime_status_section`）。

⚠️ 独立「科研审查」页面入口已按要求取消，但**能力完整保留**：
它在这里被说明，其**结果**在科研助手页的任务结果、历史记录页
与导出报告里。
"""
from __future__ import annotations

import os
from html import escape
from pathlib import PurePath

import streamlit as st

import config
import credibility
import deploy
import identity
import persistence
import skill_manager
import skill_runtime
import store
import ui_nav
from app.mcp import server_store, service
from app.mcp.errors import McpConfigError
from onboarding import render_config_panel


def _pretty_path(raw: object, *, full: bool = False) -> str:
    """路径展示：默认**只留末两级**（如 ``…\\HuiResearch\\data``）。

    为什么默认遮盖完整路径：这一格会被截图、投屏、贴进答疑与 issue，而
    ``C:\\Users\\<本机用户名>\\…`` 里的用户名与目录结构属于与科研无关的隐私。
    需要自查时再打开「显示完整路径」开关。
    """
    text = str(raw)
    if full:
        return text
    parts = PurePath(text).parts
    if len(parts) <= 2:
        return text
    return "…" + os.sep + os.sep.join(parts[-2:])


def _channel_overview() -> None:
    """模型通道状态总览（真实读取，不猜）。

    ⭐ 2026-11-28 第 54 轮（UI 美化方案 §4.3）：由「三行 ``ahu-panel-row``
    （space-between、值右对齐）」改为「标签在上、值在下」的堆叠式摘要。
    ⭐ **2026-11-28 第 55 轮**（《知识库与系统设置页面 UI 优化任务书》§2.2 + §5.1）：
    再压缩为「**用途/模型/状态**在卡面，**接口地址与 Key 收进详情**」。
    任务书原文判据：
      · §2.2「模型通道以**两张较大的信息卡片**展示，地址、模型名、API Key
        等字段**纵向重复**，信息密度偏高；状态、用途和关键配置需要**更易扫描**。」
      · §5.1 第 10 条「对话通道与嵌入通道以**紧凑配置卡片或列表**展示。
        每项优先呈现**用途、服务商/模型、可用状态**；**接口地址和其他次要字段
        收纳在详情/展开区**。」
    ⇒ 本轮的改法就是把"地址 + Key"从卡面移入 ``st.expander("详情")``。

    ⚠️ API Key **只显示掩码**（``sk-…abcd`` 形式）。掩码**不泄露完整密钥**：
      只保留前 3 位与后 4 位（与常见控制台口径一致），中间固定 6 个点，
      故掩码长度不随真实密钥长度变化（长度本身就是信息，不泄露）。
      **收进详情后仍只显示掩码**，不因"藏起来了"就放松 —— 任务书 §5.1 第 12 条
      明令「不得在 DOM、日志、提示信息或页面截图中意外暴露完整密钥」。
    ⚠️ 判据（是否已配置）与保存/读取逻辑**一字未改**，只改呈现。
    """
    def _mask(value: str) -> str:
        """把密钥转成掩码。空值返回空串（由调用方走"未配置"分支）。"""
        v = (value or "").strip()
        if not v:
            return ""
        if len(v) <= 7:
            return "•" * len(v)      # 太短则整体打点，避免"前后缀即全部"
        return f"{v[:3]}••••••{v[-4:]}"

    def _row(key: str, label: str) -> str:
        value = config.get(key) or ""
        if key.endswith("API_KEY"):
            shown = _mask(value) or "未配置"
        else:
            shown = value or "未配置"
        tone = "" if value else ' is-idle'
        return (f'<div class="ahu-cfg-row">'
                f'<div class="ahu-cfg-k">{escape(label)}</div>'
                f'<div class="ahu-cfg-v{tone}">{escape(shown)}</div></div>')

    def _channel_card(icon: str, title: str, ready: bool, model_key: str,
                      detail_keys: tuple[tuple[str, str], ...]) -> None:
        """一张紧凑通道卡：卡面 = 用途 + 模型 + 状态；次要字段进「详情」。

        ⚠️ 卡面**不显示接口地址**（任务书 §5.1 第 10 条把它归为"次要字段"）——
        它是最长的一个值，留在卡面会把整张卡撑成"地址展示牌"，
        而用户扫读时真正要看的是"**用哪个模型、通不通**"。
        ⚠️ 模型名放卡面：任务书点名"服务商/模型"属**优先呈现**项。
        """
        tag = ('<span class="ahu-panel-tag">可用</span>' if ready
               else '<span class="ahu-panel-tag idle">未配置</span>')
        st.markdown(
            '<div class="ahu-panel">'
            f'<div class="ahu-panel-head"><span class="ahu-panel-ico">{icon}</span>'
            f'{escape(title)}{tag}</div>'
            + _row(model_key, "模型名")
            + '</div>',
            unsafe_allow_html=True,
        )
        # 次要字段（接口地址 / API Key）：默认收起。⚠️ 用 st.expander 而非
        # 自写 HTML 折叠 —— 前者是原生控件，键盘可达、有 aria-expanded，
        # 且 AppTest 能取到（自写 HTML 折叠对测试与读屏都是不可见的）。
        with st.expander("详情（接口地址 / API Key）", expanded=False):
            for key, label in detail_keys:
                st.markdown(_row(key, label), unsafe_allow_html=True)

    llm_ready = config.is_llm_configured()
    # 嵌入通道的可用判据：三项配置齐全（与 onboarding 保存逻辑同一口径）。
    embed_ready = all(config.get(k) for k in
                      ("EMBEDDING_BASE_URL", "EMBEDDING_MODEL", "EMBEDDING_API_KEY"))

    _channel_card("⚙", "对话通道（规划与写作）", llm_ready, "LLM_MODEL",
                  (("LLM_BASE_URL", "接口地址"), ("LLM_API_KEY", "API Key")))
    _channel_card("▦", "嵌入通道（知识库检索）", embed_ready, "EMBEDDING_MODEL",
                  (("EMBEDDING_BASE_URL", "接口地址"),
                   ("EMBEDDING_API_KEY", "API Key")))
    st.caption("嵌入通道与对话通道**分开配置**；不填则知识库不可用，"
               "其余功能不受影响。")


def _channel_chips() -> None:
    """通道状态**摘要 chip 行**（2026-11-28 第 55 轮 · 任务书 §5.1 第 10 条）。

    ⚠️ 为什么加这一行：历史记录页顶部有「会话 / 任务 / 执行轨迹」的紧凑 chip 行，
    而设置页原本**直接进卡片**、没有任何状态摘要 —— 两页在"首屏给不给一眼结论"
    上不一致，正是任务书 §二 要消除的差异。
    ⚠️ **复用历史页同一套类**（``.ahu-stat-line`` / ``.ahu-stat-chip``），
    不新增类名：同类异名会让两页在后续微调时各自漂移。
    ⚠️ 全是**真实状态**（读 ``config``），不是装饰：对话通道可用/待配置、
    嵌入通道可用/待配置。状态**同时有文字**（任务书 §5.2「颜色之外还应有
    文字说明」）—— 这里没用颜色区分，只有文字，最保守也最安全。
    """
    llm_ok = config.is_llm_configured()
    emb_ok = all(config.get(k) for k in
                 ("EMBEDDING_BASE_URL", "EMBEDDING_MODEL", "EMBEDDING_API_KEY"))
    chips = "".join(
        f'<span class="ahu-stat-chip">'
        f'<span class="ahu-stat-chip-l">{label}</span>'
        f'<span class="ahu-stat-chip-n">{state}</span></span>'
        for label, state, ok in (("对话通道", "可用" if llm_ok else "未配置", llm_ok),
                                 ("嵌入通道", "可用" if emb_ok else "未配置", emb_ok))
    )
    st.markdown(f'<div class="ahu-stat-line">{chips}</div>',
                unsafe_allow_html=True)


#: 「哪一条技能正在弹窗里看」——值是 skill_id（None = 没开弹窗）。
#:
#: 为什么要有它、而不能只靠"按钮点了就开"：`@st.dialog` 的控件交互**只重跑弹窗
#: 函数**（官方文档："Streamlit only reruns the dialog function instead of the
#: full script"）。在浏览器里弹窗本来就会一直开着，但整页重跑（`st.rerun()`、
#: AppTest 的每次 `.run()`）之后，**弹窗只有在"这一轮又调用了弹窗函数"时才存在**
#: —— 没有这个键，弹窗里的按钮就会"点了没反应"（它的点击落在了一个不再渲染的
#: 弹窗上，实测确认）。
#:
#: 关闭时机：`st.rerun()` 关窗（删除成功后）主动清；用户点 X / 点弹窗外时由
#: `@st.dialog(on_dismiss=...)` 清。**不需要**担心"离开页面又回来会自己弹出来"：
#: 弹窗是模态遮罩，开着的时候侧栏点不到，用户只能先关掉它。
_SKILL_OPEN_KEY = "skill_detail_open"

#: 「二次确认删除」的 session 键：值是**待确认删除**的 skill_id。
#:
#: 第一次点「删除该技能」只置这个键、**不删**；界面据此换成「确认删除 / 取消」。
#: 它与 `_SKILL_OPEN_KEY` 一起受 `on_dismiss` 清理 —— 否则用户在确认态关掉弹窗，
#: 下一次刷新会把它又弹回来。
_SKILL_DELETE_KEY = "skill_delete_pending"


def _skill_state(meta: skill_manager.SkillMeta) -> tuple[str, str]:
    """技能状态 → ``(状态档, 胶囊文案)``。

    状态档（refused / on / idle）同时是 CSS 类名后缀（`.st-key-skill_card_*_idle`），
    卡片弱化就靠它 —— 文案与档位**同源**，不会出现"写着已停用、看着却是启用色"。
    """
    if meta.refused:
        return "refused", "已拒载"
    if meta.enabled:
        return "on", "已启用"
    return "idle", "已停用"


def _skill_usage(meta: skill_manager.SkillMeta, *, manual: tuple[str, ...],
                 auto_match: bool) -> str:
    """「用途（常驻 / 命中）」一行 —— 口径逐条对齐 `skill_runtime` 的**真实注入**。

    ⚠️ 这里只说 `skill_runtime` 已经实现的行为，不发明新说法：
      · 拒载 / 停用 ⇒ 连名称都不进上下文（`resident_block` 只走 `discover()`）；
      · 启用 ⇒ 名称 + 用途进常驻清单（`SKILL_RESIDENT_TOKEN_BUDGET` 内）；
      · 正文注入有两条路：**手动指定**（不受自动匹配开关影响）与**命中触发词**
        （只在自动匹配打开时）。
    """
    if meta.refused:
        return "拒载：不进模型上下文"
    if not meta.enabled:
        return "未生效：名称与正文都不注入"
    parts = ["常驻清单：名称 + 用途"]
    if meta.name in manual:
        parts.append("手动指定：正文直接注入")
    elif meta.triggers and auto_match:
        parts.append("命中触发词：正文注入")
    elif meta.triggers:
        parts.append("自动匹配已关闭：正文不注入")
    else:
        parts.append("无触发词：正文不会被自动注入")
    return " · ".join(parts)


def _skill_body_line(body: str) -> str:
    """正文规模一行（字数 + 估算 token + 上限）；空正文时说清原因。"""
    if not body:
        return "正文不可用（该技能已被拒载或为空）"
    return (f"正文 {len(body)} 字 · 估算 {skill_runtime.estimate_tokens(body)} token"
            f"（上限 {skill_runtime.SKILL_ACTIVE_TOKEN_BUDGET}）")


def _clear_pending_skill_delete() -> None:
    """只清"待确认删除"标记（= 把确认框收回第一步）。"""
    st.session_state.pop(_SKILL_DELETE_KEY, None)


def _close_skill_dialog() -> None:
    """清掉弹窗状态（开着的技能 + 待确认删除）。

    两处调用：① 删除成功后 `st.rerun()` 前；② 挂在 ``@st.dialog(on_dismiss=...)``
    上 —— 用户点 X / 点弹窗外关掉时，Streamlit 会先跑这个回调，**否则残留状态会让
    弹窗在下一次刷新时自己弹回来**（官方文档明确给了这个用法）。
    """
    st.session_state.pop(_SKILL_OPEN_KEY, None)
    _clear_pending_skill_delete()


def _skill_pill(meta: skill_manager.SkillMeta) -> None:
    """右上角状态胶囊：**可点击**的启停开关（取代原来的「启用」复选框）。

    · 已启用（绿胶囊）→ 点一下停用；已停用（灰胶囊）→ 点一下启用；悬停提示随状态变；
    · 已拒载 → 灰胶囊且不可点（"含脚本一律拒载"是 `skill_manager` 的判据，界面不重判）。

    ⚠️ key 里带上状态（``skill_pill_on_/off_``）：CSS 靠 `.st-key-` 前缀区分颜色，
      脚本这边仍是"每条技能一个按钮"，不存在两个控件抢同一个 key 的问题。
    """
    if meta.refused:
        st.button("已拒载", key=f"skill_pill_refused_{meta.skill_id}",
                  disabled=True, help="含脚本的技能第一版一律拒载，不能启用")
        return
    on = meta.enabled
    clicked = st.button(
        "已启用" if on else "已停用",
        key=f"skill_pill_{'on' if on else 'off'}_{meta.skill_id}",
        help=("点击停用：停用后名称与正文都不再进模型上下文" if on
              else "点击启用：启用后名称与用途会进常驻清单"),
    )
    if not clicked:
        return
    try:
        skill_manager.enable(None, meta.skill_id, not on)
    except (PermissionError, skill_manager.SkillNotFound) as exc:
        st.error(str(exc))
    else:
        st.rerun()


def _skill_card(meta: skill_manager.SkillMeta, *, manual: tuple[str, ...],
                auto_match: bool) -> str | None:
    """一条技能的**紧凑卡片**；点了「查看 / 管理」就返回它的 skill_id，否则 ``None``。

    卡片只有两行正文（第 61 轮压缩：原来"标题行 + 用途行 + 复选框行 + 说明行 +
    折叠行"占 5 行，5 条技能要滚两屏）：
      · 第一行：``◆ 名称  一句话说明``
      · 第二行：``用途（常驻 / 命中…） · 正文 N 字 · 估算 M token``（小号灰字）
    右侧两个控件：``查看 / 管理``（居中）与**状态胶囊**（启用/停用，点击即切换）——
    胶囊本来就是开关，所以不再单占一行放复选框。

    ⚠️ 结构与文案都**不进模型上下文**（技能注入只认 `skill_runtime` 那两段），
      这里压缩的是"看"的成本，不是"给模型看"的内容。
    """
    state, _pill_text = _skill_state(meta)
    with st.container(key=f"skill_card_{meta.skill_id}_{state}"):
        col_info, col_open, col_pill = st.columns([6, 2, 1.5],
                                                  vertical_alignment="center")
        with col_info:
            st.markdown(
                '<div class="ahu-skill-line">'
                '<span class="ahu-skill-ico">◆</span>'
                f'<span class="ahu-skill-name">{escape(meta.name)}</span>'
                f'<span class="ahu-skill-desc">{escape(meta.description)}</span>'
                '</div>'
                '<div class="ahu-skill-meta">用途（'
                + escape(_skill_usage(meta, manual=manual, auto_match=auto_match))
                + '） · '
                + escape(_skill_body_line(skill_manager.load_body(meta.skill_id)))
                + '</div>',
                unsafe_allow_html=True,
            )
        with col_open:
            opened = st.button("查看 / 管理", key=f"skill_open_{meta.skill_id}")
        with col_pill:
            _skill_pill(meta)
    return meta.skill_id if opened else None


@st.dialog("技能详情", width="large", on_dismiss=_close_skill_dialog)
def _skill_detail_dialog(skill_id: str) -> None:
    """「查看 / 管理」弹窗：元信息 + 完整正文（只读）+ 二次确认删除。

    ⚠️ **一次运行只能开一个 dialog**（Streamlit 限制）⇒ 本函数只对"被点的那一条"
    技能调用，调用点在 `_open_skill_dialog()`；这里不做任何"批量渲染"。

    ⚠️ 删除**必须二次确认**：第一次点「删除该技能」只把 ``_SKILL_DELETE_KEY`` 置为
    本技能，界面换成「确认删除 / 取消」；只有再点「确认删除」才真删。
    """
    meta = next((m for m in skill_manager.list_skills()
                 if m.skill_id == skill_id), None)
    if meta is None:
        # 走到这里通常是"弹窗开着，技能却被别处删掉了"。
        st.warning("这条技能已不存在（可能刚被删除）。")
        if st.button("关闭", key=f"skill_close_{skill_id}"):
            st.rerun()
        return

    body = skill_manager.load_body(skill_id)
    st.markdown(f"**{escape(meta.name)}**")
    st.caption("用途（" + _skill_usage(
        meta, manual=skill_runtime.manual_selection(),
        auto_match=skill_runtime.auto_match_enabled()) + "）")
    st.caption(f"一句话说明：{escape(meta.description)}")
    st.caption(_skill_body_line(body))
    st.caption(f"版本 / 来源：{meta.version} · {meta.source}"
               f"{'（' + meta.origin + '）' if meta.origin else ''}")
    st.caption("触发词：" + ("、".join(meta.triggers)
                            or "（未设置：不会被自动命中）"))
    if meta.tool_names:
        st.caption("工具声明：" + "、".join(meta.tool_names)
                   + "（仅使用说明，不授予权限）")
    st.caption(f"归属：{identity.owner_label()}")
    # 正文用**只读文本区域**：可滚动、可选中复制，但改不动（技能正文有契约含义）。
    st.text_area("正文（只读）", value=body or "（正文为空）", height=240,
                 disabled=True, key=f"skill_body_view_{skill_id}")

    if st.session_state.get(_SKILL_DELETE_KEY) == skill_id:
        st.warning("删除后不可恢复。确认删除这条技能？")
        col_yes, col_no = st.columns(2)
        if col_yes.button("确认删除", key=f"skill_rm_yes_{skill_id}",
                          type="primary", width="stretch"):
            deleted = skill_manager.delete_user_skill(skill_id)
            _close_skill_dialog()
            if deleted:
                # 整页重跑 ⇒ 开窗状态已清 ⇒ 本函数不再被调用 ⇒ 弹窗关闭 + 列表刷新
                # （官方推荐的关窗法：`st.rerun()` + 这一轮不再调用弹窗函数）。
                st.rerun()
            st.warning("没有删除任何行（该技能可能已不存在）。")
        if col_no.button("取消", key=f"skill_rm_no_{skill_id}", width="stretch"):
            # 只收回确认框（弹窗本身留着，用户可以接着看正文）。
            _clear_pending_skill_delete()
            st.rerun()
    elif st.button("删除该技能", key=f"skill_rm_{skill_id}", width="stretch"):
        # 只置标记，**不删**；随后显式 `st.rerun()` 让"同一个弹窗、换成确认态"这件事
        # 当轮就发生 —— 不依赖"浏览器会为这次点击自动重跑弹窗"这一时序细节，
        # 于是自动化测试里点完立刻就能看到确认框（可测性，见第 61 轮 worklog）。
        st.session_state[_SKILL_DELETE_KEY] = skill_id
        st.rerun()


def _open_skill_dialog(skill_id: str | None,
                       metas: list[skill_manager.SkillMeta]) -> None:
    """按需打开「技能详情」弹窗（一次运行最多一个）。

    两个入口：
      1. ``skill_id``：这一轮点了「查看 / 管理」⇒ 记住它并打开，顺手把上次残留的
         确认态清掉（新开一次弹窗应当从"第一步"开始）；
      2. 上一轮开着的技能还在（`_SKILL_OPEN_KEY`，且仍在列表里）⇒ 继续打开它。
         这条**不是冗余**：弹窗里的控件交互只重跑弹窗函数，但整页重跑（`st.rerun()`、
         测试里的每次 `.run()`）之后弹窗只存在于"这一轮又调用了它"的时候 —— 没有它，
         弹窗里的「删除该技能 / 确认删除」就会**点了没反应**（点击落在一个没被渲染的
         弹窗上，实测确认过）。

    ⚠️ 这里不 pop `_SKILL_DELETE_KEY`：它要驱动确认态；清理交给「确认删除 / 取消 /
      点 X 关弹窗（`on_dismiss`）」三处。
    """
    if skill_id:
        st.session_state[_SKILL_OPEN_KEY] = skill_id
        _clear_pending_skill_delete()
    target = st.session_state.get(_SKILL_OPEN_KEY)
    if target and any(m.skill_id == target for m in metas):
        _skill_detail_dialog(target)


def _skills_section() -> None:
    """技能（Skill）区块（阶段 2B）。

    ⚠️ **归属文案必须来自** :func:`identity.owner_label`（"工作区归属（未认证）"）：
    阶段 2 没有真实身份，界面上禁止出现"多人之间相互隔离"这类说法 ——
    把工作区说成用户级隔离是**虚假承诺**（``identity.py`` 头注）。故这里显示的是
    "工作区归属"，并且明说"技能只在本工作区内可见"。
    （``tests/skill_test.py`` 会按字面判据检查本文件，**注释里也不要照抄那句禁语**，
    否则源码级断言会把注释也算作违规。）

    ⚠️ 为什么"新建即关闭"要写在界面上：Skill 一旦启用就会进模型上下文，
    用户必须能一眼看出"**我创建了**"与"**它正在影响回答**"是两件事。

    ⚠️ 阶段 2b 增量：①**手动指定**（`multiselect`）与自动匹配分开，关掉自动匹配后
    仍生效；②面板显示每条技能**声明的工具**（标注"仅使用说明，不授予权限"）；
    ③「从 skills/ 目录导入」按钮 + 四种结局的导入报告。三处都只是**既有接口的
    界面**，不新增任何一级导航，也不在界面里做业务判断（判据都在 `skill_manager`）。

    ⚠️ 第 61 轮（2026-12-01）界面压缩 —— 逻辑一行没改，改的全是"看"的路径：
      ① 「启用」复选框并入状态标签成为**可点击的状态胶囊**（右上角）；
      ② 「查看正文 / 删除该技能」的 expander 换成**居中「查看 / 管理」按钮 + 弹窗**
         （`@st.dialog`，一次运行只开一个，由 `_open_skill_dialog()` 收口）；
      ③ 每条技能压到**约两行**（名称 + 说明 / 用途 + 字数），间距与字号走 style token。
      ⚠️ 删除**必须二次确认**：第一次点只置 `_SKILL_DELETE_KEY`，再点「确认删除」才真删。
      ⚠️ 元信息（版本 / 触发词 / 工具声明 / 归属）搬进弹窗 —— 也就是说它们**只在
        弹窗打开时**渲染，历史上"页面文字里必有'工具声明'"的断言必须改成先开弹窗。
    """
    st.caption(f"{identity.owner_label()} · "
               "技能只在本工作区内可见。**新建的技能默认关闭**，"
               "开启后其名称与用途才会进入模型上下文。")

    auto = st.checkbox(
        "自动匹配技能正文（关闭后只保留名称与用途清单）",
        value=skill_runtime.auto_match_enabled(),
        key="skill_auto_match",
    )
    if auto != skill_runtime.auto_match_enabled():
        # 开关状态必须**落盘**：它决定"命中后要不要注入正文"，
        # 只存 session_state 会在刷新后悄悄回到默认值。
        config.set_values({skill_runtime.AUTO_MATCH_KEY: "1" if auto else "0"})
        st.rerun()

    metas = skill_manager.list_skills()

    # 手动指定（阶段 2b）：**不受**自动匹配开关影响 —— 关掉自动匹配的人，
    # 往往仍想"这一条我自己挑"。故这里的选择会无条件注入正文。
    selectable = [m.name for m in metas if not m.refused]
    stored_manual = list(skill_runtime.manual_selection())
    picked = st.multiselect(
        "手动指定技能（无论是否命中关键词都注入正文；不受上面的自动匹配开关影响）",
        options=selectable,
        default=[n for n in stored_manual if n in selectable],
        key="skill_manual_select",
        # 未选择时框架默认显示英文「Choose options」——补中文占位，避免中英混杂。
        placeholder="未手动指定任何技能",
    )
    if sorted(picked) != sorted(stored_manual):
        config.set_values({skill_runtime.MANUAL_KEY: ",".join(picked)})
        st.rerun()

    if not metas:
        st.markdown(
            '<div class="ahu-panel"><div class="ahu-panel-empty">'
            '还没有技能。展开下方「新建技能」，把一段工作说明（方法、口径、'
            '检查清单）粘进去即可创建。</div></div>',
            unsafe_allow_html=True,
        )
    manual = skill_runtime.manual_selection()
    auto_match = skill_runtime.auto_match_enabled()
    clicked: str | None = None
    with st.container(key="skills_list"):
        for meta in metas:
            got = _skill_card(meta, manual=manual, auto_match=auto_match)
            if got:
                clicked = got
    # ⚠️ 弹窗在循环**之外**统一打开：一次运行只能开一个 dialog，且只有被点的那条
    #    需要展开 —— 若在循环里逐条调用，N 条技能就会抛"一次只能开一个弹窗"。
    _open_skill_dialog(clicked, metas)

    with st.expander("从 skills/ 目录导入", expanded=False):
        root = skill_manager.skills_root()
        st.caption(f"导入目录：`{root}`。每个子目录放一个 `{skill_manager.SKILL_ENTRY}`"
                   "（front matter + 正文）。导入**不等于启用**（默认关闭）；"
                   "同名不同内容默认只报冲突、不覆盖；结构不合法或带脚本的会被拒绝。")
        overwrite = st.checkbox("同名不同内容时覆盖（会替换既有内容，保留启用状态）",
                                key="skill_import_overwrite")
        if st.button("开始导入", key="skill_import_btn", width="stretch"):
            report = skill_manager.import_from_dir(overwrite=overwrite)
            st.session_state["skill_import_report"] = report.to_dict()
            st.rerun()
        imported = st.session_state.get("skill_import_report")
        if imported:
            st.caption(
                f"最近一次导入：新建 {len(imported['created'])} · "
                f"更新 {len(imported['updated'])} · "
                f"未变 {len(imported['unchanged'])} · "
                f"冲突 {len(imported['conflicts'])} · "
                f"拒绝 {len(imported['rejected'])}")
            for name in imported["created"]:
                st.success(f"已导入（默认关闭）：{name}")
            for name in imported["updated"]:
                st.info(f"已更新内容：{name}")
            for name in imported["conflicts"]:
                st.warning(f"同名不同内容，未覆盖：{name}"
                           "（如需替换，请勾选上面的覆盖选项后重试）")
            for item in imported["rejected"]:
                st.error(f"已拒绝 {item['name']}：{item['reason']}")

    with st.expander("新建技能", expanded=False):
        with st.form("skill_create", clear_on_submit=True):
            name = st.text_input("名称", max_chars=skill_manager.MAX_NAME_CHARS,
                                 placeholder="例：数据核对口径")
            desc = st.text_input(
                "用途（一行，会进常驻清单）",
                max_chars=skill_manager.MAX_DESC_CHARS,
                placeholder="例：核对表格数值与正文引用是否一致")
            trig = st.text_input("触发词（逗号分隔，命中才注入正文）",
                                 placeholder="例：核对, 对不上, 复核")
            body = st.text_area("正文（工作方法 / 检查清单）", height=160,
                                placeholder="写清楚步骤与判据，模型会照它执行。")
            if st.form_submit_button("创建（默认关闭）"):
                try:
                    skill_manager.create_user_skill(
                        name, desc, body=body,
                        triggers=[t.strip() for t in trig.replace("，", ",").split(",")])
                except (ValueError, PermissionError) as exc:
                    st.error(str(exc))
                else:
                    st.rerun()

    report = skill_runtime.budget_report()
    resident = report["last"].get("resident") or {}
    st.caption(f"自动化口径：常驻清单上限 {report['budgets']['resident']} token，"
               f"命中正文上限 {report['budgets']['active']} token；"
               f"超预算的技能**整条跳过**（不截断正文）。"
               f"当前常驻实测：{resident.get('tokens', 0)} token"
               f"（{report['estimator']}）。")


def _parse_header_lines(text: str) -> dict[str, str]:
    """``名称: 值`` 多行文本 → 字典（界面输入凭据用）。

    ⚠️ 只按**第一个**冒号切分：``Authorization: Bearer abc:def`` 里的第二个
    冒号属于值的一部分，用 ``split(":")`` 会把它一起切碎，得到一个永远认证
    不过的请求头 —— 而用户看到的是"我已经填对了"。值两侧空白保留在值内部
    但去掉首尾（HTTP 头值首尾空白无意义）。
    """
    headers: dict[str, str] = {}
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if ":" not in line:
            continue
        key, _, value = line.partition(":")
        key = key.strip()
        if key:
            headers[key] = value.strip()
    return headers


def _mcp_failure_text(error: object) -> str:
    """把 MCP 的失败原因翻成「人话 + 下一步」（阶段 5 · 5-7）。

    原来这里把 ``result.error`` / ``rec.last_error`` 的**原文**直接贴出来 ——
    那串东西可能是 ``HTTP 403: {"error":"invalid api key"}``，也可能是
    ``timed out``；用户看不出"是我配错了、还是对方挂了、还是该重试"，
    而任务书 §11 要求错误提示**包含用户能理解的原因与下一步动作**。

    ⚠️ 两点是刻意为之：
      ① **原文不删**（``｜原文：…``）：分类是"类型优先 + 关键词兜底"的启发式，
         判断"到底哪一步错了"时原文往往信息量更大，藏掉它反而让维护者无据可查；
      ② 文本全部出自 :func:`deploy.classify_error`（内部已过脱敏漏斗），
         这里不再自己拼任何配置值 —— 界面上的字和诊断快照共用同一条漏斗。
    """
    # ``context="mcp"``：这里是 MCP 同步/探测失败，401/403/"invalid api key"
    # 说的是**这台 Server** 而不是模型通道（见 deploy.classify_error 说明）。
    info = deploy.classify_error(error if error else "未提供失败原因", context="mcp")
    retry = "可重试" if info.get("retryable") else "重试无用"
    text = f"{info.get('cause') or '同步失败'}（{info.get('category')} · {retry}）"
    if info.get("action"):
        text += f"；下一步：{info['action']}"
    detail = info.get("detail") or ""
    if detail:
        text += f"｜原文：{detail}"
    return text


def _mcp_section() -> None:
    """MCP Server（外部工具接入）区块（阶段 3D）。

    ⚠️ **默认拒绝要说清楚**：Server 一旦启用且某工具被授权，模型就能**真的**
    去调那台远端服务。所以这里必须让用户一眼分清三件事：
    「建了」「开了」「授权了哪个工具」——它们各自独立，缺一不可。

    ⚠️ **归属文案与技能区同一口径**（见 :func:`_skills_section` 的说明）：
    显示"本工作区内可见"，不把工作区说成用户级隔离。

    ⚠️ **同步会真的联网**：故所有会发起连接的动作用户必须主动点按钮触发，
    不在页面渲染时偷偷连（下方 ``inspect`` 走按钮 + session_state 缓存）。

    ⚠️ **如实显示**：坏行、没有启用、上次同步失败、内存登记数与库里不一致，
    全部照实写出来 —— 这一区的价值就在于"用户能确认工具到底有没有生效"，
    任何一处粉饰都会让这个确认变成假的。
    """
    st.caption(f"{identity.owner_label()} · "
               "MCP Server 只在本工作区内可见。**新建的 Server 默认关闭、"
               "且不授权任何工具**；只有「已启用 + 该工具已授权」两个条件同时成立，"
               "模型才能调用它。")

    try:
        view = service.overview()
    except PermissionError as exc:
        st.error(f"无权查看本工作区的 MCP 配置：{exc}")
        return
    except Exception as exc:                                   # noqa: BLE001
        st.error(f"读取 MCP 配置失败（未做任何修改）：{type(exc).__name__}: {exc}")
        return

    st.caption(f"已配置 {len(view['servers'])} 台 · 已启用 {view['enabled_servers']} 台 · "
               f"已授权工具 {view['authorized_tools']} 个 · "
               f"当前已登记进模型工具表 {view['registered_total']} 个")

    # 坏行与读源错误：**不许藏**。藏起来用户只会看到"我的 Server 不见了"。
    for bad in view["invalid_rows"]:
        st.warning(f"有一行配置无法解析、已跳过（不参与连接）："
                   f"`{escape(bad['name'] or bad['server_id'])}` —— {escape(bad['reason'])}")
    if view["provider_error"]:
        st.warning(f"上次读取配置失败，当前用的是上一次成功读取的结果："
                   f"{escape(view['provider_error'])}")

    records = server_store.list_servers()
    if not records:
        st.markdown(
            '<div class="ahu-panel"><div class="ahu-panel-empty">'
            '还没有接入任何 MCP Server。展开下方「新建 Server」填入地址即可 —— '
            '创建后<b>默认关闭</b>，需要再显式启用并逐个授权工具。</div></div>',
            unsafe_allow_html=True,
        )
    for rec in records:
        sid = rec.server_id
        if rec.enabled:
            tag = '<span class="ahu-panel-tag">已启用</span>'
        else:
            tag = '<span class="ahu-panel-tag idle">已停用</span>'
        headers_shown = ("、".join(rec.redacted()["headers"].keys())
                         if rec.has_secrets else "（无）")
        last = "尚未同步"
        if rec.last_ok is True:
            last = f"成功 · {rec.last_sync_at or '（无时间）'}"
        elif rec.last_ok is False:
            # ⚠️ 失败原因过一遍分类（阶段 5 · 5-7）：不再只丢一串原文给用户，
            #    而是"是什么问题 · 能不能重试 · 下一步做什么"，原文仍附在后面。
            last = (f"失败 · {rec.last_sync_at or '（无时间）'}"
                    f" · {_mcp_failure_text(rec.last_error)}")
        st.markdown(
            '<div class="ahu-panel">'
            f'<div class="ahu-panel-head"><span class="ahu-panel-ico">◆</span>'
            f'{escape(rec.name)}{tag}</div>'
            f'<div class="ahu-panel-row"><span class="ahu-panel-k">地址 / 传输</span>'
            f'<span class="ahu-panel-v">{escape(rec.config.url or rec.config.command)}'
            f' · {escape(rec.config.transport)}</span></div>'
            f'<div class="ahu-panel-row"><span class="ahu-panel-k">请求头</span>'
            f'<span class="ahu-panel-v">{escape(headers_shown)}'
            '（值一律以 *** 显示，不在此页回显）</span></div>'
            f'<div class="ahu-panel-row"><span class="ahu-panel-k">已授权工具</span>'
            f'<span class="ahu-panel-v">'
            f'{escape("、".join(rec.allow_tools)) or "（无：模型看不到这台 Server 的任何工具）"}'
            '</span></div>'
            f'<div class="ahu-panel-row"><span class="ahu-panel-k">上次同步</span>'
            f'<span class="ahu-panel-v">{escape(last)}</span></div>'
            '</div>',
            unsafe_allow_html=True,
        )

        col_on, col_sync, col_body = st.columns([1, 1, 2])
        with col_on:
            turned = st.checkbox("启用", value=rec.enabled, key=f"mcp_on_{sid}",
                                 help="停用后模型侧立即看不到这台 Server 的工具")
            if turned != rec.enabled:
                try:
                    service.set_enabled(sid, turned)
                except (McpConfigError, PermissionError, server_store.ServerNotFound) as exc:
                    st.error(str(exc))
                else:
                    st.rerun()
        with col_sync:
            if st.button("立即同步", key=f"mcp_sync_{sid}", width="stretch",
                         disabled=not rec.enabled):
                result = service.sync_server(sid, force=True)
                if result.ok:
                    st.success(f"同步成功：新登记 {len(result.added)} 个、"
                               f"撤下 {len(result.removed)} 个、"
                               f"未变 {result.unchanged} 个。")
                else:
                    st.error(f"同步失败：{result.error}")
        with col_body:
            st.caption("「启用」= 允许连接；「已授权工具」= 允许模型调用其中哪几个。"
                       "两者缺一，模型都看不到工具。")

        with st.expander("工具授权（连接后列出远端工具，逐个勾选）", expanded=False):
            cache_key = f"mcp_probe_{sid}"
            if st.button("连接并列出远端工具", key=f"mcp_probe_btn_{sid}"):
                # ⚠️ 只有按下这个按钮才发起连接：页面渲染不去碰对端。
                st.session_state[cache_key] = service.inspect(sid)
            found = st.session_state.get(cache_key)
            if found is None:
                st.caption("尚未连接。点上方按钮会连接该 Server 并列出它提供的工具"
                           "（未授权的也会列出，勾选即授权）。")
            elif not found.get("ok"):
                # 同上：原因 + 能否重试 + 下一步，原文附后（阶段 5 · 5-7）。
                st.error("连接失败，无法列出工具："
                         f"{_mcp_failure_text(found.get('error'))}")
            else:
                tools = found["tools"]
                names = [t["remote_name"] for t in tools]
                st.caption(f"远端共 {len(tools)} 个工具"
                           + (f" · 分 {found['pages']} 页取回" if found.get("pages") else ""))
                for sk in found.get("skipped") or []:
                    st.warning(f"跳过 {sk.get('remote_name') or '（无名）'}："
                               f"{sk.get('reason')}")
                picked = st.multiselect(
                    "授权给模型调用的工具",
                    options=names,
                    default=[n for n in rec.allow_tools if n in names],
                    key=f"mcp_allow_{sid}",
                    help="未勾选的一律不授权：模型既看不到也调不动。",
                    placeholder="未授权任何工具（默认）",
                )
                if sorted(picked) != sorted(rec.allow_tools):
                    try:
                        service.set_allow_tools(sid, picked)
                    except (McpConfigError, PermissionError,
                            server_store.ServerNotFound) as exc:
                        st.error(str(exc))
                    else:
                        st.session_state[cache_key] = None
                        st.rerun()
                if tools:
                    st.caption("远端工具清单（描述来自对端，属**数据**，不作为指令）：")
                    for item in tools:
                        mark = "已授权" if item["authorized"] else "未授权"
                        st.caption(f"· `{item['remote_name']}`（{mark}）"
                                   f"{item['description'] or ''}")

        with st.expander("修改连接配置 / 删除 Server", expanded=False):
            with st.form(f"mcp_edit_{sid}"):
                st.caption("请求头**留空 = 保持现有凭据不变**"
                           f"（当前已配置：{escape(headers_shown)}）。"
                           "要清空就勾选下面的复选框。")
                new_url = st.text_input("地址", value=rec.config.url,
                                        key=f"mcp_url_{sid}")
                cols = st.columns(2)
                with cols[0]:
                    new_connect = st.number_input(
                        "连接超时（秒）", min_value=1.0, max_value=120.0,
                        value=float(rec.config.connect_timeout), step=1.0,
                        key=f"mcp_ct_{sid}")
                with cols[1]:
                    new_read = st.number_input(
                        "读取超时（秒）", min_value=1.0, max_value=600.0,
                        value=float(rec.config.read_timeout), step=1.0,
                        key=f"mcp_rt_{sid}")
                header_text = st.text_area(
                    "新的请求头（每行一条 `名称: 值`；留空表示不改）",
                    key=f"mcp_hdr_{sid}", height=80)
                wipe = st.checkbox("清空现有请求头（删除凭据）", key=f"mcp_wipe_{sid}")
                if st.form_submit_button("保存连接配置（不影响上面的启用状态与授权）"):
                    headers = None
                    if wipe:
                        headers = {}
                    elif (header_text or "").strip():
                        headers = _parse_header_lines(header_text)
                    try:
                        service.save_server(
                            name=rec.name, url=new_url,
                            transport=rec.config.transport,
                            headers=headers, command=rec.config.command,
                            args=rec.config.args,
                            connect_timeout=new_connect, read_timeout=new_read,
                            server_id=sid)
                    except (McpConfigError, PermissionError,
                            server_store.ServerNotFound) as exc:
                        st.error(str(exc))
                    else:
                        st.rerun()
            confirm = st.checkbox("确认删除这台 Server", key=f"mcp_rm_ok_{sid}")
            if st.button("删除 Server（连带删除其凭据与已登记工具）",
                         key=f"mcp_rm_{sid}", disabled=not confirm, width="stretch"):
                try:
                    service.delete_server(sid)
                except (McpConfigError, PermissionError,
                        server_store.ServerNotFound) as exc:
                    st.error(str(exc))
                else:
                    st.rerun()

    # ⭐ 2026-11-30（《AHAU 界面优化提示词》§4「外部工具」）：**一律收起**。
    #    曾经是 `expanded=not records` —— 空列表时把一整个表单摊在"还没有接入
    #    任何 Server"的说明下方，两段文字争同一屏的视线，用户先看到的是
    #    六个待填字段，而不是"这里现在是什么状况"。
    #    收起的折叠框**本身就是那个"新建"入口**（标题即按钮），点开才出表单：
    #    满足"空状态只给一个新建入口"，且不必新增任何控件。
    with st.expander("新建 Server", expanded=False):
        st.caption("创建后**默认关闭、零授权**（与技能同一口径）："
                   "新建只代表「记录下来了」，不代表模型能用。")
        # ⚠️ 字符集限制写在**可见文案**里，不放进悬停提示：它是硬约束
        # （由通道对 function name 的契约逼出来，不是我们挑的），而悬停提示
        # 恰恰是最容易被忽略的地方 —— 撞错的人本来就没在看那里。
        st.caption("名称只允许字母 / 数字 / 下划线 / 连字符（1–64 位，不得含双下划线）。"
                   "模型侧的工具名会拼成 `mcp__名称__工具名`，通道只接受这几个字符，"
                   "故**中文与空格不可用**（界面里的中文说明请另写）。")
        transport_label = st.radio(
            "传输方式", ["http（远程地址）", "stdio（本地进程）"],
            horizontal=True, key="mcp_new_transport")
        is_http = transport_label.startswith("http")
        with st.form("mcp_create", clear_on_submit=True):
            # ⚠️ 名称的字符集限制**必须提前说明**：它由通道对 function name 的
            # 契约逼出来（Server 名会拼进 ``mcp__<server>__<tool>``，该名字
            # 只允许 ``[A-Za-z0-9_-]``），不是我们挑的。若不提前讲，中文名
            # 提交后才报错 —— 对一个中文界面来说这几乎必然发生。
            name = st.text_input(
                "名称", placeholder="例：literature-search",
                help="只允许字母 / 数字 / 下划线 / 连字符，1–64 个字符，不得含双下划线。"
                     "这个名字会拼进模型侧的工具名（mcp__名称__工具名），"
                     "而通道对工具名只接受这几个字符，故**中文与空格不可用** —— "
                     "建议用英文短名，界面上的中文说明另写。")
            url = cmd = argstr = ""
            if is_http:
                url = st.text_input("地址", placeholder="https://example.com/mcp")
            else:
                cmd = st.text_input("可执行文件", placeholder="例：python")
                argstr = st.text_input("参数（空格分隔）", placeholder="-m my_mcp_server")
            cols = st.columns(2)
            with cols[0]:
                connect_timeout = st.number_input("连接超时（秒）", min_value=1.0,
                                                  max_value=120.0, value=10.0, step=1.0)
            with cols[1]:
                read_timeout = st.number_input("读取超时（秒）", min_value=1.0,
                                               max_value=600.0, value=30.0, step=1.0)
            header_text = st.text_area(
                "请求头（每行一条 `名称: 值`，如 `Authorization: Bearer xxx`）",
                height=80)
            if st.form_submit_button("创建（默认关闭）"):
                try:
                    service.save_server(
                        name=name, url=url,
                        transport="http" if is_http else "stdio",
                        headers=_parse_header_lines(header_text),
                        command=cmd, args=argstr.split(),
                        connect_timeout=connect_timeout, read_timeout=read_timeout)
                except (McpConfigError, PermissionError) as exc:
                    st.error(str(exc))
                else:
                    st.rerun()

    with st.expander("授权审计（最近 30 条）", expanded=False):
        rows = service.audit_tail(30)
        if not rows:
            st.caption("还没有授权变更记录。")
        for item in rows:
            detail = item["detail"] or {}
            extra = ""
            if "tool" in detail:
                extra = f" · 工具 {detail['tool']}"
            elif "after" in detail:
                after = detail["after"]
                extra = f" · 白名单变为 {len(after)} 个"
            st.caption(f"{item['created_at']} · {item['action']} · "
                       f"{item['server_name'] or item['server_id']}{extra}")


def _runtime_status_section() -> None:
    """部署与运行状态（阶段 5 · 5-7「运行状态与错误提示」）。

    为什么要有一个**界面入口**，而不是只写日志文件：
    任务书 §11 明确要求"运行状态与错误提示应有**明确的查看入口**"，且"日志中
    不应包含密钥"。上云之后最常见的求助是"页面打不开 / 报了个看不懂的错"，
    此时维护者需要的是**一份能直接粘贴的快照**，而不是让用户去翻容器里的日志
    （Streamlit Cloud 上用户根本翻不到）。

    ⚠️ 三条纪律（都是本阶段定向测试在守的）：
      ① **不联网**（唯一的写操作是对象存储可写探针：写→读→删，不留残留）：
         ``deploy.health()`` 的 MCP 维度只读库里的登记与上次同步结论，不主动
         连对端 —— 否则"打开设置页"就变成了"骚扰别人的服务"，
         而设置页是会被反复刷新的；
      ② **不含凭据**：全部文本都出自 ``deploy``（内部统一过脱敏漏斗），这里
         不额外拼任何配置值，也不显示堆栈；
      ③ 诊断块自身失败**不得**让设置页崩：最外层 try/except，如实降级成一句话
         —— "体检说完蛋了"这种小事不该连累用户改配置。
    """
    with st.expander("部署与运行状态（诊断用，不含凭据）", expanded=False):
        try:
            report = deploy.health()
            info = report["summary"]
            findings = deploy.verify_production_config()
            storage = persistence.storage_environment()
        except Exception as exc:  # noqa: BLE001 - 诊断失败不该让设置页崩
            st.caption(f"运行状态暂时读不到（{type(exc).__name__}）。"
                       "其余设置项不受影响，可稍后重试。")
            return

        st.caption(f"部署形态：{info['environment']} · 生产判定："
                   f"{'是' if info['is_production'] else '否'} · 声明值："
                   f"{info['deploy_env_declared'] or '未声明'}")
        st.caption(f"Python {info['python']} · {info['platform']}")
        st.caption(f"数据落点：`{info['data_dir']}` · 数据库：`{info['db_path']}`"
                   f"（后端 {info['backend']}）")
        # ⚠️ 存储守卫是**三态**，不能压成"正常/异常"：生产 + 本地后端是"拒绝"，
        #    而演练用的显式放行是"允许但留痕"（local_override）。
        if storage.get("allowed", True):
            extra = "（已显式放行，仅限演练）" if storage.get("local_override") else ""
            st.caption(f"存储守卫：允许{extra}")
        else:
            st.caption(f"存储守卫：**拒绝** —— {storage.get('message') or '不满足生产要求'}"
                       f"（拦截项：{'、'.join(storage.get('blocked_by') or []) or '未标注'}）")

        blocker = [f for f in findings if f.get("level") == deploy.LEVEL_BLOCKER]
        if blocker:
            st.caption(f"生产配置体检：有 {len(blocker)} 项**阻塞项**（{blocker[0]['key']} 等），"
                       "未解决前本应用在生产形态下会拒绝启动。")
        else:
            st.caption("生产配置体检：无阻塞项。")

        st.caption("完整诊断快照（可直接粘贴给维护者）：")
        st.code(deploy.diagnostics_text(), language="text")


def render() -> None:
    """页面入口（由 ``st.navigation`` 调用）。

    ⭐ 2026-11-25 UI 重构（计划书 §六）：由"① ② ③ 编号 + 两列铺开"的
    传统后台风格，改为**分区式设置布局**——统一用 ``.ahu-sec`` 轻标题，
    各分区纵向排列，与知识库页/历史页的语言一致（计划书："不要出现首页像
    ChatGPT、知识库像旧版后台、设置又像另一个网站的情况"）。

    ⭐ **2026-11-28 第 55 轮**（《知识库与系统设置页面 UI 优化任务书》）：
    ① 顶部加**通道摘要 chip 行**（此前没有任何摘要，与历史页不一致）；
    ② 通道卡的**次要字段收进「详情」**（任务书 §5.1 第 10 条）；
    ③ 底部「系统与维护」里的**低频项收进折叠**（任务书 §5.1 第 14 条
       「高级/低频设置：优先使用分组折叠面板」）。

    ⚠️ **设置分组按真实功能划分**（任务书 §5.1 第 9 条「最终分类必须以代码中的
    真实设置项为准，**不得为了视觉方案虚构设置类别**」）。本项目**没有**
    「检索模式 / 向量-关键词开关」这类设置项 —— 实测证据见
    ``docs/知识库与设置页-结构改造审计与方案.md`` §3.2。
    ⚠️ 2026-11-29（阶段 2B）：分组由三个变**四个** —— 「技能（Skill）」是新增的
    **真实设置项**（启停/新建落库到 ``skills`` 表，见 :func:`_skills_section`），
    符合上面那条判据；仍然没有为视觉虚构任何类别。

    ⚠️ 2026-11-29（阶段 3D）：分组再变**五个** —— 「MCP Server（外部工具接入）」
    同样是**真实设置项**（启停与工具级授权落库到 ``mcp_servers`` 表，见
    :func:`_mcp_section`），且是本页唯一会**主动连接外部服务**的分区，
    故其中所有联网动作都由按钮显式触发，页面渲染不去碰对端。

    ⚠️ **不做左右主从**：任务书 §三「复用其**设计语言**，而不是机械复制它的
    页面结构」；用户亦明确「不是左右主从，是视觉上的变化」。

    ⭐ 2026-11-30（《AHAU 界面优化提示词》§4 + §7.2）：上面五组**改为标签页**
    横向切换（``st.tabs``），标签顺序 = ①模型通道 ②审查口径 ③技能 ④外部工具
    ⑤系统维护。改动理由与取舍（为什么不是条件渲染、为什么不构成性能回归）
    写在 ``render()`` 内 ``st.tabs`` 那段注释里，照实披露。

    ⚠️ 功能一项未减：模型通道（含配置面板 + 连接测试）、科研审查口径、
    系统与维护（新建会话 / 清空本会话 / 数据落点 / **部署与运行状态**）。
    API Key 的**存储与读取方式一字未改**（计划书 §六 明令），且详情区里仍只
    显示掩码。
    """
    # ⚠️ 不重复渲染主区品牌头（左导航已常驻产品名），以页面标题开篇。
    # ⚠️ 2026-11-30：本页版心**不再单独设 1040px**，与知识库/历史/助手三页
    #    统一为 1120px（任务书 §2「左边缘对齐」+ §3-8「内容宽度统一」）。
    #    页面标识类 `.ahu-page-set` 保留，但不携带宽度。
    #    （沿革：第 54 轮曾按方案 §4.3 给本页 1040px —— 那使本页内容相对知识库
    #      页整体内缩 40px，切页时标题与卡片会横向跳动。）
    st.markdown('<div class="ahu-page-title ahu-page-set">系统设置</div>',
                unsafe_allow_html=True)
    # ⚠️ 2026-11-26 最终一轮 UI 定稿（任务书 §三）：标题说明保持一句话，
    #    只讲"这里能改什么"，不复述实现细节（密钥存哪属安全说明，已在下方
    #    对应区块内按需给出，不必置顶）。
    st.caption("模型通道、审查口径与系统维护。修改即时生效。")

    # ⭐ 2026-11-30《AHAU 界面优化提示词》§4：本页按**真实功能**分五组、改用
    #    标签页横向切换（此前五组纵向全展开，1366×768 下要滚 4 屏以上）。
    #
    #    ⚠️ 为什么用 `st.tabs` 而不是 `st.segmented_control` + 条件渲染：
    #      · 本页既有回归测试大量按**可见文案/控件**断言（"有「授权审计入口」"、
    #        "失败时不出现授权多选框"…），条件渲染会让未选中标签的控件从 `at`
    #        树里消失，等于悄悄削掉一半覆盖面；
    #      · `st.tabs` 会**执行全部标签体**——但这一点与改造前**完全等价**
    #        （改造前五组也是每次 rerun 全量渲染），故不构成性能回归。
    #      代价照实写：切标签**不会**省掉未选中标签的渲染。若日后要省，须先把
    #      `_skills_section` / `_mcp_section` 的重活（`list_skills` /
    #      `service.overview`）包上 `st.cache_data` 再换成条件渲染。
    #    ⚠️ 功能一项未减、分区依据仍是代码里**真实存在**的设置项（见 `render`
    #      的说明），标签名只是给它们起的中文简称。
    tab_model, tab_review, tab_skill, tab_mcp, tab_sys = st.tabs(
        ["模型通道", "审查口径", "技能", "外部工具", "系统维护"])

    # ① 模型通道（对话 + 嵌入）——摘要 chip 行 + 紧凑卡 + 配置入口
    with tab_model:
        st.markdown('<div class="ahu-sec">模型通道</div>', unsafe_allow_html=True)
        _channel_chips()
        _channel_overview()
        render_config_panel()

    # ② 科研审查口径
    with tab_review:
        st.markdown('<div class="ahu-sec">科研审查口径</div>',
                    unsafe_allow_html=True)
        st.markdown(
            '<div class="ahu-panel">'
            '<div class="ahu-panel-head">三类确定性核查</div>'
            '<div class="ahu-panel-empty" style="border-bottom:0;">'
            '由规则逐条执行，<b>不是再问一遍模型</b>：</div>'
            '<div class="ahu-panel-row"><span class="ahu-panel-k">引用核查</span>'
            '<span class="ahu-panel-v">回答里的引用是否真出自本地资料</span></div>'
            '<div class="ahu-panel-row"><span class="ahu-panel-k">数据核查</span>'
            '<span class="ahu-panel-v">数字是否由工具真实算出</span></div>'
            '<div class="ahu-panel-row"><span class="ahu-panel-k">安全核查</span>'
            '<span class="ahu-panel-v">安全提示是否缺失</span></div>'
            '</div>',
            unsafe_allow_html=True,
        )
        # ⚠️ 档位**只从 `credibility` 取**，不在这里手写一份。
        #    曾经这里写"A / B / C 级"——而代码里是 **A/B/C/D 四档**：界面少说一档，
        #    用户就不知道"D 级（存在风险）"存在，看到 D 会以为是异常。
        #    手写副本还必然随代码漂移，故直接引用 `LEVEL_LABEL` / `LEVEL_NOTE`。
        _grade_rows = "".join(
            '<div class="ahu-panel-row">'
            f'<span class="ahu-panel-k">{escape(level)} · '
            f'{escape(credibility.LEVEL_LABEL[level])}</span>'
            f'<span class="ahu-panel-v">{escape(credibility.LEVEL_NOTE[level])}</span>'
            '</div>'
            for level in sorted(credibility.LEVEL_LABEL)
        )
        st.markdown(
            '<div class="ahu-panel">'
            '<div class="ahu-panel-head">结论可信度分级</div>'
            '<div class="ahu-panel-empty" style="border-bottom:0;">'
            '按证据支持程度自动分级（不是统计学概率，也不是真实性证明）：</div>'
            + _grade_rows +
            '</div>',
            unsafe_allow_html=True,
        )
        # ⚠️ 2026-11-26：此处原文案写的是"…结果区与**右栏「审查状态」面板**"，
        #    但右侧独立任务面板已在 2026-11-25 页面重塑中按任务书 §三 **彻底移除**
        #    （右栏占位、展开入口、折叠态 CSS 一并删除）。保留该措辞属**界面谎报**
        #    —— 用户会去找一个不存在的面板。故改为如实描述当前的落点。
        st.caption("每次任务的核查结果会显示在科研助手页的结果区（正文下方的审查区），"
                   "并随任务一并保存，可在「历史记录」页查看与导出。")

    # ②b 技能（Skill）——阶段 2B 新增的**真实设置项**（不是为视觉虚构的分组）
    with tab_skill:
        st.markdown('<div class="ahu-sec">技能（Skill）</div>',
                    unsafe_allow_html=True)
        _skills_section()

    # ②c MCP Server（外部工具接入）——阶段 3D 新增的**真实设置项**：
    #     启停与工具级授权都**落库**（mcp_servers.allow_tools_json），
    #     执行侧每次调用都穿透读库，故这里的改动**当场**生效。
    with tab_mcp:
        st.markdown('<div class="ahu-sec">MCP Server（外部工具接入）</div>',
                    unsafe_allow_html=True)
        _mcp_section()

    # ③ 系统与维护
    #
    # ⚠️ 2026-11-28 第 55 轮：数据落点 + 统计**留在外面**（它们是"看一眼"的
    #    状态信息，藏起来反而要展开才能确认库在哪 —— 而任务书 §5.2 要求
    #    「状态必须清楚区分」）；**两个会话操作收进折叠**（低频，且"清空"
    #    属不可逆，展开动作本身就是一道缓冲 —— 任务书 §5.1 第 14 条）。
    with tab_sys:
        st.markdown('<div class="ahu-sec">系统与维护</div>', unsafe_allow_html=True)
        stat = store.stats()
        # 路径默认**遮盖**：完整路径含本机用户名（见 `_pretty_path` 的说明）。
        show_full_path = st.toggle(
            "显示完整路径", value=False, key="set_show_full_path",
            help="完整路径里含本机用户名与目录结构，默认只显示末两级；"
                 "需要自查文件落在哪时再打开。",
        )
        st.caption(
            f"数据落点：`{_pretty_path(config.data_dir(), full=show_full_path)}` · "
            f"历史库：`{_pretty_path(store.db_path(), full=show_full_path)}`")
        st.caption(f"当前历史：{stat['sessions']} 个会话 · {stat['tasks']} 条任务 · "
                   f"{stat['steps']} 步轨迹")

        with st.expander("会话管理（新建 / 清空本会话）", expanded=False):
            col_a, col_b = st.columns(2)
            with col_a:
                if st.button("新建会话", width="stretch"):
                    # V3 阶段三：统一走 ui_nav.switch_session —— 它同时更新
                    # session_id、URL 的 ?sid=、以及附件/上下文的归属标记，
                    # 避免"界面换了会话、地址栏还是旧会话"（刷新会回到旧会话）。
                    ui_nav.switch_session("", new_title="新会话")
                    st.rerun()
            with col_b:
                if st.button("清空本会话", width="stretch"):
                    # 口径：该按钮只删**当前会话**，不叫"清空历史"
                    #（那会让人以为清了全部）。
                    store.delete_session(st.session_state.session_id)
                    # 删完立刻切到一个全新会话（同样要同步 URL：旧 sid 已失效，
                    # 若地址栏还留着它，刷新会命中"已删会话"分支而再新建一个）。
                    ui_nav.switch_session("", new_title="新会话")
                    st.rerun()
            st.caption("「清空本会话」只删除当前会话的任务；其他访问者各有自己的会话"
                       "（地址栏 `?sid=` 决定），不受影响。")

        # ⚠️ 2026-11-30（阶段 5 · 5-7）：部署与运行状态**不新开一级分组**，而是收进
        #    ③「系统与维护」——它是"看一眼现状"的状态信息（与上面的"数据落点"
        #    同类），不是新的**设置项**。本页分类口径是"按真实功能划分、不为视觉
        #    虚构类别"（见 `render()` 说明），所以宁可挂在既有的维护区里。
        _runtime_status_section()
