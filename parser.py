"""把模型输出按【】标记切分为结构化段落。

设计要点（2026-11-19 修正）
==========================

模型有时会在**正文里引用段落名**，而不是新增段落，例如：

    请回复第【需要的信息】中 1、2、3、6 四项
    | P0 | 补齐【需要的信息】中的输入 | 你提供 | 无 |
    **提供指标体系清单**（见【任务拆解】），你可先勾选

早期实现把所有 `【…】` 一律当作段落边界，会同时造成三种损坏：

1. **截断**：被引用的标记成为边界，前一段内容被拦腰切断；
   实测【执行计划】只剩 `| P0 | 补齐`，整张计划表丢失。
2. **残片外溢**：切断处剩下的半句话（如「请回复第」）落到上一段末尾，
   界面上凭空多出四个字。
3. **内容污染**：同名段落被二次拼接，两处正文混在一起。

修正判据
--------
**只有位于行首的标记才是段落标题。**

具体说：标记左侧、同一行之内，除空白与 Markdown 的行首符号
（`-` `*` `+` 列表符号、`#` 标题符号、`>` 引用符号）之外没有其他正文字符。
正文引用（`请回复第【需要的信息】`）左侧必有文字，据此可靠排除；
而书写规范的标题（`【任务理解】`、`- 【任务理解】`、`  【任务理解】：`）
左侧为空，正常识别。

标题**右侧**不做限制：`【需要的信息】（缺一项都会…）` 这类带括注的写法
仍视为合法标题，同一行接正文也照常识别。
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass

import config
from prompts import SECTIONS

_TAG_RE = re.compile(r"【([^】]+)】")
# 行首允许出现的内容：空白 / 列表符号 / 标题符号 / 引用符号
_LINE_HEAD_RE = re.compile(r"^[ \t]*(?:[-*+>]\s*|#{1,6}\s*)*$")


def _is_line_head(text: str, match: re.Match) -> bool:
    """标记是否位于行首（左侧同一行内没有正文字符）。"""
    line_start = text.rfind("\n", 0, match.start()) + 1
    return _LINE_HEAD_RE.match(text[line_start:match.start()]) is not None


def iter_headings(text: str) -> list[re.Match]:
    """返回所有「位于行首」的【标记】匹配对象，按出现顺序。

    这是段落切分与完整性判定的**唯一**入口，避免正文引用被误判。
    """
    src = text or ""
    return [m for m in _TAG_RE.finditer(src) if _is_line_head(src, m)]


def iter_section_headings(text: str) -> list[re.Match]:
    """返回行首标记中**属于六段**的那些，作为真正的段落边界。

    非六段的标记（如观察文本里的【知识库检索失败】、模型自写的【注意】）
    不参与切分：它们本身不是段落，其内容归属于所在段落，
    若拿来当边界会把这些文字整段丢掉。
    """
    return [m for m in iter_headings(text) if m.group(1).strip() in SECTIONS]


def parse_sections(text: str) -> dict[str, str]:
    """返回 {段落名: 内容}。只保留 SECTIONS 中定义的六段。

    段落边界只认「行首 + 六段名」；正文里引用的段落名会原样留在前一段
    内容中，不再造成截断或残片。
    """
    matches = iter_section_headings(text)
    if not matches:
        return {}

    src = text or ""
    result: dict[str, str] = {}
    for i, m in enumerate(matches):
        name = m.group(1).strip()
        start = m.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(src)
        content = src[start:end].strip()
        # 同一段若重复出现，拼接而非覆盖
        result[name] = (result[name] + "\n" + content).strip() if name in result else content
    return result


def is_complete(text: str) -> bool:
    """六段标记是否齐全（同样只认行首 + 六段名）。

    若模型只在正文里提到段落名、而没真正写出该段，这里会判为不完整，
    从而触发上层的加大预算重试。
    """
    found = set(m.group(1).strip() for m in iter_section_headings(text))
    return set(SECTIONS).issubset(found)


def has_partial_sections(text: str) -> bool:
    """是否**写了六段标记但没写全**（半成品六段 = 唯一值得重试的格式类情形）。

    为什么要把它从 :func:`is_complete` 里单独拆出来（第 60 轮）：首轮请求的重试
    判据原先写成"单步可解析 **或** 六段齐全"，于是**一段普通的直接回答**
    （既没有 ``【下一步】``、也没有六段标记 —— 简单问答的标准形态）会被判成
    "格式不合"，白花一次加大预算的重试（实测：每个简单问答多 1 个请求、
    多等 20–40 秒，且重试回来的仍然是没有六段的直接回答）。

    这与本项目已有的两处结论完全同源（见 ``_loop_system_call`` 与综合阶段的
    注释）：**格式不合不该重试**（加大 token 不会让模型改用另一种格式），
    **截断才该重试**（那条由 ``finish_reason`` 独立判定，不走本函数）。

    而"六段写一半"是例外：它既不是"另一种格式"，也不是完整答复，
    大概率就是被截断/写漏了，重试确有意义 —— 故保留。
    """
    found = set(m.group(1).strip() for m in iter_section_headings(text))
    return bool(found) and not set(SECTIONS).issubset(found)


def count_headings(text: str, name: str) -> int:
    """统计某段落名以「行首标题」形式出现的次数（供测试与诊断使用）。"""
    return sum(1 for m in iter_headings(text) if m.group(1).strip() == name)


# ---- 工具计划（Agent 自主调度）----
TOOL_PLAN_TAG = "工具计划"
KNOWN_TOOLS = ("kb", "pdf", "excel", "protocol", "img", "chart", "save_report", "none")
# 匹配 "1. 描述 → kb" / "2、描述 -> pdf"，兼容中文标点与箭头
# 工具名允许 ASCII 标识符（protocol）或纯中文别名（方案预审），
# 其余写法一律归为 none —— 宁可退化为"无需工具"，也不猜测模型意图。
_PLAN_LINE_RE = re.compile(
    r"^\s*\d+\s*[.、)）]\s*(.+?)\s*(?:→|->|=>|：|:)\s*([A-Za-z][A-Za-z0-9_\-]*|[\u4e00-\u9fff]+)\s*$",
    re.MULTILINE,
)
# 工具名别名 → 规范名。仅在模型未按提示词书写规范工具名时兜底，
# 表内每一项都是明确无歧义的对应关系；表外一律判为 none。
TOOL_ALIASES = {
    "kb": "kb", "knowledge": "kb", "knowledge_base": "kb",
    "知识库": "kb", "检索": "kb", "查资料": "kb",
    "pdf": "pdf", "文档解析": "pdf",
    "excel": "excel", "csv": "excel", "数据表": "excel", "表格": "excel",
    "protocol": "protocol", "protocol_review": "protocol",
    "方案预审": "protocol", "方案审查": "protocol", "预审": "protocol", "审查": "protocol",
    # 图片工具：模型常写成 image / vision / 图片 / 图像，一律归一到 img。
    # **不猜**：只收明确指向"看图"的写法（"截图"也常被用来指代图片附件）。
    "img": "img", "image": "img", "images": "img", "vision": "img",
    "图片": "img", "图像": "img", "看图": "img", "截图": "img",
    # 图表工具：只收明确指向"画统计图"的写法。
    # ⚠️ **刻意不收 "图" / "图表" 之外的模糊词**（如"可视化"过于宽泛，
    # 可能指"用文字说明清楚"）—— 与表内"不猜"原则一致。
    "chart": "chart", "plot": "chart", "figure": "chart",
    "画图": "chart", "出图": "chart", "作图": "chart", "统计图": "chart",
    "柱状图": "chart", "箱线图": "chart", "图表": "chart",
    # 报告导出工具：只收明确指向"把结论导出成文件"的写法。
    # ⚠️ **刻意不收裸 "报告" / "文件"**——它们在正文里太常见（"这份报告说明…"），
    # 收进来会把普通叙述误判成工具意图，与表内"不猜"原则相悖。
    "save_report": "save_report", "export_report": "save_report",
    "report": "save_report", "export": "save_report",
    "导出报告": "save_report", "保存报告": "save_report",
    "生成报告": "save_report", "导出文件": "save_report",
    "报告文件": "save_report", "下载报告": "save_report",
    "none": "none", "无": "none", "无需": "none",
}


def parse_tool_plan(text: str) -> list[tuple[str, str]]:
    """从【工具计划】段落解析出 [(子任务描述, 工具名), ...]。

    同样只认行首的【工具计划】，避免正文引用造成边界误判。
    工具名经别名归一到 KNOWN_TOOLS；无法识别的工具名记为 none（不猜测）。
    无该段落时返回空列表。
    """
    matches = iter_headings(text)
    block = ""
    src = text or ""
    for i, m in enumerate(matches):
        if m.group(1).strip() == TOOL_PLAN_TAG:
            start = m.end()
            end = matches[i + 1].start() if i + 1 < len(matches) else len(src)
            block = src[start:end]
            break
    if not block:
        return []

    plan: list[tuple[str, str]] = []
    for desc, raw_tool in _PLAN_LINE_RE.findall(block):
        token = raw_tool.strip().lower()
        tool = TOOL_ALIASES.get(token, "none")
        desc = desc.strip(" *-—")
        if desc:
            plan.append((desc, tool))
    return plan


# ---- B 块：有界 ReAct 循环的"单步协议" ----
#
# 与【工具计划】的区别：
#   · 【工具计划】是**一次性的意图清单**（"我打算用这几个工具"），模型写完后
#     控制流就完全归代码 —— 那是改造前的形态，判据 J1 不成立；
#   · 【下一步】是**每一轮的单动作**（"我现在做这一件事"），写完→执行→把结果
#     回喂→模型再写下一个【下一步】。控制权在模型手里，直到它自己写 finish。
#
# 行动词表刻意与 `KNOWN_TOOLS` 同源（kb/pdf/excel/protocol/img/none），另加两个
# **循环专有动作**，它们不是工具、不该进 `KNOWN_TOOLS`（那会让工具白名单被污染）：
#   · ``ask``    —— 关键输入缺失，**先向用户追问**而不是乱试工具。这正是评测
#                   D01（"帮我分析一下这个实验到底出了什么问题"，没给实验、没给
#                   数据）应有的行为：现状把 4 个工具全调了。
#   · ``finish`` —— 模型自己判定"已可作答"，循环正常出口。
LOOP_TAG = "下一步"
LOOP_ACTIONS = KNOWN_TOOLS + ("ask", "finish")

#: 匹配单步块里的三行。**逐行宽松匹配**（不要求固定顺序、允许中英冒号、
#: 允许 `**加粗**` 包裹），因为实测模型常自行"美化"格式 —— 格式稍变就整轮
#: 失败会让循环非常脆。行首锚点 `^\s*` 保证不会误吃正文里的同名词。
_LOOP_THOUGHT_RE = re.compile(
    r"^\s*(?:\*\*)?(?:思考|Thought)(?:\*\*)?\s*[：:]\s*(.*)$",
    re.MULTILINE | re.IGNORECASE)
_LOOP_ACTION_RE = re.compile(
    r"^\s*(?:\*\*)?(?:行动|Action)(?:\*\*)?\s*[：:]\s*(.*)$",
    re.MULTILINE | re.IGNORECASE)
_LOOP_INPUT_RE = re.compile(
    r"^\s*(?:\*\*)?(?:输入|行动输入|Action\s*Input|参数)(?:\*\*)?\s*[：:]\s*(.*)$",
    re.MULTILINE | re.IGNORECASE)


def parse_loop_step(text: str) -> dict | None:
    """从模型回复里解析**一个**循环单步；解析不出返回 ``None``。

    返回 ``{"thought": str, "action": str, "action_input": str, "raw": str}``：

    · ``action`` 已经过别名归一（见 `TOOL_ALIASES`），落不进表的一律归 ``none``
      —— **宁可退化为"由模型直接完成"，也不猜测它的意图**（与 `parse_tool_plan`
      同一原则）；
    · ``finish`` / ``ask`` 是循环专有动作，**不参与**工具别名归一（它们是控制
      信号，不是工具）。

    为什么返回 ``None`` 而不是"猜一个动作"：调用方需要区分
    「模型明确说了 finish」与「模型根本没按格式输出」——后者的正确处置是
    **回退到固定三段式**（`:data:`:`AGENT_LOOP_FALLBACK`），而不是替它瞎猜。
    """
    src = text or ""
    block = ""
    matches = iter_headings(src)
    for i, m in enumerate(matches):
        if m.group(1).strip() == LOOP_TAG:
            start = m.end()
            end = matches[i + 1].start() if i + 1 < len(matches) else len(src)
            block = src[start:end]
            break
    # 兼容"整段就是一个单步"（模型没写【下一步】标题，直接写三行）——
    # 只在**能同时认出行动行**时才认，否则会把正文误当单步。
    if not block:
        if _LOOP_ACTION_RE.search(src):
            block = src
        else:
            return None

    m_action = _LOOP_ACTION_RE.search(block)
    if not m_action:
        return None
    raw_action = m_action.group(1).strip().strip("*`。. ")
    token = raw_action.lower()
    if token in ("finish", "结束", "完成", "可以回答", "作答"):
        action = "finish"
    elif token in ("ask", "追问", "提问", "询问", "澄清"):
        action = "ask"
    else:
        action = TOOL_ALIASES.get(token, "none")

    m_thought = _LOOP_THOUGHT_RE.search(block)
    m_input = _LOOP_INPUT_RE.search(block)
    # 行动输入：只取**该行**内容（不跨行），避免把后续整段正文并进来。
    action_input = (m_input.group(1).strip().strip("*`") if m_input else "")
    if action == "ask" and not action_input:
        # ask 必须有"问什么"，否则这个动作没意义 → 降级为 none（让它直接作答）
        action = "none"
    return {
        "thought": (m_thought.group(1).strip() if m_thought else ""),
        "action": action,
        "action_input": action_input,
        "raw": block.strip(),
    }


def looks_like_loop_protocol(text: str) -> bool:
    """这段文字**是否已经露出内部协议特征**（供流式闸门逐字判定）。

    与 :func:`parse_loop_step` 的分工：那个解析的是**完整**回复（行动行可能
    后面才到），而这里必须能对**任意前缀**回答"现在还能不能往界面上放" ——
    流式增量是逐帧到的，等解析成功再决定就已经把内部台词显示出去了。

    为什么"保守优先"是安全的：判 True 只意味着**本轮不再放行增量**，最终答案
    仍由收尾渲染（与今日行为一致）；判 False 而实际是协议，则会把
    ``思考：…/行动：kb`` 这类内部台词显示给用户 —— 那才是真正的坏结果。
    故这里的判据是 :func:`parse_loop_step` 的**超集**。

    触发特征（都只认行首，避免正文引用被误判）：
      · ``【下一步】`` / ``【工具计划】`` 标题；
      · ``思考：`` / ``行动：`` / ``输入：`` 三行中的任意一行。
    """
    src = text or ""
    if not src:
        return False
    for m in iter_headings(src):
        if m.group(1).strip() in (LOOP_TAG, TOOL_PLAN_TAG):
            return True
    return bool(_LOOP_THOUGHT_RE.search(src) or _LOOP_ACTION_RE.search(src)
                or _LOOP_INPUT_RE.search(src))


# ---- C 块：原生工具调用（Function Calling）----
#
# 与【下一步】文本协议的关系（**双模**，不是替换）：
#   · 文本协议（`parse_loop_step`）是**保底**：任何靠提示词驱动的通道都能用；
#   · 原生 FC 是**首选**：通道把工具选择变成结构化数据，省掉正则解析、
#     参数类型由通道保证、且模型"编造工具名"在结构上不可能（只能从 schema 选）。
#   两者用**同一份**动作词表与**同一份**描述文本（见下），因此不会口径漂移。
#
# ⚠️ 本项目反复踩过"两处各写一份清单 → 漂移"的坑（`ARCHITECTURE.md` L42/L43），
# 故此处严格**单一来源**：
#   · 可调用工具名 = `KNOWN_TOOLS` **减去 `none`**（`none` 是"不用工具"的语义，
#     不是可调用的东西 —— 把它做成 function 会让模型有机会"调用一个什么都不做的工具"）；
#   · 描述文本 = `TOOL_SPECS`，且 `agent_core` 的提示词与它同源（见 `TOOL_SPECS` 注释）。
#
#: `ask` 在原生 FC 下必须是一个**函数**，否则模型无法表达"我要追问"这个控制信号
#: （纯文本协议里它只是一个动作名）。`finish` **刻意不做成函数**：通道里"不调工具、
#: 直接给内容"本身就等价于结束，再多一个 `finish()` 函数只会诱导模型在没拿到依据时
#: 空转式地调它（那比三段式更差，见 `LOOP_PROMPT_APPENDIX` 的 ④）。
FC_ASK_NAME = "ask_user"

#: 工具/函数 **描述与参数** 的单一来源。
#: `agent_core.TOOL_PROMPT_APPENDIX` 与 `LOOP_PROMPT_APPENDIX` 的措辞与这里保持一致；
#: 数值/名称若有出入，**以本表为准**（它是机器可读的那一份）。
TOOL_SPECS: dict[str, dict] = {
    "kb": {
        "desc": "检索本地农业知识库，返回与查询最相关的段落。查资料、找依据时使用。",
        "params": {
            "query": {"type": "string", "desc": "检索查询串", "required": True},
        },
    },
    "pdf": {
        "desc": "解析用户已上传的 PDF 文件，返回正文与章节信息。",
        "params": {
            # 键名刻意用 page_range 而不是 pages：``pages`` 是**结果**里的键
            # （逐页对象数组），入参同名会让"我传的页码"与"返回的页正文"在
            # 阅读与调试时无法区分，注册守卫也会直接拒绝（入参键不得与结果键重名）。
            "page_range": {
                "type": "string",
                "desc": ("可选。只取指定页码范围，如 \"1-5,8\"；留空=全文。"
                         "整份结果超出单次返回上限时，用它分段重取"),
                "required": False,
            },
        },
    },
    "excel": {
        "desc": "解析用户已上传的 Excel / CSV 文件，返回表格内容与统计。",
        "params": {},
    },
    "protocol": {
        "desc": ("对用户上传的实验方案（PDF/DOCX/TXT/MD）做逐项缺项预审，"
                 "给出「缺少说明 / 建议补充 / 需要专业人员确认」三档结论。"
                 "只做确定性清单检查，不判断方案内容是否正确。"),
        "params": {},
    },
    "img": {
        "desc": ("查看用户已上传的图片（png/jpg/jpeg/webp）。图片像素会直接提供给模型，"
                 "用于看图回答。"),
        "params": {},
    },
    "chart": {
        "desc": ("把用户已上传的 Excel / CSV 数据画成**统计图**（分组均值柱状图 / "
                 "数值分布箱线图），直接以矢量图形式展示给用户。"
                 "当用户要求「画图 / 出图 / 可视化 / 做个图表」时使用；"
                 "统计量由代码真实计算，不由模型估算。"),
        "params": {},
    },
    "save_report": {
        "desc": ("把本次任务的**最终结论**导出成 Word 与 PDF 文件供用户下载。"
                 "**仅当用户明确要求「导出 / 生成报告文件 / 保存成 Word 或 PDF」时使用**。"
                 "由于结论要到任务最后才生成，调用它只是**登记导出意图**，"
                 "真正的导出由系统在任务收尾时用完整结论自动完成。"),
        "params": {},
    },
    FC_ASK_NAME: {
        "desc": ("关键输入缺失、无法开始时，向用户追问。**当用户要求分析某份文件或数据、"
                 "但手头并没有该文件或数据时，必须用它追问，不要逐个工具去试。**"),
        "params": {
            "question": {"type": "string", "desc": "要问用户的问题", "required": True},
        },
    },
}

# ---- 工具**结果**结构契约（与上面的入参 `params` 是两件事）----
#
# ⚠️ 为什么不复用 `TOOL_SPECS[tool]["params"]`：
#   `params` 描述的是**模型调用工具时的入参**（`kb` 只有 `query`、`ask_user` 只有
#   `question`）；而这里要校验的是**工具执行后返回的结果**（`kb` 回的是
#   `kind`/`mode`/`hits`，`pdf` 回的是 `page_count`/`pages`…）。两者字段**毫无交集**，
#   拿 `params` 当白名单会把每一个正常结果都判成"结构异常"。
#
# 依据来源（**不是凭想象列的**）：全部从真实消费方反查得出 ——
#   · `task_result.py`：`kind` / `hits` / `charts` / `review` / `requested`
#   · `ui_render.py`：`hits` / `review` / `charts`
#   · `agent_core.py`：`mode` / `success` / `images` / `failed` / `message`
#   · `app/services/pdf_service.py`：`page_count` / `text_char_count` / `pages` / `requires_ocr`
#   · `app/services/excel_service.py`：`row_count` / `column_count` / `preview`
#
# 判据只到"**结构**"这一层：必需键在不在、该是 list 的是不是 list。**不判内容好坏**
# （那是 Guard 的职责，任务书 §四 明确"语义判断归模型"）。
#
#: 每个工具的结果契约：``required`` = 必需键；``types`` = 键 → 期望类型。
#: 缺 ``required`` 键 → 结构异常（下游 `collect_evidence` 等会静默拿到空）；
#: 类型不符 → 结构异常（如 `hits` 是 str 时 `for item in tr.get("hits")` 会逐字符迭代）。
TOOL_RESULT_SPECS: dict[str, dict] = {
    "kb": {
        "required": ("kind",),
        "types": {"kind": str, "mode": str, "hits": list},
    },
    "protocol": {
        "required": (),
        "types": {"review": dict},
    },
    "chart": {
        "required": (),
        "types": {"charts": list},
    },
    "save_report": {
        "required": (),
        "types": {"requested": bool},
    },
    "img": {
        "required": (),
        "types": {"images": list, "failed": list},
    },
    "pdf": {
        "required": (),
        "types": {"page_count": int, "text_char_count": int, "pages": list},
    },
    "excel": {
        "required": (),
        "types": {"row_count": int, "column_count": int, "preview": list},
    },
}


def check_result_shape(tool: str, raw) -> tuple[bool, str]:
    """检查工具结果的结构，返回 ``(是否正常, 问题描述)``。

    **只做结构检查**，不判断内容对错：
      · 缺必需键 → 异常（下游会静默拿空，例如证据链会看不到任何 hits）；
      · 类型不符 → 异常（例如 ``hits`` 是字符串时，``for item in hits`` 会逐字符迭代，
        把每个汉字当成一条命中）；
      · ``None`` / 非 dict → 不算异常（很多分支本来就"无结果"，如未上传文件）。

    为什么返回问题描述而不是抛异常：**不丢结果**。调用方据此"如实降级"
    （标注结构异常、按可用字段继续），而不是让整次任务失败。
    """
    if raw is None or not isinstance(raw, dict):
        return True, ""
    spec = TOOL_RESULT_SPECS.get(tool)
    if not spec:
        return True, ""
    problems: list[str] = []
    for key in spec.get("required", ()):
        if key not in raw:
            problems.append(f"缺必需键 `{key}`")
    for key, want in (spec.get("types") or {}).items():
        if key in raw and not isinstance(raw[key], want):
            got = type(raw[key]).__name__
            problems.append(f"`{key}` 应为 {want.__name__}，实为 {got}")
    return (not problems), "；".join(problems)


# =====================================================================
# 阶段 2A′ · 工具结果体积判定（安全前置）
# =====================================================================
#
# 为什么必须与 :func:`check_result_shape` **分开**（而不是塞进它的函数体）：
#   · 结构异常是"结果可用但不完整"，处置是**如实标注 + 降级继续**；
#   · 体积超限是"结果不可用"，处置是**整份拒绝**（决策：不得静默截断后返回成功）。
# 两种处置的结果语义相反，塞进一个 `(ok, why)` 里会让调用方无法区分
# "结构可疑但能用" 与 "这份结果根本不能进上下文" —— 那正是要避免的含混。
# 故 `check_result_shape` 的签名、函数体、返回契约**一字不动**，
# 体积判定走下面这组独立函数，由调用方（`agent_core._exec_step`）按需组合。

#: 各工具结果的体积上限（字节，`json.dumps(ensure_ascii=False)` 的 UTF-8 长度）。
#:
#: 取值依据（按工具结果的**本质**分级，不是一刀切）：
#:   · ``kb``：命中数由 ``DEFAULT_TOP_K = 8``（``app/kb.py:63``）决定，
#:     每命中一段文本，正常结果实测量级在**十几 KB**，256 KB 已留 10 倍余量；
#:   · ``pdf``：唯一可能"合法地大"的工具（逐页文本），受解析页数上限约束，
#:     **2 MB ≈ 200 万字**，超出的文档本就不该整份塞进上下文；
#:   · ``excel``：返回的是 ``preview`` 抽样行，不是全表；
#:   · ``img``/``chart``/``protocol``：返回图像元信息 / 图规格 / 结构字典，
#:     契约本身不含长正文；
#:   · ``save_report``：只返回产物清单（文件名 + 字节数），64 KB 足够。
RESULT_SIZE_LIMITS: dict[str, int] = {
    "kb": 256 * 1024,
    "pdf": 2 * 1024 * 1024,
    "excel": 512 * 1024,
    "img": 256 * 1024,
    "chart": 256 * 1024,
    "protocol": 256 * 1024,
    "save_report": 64 * 1024,
}

#: 未登记工具（将来的 Skill / MCP 远端工具）的上限。
#:
#: **默认收紧**：外部来源的体量不可信，先按 512 KB 卡住；阶段 3 接 MCP 时
#: 逐 server 复核（远端工具可能有自己的体量特性）。
DEFAULT_RESULT_SIZE_LIMIT = 512 * 1024

#: 配置可覆盖的下界 / 上界。**上界是硬天花板，只能改代码、不能改配置** ——
#: 否则一条 ``RESULT_SIZE_LIMIT_KB=999999999`` 就把安全边界关掉了。
MIN_RESULT_SIZE_LIMIT = 4 * 1024
MAX_RESULT_SIZE_LIMIT = 8 * 1024 * 1024

#: 超限拒绝时写进结果对象的键（下划线前缀 = 元信息，不干扰既有字段读取）。
SIZE_REJECTED_KEY = "_size_rejected"

#: 各工具的**默认 token 预算**（估算值）。
#:
#: 为什么字节之外还要这一层：字节合格 **≠** 应该整份注入上下文。同样是 200 KB，
#: 中文正文与英文表格的 token 数差一倍以上；只看字节会把"没超限"读成"可以全塞"。
#: 口径：``pdf`` 给得宽（逐页正文本就是长文本），``save_report`` 只要清单。
RESULT_TOKEN_LIMITS: dict[str, int] = {
    "kb": 6_000,
    # ⚠️ 2026-11-29 重校（原值 60_000）：pdf 预算必须能让**真实论文**整份通过闸门，
    # 否则 `_exec_step` 会把它整份拒绝，`app.literature` 的章节选块与七维审查骨架
    # 就永远拿不到原文（`tests/literature_test.py` 正是这样抓到它的）。
    # 取数用仓库自带的真实样本，不是估的：
    #   · `seed/files/materials-2022-15-4078-…-review.pdf`：27 页 / 115 320 字符，
    #     双口径估算 **75 186 tokens** → 原 60_000 预算下 = 125%，被整份拒绝；
    #   · 旧口径（CJK 1 字 1 token、其余 4 字符 1 token）下同一篇仅 ≈28 830 tokens，
    #     即 60_000 是**按旧口径**留余量取整的。`2b` 的 `f3b7c99` 把估算改成
    #     "双口径取大者"（英文正文本就被抬高约 2.6 倍），预算却没跟着重算，
    #     于是真实论文开始被误伤 —— 这是口径漂移，不是阈值该收紧。
    # 取 150_000 ≈ 真实论文实测的 2 倍：更密的论文也留得住，同时远低于字节上限
    # （2 MB ≈ 50 万 tokens）与配置天花板上界 `MAX_RESULT_TOKEN_BUDGET`（200 000）。
    # "两三份叠进来"不会发生：pdf 的**观察文本**由 `app.literature` 按
    # `DEFAULT_CONTEXT_BUDGET` 选块，真正进上下文的只有预算内的一小段；
    # 本闸门判的是"单次结果还能不能用"，不是"整份都要塞进上下文"。
    "pdf": 150_000,
    "excel": 12_000,
    "img": 4_000,
    "chart": 6_000,
    "protocol": 6_000,
    "save_report": 2_000,
}

#: 未登记工具的 token 预算默认值，以及与字节上限同样的"可配置但夹紧"边界。
DEFAULT_RESULT_TOKEN_BUDGET = 12_000
MIN_RESULT_TOKEN_BUDGET = 256
MAX_RESULT_TOKEN_BUDGET = 200_000

# ---- 拒绝对象的**稳定契约**（下游据此区分"安全拒绝"与"正常零结果"）----
#
# 为什么必须有独立标志位：拒绝对象的 ``hits`` 是空列表（保留下游必需字段，
# 否则 ``tr.get("hits")`` 的下游会崩），而"正常检索但没命中"同样是空列表 ——
# 两者只看 ``hits`` 完全一样。用空 hits 冒充"查询成功"是本阶段明令禁止的行为，
# 故拒绝对象**必须**同时带 ``rejected=True`` 与 ``error_code``。
REJECTED_FLAG = "rejected"
REJECT_OK_FLAG = "ok"
REJECT_REASON_KEY = "reject_reason"
ERROR_CODE_TOO_LARGE = "result_too_large"
ERROR_CODE_OVER_TOKEN_BUDGET = "result_over_token_budget"


def _result_text(raw) -> str:
    """结果对象序列化成"将要进模型上下文的那段文本"。"""
    try:
        return json.dumps(raw, ensure_ascii=False)
    except (TypeError, ValueError):
        return repr(raw)


def result_size_bytes(raw) -> int:
    """结果对象按 JSON 序列化后的 **UTF-8 字节数**。

    为什么用 JSON 而不是 ``len(str(raw))``：进模型上下文的正是 JSON 化的文本，
    按字符数算会低估中文（UTF-8 下一个汉字 3 字节）与转义膨胀，
    等真正拼进提示词时才发现超限就晚了。
    不可序列化（含 bytes/自定义对象）时退化为 ``repr`` 的字节数 —— 判定只用于
    "是否过大"，不需要精确到字节。
    """
    return len(_result_text(raw).encode("utf-8", errors="replace"))


#: 中日韩统一表意文字（含扩展 A、兼容区）。粗口径里按"一字一 token"计。
_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")

#: 中文标点 / 全角区（基本一字一 token；**不**含在 `_CJK_RE` 内，需单列）。
_CJK_PUNCT_RE = re.compile(r"[\u3000-\u303f\uff00-\uffef]")
#: ASCII 字母串（词）。BPE 以"词"为切分单位，按词计费比按字符准得多。
_WORD_RE = re.compile(r"[A-Za-z]+")
#: 数字串（`0.87`、`2026` 这类常各占 1~3 token）。
_DIGIT_RUN_RE = re.compile(r"[0-9]+")
#: JSON 转义对（`\n` `\t` `\"` `\\` 等，共 2 个字符，实际约 1 token）。
#: **必须先摘掉**再数词/符号：否则 `\n` 的"反斜杠 + 字母 n"会被同时
#: 算成"一个符号 + 一个 ASCII 词"，重复计价（PDF 类会虚高约 30%）。
_ESCAPE_RE = re.compile(r"\\.")
#: ASCII 字母数字与空白，用于**反推**标点/符号个数。
_ALNUM_SPACE_RE = re.compile(r"[A-Za-z0-9 \t\r\n]")

#: 细口径系数，单位 1/100 token。由 6 个真机样本标定，特征与真值**同为
#: JSON 转义后口径**（见 docs §九.5、`_faoscratch/verify/fit_token_coeffs5.py`）。
TOKEN_COEF_CJK = 85
TOKEN_COEF_CJK_PUNCT = 135
TOKEN_COEF_WORD = 160
TOKEN_COEF_DIGIT_RUN = 175
TOKEN_COEF_PUNCT = 110
TOKEN_COEF_ESCAPE = 40


def estimate_tokens(raw) -> int:
    """估算 token 数（不引分词库），取两个口径的**较大者**。

    ① **粗口径**：CJK 一字 ≈ 1 token，其余 4 字符 ≈ 1 token；
    ② **细口径**：中文标点 / ASCII 词 / 数字串 / 符号 / 换行 分别计价。

    为什么必须两个：粗口径对中文、英文已经足够保守（实测高估 1.7~1.8 倍），
    但对**表格、代码、中英混排**会**低估**（实测最低只有真值的 0.575 倍）。
    低估不是"保守"，而是**缺口**——字节合格就被放进来，真实 token 可能是预算的
    1.7 倍，上下文会被悄悄撑爆。取较大者于是同时得到两件事：
    对已保守的类别**不劣于旧口径**，对低估的类别把它抬到 ≥1.0 倍。

    实测（6 样本，**特征与真值同为 JSON 转义后口径**，标定于
    DeepSeek-V4-Flash-0731 网关 `usage.prompt_tokens`）：
    中文 1.72×、英文 1.82×（与旧口径相同）、中英混排 1.11×、代码 1.38×、
    表格及符号 1.12×、PDF 提取文本 1.16×。最小余量 1.11×，即**六类均不再低估**。

    **它仍不是精确 tokenizer**：系数按单一模型标定，换模型必须重跑
    `_faoscratch/verify/token_estimate_audit.py` 重新标定；也不用于计费。
    余量最薄的是中英混排（1.11×）——它比任何按特征线性建模的口径都更贵。
    """
    text = _result_text(raw)
    cjk = len(_CJK_RE.findall(text))
    other = len(text) - cjk
    coarse = cjk + (other + 3) // 4

    # 细口径：先把 JSON 转义对整对摘掉，再对**剩余正文**分类计数，
    # 转义对单独按 `TOKEN_COEF_ESCAPE` 计价（避免"符号 + 词"双重计数）。
    escapes = len(_ESCAPE_RE.findall(text))
    body = _ESCAPE_RE.sub("", text)
    cjk_punct = len(_CJK_PUNCT_RE.findall(body))
    words = len(_WORD_RE.findall(body))
    digits = len(_DIGIT_RUN_RE.findall(body))
    punct = len(_ALNUM_SPACE_RE.sub("", body)) - cjk - cjk_punct
    fine = (TOKEN_COEF_CJK * cjk
            + TOKEN_COEF_CJK_PUNCT * cjk_punct
            + TOKEN_COEF_WORD * words
            + TOKEN_COEF_DIGIT_RUN * digits
            + TOKEN_COEF_PUNCT * punct
            + TOKEN_COEF_ESCAPE * escapes)
    return max(coarse, -(-fine // 100))     # 向上取整（非负整数除法）


def _override_int(name: str, default: int, lo: int, hi: int) -> int:
    """读配置覆盖值并夹到 ``[lo, hi]``；非法值退回默认（不抛）。

    为什么非法值不抛：配置写错不该让工具执行整条链崩掉，退回默认是**更安全**的
    失败方向（默认值本身就在安全边界内）。
    """
    raw = config.get(name)
    if not str(raw or "").strip():
        return default
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return default
    return max(lo, min(value, hi))


def size_limit_for(tool: str) -> int:
    """该工具**生效**的体量上限（配置可覆盖，但夹在硬边界内）。

    配置键：``RESULT_SIZE_LIMIT_<TOOL>``（字节），如 ``RESULT_SIZE_LIMIT_PDF=1048576``。
    """
    default = RESULT_SIZE_LIMITS.get(tool, DEFAULT_RESULT_SIZE_LIMIT)
    return _override_int(f"RESULT_SIZE_LIMIT_{tool.upper()}", default,
                         MIN_RESULT_SIZE_LIMIT, MAX_RESULT_SIZE_LIMIT)


def token_budget_for(tool: str) -> int:
    """该工具**生效**的 token 预算（配置键 ``RESULT_TOKEN_BUDGET_<TOOL>``）。"""
    default = RESULT_TOKEN_LIMITS.get(tool, DEFAULT_RESULT_TOKEN_BUDGET)
    return _override_int(f"RESULT_TOKEN_BUDGET_{tool.upper()}", default,
                         MIN_RESULT_TOKEN_BUDGET, MAX_RESULT_TOKEN_BUDGET)


def check_result_size(tool: str, raw) -> tuple[bool, str]:
    """检查结果体量，返回 ``(是否合格, 问题描述)``。

    **只判定、不改写**：超限就明确报出来，由调用方决定拒绝方式。
    刻意不在这里做截断 —— 截断会留下"看起来完整其实残缺"的结果，
    模型据此作答比直接告诉它"这份结果被拒了"更危险。
    """
    if raw is None:
        return True, ""
    total = result_size_bytes(raw)
    limit = size_limit_for(tool)
    if total <= limit:
        return True, ""
    return False, (f"结果体积 {total} 字节，超过 `{tool}` 上限 {limit} 字节"
                   f"（{total / limit:.1f} 倍）")


def check_result_limits(tool: str, raw) -> tuple[bool, str, str]:
    """完整判定：**字节与 token 取先到者**，返回 ``(是否合格, 原因, 错误码)``。

    两个维度对应两种真实的撑爆方式：字节超限（结果本身巨大）与 token 超限
    （字节勉强合格，但中文密集把上下文吃掉）。只卡字节会让后者悄悄漏过去。
    """
    if raw is None:
        return True, "", ""
    ok, why = check_result_size(tool, raw)
    if not ok:
        return False, why, ERROR_CODE_TOO_LARGE
    tokens = estimate_tokens(raw)
    budget = token_budget_for(tool)
    if tokens > budget:
        reason = (f"结果约 {tokens} tokens，超过 `{tool}` 预算 {budget} tokens"
                  f"（{tokens / budget:.1f} 倍）")
        return False, reason, ERROR_CODE_OVER_TOKEN_BUDGET
    return True, "", ""


def resize_hint(tool: str) -> str:
    """超限时的**可执行**缩小建议（按工具能力如实说，避免无效重试）。

    为什么必须区分工具：``pdf`` 有 ``pages`` 参数，缩小页码范围就能重试成功；
    ``kb``/``excel``/``chart`` 等**没有**分页能力，对它们说"再试一次"只会让模型
    反复撞同一堵墙 —— 必须明说"该工具不支持分页/分段"，并给出该工具可行的缩小方式。
    """
    hints = {
        "pdf": ("该工具**支持按页分段**：带上 page_range 参数重试"
                "（如 page_range=\"1-5,8\"），或先看目录再只取需要的章节。"),
        "kb": ("该工具**不支持分页/分段**：请改用更精确的检索词，"
               "或把一个大问题拆成几个更窄的小问题分别查。"),
        "excel": ("该工具**不支持分页/分段**：它返回的是抽样预览，"
                  "请缩小数据范围（更少的行/列）后重新提供文件。"),
        "chart": "该工具**不支持分页/分段**：请缩小数据范围后再出图。",
        "img": "该工具**不支持分页/分段**：请只上传需要的图片。",
        "protocol": "该工具**不支持分页/分段**：请缩小方案文件范围后再预审。",
        "save_report": "该工具只返回产物清单，出现此拒绝说明结果异常，请直接告知用户。",
    }
    return hints.get(
        tool,
        ("该工具**不支持分段**（外部工具，能力未知）：请用更小的输入重试；"
         "若仍被拒，请如实告知用户该工具无法返回如此规模的数据。"),
    )


def is_rejected_result(raw) -> bool:
    """该结果是否是**安全拒绝**（而不是正常结果 / 零命中）。

    下游所有消费点都必须先问这一句：拒绝对象的 ``hits`` 是空列表，
    只看 ``hits`` 会把它误判成"检索了但没命中"。
    """
    return isinstance(raw, dict) and raw.get(REJECTED_FLAG) is True


def build_rejection(tool: str, *, error_code: str, reason: str,
                    size_bytes: int, limit_bytes: int,
                    estimated_tokens: int, token_budget: int) -> dict:
    """构造拒绝对象。**字段即契约**，下游与测试都按这张表读。

    为什么保留 ``hits: []``：``task_result`` / ``ui_render`` 等处按
    ``tr.get("hits") or []`` 取值，键缺失会让它们崩；保留空列表 + ``rejected``
    标志，既能保持结构兼容，又能让下游区分"拒绝"与"零命中"。
    """
    return {
        "kind": tool,
        REJECT_OK_FLAG: False,
        REJECTED_FLAG: True,
        "error_code": error_code,
        REJECT_REASON_KEY: reason,
        "size_bytes": size_bytes,
        "limit_bytes": limit_bytes,
        "estimated_tokens": estimated_tokens,
        "token_budget": token_budget,
        # 下游必需字段（见 docstring）：保留结构，但**不冒充**查询成功。
        "hits": [],
        # 已发布实现用过的键，保留兼容。
        SIZE_REJECTED_KEY: reason,
    }


# =====================================================================
# 阶段 1 · Tool Registry（唯一登记入口 + 一致性守卫）
# =====================================================================
#
# 目的（任务书 R7）：把"工具是什么"收敛到**一处可编程访问的登记表**，
# 供提示词渲染、FC schema 派生、执行分派、以及后续 Skill / MCP 注册共用。
#
# 与既有结构的关系（**不替代，只收口**）：
#   · `KNOWN_TOOLS` 仍是"词表"（文本协议合法性判据，见 `_fc_name_to_action`）；
#   · `TOOL_SPECS` / `TOOL_RESULT_SPECS` 仍是"描述与契约"的唯一来源；
#   · `TOOL_REGISTRY` 是它们的**派生态**，不复制描述文本，只登记"分派与属性"。
#
# 为什么 native 工具的 `handler` 恒为 `None`：现有 7 个工具的执行逻辑在
# `agent_core._exec_step_impl` 的 7 条 `if` 分支里，本阶段**一行都不动**。
# `handler is None` 就是"交回既有分支"的显式标记 —— 于是分派缝对 native
# 完全透明（`_exec_step_impl` 只在 handler 非空时才走新路），行为零变化。


@dataclass(frozen=True)
class ToolEntry:
    """一个工具的最小登记单元。

    kind：``native``（现有 7 个）/ ``skill``（Skill 提供的工具）/ ``mcp``（远端工具）。
    risk：``read`` / ``write`` / ``net`` / ``exec``。阶段 1 只登记不消费；
          阶段 4 的三级授权（用户×Server×Tool，默认拒绝）据此判定是否需确认。
    handler：``None`` = 交回 ``_exec_step_impl`` 既有分支；非 ``None`` = 新分派路径。
    owner_id：skill/mcp 的归属；native 恒 ``None``（内建能力不属于任何用户）。
    desc / params：非 native 工具的**统一描述**（阶段 3B）。native 两者恒为空，
          其描述仍**只**取自 `TOOL_SPECS`；非 native 工具**只有**带上非空
          ``desc`` 才会进入 `tool_schemas()`（"没描述 = 尚未准备好暴露给模型"，
          与 native 缺 `TOOL_SPECS` 条目时的口径**完全一致**）。
    """

    name: str
    kind: str = "native"
    risk: str = "read"
    handler: object = None
    owner_id: str | None = None
    # ---- 阶段 3B：非 native 工具的「统一描述」 ----
    # native 的描述恒取自 `TOOL_SPECS`（**单一来源**，此处留空，绝不复制一份）。
    # skill / mcp 登记时把描述与参数契约**就地**带上，于是「工具描述」全项目
    # 只有一种形状：`desc` + `params`（与 `TOOL_SPECS[x]` 逐字段同构）。
    #
    # 为什么不把 MCP 的描述写进 `TOOL_SPECS`：那张表是**提示词与 native 契约**
    # 的单一来源，远端内容一旦写进去，"内建能力"与"外部内容"就再也分不开了
    # —— 而这两者的信任级别完全不同（远端内容未经我们审阅）。
    desc: str = ""
    #: 参数契约，形状同 `TOOL_SPECS[x]["params"]`：`{名: {type, desc, required}}`。
    params: dict | None = None


#: native 工具的风险分级。`save_report` 是唯一**写盘**的 native 工具
#: （导出 Word/PDF 到 reports 目录），其余均只读。
_NATIVE_RISK: dict[str, str] = {
    "kb": "read", "pdf": "read", "excel": "read", "protocol": "read",
    "img": "read", "chart": "read", "save_report": "write",
    FC_ASK_NAME: "read",
}


def _derive_native_registry() -> dict[str, ToolEntry]:
    """从 ``KNOWN_TOOLS`` + ``TOOL_SPECS`` 派生 native 登记表。

    **顺序即契约**：`tool_schemas()` 直接按本表顺序产出，因此这里必须
    严格复刻改动前的遍历顺序（`KNOWN_TOOLS` 顺序，`none` 跳过，`ask_user` 末尾），
    否则 FC schema 的数组顺序会变 —— 那属于"改变发给模型的输入"。
    """
    registry: dict[str, ToolEntry] = {}
    for name in KNOWN_TOOLS:
        if name == "none":
            continue
        if name not in TOOL_SPECS:
            # 与 `tool_schemas` 原逻辑一致：缺描述视为"尚未准备好暴露给模型"。
            continue
        registry[name] = ToolEntry(name=name, kind="native",
                                   risk=_NATIVE_RISK.get(name, "read"))
    # `ask_user` 不在 `KNOWN_TOOLS` 里（它是 FC 专用追问信号），但必须登记，
    # 否则"8 个 Native Tools"的口径就少一个。
    registry[FC_ASK_NAME] = ToolEntry(name=FC_ASK_NAME, kind="native",
                                       risk="read")
    return registry


#: 全局登记表：模块级单例。native 部分在 import 时派生完毕。
TOOL_REGISTRY: dict[str, ToolEntry] = _derive_native_registry()


def register_tool(entry: ToolEntry) -> None:
    """登记一个工具（**幂等覆盖**：同名重复登记以最后一次为准）。

    只接受非 native 条目 —— native 的登记形态由 `_derive_native_registry()`
    决定，若要增删 native 工具，应改 `KNOWN_TOOLS` / `TOOL_SPECS`，
    而不是在运行时偷偷替换（那会让提示词与 schema 立刻失去同源）。
    登记后立即跑一致性守卫：**错在登记时暴露，而不是等模型调用时才错**。
    """
    if not isinstance(entry, ToolEntry):
        raise TypeError(f"register_tool 只接受 ToolEntry，收到 {type(entry).__name__}")
    if entry.kind == "native" or entry.name in _derive_native_registry():
        raise ValueError(
            f"`{entry.name}` 是内建工具，不能用 register_tool 覆盖；"
            "增删内建工具请改 KNOWN_TOOLS / TOOL_SPECS"
        )
    TOOL_REGISTRY[entry.name] = entry
    try:
        assert_registry_consistent()
    except AssertionError:
        # 半成品登记必须回滚，否则后续每次调用都踩同一个坏条目。
        del TOOL_REGISTRY[entry.name]
        raise


def unregister_tool(name: str) -> bool:
    """注销一个非 native 工具；返回是否真的删掉了。"""
    entry = TOOL_REGISTRY.get(name)
    if entry is None:
        return False
    if entry.kind == "native":
        raise ValueError(f"`{name}` 是内建工具，不能注销")
    del TOOL_REGISTRY[name]
    return True


def reset_registry() -> None:
    """把登记表恢复成"纯 native 派生态"。测试用，避免用例间相互污染。"""
    TOOL_REGISTRY.clear()
    TOOL_REGISTRY.update(_derive_native_registry())


def assert_registry_consistent() -> None:
    """登记表与三张既有表的一致性守卫（不满足即 `AssertionError`，消息带实际值）。

    这六条不是形式检查，每一条都对应一种**会静默出错**的失配：
      ① native 漏登记 / 多登记 → 提示词里有的工具 schema 里没有，模型调用必然失败；
      ② 顺序错位 → 发给模型的 `tools` 数组顺序变化（属输入变化）；
      ③ 缺描述 → schema 里出现空 description，模型不知道何时该用；
      ④ 入参键与结果键重名 → 契约自相矛盾（`c_tools_test` 已有同类断言，这里前移）；
      ⑤ native 带 handler → 会绕过既有 7 条分支，等于偷偷换掉内建工具实现；
      ⑥ skill/mcp 缺 handler 或缺 owner → 分派到空实现 / 无法判归属。
    """
    native = [n for n, e in TOOL_REGISTRY.items() if e.kind == "native"]
    expected = [t for t in KNOWN_TOOLS if t != "none"] + [FC_ASK_NAME]
    assert native == expected, (
        f"native 登记与 KNOWN_TOOLS 不一致：registry={native} expected={expected}"
    )

    for name, entry in TOOL_REGISTRY.items():
        if entry.name != name:
            raise AssertionError(f"登记键 `{name}` 与条目名 `{entry.name}` 不一致")

        if entry.kind == "native":
            if name != FC_ASK_NAME:
                spec = TOOL_SPECS.get(name)
                assert spec is not None, f"native `{name}` 在 TOOL_SPECS 中没有条目"
                assert (spec.get("desc") or "").strip(), (
                    f"native `{name}` 的描述为空，模型无法判断何时使用"
                )
            assert entry.handler is None, (
                f"native `{name}` 不得带 handler（会绕过 _exec_step_impl 既有分支）"
            )
            # ④ 入参键与结果契约键不得重名
            spec = TOOL_SPECS.get(name)
            result_spec = TOOL_RESULT_SPECS.get(name)
            if spec is not None and result_spec is not None:
                overlap = set(spec.get("params") or {}) & set(result_spec.get("types") or {})
                assert not overlap, (
                    f"`{name}` 的入参键与结果键重名：{sorted(overlap)}"
                )
        else:
            assert callable(entry.handler), f"`{name}`（{entry.kind}）缺可调用 handler"
            assert (entry.owner_id or "").strip(), f"`{name}`（{entry.kind}）缺 owner_id"
            assert entry.risk in {"read", "write", "net", "exec"}, (
                f"`{name}` 的 risk=`{entry.risk}` 不在允许值内"
            )


def _build_params(spec: dict) -> dict:
    """把 `TOOL_SPECS[x]["params"]` 转成 OpenAI 的 `parameters` 结构。

    抽出来是因为工具与 `ask_user` 原来各写了一遍完全相同的循环
    （改动前 `tool_schemas` 里有两份），逻辑重复到"改一处忘一处"只是时间问题。
    """
    props: dict[str, dict] = {}
    required: list[str] = []
    for pname, pmeta in spec["params"].items():
        props[pname] = {"type": pmeta.get("type", "string"),
                        "description": pmeta.get("desc", "")}
        if pmeta.get("required"):
            required.append(pname)
    params: dict = {"type": "object", "properties": props}
    if required:
        params["required"] = required
    return params


def tool_schemas() -> list[dict]:
    """派生 OpenAI `tools` 参数：`KNOWN_TOOLS`（去掉 none）+ `ask_user`。

    **单一来源**：函数名直接取工具名，参数与描述取 `TOOL_SPECS`。
    任何一处新增工具，只要进 `KNOWN_TOOLS` 并在 `TOOL_SPECS` 给出描述，
    提示词、文本协议词表、原生 FC schema **三处同时生效**，无需各改一遍。

    阶段 1 起改为遍历 `TOOL_REGISTRY`：**没有非 native 条目时，输出与遍历
    `KNOWN_TOOLS` 完全等价**（顺序、内容逐字节相同，已由 `stage1_probe.py` 的
    sha256 与 `tool_registry_test[2]` 卡住）。
    之所以不直接遍历 `TOOL_SPECS`：Registry 才能表达"已登记但暂不暴露"
    （MCP 工具发现后先鉴权、通过后才进入 schema —— 见下方非 native 分支）。

    阶段 3B 起，非 native 条目的判据是**自带非空描述**（`ToolEntry.desc`）：
    Skill 等未带描述的条目仍不进入（阶段 1 行为不变），MCP 工具经授权登记后进入。
    尾部位置、native 部分、`ask_user` 的排位**均未改动**。
    """
    schemas: list[dict] = []
    for name, entry in TOOL_REGISTRY.items():
        if entry.name == FC_ASK_NAME:
            continue          # 追问信号不参与"工具"循环，末尾单独产出
        if entry.kind == "native":
            spec = TOOL_SPECS.get(name)
            if spec is None:
                # 缺描述即视为"尚未准备好暴露给模型"，**跳过而非编一个** ——
                # 编出来的描述会让模型不知道何时该用它（宁可暂时不暴露）。
                continue
            desc, params = spec["desc"], _build_params(spec)
        else:
            # ---- 阶段 3B：非 native（skill / mcp）的暴露规则**显式化** ----
            #
            # 阶段 1 的规则是"非 native 一律不进入 schema"，靠的是"名字不在
            # `TOOL_SPECS` 里"这个**间接**事实。MCP 工具需要进入 schema，于是
            # 这里把判据写明：**自带非空描述**（`desc`）才暴露。
            #   · Skill 等未带描述的非 native 条目 ⇒ 照旧**不进入**（行为不变，
            #     所以 `tool_registry_test` 里那条断言依然成立，只是口径更准确）；
            #   · MCP 工具必须先由 `app.mcp.registry` **验证并授权**后才登记，
            #     登记时必然带上 desc/params，于是"授权过的才进 schema"。
            #
            # ⚠️ 可见性 ≠ 可执行：模型看得见某个工具，不代表它可以被调用 ——
            # 执行侧（阶段 3C）仍要独立做一次授权与参数校验。两件事**刻意分开**。
            if not (entry.desc or "").strip():
                continue
            desc, params = entry.desc, _build_params({"params": entry.params or {}})
        schemas.append({
            "type": "function",
            "function": {"name": name, "description": desc, "parameters": params},
        })

    # `ask_user` 固定排在最后：它是"控制信号"而非"业务工具"，
    # 顺序变化会让基线指纹变化（属输入变化），故保持改动前的尾部位置。
    ask_spec = TOOL_SPECS[FC_ASK_NAME]
    schemas.append({
        "type": "function",
        "function": {"name": FC_ASK_NAME, "description": ask_spec["desc"],
                     "parameters": _build_params(ask_spec)},
    })
    return schemas


def _fc_name_to_action(name: str) -> str:
    """把原生 FC 的函数名归一成**循环动作名**（与文本协议同一套词表）。

    只有 `ask_user` 需要翻译（文本协议里它叫 `ask`）；其余工具名与动作名同形。
    表外一律归 `none` —— 与 `parse_tool_plan` / `parse_loop_step` 同一条原则：
    **宁可退化为"不用工具"，也不猜测模型意图**。
    """
    if name == FC_ASK_NAME:
        return "ask"
    if name in KNOWN_TOOLS:
        return name
    # ---- 阶段 3C：已登记的 MCP 工具是唯一例外 ----
    # 它们不在 `KNOWN_TOOLS`（那是 native 白名单），但 3B 已把它们放进 FC schema，
    # 模型**看得见**它们；此时再把调用归成 `none`，等于让这次调用**静默消失**并
    # 退化成"模型直接作答"——那比拒绝更坏（模型以为自己查过了）。
    # 放行只代表"允许走到 handler"；**是否真的执行**由执行侧独立授权判定
    # （见 app/mcp/call.check_authorization），两者是两件事。
    # Skill 等其他非 native 工具**刻意不在此放行**：它们的既有行为基线不在
    # 本次改动范围内，顺手扩大放行范围会改变既有行为。
    entry = TOOL_REGISTRY.get(name)
    if entry is not None and entry.kind == "mcp" and entry.handler is not None:
        return name
    return "none"


def tool_call_parts(call) -> tuple[str, str, str]:
    """从**一次**工具调用里取出 ``(id, 函数名, 参数JSON串)``，兼容两种形态。

    ⚠️ **为什么必须兼容（2026-12-01 第 65 轮 · 真实缺陷 P0）**：
    本项目有两条拿到工具调用的路，它们**存进 `app.llm._LAST_TOOL_CALLS` 的结构不同**：

    · 非流式 :func:`app.llm.chat` —— 存 SDK **对象**（``call.function.name``）；
    · 流式 :func:`app.llm.stream_chat` —— 存**累加用 dict**
      （``{"id","name","arguments"}``，分片拼接的产物）。

    而本函数旧实现（以及 ``serialize_tool_calls``）只按**对象**取字段 ——
    ``getattr(dict, "function", None)`` 恒为 ``None``，于是流式路径下
    "首轮动作"被**静默丢弃**：既不执行工具、也没有正文，用户看到的就是
    「本次回答没有产出正文内容」（真实复现见
    ``_faoscratch/rc65/real_repro.py``：``http_attempts=1``、``raw_len=0``、``steps=0``）。

    这里按字段名归一，**两种形态都能读**；并由
    ``tests/fc_shape_test.py`` 卡住"两条路径的结构必须一致"。
    """
    if call is None:
        return "", "", ""
    if isinstance(call, dict):
        fn = call.get("function")
        if isinstance(fn, dict):
            name = fn.get("name") or ""
            args = fn.get("arguments") or ""
        else:
            # 流式累加器的扁平形态（{"id","name","arguments"}）
            name = call.get("name") or ""
            args = call.get("arguments") or ""
        return str(call.get("id") or ""), str(name), str(args)
    fn = getattr(call, "function", None)
    name = getattr(fn, "name", "") if fn is not None else ""
    args = getattr(fn, "arguments", "") if fn is not None else ""
    return (str(getattr(call, "id", "") or ""),
            str(name or ""), str(args or ""))


def parse_tool_calls(tool_calls) -> dict | None:
    """把通道返回的 `message.tool_calls` 归一成**与 `parse_loop_step` 同构**的单步。

    返回 `{"thought","action","action_input","arguments","raw"}` 或 ``None``
    （无可解析调用）。

    为什么刻意与 `parse_loop_step` 同构：上层循环只认这一种结构，
    于是"文本协议"与"原生 FC"对循环而言**完全等价**，切换不需要动循环逻辑
    （这就是"双模"落地的关键 —— 否则上层要长两套分支，迟早漂移）。

    只取**第一个**调用：循环的语义是"每轮一个动作"。若模型一次给了多个，
    如实记下数量放进 `raw`（诊断用），但**不擅自合并成一个动作**。
    """
    calls = list(tool_calls or [])
    if not calls:
        return None
    first = calls[0]
    # ⚠️ 必须经 :func:`tool_call_parts` 归一：流式路径存的是 dict（见该函数说明）。
    call_id, fn_name_raw, raw_args_raw = tool_call_parts(first)
    fn_name = fn_name_raw.strip()
    raw_args = raw_args_raw.strip()
    if not fn_name:
        return None
    action = _fc_name_to_action(fn_name)
    # 参数是模型给的 JSON 字符串；**解析失败不猜测**，退化为空输入
    # （多数工具输入可为空，只有 kb/ask 需要；kb 空输入时上层回落到 goal）。
    action_input = ""
    args_obj: dict = {}
    if raw_args:
        try:
            parsed = json.loads(raw_args)
            if isinstance(parsed, dict):
                args_obj = parsed
        except Exception:  # noqa: BLE001 - 参数坏掉不该炸掉整个循环
            args_obj = {}
    if action == "kb":
        action_input = str(args_obj.get("query") or "").strip()
    elif action == "ask":
        action_input = str(args_obj.get("question") or "").strip()
    elif action == "pdf":
        # 阶段 2A′：pdf 的可选页码参数随 action_input 下传（留空 = 全文，行为不变）。
        action_input = str(args_obj.get("page_range") or "").strip()
    extra = ""
    if len(calls) > 1:
        extra = f"（模型一次返回 {len(calls)} 个调用，已取第 1 个）"
    return {
        "thought": extra,
        "action": action,
        "action_input": action_input,
        # 阶段 3C：把**原始结构化参数**一并回传，供已登记的非 native 工具（MCP）
        # 使用。native 工具不读它（它们只认上面归一好的 `action_input`），
        # 所以这个键是纯增量：三条既有分支的行为逐字不变。
        "arguments": args_obj,
        # 回传协议要用（原生 FC 的往返要求 `role="tool"` 消息带上它）。
        # 文本协议下无此概念 → 上层据"有无该键"判断本轮走的是哪种协议。
        "tool_call_id": call_id,
        "raw": f"[native tool_call] {fn_name}({raw_args})",
    }

