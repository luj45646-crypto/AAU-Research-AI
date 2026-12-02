"""科研助手页：两种页面模式（欢迎态 / 对话态），按"有没有任务"真正切换布局。

两种形态（同一页面，**两条互斥的渲染分支**）
------------------------------------------

**欢迎态**（``MODE_WELCOME``：空历史、无回看、无待执行问题）——只放四样：

    ① 一句简短欢迎语（``AAU Research AI`` / 你的 AI 科研工作伙伴）；
    ② **科研任务快捷入口**（六项，见 ``_ENTRY_ICON``）；
    ③ 当前模型状态；④ 知识库状态（合为一行紧凑状态行，置于首屏末尾）；
    ⑤ 底部输入框（视觉主角，支持多文件 / 拖拽 / 图片）。

⚠️ 2026-11-26 最终一轮 UI 定稿（任务书 §三）：品牌标识（``render_brand_header``）
已从本页**移除** —— 产品名只出现在侧栏（``ui_nav`` 的品牌头），主区不再重复。

⚠️ V3 阶段五 §七.1 明确"**不要再放置大段介绍和大量示例文字**"→ 本次改造
**删除了原 6 条示例问题与两组分组文案**；入口数在 2026-11-25 页面重塑中
按任务书 §4.1 由 3 个扩为 **6 个**（见 ``_ENTRY_ICON``）。

**对话态**（``MODE_CHAT``：有历史 / 在回看 / 有待执行问题）——进入聊天工作区：
问答 → 执行过程 → 知识库引用 → 科研审查（ResearchGuard）→ 结果，**单栏通栏**渲染。
（⚠️ 2026-11-26 订正：原文写"右栏只在有任务时才显示状态面板"，
但右侧独立任务面板已在 2026-11-25 页面重塑中按任务书 §三 彻底移除 ——
连同占位列、展开入口、折叠态 CSS 一并删除，该措辞不再成立。）

⚠️ 对话态**隐藏欢迎标题 / 产品介绍 / 示例问题**的实现方式是"**根本不渲染**"
（欢迎态分支在 ``_render_home()`` 后即 ``return``），不是渲染后用透明度或遮罩
藏起来 —— 任务书 §七.1 点名禁止后者。

改造前首屏同屏塞了：大段产品介绍 + 三张能力卡 + 六条示例 + 上传教程 +
通道说明 —— 一屏全是字，输入框反而找不到。这里把"介绍"压成一句话，
把配置、历史都交给各自的独立页面。

⚠️ 附件能力（2026-11-21 新增，本页承载"临时分析"全部入口）
--------------------------------------------------------
原先"仅本次分析"是知识库页的一个独立上传框。现在它**移到本页的输入框**，
用 Streamlit 原生能力实现（``st.chat_input(accept_file="multiple")``）：

    · 输入框左侧的回形针按钮 = 选本地文件（支持多选）；
    · 直接把文件**拖进输入区**／粘贴到输入框均可；
    · 选中的附件在输入框**上方**以卡片列出（文件名 + 上传状态 + × 移除）；
    · 问题与附件**一起提交**，并关联到当前这次对话。

⚠️ 两条如实说明（都是实测结论，不是设计偷懒）：

1. **附件卡片上的"类型/大小"以系统识别结果为准，提交后展示**。原因：
   Streamlit 的输入框把已选文件保存在**前端本地状态**，不提交就不会
   回到后端（已用探针实测：不提交时 ``session_state`` 里取不到任何附件）。
   因此"提交前"能给出的信息只有原生卡片上的文件名与移除按钮；
   完整的类型/大小/字节数在**提交后**的附件面板里逐项列出。
   为了不让人在选文件时心里没底，输入框下方写明了支持格式与单份上限。
2. **附件默认只作用于当前这次提问**：不进知识库、不建索引、不生成嵌入。
   需要长期保存请用「知识库」页的入库入口——那条路径会明确显示"长期生效"。

⚠️ 独立页面与能力保留的边界
--------------------------
本次取消了独立的「科研审查」**页面入口**，但 **ResearchGuard 能力完整保留**：
审查结果整合进本页的任务结果（正文下方折叠区）、以及历史记录页与导出的报告里。
（⚠️ 2026-11-25 页面重塑：右侧独立任务面板已按任务书 §三 彻底移除，
原措辞中的"右栏「审查状态」面板"已不存在，此处同步订正。）
"""
from __future__ import annotations

from html import escape

import streamlit as st

from agent_core import (
    PHASE_ANALYZE,
    PHASE_KB,
    PHASE_PLAN,
    PHASE_REVIEW,
    PHASE_SYNTH,
    PHASE_TOOL,
    PHASE_TOOLS,
)
import config           # 产品名唯一来源（``APP_NAME_EN``，2026-12-01 第 63 轮）
import failure          # V3 阶段四 #323：失败归因（纯数据，无 UI 依赖）
# ⚠️ ``friendly_error`` 曾在此 import（改造前失败行直接调它）。#323 后失败
#    由 ``failure.facts_from_events`` 统一给出翻译 + 归因 + 重试建议，
#    原调用点已不存在 → 不保留死导入（会误导后来人以为这里还要自己翻译）。
import input_guard      # 2026-12-01 第 66 轮 BUG-005：提交前的"需要材料吗"校验（前后端共用）
import parser           # 2026-11-26：结构异常判据复用其行首识别（见 _looks_like_broken_sections）
from prompts import SECTIONS
from ui_render import (
    _PDF_EXTS,
    _PHASE_EXPECT,
    answer_head_anchor,
    bottom_spacer,
    display_model_name,
    md_body,
    normalize_tildes,
    plain_answer_text,
    render_answer,
    render_copy_bar,
    render_secondary,
    render_trace,
    scroll_to_turn_question,
    turn_question_anchor,
)
# ⚠️ ``phase_row_html`` 已于 2026-11-27 第 51 轮（任务书 §6.1）从本模块的
#    import 列表移除：唯一调用点（``_live_fragment`` 里的重复状态行）已删，
#    状态改由底部那条紧凑状态行统一承载。
#    该函数**仍保留在 ``ui_render.py``**（``app.py`` 的遗留通道与测试仍引用，
#    见 ``tests/app_test.py`` 的 ``phase_row_html()`` 用例）—— 只是助手页不用了。
# ⚠️ 2026-11-25 页面重塑（任务书 §三）：`status_panel_compact_html` /
#    `status_panel_html` 原供右侧任务面板使用，右栏已彻底移除 → 此处不再 import。
#    两个函数**仍保留在 `ui_render.py`**（旧契约，历史页等可直接调用），只是
#    助手页不再引用。
from ui_theme import render_brand_header
import store
import task_manager
import task_worker

#: 附件白名单（第一版范围，与需求一致）。
#: 用**扩展名**而非 MIME：Streamlit 的 ``file_type`` 两者都支持，但扩展名
#: 对用户可见、也便于在文案里逐项列出（"支持 PDF/DOCX/…"）。
ATTACH_EXTS = ("pdf", "docx", "md", "txt", "xlsx", "csv",
               "png", "jpg", "jpeg", "webp")

#: 附件单份大小上限（MB）。**单一来源**：取 ``app.utils.file_validation``
#: 的既有口径，避免输入框与解析层各写一个数（客户端放行、服务端拒绝）。
def _max_upload_mb() -> int:
    try:
        from app.utils.file_validation import MAX_UPLOAD_MB
        return int(MAX_UPLOAD_MB)
    except Exception:  # noqa: BLE001 - 取不到就用同等默认值，不让页面崩
        return 50


_ATTACH_LIMIT_MB = _max_upload_mb()

#: 输入框占位文案。
# ⚠️ 2026-11-25 页面简化重构（任务书 §三.3）：任务书按参考图**写死了这句占位**——
#    "中间为中文占位提示：「输入你的科研问题……」"。
#    原值「输入科研问题，或将文件拖到这里......」属旧口径（强调拖拽入口）；
#    新任务书要求输入框"避免过度装饰"，占位只承担"这里可以打字"这一件事，
#    附件入口由输入框**左侧的回形针按钮**承担（见 §三.3"左侧为附件上传入口"），
#    不再在占位里重复说明。
CHAT_PLACEHOLDER = "输入你的科研问题……"

#: ``st.chat_input`` 的 key。失败重试要**预填**原问题，只能通过给这个 key
#: 赋值实现（探针实测：实例化之后再赋值会抛异常），因此必须是稳定常量。
CHAT_KEY = "ahau_chat_input"

#: 图片扩展名（用于"看图"相关的等待说明与附件分类）。
_IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp")

#: 页面两种模式（V3 阶段五 §七.1）。
#:
#: ⚠️ 这是**真实的两条互斥渲染分支**，不是给同一套布局贴标签 —— 欢迎态在
#: ``_render_home()`` 之后即 ``return``，对话态的"隐藏欢迎标题/产品介绍/示例
#: 问题"是靠**根本不渲染**实现的（而非渲染后用 CSS 藏起来）。
#: 用常量而不是裸布尔，是为了让"这里在切布局"这件事可被测试钉住。
MODE_WELCOME = "welcome"
MODE_CHAT = "chat"


def _attach_kind(name: str) -> str:
    """附件类型标签（中文，供附件面板展示）。

    ⚠️ 2026-11-22：随解析能力扩容补齐标签 —— 扩容后 ``.doc/.ppt/.rtf`` 等
    都能入库，但旧标签把它们一律显示成「文件」，用户看不出系统已能处理。
    """
    low = (name or "").lower()
    if low.endswith(".pdf"):
        return "PDF 文献"
    if low.endswith(".docx"):
        return "Word 文档"
    if low.endswith(".doc"):
        return "Word 文档(旧版)"
    if low.endswith(".rtf"):
        return "RTF 富文本"
    if low.endswith((".md", ".txt")):
        return "纯文本"
    if low.endswith((".xlsx", ".csv")):
        return "数据表"
    if low.endswith(".xls"):
        return "数据表(旧版)"
    if low.endswith((".pptx", ".ppt")):
        return "演示文稿"
    if low.endswith(_IMAGE_EXTS):
        return "图片"
    return "文件"


def _fmt_size(size: int) -> str:
    """人类可读体积。"""
    value = float(size or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024
    return f"{value:.1f} GB"


def _collect_attachments(value) -> dict[str, bytes]:
    """把 ``chat_input`` 的返回值转成 ``{文件名: 字节}``。

    ⚠️ 兼容两种形态：带附件时是 ``ChatInputValue``（有 ``text``/``files``），
    不带 ``accept_file`` 时是纯字符串。历史版本与测试替身都可能出现后者，
    因此这里按属性取，不做类型断言——否则一处调用点漏改就整页崩。
    """
    files = getattr(value, "files", None) or []
    out: dict[str, bytes] = {}
    for f in files:
        name = getattr(f, "name", "") or "upload"
        try:
            data = f.getvalue()
        except Exception:  # noqa: BLE001
            continue
        out[name] = data
    return out


def _collect_text(value) -> str:
    """取输入文本（兼容纯字符串返回值）。"""
    if isinstance(value, str):
        return value.strip()
    return (getattr(value, "text", "") or "").strip()


def _attachments_for_session() -> dict[str, bytes]:
    """取当前暂存的附件；**会话切换时自动作废**，避免串到别的任务。

    需求明确要求"新建对话/切换历史对话时正确处理附件状态，避免串到
    其他任务"。用一个"归属会话 id"标记实现：一旦 ``session_id`` 变了，
    暂存附件立即丢弃——新会话带着上一个会话的附件去提问是最容易踩的坑。
    """
    owner = st.session_state.get("_attach_owner")
    if owner is not None and owner != st.session_state.get("session_id"):
        st.session_state["agent_files"] = {}
        st.session_state["_attach_owner"] = st.session_state.get("session_id")
        return {}
    return st.session_state.get("agent_files") or {}


def _stage_attachments(files: dict[str, bytes]) -> None:
    """暂存本次要用的附件（覆盖式：每次提交的附件就是这一次的附件）。"""
    if files:
        st.session_state["agent_files"] = dict(files)
        st.session_state["_attach_owner"] = st.session_state.get("session_id")
    else:
        st.session_state["agent_files"] = {}
        st.session_state["_attach_owner"] = st.session_state.get("session_id")


def _chat_context_for_session() -> list[dict]:
    """取当前会话的多轮上下文 messages；**会话切换时自动作废**（会话隔离）。

    与 :func:`_attachments_for_session` 同款"归属 id"机制：``session_id`` 一变
    （新建会话/清空本会话），旧会话的对话上下文立即清空——新会话不该带着
    上一会话的上下文去理解新问题（那正是串味）。
    与 ``history``（UI 展示用 record）刻意分离：这里只存 ``[{role, content}]``
    的轻量 messages，供 ``run_agent`` 理解上下文，不落库、不进侧栏历史。
    """
    owner = st.session_state.get("_chat_ctx_owner")
    sid = st.session_state.get("session_id")
    if owner is not None and owner != sid:
        st.session_state["chat_context"] = []
        st.session_state["_chat_ctx_owner"] = sid
    return st.session_state.get("chat_context") or []


def _append_chat_context(user_text: str, assistant_text: str) -> None:
    """任务成功后，把本轮 (user, assistant) 追加进多轮上下文（限长，见 agent_core）。

    ⚠️ 2026-11-28 阶段 B：**assistant 回答在这里就先压成要点摘要**。

    为什么要改（用户决策「历史注入改语义摘要」）：六段退役后，历史里若仍带着
    上一轮的【任务理解】等标记，就成了"上一轮就是这么写的"**格式示范** ——
    阶段 A 实测这种示范使六段率 **+50pp**（历史是放大器，不是开关）。提示词里
    已经没有任何六段要求，格式却能从历史"回流"。

    两层保险（**不是重复**）：
      · 这里（生产端）先摘要 —— 好处是 `session_state` 里不再长期持有大段六段
        文本，且所有消费 `chat_context` 的路径拿到的都是干净的；
      · `agent_core._history_messages`（消费端）**也**摘要 —— 那是兜底，因为
        `run_agent` 的其它调用方（评测、脚本）可能自己造历史传进来，不经过本函数。
    两处都调同一个 `_history_gist`，口径不会漂移。

    ⚠️ 摘要为空（纯标记文本）时**整个 assistant 轮都不追加** —— 不能追加一条
    空 assistant 消息，那会破坏 user/assistant 交替结构（通道可能直接报错）。
    此时只保留 user 轮。"""
    from agent_core import _history_gist

    ctx = _chat_context_for_session()
    ctx.append({"role": "user", "content": user_text})
    gist = _history_gist(assistant_text)
    if gist:
        ctx.append({"role": "assistant", "content": gist})
    st.session_state["chat_context"] = ctx


def _render_attachment_panel() -> None:
    """附件面板：文件名 / 类型 / 大小 + 逐个移除（输入框**上方**）。

    只在**暂存了附件**时渲染。工作态里它紧贴输入框上方——正是需求给的
    目标效果；初始态提交前由原生卡片承担（原因见模块头注释）。
    """
    files = _attachments_for_session()
    if not files:
        return
    rows = "".join(
        f'<div class="ahu-attach-row">'
        f'<span class="ahu-attach-ico">📎</span>'
        f'<span class="ahu-attach-name">{escape(name)}</span>'
        f'<span class="ahu-attach-kind">{_attach_kind(name)}</span>'
        f'<span class="ahu-attach-size">{_fmt_size(len(data))}</span>'
        f'</div>'
        for name, data in files.items()
    )
    st.markdown(
        '<div class="ahu-attach-panel">'
        f'<div class="ahu-attach-head">本次任务使用的附件（{len(files)} 个）'
        '<span class="ahu-attach-tag">仅本次任务使用</span></div>'
        f'{rows}</div>',
        unsafe_allow_html=True,
    )
    # 移除按钮：每行一个，点掉即从暂存区删除（不影响输入框里已输入的文本）。
    cols = st.columns(min(4, max(1, len(files))), gap="small")
    for i, name in enumerate(list(files)):
        with cols[i % len(cols)]:
            if st.button(f"移除 {name}", key=f"rm_attach_{name}",
                         width="stretch"):
                remaining = {k: v for k, v in files.items() if k != name}
                _stage_attachments(remaining)
                st.rerun()


def _chat_input_block() -> tuple[str, dict[str, bytes]]:
    """渲染附件面板 + 输入框，返回 ``(文本, {文件名: 字节})``。

    ⚠️ 附件面板**必须先于** ``st.chat_input`` 渲染，这样它在页面上就落在
    输入框正上方（Streamlit 按调用顺序从上到下布局）。

    ⚠️ ``key`` 是必需的：任务失败后要把用户原来的问题**放回输入框**（而不是
    替他自动重发），而这只能通过给该 key 预填值实现。探针实测（v1/v2）：
    在 ``st.chat_input`` **实例化之后**写 ``session_state[key]`` 会抛
    ``StreamlitWidgetAlreadyInstantiatedError``——错误信息本身写明必须
    "assign ... before creating the widget"。所以预填动作放在调用之前。

    ⭐ V3 阶段五 §七.5「固定输入框」——**用原生能力，不自写 sticky**：
    探针实测（`probe_bottom.py`，Streamlit 1.67）确认 ``st.chat_input`` 在
    **主区主子块、且无布局祖先**时会被自动搬进 ``stBottom`` 容器
    （``is_auto_positioned_at_bottom=True``）；该容器把内容钉在页面底部，
    DOM 实测 ``chatInputInsideBottom=True`` 且底部区完整落在视口内。
    ⇒ "输入框始终固定在底部"是原生的，**不需要我们写 position:fixed**
    （自写反而会在窄屏/侧栏展开时错位）。附件面板留在主区（它在输入框
    正上方、随内容滚动），这也是需求给的目标效果。
    """
    _render_attachment_panel()
    # 预填：失败重试时把原问题放回输入框（用户确认后再发，不静默重跑）。
    prefill = st.session_state.pop("_prefill_text", None)
    if prefill:
        st.session_state[CHAT_KEY] = prefill
    value = st.chat_input(
        CHAT_PLACEHOLDER,
        key=CHAT_KEY,
        accept_file="multiple",              # 多选 + 拖拽 + 回形针按钮
        file_type=list(ATTACH_EXTS),         # 类型白名单（不支持的会被拦下）
        max_upload_size=_ATTACH_LIMIT_MB,    # 单份上限，与解析层同一口径
    )
    return _collect_text(value), _collect_attachments(value)


def _attachment_hint() -> None:
    """输入框下方：附件提示。

    ⚠️ 2026-11-25 页面简化重构（任务书 §二.2）：此处原有整段"支持 PDF / DOCX /
    MD / TXT / XLSX / CSV / PNG / JPG / JPEG / WEBP，可多选或直接拖入，
    单份 ≤ N MB。附件仅用于本次提问（不进知识库、不建索引）；需要长期保存
    请到「知识库」页入库。"——任务书**点名删除**：
      · "关于支持 PDF、DOCX、MD、TXT、XLSX、CSV、PNG、JPG 等文件格式的整段介绍"
      · "附件大小、附件仅用于本次提问等冗余文字"
    ⇒ 本函数改为**空实现**，保留函数名与调用点（调用方与测试都按名字引用，
      删函数会波及无关代码；留空壳的代价最小，且语义即"这里不再有提示"）。

    ⚠️ 一并说明**为什么不是删掉函数**：``_chat_input_block()`` 里的调用序
    （附件面板 → 输入框）是本项目已实测的契约，动它没有收益。
    """
    return None


#: 欢迎态**科研任务快捷入口**：（入口名, 代表问题, 是否需要先附上文件）。
#: 问题取自评测集/演示脚本中**在正式库上确能命中**的真实问法，避免"点了没反应"。
#:
#: ⚠️ V3 阶段五 §七.1：任务书点名"欢迎态要有三个科研任务快捷入口
#: （科研任务规划 / 文献分析 / 数据分析）"，且明确"**不要再放置大量示例文字**"。
#: 因此原 6 条示例与两组分组文案**已在本次改造中移除**，只留这三个入口 ——
#: 它们点击后与手输走**同一条链路**（写 ``pending_prompt``），行为完全一致。
#: 欢迎态快捷入口（任务书 §4.1 点名的**六个**科研方向）。
#: 每项 = （按钮文案, 点后填入输入框的任务提示, 是否需要先带附件）。
#: ⚠️ 2026-11-25 页面重塑：由 3 个扩为 **6 个**（任务书 §4.1 原话："提供少量
#:    科研快捷入口：文献检索与分析、科研方案设计、实验设计与优化、数据分析、
#:    论文写作与润色、科研审查与引用核查"）。
#: ⚠️ 每个入口的提示词都必须是**真能跑通的科研任务**，不是装饰按钮
#:    （任务书 §4.1："快捷入口点击后填充合适的任务提示或进入相应流程，
#:    不得是无效装饰按钮"）。需附件的两个如实标注"需先附上文件"。
WELCOME_ENTRIES = (
    ("文献检索与分析",
     "请检索知识库中与「秸秆降解菌筛选」相关的资料，总结主要方法与结论，并列出依据出处。",
     False),
    ("科研方案设计",
     "我想研究秸秆降解菌的筛选与鉴定，请帮我拆解研究目标、技术路线与关键步骤。",
     False),
    ("实验设计与优化",
     "请为「降解菌最适培养条件优化」设计一份实验方案，说明因素水平、重复与对照设置。",
     False),
    ("数据分析",
     "这个表有几行？降解率缺失几个值？请说明可用的统计方法。",
     True),
    ("论文写作与润色",
     "请把下面这段实验结论改写为学术论文的口吻，并指出表述不严谨之处。",
     True),
    ("科研审查与引用核查",
     "请核查我的结论中引用的数据是否真出自本地资料，并指出无依据的说法。",
     True),
)


# ⚠️ 2026-11-27 第 51 轮：``display_model_name`` **已下移到 ``ui_render.py``**。
#    原因：它现在有两个调用方（本文件的输入框内嵌模型名 + ``ui_nav`` 的侧栏底部
#    "模型"栏），而用户要求「模型名称**统一**显示为 DeepSeek V4 Flash」——
#    统一 = 全站共用**同一份**清洗规则，不能各写一份（两份早晚漂移）。
#    依赖方向也不允许 ``ui_nav`` 反向 import ``views``（页面依赖导航，反向即成环）。
#    本文件通过下方 ``from ui_render import`` 引入，名字与语义**逐字不变**。
def _composer_model_var() -> str:
    """把**真实当前模型名**交给 CSS 变量 ``--ahu-model-name``（供输入框内展示）。

    ⚠️ 值来自 ``app.llm.active_model()``（= ``load_configs()[0].model``，
    读 ``config`` 的 ``LLM_MODEL``）—— **不是硬编码**，切换模型后下一次渲染
    即更新（任务书 §九）。

    ⚠️ 用 ``<style>`` 注入而不是 DOM 文本，原因见 ``ui_theme.py`` 的
    「输入框内部的模型名」段：CSS ``content`` 不占内容流（结构上排除挤压可能）、
    且不在 DOM 里（浏览器翻译器读不到）。

    ⚠️ 转义：值会进 CSS 字符串字面量，必须把 ``"`` 与 ``\\`` 去掉
    （模型名是用户/校方可填的自由文本，一个引号就能让整段 CSS 失效）。
    """
    try:
        from app.llm import active_model
        model = display_model_name(active_model())
    except Exception:  # noqa: BLE001 - 状态展示失败不应让首页崩
        model = "未配置"
    safe = model.replace("\\", "").replace('"', "").replace("<", "").replace(">", "")
    return f'<style>:root{{--ahu-model-name:"{safe}";}}</style>'


def _kb_row_html() -> str:
    """输入框**下方**的知识库状态行（任务书 §3.1）。

    文案格式按任务书给定：``知识库　已入库 N 份 · M 块``。
    数字**全部读真实统计**（``ui_kb.indexed_files()`` + ``ui_kb.meta_chunk_count()``；
    两者都带文件指纹缓存）—— 空库/未建索引时如实给「尚无资料 / 待投喂」，
    **不伪造数字**（任务书 §3.1 末句 + §八"禁止硬编码知识库文件数/块数"）。

    ⚠️ 与 ``_model_kb_status_html()`` 的分工（避免同一信息两处打架）：
      · 本函数 = 知识库**一项**，落在输入框下方（§3.1 指定位置）；
      · ``_model_kb_status_html()`` = 欢迎态首屏那条"当前模型 · 知识库"状态行，
        其中模型名**按 §3.1 改为只出现在输入框内**，故它不再重复模型名。
    """
    files: list = []
    try:
        # 走带指纹缓存的版本（首页每次渲染都会到这，不能裸解析 68MB meta.json）
        from ui_kb import indexed_files
        files = indexed_files()
    except Exception:  # noqa: BLE001 - 状态读取失败不应让首页崩
        pass
    try:
        # ⚠️ 2026-11-29：块数改取 ``ui_kb.meta_chunk_count()``（= ``len(meta.json)``），
        # **不再**经 ``kb_fts_status()["vector_chunks"]``。两者数字同源同义，但后者
        # 会顺带在 197 MB 的 ``kb_fts.db`` 上做一次 count 全表扫描（实测首次 1.43 s）
        # —— 首页不需要关键词索引块数/对齐状态（那是知识库页的事）。详见 ui_kb 注释。
        from ui_kb import meta_chunk_count
        chunks = meta_chunk_count()
    except Exception:  # noqa: BLE001
        chunks = 0
    if files:
        text = f"已入库 {len(files)} 份 · {chunks} 块"
        tag, idle = "已就绪", ""
    else:
        # 空态如实说明，且**不显示"0 份 · 0 块"**（那看着像统计坏了）。
        text = "尚无资料"
        tag, idle = "待投喂", " idle"
    return (
        '<div class="ahu-kb-row">'
        '<span class="ahu-kb-k">知识库</span>'
        f'<b>{escape(text)}</b>'
        f'<span class="ahu-statusline-tag{idle}">{tag}</span>'
        '</div>'
    )


def _model_kb_status_html() -> str:
    """首页首屏末尾的状态行（欢迎态）。

    ⚠️ 2026-11-27 第 51 轮（任务书 §3.1）：**模型名从此行移出** ——
    任务书要求「模型名称只在输入框内保留一处，不再重复显示独立模型信息」
    （§九 验收项）。因此本行现在只承载**知识库一项**，且形态改为
    ``.ahu-kb-row``（与输入框下方那条同源）。

    ⚠️ 保留函数名与调用点：它是首屏结构的既有契约（``_render_home`` 调用、
    测试按"首页显示当前模型 / 知识库状态"断言）。名字里的 ``model`` 属历史
    命名（铁律 63 类：改名的收益 < 波及无关代码的成本），函数体已如实说明。
    """
    return _kb_row_html()


def _research_entry_group(items: tuple) -> None:
    """欢迎态科研任务快捷入口：**三列轻量菜单行**（窄屏自动收窄为单列）。

    保留 ``pending_prompt`` 契约：与手输走**同一条链路**，行为完全一致。

    ⚠️ 2026-11-25 页面重塑（任务书 §4.1）：入口由 3 个扩为 6 个。
    ⚠️ 2026-11-26 最终一轮 UI 定稿（任务书 §三 + §六）：由**带边框按钮网格**
    改为**无边框菜单行网格**。理由（逐条对应任务书验收标准）：
      · §三「不要把每个功能都做成卡片式按钮」「克制留白、低噪声」——
        六枚带描边按钮排成 3×2 是一面"按钮墙"，第一眼是**后台管理系统**，
        与 §六 第 1 条"成熟 AI 工作界面而非传统后台"直接冲突；
      · 参考图里主区没有任何按钮网格，引导靠"一句话 + 输入框"。
    ⇒ 形态改为：**图标 + 文字的菜单行**（Material Symbols 统一图标，
      与侧栏同一套），默认无边框无底色，hover 才浮出极浅灰底。
      颜色随行文字（``--ahu-ink-2``），不引入第二种强调色。
    ⚠️ **入口本身一字未动**：文案、``pending_prompt`` 写入、``st.rerun()`` 全部保持
       —— 只换外观与图标。``key`` 于 2026-11-27 第 50 轮由 ``intro_{中文标题}``
       改为 ASCII slug（``_ENTRY_KEY``），**原因见该字典上方注释**（中文 key 会被
        Streamlit 净化成 ``-``、导致多个入口类名撞车，防文本化 CSS 无法逐项定位）。
    ⚠️ 列数仍固定为 **3**（不随条目数变化）——6 个入口因此排成 2 行 × 3 列；
      若按 ``min(3, len(items))`` 动态取列，条目少时会拉宽成一排巨按钮。
    """
    if not items:
        return
    #: 六个入口的图标（Material Symbols，与侧栏同一图标库，保证线宽/风格一致）。
    #: ⚠️ 用**语义**匹配而非顺序下标：入口顺序将来若调整，下标会静默错位。
    _ENTRY_ICON = {
        "文献检索与分析": ":material/search:",
        "科研方案设计": ":material/route:",
        "实验设计与优化": ":material/science:",
        "数据分析": ":material/table_chart:",
        "论文写作与润色": ":material/edit_note:",
        "科研审查与引用核查": ":material/fact_check:",
    }
    #: 六个入口的 **widget key**（ASCII slug）。
    #: ⚠️⚠️ 2026-11-27 第 50 轮**必须**改成 ASCII —— 原本是 ``key=f"intro_{q}"``
    #:    （直接用中文标题）。实测（``tests/_run/probe_translated_icons.py``）：
    #:    Streamlit 把 widget key 里的**非 ASCII 字符逐个替换成 ``-``**，
    #:    于是 ``intro_文献检索与分析`` / ``intro_实验设计与优化`` /
    #:    ``intro_论文写作与润色``（都是 7 个汉字）**净化成完全相同的**
    #:    ``st-key-intro_-------`` —— 三个入口在 DOM 里**无法区分**。
    #:    后果：防文本化 CSS 无法按 key 给它们各写一个 ``content``
    #:    （实测首页 6 项里只有 ``数据分析``(4字) 类名唯一，其余全撞车）。
    #:    ⇒ 换成 ASCII slug 后每项类名唯一，CSS 才能逐项接管图标
    #:      （侧栏 ``nav_new_chat`` 等本来就用 ASCII，所以从未有此问题）。
    #: ⚠️ ``key`` 是**界面测试与 session_state 的契约**：本项目测试不按
    #:    ``intro_*`` 定位按钮（只按 label），故本次改名无测试影响；
    #:    ``ui_theme.py`` 的 ``[class*="st-key-intro_"]`` 菜单行样式**前缀不变**、仍然命中。
    #: ⚠️ 与 ``_ENTRY_ICON`` **必须同键集**（``tests/app_test.py`` 有守卫比对），
    #:    否则会出现"有图标无 slug"（静默落回按序兜底）或反之。
    _ENTRY_KEY = {
        "文献检索与分析": "intro_lit_search",
        "科研方案设计": "intro_plan",
        "实验设计与优化": "intro_experiment",
        "数据分析": "intro_data",
        "论文写作与润色": "intro_writing",
        "科研审查与引用核查": "intro_review",
    }
    ncol = 3
    cols = st.columns(ncol, gap="small")
    for i, (q, prompt, need_file) in enumerate(items):
        with cols[i % ncol]:
            if st.button(q, key=_ENTRY_KEY.get(q, f"intro_entry_{i}"),
                         width="stretch",
                         icon=_ENTRY_ICON.get(q),
                         icon_position="left"):
                st.session_state["pending_prompt"] = prompt
                # ⭐ 2026-12-01 第 66 轮 BUG-005：``need_file`` 声明**从此真正被消费**。
                #    改造前这里只有一句 ``_ = need_file``（声明无人使用）⇒ 用户点了
                #    "数据分析"、没传文件就提交，任务照常建、照常烧一次模型调用，
                #    最后只得到"没有收到文件"或空回答（E-05 的现场）。
                #    现在把"这个入口需要材料"和"它的原始提示词"一起交给提交前校验
                #    （见 ``render()`` 里的 ``input_guard.check_task_input``）。
                st.session_state["_entry_needs_file"] = bool(need_file)
                st.session_state["_entry_prompt_template"] = prompt
                st.rerun()
            # ⚠️ 2026-11-25 页面简化重构（任务书 §二.2）：此处原有两行辅助说明
            #    （「→ 需先在下方 📎 附上文件」/「→ 无需上传资料，可直接开始」）
            #    已被任务书**点名删除**（原话："六个快捷任务下方的「无需上传资料，
            #    可直接开始」等提示"、"「需先在下方附上文件」等说明"）。
            #    ⇒ 入口按钮本身**一字未动**（任务书 §二.2 末："不删除快捷任务本身"），
            #      只是不再在按钮下方挂说明。``need_file`` 的消费者见上面的
            #      ``_entry_needs_file``（第 66 轮 BUG-005 起生效）。


def _render_home() -> None:
    """欢迎态首屏（``MODE_WELCOME``）。

    ⭐ 2026-11-25 页面重塑（任务书 §4.1）——**欢迎标题与副标题按任务书写死**：
      · 标题：``AAU Research AI``
      · 副标题：``你的 AI 科研工作伙伴``
      并要求"欢迎态应有明确视觉中心，不做成仪表盘，不堆叠大量卡片"。
    因此首屏结构压到最简：品牌头 → 大标题（视觉中心）→ 状态行 →
    六个科研快捷入口 → 耗时说明 → 底部大输入框（由 ``render`` 追加）。
    品牌头里已有产品名，标题处再显式写一次是**任务书要求**（首屏的第一印象），
    两者层级不同（标题 1.5rem 居中 vs 品牌头 1.18rem 左上），不构成重复感。

    保留的既有契约（勿删）：
      · ① 品牌标识 ② 科研快捷入口 ③ 当前模型状态 ④ 知识库状态 ⑤ 底部输入框；
      · 禁止：大段产品介绍 · 大量示例文字（任务书 §4.1 + §7.1）。

    ⚠️ 2026-11-26 最终一轮 UI 定稿（任务书 §三）：**主区不再重复渲染品牌头**。
    改造前 ``render_brand_header()`` 在这里被调用，于是同一屏出现两次
    「AAU Research AI」（侧栏品牌头 + 主区头部）；参考图（ChatGPT 桌面端）
    的产品名**只出现在侧栏**，主区是干净的一句欢迎语。

    ⚠️ 由此产生的两处信息迁移（**不是删除信息**）：
      · 产品副标题（``BRAND_SUB``：「本地优先 · 科研任务规划智能体 · 每条结论
        可回原文核对」）随品牌头退出首屏 —— 它属"产品介绍"，任务书 §四 明确
        首屏"避免大段产品介绍"；侧栏品牌头下方仍有一行"科研工作台"定位说明。
      · 当前模型徽章（``active_model()``）原挂在品牌头右侧，现**只保留侧栏
        底部状态行**（``ui_nav._render_side_footer`` 一直在渲染"模型 / 版本"）
        —— 同一信息此前**两处都有**，收敛为一处后信息量未减。
    ⚠️ 欢迎语本身依任务书 §4.1 **一字保留**（`AAU Research AI` + 你的 AI 科研
      工作伙伴），它现在成为首屏唯一的大标题，这正是参考图的结构。
    """
    # ⚠️ 2026-11-26：此处原有 ``render_brand_header()``（主区品牌头）已移除
    #    —— 理由见本函数 docstring（同屏两次产品名）。侧栏品牌头不受影响。

    # 居中容器：中间栏承载全部欢迎内容（左/右留白列在窄屏会自动收窄）。
    _l, mid, _r = st.columns([1, 2.6, 1])
    with mid:
        # ⚠️ 欢迎语结构（2026-11-26 对齐参考图后精简）：
        #    改造前副标题是「你的 AI 科研工作伙伴 —— 选一个方向开始，或直接
        #    在下方描述你的问题。」两段拼接，首屏出现**两句并列**的引导语；
        #    参考图是**唯一一句**欢迎语，其余靠界面自身引导（输入框就在下方）。
        #    ⇒ 保留任务书 §4.1 点名的副标题原文，删去其后的破折号附加句
        #      （属"冗余说明文字"，任务书 §三 要求"克制留白、低噪声"）。
        st.markdown(
            '<div class="ahu-hero">'
            f'<div class="ahu-hero-title">{config.APP_NAME_EN}</div>'
            '<div class="ahu-hero-sub">你的 AI 科研工作伙伴</div>'
            '</div>',
            unsafe_allow_html=True,
        )

        # ★ 科研任务快捷入口（任务书 §4.1 点名的六个方向）。
        # ⚠️ 2026-11-25 页面简化重构（任务书 §二.2）：此处原有入口**下方**的
        #    一整段耗时说明（「提问后底部会显示「已等待」计时…轻量问题约
        #    10–30 秒…最长一次实测约 8 分钟。」）——任务书**点名删除**：
        #      · "关于模型思考、等待时间、任务耗时的整段说明"
        #      · "其他所有快捷任务入口**下方的**说明性段落、提示文字和装饰性内容"
        #    ⚠️ 分区标题「科研任务快捷入口」**保留**：它在入口**上方**，
        #      不在 §二.2 的删除范围（该条明确限定"下方"），且是六个按钮的
        #      分组标签（去掉后六枚按钮直接悬在状态行下，层级反而更糊）。
        #    ⚠️ **长等待的可见性没有丢**：底部状态条仍显示「已等待」计时
        #      （V3 阶段五实测需求），那是**运行期**反馈，与首屏的**预期说明**
        #      是两件事 —— 删的是首屏这段文字，不是底部计时。
        st.markdown('<div class="ahu-sec ahu-center">科研任务快捷入口</div>',
                    unsafe_allow_html=True)
        _research_entry_group(WELCOME_ENTRIES)

        # ⚠️ 2026-11-27 第 51 轮（任务书 §3.1 + §9）：**此处原有一条状态行已移除**。
        #    任务是「模型名称只在输入框内保留一处，不再重复显示独立模型信息」，
        #    而知识库状态改为**输入框下方独立一行**（见 ``render()`` 里的第二次
        #    ``st.bottom``）。若这里再画一条，同一份知识库统计会在一屏出现两遍
        #    —— 正是本次要消灭的"重复信息"。
        #    ⚠️ 信息未丢：``_model_kb_status_html()`` 仍在（被单测直接调用），
        #       只是**不再挂到首屏**。它的模型名部分在改造前就已移交输入框。

        # ⚠️ 2026-12-01（任务书）：**此处原有「离线回放（断网演示 · 非实时）」
        #    折叠面板，现已删除**（它原在六个快捷入口下方、输入框上方）。
        #    改动 = 只删这一个入口：连同块内的局部 ``import`` 与
        #    ``render_replay_case()`` 调用一并移除，首屏下方**不留空白占位/
        #    分隔线/多余间距**。
        #    ⚠️ **未动**（属不同功能，勿与「回放」混淆 —— 后者指离线演示回放）：
        #      · 对话页「历史任务回看」= ``_render_history_replay`` +
        #        ``st.session_state["replay"]``（历史记录页跳转过来时展示）；
        #      · ``ui_render.render_review_receipt``（审查回执，实时回复共用）。


def _render_history_replay() -> None:
    """历史任务回看（从「历史记录」页跳转过来时展示）。"""
    rp = st.session_state.replay
    st.markdown("#### 历史任务回看")
    st.caption(f"时间：{rp.get('created_at')} · 通道：{rp.get('channel')} · 任务 #{rp.get('id')}")
    st.markdown(f"**提问**：{normalize_tildes(rp.get('user_input') or rp.get('user') or '')}")
    # 附件清单：回看时才知道当初喂了哪些材料（只列元信息，不含文件内容）。
    # 与「历史记录」页保持同一措辞，避免同一份记录在两处读起来不一样。
    attachments = [a for a in (rp.get("attachments") or [])
                   if isinstance(a, dict)]
    if attachments:
        st.caption("📎 本次使用的附件：" + "、".join(
            f"{a.get('name')}（{a.get('kind') or '文件'} · {a.get('size') or '—'}）"
            for a in attachments))
    # ⚠️ 2026-11-27 对话体验专项审计 F-1：判据原为 ``len(...) == 6``
    #    —— 那是把"六段"当成了唯一可渲染的格式。实测 20 条真实任务里 10 条
    #    走了六段皮肤、其余走纯文本，同一份界面出现两套观感。现改为
    #    「有可用小节就交给渲染层按内容呈现」，节数判断交给
    #    ``ui_render.ordered_sections``（它负责顺序与空节过滤）。
    if rp.get("sections"):
        render_answer(rp["sections"], rp.get("raw"))
    elif rp.get("raw"):
        md_body(rp["raw"])
    # 任务书 §七：复制条紧跟正文（回看路径也要有——想留一份结论的不止是刚跑完那次）。
    render_copy_bar(plain_answer_text(rp.get("sections"), rp.get("raw")),
                    key=f"replay_{rp.get('id')}")
    # scope="replay"：同一条记录可能既在主区渲染、又在这里回看，
    # 元素 key 必须能区分（见 ui_render._el_key）。
    render_secondary(rp, scope="replay")
    if st.button("关闭回看"):
        st.session_state.replay = None
        st.rerun()
    st.divider()


def _panel_run_sync(prompt: str, phase: str) -> None:
    """记录"当前正在跑什么"到 ``session_state``（**不再驱动右栏**）。

    ⚠️ 2026-11-25 页面重塑（任务书 §三）：右侧任务面板已彻底移除，
    ``status_panel_compact_html()`` 不再被助手页调用，因此本函数写入的
    ``_panel_run`` **没有生产消费者**了。保留它（而不是连写入一起删）的理由：
      · 它是"当前任务阶段"的**唯一会话内快照**，调试与后续中央状态条扩展
        都可能取用（``ui_render._panel_run_snapshot`` 仍按此键读取）；
      · 写入成本极低（一次 dict 赋值），删掉反而丢失一处可用状态。
    ⚠️ 若将来确认长期无用，应连同 ``ui_render._panel_run_snapshot`` 一起删。
    """
    st.session_state["_panel_run"] = {"running": True, "phase": phase, "prompt": prompt}


def _attach_meta(files: dict[str, bytes]) -> list[dict]:
    """附件元信息（**不含字节**），供落库与历史回看。

    ⚠️ 刻意**不落库文件内容**：临时附件是"仅本次任务"的，把二进制写进历史库
    既让库体积失控，也与需求第 4 点"临时文件与长期知识库严格区分"相悖。
    落库的只是"当初用了哪些文件"这一事实（名称/类型/大小），
    足以让回看者知道这次结论是基于什么得出的。
    """
    return [{"name": n, "kind": _attach_kind(n), "size": _fmt_size(len(d)),
             "bytes": len(d)}
            for n, d in (files or {}).items()]


#: V3 阶段四："做事"类状态集合——检索知识库 / 调用工具 / 分析资料，外加
#: 遗留字面量 "tools"（V3 阶段四之前写库的粗粒度值，刷新历史任务时会读出来）。
#: 这几态的共同点是**本地执行、通常很快**，等待说明可以共用一句；
#: 用集合而不是逐个 `if`，是为了新增工具类别时只需在这里补一处。
_WORK_PHASES = {PHASE_KB, PHASE_TOOL, PHASE_ANALYZE, "tools"}


def _phase_sub(key: str, names: list[str]) -> str:
    """给阶段配一句**如实**的等待说明（量级预期，不是倒计时）。

    ``names`` 为本次附件文件名：带 PDF 时综合阶段要全文精读，明显比普通提问久；
    带图片则多一次多模态调用。所以不能对所有任务都说同一句"约 60 秒"。

    ⚠️ V3 阶段二起本函数由**轮询片段**调用（不再在流式回调里），因此必须能从
    持久化数据推导——刷新页面后执行期的闭包变量都不存在了。
    ⚠️ V3 阶段四：状态从粗粒度 3 态细化为 9 态，"做事态"（检索/调用工具/分析资料、
    以及遗留的 "tools"）说明合并为同一句；"理解需求/科研审查"这类极快动作单独给短句。
    """
    expect = _PHASE_EXPECT.get(key)
    if not expect:
        return ""
    # ---- "做事"类：本地解析与检索，通常很快（含 9 态里的三类 + 遗留 "tools"）----
    if key in _WORK_PHASES:
        return "本地解析与检索，通常很快"
    if key == PHASE_PLAN:
        return f"模型要读完任务再拆步骤，通常约 {expect} 秒"
    low = [str(n).lower() for n in (names or [])]
    if any(n.endswith(_PDF_EXTS) for n in low):
        return (f"已注入文献全文，模型需逐段核对，通常约 {expect} 秒"
                "；长论文会更久，属正常")
    if any(n.endswith(_IMAGE_EXTS) for n in low):
        return (f"已把图片交给模型逐张查看，通常约 {expect} 秒"
                "；图片较大或张数多会更久")
    return f"推理模型先思考再成文，通常约 {expect} 秒"


# ===========================================================================
# V3 阶段二：任务提交与后台执行（切页 / 刷新不再中断任务）
#
# 改造前 ``_run_task`` 在页面渲染栈里**同步直调** ``run_agent()``，阶段、轨迹与
# 流式正文全靠同一条调用栈里的 ``st.empty()`` 重绘。后果：``st.switch_page``
# 的本质是"中断当前脚本、跑另一页脚本"，于是**切页 = 任务被丢弃**；失败任务
# 也完全不落库（``save_task`` 只在成功路径调用）。
#
# 现在：提交 → ``task_manager.create``（先落库）→ ``task_worker.submit``（后台
# 线程）→ 立刻返回。任务把事件写进 ``task_events``，本页只负责**轮询读状态**。
# **页面不再是任务生命周期的控制条件。**
#
# ⚠️ 线程边界（本文件最关键的一条）：工作线程**绝不碰** ``st.session_state``
#    （Streamlit 官方明确禁止跨线程访问）——它只写 SQLite；UI 线程只读 SQLite。
#
# ⚠️ 为什么轮询用 ``st.fragment(run_every=)``：Streamlit 原生能力，**零新依赖**，
#    且只重跑这一小块——不重跑整页、不打断用户滚动与其他控件的输入。
#    任务书禁止的是前端 JS 定时器方案，与本机制无关。
# ===========================================================================

#: 当前观察中的任务 id（session_state 键名）。
TASK_KEY = "ahau_task_id"

#: "本回合待定位"的**轮次键**（session_state 键名，2026-12-01 第 68 轮）。
#:
#: 语义是**一次性通行证**：``_run_task`` 在提交成功后写入、``render()`` 最后一步
#: ``pop`` 出来并注入定位脚本 ⇒ 同一回合只会定位一次，且流式期间不再有第二次。
#: ⚠️ 只有"用户提交了新提问"这一条路径会写它（刷新 / 切历史 / 回答收尾都不写）。
SCROLL_TURN_KEY = "ahau_scroll_turn"

#: 轮询间隔（秒）。
#:
#: ⚠️ 2026-11-26 最终阶段优化：**1.0 → 0.25**。
#: 原值 1.0 与写库侧节流（原 0.8s）**串联**，两者都是瓶颈 ——
#: 生产库实测用户可见刷新率仅 **1.24 次/秒**，每次画面追加约 50–100 字，
#: 这正是任务书点名的"一段一段地批量出现"。
#:
#: 取 0.25 的依据（全部为**实测**，非估计）：
#:   · 改造后单轮轮询成本 25.9ms（``status()`` 13.2ms + ``events()`` 12.7ms），
#:     4 次/秒约占单核 10.4%，与写库侧 0.2s 配合把可见刷新率提到约 4 次/秒；
#:   · 与写库间隔（0.2s）**同量级**：再往下压只会重复读到同一份数据，
#:     换来的是 CPU 开销而不是更多信息（0.2s 轮询占单核 13.0%）。
#:   · 4 次/秒已远低于人眼分辨"批次式跳跃"的阈值（每次新增仅约 25–50 字）。
#:
#: ⚠️ 2026-11-28 第 58 轮（用户反馈「一段一段，看起来很割裂」）**0.25 → 0.15**：
#: 上面那条"与写库间隔同量级"的推理**漏了一个共同盲点** —— 决定观感的不是
#: 任一周期本身，而是**读/写两侧的周期比值**：单帧可见新增 ≈
#: ``(读侧间隔 / 写侧间隔) × 单条字数``。比值越大，一帧里跨的批次越多，
#: 越是"停一下、蹦一段"。
#:
#: 实测取证（``_faoscratch/r58_status/``，服务端插桩 + 反节流浏览器 + 矩阵扫掠）：
#:   · fragment 真实间隔中位 **159ms**（声明 150ms，比值 1.06×，**链路本身正常**）；
#:   · 服务端单轮成本 45–52ms ⇒ 读侧不宜低于 ~0.12s（否则服务端成瓶颈）；
#:   · 矩阵扫掠（写侧 4 档 × 读侧 6 档全交叉）实测**每帧可见新增行数**：
#:       改造前 写 0.20s / 读 0.25s ⇒ **0.58 行**
#:       现在   写 0.12s / 读 0.15s ⇒ **0.35 行**（-40%），最大停顿 250→150ms
#:   · ⚠️ **只改写侧不改读侧是净负收益**：写 0.12 / 读 0.25 反而 **0.69 行**
#:     （比值 2.08，单帧跨 2 个批次）。故本值与 ``task_worker._BODY_INTERVAL``
#:     **必须成对调整**，测试里有比值上限守卫（poll/write ≤ 1.6）。
#:
#: 取 0.15 而不是更小：再小就重复读同一份数据（写侧 0.12s 是下限，比值 1.25
#: 已是最优档）；也不是 0.12（与服务端单轮成本 45–52ms 太贴近，易抖动）。
_POLL_SECONDS = 0.15

#: 任务终态集合（轮询到这些状态即停止轮询并做一次收尾处理）。
_TERMINAL = (store.TASK_COMPLETED, store.TASK_FAILED,
             store.TASK_CANCELLED, store.TASK_INTERRUPTED)

# ===========================================================================
# 界面**揭示节奏**（2026-12-01 第 63 轮 · 任务书 §问题三）
# ---------------------------------------------------------------------------
# 症状：「先白屏 → 突然出现一大段 → 之后才逐段输出」。
#
# 归因（**实测，不是猜**；探针 ``_faoscratch/r63_stream/probe_provider_cadence.py``
# 直连真实通道跑了两轮）：
#   · 300 字问答复测：思维链期间**零**正文；思维链一结束，69 个增量在 **0.11s**
#     内**全部**到达（≈633 块/秒）⇒ 一次轮询就把整段画出来 = "突然一大段"。
#   · 1200 字问答复测：``on_delta`` **一次都没触发**（chunks=0），正文走
#     ``app/llm.stream_chat`` 的**非流式兜底** ``on_restart`` 整体替换（37.5s）。
# ⇒ 本网关**不是**逐 token 推送。写库侧节流（0.12s/24 字）和读侧轮询（0.15s）
#   都已是最优档（见 ``_POLL_SECONDS`` 注释），**改它们没用** —— 通道压根没给
#   我们可铺开的增量。
# ⇒ 只能在**界面侧做节奏整形**：一次性到货超过 ``_BURST_CHARS`` 时，按"约
#   ``_REVEAL_TICKS`` 轮追平"的步长揭示（0.15s/轮 ≈ 3 秒铺完），视觉上就是
#   "逐小段输出"；**正常增量流（每轮 < ``_BURST_CHARS``）原样透传，零延迟**，
#   不会把本来就慢的流再拖慢。
# ⚠️ 只整形**显示**，不动库里的正文、不动终态判定、不动收尾逻辑。
# ===========================================================================

#: 单轮新增超过这个字数，就判定为"一大段到货"，改为按节奏揭示。
#:
#: ⚠️ **这不是"假装打字机"**（2026-12-02 与任务书 §流式目标 对齐时的边界说明）：
#:    任务书禁止的是"**把真流式换成假流式**"。这里的判定前提是"**一次轮询（0.15s）
#:    内到货 >120 字**"（≈800 字/秒）—— 数据通道**本来就没有**可铺开的增量
#:    （实测 69 个增量在 0.11s 内全部到达，见上方注释），所以只能在显示层铺开；
#:    而**正常增量流（每轮 <120 字）原样透传、零延迟**，首 token 一到就上屏。
#:    正文的"真流式"由 ``task_worker._EventWriter.body`` 保证（多条增量落库），
#:    并由 ``tests/stream_latency_test.py`` 锁定（首 token 远早于完成、多条增量）。
#: ⚠️ 若要**完全关闭**显示层平滑，把本常量改成一个极大值（如 ``10**9``）即可，
#:    其它逻辑无需改动。
_BURST_CHARS = 120

#: 一大段到货后，约用这么多轮铺完（0.15s/轮 ⇒ 约 3 秒）。
_REVEAL_TICKS = 20

#: 单轮揭示的最小步长（字），保证即使总长很短也能看出"在逐段出"。
_REVEAL_MIN_STEP = 12

#: 揭示进度的会话态键：``{task_id: 已揭示字数}``。
_REVEAL_KEY = "_reveal_len"

#: **滞后上限**（字）：已到达正文与已显示正文之差的最大容忍量（2026-12-01 第 65 轮）。
#:
#: 为什么必须有（真实缺陷 · 用户反馈"生成过程明显卡顿、不流畅"）：
#: 上面那条"每轮只揭 ``1/_REVEAL_TICKS``"的规则在**持续高速到达**时会跟不上 ——
#: 到达 200 字/轮、却只揭 12 字/轮，差距越滚越大：显示越落越远，最后看起来
#: 就像"卡住了"（正文其实早就到齐）。所以剩余量一旦超过本上限，就直接把本轮
#: 步长抬到"一次压回上限"的大小 —— 宁可跳一点，也**不能一直落后**。
_MAX_LAG_CHARS = 400

#: 「首字迟迟不来」的阈值（秒）：超过它就补一句**如实**的说明（2026-12-01 第 65 轮）。
#:
#: 依据是本地真实实测，不是拍脑袋：同一个问题从提问到第一个正文增量约 **24.3 秒**
#: （`_faoscratch/rc65/repro3.out.txt`），而 8 秒已明显超出"正常首字"的体感预期。
#: ⚠️ 只用于换一句"模型推理中，正文稍后出现"，**不预估秒数**（预估就是编造）。
_SLOW_FIRST_BYTE_SECONDS = 8.0

#: 界面状态**只有两种**（2026-11-30 用户要求）。
#:
#: 用户原话：「用户提问后，紧邻用户左下角的 AI 状态仅保留"正在思考中"和
#:           "生成回复中"两种标志，并适当添加动画提高趣味性，可保留时间统计。」
#:
#: ⚠️ 与 ``PHASE_LABEL``（9 个内部阶段）的关系 —— **数据层不动、只折叠展示**：
#:   ``task_events`` 里的 phase 仍是真实阶段（执行轨迹、失败归因、
#:   ``failure._phase_label`` 都依赖它，"状态必须来自真实执行事件"这条不变）。
#:   这里只是把 9 个内部阶段**归并**成 2 个人一眼能看懂的词。
#:
#: 归并口径（按真实事件顺序，不是按文案好看）：
#:   · ``synth`` / ``review`` —— 此刻模型正在写最终正文、或审查正在产出结论，
#:     对用户就是"字在往外走" ⇒ 「生成回复中」；
#:   · 其余一切（理解需求 / 规划 / 检索知识库 / 调工具 / 分析资料 / 判断下一步）
#:     —— 都是"还没有字可看" ⇒ 「正在思考中」。
#:   ⚠️ 为什么把"检索/工具"也算思考而不是"正在工作"：用户要的是两种标志，
#:   而这两类阶段对用户的可感知结果都是"还看不到答案"；把它们单列会让状态在
#:   几秒内跳三次（思考→工作→思考），比一直写"正在思考中"更让人困惑。
_UI_THINK = "正在思考中"
_UI_GEN = "生成回复中"
_UI_GEN_PHASES = (PHASE_SYNTH, PHASE_REVIEW)


def _ui_phase_label(phase: str, status: str = "", *,
                    has_body: bool = False) -> str:
    """内部阶段 → **界面只显示的两句话**（见 :data:`_UI_THINK` 的说明）。

    ``status`` 只用于排队态：任务已建、worker 还没跑起来时给「正在思考中」
    而不是「生成回复中」（此刻确实没有字在生成，不能提前报"生成中"）。

    ``has_body``（第 60 轮）：**正文已经在往外走了** ⇒ 直接判「生成回复中」。
    为什么需要它：首轮现在也能流式（见 :class:`app.stream_gate.AnswerGate`），
    而首轮落在 ``plan`` 阶段；只按阶段名判的话，用户会看到"正文在长、状态却
    写着正在思考中"这种自相矛盾。判据仍是**真实事件**（``task_events`` 里到底
    有没有 ``body``），不是乐观文案 —— 与"状态必须来自真实执行事件"同一口径。
    """
    if status == store.TASK_PENDING:
        return _UI_THINK
    if has_body:
        return _UI_GEN
    return _UI_GEN if phase in _UI_GEN_PHASES else _UI_THINK



def _task_stage_names(record: dict) -> list[str]:
    """从展示记录里取附件文件名（阶段说明要按"带什么文件"分支）。"""
    return [str(a.get("name") or "")
            for a in (record.get("attachments") or []) if isinstance(a, dict)]


def _submit_task(prompt: str, files: dict[str, bytes], record: dict,
                 regenerate_of: int | None = None) -> int | None:
    """把任务交给后台执行。返回 ``task_id``（被并发策略拦下则 ``None``）。

    ⚠️ **先落库再执行**：``task_manager.create`` 会立刻写一行 ``tasks`` 并把
    用户问题写进 ``messages`` —— 提交过就有痕，即使随后进程崩溃也能在
    「历史记录」里查到（改造前失败任务无迹可循）。

    ``regenerate_of``：本次是"对 #N 的重新生成"时传原任务 id（V3 阶段四 #322）。
    仍然**新建任务**，原任务与其结果原样保留（任务书 §六.3"不与原任务冲突"）。
    """
    sid = st.session_state.session_id
    ok, conflict = task_manager.can_start(sid)
    if not ok:
        # 每会话单任务：如实提示，**不静默排队、也不重复调用模型**。
        cid = (conflict or {}).get("id")
        cq = str((conflict or {}).get("user_input") or "")[:24]
        st.warning(f"本会话还有一个任务正在执行（#{cid}：{cq}…）。"
                   "请等它跑完，或先停止它——系统不会重复调用模型。")
        return None

    task_id = task_manager.create(
        sid, prompt, attachments=record.get("attachments") or None,
        regenerate_of=regenerate_of)
    started = task_worker.submit(
        task_id,
        session_id=sid,
        prompt=prompt,
        files=files,
        auto_ingest=bool(st.session_state.get("auto_ingest", False)),
        history=_chat_context_for_session(),
    )
    if not started:
        # 同一任务已有活跃线程（按钮连点）→ 不重复执行、不重复计费。
        st.warning("该任务已在执行中，未重复启动。")
        return None
    record["task_id"] = task_id
    # ⭐ 2026-11-28 第 59 轮截图验收（真实缺口，非探针 bug）：
    # ``_elapsed_since`` 只认 ``started_at`` / ``created_at`` 两个键。
    # 第 51 轮只在 ``_record_from_task``（刷新/切页重建那条路径）补了它们，
    # **漏了本条活体路径** —— ``_run_task`` 构造 record 时 task_id 还没生成、
    # 时间戳也无从得知，提交成功后这里若不回填，**正在跑的那一轮**（也就是
    # 用户最常盯着看的那一轮）"已等待"就恒为 ``0 秒``。
    # 实测复现（探针 ``r59_elapsed_root.py``，同一任务两个形态）：
    #     带时间戳 = 307.0 秒 ／ 不带 = 0.0 秒。
    # 值原样取库里的列 —— ``store.create_task`` 写入后 ``started_at`` 不再变
    # （全库唯一写入点），保持时间戳**单一来源**，不在页面侧另造一份。
    snap = task_manager.status(task_id) or {}
    record["started_at"] = snap.get("started_at")
    record["created_at"] = snap.get("created_at")
    st.session_state[TASK_KEY] = task_id
    # 附件字节留在本次浏览器会话里，供**失败后恢复**用（库里只落元信息）。
    # 刷新后字节丢失——届时只能恢复到"文件名已知、需重选文件"，这一点如实说明。
    cached = st.session_state.setdefault("_task_files_bytes", {})
    cached[task_id] = dict(files or {})
    return task_id


def _record_from_task(task_id: int) -> dict:
    """由库中任务行构造一条**展示记录**（刷新/切页后恢复用）。

    ⚠️ 展示记录的字段名必须与页面渲染路径一致（``sections``/``raw``/``guard``/
    ``credibility``/``attachments``）——渲染层读的是这些键，不是库里的列名。
    """
    t = store.get_task(task_id) or {}
    return {
        "task_id": task_id,
        "user": t.get("user_input") or "",
        "sections": t.get("sections"),
        "raw": t.get("raw") or "",
        "steps": t.get("steps") or [],
        "evidence": t.get("evidence") or [],
        "retrieval": t.get("retrieval") or {},
        "guard": t.get("guard"),
        "credibility": t.get("credibility"),
        "protocol": t.get("protocol"),
        # F 块：统计图**规格**（真实数字，非 SVG），渲染层现画。
        "charts": t.get("charts") or [],
        # F 块：报告导出产物清单（save_report 生成的文件名/格式/字节数）。
        "reports": t.get("reports") or [],
        "attachments": t.get("attachments") or [],
        "channel": t.get("channel"),
        "task_status": t.get("status"),
        # V3 阶段四 #322：该任务是不是"对某任务的重做"（刷新后重建对话时，
        # 这个关系必须还在 —— 否则刷新一次"重做"标记就消失，用户会以为
        # 自己看错了。来源是 messages.meta，不是 tasks 表）。
        "regenerate_of": task_manager.regenerate_of(task_id),
        # V3 阶段三：未完成任务（失败/取消/中断）的说明文案随记录带出，
        # 这样刷新后重建的对话里，失败任务照样显示"为什么失败"，
        # 而不是一片空白或伪装成正常回答。
        "error": t.get("error"),
        # ⭐ 2026-11-27 第 51 轮截图验收发现（真实缺口，非探针 bug）：
        # ``_elapsed_since`` 只认 ``started_at`` / ``created_at`` 两个键，
        # 而本函数**两个都没带** ⇒ 由库重建出来的记录（刷新/切页回来的那一轮）
        # 让底部状态行的"已等待 N"恒为 ``0 秒``，即 ``_elapsed_since`` 的
        # docstring 声称的"刷新/切页后重新进入也能给出**正确**的已运行时长"
        # 在这条路径上并没有兑现。补上这两个时间戳（值原样取库里的列）。
        "started_at": t.get("started_at"),
        "created_at": t.get("created_at"),
    }


def _sync_history_from_db() -> None:
    """从库**重建当前会话的对话**（V3 阶段三 · 需求第五.1/五.2）。

    为什么必须做
    ------------
    改造前 ``session_state.history`` 初始恒为 ``[]``（刻意不与库同步，理由见
    ``ui_nav.bootstrap_session``：共享单实例下怕评委互见）。后果是**浏览器刷新后
    当前会话的已完成对话全部消失**，只剩"还在跑的那条任务"被补回来 ——
    这正违背任务书开篇那句"对话记录必须成为**稳定的数据**，而不是某个页面
    的临时显示内容"。

    现在为什么可以放心重建
    ----------------------
    V3 阶段三起每个访客有**自己的会话**（``?sid=``，见
    ``ui_nav._resolve_session_from_url``），库里的记录按 ``session_id`` 过滤后
    只含本访客自己的提问 —— "互见"的前提已经不存在，因此可以安全地从库重建。

    重建时机（用 ``_history_owner`` 标记，避免每轮 rerun 重复查库）
    ------------------------------------------------------------
      · 刷新（``session_state`` 被清空）+ 同一 URL ``sid`` → 重建，对话重现；
      · 界面内切换会话（新建/打开历史会话）→ owner 不匹配 → 重建新会话的对话；
      · 同一会话内普通 rerun → owner 一致 → **跳过**（省查询、保住执行中记录的
        内存态如附件字节）。
    """
    sid = st.session_state.session_id
    if st.session_state.get("_history_owner") == sid:
        return
    # 取该会话的任务（倒序），翻成**时间正序**用于对话展示（旧的在上、新的在下）。
    tasks = list(reversed(store.list_tasks(sid, limit=50)))
    recs: list[dict] = []
    for t in tasks:
        rec = _record_from_task(t["id"])
        status = t.get("status")
        rec["task_status"] = status
        if status in (store.TASK_FAILED, store.TASK_CANCELLED,
                      store.TASK_INTERRUPTED):
            # 未完成任务：把状态说明带进记录，供结果区显示（不伪装成正常回答）。
            rec["error"] = t.get("error") or task_manager.status_label(status)
        recs.append(rec)
    st.session_state.history = recs
    st.session_state["_history_owner"] = sid


def _active_task_id() -> int | None:
    """取"本会话当前要观察的任务 id"（没有活跃任务则 ``None``）。

    两条来源（缺一不可）：

      ① ``session_state`` 指针 —— 正常流程（同一次浏览器会话内，含切页）；
      ② **数据库里的活跃任务** —— 浏览器刷新会**重建会话、清空 session_state**，
         只靠 ① 就会把在跑的任务"忘掉"。此时按 ``session_id`` 从库里找回来：
         工作线程属于**进程**，不随页面刷新消失，任务照旧在跑。

    ⭐⭐ 2026-11-28 第 57 轮（用户实测缺陷：「模型思考中点击新建对话跳转不过去，
       点击历史记录里的对话也跳不过去」）—— **本条是那个缺陷的根因**。

    ⚠️ 根因（CDP 探针 `_faoscratch/r57_bugs/r57_nav_probe.py` 实测钉死）：
       改造前 ① 的判据只有"**该 task_id 在库里存在**"（``task_manager.status``
       非空），**完全没有校验它属于哪个会话**。于是：
         · 用户在会话 B 提问 → ``TASK_KEY`` = B 的 running 任务；
         · 接着点「新建对话」/ 点侧栏别的会话 → ``session_id`` 已换成新值，
           可 ``TASK_KEY`` 还指着 B 的任务；
         · 本函数返回那个**跨会话的** task_id ⇒ :func:`render` 里
           ``_ensure_live_record(active_id)`` 把它**当成本会话的记录**追加进
           ``history`` ⇒ 主区照旧渲染 B 的消息与倒计时。
       实测表现（截图 `shots/bug1_after_newchat.png`）：URL 的 ``sid`` 已变成
       新会话、侧栏「新会话（0 条任务）」也切过去了，**主区却仍是旧会话的
       提问 + 正在生成** —— 用户看到的正是"跳转不过去"。

    ✅ 修法：把 ① 的判据收紧为"**存在 且 归属当前会话**"。
       ``task_manager.status()`` 本来就返回 ``session_id``（``store.get_task_status``
       的 SELECT 里已有该列），直接比对即可，**不新增任何查询**。
       归属不符时**连同指针一起清掉**（不清就会每轮都再查一次库、且永远不匹配）。

    ⚠️ 为什么不清「②」的兜底：刷新场景下 ``TASK_KEY`` 为空，靠 ② 按
       ``session_id`` 反查本就**天然带归属**（``latest_active(sid)`` 只查本会话），
       这条路径无需改动、也不能删 —— 删了刷新就丢进度。
    """
    sid = st.session_state.get("session_id")
    tid = st.session_state.get(TASK_KEY)
    if tid:
        snap = task_manager.status(int(tid))
        # ⚠️ 判据必须是「存在 且 归属当前会话」，缺一不可：
        #   · 只判存在 → 就是被修掉的跨会话串味；
        #   · 只判归属 → 任务被删时会误留脏指针。
        if snap and str(snap.get("session_id") or "") == str(sid or ""):
            return int(tid)
        # 任务不存在，或属于别的会话 → 指针作废（两种情况都要清）。
        st.session_state.pop(TASK_KEY, None)
    act = task_manager.latest_active(st.session_state.session_id)
    if act:
        st.session_state[TASK_KEY] = int(act["id"])
        return int(act["id"])
    return None


def _history_record(task_id: int) -> dict | None:
    """在 ``history`` 里找该任务的展示记录（没有则 ``None``）。"""
    for item in reversed(st.session_state.history):
        if item.get("task_id") == task_id:
            return item
    return None


#: 会话态"轮次计数"（第 68 轮滚动锚点用，见 :func:`_next_turn_key`）。
_TURN_SEQ_KEY = "_turn_seq"

#: 记录上承载轮次键的字段名（跟着 record 走 ⇒ 后续 rerun 里能取回同一个键）。
_TURN_KEY_FIELD = "_turn_key"


def _next_turn_key() -> str:
    """取本轮提问的**轮次键**（提问锚点 DOM id 的后缀，第 68 轮）。

    ⚠️ 为什么不用 ``task_id``：提问气泡是在 ``_submit_task`` **之前**渲染的，那时
       task_id 还不存在；而锚点又必须落在气泡**之前**（否则定位方向反了）。
    ⚠️ 为什么不用 ``history`` 下标：``history`` 有上限（``list_tasks(limit=50)``），
       几十轮后下标会**重复** ⇒ 新提问可能与旧轮拿到**同一个键** ⇒ 前端脚本的
       幂等判据（``window.__ahuScroll.key``）误判成"同一轮已定位过"，新提问不再定位。
    ⚠️ 为什么键里带 ``sid``：切到新会话后计数从 1 重新开始，若键只有 ``t1``，
       就会与上一个会话的 ``t1`` **撞键** —— 浏览器侧的 ``done`` 标志还在，
       新一轮的定位会被直接跳过（"重置"这条验收就挂了）。
    """
    n = int(st.session_state.get(_TURN_SEQ_KEY) or 0) + 1
    st.session_state[_TURN_SEQ_KEY] = n
    sid = str(st.session_state.get("session_id") or "")
    return f"{sid[:8] or 'nosid'}-t{n}"


def _turn_key_of(item: dict, index: int) -> str:
    """取某条记录**渲染时**该用的轮次键。

    新提问记录带 ``_turn_key``（:func:`_next_turn_key` 写入）⇒ 原样返回，
    与提交那一刻注入的定位脚本**同键**；从库重建的记录没有该字段（刷新/切会话
    重建，那条路径**不定位**）⇒ 退回下标键，仅作 DOM id 用。
    """
    key = item.get(_TURN_KEY_FIELD)
    return str(key) if key else f"h{index}"


def _ensure_live_record(task_id: int) -> dict:
    """保证 ``history`` 里有一条**对应该任务**的展示记录，并返回它。

    ⚠️ 刷新场景的关键：``bootstrap_session`` 里 ``history`` 恒为 ``[]``（刻意
    不与数据库同步，避免共享单实例的评委互见）。若这里不按任务 id 重建记录，
    刷新后界面会"有任务在跑但什么都没显示"——需求要求的"用户问题完整存在 /
    任务进度可以恢复"就落空了。
    """
    rec = _history_record(task_id)
    if rec is not None:
        return rec
    rec = _record_from_task(task_id)
    st.session_state.history.append(rec)
    return rec


def _consume_terminal(task_id: int, record: dict) -> None:
    """任务收尾后**只处理一次**：把结果并进展示记录、处理附件与多轮上下文。

    ⚠️ 为什么必须"只一次"：轮询每秒跑一遍，若不设标记，成功路径会把附件反复
    清空、把同一轮对话**反复追加**进多轮上下文（上下文很快被撑爆）。
    """
    if st.session_state.get("_v3_handled") == task_id:
        return
    snap = task_manager.status(task_id) or {}
    status = snap.get("status") or ""
    task = store.get_task(task_id) or {}
    prompt = record.get("user") or ""
    record["task_status"] = status

    if status == store.TASK_COMPLETED:
        # 审查类结果（依据 / Guard / 可信度 / 方案预审）由**工作线程**在收尾时
        # 一并算好落库（见 ``task_worker._default_finalize``），这里只**读**——
        # 所以任务一旦收尾，库里就是完整可读的最终态，不依赖界面是否回来。
        record["steps"] = task.get("steps") or []
        record["evidence"] = task.get("evidence") or []
        record["guard"] = task.get("guard")
        record["credibility"] = task.get("credibility")
        record["protocol"] = task.get("protocol")
        record["charts"] = task.get("charts") or []
        record["reports"] = task.get("reports") or []
        record["sections"] = task.get("sections")
        record["raw"] = task.get("raw") or ""
        record["channel"] = task.get("channel")
        record["retrieval"] = task.get("retrieval") or {}
        st.session_state.plan = task.get("sections")
        # 任务**成功**后消费掉本次附件。实测缺陷（CDP 复现）：不清空的话附件会
        # 一直留在暂存区 → 页面重跑时附件面板再次出现 → 用户下一个**无关**提问
        # 被静默带上上一轮的文件，正是需求禁止的"串到其他任务"。
        _stage_attachments({})
        if record["raw"]:
            _append_chat_context(prompt, record["raw"])
    else:
        # 失败 / 取消 / 中断：**保留附件**并把问题放回输入框，让用户确认后再发。
        # 刻意不自动重发（``pending_prompt`` 不用于重试）——失败多半是额度/网络
        # 问题，立刻重试大概率再失败，白白多烧一次调用；用户也可能想借机改问题。
        # 预填 + 保留附件 = 想重发只需按一次回车（与改造前一致的行为契约）。
        task_files = (st.session_state.get("_task_files_bytes") or {}).get(task_id) or {}
        _stage_attachments(task_files)
        st.session_state["_prefill_text"] = prompt
        record["error"] = snap.get("error") or task_manager.status_label(status)

    st.session_state["_panel_run"] = {"running": False}
    st.session_state["_v3_handled"] = task_id
    # ⚠️ 2026-12-01 第 68 轮：**收尾路径不再挂任何滚动标记**（需求变更，不是回归）。
    #    第 63 轮在这里标记"定位正文末尾"、第 67 轮改成"定位正文首行"，两版都是
    #    "回答完再拽一次画面"；第 68 轮把定位时机整体前移到**提问提交**
    #    （见 ``_run_task`` 里的 ``_scroll_turn_q``），并明确要求"回答结束 /
    #    折叠面板渲染都不得再动人"。这里若继续挂标记，就是每轮**第二次**强制定位，
    #    直接违反"每回合最多一次"。
    st.session_state.pop(TASK_KEY, None)
    # 附件字节用掉即释放，避免长期占用内存。
    (st.session_state.get("_task_files_bytes") or {}).pop(task_id, None)


def _toggle_trace(key: str) -> None:
    """翻转"执行详情展开态"（``st.button`` 的 ``on_click`` 回调）。

    ⚠️ **必须是回调**，不能写成 ``if st.button(...): st.session_state[k] = ...``：
    后者改的是本轮**已读出**的局部变量副本，于是"点击那一轮"渲染出来的还是
    旧状态 —— 用户看到的是"点了没反应，要再点别的地方才出现"。实测
    （``probe_r51_expand.py``）用 ``if`` 写法时展开延迟为 ``None``（永不展开），
    改 ``on_click`` 后展开/收起均为 **0.31s**。
    ⚠️ 键名带 ``task_id``：多个任务并存时各自独立，不互相串（同 ``_render_rename_box``
    的 ``key`` 带 ``sid`` 是同一教训）。
    """
    st.session_state[key] = not bool(st.session_state.get(key))


@st.fragment(run_every=_POLL_SECONDS)
def _trace_toggle_button(task_id: int, collected: list) -> None:
    """「执行详情」倒三角（``st.button`` 的 ``on_click`` 回调）。

    ⚠️ 全站只有这一个展开入口：消息流里的阶段行已删（见 _live_fragment）。
    ⚠️ 展开态必须存 ``session_state``：调用方是 ``@st.fragment(run_every=)``，
       把 ``open`` 放局部变量会被 0.25s 轮询自动收起
       （``probe_r51_risks.py`` P3 实测：存入后重跑 14 次仍 ``open=True``）。
    ⚠️ 用 ``on_click`` 回调而不是 ``if st.button(...): 改状态``：
       后者改的是**本轮已读出的局部值**，展开内容要等下一次重跑才出现
       （探针实测 ``expand_delay_s=None`` = 点了没反应）。
       ``on_click`` 在本轮脚本重跑**之前**执行，故本轮即可见新值
       （实测展开/收起延迟均 0.31s）。
    ⚠️ 轨迹为空时**不渲染入口**（§6.3「执行轨迹为空时…可隐藏展开入口
       或给出简洁空状态」）：第一步还没跑完就挂一个点不动的箭头，
       用户点开只会看到空白 —— 那是假功能。

    ⭐ 2026-11-28 第 58 轮：从 ``_bottom_bar`` 抽出，供 ``_live_status_row``
       （对话流内）复用 —— 状态行与它的倒三角必须**同进同退**，两处各写一份
       必然漂移成"状态在对话里、箭头还在底部"。
    """
    _trace_key = f"trace_open_{task_id}"
    opened = bool(st.session_state.get(_trace_key))
    if not collected:
        return
    st.button(
        "▴" if opened else "▾",
        key=f"trace_toggle_{task_id}",
        width="stretch",
        on_click=_toggle_trace,
        args=(_trace_key,),
        help="展开/收起执行详情",
    )


def _live_status_row(task_id: int, record: dict, phase: str, status: str,
                     events: list) -> None:
    """**对话流内**的执行状态行（2026-11-28 第 58 轮，用户实测反馈）。

    为什么从 ``st.bottom`` 搬到这里
    ------------------------------
    用户原话：「你最下面的那个正在生出成果以及后面那一串字，你紧挨着用户信息
    形成一问一答那种形式，你不要就是单独的在最下面生成，交互性不好。」

    改造前状态行钉在 ``st.bottom``（视口最底部、输入框正上方），而正文在
    对话流靠上的位置 —— 两者之间隔着大片空白，于是"我正在回答你的这个问题"
    这个关系在视觉上**断了**：状态像一条全局页脚，而不是对这条提问的响应。
    搬进 ``with st.chat_message("assistant")`` 后，顺序变成
    「用户提问 → 状态行 → 正文」，与最终形态「提问 → 回答」同构，
    生成过程中就不再是两截割裂的东西。

    ⚠️ **此函数只在 ``_live_fragment`` 里调用**（即 AI 气泡内部）。不要再在
       ``st.bottom`` 里画一份 —— 那正是第 51 轮合并掉的"状态画两遍"。
    ⚠️ 取数与 ``_bottom_bar`` 完全同源（``task_events`` 里 kind=phase/step 的
       真实载荷），不另造一套任务记录（任务书 §6.3）。
    """
    n_steps = sum(1 for ev in events if ev.get("kind") == "step")
    # 第 60 轮：正文是否已经**真的开始往外走** —— 决定显示「生成回复中」还是
    # 「正在思考中」。首轮现在也能流式（闸门放行），此时阶段名仍是 ``plan``；
    # 不按真实 body 事件判的话会出现"正文在长、状态却写着正在思考中"。
    has_body = any(ev.get("kind") == "body" for ev in events)
    # 展开详情要复用**同一份**真实步骤（任务书 §6.3「不要另造一套任务记录」）。
    collected = [ev.get("payload") or {}
                 for ev in events if ev.get("kind") == "step"]
    _trace_key = f"trace_open_{task_id}"
    opened = bool(st.session_state.get(_trace_key))

    col_text, col_toggle = st.columns([9, 1], vertical_alignment="center")
    with col_text:
        # ⚠️ 真实已运行时长 + 本阶段预期 → 让"长任务在跑"可见（2026-11-25 修复）。
        # ``_elapsed_since`` 从 ``started_at`` 算，不是累计的会话态变量 ——
        # 刷新/切页后重新进入也能给出**正确**的已运行时长（持久化数据推导）。
        # ⚠️ ``label`` 按**真实任务状态**给（任务书 §7 逐态映射）：
        #    排队中不能显示"正在规划任务"（那是误报，阶段事件还没产生）。
        # ⭐ 第 65 轮（用户反馈"生成过程明显卡顿、不流畅"）：**首字迟迟不来时给如实说明**。
        #   本地实测（`_faoscratch/rc65/repro3.out.txt`）：同一个问题从提问到第一个
        #   正文增量约 **24.3 秒** —— 其中约 10 秒是模型在正文前的内部推理，
        #   这段时间界面只有阶段名在跳，很容易被读成"卡死了"。
        #   ⚠️ 只说"正在推理、正文稍后出现"，**不承诺具体秒数**（那就是猜）。
        expect = _PHASE_EXPECT.get(phase)
        # ⚠️ 说明文字走 ``note``，**绝不许覆盖 ``expect``**：``expect`` 的契约是
        #    "预期秒数"，状态行会拿它做 ``elapsed > expect * 2`` 的数值比较；
        #    塞字符串进去会在运行期抛 TypeError 把整条状态行打成红框
        #    （2026-12-01 用户实测崩溃，见 ``_bottom_bar_html`` 的 docstring）。
        note = ""
        if (status == store.TASK_RUNNING and not has_body
                and _elapsed_since(record) >= _SLOW_FIRST_BYTE_SECONDS):
            note = "模型推理中，正文稍后出现"
        st.markdown(
            _bottom_bar_html(
                phase, _task_stage_names(record), n_steps,
                elapsed=_elapsed_since(record),
                expect=expect,
                note=note,
                done=status != store.TASK_RUNNING,
                # 2026-11-30：界面只显示两种标志，排队态同样归到「正在思考中」
                # （此刻不转圈 —— done=True 给静态点，表示"还没开始动"）。
                # 2026-12-01（第 60 轮）：正文已在往外走就直接算「生成回复中」。
                label=_ui_phase_label(phase, status, has_body=has_body),
            ),
            unsafe_allow_html=True,
        )
    with col_toggle:
        _trace_toggle_button(task_id, collected)
    # ⭐ 展开后的执行详情（任务书 §6.3）：**复用现有轨迹组件**，不另造一套。
    # ⚠️ 2026-11-28 第 58 轮：执行详情跟着状态行走（搬进对话流后才能这样）——
    #    用户点倒三角是想"就地看着它做了什么"，展开内容出现在**被点的那一行
    #    正下方**才符合预期；留在底部会变成"点了上面、下面长出来"。
    if opened and collected:
        render_trace(collected, expanded=True, pending_note=True)


def _bottom_bar() -> None:
    """底部区（``st.bottom``）的**停止操作**。

    任务书原文：「输入框固定在对话页面底部……右下角：发送按钮；**执行期间根据
    状态显示停止操作**。」本函数就是那半句的落点。

    ⭐ 2026-11-28 第 58 轮（用户实测反馈）—— **职责收窄为只渲染停止按钮**：
    「正在生成结果 · 已等待 N 秒」那行文字与倒三角已搬进对话流
    （见 :func:`_live_status_row`），理由是它钉在视口最底部时，与正文之间隔着
    大片空白，用户看不出"这是在回答我上面那个问题"。
    用户在被问及"停止按钮怎么放"时明确选择「只搬状态文字」——即
    **停止按钮留在输入框正上方**，这样回答再长，停止按钮也始终点得到。

    为什么停止按钮仍放 ``st.bottom`` 而不是消息流里
    ----------------------------------------------
    ``st.bottom`` 是 Streamlit 1.67 的**底部容器**：实测（``probe_bottom_geo``）
    它与原生 ``st.chat_input`` **同在一个容器内**（DOM ``inputInsideBottom=true``），
    容器钉在视口底部（几何 737→908），主区滚动内容止于其上方 —— 也就是说
    「停止操作」和「发送按钮」天然处在**同一水平带**，无需任何 ``position:fixed``。
    放在消息流里则相反：用户往上翻历史时，停止按钮会跟着滚出视野，想取消得先
    找回来（那正是"执行期间要能随时停"想避免的）。

    ⚠️ **调用顺序即位置**：实测（``probe_bottom_order``）先调 ``st.bottom`` 再调
    ``st.chat_input`` → 停止按钮在输入框**上方**；反序则在下方。``render`` 里
    ``_bottom_bar()`` 必须排在 ``_chat_input_block()`` 之前，否则它会跑到
    输入框下面（挡住发送按钮那侧）。

    ⚠️ 为什么是 ``st.fragment(run_every=)`` 而不是每次都画：本函数要随任务推进
    **自动更新**（任务结束时按钮消失）。fragment 只重跑自己，不重跑整页、不打
    断用户滚动与输入（与 ``_live_fragment`` 同一机制，零新依赖、无前端 JS 定时器）。

    ⚠️ **每次运行都必须写一次 ``st.bottom``**（空闲时写空占位），不能"无活跃任务
    就提前 return"——原因见函数体内那段注释（Streamlit 1.67 的 fragment 外部
    容器规则；违反时「停止执行」按钮整条失效）。空占位本身不可见，所以欢迎态
    不会因此多出一条空状态栏，"不放空栏"这个目标仍然成立。
    """
    task_id = _active_task_id()
    snap = (task_manager.status(task_id) or {}) if task_id else {}
    status = snap.get("status") or ""
    # ⚠️⚠️ 硬约束（2026-11-25 真实浏览器验收实测踩到，别再"优化"回去）：
    # **无论有没有活跃任务，本片段每次运行都必须进入 `st.bottom` 写一次**
    # （空闲时写一个空的 `st.empty()` 占位）。
    #
    # 为什么：Streamlit 1.67 规定 fragment 只能写入「上一次**全量运行**也写过」
    # 的外部容器（`st.bottom` / `st.sidebar`）；否则片段自己的定时重跑会抛
    # ``StreamlitInvalidLayoutContextError``。
    #
    # 而"提交第一条消息"这条路恰好踩中：提交那一轮是
    #   欢迎态 → 写 `pending_prompt` → `st.rerun()`
    # 重跑之后才由 `_run_task()` 建任务，**但本函数的调用点在建任务之前**
    # （见 `render()`：`_bottom_bar()` 早于 `_run_task`/`_live_fragment`），
    # 那一瞬 `_active_task_id()` 仍为 None —— 旧写法在此直接 `return`，
    # 于是**整轮全量运行里从没写进 `st.bottom`**，1 秒后片段重跑即崩。
    # 后果不是"少个装饰"，而是**「停止执行」按钮永不出现**（§七.5 点名的
    # "执行期间根据状态显示停止操作"整条失效）。
    with st.bottom:
        if not task_id or status in _TERMINAL:
            # 空闲 / 已收尾：只占位、不渲染可见元素（欢迎态不会多出一条空状态栏）。
            st.empty()
            return
        # ⭐ 2026-11-28 第 58 轮：这里**只留停止按钮**。
        # 「正在生成结果 · 已等待 N 秒 · ▾」那部分已搬进对话流
        # （`_live_status_row`，在 AI 气泡内、紧贴用户提问）。用户明确选择
        # 「只搬状态文字」—— 停止按钮留在此处，回答再长也始终点得到。
        #
        # ⚠️ 按钮宽度从 `width="stretch"` 改为默认：不再与状态行同排组成三栏，
        #    单独一行时 stretch 会撑满整个底部区宽度（一条横贯屏幕的蓝条），
        #    与"进入时紧凑、不抢视线"不符。
        if st.button("停止执行", key=f"stop_{task_id}"):
            task_manager.cancel(task_id)
            st.rerun(scope="app")


def _elapsed_since(record: dict) -> float:
    """任务已运行秒数（**由真实时间戳算**，不是编造的百分比）。

    ⚠️ 为什么要有这个（2026-11-25 真实缺陷驱动）：任务 #11 在综合阶段静默了
    **362.87 秒**（流式断流 → 300s 读超时干等 → 63s 非流式兜底），而界面全程
    只有一句静态的"正在生成结果" —— 用户合理判定为卡死并关掉了页面（任务其实
    在后台跑完了）。**"在跑"必须能被看见**，这是它存在的唯一理由。

    起点优先取 ``started_at``（worker 真正开始执行那一刻），缺失才退回
    ``created_at``（排队也算等，如实计入）。时间戳解析失败返回 ``0.0``
    —— 宁可显示"刚刚"，也不编造一个假耗时。
    """
    from datetime import datetime
    for key in ("started_at", "created_at"):
        raw = (record or {}).get(key)
        if not raw:
            continue
        try:
            t0 = datetime.fromisoformat(str(raw))
        except (ValueError, TypeError):
            continue
        delta = (datetime.now() - t0).total_seconds()
        # 负数（时钟回拨/时区错位）一律归 0，不显示"-3 秒"这种荒唐值。
        return max(0.0, delta)
    return 0.0


def _fmt_elapsed(seconds: float) -> str:
    """把秒数格式化成"1分23秒"这种可读形态（不显示小数，避免每秒跳动刺眼）。"""
    total = int(seconds)
    if total < 60:
        return f"{total} 秒"
    mins, secs = divmod(total, 60)
    if mins < 60:
        return f"{mins} 分 {secs:02d} 秒"
    hours, mins = divmod(mins, 60)
    return f"{hours} 小时 {mins:02d} 分"


def _bottom_bar_html(phase: str, names: list[str], n_steps: int,
                     elapsed: float = 0.0, expect: int | None = None,
                     *, done: bool = False, label: str | None = None,
                     note: str = "") -> str:
    """底部状态行的 HTML（纯展示；倒三角与"停止执行"是旁边那两个控件）。

    ⭐ 2026-11-27 第 51 轮（任务书 §6.1）：形态由「浅蓝底矩形卡片」改为
    **一条紧凑状态行** ——
        ● 正在分析研究任务          00:18   ▾
    左侧 = 三点**圆周运动**指示器（``.ahu-orbit``）+ 状态文字；
    右侧 = **真实**耗时 + 唯一的倒三角（倒三角由调用方渲染，见 ``_bottom_bar``）。

    ⚠️ 2026-11-25 的"已等待"计时**保留**（真实缺陷驱动，见 ``_elapsed_since``）：
    原实现只有一句静态阶段文案，遇到长任务（本项目推理模型综合阶段实测
    静默近 6 分钟）在用户眼里与"卡死"无法区分。现在把**真实已运行时长**
    显示在阶段旁，并给出"超过预期"的如实提示。
    ⚠️ 但它从"蓝色药丸徽标"改为**弱灰等宽数字**（§6.1「不要保留厚重背景卡片」）
    —— 文案「已等待 N 分 M 秒」一字未减（``tests/app_test.py`` 有断言锁它），
    仍是等宽数字防跳动。

    ``expect`` 为该阶段的预期秒数（来自 ``_PHASE_EXPECT``）。**只做如实提示**：
    超时不等于出错（推理模型思维链长短差异很大），故文案是"比通常更久，仍在运行"，
    而不是"失败/重试" —— 不制造虚假的紧迫感，也不假装进度。
    ⚠️⚠️ ``expect`` **只能是数值**（本函数会拿它做 ``elapsed > expect * 2`` 比较）。
    2026-12-01 真实缺陷（用户截图，任务 #14 现场）：第 65 轮加"首字迟迟不来时的
    如实说明"时，图省事把说明文字**塞进了这个参数**
    （``expect = "模型推理中，正文稍后出现"``）⇒ 首字超过
    ``_SLOW_FIRST_BYTE_SECONDS`` 时执行 ``float > str * 2`` ⇒
    ``TypeError: '>' not supported between instances of 'float' and 'str'``
    ⇒ **整个状态行崩成红框**。而本地实测首字 9.5~24.3 秒，**几乎每个真实任务
    都会命中**（静态 grep 断言抓不住类型错配，故本次补了真机渲染回归）。
    说明文字改走 ``note``（见下），``expect`` 从此只承载数值。

    ``note``：首字迟迟不来时的**如实说明**（"模型推理中，正文稍后出现"）。
    ⚠️ 它渲染在 ``.ahu-bottom-text`` **内部**、样式为从属小字：状态行只允许
    "状态文字 + 计时"两个子级（第 57 轮定的单行结构，``app_test`` 有硬断言），
    所以说明是文字块内的一部分，**不是第三个块**；且它不是第三种"状态标志"
    （那两个标志由 ``label`` 承载，只有两种）。

    ``done``：是否**不转圈**（画静态单点 ``.ahu-orbit.done``）。
    ⚠️ 真实可达的取值来源（2026-11-27 第 51 轮截图验收时核对，别按字面想当然）：
      · ``status == PENDING``（已建任务、worker 还没开始）→ ``done=True``
        —— 排队中确实"还没在动"，给静态点 + ``label="等待执行"`` 才是如实；
        若此时让它转圈，用户会以为已经开始跑，与 §7「不得误报」同一口径。
      · ``status == RUNNING`` → ``done=False``，三点转圈。
      · **终态（完成/失败/取消/中断）本函数不渲染** —— 见下面 ``return`` 那处：
        收尾态的如实呈现归**消息区**（正文 / 失败归因+重试入口 / "已被取消" /
        "已中断" / 执行轨迹折叠标题里的"已完成 N 步"），底部不再常驻一条
        "执行完成"，因为 §6.1 明确禁止"重复的状态提示"，而一条在任务早已结束后
        仍挂着的完成条正是那种重复。
    ⚠️ 因此本函数 ``done`` 分支**不是死代码**（PENDING 可达），但它的语义是
    "不该转圈"，**不是**"任务已收尾" —— 两者在 PENDING 上分岔
    （收尾 = 不再显示；排队 = 显示但不转圈）。
    ⚠️ 该参数是**必须**的：本函数在改写时曾漏加它、函数体却已引用 ``done``，
    会在运行期抛 ``NameError``（静态检查看不出来，因为变量名合法）。
    实测（``probe_r51_expand.py`` Q14，独立页校验 CSS）：``.done`` 下
    ``animation-name = none``、连抓 5 帧 ``transform`` 全为 ``none``
    ⇒ 收尾/排队态确实静止，动画不会残留。

    ``label``：状态文字。不传则按 ``phase`` 走 :func:`_ui_phase_label`
    （**只有「正在思考中」/「生成回复中」两种**，2026-11-30 用户要求）。
    ⚠️ 历史：改造前这里是 ``PHASE_LABEL.get(phase)`` 的 9 态文案，并在右侧
    再排一句 ``sub``（"已完成 N 步…"）。两句都撤了：状态区只留两种标志，
    进度与偏慢说明移到 ``title``（悬停可见），信息不丢、界面不吵。
    ⚠️ 为什么需要它（任务书 §7 的"真实任务状态"表要求逐态如实）：
    ``phase`` 只描述"执行到哪一阶段"，**不描述任务状态**。任务处于
    ``pending``（尚在队列、worker 还没开始）时，最后一个 phase 事件可能还停在
    ``plan`` ⇒ 界面会显示"正在规划任务"，属**误报**（§7「等待模型/服务响应：
    不得误报为工具执行中」是同一口径的另一面）。故 ``_bottom_bar`` 按真实
    ``tasks.status`` 优先给 ``label``。
    """
    if label is None:
        label = _ui_phase_label(phase)
    # ⚠️ 2026-11-30：状态行里那句**副标题撤掉了**（用户要求"只保留两种标志"）。
    #    它原来是第三种"状态描述"（"已完成 N 步，本地执行通常很快"/"推理模型先
    #    思考再成文…"），随阶段跳变、又长又碎。信息本身没删 —— 挪进 ``title``
    #    悬停可见；``_phase_sub`` 函数**保留**（``failure``/测试仍按它断言）。
    sub = _phase_sub(phase, names)
    if phase in _WORK_PHASES and n_steps:
        # 与消息流里的阶段行同一口径：数的是**已跑完的步骤**，不是编造的百分比。
        sub = f"已完成 {n_steps} 步，本地执行通常很快"
    # 计时：始终显示"已等待 N"（哪怕只等了几秒）—— 一个持续在变动的数字
    # 本身就在证明"它还活着"，这正是"防误判卡死"最便宜的信号。
    timer = f'<span class="ahu-bottom-timer">已等待 {escape(_fmt_elapsed(elapsed))}</span>'
    # 超时提示：**缩短**主文案，完整说明移到 ``title``（悬停可见）。
    # ⚠️ 2026-11-27 第 51 轮截图验收修正：原实现把「本阶段通常约 15 秒，已超出
    #    较多但仍在校验范围内，可继续等待或点右侧停止」整句塞进状态行 ⇒ 实测
    #    单行被撑到 200+ 字符，右侧倒三角被挤到很远处，与 §6.1「紧凑、轻量」
    #    及 §9「不出现横向溢出」冲突。
    #    现改为：状态行里只留**短标记**（"·偏慢"），完整那句放 ``title``。
    #    ⚠️ 但「已超出较多但仍在校验范围内」这句**必须仍在源码里**——
    #    ``tests/app_test.py`` 有断言锁它（"长等待不误报为失败"的语义锚点）。
    #    故它作为 ``title`` 的内容保留，语义与断言都不破。
    slow_tip = ""
    if expect and elapsed > expect * 2:
        slow_tip = (f"本阶段通常约 {expect} 秒，已超出较多但仍在校验范围内，"
                    "可继续等待或点右侧停止")
    # 首字迟滞的如实说明（``note``）：与"偏慢"提示**并存** —— 两者说的不是一回事
    # （一个是"本阶段比通常久"，一个是"模型还在推理、正文还没开始来"）。
    note_html = (f'<em class="ahu-bottom-note">{escape(note)}</em>' if note else "")
    # 悬停提示：偏慢说明 + 阶段补充（原本排在状态行右侧的 sub）= 一处 title。
    # ⚠️ 这两句**不是**状态标志，所以只能出现在 title 里 —— 用户要的是
    #    "一眼只有两种标志"，而不是"两种大字 + 三行小字"。
    tip = "　".join(p for p in (slow_tip, sub) if p)
    # 三点圆周动画（§6.2）：仅在**活动**状态渲染这个转动的组件。
    # 收尾态（完成/失败/停止，任务书 §7）改画静态圆点 ``.ahu-orbit.done``
    # —— 由 CSS 停掉动画并只留一个灰点，"停止动画"这条验收项就在这里落地。
    orbit = ('<span class="ahu-orbit done"><i></i></span>' if done
             else '<span class="ahu-orbit"><i></i><i></i><i></i></span>')
    # 「正在思考中」后面跟三个**依次点亮**的点（CSS 错峰 opacity），
    # 「生成回复中」改用文字流光 —— 两种标志各有自己的动作，一眼能分清
    # "它在想"还是"它在写"。``done``（排队/收尾）时不加动效。
    dots = ""
    if label == _UI_THINK and not done:
        dots = '<span class="ahu-think-dots"><i></i><i></i><i></i></span>'
    kind = "is-gen" if label == _UI_GEN else "is-think"
    return (
        f'<div class="ahu-bottom-bar {kind}"'
        f'{f" title={chr(34)}{escape(tip)}{chr(34)}" if tip else ""}>'
        f'{orbit}'
        # 单行结构（任务书 §6.1 的目标形态 ``● 正在思考中   00:18``）：
        # 左侧 = 动画指示器 + 状态文字，右侧 = 真实耗时；倒三角由调用方渲染。
        '<span class="ahu-bottom-text">'
        f'<b>{escape(label)}</b>{dots}{note_html}'
        '</span>'
        f'{timer}'
        '</div>'
    )


def _pace_reveal(task_id: int, body: str) -> tuple[str, bool]:
    """把**一次性到货**的正文按稳定节奏揭示（任务书 §问题三）。

    返回 ``(本轮应显示的前缀, 是否已揭示到最新全文)``。

    ⚠️ **只在"一大段同时到货"时才限速**：正常流式每轮只多出十几二十字
       （``< _BURST_CHARS``）⇒ 直接全上，**不引入任何额外延迟**。
    ⚠️ 正文**变短**（``on_restart`` 走 ``replace_body`` 整体替换）时进度跟着
       回退，不会卡在旧长度的位置显示半截。
    ⚠️ 进度存在 ``session_state``：本函数由 ``st.fragment(run_every=)`` 反复调用，
       放局部变量每轮都会归零（同 ``_trace_toggle_button`` 的教训）。
    """
    marks = dict(st.session_state.get(_REVEAL_KEY) or {})
    shown = int(marks.get(task_id, 0))
    n = len(body)
    if n <= shown:
        # 没有增长，或正文被整体替换成更短的版本 → 进度对齐到真实长度
        shown = n
    elif (n - shown) > _BURST_CHARS:
        # 一大段同时到货：本轮只揭示一部分，约 _REVEAL_TICKS 轮铺完
        step = max(_REVEAL_MIN_STEP, (n - shown) // _REVEAL_TICKS)
        # ⚠️ 滞后上限（第 65 轮 · 用户反馈"卡顿不流畅"）：上面的"1/20 铺开"在
        #    持续高速到达时永远追不上（到达 200 字/轮 vs 揭 12 字/轮），
        #    差距越滚越大 ⇒ 观感就是"越出越慢、最后像卡住"。
        #    剩余量超过 _MAX_LAG_CHARS 时，把本轮步长抬到"一次压回上限"。
        if (n - shown) > _MAX_LAG_CHARS:
            step = (n - shown) - _MAX_LAG_CHARS + _REVEAL_MIN_STEP
        shown += step
    else:
        # 正常的增量流：原样透传，零延迟
        shown = n
    marks[task_id] = shown
    st.session_state[_REVEAL_KEY] = dict(list(marks.items())[-8:])
    return body[:shown], shown >= n


#: 「思考中」实时块最多展示的**尾部字数**（2026-12-02 本轮专项）。
#:
#: 为什么是"尾部 + 限长"而不是"全部"：
#:   · 思维链实测可长到 5538~13371 字（``probe_e2e_timing`` / ``probe_stream_shape``），
#:     全量塞进一个 **每 0.15 秒重跑一次**的 ``st.fragment`` 会让每轮重绘都拖着几 KB
#:     HTML 走（轮询越密代价越大）；
#:   · 用户要看的是"它在动、在往前推"，不是逐字读内部思考；
#:   · 取**尾部**是因为思维链是顺序增长的，最新进度在末尾。
#: 480 字 ≈ 屏幕上 4~5 行，足够看出"内容在变"。
_THINK_TAIL = 480


def _live_think_block(think: str) -> None:
    """渲染「思考中」实时块 —— 把**真实增长**的思维链显示出来。

    ⭐ 本轮（2026-12-02）针对用户原话「点完发送后空白等待 → 整段文字突然出现」
       的界面侧修复。后端把 ``reasoning_content`` 单独成一路（``think`` 事件，
       见 ``task_worker._EventWriter.think``），这里负责显示。

    ⚠️ **与正文严格分离**（任务书 §7「内部决策话术不得进正文」）：
       · 数据上：正文只由 ``body`` 事件折叠，本函数永不写回 body；
       · 视觉上：独立容器 + "思考中"标题 + 浅底灰字（``.ahu-think-live``），
         与正文的排版截然不同，用户不会把它当成回答。
    ⚠️ ``escape``：思维链可能含 ``<``、``&`` 等字符，未转义会破坏页面结构。
    ⚠️ 不显示"百分比/进度条"：思维链长度与剩余时间**没有**稳定关系，
       画进度就是编造（同 ``.ahu-think-dots`` 的设计底线）。
    """
    tail = think[-_THINK_TAIL:]
    head = "…" if len(think) > _THINK_TAIL else ""
    st.markdown(
        '<div class="ahu-think-live">'
        f'<div class="ahu-think-live-h">思考中 · 已推理 {len(think):,} 字</div>'
        f'<div class="ahu-think-live-b">{escape(head + tail)}</div>'
        '</div>',
        unsafe_allow_html=True,
    )


@st.fragment(run_every=_POLL_SECONDS)
def _live_fragment(task_id: int) -> None:
    """执行中的任务活动区：读 ``task_events`` 渲染**真实**状态与正文。

    ⭐ 2026-11-28 第 58 轮（用户实测反馈）：**状态行搬回消息流**。
    「正在生成结果 · 已等待 N 秒 · ▾」这行现在画在本函数的 AI 气泡**顶部**，
    紧跟用户提问 —— 于是生成期间就是「提问 → 状态 → 正文」，与最终形态
    「提问 → 回答」同构，不再是"上面正文、下面页脚"两截割裂的东西。
    改造前它钉在 ``st.bottom``；再往前（第 51 轮之前）它也在消息流里，当时是
    因为与页脚那条**重复**才被合并掉的 —— 本轮是把它整体搬回来（页脚那边同步
    删掉，不是又画两遍）。

    ⚠️ 本函数保留/新增的职责（一条不少）：
      · **状态行**（``_live_status_row``）—— 阶段文字 + 三点动画 + 真实耗时
        + 唯一倒三角 + 展开详情；
      · 正文**流式呈现**（``body``）—— §7「流式生成答案：消息正文正常流式呈现」；
      · **「思考中」实时块**（``think``，2026-12-02 新增）—— 正文还没到时把真实
        增长中的思维链显示出来，填掉"白屏"，见 ``_live_think_block``；
      · 收尾态的如实文案（"任务已完成，正在整理结论…" / 失败原因）；
      · 终态处理（``_consume_terminal`` + 整页重跑，把结果交给主渲染路径）。

    🚫 **渲染纪律（2026-12-02 立规矩，禁止回退）**：
      ① 只重跑本 fragment，**绝不** ``st.rerun()`` 整页（那会打断滚动与输入）；
      ② 每轮只读一次库、只画一次气泡，**不按 token 重画**（会闪烁且拖慢）；
      ③ 正文**只增不改**地往下接（增量 ``body`` 事件），不要"先显示占位再整体替换"，
         除了 ``on_replace`` 明确要求作废重来那一种情况。

    ⚠️ 本函数是 ``st.fragment``：**只重跑自己**，不重跑整页——用户在此期间的
    滚动位置与其他控件的输入不会被每秒打断。轮询读的是**数据库**（工作线程写
    进去的），不是任何跨线程共享的内存对象，因此不存在"读到半截状态"的问题。
    """
    record = _history_record(task_id)
    if record is None:
        return
    snap = task_manager.status(task_id) or {}
    status = snap.get("status") or ""
    events = task_manager.events(task_id)

    phase = PHASE_PLAN
    for ev in events:
        if ev.get("kind") == "phase":
            phase = (ev.get("payload") or {}).get("phase") or phase
    # ⚠️ 正文**就地折叠**，不再单独调 ``task_manager.resumed_body()``：
    #    上面已经把该任务的全部事件读进来了，再查一次库等于同一条 SQL 跑两遍
    #    （实测多花约 15ms）。轮询间隔压到 0.25s 后这个重复读会被放大 4 倍，
    #    所以顺手去掉。折叠口径仍走 ``store.fold_body_events``（单一来源）。
    body = store.fold_body_events([ev for ev in events if ev.get("kind") == "body"])
    # ⭐ 2026-12-01 第 63 轮（任务书 §问题三）：**揭示节奏整形**。
    #    本网关常把整段正文一次性到货（实测见 ``_BURST_CHARS`` 上方注释），
    #    原样渲染就是"先攒一大段再一次性吐出"。这里只整形**显示**：
    #    正常增量流零延迟，一大段到货时按约 3 秒铺开。
    body_shown, revealed = _pace_reveal(task_id, body)
    # ⭐ 2026-12-02（本轮"空白等待"专项）：**思维链单独取一路**（``think`` 事件）。
    #    它不参与 ``_pace_reveal``（那是正文的节奏整形），也**永不并入 body**：
    #    正文只由 ``body`` 事件构成（后端两条通道独立，见
    #    ``task_worker._EventWriter.think``）。折叠口径同正文，复用同一个函数。
    think = store.fold_body_events([ev for ev in events if ev.get("kind") == "think"])

    with st.chat_message("assistant"):
        if status not in _TERMINAL:
            # 只同步"当前在跑什么"的会话内快照（驱动状态行取阶段），不画 UI。
            _panel_run_sync(record.get("user") or "", phase)
            # ⭐⭐ 2026-11-28 第 58 轮（用户实测反馈）—— **状态行就在这里**。
            #
            # 用户原话：「你最下面的那个正在生出成果以及后面那一串字，你紧挨着
            # 用户信息形成一问一答那种形式，你不要就是单独的在最下面生成，
            # 交互性不好。」
            #
            # 改造前这行钉在 ``st.bottom``（视口最底部、输入框正上方），正文却在
            # 对话流靠上处 —— 中间大片空白 ⇒ "我在回答你上面那个问题"这层关系
            # 在视觉上断了，状态像一条全局页脚。搬进 AI 气泡后顺序变成
            # 「用户提问 → 状态行 → 正文」，与最终形态「提问 → 回答」同构。
            #
            # ⚠️ 状态行必须在正文**之前**渲染（阶段/耗时在上，内容在下），
            #    否则它会跑到流式正文下面，反而更像页脚。
            # ⚠️ 只在**非终态**画：收尾后由主渲染路径接管（见调用点下方），
            #    终态还挂一行"正在生成"就是 §6.1 禁止的重复状态提示。
            _live_status_row(task_id, record, phase, status, events)
        elif status == store.TASK_COMPLETED:
            st.caption("任务已完成，正在整理结论…")
        else:
            st.caption(f"{task_manager.status_label(status)}，正在整理…")
        if not body_shown and think:
            # ⭐ 2026-12-02：**正文还没到**时先画"思考中"实时块。
            #    这正是用户抱怨的"空白等待"那一段（基线 T2 实测 97.0s / 62.0s，
            #    期间气泡里只有一行状态）。现在把已经在真实增长的思维链显示出来。
            #    ⚠️ 正文一到就让位（``not body_shown``）：回答才是主体，思考是过程。
            _live_think_block(think)
        if body_shown:
            # 活体正文带行尾光标（2026-11-30）：告诉用户"还在写"，而不是等它
            # 突然铺满一屏。终态走主渲染路径，那里**不带**光标（见 md_body 注释）。
            # ⚠️ 2026-12-01 第 63 轮：光标改看 ``revealed`` —— 任务已终态但节奏
            #    还没铺完时**仍然带光标**，否则会出现"字在长、光标已消失"的怪相。
            md_body(body_shown, caret=(status not in _TERMINAL) or not revealed)

    if status in _TERMINAL:
        # ⭐ 2026-12-01 第 63 轮（任务书 §问题三）：**节奏没铺完就先别收尾**。
        #    若这里直接 ``_consume_terminal`` + 整页重跑，剩余那一大截会跟着终态
        #    一次性铺满 —— 节奏整形等于白做。下一轮（0.15s 后）继续揭示，
        #    追平后立刻走原来的收尾路径（逻辑未改）。
        if not revealed:
            return
        _consume_terminal(task_id, record)
        # 终态后整页重跑一次：把结果交给**主渲染路径**（六段 / 依据 / 审查 /
        # 可信度 / 导出提示都在那里），并让下一轮不再注册轮询片段。
        st.rerun(scope="app")


#: 「零产出」任务的**失败分类 → 用户可读说明**（2026-12-01 第 65 轮 · 缺陷 P0）。
#:
#: 为什么要分类而不是一句话：改造前无论什么原因，界面都只给
#: 「本次回答没有产出正文内容。可重新提问，或在输入框补充更具体的任务目标。」
#: —— 而真实原因至少有三种（模型本轮空返回 / 预算用尽 / 动作不可执行），
#: 它们的**处置方式不同**：前者重试即可，后者要拆小任务。
#: 任务书 §一.4 要求"失败必须分类，禁止静默失败"。
#:
#: ⚠️ 分类值只能来自 ``retrieval.empty_result``（由 ``agent_core`` 按真实账目写入），
#:    界面**不得**自己猜原因 —— 猜就是编造。
_EMPTY_ANSWER_NOTES = {
    "model_empty_plan": (
        "本次没有得到回答：模型在「规划」这一步既没有写正文，也没有给出可执行的"
        "工具动作（失败分类：模型空返回）。这通常与你的操作无关，直接重试一般即可恢复；"
        "若反复出现，把问题写成一个更具体的任务再试。"
    ),
    "budget_exhausted": (
        "本次没有得到回答：请求预算在执行中途就用尽了，没能生成正文"
        "（失败分类：预算用尽）。可直接重新提问；若连续出现，说明问题偏大，"
        "建议拆成几个更小的任务分别提问。"
    ),
}


def _empty_answer_note(record: dict) -> str:
    """零产出任务的说明行：**有分类就照实说，没分类就退回中性文案**。"""
    info = ((record.get("retrieval") or {}).get("empty_result") or {})
    text = _EMPTY_ANSWER_NOTES.get(str(info.get("category") or ""))
    if text:
        return f'<div class="meta">{text}</div>'
    # 旧数据 / 未走到分类点：保持既有文案，不编造原因（如实优先）。
    return ('<div class="meta">本次回答没有产出正文内容。'
            '可重新提问，或在输入框补充更具体的任务目标。</div>')


def _cred_caption(record: dict) -> str:
    """结果行：通道 · 可信度等级 · 知识库摘要（全部取**真实**值，不编造）。

    ⚠️ 2026-11-26 阶段 2 修正（任务书 §3.3「不得弱化到不可见」）：
    改造前本函数恒返回字符串，调用点（``_render_task_result``）靠
    ``if not incomplete:`` 决定不显示 —— 于是**失败 / 取消 / 中断的任务
    连"通道"和"检索命中情况"都看不到**。这与任务书 §3.3「保留…检索状态…
    不得删除或弱化到不可见」冲突，也和同函数内 ``render_secondary``
    （无守卫，照常渲染折叠块）口径不一致。

    但**直接去掉守卫**也不对：失败任务往往 ``channel`` 为空、没有检索，
    无条件渲染会输出 ``通道：—`` 这种占位噪音（违反"不编造"）。

    故改为**按真实内容判定**：三项全空 → 返回 ``""``（调用方不渲染）；
    只要有一项真实信息（通道已知 / 有可信度 / 有检索摘要）就照实给出。
    失败任务因此能显示"走到哪一环、检索到了什么"，这正是用户判断
    失败原因需要的信息。
    """
    ch = record.get("channel") or ""
    kb = _retrieval_summary(record.get("retrieval"))
    cred = record.get("credibility")
    has_cred = isinstance(cred, dict) and bool(cred.get("level"))
    # 三项全无 → 没有任何可如实陈述的信息（常见于"提交即失败"的任务）
    if not ch and not kb and not has_cred:
        return ""
    ch_part = f"通道：{ch or '—'}"
    kb_part = f" · 知识库：{kb}" if kb else ""
    if has_cred:
        # ⚠️ 第 66 轮 BUG-003：正文为空时**不给等级**。C 级的对外标签是「依据不足」，
        #    写在空回答旁边会被读成"答了但没依据"，而事实是**没有回答**（等级本身
        #    在 ``credibility.assess`` 已封顶到 C，这里只是不再把 C 说成一档质量）。
        if cred.get("has_body", True) is False:
            return f"{ch_part} · 可信度 未评（本次没有正文可评级）{kb_part}"
        label = cred.get("label") or ""
        tail = f"（{label}）" if label else ""
        return f"{ch_part} · 可信度 {cred['level']} 级{tail}{kb_part}"
    return f"{ch_part}{kb_part}"


def _render_regenerate(record: dict) -> None:
    """「重新生成」按钮（V3 阶段四 · #322）。

    任务书 §六.3 的三条硬要求，逐条对应到实现：
      ① **不与原任务冲突** —— 重新生成是**新建一个任务**（新 task_id），
         原任务与其结果**原样保留**；新任务在 ``messages.meta`` 里记
         ``regenerate_of`` 指向原任务，界面据此显示"这是对 #N 的重做"。
      ② **按钮重复点击不能启动多次** —— 采用**两层防重**：
         · 界面层：若本会话已有活跃任务，按钮**不渲染**（改为提示先等/先停）；
         · 数据层：``task_manager.can_start`` + ``task_worker.submit`` 的
           "同 task_id 已有活跃线程即返回 False" 兜底（连点也只会起一个）。
      ③ **不误删已生成内容** —— 全程只做 INSERT，**不删不改**任何既有行。

    ⚠️ 附件**不自动继承**：附件字节只在本浏览器会话内存里（库里只存元信息），
    若原任务用了附件而字节已释放，直接重发会得到一个"没有附件的重做"——
    那与用户预期不符。因此带附件的任务：**不提供按钮**，改为提示用输入框
    重发（附件面板会保留暂存，语义清楚）。
    """
    task_id = record.get("task_id")
    if not task_id:
        return
    # 带附件的任务：不提供一键重做（理由见 docstring）。
    if record.get("attachments"):
        st.caption("该任务使用了附件。如需重做，请在下方输入框重新提交"
                   "（附件仍在暂存区，不会自动丢失）。")
        return

    # 已有活跃任务时不渲染按钮 —— 这是"防重复点击"的第一层，
    # 也如实说明原因（不静默失败）。
    active = _active_task_id()
    if active:
        st.caption(f"本会话有任务正在执行（#{active}），完成或停止后才能重新生成。")
        return

    # 已有重做任务时如实列出（不隐藏、也不阻止再重做一次）。
    redos = task_manager.regenerations_of(int(task_id))
    if redos:
        ids = "、".join(f"#{r['task_id']}" for r in redos)
        st.caption(f"已重新生成过：{ids}")

    origin = task_manager.regenerate_of(int(task_id))
    if origin:
        st.caption(f"↳ 本任务是 #{origin} 的重新生成。")

    if st.button("重新生成", key=f"regen_{task_id}"):
        prompt = record.get("user") or record.get("user_input") or ""
        if not prompt:
            st.warning("找不到原提问内容，无法重新生成；请在输入框重新提交。")
            return
        # ⚠️ 不从这里直接落库：把意图交给主流程（与手输**同一条链路**）——
        # 这样"建任务→提交后台→轮询渲染"只有一处实现，不会出现两套行为漂移。
        # ⭐ 2026-12-01 第 66 轮 BUG-005 连带修正：成功后附件暂存区会被清空
        #    （见 ``_consume_terminal``，防串到下一个无关提问）。而"重新生成"
        #    提交的是**同一个问题** —— 若原任务是"分析我上传的表格"，此刻暂存区
        #    已空，提交前校验会把它当成"需要文件却没给"拦下。
        #    ⇒ 把原任务缓存的附件字节**原样放回**（同一浏览器会话内可取回；
        #      刷新后字节已丢，那时被拦下并提示重新选文件是**正确**的处理）。
        cached = (st.session_state.get("_task_files_bytes") or {}).get(int(task_id)) or {}
        if cached:
            _stage_attachments(cached)
        st.session_state["pending_prompt"] = prompt
        st.session_state["_pending_regenerate_of"] = int(task_id)
        st.rerun()


def _failure_render_inputs(task_id: int, record: dict) -> dict:
    """为失败归因凑齐**真实素材**（任务书 §六.4 的"数据来源"落点）。

    取三样，全部来自库（不依赖本次渲染的 session_state，故刷新后同样可算）：
      · ``error`` —— 记录里已带的 ``tasks.error``；
      · ``steps`` —— 库里的执行轨迹（#323 起失败任务也会落库；
        旧记录没有则退化成"没有已完成步骤"的如实口径）；
      · ``events`` —— ``task_events``，用于取"出事前最后的阶段"与"已流出正文"。
    """
    steps = record.get("steps")
    if not isinstance(steps, list) or not steps:
        steps = (store.get_task(task_id) or {}).get("steps") or []
    events = task_manager.events(task_id)
    return {"error": record.get("error") or "", "steps": steps, "events": events}


def _render_partial_note(record: dict) -> None:
    """取消 / 中断时的**部分成果**如实说明（V3 阶段四 · #323）。

    这两类不是"失败"，但对用户的效用一样：他需要知道「跑成了几步、
    已生成的正文留没留下」。数据不足时**不写**这句，而不是写一句空话。
    """
    facts = None
    task_id = record.get("task_id")
    if task_id:
        ins = _failure_render_inputs(int(task_id), record)
        facts = failure.facts_from_events(ins["error"], ins["steps"], ins["events"])
    if not facts or not facts.get("kept"):
        return
    bits = []
    if facts["done_steps"]:
        bits.append(f"已完成 {facts['done_steps']} 步")
    if facts["body_kept"]:
        bits.append(f"已生成的正文（约 {facts['body_chars']} 字）保留在上方")
    if bits:
        st.caption("已保留的部分工作：" + " · ".join(bits) + "。")


def _render_failure(record: dict) -> None:
    """失败任务的**分环节反馈**（V3 阶段四 · #323，任务书 §六.4）。

    任务书原话要求明确回答四件事，本函数逐条对齐：

      ① **哪个环节失败** —— 优先用失败步骤的工具名归因（"正在分析资料"）；
         没有失败步骤（如模型通道就挂了）则用**出事前最后一条真实阶段事件**。
         两者都没有就**不写环节**（不猜）。
      ② **是否已经完成部分工作** —— 列真实已跑成的步数（含失败步骤明细）。
      ③ **是否保留中间结果** —— 步骤与已流出正文分别如实报数。
      ④ **是否可以重试** —— 由**错误分类**决定，并说明"不能直接重试时先做什么"。
         （"一律建议重试"是错的：密钥错了重试一百次也一样。）

    ⚠️ 改造前这里只有一句 ``Agent 执行失败：<翻译>`` —— 正是任务书点名
    禁止的"只显示一个笼统的执行失败"。
    """
    task_id = record.get("task_id")
    ins = _failure_render_inputs(int(task_id), record) if task_id else {
        "error": record.get("error") or "", "steps": record.get("steps"), "events": []}
    facts = failure.facts_from_events(ins["error"], ins["steps"], ins["events"])

    st.error(f"任务执行失败：{facts['friendly']}")

    # ① 哪个环节失败（有据才写，无据省略）
    if facts.get("stage"):
        st.markdown(f"**失败环节**：{facts['stage']}"
                    + ("（由失败步骤归因）" if facts.get("stage_source") == "step"
                       else "（由最后一条执行阶段归因）"))

    # ② 已完成的部分工作（逐条列出失败步骤，便于定位）
    if facts.get("failed_steps"):
        lines = []
        for s in facts["failed_steps"]:
            tool = f"［{s['tool']}］" if s.get("tool") else ""
            detail = f" —— {s['detail']}" if s.get("detail") else ""
            lines.append(f"- 第 {s['idx']} 步 {s['description']}{tool}{detail}")
        st.markdown("**失败步骤**：\n" + "\n".join(lines))

    if facts.get("partial_work"):
        st.caption(f"已完成的部分工作：{facts['done_steps']} 步"
                   + (f"（其中 {facts['reused_steps']} 步为复用已有检索结果）"
                      if facts.get("reused_steps") else "")
                   + "——它们的执行轨迹保留在下方折叠区。")
    else:
        st.caption("尚未有步骤完成（失败发生在工具执行之前）。")

    # ③ 是否保留中间结果
    if facts.get("body_kept"):
        st.caption(f"中间结果：已生成的正文（约 {facts['body_chars']} 字）保留在上方，"
                   "未随失败丢弃。")
    elif facts.get("partial_work"):
        st.caption("中间结果：本次尚未产出正文（失败发生在综合成文之前），"
                   "但执行轨迹已保留。")
    else:
        st.caption("中间结果：本次没有可保留的中间产物。")

    # ④ 是否可以重试（含"不能直接重试时先做什么"）
    if facts.get("retryable"):
        st.info(f"**可以重试**。{facts['retry_hint']}")
        st.caption("已为你保留本次附件，并把提问放回输入框——确认后可直接按回车重发。")
    else:
        st.warning(f"**不建议直接重试**。{facts['retry_hint']}")
        st.caption("已为你保留本次附件，并把提问放回输入框（如需改完配置后再发）。")

    for note in facts.get("notes") or []:
        st.caption(note)


def _looks_like_broken_sections(raw: str) -> bool:
    """判断正文**本该是六段、但没写齐**（供"是否提示结构异常"的判据）。

    为什么需要它（2026-11-26 最终阶段优化）
    --------------------------------------
    动态回答策略生效后，"整篇没有六段"是**预期正常态** —— 简单问答本就不该
    分六段。若继续按"不是六段就报警"，用户问"叶绿素的化学式"也会收到一条
    "模型未输出完整六段结构"的假警告（把正确行为报成缺陷）。

    真正该提示的只有一种情况：**模型显然在按六段写，但没写完/写乱**
    （出现 1 个或多个六段标记，却不齐全）。那时用户看到的是缺卡的半成品，
    提示"结构不完整"是有用信息。判据用 ``parser`` 的**同一套**行首识别
    （`iter_section_headings`），保证与渲染/校验口径一致 —— 不另写一套正则。

    边界（如实）：只出现 1 个六段标记也可能是"模型恰好用了这个词当小标题"，
    但那时提示"结构不完整"仍不算错（正文确实没有完整结构），故不额外区分。
    """
    matches = parser.iter_section_headings(raw or "")
    if not matches:
        return False        # 整篇无六段标记 → 模型按内容选了别的形式，正常
    found = {m.group(1).strip() for m in matches}
    return not set(SECTIONS).issubset(found)


#: ⛔ 2026-12-02 第 69 轮（v2 §一）**已删除**：知识库空手时的固定来源声明。
#:
#: 原实现（2026-11-30 用户要求）有三件套：
#:   · 提示词 ``prompts._NO_KB`` **逐字**要求模型写
#:     「此次未在知识库检索到相关资料或相关资料较少，以下内容为综合各方权威来源」；
#:   · 界面常量 ``KB_FALLBACK_TEXT`` 存同一句，用于"模型漏写时兜住"；
#:   · ``_needs_kb_fallback()`` 判定何时在答案上方补一条提示条。
#:
#: v2 §一 的**反例第一条点名的就是这句**（"知识库此前已检索过、无相关命中"
#: 「此次未在知识库检索到相关资料，以下内容为综合各方权威来源」）——
#: 用户要的是"正文第一句就是答案"，而不是先听一段系统状态汇报。
#: 检索状态本来就有地方说：``ui_render.render_secondary`` 的「检索状态」折叠面板
#: （含 ``NOT_CALLED_TEXT`` / 命中数 / 模式），那里才是它的家。
#:
#: ⚠️ **诚实性没有被牺牲**：面板仍如实展示"无命中 / 命中不足 / 库为空 / 检索失败"，
#: 只是不再把这行字塞进回答正文里复读一遍。要恢复这个提示条，先回来改这一段
#: 与 ``prompts._CHANNELS`` 的「例外一」，两者必须同时改口径。


def _render_task_result(record: dict) -> None:
    """渲染一条**已收尾**的任务记录（回答 + 依据 + 审查 + 可信度）。

    数据全部来自库（经 ``_consume_terminal`` 并进展示记录，或由
    ``_sync_history_from_db`` 从库重建）——因此本函数在"正常完成"与
    "刷新后恢复"两种情况下行为完全一致。

    V3 阶段三：按 ``task_status`` 分情况说话，**不把取消/中断说成"执行失败"**
    （三种情况的成因与用户可采取的动作都不同）。
    """
    status = record.get("task_status") or store.TASK_COMPLETED
    incomplete = status in (store.TASK_FAILED, store.TASK_CANCELLED,
                            store.TASK_INTERRUPTED)

    # ⭐ 2026-12-01 第 67 轮（用户实测反馈）：**正文首行锚点**。
    #    它是本气泡内容里的**第一个元素**（在来源声明与正文之前）—— 需求是
    #    "回复完定格在回复内容**首行**"，锚点就得落在正文顶部；第 63 轮时它埋在
    #    "正文结束 / 折叠面板开始"的分界线上（定位到**末行**），已按需求迁走。
    #    ⚠️ 位置比取数更关键：锚点若落在正文之后，定位方向就变成"往下找末行"，
    #       与需求相反（``app_test`` 的静态守卫按"正文渲染之前"钉住）。
    #    ⚠️ 每条已收尾回答各埋一个（id 带 task_id），长历史下互不串。
    answer_head_anchor(record.get("task_id") or record.get("id") or "")

    # ⛔ 2026-12-02 第 69 轮（v2 §一）：原先这里在正文之前插一条"知识库空手"的
    #    来源声明（``_render_kb_fallback_note``）。v2 要求"正文第一句就是答案"，
    #    该提示条已删除，检索状态改由下方 ``render_secondary`` 的折叠面板承担
    #    （见文件上方那一段删除说明）。此处不再向正文插入任何系统状态文字。

    # ⚠️ 2026-11-27 对话体验专项审计 F-1：判据原为 ``len(...) == 6``（魔数）。
    #    六段是"复杂科研规划类任务"的一种呈现方式，**不是**渲染的前置条件：
    #    只要解析出了可用小节就交给渲染层按内容呈现，它自己决定要不要标题、
    #    要不要跳过空节（见 ``ui_render.ordered_sections``）。
    if not incomplete and record.get("sections"):
        render_answer(record["sections"], record.get("raw"))
    elif record.get("raw"):
        md_body(record["raw"])
        # ⚠️ 2026-11-26 最终阶段优化：**非六段是预期正常态，不再无条件报警**。
        #
        # 改造前这里无条件弹 ``st.warning("模型未输出完整六段结构，已显示原文。")``
        # —— 当时六段是全局强制格式，"不是六段"确实异常。但动态回答策略生效后，
        # 简单问答**本就不该有六段**（问"叶绿素的化学式"回一句话才是对的），
        # 此时弹警告等于把"正确的行为"报成缺陷，用户每次都会看到一条假警告。
        #
        # 新判据：**只有"该有六段却没写齐"才提示** —— 正文里出现了六段标记
        # 但**不齐**（写了一半、顺序错乱），那才是真的结构异常。若整篇连一个
        # 六段标记都没有，说明模型按内容选择了别的形式，如实渲染原文即可。
        if not incomplete and _looks_like_broken_sections(record["raw"]):
            st.warning("模型输出的结构不完整（六段标记只出现了一部分），已显示原文。")
    elif incomplete:
        # 未完成任务（清空/中断）没有正文：只给状态说明，不显示占位符 ——
        # 状态条（下方 elif 分支）已说明"已取消/已中断"，这里再放一行文字是重复。
        pass
    else:
        # ⚠️ 2026-12-01 第 65 轮（真实缺陷 P0 · 用户截图「本次回答没有产出正文内容」）：
        #    改造前这里是一句**固定套话**，把三种完全不同的原因压成同一句话 ——
        #    用户既不知道发生了什么，也不知道该不该重试（任务书 §一.4 要求失败**分类**，
        #    且判据只能来自真实落库字段）。现在按 ``retrieval.empty_result.category``
        #    给出对应说明；**没有分类就退回通用文案**（不臆测原因）。
        st.markdown(_empty_answer_note(record), unsafe_allow_html=True)

    # ---- 任务书 §七：复制条（2026-11-27 对话体验专项审计 F-2）----
    # 位置：正文下方操作区**左侧起始**（先于「重新生成」，见下方调用次序）。
    # 只在**有正文**且**任务已正常收尾**时出现：未完成任务的正文是半成品，
    # 提供一个"复制半成品"的入口会让人以为那就是结论。
    # ⚠️ 复制范围与阅读面严格一致（``plain_answer_text`` 走同一套
    #    ``ordered_sections`` / ``answer_opening``），**不含**执行状态、
    #    折叠区元数据与内部 chunk_id。
    if not incomplete:
        render_copy_bar(plain_answer_text(record.get("sections"), record.get("raw")),
                        key=f"task_{record.get('task_id') or record.get('id') or ''}")

    if status == store.TASK_FAILED:
        _render_failure(record)
    elif status == store.TASK_CANCELLED:
        # ⚠️ 2026-12-01 第 66 轮（BUG-004 · 真实缺陷）：
        #   改造前这里是一句**没有原因**的固定文案，用户看到"任务已被取消"
        #   却不知道是谁取消的 —— 用户实测「我什么都没点，怎么就取消了」，
        #   无法自证清白，也无法判断该不该重提（任务书 §二.4 要求**弄清取消
        #   来源**并回显）。
        #   ``tasks.error`` 的取消原因**本来就已落库**（``task_manager.cancel``
        #   写入 ""用户取消""，worker 收尾时 ``set_task_status`` 用
        #   ``COALESCE(?, error)`` 不会覆盖），只是界面没显示。判据取真实字段，
        #   不臆造：原因缺失就退回原句，绝不编一个来源。
        _reason = str(record.get("error") or "").strip()
        if _reason == task_manager.status_label(store.TASK_CANCELLED):
            _reason = ""
        _detail = f"（原因：{_reason}）" if _reason else ""
        st.info(f"该任务已被取消{_detail}。已生成的内容（若有）保留在上方；"
                "如需继续，请在输入框重新提交。")
        _render_partial_note(record)
    elif status == store.TASK_INTERRUPTED:
        st.warning("该任务在应用重启/异常退出时中断，**系统未自动重跑**"
                   "（避免重复调用模型产生费用）。如需继续请在输入框重新提交。")
        _render_partial_note(record)
    # ⚠️ 2026-12-01 第 67 轮：这里**曾经**埋"正文末尾锚点"（第 63 轮），现已迁到
    #    本函数开头（正文首行）。保留这条说明是因为此处正是"正文结束 / 折叠面板
    #    开始"的分界线 —— 日后若有人问"锚点为什么不在分界线上"，答案在这里：
    #    需求要的是**首行**（``ui_render`` 锚点段有沿革），不是问号。
    render_secondary(record, scope="main")
    # ⚠️ 2026-11-26 阶段 2（任务书 §3.3「不得删除或弱化到不可见」）：
    #    原为 ``if not incomplete: st.caption(_cred_caption(record))`` —— 失败 /
    #    取消 / 中断的任务**看不到通道与检索情况**。但失败任务恰恰最需要知道
    #    "走到哪一环、检索到了什么"（这也是 ``history.py`` 失败归因的依据）。
    #    现改为**按真实内容显隐**：``_cred_caption`` 在无任何真实信息时返回空串
    #    （不编造 ``通道：—`` 之类的占位），有信息则照实显示，不再按任务状态吞掉。
    _cc = _cred_caption(record)
    if _cc:
        st.caption(_cc)
    # 重新生成：放在结果之后（用户看完结论才决定要不要重做）。
    _render_regenerate(record)


def _run_task(prompt: str, main_col) -> None:
    """提交一次任务到**后台执行**（渲染栈里不再跑模型调用）。

    改造前本函数同步直调 ``run_agent()`` 并把流式回调重绘到 ``st.empty()``：
    切页即中断脚本 → 任务被丢弃、结果无法显示。现在只做三件事：
    建展示记录 → 提交给后台线程 → 用轮询片段接管这一块。**立刻返回。**
    """
    # 本次任务的附件：**在开始时快照**，中途不再读 session_state。
    # 原因：任务执行期间用户可能又去点了"移除附件"，若中途再读，
    # 一次任务的附件集合会前后不一致（分析了一半换输入）。
    # ⭐ 2026-11-27 审计 C-7（F-4「空会话噪声」）：**此刻才建会话**。
    # 打开首页不再写库（`ui_nav._resolve_session_from_url` 改为返回空串），
    # 只有用户**真的提交了一个提问**才在这里建 —— 交付后评委"看一眼就走"
    # 不会在库里留下空会话。
    # ⚠️ 必须在 `task_manager.create()` **之前**：`tasks.session_id` 是
    #    ``REFERENCES sessions(id)``，空 session_id 建任务会违反外键。
    # ⚠️ 用延迟导入避免循环依赖（页面模块不能反向依赖导航模块）。
    import ui_nav
    # ⭐ 2026-12-01 第 62 轮（侧栏「历史对话」重构）：把**本次提问原文**交给建会话
    #    逻辑 —— 新会话的标题就用用户这句话，侧栏条目一眼可辨，替代改造前
    #    "一屏条目全叫『新会话』、只能拼条数区分"的形态。
    #    ⚠️ 已有会话时它只在"标题还是占位**且尚无任务**"时写入（即首轮），
    #       从第二句起不再覆盖（需求 §具体要求 2）。
    ui_nav.ensure_session_for_turn(prompt)
    task_files = dict(_attachments_for_session())
    # V3 阶段四 #322：本次是否"重新生成"，以及针对哪个原任务。
    # ⚠️ **立刻取走并清除**：否则一次重做之后，后续每一次普通提问都会被
    # 误标记成"某某的重做"（这属于"串到其他任务"，正是需求禁止的）。
    regen_of = st.session_state.pop("_pending_regenerate_of", None)
    regen_of = int(regen_of) if regen_of else None
    # 右栏状态在**页面末尾**统一渲染（见 render 的调用次序说明），
    # 这里只更新"运行中"快照，供那次渲染取用。
    _panel_run_sync(prompt, PHASE_PLAN)
    record = {"user": prompt, "sections": None, "raw": "", "steps": [],
              "evidence": [], "retrieval": {}, "guard": None, "credibility": None,
              "protocol": None, "charts": [], "reports": [],
              "attachments": _attach_meta(task_files),
              "regenerate_of": regen_of}
    # ⭐ 2026-12-01 第 68 轮：本轮的**轮次键**随记录一起带着走。
    #    它同时是"提问锚点"的 DOM id 后缀（下面 :func:`turn_question_anchor`）与
    #    前端脚本的幂等键（``window.__ahuScroll.key``）。带着脏数据不行、键重复
    #    也不行 —— 两条理由见 :func:`_next_turn_key`。
    turn_key = _next_turn_key()
    record[_TURN_KEY_FIELD] = turn_key
    st.session_state.history.append(record)

    with main_col:
        # ⭐ 第 68 轮（需求 §二"锚点"）：提问**之前**埋定位锚点。
        #    ⚠️ 必须在气泡之前：定位是把"新提出的问题"对到可视区顶部，
        #       锚点落在问题下方就会把问题顶出视口（方向反了）。
        turn_question_anchor(turn_key)
        with st.chat_message("user"):
            md_body(prompt)
            if regen_of:
                # 如实说明这是重做，并指向原任务（两件任务都在，可对照着看）。
                st.caption(f"↻ 重新生成（对 #{regen_of} 的重做；原任务记录保持不动）")
            # 提问旁边如实列出本次附件（回看时才知道当初喂了什么）。
            if task_files:
                st.caption("📎 附件：" + "、".join(
                    f"{n}（{_attach_kind(n)} · {_fmt_size(len(d))}）"
                    for n, d in task_files.items()))

        task_id = _submit_task(prompt, task_files, record,
                               regenerate_of=regen_of)
        if task_id is None:
            # 被并发策略拦下（本会话已有任务在跑）：如实标记，不静默排队。
            record["error"] = "未启动：本会话已有任务在执行"
            record["task_status"] = store.TASK_FAILED
            with st.chat_message("assistant"):
                st.warning("本次提问未提交执行（原因见上方提示）。"
                           "已把提问放回输入框，稍后可直接回车重发。")
            st.session_state["_prefill_text"] = prompt
            return
        # ⭐ 2026-12-01 第 68 轮（需求 §一.3 / §二""只触发一次"的控制"）：
        #    **提交成功**才挂"待定位"标记（一次性），由 ``render()`` 的**最后一步**
        #    消费掉并注入脚本 —— 那时锚点与下方所有块（折叠面板、底部占位空白）
        #    都已渲染完，对齐才有正确的高度基准。
        #    ⚠️ 挂在 ``task_id is None`` 之前的分支**不会**走到（上面就 return 了），
        #       所以不会出现"没提交却往回拽"。
        #    ⚠️ 只挂这一次、消费即清 ⇒ 整个流式期间不再有任何程序滚动（纪律①）。
        st.session_state[SCROLL_TURN_KEY] = turn_key
        # 后台已开跑：立刻用轮询片段接管这一块，页面**不再被模型调用阻塞**。
        # ⚠️ 此刻 `_bottom_bar()`（本轮更早处已调用）看到的 active_id 还是 None，
        #    所以它在 `st.bottom` 里只写了空占位；「停止执行」按钮要靠它**下一秒
        #    的片段重跑**补上（那时任务已存在）。这依赖 `_bottom_bar` 每次运行
        #    都写 `st.bottom`——见该函数的硬约束注释，勿改。
        _live_fragment(task_id)


def _retrieval_summary(retrieval) -> str:
    from ui_render import retrieval_summary
    return retrieval_summary(retrieval)


def _cite_of(item: dict) -> str:
    from ui_render import _cite_of as fn
    return fn(item)


def render() -> None:
    """页面入口（由 ``st.navigation`` 调用）。"""
    # ---- 首屏示例按钮把问题"补交"给主流程（与手输同一条链路）----
    pending = st.session_state.get("pending_prompt")

    # ---- V3 阶段二：启动恢复提示（进程重启后遗留的任务）----
    # 只提示**被标为中断**的任务（"继续等"的说明工作线程还活着，不打扰用户）。
    # 提示一次即清除——每次重跑都弹会让界面显得一直在报错。
    recovered = st.session_state.pop("_v3_recovered", None) or []
    if recovered:
        lines = "、".join(f"#{r.get('id')}" for r in recovered)
        st.warning(
            f"检测到 {len(recovered)} 个任务在上次运行中被中断（{lines}）。"
            "系统**未自动重跑**（避免重复调用模型产生费用）；"
            "如需继续，请在输入框重新提交，或在「历史记录」页查看已保存的部分。"
        )

    # ⭐ V3 阶段三：**从库重建当前会话的对话**。
    # 这是"刷新后对话不丢"的落点 —— 见 _sync_history_from_db 的注释。
    # 必须在 _active_task_id() 之前：重建会把已完成任务铺进 history，
    # 随后活跃任务只需被"标记为执行中"即可（它的记录已在 history 里）。
    _sync_history_from_db()

    # ⭐ 2026-12-01 第 63 轮曾在此设"刷新 / 切会话后也自动定位最近一条回答"的闸门，
    #    **第 67 轮已删除**（真机取证的结论，不是简化）：
    #    · 刷新 / 切会话时，**框架自己**会把页面跳到"最新一条消息"（聊天页固有
    #      行为），而且**内容一变就再跳一次**；我们的一次性对齐刚跑完约 7s
    #      就被它顶回底部（4 次里 2 次复现，`scrollTop` 138 → 1101）。
    #    · 要保住只能连续多秒反复对齐 = 和框架抢滚动条、并把用户自己的滚动
    #      一并抢走 —— 与"绝不做永远往回拽的强制滚动"这条总纪律直接冲突。
    #    · 需求（"回复完定格在正文首行"）指向的是**收尾那一刻**；那条路径没有
    #      后续内容增长，一次性对齐之后就稳定不动（真机 12s+ 复测恒定）。
    #    故刷新路径**不承诺**定格首行，交由框架把它放在最新消息处。

    # ⭐ V3 阶段二：**再确认有没有在跑的任务**。
    # 工作线程属于**进程**，不随页面刷新消失；任务的阶段与正文都已写进
    # ``task_events``。只要库里还有活跃任务，就把它的展示记录补回 ``history``，
    # 下面照常渲染"用户问题 + 执行中"。
    active_id = _active_task_id()
    if active_id:
        _ensure_live_record(active_id)

    # ⭐ V3 阶段五 §七.1：**两种页面模式，必须真正切换布局**。
    # 「欢迎态」与「对话态」是**两条互斥的渲染分支**（不是同一套布局加透明度
    # 或遮罩伪装）。判定条件与旧版 ``has_chat`` 完全一致（有历史 / 有回看 /
    # 有待执行问题 → 进对话态），只是把那个匿名布尔**提升为具名模式**，
    # 便于测试与后来人一眼看清"这里在切布局"。
    has_chat = (bool(st.session_state.history) or bool(st.session_state.replay)
                or bool(pending))
    mode = MODE_CHAT if has_chat else MODE_WELCOME

    # ⭐ 2026-12-01 第 66 轮 BUG-005：提交前校验拦下的说明。
    #
    # ⚠️ **必须放在模式分支之前**（两种模式都要能看到）。原因不是审美：
    #    被拦下的任务**根本没建**，所以 ``history`` 仍是空的 ⇒ 下一轮
    #    ``has_chat`` 为假、页面**落回欢迎态**。曾经把它写在对话态分支的
    #    ``with main_col:`` 里，探针 ``_faoscratch/rc65/probe_r05_ui.py`` 实测：
    #    提示**压根不会渲染**（说明一直躺在 session_state 里，直到某天用户真的
    #    开始一段对话才突然冒出来 —— 比不提示更糟）。放在这里则无论落回欢迎态、
    #    还是停在对话态，用户都能立刻看到"为什么没提交"。
    # ⚠️ 为什么不能就地 ``st.warning`` 后 ``st.rerun()``：rerun 会清掉当轮输出，
    #    所以由上一轮存下、这一轮渲染（与 ``_v3_recovered`` 同一套做法）。
    _guard_note = st.session_state.pop("_input_guard_note", None)
    if _guard_note:
        st.warning(_guard_note)

    if mode == MODE_WELCOME:
        # ---------- 欢迎态：简洁首页（输入框为主角，右栏不占位）----------
        main_col = st.container()
        with main_col:
            _render_home()
        # ⭐ 2026-11-27 第 51 轮（任务书 §3.1）：模型名进输入框内部。
        # 注入的是一段 ``<style>``（把真实模型名交给 CSS 变量 ``--ahu-model-name``），
        # 不是 DOM 文本 —— 理由见 ``_composer_model_var``。
        st.markdown(_composer_model_var(), unsafe_allow_html=True)
        # 输入框块：上方附件面板（有暂存附件时）+ 输入框本体
        # ⚠️ §七.5：底部区必须先于输入框渲染（调用顺序即上下顺序）；欢迎态通常
        #    无活跃任务 → ``_bottom_bar`` 自行 no-op，不会留一条空状态栏。
        _bottom_bar()
        text, attached = _chat_input_block()
        # ⭐ 任务书 §3.1：知识库状态**显示在输入框下方**（在 st.chat_input 之后
        # 再写一次 ``st.bottom``）。实测（``probe_r51_feasibility.py`` Q4）：
        # 两次 ``with st.bottom:`` 的调用顺序 = 上下顺序 ⇒ b1(状态行) →
        # 输入框 → b2(知识库行)，几何上成立且不重叠
        # （``probe_r51_extend`` Q9/Q13：两两重叠面积全为 0）。
        # ⚠️ 为什么不用"在 st.chat_input 之后写普通元素"：``st.chat_input`` 会被
        #    Streamlit 自动搬进 ``stBottom``，之后写的普通元素落**主区顶部**
        #    （实测 ``#a1`` y=137.6，不在输入框下方）—— 这条已由探针证伪。
        with st.bottom:
            st.markdown(_kb_row_html(), unsafe_allow_html=True)
        _attachment_hint()
        if attached:
            # 带附件提交：先暂存，再走与手输**完全相同**的任务链路。
            _stage_attachments(attached)
            st.session_state["pending_prompt"] = text or "请分析我上传的附件。"
            st.rerun()
        if not text:
            text = st.session_state.pop("pending_prompt", None) or ""
        if text:
            st.session_state["pending_prompt"] = text
            st.rerun()
        return

    # ---------- 对话态（MODE_CHAT）：中央单栏工作区 ----------
    # 任务书 §七.1 对对话态的要求：**隐藏欢迎标题 / 产品介绍 / 示例问题**，
    # 只留「对话消息区 + 必要任务执行状态 + 底部输入框」。
    # 本分支自 ``return`` 之后开始，上面 ``_render_home()`` 那条路径不可能执行到
    # —— 这正是"隐藏"的实现方式：**不渲染**，而非渲染后再隐藏。
    #
    # ⭐ 2026-11-25 页面重塑（任务书 §三）：**彻底移除右侧独立任务面板**。
    #   改造前是 ``main_col, side_col = st.columns([3.4, 1])`` —— 右栏常驻只是一个
    #   "副本展示区"，三块面板（任务状态 / 知识库引用 / 审查状态）的信息在中央
    #   对话流里本来就有：任务状态由 ``_bottom_bar``（含"已等待"计时）+ 轮询片段
    #   承担；引用/轨迹/核查/可信度由 ``render_secondary()`` 承担。
    #   因此移除**不丢任何信息**，只是不再为同一件事留第二个位置。
    #   ⚠️ 严禁删除的是**任务状态管理 / 持久化 / 执行轨迹 / 后台执行与恢复机制**
    #      （任务书 §三）—— 那些全在 ``task_manager`` / ``store`` 里，本次一行未动。
    #   ⚠️ 中央工作区不再分栏 → 自动占满剩余宽度；内容居中由消息行的
    #      ``max-width: 56rem; margin: auto``（``ui_theme.py``）负责。
    main_col = st.container()

    with main_col:
        if st.session_state.replay:
            _render_history_replay()
        for _idx, item in enumerate(st.session_state.history):
            # ⭐ 2026-12-01 第 68 轮：每轮提问各埋一个定位锚点（需求 §二"锚点"）。
            #    ⚠️ 这里并**不**触发定位 —— 只有"刚提交的那一轮"才会由
            #       ``_run_task`` 挂通行证；历史重渲染只是把锚点补回 DOM
            #       （键跟着记录走，见 :func:`_turn_key_of`，与提交那刻同键）。
            #    ⚠️ 刷新/切会话重建的记录没有 ``_turn_key`` ⇒ 退回下标键，
            #       同样**不定位**（那条路径由框架自己把页面放到最新消息处）。
            turn_question_anchor(_turn_key_of(item, _idx))
            with st.chat_message("user"):
                md_body(item["user"])
                if item.get("attachments"):
                    st.caption("📎 附件：" + "、".join(
                        f"{a['name']}（{a['kind']} · {a['size']}）"
                        for a in item["attachments"]))
            # ⭐ 执行中的任务交给**轮询片段**（它自己读 task_events 渲染真实进度）；
            #    已收尾的任务走结果渲染。两者互斥，避免同一条任务被画两遍。
            if active_id and item.get("task_id") == active_id:
                continue
            with st.chat_message("assistant"):
                _render_task_result(item)

    # ⭐ V3 阶段五 §七.5：**底部区（状态条 + 停止操作）必须先于 ``st.chat_input``
    # 渲染** —— 实测（probe_bottom_order）两者同在 ``stBottom`` 容器内，
    # **调用顺序即上下顺序**：先 bottom 再 input → 状态条在输入框上方（正确的
    # "状态在上、输入在下"）。反序会把状态条压到输入框下面、贴住发送按钮那侧。
    # 无活跃任务时 `_bottom_bar` 自行 no-op（欢迎态即如此，不留空栏）。
    #
    # ⭐ 2026-11-27 第 51 轮（任务书 §3.1）：模型名进输入框内部（CSS 变量注入）。
    st.markdown(_composer_model_var(), unsafe_allow_html=True)
    _bottom_bar()
    text, attached = _chat_input_block()
    # ⭐ 任务书 §3.1：知识库状态在输入框**下方**（第二次 ``st.bottom``；
    # 实测调用顺序 = 上下顺序，且与输入框重叠面积为 0）。
    with st.bottom:
        st.markdown(_kb_row_html(), unsafe_allow_html=True)
    _attachment_hint()
    if attached:
        _stage_attachments(attached)
        st.session_state["pending_prompt"] = text or "请分析我上传的附件。"
        st.rerun()
    if not text:
        text = st.session_state.pop("pending_prompt", None) or ""
    if text:
        # ⭐ 2026-12-01 第 66 轮 BUG-005：**提交前校验必需输入**（缺文件就别建任务）。
        #    为什么拦在 ``_run_task`` 之前：过了这一步就会 ``task_manager.create``
        #    + 起线程 + 烧一次模型调用，而模型看不到任何表格 —— 用户得到的是
        #    "提交成功但没有结果"，与"生成失败"混作一团（E-05 的现场）。
        #    ⚠️ 判据**不含任何测试问题**，只有两类真实来源：入口声明的 need_file
        #      （且问题仍是该入口的模板原文）与问题里的指示性指代（见 input_guard）。
        #    ⚠️ 拦下时的三件事缺一不可：不建任务 / 问题原文放回输入框 / 说清缺什么。
        #      ``st.warning`` 不能直接写 —— 紧随的 ``st.rerun()`` 会清掉本轮输出，
        #      故把话存进 session_state、由下一轮的 ``main_col`` 顶部渲染（与
        #      ``_v3_recovered`` 同一套"存起来下轮说"的既有做法）。
        _entry_tpl = st.session_state.get("_entry_prompt_template")
        _ok, _why = input_guard.check_task_input(
            text, _attachments_for_session(),
            needs_file=st.session_state.pop("_entry_needs_file", None),
            template=_entry_tpl,
        )
        if not _ok:
            # ⚠️ **不**清 ``_entry_prompt_template``：声明要一直生效到"真的提交成功"
            #    为止，否则用户原地再按一次回车就绕过了校验（第二次提交时模板
            #    已不在，声明类判据失效）。
            # ⚠️ 但必须清 ``_pending_regenerate_of``：``_run_task`` 开头会把它取走
            #    当作"这次是某某任务的重做"（V3 #322）。若不在这里清，用户被拦下后
            #    改问**另一个问题**，那问题会被误标成旧任务的重做 —— 正是需求禁止的
            #    "串到其他任务"。宁可让它重开一个新任务，也不要错贴标签。
            st.session_state.pop("_pending_regenerate_of", None)
            st.session_state["_prefill_text"] = text
            st.session_state["_input_guard_note"] = _why
            st.rerun()
        st.session_state.pop("_entry_prompt_template", None)
        _run_task(text, main_col)
    elif active_id:
        # 刷新/切页回来的场景：本轮没有新提问，但**确有任务在跑** →
        # 只需把轮询片段挂上去，接着显示进度。**不会重新调用模型、
        # 也不会重复创建任务**（这正是需求"页面切换不应成为任务生命周期的
        # 控制条件"的落点）。
        with main_col:
            _live_fragment(int(active_id))

    # ⭐ 2026-12-01 第 68 轮（需求 §二"防止页面自己漂移"）：对话末尾的**占位空白**。
    #    ⚠️ 它不是装饰，是"流式期间不跟随"的前提（归因见 ``ui_render`` 滚动段）：
    #       没有它，提问时"下方不足一屏"⇒ 定位被夹到最底 ⇒ 页面正好贴底 ⇒
    #       Streamlit 原生 ``stAppScrollToBottomContainer`` 必然继续贴底。
    #    ⚠️ **必须排在 ``_run_task`` 之后**（所以不能写在上面历史循环的末尾）：
    #       新提的这一问是 ``_run_task`` 渲染的。放错位置 ⇒ 空白跑到"新问题
    #       **上方**"⇒ 提问下方仍不足一屏 ⇒ 定位被夹到最底。真机实测
    #       （``probe_turn_scroll`` t68 首跑）：错误顺序下锚点位移 549px、
    #       全程仍在贴底跟随、页面级滚动体被写 123 次 —— 正是需求要治的病。
    #    ⚠️ 放在**分支之外**：对话态每次渲染都要有它（有提问 / 无提问 / 只看进度），
    #       否则同一轮里"提交那次"与"下一帧"的文档高度差一屏，页面会跳一下。
    with main_col:
        bottom_spacer()

    # ⭐ 2026-12-01 第 68 轮：**整页渲染完毕后的一次性定位**（需求 §一.3 / §一.4）。
    #    目标点：本轮的**提问锚点**（``turn_question_anchor`` 埋在提问气泡之前），
    #    对齐到滚动容器顶边 ⇒ "新提出的问题"落在可视区顶部，回答在其下方流出。
    #    为什么必须放在最后一步：``st.html`` 注入的脚本一进 DOM 就执行，此刻锚点、
    #    下方折叠面板与**底部占位空白**都已渲染完，对齐才有正确的高度基准。
    #    ⚠️ 通行证**只有一处**挂上（``_run_task``：提问提交成功），在这里统一
    #       消费并**清掉** —— 一次性语义，绝不变成"每轮都往回拽"（纪律①）。
    #    ⚠️ 之后整个流式期间、回答收尾、折叠面板渲染**都不再注入**：这正是
    #       需求 §一.4"强制定位最多执行一次"的落点。
    #    ⚠️ 用户接管由脚本自己在浏览器侧判定（``_TURN_SCROLL_JS`` 的
    #       ``window.__ahuScroll.tookOver``）：服务端**不需要**知道，也不该为了
    #       知道而多查一次库 —— 追加逻辑只会在"程序想再拽一次"时才有用。
    _scroll_turn = st.session_state.pop(SCROLL_TURN_KEY, None)
    if _scroll_turn is not None:
        with main_col:
            scroll_to_turn_question(_scroll_turn)
