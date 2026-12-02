"""结果渲染层：把一次任务的真实产物渲染成界面（被多个页面共用）。

包含三类渲染
------------
1. **正文与依据**：六段阅读顺序排版、知识库证据卡（文件名+页码可回原文核对）、
   检索七态状态（未调用 / 无命中 / 降级 / 低相关 / 失败 各自措辞不同）。
2. **过程与审查**：分阶段等待提示（量级预期而非伪造百分比）、执行轨迹、
   方案预审三档结论、ResearchGuard 三类核查、结论可信度分级。
3. **右栏状态面板**：任务状态 / 知识库引用 / 审查状态三块。

口径纪律（这些是产品的立身之本，改动前请先读）
--------------------------------------------
- 面板与标签里的**每个数字都必须来自真实产物**；不编造进度百分比、
  不编造"预计剩余时间"、不编造引用篇数 —— 那是在骗评委。
- 融合检索的 score 是 RRF 融合分，**不是**余弦相似度，标签必须分开写。
- 「未调用知识库」与「检索失败」是两件不同的事，措辞不得混用。
- 得分只是排序副产物，**文件名 + 页码**才是科研审阅者要的可核对信息。
"""
from __future__ import annotations

import base64
import re
from html import escape

import streamlit as st

import parser
from agent_core import (
    PHASE_ANALYZE,
    PHASE_KB,
    PHASE_LABEL,
    PHASE_PLAN,
    PHASE_REVIEW,
    PHASE_SYNTH,
    PHASE_TOOL,
    PHASE_UNDERSTAND,
)
from prompts import SECTIONS

# ---------------------------------------------------------------------------
# 纯数据汇总：从 task_result 再导出（V3）
#
# 这几个函数原先定义在本文件。抽到 ``task_result`` 的原因：
# 后台工作线程（task_worker）需要在**不 import streamlit** 的前提下
# 汇总"依据 / 方案预审"，而本文件顶部 import streamlit，线程里不能引。
# 抽走后这里**原样再导出同名符号**（含旧的下划线私有名），
# 保证既有调用方与测试的导入口径完全不变。
# ---------------------------------------------------------------------------
from task_result import (                                               # noqa: F401
    cite_of,
    collect_evidence,
    evidence_key,
    plan_of,
    protocol_of,
)

#: 兼容旧名（下划线私有名在改造前已被多处以 ``from ui_render import _cite_of``
#: 的形式引用过，属于既成契约，保留别名而不是全库改名）。
_cite_of = cite_of
_evidence_key = evidence_key
_protocol_of = protocol_of


# ---------------------------------------------------------------------------
# 检索状态的展示文案与通道名（**界面层专属，刻意不随纯数据函数一起迁走**）
#
# ⚠️ 这几个常量原先是紧跟在 ``collect_evidence`` 后面的，2026-11-24 抽取纯数据
# 函数时被**连带删掉**，导致 ``app.py`` 的符号再导出直接 ImportError、应用起不来。
# 它们属于"怎么说给人听"（措辞），不属于"数据是什么"，因此留在本层是对的。
# 这里补回并锁定，避免再次被误删。
# ---------------------------------------------------------------------------

#: 检索通道的中文名（与 ``agent_core._CHANNEL_LABEL`` 口径一致）
_CHANNEL_LABEL = {"vector": "向量", "keyword": "关键词"}

#: 七态检索模式的中文说明（键与 ``app.kb.MODE_*`` 的取值一一对应）。
_MODE_TEXT = {
    "hybrid": "混合检索（向量＋关键词）",
    "keyword_only": "关键词检索（降级：向量通道未参与）",
    "vector_only": "向量检索（降级：关键词通道未参与）",
    "empty": "知识库尚未投喂资料",
    "no_hit": "检索成功但无命中",
    "low_relevance": "检索到的段落均不相关（疑似库内无此主题）",
    "failed": "检索失败",
}

#: 未调用知识库时的措辞。与"检索失败"严格区分，二者不得混用。
NOT_CALLED_TEXT = "未调用知识库"

#: 轨迹里 kb 步骤的状态 → 展示用结论（供历史回看时还原）。
_STEP_KB_TEXT = {
    "已执行": "已检索",
    "复用": "复用已有结果",
    "未投喂": "知识库待投喂",
    "失败": "检索失败",
    "跳过": "未执行检索",
}

#: 轨迹里"结果被安全拒绝"的展示结论（阶段 2A′）。
#:
#: 为什么不能落回「检索失败」：拒绝是**拿到了结果但没让它进上下文**
#: （模型可以换更小的范围重试），与"链路故障/检索失败"是不同的事。
#: 显示成"失败"会让使用者以为系统坏了，从而重复操作。
STEP_REJECTED_TEXT = "已拒绝（结果超出单次返回上限）"


def record_uid(record: dict, scope: str = "") -> str:
    """一条任务记录的**稳定标识**，供同轮脚本里给布局元素做唯一 key。

    口径与 :func:`receipt_text` 里的"任务编号"一致（``task_id`` 优先、``id`` 兜底），
    再加一层 ``scope``（``main`` / ``replay`` / ``hist``）区分调用场景 ——
    同一条记录理论上可能既出现在主区、又出现在回放面板里。
    """
    tid = record.get("task_id") or record.get("id") or ""
    if not tid:
        return ""
    return f"{scope}_{tid}" if scope else str(tid)


def _el_key(uid: str, name: str) -> str | None:
    """记录内元素的稳定 key；``uid`` 为空时返回 None（维持 Streamlit 自动 ID）。

    为什么必须给这些元素显式 key（第 60 轮修复的第二个缺陷）
    ------------------------------------------------------
    ``st.popover`` / ``st.expander`` / ``st.tabs`` 这类**带状态的布局元素**，
    Streamlit 会按"元素类型 + 参数"算出自动 ID 并**登记**；同一轮脚本里再出现
    **同参数**的一个，就抛 ``StreamlitDuplicateElementId``。

    而对话页与历史页都会在**同一轮脚本**里渲染**多条**任务记录（一问一答累积
    展示）。只要两条记录的次要面板参数撞上 —— 最典型的就是两条都没调用知识库，
    于是都渲染「本次检索明细」这个 popover —— 从第二条起整轮脚本**直接中断**：
    前端收不到新元素，画面停在上一次成功渲染的那一帧。用户看到的就是
    "提交了第二个任务，界面还停在第一个问答"（且底部输入条、状态行一起消失）。

    ⚠️ ``st.expander`` 实测**不**因同名而报错（只有 popover 会炸），但二者
    一并加 key 更稳：key 是"这条记录的这块面板"的天然身份，顺带让同一条记录
    的面板状态（展开/收起）在重渲染间保持稳定。
    """
    return f"{uid}__{name}" if uid else None


def kb_step_text(status: str, detail: str = "") -> str:
    """kb 步骤的一句话结论：**先看是否为安全拒绝**，再看状态码。

    拒绝时步骤状态也是「失败」（如实反映"这一步没拿到可用结果"），
    但展示措辞必须与真正的检索失败区分开 —— 状态码相同、含义不同。
    """
    if "整份拒绝" in (detail or ""):
        return STEP_REJECTED_TEXT
    return _STEP_KB_TEXT.get(status, status or "未知")

#: 思考中动画的 DOM 片段：三个圆点绕中心做圆周运动 + 各自明暗呼吸。
#: 与全局黑白风格一致（灰点，不用品牌色），且遵守系统的"减少动态效果"偏好。
#: ⚠️ 同样在 2026-11-24 抽取纯数据函数时被**连带删掉**（它紧跟 ``_protocol_of``），
#: 而 :func:`phase_row_html` 引用它——不补回就会在"思考中"那一刻抛 NameError。
_ORBIT_DOTS = "<span class='dots'><i></i><i></i><i></i></span>"

#: 各阶段的**量级**预期秒数（用于等待说明，不是倒计时、不是伪造进度）。
#: 键是 ``agent_core`` 的 PHASE_* 值；各阶段"通常要多久"差异很大，
#: 用同一句话会让"规划 30 秒"与"综合 60 秒"看起来一样。
#: ⚠️ 同批被误删，``app.py`` 与 ``tests/app_test.py`` 都直接引用它。
#: ⚠️ V3 阶段四：状态细化为 9 态后本表同步扩展（旧键 **必须保留**——
#: 历史任务的 ``task_events`` 里存的是旧 phase 字面量 "tools"）。
#: 数值是**量级**（10 的倍数），不追求精度；"理解需求/科研审查"极快故给最小档。
_PHASE_EXPECT = {
    PHASE_UNDERSTAND: 10,
    PHASE_PLAN: 30,
    PHASE_KB: 15,
    PHASE_TOOL: 15,
    PHASE_ANALYZE: 20,
    PHASE_REVIEW: 10,
    PHASE_SYNTH: 60,
    "tools": 15,          # 遗留字面量（V3 阶段四之前写库的 phase 值）
}

#: 会被当作"文献全文"注入模型的扩展名（供等待说明判断"这次是不是要精读 PDF"）。
#: ⚠️ 同批被误删，``app.py`` / ``views/assistant.py`` 均引用。
_PDF_EXTS = (".pdf",)

# ---------------------------------------------------------------------------
# 正文渲染入口：数值范围波浪号归一化（2026-11-28 第 52 轮）
#
# 用户报障
# --------
# 正文「含水率（通常55%~65%）、碳氮比（25~30：1）…（中温35~45℃或高温55~70℃）」
# 在界面上出现**一条贯穿整段的黑线**，且 `35~45` 显示成 `3545`。
#
# 根因（**已在 Streamlit 1.67 前端产物中核实**，不是猜测）
# ------------------------------------------------------
# Streamlit 走 GFM 渲染，**删除线的标记是单个半角 `~`**（前端
# ``StreamlitMarkdown.*.js`` 里 ``singleTilde`` 默认 ``!0``）。那段正文里
# **恰好 4 个 `~`** ⇒ 两两配对成**两组删除线** ⇒ 波浪号被当标记吃掉（数字
# 因此"粘"成 3545）、中间夹的文字被划线。
#
# ⚠️ 这不是本项目写的 Markdown 语法，而是**科研数值范围撞上了 Markdown 语法**：
#    含水率、温度、碳氮比、pH 区间全是 `A~B` 写法，在本产品里是**高频**输入。
#
# 修复口径
# --------
# 渲染前把半角 `~` 归一化为全角 `～`（U+FF5E，GFM 不视为标记）：
#   · 视觉与语义零损失 —— 中文排版本就偏好全角连接号；
#   · **必须保留**合法的成对 `~~删除线~~`（那是真语法，不是数值范围）；
#   · **必须跳过**行内代码与围栏代码块（那里的 `~` 是真实语法，如 `ls ~`）。
#
# 口径与复制保持一致：:func:`plain_answer_text` 也走同一个归一化 ——
# 「复制出来的 = 屏幕上看到的」，否则贴进 Word 又变成半角，问题"导出后才复现"。
# ---------------------------------------------------------------------------

#: 全角波浪号（U+FF5E）。GFM 不认它作标记，且更符合中文排版习惯。
_FULL_TILDE = "～"
#: 行内代码 / 围栏代码块（含未闭合围栏到最后一行）——**内部一律不替换**。
#: ``re.S`` 让 ``.`` 跨行，才能匹配多行围栏体。
_TILDE_SKIP_RE = re.compile(r"```.*?(?:```|\Z)|`[^`\n]*`", re.S)
#: **孤立**的半角波浪号：左右都不是半角 `~`。
#:
#: ⚠️ 为什么用"孤立"作判据（而不是"先保护成对 ``~~``"）：成对的 ``~~`` 是
#: GFM 真删除线语法，成串的 ``~~~`` 也含语法语义，**都不该动**；而科研数值
#: 范围永远是 ``A~B`` 这种**单个**连接号。判据取"孤立"两个字面意思，既覆盖
#: 全部数值场景，又天然不碰任何 ``~`` 成串的语法写法，无需再维护一份
#: "什么算删除线"的正则（那种正则总有边界漏网，如 ``~~~x~~~``）。
_ISOLATED_TILDE_RE = re.compile(r"(?<!~)~(?![~])")


def normalize_tildes(text: str) -> str:
    """把正文里的**半角 ``~``**（数值范围连接号）换成全角 ``～``。

    为什么必须做（**这是修 bug，不是美化**）
    ----------------------------------------
    Streamlit 的 GFM 渲染把**单个** ``~`` 当删除线标记，于是科研正文里的
    ``55%~65%`` / ``35~45℃`` / ``25~30：1`` 会两两配对成删除线：波浪号消失
    （``3545``）、字被划掉（用户看到"一条黑线"）。

    保留规则（判据都在这里，改之前先读完）
    --------------------------------------
      · 行内代码 `` `a~b` `` 与围栏代码块 `` ```…``` `` 内部**不动**（真实语法）；
      · **成对 / 成串的 ``~`` 一律不动**（``~~删除线~~``、``~~~x~~~`` —— 那是真语法）；
      · 其余**孤立的** ``~``（左右都不是 ``~``）一律换成 ``～``；
      · 未闭合围栏（用户打字打到一半正好流式渲染到）按"到文末都是代码"处理，
        **保守不替换** —— 宁可漏转也不能改坏代码块。
      · 非字符串 / 空值原样返回（不抛错），供渲染层直接调用。
    """
    if not isinstance(text, str) or not text:
        return text if isinstance(text, str) else ""

    # ① 切出「不替换区」（代码区）：按位置分区处理，避免正则原地替换越界。
    spans: list[tuple[int, int]] = [m.span() for m in _TILDE_SKIP_RE.finditer(text)]
    if not spans:
        return _ISOLATED_TILDE_RE.sub(_FULL_TILDE, text)

    # ② 合并重叠区间并排序，逐段"只替换区间之外"的部分。
    spans.sort()
    merged: list[list[int]] = []
    for start, end in spans:
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])

    out: list[str] = []
    cursor = 0
    for start, end in merged:
        out.append(_ISOLATED_TILDE_RE.sub(_FULL_TILDE, text[cursor:start]))
        out.append(text[start:end])
        cursor = end
    out.append(_ISOLATED_TILDE_RE.sub(_FULL_TILDE, text[cursor:]))
    return "".join(out)


#: 流式正文的行尾光标（样式在 ``ui_theme`` 的 ``.ahu-caret``）。
#:
#: ⚠️ 为什么放在这里而不是让调用方自己拼：``md_body`` 是正文的**唯一**入口
#:    （见其 docstring），把光标做成它的参数，才能保证"所有流式渲染点都带上、
#:    而所有静态渲染点都不带"。调用方自己拼 HTML 迟早会漏或者多。
_STREAM_CARET = '<span class="ahu-caret" aria-hidden="true"></span>'


def md_body(text: str, *, caret: bool = False) -> None:
    """渲染**正文**（模型输出 / 用户消息 / 回退原文）的统一入口。

    ⚠️ 本函数存在的唯一理由：把 :func:`normalize_tildes` 接到渲染落点上，
    保证**没有任何一处正文绕过它**。新增正文渲染点请一律用它，不要再直接
    ``st.markdown`` —— 漏一处的表现就是"某个页面又出现黑线"（第 52 轮实测：
    用户先看到的就是主对话页那一条）。

    ``caret=True``（2026-11-30）：在正文末尾追加一个闪烁光标，**只给流式中的
    活体正文用**。它解决的不是"有没有流式"（传输层一直在流），而是"用户看不
    出字正在往外走"—— 光标是"这条回答还在写"最廉价、最不需要解释的信号。
    ⚠️ 光标是行内 HTML，故这里的 ``st.markdown`` 必须开 ``unsafe_allow_html``；
    正文仍先过 ``normalize_tildes``（顺序不能反：先清洗再加光标）。
    """
    body = normalize_tildes(str(text or ""))
    if caret:
        st.markdown(body + _STREAM_CARET, unsafe_allow_html=True)
        return
    st.markdown(body)


# ---------------------------------------------------------------------------
# 渲染：回答主体（按内容自带的小节呈现，不强制任何模板）
# ---------------------------------------------------------------------------

#: 被视为"这一节没有实质内容"的取值。
#:
#: 提示词里明确写了「确实没有内容就写"无"」，所以这些是模型的**如实作答**，
#: 不是缺陷 —— 整节跳过，而不是渲染一个只有标题的空壳 + 一句
#: 「本节暂无内容。」（改造前就是这么干的，那是缺陷式占位）。
_EMPTY_SECTION_VALUES = frozenset({
    "", "无", "无。", "（无）", "(无)", "暂无", "暂无。",
    "—", "-", "--", "n/a", "N/A", "none", "None",
})


def _section_body(sections: dict, name: str) -> str:
    """取某一节的正文字符串（非 ``str`` / ``None`` 一律当空，不抛错）。"""
    value = sections.get(name) if isinstance(sections, dict) else None
    return value.strip() if isinstance(value, str) else ""


def ordered_sections(sections: dict[str, str] | None) -> list[tuple[str, str]]:
    """把 ``{小节名: 内容}`` 排成阅读顺序，并丢掉**没有实质内容**的小节。

    顺序规则：``SECTIONS`` 里登记过的小节按登记顺序排在前面（保证「任务理解 →
    任务拆解 → …」这条既定阅读顺序），其余小节按传入 dict 的顺序追加在后。
    这样既能稳定复现六段的阅读顺序，又不会因为模型偶发自定义小节而丢内容。

    纯函数（不碰 streamlit），便于单测直接断言顺序与过滤结果。
    """
    if not isinstance(sections, dict):
        return []
    out: list[tuple[str, str]] = []
    used: set[str] = set()
    for name in SECTIONS:
        used.add(name)
        body = _section_body(sections, name)
        if body in _EMPTY_SECTION_VALUES:
            continue
        out.append((name, body))
    for name, value in sections.items():
        if name in used:
            continue
        body = value.strip() if isinstance(value, str) else ""
        if body in _EMPTY_SECTION_VALUES:
            continue
        out.append((str(name), body))
    return out


def answer_opening(raw: str | None) -> str:
    """取 ``raw`` 里**第一个小节标题之前**的开场文字。

    为什么需要它（2026-11-27 对话体验专项审计 F-1）：``parser.parse_sections``
    按设计只保留六段，第一个标记之前的那段话（如「好的，收到您的任务……
    以下是针对本任务的详细规划：」）会**被静默丢掉**。实测 10 条真实任务里，
    只渲染小节时正文覆盖率只有 91.7%–98.7%，缺口正是这段开场白 —— 它往往是
    模型给出判断、承接语和阅读指引的地方，丢了就等于把"人话"删掉只留骨架。

    ⚠️ 不改 ``parser``（红线）：这里只是**复用**它的行首识别
    （``iter_section_headings``），保证与切分/校验口径完全一致，不另写一套正则。
    """
    if not isinstance(raw, str) or not raw.strip():
        return ""
    heads = parser.iter_section_headings(raw)
    if not heads:
        return ""
    return raw[: heads[0].start()].strip()


def render_answer(sections: dict[str, str], raw: str | None = None) -> None:
    """按内容自带的小节呈现回答主体（**不强制任何固定模板**）。

    与改造前的区别（2026-11-27 对话体验专项审计 F-1）
    ------------------------------------------------
    改造前这里把「六段」写死成了唯一有皮肤的格式：总标题固定「任务规划结果」、
    导语固定「共 6 节，建议从「任务理解」开始依次阅读」、空节固定补
    「本节暂无内容。」，且只遍历 ``SECTIONS``。后果有两层：
      · 模型按内容选了别的形式（一句话回答、一段解释）→ 套不上，界面退化成纯文本；
      · 确实写成六段时 → 被包装成"工作报告"，用户问一句话，界面先宣读
        "任务规划结果，共 6 节，建议从任务理解开始阅读"。

    现在的规则（判据都在这里，改之前先读完）：
      · **不渲染总标题、不渲染导语** —— 那是"展示工作成果"的口吻，不是回答；
      · 小节标题**只在不止一节时**才渲染（只有一节时标题是纯噪声）；
      · 没有内容的小节**整节跳过**，不补任何占位文案；
      · ``raw`` 里第一个小节标题之前的**开场文字会补渲染**（见
        :func:`answer_opening`）；
      · ``sections`` 一个可用小节都没有时，若给了 ``raw`` 就如实显示原文，
        否则什么都不渲染（由调用方决定怎么说明"没有正文"）。

    刻意不用双列卡片——并排会把视线切碎；单列自上而下更接近长文阅读。
    """
    ordered = ordered_sections(sections)
    if not ordered:
        # 没有任何可用小节：如实显示原文，绝不显示一个空壳。
        if isinstance(raw, str) and raw.strip():
            md_body(raw)
        return
    opening = answer_opening(raw)
    if opening:
        md_body(opening)
    if len(ordered) == 1:
        # 只有一节：标题是纯噪声，直接给内容。
        md_body(ordered[0][1])
        return
    for i, (name, body) in enumerate(ordered, 1):
        st.markdown(
            f'<div class="sec-title"><span class="sec-index">{i:02d}</span>'
            f'{escape(name)}</div>',
            unsafe_allow_html=True,
        )
        md_body(body)


# ---------------------------------------------------------------------------
# 复制按钮（任务书 §七「复制快捷键」；2026-11-27 对话体验专项审计 F-2）
#
# 为什么需要前端 JS（而不是 ``st.button``）
# ----------------------------------------
# 剪贴板 API 只在**浏览器端**存在：Streamlit 的回调跑在服务端进程里，
# 拿不到 ``navigator.clipboard``。因此必须注入一小段前端 JS。
#
# 技术路径（**已实测确认**，勿凭印象改）
# -------------------------------------
# 用 ``st.html(..., unsafe_allow_javascript=True)``（Streamlit 1.67 原生能力）：
#   · **不是 iframe** —— 与页面同源，可直接访问 ``navigator.clipboard``；
#   · 用 ``components.html``（iframe）需要 ``allow`` 授权且跨文档，是次选。
#
# ⚠️ 读 Streamlit 1.67 前端产物（``static/js/Html.*.js``）确认的三条硬事实：
#   ① ``st.html`` 走 DOMPurify，配置是 ``USE_PROFILES:{html:true}`` +
#      ``ADD_TAGS:["script","style"]`` —— **``<svg>`` 不在允许清单内，会被整段剥离**。
#      故图标**不能**用内联 SVG，改用纯 CSS 绘制（见 ``ui_theme`` 的 ``.ahu-copy-ico``）。
#   ② ``data-*`` 属性**原样保留**（实测 ``data-b64`` 可读回）→ 正文用它传参，
#      避免把整篇正文塞进 JS 字符串常量（转义 + 引号地狱）。
#   ③ ``<script>`` 会被**重新创建并执行**，但 DOMPurify 会剥掉内联 ``onclick``
#      ⇒ 事件必须用 ``addEventListener`` 绑定（实测点击回调生效）。
#
# 与既有守卫的关系（``tests/app_test.py:890-892``）
# -----------------------------------------------
# 那条守卫禁止的是 ``components.html`` **且只扫 ``views/assistant.py``**；
# ``st.html`` 不在禁令内，且本实现落在 ``ui_render.py``（守卫不扫该文件）。
# 不是绕过 —— 禁令的意图是"禁止用定时器/iframe 做滚动"，本段 JS 只做复制，
# 且**不含任何** ``scrollTo`` / ``scrollIntoView`` / ``scrollTop`` 调用
# （否则会命中 ``app_test.py:2403`` 的无自写滚动守卫）。
# ---------------------------------------------------------------------------

#: 复制图标的 CSS 绘制规格（DOM 结构）：两层错位矩形 = 通用的"复制"隐喻。
#: 用 ``<i>`` 双层而不是 SVG，因为 DOMPurify 会剥离 SVG（见上）。
_COPY_ICON_HTML = (
    '<span class="ahu-copy-ico" aria-hidden="true">'
    '<i class="ahu-copy-ico-back"></i><i class="ahu-copy-ico-front"></i>'
    "</span>"
)


def plain_answer_text(sections: dict[str, str] | None, raw: str | None = None) -> str:
    """拼出**用于复制**的纯文本（任务书 §7.2「复制完整用户可见内容」）。

    范围口径（与"用户此刻看得到的东西"逐条对齐）：
      · **包含**：开场文字 + 各小节标题 + 各小节正文；
      · **排除**：头像、时间戳、"重新生成"等按钮文字、执行状态与阶段行、
        ``evidence_json`` / ``retrieval_json`` / ``guard_json`` 等**折叠区元数据**
        （它们不在正文阅读面上，且含内部 ``chunk_id``）。引用串若出现在正文里
        本就带 ``文件名 · 第X页``，无需额外处理。
      · Markdown 结构（标题层级 ``##``、列表、表格、代码围栏）**原样保留** ——
        贴进 Word/微信仍可读，这是"保留标题层级与列表"的最省事且不丢信息的做法。

    单节时**不加标题行**：与 :func:`render_answer` 的视觉保持一致
    （那里单节也不渲染标题）—— 复制出来的东西应当和看到的对得上。
    """
    ordered = ordered_sections(sections)
    if not ordered:
        return normalize_tildes(raw.strip()) if isinstance(raw, str) else ""
    opening = answer_opening(raw)
    parts: list[str] = []
    if opening:
        parts.append(opening)
    if len(ordered) == 1:
        parts.append(ordered[0][1])
    else:
        for i, (name, body) in enumerate(ordered, 1):
            parts.append(f"{i:02d} {name}")
            parts.append(body)
    return normalize_tildes("\n\n".join(p for p in parts if p))


def render_copy_bar(text: str, key: str = "") -> None:
    """在正文下方渲染一条「复制」操作（三态反馈，不做任何页面级副作用）。

    ⚠️ 三条硬约束（任务书 §七）：
      · 复制**不得**触发整页刷新 / 重新执行 Agent / 重新请求模型 —— 因此
        全程只在浏览器内操作剪贴板，**不调** ``st.rerun()``、不发任何回调；
      · 剪贴板不可用时（HTTP 非 localhost 等）**降级** ``execCommand("copy")``，
        仍失败则如实显示「复制失败，请手动选择」，**绝不假报成功**；
      · 反馈**不遮挡正文** —— 状态文字贴在按钮右侧的固定行内，不浮层覆盖。

    尺寸与间距由 ``ui_theme`` 的 ``.ahu-copy-*`` 控制（桌面 32×32 可视 /
    热区 ≥36；≤640px 可视 36×36 / 热区 ≥44），不在本层写 CSS。
    """
    body = text or ""
    if not body.strip():
        # 没有正文就**不渲染按钮** —— 一个点了没反应的按钮比没有按钮更糟。
        return
    # 正文经 base64 传递（UTF-8 → base64 纯 ASCII）：
    #   · 规避引号/换行/反斜杠在 HTML 属性里的转义问题；
    #   · 规避超长属性值的可读性问题。
    # ``btoa`` 只吃 latin1，故前端按 UTF-8 先编码再 btoa（见下方 js）。
    payload = base64.b64encode(body.encode("utf-8")).decode("ascii")
    # ``uid`` 只作可读标识与兜底定位。真正的定位用 ``document.currentScript``
    # （见下方 JS）—— 否则"两条正文一字不差"时 id 相同，第二个按钮会失灵。
    uid = f"ahu-copy-{abs(hash(key or body[:64])) % (10 ** 12)}"
    html = f"""
<div class="ahu-copy-bar" id="{uid}" data-b64="{payload}" data-state="idle">
  <button type="button" class="ahu-copy-btn" aria-label="复制本条回答">
    {_COPY_ICON_HTML}
  </button>
  <span class="ahu-copy-status" role="status" aria-live="polite"></span>
</div>
<script>
(function () {{
  // ⚠️ 用 ``document.currentScript`` 定位自己所在的复制条，**不靠 id 查表**：
  //    同一条回答出现两次时 id 会相同，``getElementById`` 只会拿到第一个，
  //    第二个按钮就成了死按键。脚本自身的位置才是唯一可靠的锚点。
  var me = document.currentScript;
  var root = (me && me.closest) ? me.closest(".ahu-copy-bar") : null;
  if (!root) {{ root = document.getElementById("{uid}"); }}
  if (!root || root.dataset.bound === "1") {{ return; }}
  root.dataset.bound = "1";
  var btn = root.querySelector(".ahu-copy-btn");
  var status = root.querySelector(".ahu-copy-status");
  var timer = null;

  function decode(b64) {{
    // btoa/atob 只处理 latin1：先反解成字节串，再按 UTF-8 还原中文。
    var bin = atob(b64);
    var bytes = new Uint8Array(bin.length);
    for (var i = 0; i < bin.length; i++) {{ bytes[i] = bin.charCodeAt(i); }}
    return new TextDecoder("utf-8").decode(bytes);
  }}

  function show(kind, msg) {{
    if (timer) {{ clearTimeout(timer); }}
    root.dataset.state = kind;
    status.textContent = msg;
    // 成功 1.6s / 失败 2.5s 后回到 idle（时长照任务书 §七 · 状态机）
    timer = setTimeout(function () {{
      root.dataset.state = "idle";
      status.textContent = "";
    }}, kind === "success" ? 1600 : 2500);
  }}

  // 降级路径：旧内核 / 非安全上下文（HTTP 非 localhost）没有 navigator.clipboard。
  function fallback(text) {{
    var ta = document.createElement("textarea");
    ta.value = text;
    ta.setAttribute("readonly", "");
    ta.style.position = "fixed";
    ta.style.top = "-1000px";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    var ok = false;
    try {{ ok = document.execCommand("copy"); }} catch (e) {{ ok = false; }}
    document.body.removeChild(ta);
    return ok;
  }}

  btn.addEventListener("click", function () {{
    var text;
    try {{ text = decode(root.dataset.b64 || ""); }}
    catch (e) {{ show("error", "复制失败，请手动选择"); return; }}
    root.dataset.state = "copying";
    if (navigator.clipboard && navigator.clipboard.writeText) {{
      navigator.clipboard.writeText(text).then(
        function () {{ show("success", "已复制"); }},
        function () {{
          // 用户拒绝授权或非安全上下文 —— 先降级，再如实报。
          if (fallback(text)) {{ show("success", "已复制"); }}
          else {{ show("error", "复制失败，请手动选择"); }}
        }}
      );
    }} else if (fallback(text)) {{
      show("success", "已复制");
    }} else {{
      show("error", "复制失败，请手动选择");
    }}
  }});
}})();
</script>
"""
    st.html(html, unsafe_allow_javascript=True)


def _score_label(item: dict) -> str:
    """把检索得分渲染成**语义正确**的标签。

    融合检索的 score 是 RRF 融合分，不是余弦相似度——两者量纲不同，
    都叫"相似度"会让审阅者误以为可以直接比较。因此按命中通道区分：
    双通道 / 单通道 / 关键词覆盖率，各用各的说法。
    历史数据（改造前存下的）没有 channels 字段，按"相似度"兜底，保持可读。
    """
    channels = item.get("channels")
    if not channels:
        # 旧数据：当时只有向量通道，说相似度是对的
        score = item.get("score")
        return f"相似度 {score}" if score is not None else "已命中"
    tags = "＋".join(_CHANNEL_LABEL.get(c, c) for c in channels)
    if channels == ["keyword"]:
        return f"{tags}命中 · 覆盖率 {item.get('score')}"
    if "keyword" in channels:
        return f"{tags}命中 · 融合分 {item.get('score')}"
    return f"{tags}命中 · 相似度 {item.get('vector_score')}"


def render_evidence(items: list[dict]) -> None:
    """渲染知识库依据（每条一张证据卡）。

    展示口径：**文件名 + 页码优先于得分**。得分只是检索排序的副产物，
    而"这条依据出自哪份材料的哪一页、能不能翻回去核对"才是科研审阅者真正要的。
    故引文串做成等宽标签，得分降级为右侧小徽章。
    """
    if not items:
        return
    # ⚠️ 逐条容错：历史数据里混入非字典条目时跳过，不让整页崩。
    items = [i for i in items if isinstance(i, dict)]
    if not items:
        return
    with st.expander(f"知识库依据（{len(items)} 条）", expanded=False):
        st.caption("每条依据均标注文件名与页码，可翻回本地原文核对；得分为检索排序依据，不是真实性评分。")
        for item in items:
            terms = item.get("matched_terms") or []
            kw_line = ""
            if terms and "keyword" in (item.get("channels") or []):
                kw_line = ('<div class="ahu-evi-kw">命中关键词：'
                           + escape("、".join(str(t) for t in terms)) + '</div>')
            text = item.get("text") or ""
            snippet = escape(text[:300] + ("…" if len(text) > 300 else ""))
            st.markdown(
                f'<div class="ahu-evi">'
                f'<div class="ahu-evi-head">'
                f'<span class="ahu-cite">{escape(_cite_of(item))}</span>'
                f'<span class="ahu-evi-score">{escape(_score_label(item))}</span>'
                f'</div>'
                f'<div class="ahu-evi-text">{snippet}</div>'
                f'{kw_line}'
                f'</div>',
                unsafe_allow_html=True,
            )


def _doc_page_line(item: dict) -> str:
    """把一条证据压成"文档名 · 第X页"（页缺失时不硬编页码）。"""
    name = item.get("filename") or "未知来源"
    page = item.get("page")
    return f"{name} · 第{page}页" if page else name


def _hit_sources(evidence: list[dict], limit: int = 6) -> tuple[list[str], int]:
    """命中的文档+页码（按首次出现去重），返回 ``(前若干条, 去重后总数)``。"""
    seen: list[str] = []
    for item in evidence or []:
        line = _doc_page_line(item)
        if line not in seen:
            seen.append(line)
    return seen[:limit], len(seen)


def _kb_step_rows(steps) -> list[tuple[str, str, str]]:
    """从执行轨迹里取出 kb 步骤的 ``(序号, 状态, 简述)``，供历史回看还原。"""
    rows: list[tuple[str, str, str]] = []
    for s in steps or []:
        if isinstance(s, dict):
            tool, idx = s.get("tool", ""), s.get("idx", 0)
            status, detail = s.get("status", ""), s.get("detail", "")
        else:
            tool, idx = getattr(s, "tool", ""), getattr(s, "index", 0)
            status, detail = getattr(s, "status", ""), getattr(s, "detail", "")
        if tool == "kb":
            rows.append((str(idx), status, detail))
    return rows


def retrieval_summary(retrieval: dict | None) -> str:
    """把检索摘要压成一行短结论（用于控件标题与首行）。"""
    r = retrieval or {}
    if not r:
        return ""
    if not r.get("called"):
        return NOT_CALLED_TEXT
    mode = r.get("mode") or ""
    if mode == "failed":
        return "检索失败"
    if mode == "empty":
        return "知识库待投喂"
    if mode == "no_hit":
        return "无命中"
    if mode == "low_relevance":
        return "低相关（不足为据）"
    hits = int(r.get("hits") or 0)
    return f"命中 {hits} 条" if hits else "已检索"


def render_retrieval(retrieval: dict | None, evidence: list[dict] | None = None,
                     steps=None, *, uid: str = "") -> None:
    """渲染本次任务的检索状态（是否调用 / 模式 / 命中数 / 来源 / 页码 / 异常态）。

    ``retrieval`` 为 ``AgentResult.retrieval``（由调度台账产出）。历史回看时
    该摘要**不落库**（本阶段不得改动数据库结构），故退化为按持久化的执行轨迹
    还原一行结论，并明确标注这是还原结果、不是当时的原始摘要。

    ``uid``：这条记录的稳定标识（见 :func:`_el_key`）。同轮脚本要渲染多条记录时
    必须传 —— 否则两条记录只要检索状态参数相同（最典型：都"未调用知识库"），
    「本次检索明细」这个 popover 就会撞自动 ID，把整轮脚本打断。
    """
    r = retrieval or {}
    if not r:
        rows = _kb_step_rows(steps)
        if not rows:
            return
        with st.expander("知识库检索状态（按执行轨迹还原）", expanded=False,
                         key=_el_key(uid, "retr_trace")):
            st.caption("历史记录只保留执行轨迹，未保存当时的检索摘要；以下为轨迹还原。")
            for idx, status, detail in rows:
                text = kb_step_text(status, detail)
                st.markdown(f"**第 {escape(idx)} 步** · {escape(text)}"
                            + (f" · {escape(detail)}" if detail else ""),
                            unsafe_allow_html=True)
        return

    called = bool(r.get("called"))
    mode = r.get("mode") or ""
    # ---- 未调用知识库：明确写"未调用"，绝不写成"检索失败" ----
    if not called:
        label = NOT_CALLED_TEXT
        with st.expander(f"知识库检索状态 · {label}", expanded=False,
                         key=_el_key(uid, "retr_state")):
            st.markdown(f"<div class='kb-line kb-off'>{escape(label)}</div>",
                        unsafe_allow_html=True)
            reason = r.get("judgement_reason") or ""
            if reason:
                st.caption(f"判断依据：{reason}")
            st.caption("本次任务未涉及需要资料依据的环节，因此没有执行检索。")
        return

    # ---- 已调用：按七态给不同措辞 ----
    if mode == "failed":
        title = "知识库检索状态 · 检索失败"
    elif mode == "empty":
        title = "知识库检索状态 · 知识库待投喂"
    elif mode == "no_hit":
        title = "知识库检索状态 · 无命中"
    else:
        title = f"知识库检索状态 · {_MODE_TEXT.get(mode, mode)}"

    with st.expander(title, expanded=(mode in ("failed", "empty")),
                     key=_el_key(uid, "retr_state")):
        if mode == "failed":
            errors = [rec.get("error") for rec in r.get("records") or []
                      if rec.get("mode") == "failed" and rec.get("error")]
            st.warning("本次未能取得检索结果：" + (errors[0] if errors else "未知原因"))
            st.caption("这是链路故障，不代表「没有相关资料」；结论中缺少文献依据的部分需人工复核。")
        elif mode == "empty":
            st.info("知识库目前是空的，还没有任何资料，本次没有可检索的内容。")
            st.caption("这不是故障——在左侧「知识库投喂」上传 PDF / MD / TXT / DOCX 即可。")
        elif mode == "no_hit":
            st.markdown("<div class='kb-line kb-warn'>检索执行成功，但库内没有匹配的段落。</div>",
                        unsafe_allow_html=True)
            st.caption("说明本地资料未覆盖该问题（不等于该问题没有研究）。可换关键词再问。")
        elif mode == "low_relevance":
            st.markdown("<div class='kb-line kb-warn'>检索只找到与问题通用词重合的段落，"
                        "与主题无关，<b>不作为依据</b>。</div>", unsafe_allow_html=True)
            st.caption("说明本地资料很可能未覆盖该主题；请换用更贴切的主题词再问，"
                       "或先补充相关资料。")
        else:
            hits = int(r.get("hits") or 0)
            st.markdown(f"<div class='kb-line kb-on'>{escape(_MODE_TEXT.get(mode, mode))}"
                        f" · 命中 {hits} 条</div>", unsafe_allow_html=True)
            if "keyword_only" in mode or "vector_only" in mode:
                st.caption("本次为降级检索：仅单一通道参与，覆盖度不如完整混合检索。")

        # ---- 命中文档与页码 ----
        lines, total = _hit_sources(evidence or [])
        if lines:
            st.markdown("**命中文档**")
            for line in lines:
                st.markdown(f"- {line}")
            if total > len(lines):
                st.caption(f"（共 {total} 处来源，此处列前 {len(lines)} 处；完整文本见「知识库依据」）")

        # ---- 本次检索明细：次数 / 复用 / 上限 / 实际查询串 ----
        st.caption(
            f"检索次数 {r.get('retrievals', 0)}/{r.get('limit', '-')}"
            f" · 复用 {r.get('reused', 0)} 次 · 未执行 {r.get('skipped', 0)} 次"
        )
        records = r.get("records") or []
        if records:
            # ⭐ 2026-11-28 第 53 轮：弹层改**懒加载**（未展开不计算）。
            #
            # 为什么改（**先测准再动手**，铁律 68 按调用来源归因）
            # ------------------------------------------------
            # Streamlit 官方文档原文：popover **默认 eager** ——
            #   "By default, all content within the popover is computed and sent
            #    to the frontend... To enable lazy execution where content only
            #    runs when the popover is open, use ``on_change="rerun"``"
            # ⇒ 未展开时，下面这些 `st.markdown`/`st.caption` **照样执行并序列化**。
            #
            # 实测口径（`tests/_run/probe_secondary_profile.py`）：
            #   · 纯计算成本是**微秒级**（records=16 → 0.011ms）—— **不是瓶颈**；
            #   · 真开销在**元素调用次数**：records=4 → 弹层体 8 次、
            #     records=12 → 24 次，占 `render_secondary` 全部调用的
            #     **≈14%（典型）/ ≈27%（大任务）** —— 不是噪声，值得改。
            #
            # ⚠️ 关键前提：**必须显式给 `on_change`**，否则 `.open` 恒为 `None`
            #    （文档：`None` if state tracking isn't enabled），守卫恒假、
            #    明细就再也不渲染了 —— 那是"优化"成功能缺失。
            # key：见 :func:`_el_key` —— 同轮渲染多条记录时，这个 popover 的
            # 自动 ID 会因"参数完全相同"而互撞（第 60 轮实测：整轮脚本中断，
            # 界面停在上一次渲染，表现为"提交第二个任务后仍停在第一个问答"）。
            pop = st.popover("本次检索明细", on_change="rerun",
                             key=_el_key(uid, "retr_detail"))
            with pop:
                if not pop.open:
                    # 未展开：只留触发按钮，正文一行不算。
                    st.caption("展开查看每次检索的查询串与命中数")
                else:
                    for i, rec in enumerate(records, 1):
                        if rec.get("reused"):
                            tag = "复用（未重复检索）"
                        elif not rec.get("executed"):
                            tag = "未执行"
                        else:
                            tag = _MODE_TEXT.get(rec.get("mode") or "", rec.get("mode") or "")
                        # 触发来源的措辞必须**如实**：`loop` 是 Agent 在多轮循环里
                        # 自己决定补的检索，把它显示成"调度器补充"是语义虚假
                        # （那会掩盖"控制流归模型"这一改造的实际效果）。
                        src = {"plan": "模型计划", "loop": "Agent 自主决定"
                               }.get(rec.get("source"), "调度器补充")
                        st.markdown(f"**{i}. {tag}** · 触发来源：{src} · 命中 {rec.get('hits', 0)} 条")
                        st.caption(f"查询：{rec.get('query') or '（空）'}")
                        if rec.get("error"):
                            st.caption(f"原因：{rec['error']}")
        # 保留用户原始问题（改写只用于检索，原文始终在案）
        original = r.get("original") or ""
        last_query = r.get("last_query") or ""
        if original and last_query and original != last_query:
            st.caption(f"原始问题（保留）：{original}")
            st.caption(f"实际用于检索的查询：{last_query}")


def phase_row_html(label: str, sub: str = "") -> str:
    """阶段行 = 主文案 + 三点动画（+ 可选等待说明副行）。

    主文案末尾的静态省略号会被去掉——它由旋转动画替代，
    避免出现"…"与动画并存（那是原来的静态三点，不是动画）。
    """
    text = escape((label or "").rstrip("…").rstrip(".").rstrip())
    html = f"<div class='phase'>{text}{_ORBIT_DOTS}"
    if sub:
        html += f"<div class='phase-sub'>{escape(sub)}</div>"
    return html + "</div>"


def phase_html(label: str) -> str:
    """兼容旧调用：只给主文案，不附等待说明。"""
    return phase_row_html(label)


# 「未投喂」是中性状态：不是故障，而是知识库还没放资料，需与「失败」区分开。
STATUS_TEXT = {
    "已执行": "完成",
    "复用": "复用已有结果",
    "跳过": "跳过",
    "失败": "失败",
    "无需工具": "无需工具",
    "未投喂": "知识库待投喂",
}

#: 任务书 §六.2 的**步骤四态**口径（V3 阶段四 · #321）。判定一律读真实 ``status``：
#:   · **已完成** —— ``已执行``；``复用`` 也算（台账判重、未重复检索，事情确实做完了）；
#:   · **失败**   —— ``失败``；
#:   · **当前**   —— 由**真实阶段事件**给出（执行期的阶段行），不是估算；
#:   · **待执行** —— ⚠️ **不预置占位槽**。生产默认走有界自主循环
#:                  （``agent_core.AGENT_LOOP``，判据 J1：控制流归模型），
#:                  每一步要等模型看过上一步的观察之后才定，运行期**没有步骤清单**。
#:                  编造"第 3 / 第 4 步"就是编造进度 —— 违反任务书第 1 条。
#:                  UI 侧改为**如实说明机制**（见 ``NO_PENDING_NOTE``）。
STEP_DONE = ("已执行", "复用")
STEP_FAILED = ("失败",)

#: 轨迹前缀标记：已完成 ✓ / 失败 ✗ / 其余（跳过·无需工具·未投喂）中性短横线 ——
#: 只有真正跑成的才算成功，不把"跳过/待投喂"伪装成完成。
_STATUS_MARK = {**{s: "✓" for s in STEP_DONE}, **{s: "✗" for s in STEP_FAILED}}

#: 「待执行步骤」那一态的**如实说明**（任务书 §六.2 第四态）。
#: ⚠️ 这不是"暂时没做"，而是**架构上不存在**：循环模式下后续动作由模型逐步决定，
#:    无法在某一刻列出"接下来还有哪几步"。把它说清楚，比画一排灰槽更诚实，
#:    也顺带告诉用户"它不是在跑固定流水线"。
NO_PENDING_NOTE = (
    "关于「待执行步骤」：本系统不预置后续步骤 —— 每一步都由模型看过上一步的"
    "结果之后才决定，因此运行期没有「接下来还有哪几步」的清单可以展示。"
    "上方列出的是**已经真实跑完**的步骤（以及失败项）。"
)


def steps_counts(steps) -> tuple[int, int]:
    """数出 ``(已完成, 失败)`` 步数——读的是真实 ``status``，不做估算。"""
    done = fail = 0
    for s in steps or []:
        if isinstance(s, dict):
            status = s.get("status", "")
        else:
            status = getattr(s, "status", "")
        if status in STEP_DONE:
            done += 1
        elif status in STEP_FAILED:
            fail += 1
    return done, fail


def display_model_name(raw: str | None) -> str:
    """把配置里的**原始模型 id** 清洗成**展示名**（纯函数，便于单测）。

    ⚠️ 2026-11-27 第 51 轮：本函数原在 ``views/assistant.py``，**下移到本模块**
    是因为它现在有两个调用方 —— 助手页的输入框内嵌模型名（``_composer_model_var``）
    与侧栏底部的"模型"栏（``ui_nav._render_side_footer``）。用户 2026-11-27
    明确要求「**模型名称统一显示为 DeepSeek V4 Flash**」——"统一"意味着
    **全站同一份清洗规则**，所以不能各写一份（两份规则早晚会漂移，届时
    输入框显示 ``DeepSeek V4 Flash``、侧栏却显示 ``DeepSeek-V4-Flash-0731``）。
    依赖方向也不允许 ``ui_nav`` 反向 import ``views``（页面依赖导航，反向即成环）。

    输入 → 输出（本项目当前真实配置即第一例）：
        ``DeepSeek-V4-Flash-0731``         →  ``DeepSeek V4 Flash``   ← 真实配置
        ``deepseek-ai/DeepSeek-V4-Flash``  →  ``DeepSeek V4 Flash``
        ``deepseek-ai/DeepSeek-V3.2``      →  ``DeepSeek V3.2``
        ``未配置`` / ``""`` / ``None``      →  ``未配置``

    规则（**通用清洗，不是硬编码** —— 任务书 §八 明令禁止硬编码模型名，
    §九 要求"模型名称随模型切换实时更新"）：
      ① 去掉供应商/命名空间前缀（``vendor/`` 的最后一段）——
         前缀对用户无信息量，也正是 §3.1 点名要剔除的"模型供应商"；
      ② 去掉末尾的**日期快照后缀**——厂商给同一模型打的"某日快照"标记，
         对用户是纯噪声。判据覆盖两种常见写法（都是**通用形态，不含任何
         具体型号字符串**）：
           · 紧凑型 ``-0731`` / ``-20241022``（``-`` + 4 位或 8 位数字）
           · 分隔型 ``-2024-08-06``
         这正是把本项目真实配置 ``DeepSeek-V4-Flash-0731`` 显示成用户要求的
         ``DeepSeek V4 Flash`` 的落点；换任何模型都按同一规则走；
         ⚠️ 只删**末尾**那一处，且必须是"数字块/日期"：``DeepSeek-V3.2``
            不会被误伤（末尾是 ``.2``，不是 ``-数字``）。
      ③ 连字符转空格（``DeepSeek-V4-Flash`` → ``DeepSeek V4 Flash``）；
      ④ **不做**版本号裁剪／缩写（不猜厂商命名法，改不动就不动——
         宁可显示原始名，也不误伤一个真名字）；
      ⑤ 结果为空时回退原文；原文也为空则给 ``"未配置"``。

    ⚠️ 规则③的判据是「连字符**至少一侧是字母**」而不是"两侧都是字母"：
      第一版写成 ``(?<=[A-Za-z])-(?=[A-Za-z])``（两侧都必须字母），实测
      ``DeepSeek-V4-Flash`` 只转出 ``DeepSeek V4-Flash``（``4-F`` 那侧是
      数字→字母，被漏掉）—— **与用户明确要求的 ``DeepSeek V4 Flash`` 不符**。
      现放宽为"任一侧是字母"，实测得到目标结果。
      **数字-数字**的连字符（如 ``Qwen2.5-72B``）仍**保留**：那更像型号内部
      的分隔（2.5 与 72B 是两段型号），拆开会读成 ``Qwen2.5 72B``——两种读法
      都说得通，故**取保守**：不动它（"宁可少改，不误伤一个真名字"）。
      代价（如实记录，不隐瞒）：纯嵌入模型名 ``bge-m3`` 会被显示成 ``bge m3``。
      该副作用**在输入框那个调用点不可达**——那里传的是 ``active_model()``，
      即**对话模型**（``config`` 的 ``LLM_MODEL``），嵌入模型走的是另一份配置、
      从不进入这个展示位。若将来它真出现在这里，"bge m3" 仍是可读的，不构成错误。

    ⚠️ 刻意**做成纯函数并单独导出**：界面测试可直接断言映射表，
    而不用起 Streamlit runtime（``tests/app_test.py`` 依赖此写法）。
    """
    import re as _re
    text = str(raw or "").strip()
    if not text:
        return "未配置"
    # ① 取最后一段（去 vendor 前缀）。
    tail = text.rsplit("/", 1)[-1].strip() or text
    # ② 去掉末尾日期快照后缀（两种通用形态，见 docstring；无型号字符串）。
    tail = _re.sub(r"-(?:\d{8}|\d{4}|\d{4}-\d{2}-\d{2})$", "", tail).strip() or tail
    # ③ 连字符 → 空格（**仅当另一侧是字母**，纯数字-数字的保留，见 docstring）。
    # ⑤ 顺带收拢多余空白（``a--b`` / 首尾空格都不会留下双空格）。
    pretty = _re.sub(r"(?<=[A-Za-z0-9])-(?=[A-Za-z])|(?<=[A-Za-z])-(?=[A-Za-z0-9])",
                     " ", tail)
    pretty = _re.sub(r"\s+", " ", pretty).strip()
    return pretty or text


def steps_trace_title(steps) -> str:
    """轨迹折叠标题：如实带出四态里**可见的两态**计数（已完成 / 失败）。

    ⚠️ 刻意保留「执行轨迹」四字 —— ``tests/app_test.py`` 对历史详情页有一处
    文本级断言（``"执行轨迹" in page_text``），改掉它就是制造一次"假红"。
    """
    done, fail = steps_counts(steps)
    title = f"执行轨迹（已完成 {done} 步"
    if fail:
        title += f" · 失败 {fail} 步"
    return title + "）"


def format_trace(steps) -> str:
    """执行轨迹的纯文本形式（供流式阶段占位显示）。

    返回的是纯文本；调用方负责转义后再拼 HTML。
    """
    lines = []
    for s in steps:
        mark = _STATUS_MARK.get(s.status, "–")
        lines.append(f"{mark} {s.index}. {s.description}  ·  {STATUS_TEXT.get(s.status, s.status)}")
    return "\n".join(lines)


def render_trace_steps(steps, *, pending_note: bool = False) -> None:
    """渲染执行轨迹（接受 Step 对象或库中读出的 dict）。

    每步一张轨迹卡：圆形序号 + 描述 + 工具 + 状态；序号与状态用色阶区分
    （已执行/复用=蓝，跳过/失败=灰），但不引入红绿评分感。

    ``pending_note``：是否附上「待执行步骤」态的口径说明（执行期用 True）。
    见 :data:`NO_PENDING_NOTE` —— 该态在本架构下**不存在**，故不画占位槽，
    只如实说明为什么没有（任务书 §六.2 第四态）。
    """
    if not steps:
        return
    rows = []
    for s in steps:
        if isinstance(s, dict):
            idx, desc = s.get("idx", 0), s.get("description", "")
            tool, status, detail = s.get("tool", ""), s.get("status", ""), s.get("detail", "")
        else:
            idx, desc, tool, status, detail = s.index, s.description, s.tool, s.status, s.detail
        tool_line = f'<span class="ahu-step-tool">{escape(tool)}</span>' if tool else ""
        detail_line = ""
        if detail:
            detail_line = f'<div style="flex-basis:100%;"><span class="meta">{escape(detail)}</span></div>'
        # 状态标记前缀（✓ / ✗ / –）与文字并排：色觉之外还能靠字符区分成败，
        # 与历史回看时的纯文本轨迹（format_trace）口径一致。
        mark = _STATUS_MARK.get(status, "–")
        rows.append(
            f'<div class="ahu-step">'
            f'<span class="ahu-step-no">{escape(str(idx))}</span>'
            f'<span>{escape(desc)}</span>'
            f'{tool_line}'
            f'<span class="meta" style="margin-left:auto;">'
            f'{escape(mark)} {escape(STATUS_TEXT.get(status, status))}</span>'
            f'{detail_line}'
            f'</div>'
        )
    st.markdown("".join(rows), unsafe_allow_html=True)
    if pending_note:
        st.caption(NO_PENDING_NOTE)


def render_trace(steps, expanded: bool = False, *, pending_note: bool = False) -> None:
    """执行轨迹折叠块（四态里**已完成 / 失败**两态的真实计数进标题）。

    ``expanded``：默认收起，执行期由调用方传 True 展开当前进度。
    ``pending_note``：附「待执行步骤」口径说明（仅执行期需要）。
    """
    if not steps:
        return
    with st.expander(steps_trace_title(steps), expanded=expanded):
        render_trace_steps(steps, pending_note=pending_note)


# 方案预审三档结论的展示文字（去掉图标，靠文字与层级区分）
SEVERITY_HELP = {
    "缺少说明": "方案正文完全未提及该要素。",
    "建议补充": "提到了，但表述笼统，不足以让他人复现。",
    "需要专业人员确认": "涉及安全/伦理/生物安全，超出系统判断范围。",
}


def render_protocol(protocol: dict | None, *, uid: str = "") -> None:
    """渲染实验方案预审结果（纯规则检查清单，非模型评审）。

    展示口径刻意保守：顶部先摆边界声明，再摆三档计数，最后才逐项展开，
    避免读者把"缺项清单"当成"方案质量评分"。

    ``uid``：这条记录的稳定标识（见 :func:`_el_key`），同轮渲染多条记录时必须传。
    """
    if not protocol or not isinstance(protocol, dict):
        return
    if not protocol.get("success"):
        st.warning(f"方案预审未完成：{protocol.get('message', '未知原因')}")
        return

    review = protocol.get("review") or {}
    findings = review.get("findings") or []
    counts = {"缺少说明": 0, "建议补充": 0, "需要专业人员确认": 0}
    for f in findings:
        key = f.get("severity")
        if key in counts:
            counts[key] += 1

    title = (
        f"实验方案预审 · 缺少 {counts['缺少说明']} 项 · "
        f"建议补充 {counts['建议补充']} 项 · 需专业确认 {counts['需要专业人员确认']} 项"
    )
    with st.expander(title, expanded=True, key=_el_key(uid, "proto")):
        name = protocol.get("filename") or "方案"
        st.caption(
            f"文件：{name}（来源格式 {protocol.get('source')}） · "
            f"正文 {review.get('char_count', 0)} 字 · "
            f"检查 {review.get('checked_items', 0)} 项必备要素 · "
            f"要素提及率 {float(review.get('mention_ratio') or 0):.0%}"
            f"（{review.get('mentioned_items', 0)}/{review.get('checked_items', 0)}）"
        )
        if protocol.get("note"):
            st.caption(f"提取说明：{protocol['note']}")

        # 边界声明放最显眼位置（全部展示，不做过滤——限定条件一条都不能少）
        for note in protocol.get("caveats") or []:
            st.markdown(f'<div class="ahu-note">{escape(note)}</div>',
                        unsafe_allow_html=True)

        # 三档计数：刻意**不用**红/黄/绿评分色——它们是"缺项清单"的分类，
        # 不是质量评分；用同色统计卡只做计数，避免被读成打分。
        st.markdown(
            '<div class="ahu-stats">'
            + "".join(
                f'<div class="ahu-stat">'
                f'<div class="ahu-stat-num">{v}</div>'
                f'<div class="ahu-stat-lbl">{escape(k)}</div>'
                f'</div>'
                for k, v in counts.items()
            )
            + '</div>',
            unsafe_allow_html=True,
        )
        with st.popover("三档结论含义", key=_el_key(uid, "proto_help")):
            for k, v in SEVERITY_HELP.items():
                st.markdown(f"**{k}**：{v}")

        if not findings:
            st.success("13 项必备要素均有提及，未发现缺项。（这不代表方案设计科学。）")
        else:
            # 按完整性 / 可复现性分组展示，便于逐条核对
            for group in ("完整性", "可复现性"):
                rows = [f for f in findings if f.get("group") == group]
                if not rows:
                    continue
                st.markdown(f"**{group}（{len(rows)} 项）**")
                for f in rows:
                    st.markdown(f"**{f.get('name')}** — {f.get('severity')}")
                    st.caption(f.get("detail", ""))
                    hits = f.get("hits") or []
                    if hits:
                        st.caption("命中关键词：" + "、".join(hits[:8]))
                    st.caption(f"影响：{f.get('impact', '')}")
                    st.caption(f"建议：{f.get('advice', '')}")

        vague = review.get("vague_phrases") or []
        if vague:
            st.markdown("**笼统表述提示**")
            st.caption("以下表述不足以让他人复现实验：" + "、".join(vague))


def render_credibility(cred: dict | None) -> None:
    """渲染可信度分级（等级由确定性规则算出，非模型自评）。

    刻意不用进度条或彩色评级条——那会把"证据支持程度"读成"结论靠谱程度"。
    改为三项可数指标（依据可定位 / 独立核查 / 数字工具）+ 逐条理由。

    ⚠️ **必须对非字典输入容错**：``credibility`` 在库里是 JSON 文本列，
    正常情况下存的是 ``Credibility.to_dict()``（字典）；但历史遗留数据、
    早期版本的写入、或人工补录都可能是**字符串**（例如只存了等级 ``"B"``）。
    实测：一旦如此，这里原实现的 ``cred.get(...)`` 会抛
    ``AttributeError: 'str' object has no attribute 'get'``，
    **整页（历史详情）直接崩成异常页**——而不是少显示一个折叠块。
    故先归一为字典，非字典时按"仅有等级"降级展示。
    """
    if not cred:
        return
    if isinstance(cred, str):
        # 兼容"只存了等级"的历史数据：不臆造其它字段，只如实显示等级。
        cred = {"level": cred, "label": "（历史数据未记录详细口径）"}
    if not isinstance(cred, dict):
        return
    level = cred.get("level", "-")
    with st.expander(f"结论可信度：{level} 级 · {cred.get('label', '')}", expanded=False):
        locatable = f"{cred.get('evidence_locatable', 0)}/{cred.get('evidence_total', 0)}"
        # ⚠️ 第 66 轮 BUG-003：正文为空时 ``guard_passed`` 仍是 True（没有
        #    error 而已），直接显示「通过」就是那张凭空发的"已核查通过"证书。
        #    代码侧的信用口径见 ``credibility.assess``；这里**如实说明"无核查对象"**，
        #    而不是把"没东西可核"写成"核查通过"。
        _has_body = cred.get("has_body", True)
        guard = ("无核查对象" if not _has_body
                 else ("通过" if cred.get("guard_passed") else "未通过"))
        toolnum = "有" if cred.get("has_tool_numbers") else "无"
        st.markdown(
            '<div class="ahu-stats">'
            f'<div class="ahu-stat"><div class="ahu-stat-num">{escape(locatable)}</div>'
            f'<div class="ahu-stat-lbl">可定位依据（条）</div></div>'
            f'<div class="ahu-stat"><div class="ahu-stat-num">{escape(guard)}</div>'
            f'<div class="ahu-stat-lbl">独立核查</div></div>'
            f'<div class="ahu-stat"><div class="ahu-stat-num">{escape(toolnum)}</div>'
            f'<div class="ahu-stat-lbl">数字工具支撑</div></div>'
            f'<div class="ahu-stat"><div class="ahu-stat-num">{escape(str(cred.get("score")))}</div>'
            f'<div class="ahu-stat-lbl">证据支持分</div></div>'
            '</div>',
            unsafe_allow_html=True,
        )
        st.markdown(f'<div class="ahu-note">'
                    f'等级为系统内部证据支持程度，不是统计学概率或真实性证明。</div>',
                    unsafe_allow_html=True)
        for reason in cred.get("reasons", []):
            st.markdown(f"- {reason}")


def render_guard_report(report: dict | None) -> None:
    """渲染 Guard 报告（接受 guard.to_dict() 的结构）。"""
    if not report or not isinstance(report, dict):
        return
    with st.expander("ResearchGuard 核查报告", expanded=False):
        checks = report.get("checks") or []
        if checks:
            st.caption("核查项：" + " / ".join(checks))
        issues = report.get("issues") or []
        if report.get("passed"):
            st.success("通过：未发现引用伪造、数字编造或安全提示缺失")
        else:
            st.error(f"发现 {len(issues)} 项问题：")
            for issue in issues:
                st.markdown(f"- **{issue.get('kind')}**（{issue.get('severity')}）：{issue.get('detail')}")
        # 能力边界说明（S1，2026-11-23）：防止用户把"确定性核查"误读成"完整科研事实核验"。
        st.caption(
            "说明：本核查为**确定性数据与数值一致性校验**，不是完整的科研事实核验；"
            "增减方向颠倒、实验对象错配、温度/时间/浓度等条件错配无法可靠判断。"
        )


def render_charts(charts: list | None) -> None:
    """渲染统计图（F 块）：把库里存的**规格**现画成内联 SVG。

    口径纪律
    --------
    - 图里的数字**全部来自规格**（``app.chart_svg`` 由 ``stats.analyze()``
      算好写入，见 ``task_result.charts_of``），本函数**不重算、不补零**。
    - 规格画不出图（退化 / 历史格式）时**如实跳过**，不画空框充数。
    - 顶部如实标注"统计图由代码依据真实数据生成"，避免被读成示意插图。

    ⚠️ 为什么在渲染时画而不是把 SVG 存库：与 ``protocol`` 同构——库里存数字，
    图在渲染时现画。这样历史回看看到的图与数据**永远同源**，且不必把几百行
    XML 反复写进任务表（旧数据的规格缺失时也不会误显示成"图丢了"）。
    ⚠️ 兼容：历史记录里若直接存了 SVG 字符串（``svg`` 键），
    :func:`app.chart_svg.render_spec` 会原样返回，不再重画。
    """
    if not charts or not isinstance(charts, list):
        return
    try:
        from app.chart_svg import render_spec
    except Exception:  # noqa: BLE001 - 渲染层不该因绘图模块不可用而崩
        st.caption("统计图不可用（绘图模块未就绪），数据本身不受影响。")
        return

    rendered: list[tuple[dict, str]] = []
    for spec in charts:
        if not isinstance(spec, dict):
            continue
        svg = render_spec(spec)
        if svg:
            rendered.append((spec, svg))
    if not rendered:
        return

    with st.expander(f"统计图（{len(rendered)} 张）", expanded=True):
        st.markdown('<div class="ahu-note">统计图由代码依据你上传的真实数据生成'
                    '（统计量由 pandas/scipy 计算，图表仅作可视化）——'
                    '图中数字与下方统计口径同源，未做任何平滑或估算。</div>',
                    unsafe_allow_html=True)
        for spec, svg in rendered:
            st.markdown(f'<div class="ahu-chart">{svg}</div>',
                        unsafe_allow_html=True)
            bits = []
            if spec.get("filename"):
                bits.append(f"来源：{spec['filename']}")
            if spec.get("test"):
                bits.append(f"检验：{spec['test']}"
                            + (f"，p={spec['p_value']}"
                               if spec.get("p_value") is not None else ""))
            if spec.get("note"):
                bits.append(str(spec["note"]))
            # 跳过项的口径说明（如"该列无离散度"）也照样列出来，不藏。
            if bits:
                st.caption(" · ".join(bits))


def render_reports(reports: list | None) -> None:
    """渲染报告导出产物（F 块 ``save_report``）：列出已生成的 Word / PDF 文件。

    口径纪律
    --------
    - 只列**真实生成**的文件（``size > 0`` 且无 ``error``）；失败项**如实说明**
      失败原因，不假装成功。
    - 文件名由 ``ui_export.save_report_files`` 写入，本函数**不重命名、不美化**。

    ⚠️ 定位：这是"**已落盘到用户数据目录**的报告"，与历史页那份"当前页临时生成、
    点按钮才下载"的导出**不是同一件事**——前者是任务产物（留档），后者是按需下载。
    两者内容同源（都出自 `ui_export.record_to_blocks`），只是触达方式不同。
    """
    if not reports or not isinstance(reports, list):
        return
    ok = [r for r in reports
          if isinstance(r, dict) and r.get("name") and not r.get("error")]
    bad = [r for r in reports
           if isinstance(r, dict) and r.get("error")]
    if not ok and not bad:
        return

    with st.expander(f"报告文件（{len(ok)} 个）", expanded=bool(ok)):
        if ok:
            st.markdown('<div class="ahu-note">本次任务已把结论导出为文件，'
                        '保存在本机数据目录（报告与结论同源，未新增未经核查的表述）。'
                        '</div>', unsafe_allow_html=True)
            for r in ok:
                size = int(r.get("size") or 0)
                kb = f"{size / 1024:.1f} KB" if size else "—"
                st.caption(f"· {r.get('name')}（{str(r.get('format') or '').upper()} · {kb}）")
        if bad:
            # 失败项如实列出：不把"没导出成功"混成"导出成功"。
            st.caption("以下格式未能导出：" + "；".join(
                f"{str(r.get('format') or '')}: {r.get('error')}" for r in bad))


# ---------------------------------------------------------------------------
# 审查回执（P1-6）
#
# 为什么需要"回执"这一张单子，而不是再多一个折叠块：
#   核查结论分散在「方案预审」「ResearchGuard 核查报告」「结论可信度」三处，
#   每处只讲自己那一项。而用户和评审真正要问的是"**这次到底查了什么、
#   什么没查**"——这是个**汇总**问题。分散展示必然答不上来，也就必然被
#   读成"都查过了、没问题"。回执把各类核查的**结论**与**明确没做的那部分**
#   摆在同一张单子上，并写明它不是评审结论。
# ---------------------------------------------------------------------------

#: 回执里「本次未涵盖的核查」。**刻意写死在代码里，不按任务动态生成**——
#: 这几条是本系统的能力边界，不是某次任务的运行结果。若随任务变化，就等于在
#: 暗示"有时候我们确实全查了"。多写一句是夸大，少写一句是隐瞒。
RECEIPT_GAPS: tuple[str, ...] = (
    "文献本身是否存在、是否被正确解读（只核对引用与库内材料是否一致）",
    "增减方向颠倒、实验对象错配、温度/时间/浓度等条件错配",
    "知识库覆盖范围之外的事实（库里没有，系统就无从核查）",
    "人工复核与签署（本回执为系统自动生成，无人工签字）",
)


def _receipt_time(record: dict) -> str:
    """回执时间：取库里的真实时间戳，取不到写「—」，**不填当前时间**——
    回执要能当证据看，时间必须是这次的，不能是"你看的这次"。"""
    for key in ("finished_at", "created_at", "updated_at", "time"):
        val = record.get(key)
        if val:
            return str(val)[:19].replace("T", " ")
    return "—"


def receipt_rows(record: dict) -> list[dict]:
    """回执的四行结论。每行 ``{"item", "verdict", "detail", "executed"}``。

    数据**只来自任务记录里已有的产物**（``guard`` / ``credibility`` / ``protocol``），
    没有产物就写「未执行」并置 ``executed=False``——绝不渲染成"通过"。
    """
    guard = record.get("guard") if isinstance(record.get("guard"), dict) else None
    cred = record.get("credibility") if isinstance(record.get("credibility"), dict) else None
    protocol = record.get("protocol") if isinstance(record.get("protocol"), dict) else None
    rows: list[dict] = []
    # ⚠️ 第 66 轮 BUG-003：本次**有没有正文**。回执最容易犯的错，就是把"没有可核的
    #    东西"渲染成"已核查通过"—— 这正是改造前界面上那条虚假依据（用户 E-05/E-06）。
    #    判据取可信度记录里的真实字段（同一份产物），老数据缺键时按 True 处理（不误判）。
    has_body = (cred or {}).get("has_body", True) if isinstance(cred, dict) else True

    # 1. 依据可定位性
    if cred:
        loc, total = cred.get("evidence_locatable", 0), cred.get("evidence_total", 0)
        rows.append({"item": "依据可定位",
                     "verdict": f"{loc}/{total} 条",
                     "detail": "可打开到具体材料的条目数（非引用篇数）",
                     "executed": True})
    else:
        rows.append({"item": "依据可定位", "verdict": "未执行",
                     "detail": "本次未产出可信度分级记录", "executed": False})

    # 2. Guard 核查
    if guard:
        issues = guard.get("issues") or []
        checks = guard.get("checks") or []
        if guard.get("passed") and not has_body:
            # ``passed=True`` 只说明"没报错"；正文为空时它**什么都没核**。
            verdict = "无核查对象"
            detail = "本次没有产出正文，独立核查没有可核的内容（并非「已核查通过」）"
        elif guard.get("passed"):
            verdict = "通过"
            detail = "未发现引用伪造、数字编造或安全提示缺失"
        else:
            verdict = f"{len(issues)} 项问题"
            detail = "；".join(f"{i.get('kind')}（{i.get('severity')}）"
                               for i in issues[:4]) or "有问题但未记录明细"
        if checks:
            detail = f"核查项：{' / '.join(str(c) for c in checks)}；{detail}"
        rows.append({"item": "Guard 核查", "verdict": verdict,
                     "detail": detail, "executed": True})
    else:
        rows.append({"item": "Guard 核查", "verdict": "未执行",
                     "detail": "本次任务没有生成核查报告", "executed": False})

    # 3. 结论可信度
    if cred and not has_body:
        # ⚠️ 第 66 轮 BUG-003：正文为空时**没有可评级的结论**。照旧写「C 级（依据不足）」
        #    会被读成"答了但没依据"—— 与事实不符（本次是**没答**）。
        rows.append({"item": "结论可信度", "verdict": "未评",
                     "detail": "本次没有产出正文，没有可评级的结论",
                     "executed": False})
    elif cred:
        rows.append({"item": "结论可信度",
                     "verdict": f"{cred.get('level', '-')} 级",
                     "detail": str(cred.get("label") or "—"),
                     "executed": True})
    else:
        rows.append({"item": "结论可信度", "verdict": "未执行",
                     "detail": "本次任务没有生成可信度分级", "executed": False})

    # 4. 方案预审（只有交了方案才存在）
    if protocol and protocol.get("success"):
        review = protocol.get("review") or {}
        findings = review.get("findings") or []
        counts: dict[str, int] = {}
        for item in findings:
            sev = str(item.get("severity") or "其他")
            counts[sev] = counts.get(sev, 0) + 1
        detail = "、".join(f"{k} {v} 项" for k, v in counts.items()) or "未发现缺项"
        rows.append({
            "item": "方案预审",
            "verdict": f"提及率 {float(review.get('mention_ratio') or 0):.0%}",
            "detail": f"文件：{protocol.get('filename') or '方案'}；{detail}"
                      "（只查有没有提到，不判断写得对不对）",
            "executed": True})
    else:
        rows.append({"item": "方案预审", "verdict": "本次无方案",
                     "detail": "本任务未提交实验方案文件，因此未做要素预审",
                     "executed": False})
    return rows


def receipt_text(record: dict) -> str:
    """回执的**纯文本**形态（复制/留档用）。与界面展示同源，避免两套口径。"""
    task_id = record.get("task_id") or record.get("id") or "—"
    lines = [
        "审查回执（系统自动生成，非评审结论）",
        f"任务编号：{task_id}",
        f"生成时间：{_receipt_time(record)}",
        "",
    ]
    for row in receipt_rows(record):
        lines.append(f"[{row['verdict']}] {row['item']} —— {row['detail']}")
    lines.append("")
    lines.append("本次未涵盖的核查：")
    lines.extend(f"- {gap}" for gap in RECEIPT_GAPS)
    lines.append("")
    lines.append("说明：本回执由确定性规则生成，只记录本次实际执行过的核查与结果，"
                 "不构成科研结论、评审意见或质量担保。")
    return "\n".join(lines)


def render_review_receipt(record: dict) -> None:
    """渲染审查回执（P1-6）。四类核查全未执行时不显示——空回执比没有回执更容易
    被误读成"查过了"。"""
    rows = receipt_rows(record)
    if not any(row["executed"] for row in rows):
        return
    task_id = record.get("task_id") or record.get("id") or ""
    with st.expander(f"审查回执 · 编号 {task_id or '—'} · {_receipt_time(record)}",
                     expanded=False):
        st.markdown('<div class="ahu-note">本回执由确定性规则生成，'
                    '记录本次<b>实际执行过</b>的核查与结果，不是评审结论，'
                    '也不构成质量担保。</div>', unsafe_allow_html=True)
        for row in rows:
            mark = "" if row["executed"] else "（未执行）"
            st.markdown(f"- **{escape(row['item'])}**：{escape(row['verdict'])}{mark}"
                        f"  \n  <span class='meta'>{escape(row['detail'])}</span>",
                        unsafe_allow_html=True)
        st.markdown("**本次未涵盖的核查**")
        for gap in RECEIPT_GAPS:
            st.markdown(f"- {escape(gap)}")
        render_copy_bar(receipt_text(record), key=f"receipt_{task_id}")


def render_secondary(record: dict, *, scope: str = "") -> None:
    """渲染"次要信息"：检索状态、轨迹、依据、预审、核查、可信度。

    统一折叠并置于正文之后——它们重要但不该抢正文的阅读顺序。
    检索状态排在轨迹之前：它回答的是"这次有没有查资料、查成什么样"，
    比"分了哪几步"更接近用户真正想知道的事。

    ⚠️ 各字段先做**类型归一**：库里这些列都是 JSON 文本，正常是 list/dict，
    但历史遗留或人工补录可能是别的类型。历史页是**读旧数据**的场景，
    一个字段类型不对不该让整页崩掉（实测曾因此整页抛 AttributeError）。

    ``scope``：调用场景（``main`` / ``replay`` / ``hist``）。与记录编号一起
    组成 ``uid`` 传给下面各块 —— **同轮脚本渲染多条记录时必须区分**，
    否则「本次检索明细」等带状态布局元素会撞自动 ID 而中断整轮渲染
    （第 60 轮修复，详见 :func:`_el_key`）。
    """
    retrieval = record.get("retrieval") if isinstance(record.get("retrieval"), dict) else None
    steps = record.get("steps") if isinstance(record.get("steps"), list) else None
    evidence = record.get("evidence") if isinstance(record.get("evidence"), list) else None
    guard = record.get("guard") if isinstance(record.get("guard"), dict) else None
    protocol = record.get("protocol") if isinstance(record.get("protocol"), dict) else None
    charts = record.get("charts") if isinstance(record.get("charts"), list) else None
    reports = record.get("reports") if isinstance(record.get("reports"), list) else None

    uid = record_uid(record, scope)

    if retrieval or steps:
        render_retrieval(retrieval, evidence, steps, uid=uid)
    if steps:
        render_trace(steps, expanded=False)
    if evidence:
        render_evidence(evidence)
    # 统计图排在依据之后、预审之前：它是"这次基于数据算出了什么"，
    # 与依据同属"支撑结论的材料"，比过程性审查更靠近结论。
    if charts:
        render_charts(charts)
    # 报告导出产物紧随统计图：二者都是"结论的可带走形态"（图 / 文件）。
    if reports:
        render_reports(reports)
    if protocol:
        render_protocol(protocol, uid=uid)
    if guard:
        render_guard_report(guard)
    if record.get("credibility"):
        render_credibility(record["credibility"])
    # 审查回执（P1-6）排在最后：它是对上方各块的**汇总**，读完细节再看汇总
    # 才不会被"单看某一项都通过了"带偏。放在 ``render_secondary`` 里而不是
    # 助手页，是为了让**历史回看**同样有回执——评审翻库里的旧任务时也得看到
    # "当时查了什么、没查什么"，否则回执只在实时页面存在，等于没有留档。
    render_review_receipt(record)


# ---------------------------------------------------------------------------
# 右侧状态面板（科研工作台右栏）
#
# 【口径】面板里的每个数字都必须来自**本次/最近一次任务的真实产物**：
#   · 任务状态 —— 运行中取实时阶段；结束取真实通道与调度步数；
#   · 知识库引用 —— 取 evidence 的真实条数与"文件名 · 第X页"（与正文依据同源）；
#   · 审查状态 —— 取 Guard 的**真实核查项**（引用核查/数据核查/安全核查）与
#     可信度分级的真实等级。
# 【不做】不编造进度百分比、不编造"预计剩余时间"、不编造引用篇数——
#   这些在目标设计图里是示意，落到本系统必须换成可核对的值，否则就是在骗评委。
# ---------------------------------------------------------------------------

#: 任务状态 → 中文标签（与 ``task_manager.STATUS_LABELS`` 同源口径）。
#: ⚠️ 这里**不 import task_manager**（``ui_render`` 是纯渲染层，import 数据层
#: 会形成"渲染 → 数据"的反向依赖，也会让右栏面板的单元测试被迫起数据库）。
#: 这是本层唯一允许的文案副本，两处一旦改动需同步（有测试锁死键集合）。
_STATUS_LABELS = {
    "pending": "等待执行",
    "running": "正在执行",
    "completed": "已完成",
    "failed": "执行失败",
    "cancelled": "已取消",
    "interrupted": "执行中断",
}


def _panel_latest() -> dict | None:
    """取"当前要展示的任务记录"：优先历史回看，其次本轮最后一条。"""
    rp = st.session_state.get("replay")
    if rp:
        return rp
    hist = st.session_state.get("history") or []
    return hist[-1] if hist else None


def _panel_run_snapshot() -> dict:
    """运行期快照：由流式回调实时写入，供右栏"任务状态"显示当前阶段。"""
    return st.session_state.get("_panel_run") or {}


def _panel_state() -> tuple[str, str, str]:
    """算右栏「任务状态」三件套：``(状态标签 HTML, 当前提问, 进行说明)``。

    抽成函数是为了让**折叠态**与**展开态**共用同一份判据 —— 两处各算一次
    必然漂移（"收起时说已完成、展开时说执行失败"这种自相矛盾最难查）。

    ⚠️ 2026-11-24（#323）：原先无论任务什么状态都硬写「已完成」+「调度 N 步」
    —— 一条**失败**任务在右栏里会显示成"已完成"，这是**与事实相反**的展示
    （任务书口径：状态必须来自真实执行事件）。改为读真实 ``status`` 出标签。
    """
    run = _panel_run_snapshot()
    rec = _panel_latest()
    if run.get("running"):
        phase = run.get("phase") or PHASE_PLAN
        tag = '<span class="ahu-panel-tag">运行中</span>'
        q = run.get("prompt") or "—"
        line = PHASE_LABEL.get(phase, "处理中")
    elif rec:
        status = rec.get("status") or rec.get("task_status") or "completed"
        steps = rec.get("steps") or []
        q = rec.get("user") or rec.get("user_input") or "—"
        if status == "completed":
            # ⚠️ 第 56 轮：**刻意保持 idle（暖灰）**。用户第 4 项只点名
            #    「可用 / 已就绪」这类**就绪信号**改绿；"已完成"不在清单内，
            #    且本面板（右栏）已随页面重塑移除、实际界面不可见
            #    ⇒ 不顺手扩张（用户明确"不要顺手改其它地方"）。
            tag = '<span class="ahu-panel-tag idle">已完成</span>'
            line = f"调度 {len(steps)} 步"
        else:
            label = _STATUS_LABELS.get(status, status)
            # ⚠️ 第 56 轮配色：基类 .ahu-panel-tag 现为**语义绿**（"活着"信号）。
            #    但"失败/取消/中断"属**反向态**，绿色会传达相反语义
            #    ⇒ 走 `.err` 红档（本文件既有错误色 #B42318，不新造色）。
            #    ⚠️ 与基类拆分后，"正向=绿 / 中性=idle 暖灰 / 失败=err 红"三档齐全。
            err = status in ("failed", "cancelled", "interrupted")
            cls = "ahu-panel-tag err" if err else "ahu-panel-tag"
            tag = f'<span class="{cls}">{escape(str(label))}</span>'
            failed = [s for s in steps if isinstance(s, dict)
                      and s.get("status") == "失败"]
            if failed:
                line = f"停在：{failed[0].get('description', '') or '某一步'}"
            else:
                line = f"{label}（{len(steps)} 步轨迹已保留）"
    else:
        tag = '<span class="ahu-panel-tag idle">待机</span>'
        q = "还没有任务"
        line = "在下方输入框提问即可开始"
    return tag, q, line


def status_panel_compact_html() -> str:
    """右栏**折叠态**的一行摘要（V3 阶段四 #324，任务书 §七.7）。

    「尽量窄 · 可以折叠 · 不让右栏抢占对话空间」——折起时只留一句
    **当前任务真正需要的信息**：状态 + 提问（截断）+ 进行到哪。
    其余三块（任务/引用/审查）答案都在主区的结果与折叠区里，需要时再展开。
    """
    tag, q, line = _panel_state()
    q_short = q if len(q) <= 18 else q[:18] + "…"
    return (
        f'<div class="ahu-panel ahu-panel-compact">'
        f'<div class="ahu-panel-head"><span class="ahu-panel-ico">⚡</span>'
        f'任务{tag}</div>'
        f'<div class="ahu-panel-compact-q">{escape(q_short)}</div>'
        f'<div class="ahu-panel-compact-l">{escape(line)}</div>'
        f'</div>'
    )


def status_panel_html() -> str:
    """把右栏三块面板拼成 HTML（纯展示，数据全部来自真实状态）。

    ⚠️ 面板①的状态取自 :func:`_panel_state`（与折叠态**同一判据**）；
    面板②③直接读当前记录。两处都用 ``_panel_latest()``，不各取一份。
    """
    tag, row_q, row_line = _panel_state()
    rec = _panel_latest()
    state_tag = tag
    q_short = row_q if len(row_q) <= 30 else row_q[:30] + "…"
    panel1 = (
        f'<div class="ahu-panel">'
        f'<div class="ahu-panel-head"><span class="ahu-panel-ico">⚡</span>'
        f'任务状态{state_tag}</div>'
        f'<div class="ahu-panel-row"><span class="ahu-panel-k">当前</span>'
        f'<span class="ahu-panel-v">{escape(q_short)}</span></div>'
        f'<div class="ahu-panel-row"><span class="ahu-panel-k">进行</span>'
        f'<span class="ahu-panel-v">{escape(row_line)}</span></div>'
        f'</div>'
    )

    # ---------- ② 知识库引用（真实条数 + 真实文件名/页码）----------
    evi = (rec or {}).get("evidence") or []
    cites, cite_total = _hit_sources(evi, limit=4)
    if evi:
        body = "".join(
            f'<div class="ahu-panel-cite">{escape(c)}</div>' for c in cites
        )
        if cite_total > len(cites):
            body += (f'<div class="ahu-panel-empty">'
                     f'共 {cite_total} 处来源</div>')
        n = len(evi)
    else:
        body = ('<div class="ahu-panel-empty">本次未引用知识库，'
                '或问题无需资料依据。</div>')
        n = 0
    panel2 = (
        f'<div class="ahu-panel">'
        f'<div class="ahu-panel-head"><span class="ahu-panel-ico">📚</span>'
        f'知识库引用'
        f'<span class="ahu-panel-tag{" idle" if not n else ""}">'
        f'{n} 条依据</span></div>'
        f'{body}'
        f'</div>'
    )

    # ---------- ③ 审查状态（真实核查项 + 真实可信度等级）----------
    guard = (rec or {}).get("guard") or {}
    cred = (rec or {}).get("credibility") or {}
    checks = guard.get("checks") or []
    issues = guard.get("issues") or []
    if guard:
        passed = bool(guard.get("passed"))
        if passed:
            g_line = "通过 · 未发现问题"
        else:
            g_line = f"未通过 · {len(issues)} 项待复核"
        meta = f"{len(checks)} 维核查" if checks else "已核查"
    else:
        g_line = "尚未核查"
        meta = "—"
    level = cred.get("level")
    level_label = cred.get("label") or ""
    # 无可信度时不要拼出"— 级"这种半截话；无核查时不显示可信度行。
    if level:
        cred_text = f"{escape(str(level))} 级" + (f" · {escape(level_label)}" if level_label else "")
    else:
        cred_text = "暂无（完成一次任务后生成）"
    panel3 = (
        f'<div class="ahu-panel">'
        f'<div class="ahu-panel-head"><span class="ahu-panel-ico">🛡️</span>'
        f'审查状态'
        f'<span class="ahu-panel-tag{" idle" if not guard else ""}">'
        f'{escape(meta)}</span></div>'
        f'<div class="ahu-panel-row"><span class="ahu-panel-k">ResearchGuard</span>'
        f'<span class="ahu-panel-v"><b>{escape(g_line)}</b></span></div>'
        f'<div class="ahu-panel-row"><span class="ahu-panel-k">可信度</span>'
        f'<span class="ahu-panel-v">{cred_text}</span></div>'
        f'</div>'
    )
    return panel1 + panel2 + panel3


# ===========================================================================
# 统一对话滚动行为（2026-12-01 第 68 轮 · 需求见桌面 ``scroll-behavior-prompt.md``）
# ---------------------------------------------------------------------------
# 需求沿革（**每一次都是用户实测反馈**，后一次不是回归，别按"改回去"处理）：
#   · 第 63 轮（任务书 §问题一）：回答生成完后画面停在页面**最底部**
#     （「重新生成」「复制」那一屏）⇒ 收尾后反向定位一次。
#   · 第 67 轮：「希望定格在回复内容首行」⇒ 定位目标由**末行**改为**首行**。
#   · 第 68 轮（本轮）：**定位时机整体前移到"提问提交"**，并统一四条：
#       ① 提问后把**这一问**对齐到视口顶部（此后不再动它）；
#       ② 流式期间**不跟随**（画面停住，始终看得见回答的起始部分）；
#       ③ 回答结束、下方折叠面板渲染/展开**都不得再动人**；
#       ④ 强制定位**每回合最多一次**；用户一旦自己滚动 ⇒ 本回合彻底放手。
#     ⇒ **第 67 轮那条"收尾后定格首行"的定位时机被取代**：收尾路径不再写任何
#        滚动，"回答起始位置可见"改由 ① 的定位 + ② 的不跟随共同保证。
#        这是**需求变更**（不是修 bug），``tests/app_test.py`` 的对应守卫
#        已按新契约改写（逐条对照见该文件的滚动守卫段注释）。
#
# 归因（第 63 轮先查清才动手，本轮沿用该结论）
# ------------------------------------------------
#   · 生成期间的贴底是 Streamlit **原生**行为 ``stAppScrollToBottomContainer``：
#     内容还在长、且当前**贴底**时，框架自己持续贴底 —— 不是本项目手写 JS 造成。
#   · ⇒ 要让"流式期间不跟随"真的成立，就不能让页面停在**贴底**位置：
#     末尾留 :data:`BOTTOM_SPACER_VH` 的占位空白，定位后离底远大于原生贴底的
#     触发区间 ⇒ 框架不再贴。⚠️ 没有这块空白时，提问那一刻"下方内容不足一屏"，
#     浏览器会把定位夹到最底 ⇒ 页面正好落在贴底位置，框架必然继续跟随。
#
# 技术路径（与 ``render_copy_bar`` 同一套**已验证**做法）
# ------------------------------------------------------
#   ``st.html(..., unsafe_allow_javascript=True)``（Streamlit 1.67 原生）：
#   **不是 iframe**，与页面同源，可直接访问宿主 ``document``（探针已验）。
#   ``components.html`` 是 iframe、跨文档受同源限制，不选。
#   ⚠️ 找锚点必须**逐个探测 top / parent / self 三个文档**：第 67 轮用的
#      ``window.parent.document`` 在 Streamlit Cloud 上可能指到**外层包装页**
#      （同源、能访问，但里面没有我们的锚点）⇒ 脚本会静默什么都不做。
#
# 四条纪律（第 68 轮定，取代第 63/67 轮的"三条纪律"）
# ------------------------------------------------
#   ① **每回合只定位一次**：由 ``views/assistant.py`` 的会话态标记驱动，用完即清；
#      脚本自身按"回合键"**幂等**（同一键被重复执行也不再写第二笔）。
#   ② **不是"贴底才接管"**：提问是用户主动发起的动作 ⇒ **必须**把这一问带到
#      视口顶部。⚠️ 旧纪律①是"距底 > 160px 就不接管"，那会让"用户上滚读历史后
#      再提问"完全不定位，与本轮需求直接冲突，故废弃。
#      ⚠️ 第 67 轮试过"刷新路径也定位"并已**撤回**，本轮依旧：刷新 / 切历史
#      **不定位**（那条路径上框架自己会把页面放到最新消息处）。
#   ③ **用户接管即彻底放手**：``wheel`` / ``touchstart`` / ``touchmove`` /
#      ``pointerdown`` / 方向键、PageUp、PageDown、Home、End、空格 ⇒ 置
#      ``tookOver`` 并**取消尚未完成的轮询**，本回合内不再写任何滚动。
#   ④ **只对齐顶边、不做平滑动画**（不用 ``behavior:"smooth"``）⇒ 无二次跳动。
# ===========================================================================

#: 提问**锚点的 DOM id 前缀**（= 第 68 轮的**定位目标**）。带上轮次键 ⇒
#: 每一轮提问各有一个，长历史下也不会串到别的问题上。
TURN_QUESTION_ID = "ahu-turn-q"

#: 回答**正文起始锚点**的 DOM id 前缀。带上记录 key ⇒ **每条**回答各有一个。
#: ⚠️ 第 68 轮起它**不再是滚动目标**（定位改由提问锚点承担），保留它是为了
#: 给"回答正文从哪里开始"留一个稳定标记：探针要拿它量"第一行是否可见"。
ANSWER_HEAD_ID = "ahu-answer-head"

#: 对齐后容器顶边与锚点之间保留的呼吸位（px）。
#: ⚠️ 太小会贴死（问题像被裁在边框上），太大则等于没对齐到顶部。
_TURN_MARGIN_PX = 12

#: 对话末尾**占位空白**的高度（视口高度百分比）。
#: ⭐ 它是"流式期间不跟随"的实现基础：定位后页面离底 ≥ 该值 ⇒ 不再落进
#: Streamlit 原生贴底（``stAppScrollToBottomContainer``）的触发区间。
#:
#: ⚠️ 为什么是 **100** 而不是需求草稿里的 60–80（真机实测结论，别改小）：
#:    提问那一刻正文还是空的，"提问下方还有多高"由这块空白**独自**决定。
#:    要让锚点能停在视口顶边 12px，必须满足 ``空白 + 正文 ≥ 一屏``；取 70 时
#:    ``0.7 屏 + 空正文 < 一屏`` ⇒ ``scrollTop`` 被**夹到最底**（想往下滚却没内容）
#:    ⇒ 定位后这一问仍停在视口下方 ~549px，且页面正好贴底 ⇒ 框架继续贴底跟随。
#:    取 100 时：贴底位置本身就把锚点顶到视口上沿以里 ⇒ 定位是**向上**滚一小段，
#:    不触发夹取；定位后离底 ≈ 一屏 ⇒ 远离贴底区间 ⇒ 流式期间纹丝不动。
BOTTOM_SPACER_VH = 100

#: 锚点轮询节奏与总时长（ms）：锚点有可能在脚本执行时还没渲染出来。
_POLL_MS = 50
_POLL_DEADLINE_MS = 2000

#: "安静窗口"（ms）：滚动停了、内容也稳了这么久，才允许动手对齐。
#: ⚠️ 数值是照框架那套状态机定的（见 ``_TURN_SCROLL_JS`` ⑤ 的数字）：
#:    它的滚动处理器有 **100ms 节流**，17ms 定时器在 **34ms** 后会把"该贴底"
#:    重新打开。取 ≥120 才能保证"我们那次滚动一定在它一次干净的处理里被认下"；
#:    取 140 再留 40ms 余量（真机实测 120 偶发踩线，140 稳定）。
_QUIET_MS = 140

_TURN_SCROLL_JS = """
<script>
/* 第 68 轮：提问后**一次性**把这一问对齐到视口顶部；用户接管即彻底放手。
   ⚠️ 与生产前端逻辑零耦合：找不到锚点 / 滚动容器就什么都不做，页面不留副作用。
   ⚠️ 会被 Streamlit 的重渲染**重复执行**（第 67 轮实测同一份脚本执行了 3 次）
      ⇒ 状态全挂在 window.__ahuScroll 上，按"回合键"幂等。 */
(function () {
  var KEY = "%(key)s";
  var QID = "%(qid)s";
  var MARGIN = %(margin)s;

  /* ① 找**真正包含锚点**的那个文档：top / parent / self 逐个探测。
     为什么不能直接用 window.parent.document：Streamlit Cloud 上它可能指到
     外层包装页（同源、可访问，但里面没有我们的锚点）⇒ 会静默什么都不做。 */
  function docWith(id) {
    var cands = [];
    try { if (window.top && window.top !== window) { cands.push(window.top.document); } } catch (e) {}
    try { if (window.parent && window.parent !== window) { cands.push(window.parent.document); } } catch (e) {}
    cands.push(document);
    for (var i = 0; i < cands.length; i++) {
      try { if (cands[i] && cands[i].getElementById(id)) { return cands[i]; } } catch (e) {}
    }
    return document;
  }
  var doc = docWith(QID);
  var view = doc.defaultView || window;

  /* ② 回合级状态（幂等）：换了回合键就重置；本回合已定位 / 已放手就直接退出。 */
  var st = window.__ahuScroll || (window.__ahuScroll = {key: null, done: false,
                                                      tookOver: false, kick: false,
                                                      writes: [], polls: 0});
  if (st.key !== KEY) {
    st.key = KEY; st.done = false; st.tookOver = false; st.kick = false;
    st.writes = []; st.polls = 0;
  }
  if (st.done || st.tookOver) { return; }

  /* ③ 滚动容器：先试框架自己的贴底容器与主区，再退回文档滚动元素。 */
  function scroller() {
    var cands = ['[data-testid="stAppScrollToBottomContainer"]',
                 '[data-testid="stMain"]', 'section.main',
                 '[data-testid="stAppViewContainer"]'];
    for (var i = 0; i < cands.length; i++) {
      var el = doc.querySelector(cands[i]);
      if (el && (el.scrollHeight - el.clientHeight) > 4) { return el; }
    }
    return doc.scrollingElement || doc.documentElement;
  }

  /* ④ 用户接管监听：**只装一次**，被动监听，不干扰页面自身滚动。
     命中任意一条 ⇒ 本回合彻底放手，并取消还没跑完的轮询。 */
  if (!st.guardInstalled) {
    st.guardInstalled = true;
    st.onUser = function (ev) {
      /* ⚠️ 我们自己派发的"踢框架"事件要跳过：它是同一次调用里同步发出的，
         标记窗口极短（同步 dispatch 期间），不会误吞真实用户事件
         （真实事件是队列里的，一定在这段同步代码之外才被处理）。 */
      if (st.kick) { return; }
      if (ev && ev.type === 'keydown') {
        var k = ev.key || '';
        if (!/^(PageUp|PageDown|Home|End|ArrowUp|ArrowDown|ArrowLeft|ArrowRight| )$/.test(k)) { return; }
      }
      st.tookOver = true;
      if (st.timer) { view.clearTimeout(st.timer); st.timer = 0; }
    };
    var evs = ['wheel', 'touchstart', 'touchmove', 'pointerdown', 'keydown'];
    for (var j = 0; j < evs.length; j++) {
      view.addEventListener(evs[j], st.onUser, {passive: true, capture: true});
    }
  }

  /* ⑤ 让框架**放手**（第 68 轮第三轮真机实测逼出来的，改前务必先读这段）。
     ⚠️ Streamlit 的"贴底"不是跳一次，而是一套**常驻状态机 + 动画循环**
        （前端 ``index.*.js``：``Vp`` 管状态、``Mp`` 管每帧把 scrollTop 拉向
        ``scrollHeight - offsetHeight``）。逐条抄下它的判据，我们的时序就是
        按这些数字定的：
          · ``Bp(node)``：贴底判定 = ``scrollHeight - scrollTop - offsetHeight < 1``。
          · ``Vp`` 维护两个状态：``sticky``（"该贴底"）与 ``atBottom``；
            **只有**滚动容器上收到 ``pointerdown`` / ``wheel`` 才把 ``sticky``
            关掉 —— 程序化写 ``scrollTop`` 不算。
          · 17ms 定时器：只要 ``atBottom`` 还是 true 而页面已不贴底，
            **连续 34ms** 就重新把 ``sticky`` 打开 ⇒ ``Mp`` 立刻把我们顶回底部。
          · 滚动事件被 **100ms 节流**后才交给它的处理器；节流里的
            ``timeStampLow <= 用户交互时间`` 那一支会把"和交互同毫秒的滚动"
            判成自己人而跳过。
          · 它的处理器里 "尺寸变了 && atBottom" 这一支还会顺手把 ``sticky``
            重置为 true ⇒ **内容正在长的时候去写，必被它重新贴底**。
        真机实测（去掉这一步时）：一次提问之间框架自己写了 152 次 scrollTop、
        锚点位移被从 -429 顶到 -1233，页面死死贴底 —— 需求 §二 全废。
     故对齐必须两步：先 ``kick``（派发 wheel 让 sticky 关掉），**隔一帧**再写
     （隔帧是为了让那次滚动的时间戳严格晚于交互时间，否则被它当自己人跳过）；
     且这两步都要落在**安静窗口**里（见 ⑦），否则上面第三条会把我们顶回去。
     ⚠️ 自己派发的事件要打 ``st.kick`` 标记跳过，否则会被自己的"用户接管"刹车
        挡下（且探针会误判成用户接管）；⚠️ 也不能用 ``isTrusted`` 过滤 ——
        浏览器对脚本派发一律给 false，过滤掉就永远踢不动框架。 */
  function kick(box) {
    try {
      st.kick = true;
      box.dispatchEvent(new WheelEvent('wheel', {bubbles: true, cancelable: true,
                                                 deltaY: 0, deltaMode: 0}));
    } catch (e) {
      /* 老浏览器没有 WheelEvent 构造函数：退化成 Event，框架只认事件类型。 */
      try {
        var ev = doc.createEvent('Event');
        ev.initEvent('wheel', true, true);
        box.dispatchEvent(ev);
      } catch (e2) {}
    }
    st.kick = false;
  }

  /* ⑥ 安静窗口探针：记"最后一次滚动"与"最后一次内容变高"。
     ⚠️ 为什么必须等：框架的滚动处理器（100ms 节流）里，
        "尺寸变了 && atBottom" 这一支会把 ``sticky`` 重置为 true。只要我们在
        "它还在动"或"内容刚变高"的时候去写，它下一次处理就重新贴底，
        白写。等到"滚动停了 ≥QUIET 且高度也稳了 ≥QUIET"再动手，
        它那一刻的处理器必然走"尺寸没变"分支 ⇒ 才会认下我们这次滚动。 */
  var QUIET = %(quiet)s;
  var lastScroll = 0, lastH = -1, lastSize = 0, watchBox = null;

  function watch() {
    var box = scroller();
    if (watchBox !== box) {
      watchBox = box;
      try {
        box.addEventListener('scroll', function () { lastScroll = Date.now(); },
                             {passive: true});
      } catch (e) {}
      lastH = box.scrollHeight; lastSize = Date.now();
    }
    if (box.scrollHeight !== lastH) { lastH = box.scrollHeight; lastSize = Date.now(); }
    return box;
  }

  /* ⑦ 真正的对齐：**只写一次**（不做重对齐循环：那正是"反复触发"）。 */
  var t0 = Date.now();
  function align() {
    if (st.tookOver || st.done) { return; }
    var a = doc.getElementById(QID);
    if (!a) { return; }
    var box = scroller();
    var ar = a.getBoundingClientRect();
    var br = box.getBoundingClientRect();
    /* 方向就是需求本身：锚点在**视口顶边**下方 MARGIN 处。
       内容不够高时浏览器自己夹到 scrollTop 边界，不会滚出空白。 */
    var delta = (ar.top - MARGIN) - br.top;
    var from = box.scrollTop;
    if (Math.abs(delta) > 1) { box.scrollTop = from + delta; }
    st.writes.push({key: KEY, delta: Math.round(delta), from: Math.round(from),
                    to: Math.round(box.scrollTop), t: Date.now()});
    st.done = true;
  }

  function step() {
    if (st.tookOver || st.done) { return; }
    var a = doc.getElementById(QID);
    if (!a) {
      st.polls += 1;
      if (Date.now() - t0 < %(deadline)s) { st.timer = view.setTimeout(step, %(poll)s); }
      return;
    }
    var box = watch();
    var now = Date.now();
    var quiet = (now - lastScroll >= QUIET) && (now - lastSize >= QUIET);
    st.quiet = quiet;                       /* 探针可观测：有没有等到安静窗口 */
    if (!quiet && now - t0 < %(deadline)s) {
      st.polls += 1;
      st.timer = view.setTimeout(step, %(poll)s);
      return;
    }
    /* ⚠️ 顺序不可颠倒：先踢、**下一帧**再写（原因见 ⑤ 末两条）。 */
    kick(box);
    if (view.requestAnimationFrame) {
      view.requestAnimationFrame(function () { align(); });
    } else {
      align();
    }
  }
  if (view.requestAnimationFrame) { view.requestAnimationFrame(step); } else { step(); }
})();
</script>
"""


def turn_question_anchor(key: object) -> None:
    """在每一轮**提问气泡之前**埋一个不可见锚点（第 68 轮的**定位目标**）。

    ⚠️ 调用点必须在提问气泡**之前**（``views/assistant.py`` 里
    ``st.chat_message("user")`` 之前）：需求是"把**新提出的问题**对齐到可视区
    顶部"，锚点必须在问题上方；埋在问题之后就变成"把问题顶出视口"。
    ⚠️ 零高度、零外边距、``aria-hidden``：不占位、不留空白、不干扰读屏。
    ⚠️ 与 :func:`scroll_to_turn_question` **同一个 key** 才配得上；
       key 每轮不同 ⇒ 长历史下不会串到别的问题上。
    """
    st.markdown(
        f'<div id="{TURN_QUESTION_ID}-{key}" class="ahu-turn-q" '
        f'style="height:0;margin:0;padding:0;overflow:hidden" '
        f'aria-hidden="true"></div>',
        unsafe_allow_html=True,
    )


def answer_head_anchor(key: object) -> None:
    """在**正文最前面**（AI 气泡内容的第一行）埋一个不可见锚点。

    ⚠️ 调用点必须在**正文渲染之前**（``_render_task_result`` 里
    ``render_answer(...)`` 之前）—— 它是
    "回答正文从哪里开始"的**稳定标记**，探针靠它量"第一行是否可见"。
    ⚠️ **第 68 轮起它不再是滚动目标**（定位改由 :func:`turn_question_anchor`
    承担，见 ``_TURN_SCROLL_JS`` 的头部说明）：保留它只是为了给探针一个可测点，
    真正的滚动基准是那一轮的提问锚点。
    ⚠️ 零高度、零外边距、``aria-hidden``：不占位、不留空白、不干扰读屏。
    """
    st.markdown(
        f'<div id="{ANSWER_HEAD_ID}-{key}" class="ahu-answer-head" '
        f'style="height:0;margin:0;padding:0;overflow:hidden" '
        f'aria-hidden="true"></div>',
        unsafe_allow_html=True,
    )


def bottom_spacer() -> None:
    """在对话流**末尾**渲染 :data:`BOTTOM_SPACER_VH` 高的占位空白。

    ⭐ 它不是装饰，是"流式期间不跟随"的**实现前提**（第 68 轮归因）：
    Streamlit 原生 ``stAppScrollToBottomContainer`` 只在页面**贴底**时持续贴底。
    没有这块空白，提问那一刻"下方内容不足一屏" ⇒ 浏览器把定位夹到最底 ⇒
    页面正好落在贴底位置 ⇒ 框架必然继续跟随，② 就绝不成立。
    ⚠️ 只在**对话态**渲染（欢迎态没有定位，加了只是白留一屏空白）。
    """
    st.markdown(
        f'<div class="ahu-bottom-spacer" aria-hidden="true" '
        f'style="height:{BOTTOM_SPACER_VH}vh"></div>',
        unsafe_allow_html=True,
    )


def scroll_to_turn_question(key: object) -> None:
    """把 :func:`turn_question_anchor` 埋的锚点**一次性**对齐到容器顶边。

    ⚠️ **调用点必须是整页渲染的最后一步**（``views/assistant.py::render`` 末尾）：
    脚本一进 DOM 就执行，此时锚点与下方所有块（含折叠面板、底部占位空白）都已
    渲染完，对齐才有正确的高度基准。
    ⚠️ 只在**真的一次性需求**时调用（且只有"用户提交了新提问"这一条路径）。
       每次重跑都调 = 变成"永远往回拽"的强制滚动，那正是要避免的。
    ⚠️ **"刷新 / 切会话"不走这里**（第 67 轮试过后撤回、第 68 轮沿用）：框架自己
       会把页面跳到"最新一条消息"，且内容一变就再跳；一次性对齐约 7s 后必被顶掉，
       要保住只能连续多秒反复抢滚动条 —— 与"绝不做强制滚动"的总纪律冲突。
    """
    st.html(
        _TURN_SCROLL_JS % {"key": key,
                           "qid": f"{TURN_QUESTION_ID}-{key}",
                           "margin": _TURN_MARGIN_PX,
                           "poll": _POLL_MS,
                           "quiet": _QUIET_MS,
                           "deadline": _POLL_DEADLINE_MS},
        unsafe_allow_javascript=True,
    )
