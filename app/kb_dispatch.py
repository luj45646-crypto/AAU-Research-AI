"""知识库检索调度：**纯规则**决定"要不要检索、查什么、要不要复用"。

为什么单独成一个模块
------------------
阶段一、二把"怎么检索"做完了（向量 + 关键词 + RRF）。剩下的问题是
**"什么时候该检索、同一任务里检索几次"**——这属于调度，不属于检索算法。

把它单独放一个模块有三个明确好处：

1. **不碰检索算法**：本模块只产出"要不要查、查什么字符串"，真正执行
   仍由 ``app.kb.hybrid_search`` 完成，阶段一/二的代码一行不改；
2. **可独立测试**：判定与改写是纯函数，不需要模型、不需要索引，
   测试可以直接断言，不必跑整个 Agent；
3. **不放隐式状态**：台账（``RetrievalLedger``）是显式对象，由调用方持有并
   在任务结束时丢弃——不存在"模块级全局变量"这类跨任务串味的风险。

三条硬规则（对应任务书第三、四、五节）
-------------------------------------
1. **一次任务最多检索 N 次**（默认 2，可配置）。超过则拒绝并说明原因，
   而不是默默再查一遍。
2. **同一查询不重复执行**。相同查询（归一化后比较）直接复用已有结果，
   且**复用不再注入上下文**——否则同一批证据会在上下文里出现两遍。
3. **始终保留用户原始问题**。改写只是"在原文之外补一个更好查的串"，
   永远不会替换掉原文；改写失败一律回退原文，绝不因改写失败而检不出东西。

判断机制刻意做得**简单、可解释**：只有一张关键词表 + 少量正则，
没有阈值学习、没有分类模型、没有 Agent 框架。
每一条判定都能向用户复述"为什么这次查/不查"。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

import config

# ---------------------------------------------------------------- 判定结论
# 四态而非"要/不要"两态：把"不确定"单列出来，是为了在不确定时
# **不擅自强制检索**，而是交给模型工具计划去决定（任务书第四节末条）。

NEED_YES = "yes"            # 明确需要检索
NEED_NO = "no"              # 明确不需要
NEED_MAYBE = "maybe"        # 不确定：交由模型工具计划决定
NEED_ALREADY = "already"    # 本次任务已经检索过，不重复

NEED_LABEL = {
    NEED_YES: "需要检索（规则命中）",
    NEED_NO: "无需检索（闲聊/简单计算）",
    NEED_MAYBE: "不确定，交由工具计划判断",
    NEED_ALREADY: "本任务已检索过，复用已有结果",
}

# ---------------------------------------------------------------- 默认参数

#: 每个 Agent 任务默认最多执行几次检索。取 2 而非 1：
#: 首次检索覆盖主问题，允许一次补充查询（用户追问细节、或首查无命中
#: 需要换词）。再多就属于"用检索次数量换召回"，收益低而代价明确
#: （每次都是一轮嵌入调用 + 上下文变长）。可用 KB_MAX_RETRIEVALS 配置。
DEFAULT_MAX_RETRIEVALS = 2

#: 轻量改写最多产出几个检索词（任务书第五节要求"默认最多 3 个"）。
MAX_QUERY_TERMS = 3

#: 改写后查询串的最大长度，防止把整段问题塞进去当关键词。
MAX_QUERY_LEN = 120


def max_retrievals() -> int:
    """从配置读取每任务检索次数上限（非法值回退默认，不抛异常）。"""
    value = config.get_int("KB_MAX_RETRIEVALS", DEFAULT_MAX_RETRIEVALS)
    return max(0, value)


# ------------------------------------------------------------ 需求判定规则
# 规则表刻意保持**短且可读**：加一条就多一条要解释的行为。
# 顺序即优先级——先判"必须查"，再判"不查"，最后才落到不确定。

#: 明确要求依据资料回答 → 必须检索。
_MUST_PATTERNS = (
    r"根据(我|上传|所给|提供的)?.{0,6}(资料|文献|文档|文件|材料|论文|PDF|pdf)",
    r"(依据|基于|按照)(我|上传|所给|提供的)?.{0,6}(资料|文献|文档|文件|材料)",
    r"(查|检索|搜索|找)(一下|一找|找)?.{0,4}(资料|文献|知识库|库)",
    r"(资料|文献|知识库)(里|中)?.{0,4}(有没有|是否有|有没有相关)",
    r"引用(来源|出处|文献)",
    r"给出(依据|出处|来源)",
    r"我(上传|发的|发的文件|的文件)",
)

#: 科研场景里"优先检索"的任务类型（任务书第四节列举的四类）。
_RESEARCH_PATTERNS = (
    r"(文献综述|综述|研究现状|研究进展|国内外进展|已有研究)",
    r"(研究现状|现状分析|进展如何)",
    r"(实验设计|试验设计|方案设计|试验方案|实验方案|技术路线)",
    # "材料的力学性能"这类定语插入很常见，故用跨度匹配而非紧邻匹配
    r"材料.{0,8}性能", r"性能.{0,6}(分析|对比|测试|表征|评价)",
    r"(材料性能|性能分析|性能对比|表征|制备工艺)",
    r"(机理|机制|原理|通路)分析",
    r"(对比|比较).{0,8}(方案|方法|处理|品种|材料)",
)

#: 明确指向某份已上传文件 → 必须检索。
#: 与"上传"类表达分开写，是因为它判断的是**指代具体对象**而非"要不要依据"。
_FILE_REF_PATTERNS = (
    r"第\s*\d+\s*篇",
    r"(这|那|该|此)(份|篇|个)(文件|文档|资料|论文|报告)",
    r"(文件名|文档名|文件名称)",
    r"\.(pdf|docx|txt|md|xlsx|csv)\b",
)

#: 明确不需要检索：问候、闲聊、纯写作/排版类要求。
#: 尾部的 `…`（省略号）必须放进字符类——实测"嗯……"若不收进这里，
#: 会被判成"不确定"进而可能触发一次无意义检索。
_NO_TAIL = r"[\s!！。.?？~…、,，]*$"
_NO_PATTERNS = (
    r"^\s*(你好|您好|哈喽|hello|hi|嗨|早上好|下午好|晚上好|在吗|在么)" + _NO_TAIL,
    r"^\s*(谢谢|多谢|感谢|辛苦了|好的|收到|明白|了解|嗯|哦|ok|OK)" + _NO_TAIL,
    r"(你是谁|你叫什么|你能做什么|你会什么|介绍一下你自己|自我介绍)",
    r"(讲个|来一?个)?(笑话|段子|故事)(吧|呗)?" + _NO_TAIL,
    r"(翻译|润色|改写|排版|格式化)(一下|这|下)?.{0,10}(这段|这句话|文字|内容)",
    r"(算一下|计算|求解|算算).{0,12}(是多少|=|\d)",
    # 直接给出版式的算术式：整句就是一个算式（可带"是多少/等于几"）。
    # 必须先有这条——"1+1 是多少"并非以"算一下"开头，只靠上一条会漏判，
    # 落到"不确定"进而可能白查一次知识库。
    r"^\s*\d+\s*([+\-*/×÷]\s*\d+)+\s*(=|＝|等于)?\s*(多少|几|是多少|等于多少)?\s*[?？]?\s*$",
    r"^\s*\d+([+\-*/×÷]\d+)+\s*=?\s*$",
)

#: 简短到不构成实质问题的输入（纯符号、单字重复等）。
_TRIVIAL_RE = re.compile(r"^[\s\W_]*$")

#: 「知识型提问」形态标记（**仅用于 `maybe` 的兜底决策**，不参与 yes/no 判定）。
#:
#: 为什么要有它
#: ------------
#: `maybe` 在真实问句里占**约七成**（实测 22/32）。两种极端都不对：
#:   · 一律补检索 → 等于"几乎总是检索"，闲聊/写作也被拖去查库、白花一次综合调用；
#:   · 一律不补   → **第 13 轮用例 1 的漏检**（"解释统计学中总体与样本的区别"
#:                  明明教材覆盖，却完全没查）。
#: 所以判据只能落在**提问形态**上。**不能**用检索分数当判据：实测正例最低
#: 向量分 `0.4794`（"什么是中心极限定理"）、负例最高 `0.5468`（"倾向得分匹配"），
#: **排序倒挂**；`fused_score` 更是恒定 `0.0909`，中文查询在英文库里 FTS 命中近零。
#:
#: 标记的选法（每个都经过增量评估，见下）
#: --------------------------------
#: 每个标记单独测过"救回几条该查的 / 误抓几条不该查的"，只采纳净收益为正的：
#:   `有什么区别`(救 2 / 误 0) · `有什么性质`(1/0) · `用来做什么`(1/0) ·
#:   `怎样判断`(1/0) · `怎么做`(1/0) · `如何用`(1/0)
#: 被**否决**的两个：
#:   · `有什么不同` —— 会误抓"有什么不同写法可以优化这段代码"；
#:   · `怎么用`     —— 会误抓"微信怎么用"。
#: 同理，基座里**刻意不收**裸 `怎么` / `如何` / `为什么`：它们太泛，
#: 会把"怎么减肥""如何提高英语听力"整类拖进来（实测 `怎么用` 单条即误抓）。
_KNOWLEDGE_HINT_RE = re.compile(
    r"什么是|什么叫|是什么|啥是|的定义|定义是|的含义|含义是|指的是|"
    r"解释|阐述一下|说明一下|讲解|"
    r"的原理|原理是|机制|机理|概念|基本假设|"
    r"的区别|有什么区别|的不同|差异|"
    r"怎么算|怎么计算|如何计算|计算方法|"
    r"怎么理解|如何理解|"
    r"有什么性质|用来做什么|怎样判断|怎么做|如何用"
)


def _matches(patterns: tuple[str, ...], text: str) -> str:
    """返回第一个命中的模式（供"为什么这么判"的说明用），未命中返回空串。"""
    for p in patterns:
        if re.search(p, text, re.IGNORECASE):
            return p
    return ""


@dataclass
class NeedJudgement:
    """需求判定结果。``reason`` 是一句可复述的人话，便于界面与答辩解释。

    ``probe_text`` 是"形态判据"的取样文本，单列成字段是为了让 ``maybe``
    的判定依据可复现；它**不写进** ``rule``——``rule`` 存的是 yes/no
    命中的模式，两者口径不同，混在一起会让界面显示自相矛盾的依据。
    """

    need: str
    reason: str
    rule: str = ""
    probe_text: str = ""

    @property
    def label(self) -> str:
        return NEED_LABEL.get(self.need, self.need)

    @property
    def requires_retrieval(self) -> bool:
        """是否**必须**检索（``maybe`` 不算，交给工具计划）。"""
        return self.need == NEED_YES

    @property
    def allows_tentative(self) -> bool:
        """``maybe`` 是否值得**试查一次**（仅"知识型提问"形态为真）。

        与 :attr:`requires_retrieval` **刻意分开**：前者是"规则已确定要查"，
        后者只是"形态像知识型提问，值得补一次试试"。合成一个属性会让
        调用点分不清两者，而它们的语义与代价都不同。
        """
        return bool(self.need == NEED_MAYBE and self.probe_text
                    and _KNOWLEDGE_HINT_RE.search(self.probe_text))


def judge_need(question: str, *, files: dict[str, bytes] | None = None) -> NeedJudgement:
    """判断本次任务是否需要检索知识库。

    判定顺序（优先级从高到低，先命中先返回）：

    1. 空/纯符号输入 → 不需要；
    2. 上报了文件且问题里指代具体文件 → 需要；
    3. 明确要求依据资料 → 需要；
    4. 科研任务类型（综述/实验设计/性能分析…）→ 需要；
    5. 问候闲聊、简单计算、纯改写 → 不需要；
    6. 其余 → 不确定（``maybe``），交由模型工具计划处理。

    **刻意把"不确定"单列**：任务书第四节末条要求"不得盲目强制检索"。
    两态设计（要/不要）会逼着我们对模糊问句下结论，要么漏检要么多检；
    三态则可以把判断权交还给已经在做这件事的模型工具计划。
    """
    text = (question or "").strip()
    if not text or _TRIVIAL_RE.match(text):
        return NeedJudgement(NEED_NO, "输入为空或无实质内容，无需检索")

    # 2. 指代具体已上传文件（有文件时才成立）
    if files:
        pattern = _matches(_FILE_REF_PATTERNS, text)
        if pattern:
            return NeedJudgement(NEED_YES, "问题指向具体已上传文件，需要检索", pattern)

    # 3. 明确要求依据资料
    pattern = _matches(_MUST_PATTERNS, text)
    if pattern:
        return NeedJudgement(NEED_YES, "用户明确要求依据资料/文献回答，需要检索", pattern)

    # 4. 科研任务类型：优先检索
    pattern = _matches(_RESEARCH_PATTERNS, text)
    if pattern:
        return NeedJudgement(NEED_YES, "属于科研任务类型（综述/方案/性能分析等），优先检索", pattern)

    # 5. 明确不需要
    pattern = _matches(_NO_PATTERNS, text)
    if pattern:
        return NeedJudgement(NEED_NO, "属于问候/闲聊/简单计算，无需检索", pattern)

    # 6. 不确定：把**原始文本**一并带上，供 :attr:`NeedJudgement.allows_tentative`
    #    判断"形态上像不像知识型提问"。判定仍是不确定——是否补检索由调用方
    #    按形态与代价决定，而不是在这里悄悄改成要/不要。
    return NeedJudgement(NEED_MAYBE, "从措辞看不出是否需要资料，交由工具计划判断",
                         probe_text=text)


# ---------------------------------------------------------------- 轻量改写
# 只做两件事：去掉动作性套话、压掉多余空白与悬挂标点。
# **不做**同义词扩展、不做同义改写、不调用模型——那些都属于"重改写"，
# 会引入不可解释的行为，也可能悄悄改掉用户的研究对象或实验条件。
# **更不裁剪片段**：任何"按标点挑一段"的做法都可能丢掉真正的主题，
# 详见 ``rewrite_query`` 的说明与保真校验。

#: **动作词的位置约束**：只有当动作词前面是**空白/标点/串首**时才认它是动词。
#:
#: 为什么必须有它（实测踩到）：``分析``/``说明``/``介绍`` 这些词在复合术语里
#: 是名词成分——``方差分析``、``回归分析与方差分析``、``查阅``。若不分位置
#: 一律删，就会把研究对象砍成 ``方差``、``阅资料``，检索直接查错东西。
#: 加了这条约束后：
#:   · ``分析秸秆降解菌筛选方法`` → 行首，是动词 → 剔除；
#:   · ``方差分析的基本假设``     → 前接汉字，是名词 → **保留**。
#: 套话链（``请帮我检索一下X``）靠 :func:`_core` 里的**迭代替换**解决：
#: 第一轮删掉 ``请帮我``，第二轮 ``检索`` 前面已是空格，遂满足约束被删。
_BOUNDARY = r"(?<![^\s，,。.；;：:！!？?、（）()\[\]【】])"

#: 动作/套话词：这些词对检索没有区分度，出现在查询里只会稀释关键词命中。
_FILLER_PATTERNS = (
    _BOUNDARY + r"请(帮我|你)?", _BOUNDARY + r"帮我", _BOUNDARY + r"麻烦",
    _BOUNDARY + r"我想(要)?", _BOUNDARY + r"我要",
    _BOUNDARY + r"能不能", _BOUNDARY + r"可以吗",
    # 引导语（"根据我上传的文献"）：整句去掉后剩下的才是研究主题，
    # 这些词不含任何研究对象/条件信息，剔除是安全的。
    _BOUNDARY + r"根据(我)?(上传|所给|提供的)?.{0,4}(资料|文献|文档|文件|材料|论文|报告|知识库)",
    # "结合/参照/参考"与"根据/依据/基于"同属引导语，末字必须落在
    # **资料类名词**上（用 `.{0,4}` 限制跨度），所以"结合两种方法"这类
    # 实义用法不会被误删——它后面跟的不是资料名词。
    _BOUNDARY + r"(依据|基于|按照|结合|参照|参考)(我)?(上传|所给|提供的)?.{0,4}"
                r"(资料|文献|文档|文件|材料|知识库)",
    _BOUNDARY + r"检索(一下)?", _BOUNDARY + r"搜索(一下)?", _BOUNDARY + r"查询(一下)?",
    # 单字动作词只认带"一下/一找"的形态：裸 ``查``/``找`` 会误伤复合词
    # （实测 ``查阅资料`` 被砍成 ``阅资料``）。漏删只是查询多带一点噪音，
    # 误删是**改变研究对象**，两者代价不对等，故一律从严。
    _BOUNDARY + r"查(一下|一找)", _BOUNDARY + r"找(一下|一找)",
    _BOUNDARY + r"总结(一下|下)?", _BOUNDARY + r"汇总(一下|下)?",
    _BOUNDARY + r"梳理(一下|下)?", _BOUNDARY + r"整理(一下|下)?",
    _BOUNDARY + r"归纳(一下|下)?", _BOUNDARY + r"综述(一下|下)?",
    # 高频动作词允许**裸形**（"说明X"不必写成"说明一下X"）。之所以只放这四个：
    # 实测 ``方差分析``/``回归分析与方差分析``/``查阅`` 这几个坑都是"分析"类
    # 撞上的，加前置边界后已证安全；而 ``解释变量``/``归纳推理``/``汇总表``
    # 这类名词性搭配同样常见，故它们**保留**"一下/下"要求——漏删只是查询多带
    # 一点噪音，误删是改变研究对象，两者代价不对等，一律从严。
    _BOUNDARY + r"(?:说明|分析|介绍|阐述)(?:一下|下)?",
    _BOUNDARY + r"给出(一下|下)?",
    _BOUNDARY + r"解释(一下|下)",
    # 副词 + 动作词（"综合说明""详细分析""简要介绍"）：副词本身不承载
    # 研究对象，留下只会稀释关键词；与上面单个动作词同源，故一并剔除。
    # 副词用 `+` 允许多连（"系统详细介绍一下"），末尾的"一下/下"也须收进来，
    # 否则会残留成 "系统 一下该实验方案" 这种半截串。
    _BOUNDARY + r"(?:综合|系统|详细|全面|简要|概括|深入|客观)+(?:地)?"
                r"(?:说明|分析|介绍|阐述|讲解|总结|归纳|梳理|汇总|整理|论述)(?:一下|下)?",
    # 并列连接的第二个话题（"分析A，并说明B"）：连词本身不是研究对象，
    # 去掉后 A、B 两个主题都还在，不会因为改写而丢掉其中一个。
    _BOUNDARY + r"并(且)?(说明|分析|介绍|总结|阐述|给出|指出)(一下|下)?",
    r"相?关的?资料", r"相关文献", r"相关资料库", r"知识库里", r"资料里",
    r"有哪些", r"是什么", r"怎么样", r"如何",
    # 造句类动词只锚在**开头**剔除（"设计一个…实验方案" → "…实验方案"）：
    # 名词性用法（"实验设计方案"）不能被误删，故不用全局替换。
    r"^\s*(设计|写|做|制定|策划|拟)(一个|一份|一下|一篇|个|份)?",
)
_FILLER_RE = re.compile("|".join(_FILLER_PATTERNS))

#: 中文停用词（仅剔除查询**首尾**的虚词，不动词内字符）。
_STOP_HEAD = "的了和与及或而在对于把被给向从按照关于这点这个那个这那其"
# L34：`么` 刻意**不在**尾部虚词集合里。`么` 是「什么 / 为什么 / 怎么 / 多么」
# 的**构词成分**，不是句尾语气虚词；`str.strip(_STOP_TAIL)` 用字符集合匹配，
# 一旦收进 `么` 就会把「卡方检验用来做什么」剥成「…做什」、「分布叫什么」
# 剥成「分布叫什」（实测可复现）。真正的句尾语气词是 `呢吗吧啊呀哦`，
# 保留它们即不损失原有的句尾清理能力。头部「什么是 X」由 `_FILLER_RE` 负责，
# 与本集合无关。
_STOP_TAIL = "的了呢吗吧啊呀哦"

#: 查询首尾需要剥掉的装饰性标点与空白。刻意**只收标点**，
#: 不收 `#` `+` `=` `-` `~` 这类可能属于术语的符号（如 `C#`、`T-检验`）。
_EDGE_TRIM = " \t\r\n，。、；：,.;:!！?？…—－·\"'“”‘’()（）[]【】{}<>《》/\\|"

#: 查询切分：与 kb_fts 的分词口径保持一致（空白 + 常见中英文标点）。
_SPLIT_RE = re.compile(r"[\s,，、;；:：!！?？/\\|—－()（）\[\]【】{}<>《》\"'“”‘’*…~`]+")

#: **保真校验**阈值：清洗后仍须保留的「实义片段」比例。
#:
#: 为什么必须有它：套话正则里的动词（"分析""介绍"…）在复合术语中也会命中
#: （"分析化学""生物信息学分析流程"），一旦清洗吃掉了研究对象，检索就再也
#: 查不到正题。这里逐**片段**核对（而非比字符总数）：原文中"去套话后仍有
#: 内容"的片段，其核心内容必须仍能在清洗结果里找到 —— 低于该比例即判为
#: **不可信，回退原始问题**。宁可查询带一点套话，也不能把研究对象丢掉。
MIN_UNIT_KEEP = 0.8


def _units(text: str) -> list[str]:
    """按标点/空白切出片段（保留词内字符），用于保真校验。"""
    return [p.strip() for p in _SPLIT_RE.split(text or "") if p.strip()]


#: 成对括号：配平用（剥尾部标点会把成对括号拆成孤立括号，须补回）。
_BRACKET_PAIRS = {"）": "（", ")": "(", "】": "【", "]": "[", "》": "《", "}": "{"}


def _balance_brackets(text: str) -> str:
    """删除**孤立**括号，保留成对括号。

    为什么需要它：:func:`_core` 会剥掉首尾标点，而"（Central Limit Theorem）"
    这类括号恰好落在尾部时会被拆成孤立的左括号，产出
    ``中心极限定理（Central Limit Theorem`` —— 半截括号既是噪音，
    也可能让下游把查询串截得不对。用栈配对，只删未闭合/未开启的那些，
    合法的成对括号（如术语自带的全角括号）原样保留。
    """
    stack: list[int] = []
    drop: set[int] = set()
    opens = set(_BRACKET_PAIRS.values())
    for i, ch in enumerate(text):
        if ch in opens:
            stack.append(i)
        elif ch in _BRACKET_PAIRS:
            if stack and text[stack[-1]] == _BRACKET_PAIRS[ch]:
                stack.pop()
            else:
                drop.add(i)
    drop.update(stack)
    if not drop:
        return text
    return "".join(ch for i, ch in enumerate(text) if i not in drop)


def _core(text: str) -> str:
    """片段的核心内容：去套话 → 清标点残渣 → 压空白 → 剥首尾虚词。

    既是 :func:`_denoise` 的单片段形态，也是保真校验的比对基准 ——
    两侧同口径归一，才不会把"尾部的""它们"这种虚词差异误判成"丢主题"。

    去套话会在原位置留下空格与悬挂标点（"分析秸秆降解菌筛选，"→" 秸秆降解菌筛选，"），
    因此必须**再清一遍**标点残渣，否则查询里会混进 `，`、`的` 这类噪音，
    既稀释关键词命中，也让保真校验把"的区别"当成被丢掉的片段。

    **去套话要迭代替换**：后一个套话的前置边界往往由前一个套话删掉后才成立
    （``请帮我检索一下X`` 里 ``检索`` 原本前接汉字"帮"，第二轮才变成前接空格）。
    单轮替换会残留 ``检索一下X``。
    """
    t = text or ""
    prev = None
    while t != prev:
        prev = t
        t = _FILLER_RE.sub(" ", t)
    # 句中标点残渣 → 空格（去套话后原位置只剩标点）。分两轮：
    # ① 中文标点直接清；② ASCII 标点清，但**保护数字内的小数点与千分位**
    #    （`pH 7.0`、`1,234`）——否则数值被拆坏（`7.0`→`7 0`），检索直接查错。
    t = re.sub(r"[\s]*[，。、；：！？…—－·]+[\s]*", " ", t)
    t = re.sub(r"(?<!\d)[.;:!?,](?!\d)", " ", t)
    # 反复"压空白 → 剥首尾标点 → 剥首尾虚词"，直到稳定：
    # 去套话可能造成"标点—虚词—标点"交替（"…筛选，的。"），一轮剥不干净。
    prev = None
    while t != prev:
        prev = t
        t = re.sub(r"\s+", " ", t)
        t = t.strip(_EDGE_TRIM)
        t = t.strip(_STOP_HEAD).strip(_STOP_TAIL)
        t = t.strip(_EDGE_TRIM)
        t = _balance_brackets(t)
    return t.strip()


def _truncate(text: str, limit: int = MAX_QUERY_LEN) -> str:
    """按**片段边界**截断到上限，绝不切断术语中间。

    为什么不用 ``text[:limit]``：字符截断会把术语切成半截
    （``实时荧光定量 PC`` / ``Central Limit Theore``），既是噪音，
    也可能让下游分词产出一个库内不存在的词。这里按空白逐个片段拼接，
    放不下就停 —— 宁可少带一个词，也不产出半个词。
    """
    if len(text) <= limit:
        return text
    out = ""
    for tok in text.split():
        cand = f"{out} {tok}" if out else tok
        if len(cand) > limit:
            break
        out = cand
    # 极端情况：第一个片段本身就超限（整段无空白），只能退化为字符截断。
    return out or text[:limit].strip(_EDGE_TRIM).strip()


def _denoise(question: str) -> str:
    """去噪成品：整体 :func:`_core` + :func:`_truncate`。

    刻意**不"挑一段"**：任何"按标点选片段"的做法都可能选中没有主题的
    尾部从句（"…的内容及其在统计推断中的作用。"），把真正的研究对象
    挤出查询。这里保留**全部**实义内容、维持原顺序。
    """
    return _truncate(_core(question))


def rewrite_query(question: str) -> str:
    """轻量改写：产出**一个**主检索查询串。

    规则（全部可复述）：

    1. 先剔除动作性套话（"请帮我检索一下…"里的"请帮我检索一下"）；
    2. 压缩空白、剥掉首尾虚词与悬挂标点；
    3. **保真校验**：原文中"去套话后仍有内容"的片段，其核心内容必须
       仍有 8 成以上在清洗结果里能找到（:data:`MIN_UNIT_KEEP`）——
       否则说明清洗吃掉了主题，**回退原始问题**；
    4. 结果为空或过短，同样回退原始问题——绝不返回空查询。

    **为什么不再"取最长片段"**
    ------------------------
    旧实现按标点切分后取最长一段。中文长问题里最长的一段常常是
    **没有主题的尾巴**，例如::

        "根据知识库资料，说明中心极限定理（Central Limit Theorem）的
         内容及其在统计推断中的作用。"
        → 旧改写只留 "内容及其在统计推断中的作用。"

    "中心极限定理 / Central Limit Theorem" 整个丢了，第一次检索实际查的是
    "内容…作用"，命中退化为教材前言页。**这是"改变研究对象"**，与
    :data:`_FILLER_PATTERNS` 里"并列多主题不得丢一个"的既有口径同源，因此
    直接取消片段裁剪 —— 查询保留原文**全部实义内容**，只去套话。

    返回的是**单个**查询串而非多个：任务书第五节明确"如果现有混合检索
    接口不支持多查询，不要强行修改底层接口，本阶段先使用单一主查询"。
    ``hybrid_search`` 一次只接受一个 query，所以这里就只产出一个。

    **永远不修改原始问题的语义**：本函数只做"去噪"，不做"替换"。
    调用方拿到的原始问题始终原样保留在 ``RetrievalLedger`` 里。
    """
    original = (question or "").strip()
    if not original:
        return ""

    # 保真校验**在截断之前**用**全量**清洗结果做：若拿截断后的串去比对，
    # 超长问题的尾部片段必然"找不到"，会被误判成"清洗吃掉主题"而回退成
    # 带标点的原始问题（实测：386 字问题被误判并整句回退）。截断只是
    # 长度控制，不属于"是否丢主题"的判据，故必须与校验解耦。
    full = _core(original)
    kept_units = [u for u in _units(original) if len(_core(u)) >= 2]
    if kept_units:
        survived = sum(1 for u in kept_units if _core(u) in full)
        if survived < len(kept_units) * MIN_UNIT_KEEP:
            return original

    # 最终串 = 同一套去噪 + 按片段边界截断（这里重跑一次 ``_core`` 是刻意的：
    # 校验用的必须是**未截断**的全量串，产出用的必须是**已截断**的串，
    # 两者不能合并成一个变量，否则又回到"截断后再校验"的错误顺序）。
    body = _denoise(original)

    # 回退：改写结果太短或为空，说明这次改写没有帮助，直接用原文
    if len(body) < 2:
        return original
    return body


def build_query(question: str) -> tuple[str, list[str]]:
    """产出 ``(主查询, 附带检索词)``。

    主查询用于调用 ``hybrid_search``；附带词是给界面与诊断看的
    "系统打算拿哪几个词去查"，**不额外发起检索**——同一批词已在
    主查询里，再单独查一遍等于重复消耗嵌入额度（任务书第五节明确禁止）。

    主查询来自 :func:`rewrite_query`，其形态是**"原始问题去套话"**而非
    片段摘要：既要清掉没有区分度的动作词，又必须保住研究对象与专业术语。
    """
    main = rewrite_query(question)
    terms: list[str] = []
    for part in _SPLIT_RE.split(main or question):
        token = part.strip().strip(_STOP_HEAD).strip(_STOP_TAIL).strip(_EDGE_TRIM)
        if len(token) >= 2 and token not in terms:
            terms.append(token)
        if len(terms) >= MAX_QUERY_TERMS:
            break
    return main, terms


def query_for_step(desc: str, main_query: str, *, first: bool) -> str:
    """给一个 kb 计划步骤选定检索串（"第二次检索必须有新依据"的落点）。

    - **首个** kb 步骤用调度器改写后的主查询——它比模型写的子任务描述
      干净（不含"检索一下…的相关资料"这类动作词），检索质量更好；
    - **后续** kb 步骤用该步骤自己的描述（经同一套轻量改写）。这样：

      · 模型若只是把同一步写了两遍 → 两个串归一化后相同 → 台账判为复用，
        **不会重复检索**，也不会重复注入上下文；
      · 模型若确实提了另一个主题（"另外查一下氮肥用量对产量的影响"）→
        两串不同 → 允许补充一次（仍受 ``KB_MAX_RETRIEVALS`` 约束）。

    这正是任务书第三节"如果确实需要第二次检索，必须有明确的新问题或
    补充查询依据"的可执行形式：**新依据 = 与已执行查询不同的查询串**，
    由台账统一判定，而不是让每个调用点自己判断。
    """
    if first:
        return main_query
    candidate = rewrite_query(desc or "")
    return candidate or main_query


# ---------------------------------------------------------------- 任务台账

#: 台账中"未真正执行"的两种标记。
#: ``MODE_SKIPPED`` 表示被调度规则拒绝（同查询复用之外的原因，如达次数上限）——
#: 它**必须**与"执行过"区分开，否则拒绝次数会被算进总次数，
#: 结果是"被拒绝一次之后，剩余额度凭空少一次"。
MODE_SKIPPED = "skipped"


@dataclass
class RetrievalRecord:
    """一次检索的完整记录（供状态展示、落库与测试断言）。"""

    query: str                  # 实际用于检索的查询（可能是改写结果）
    original: str               # 用户原始问题（**始终保留**，任务书第三节第 4 条）
    source: str                 # 谁触发的：plan（模型计划）/ auto（调度器补充）
    mode: str = ""              # 七态之一；被拒绝时为 MODE_SKIPPED
    hits: int = 0               # 命中条数
    reused: bool = False        # 本次是否为复用（未真正执行检索）
    error: str = ""             # 失败/拒绝原因

    @property
    def executed(self) -> bool:
        """是否**真正执行**了检索（复用与被拒都不算）。"""
        return not self.reused and self.mode != MODE_SKIPPED

    def to_dict(self) -> dict:
        return {
            "query": self.query, "original": self.original, "source": self.source,
            "mode": self.mode, "hits": self.hits, "reused": self.reused,
            "error": self.error, "executed": self.executed,
        }


@dataclass
class RetrievalLedger:
    """单次 Agent 任务的检索台账：限流 + 同查询复用 + 状态记录。

    为什么要有它
    -----------
    在它出现之前，``agent_core`` 的 kb 分支是"每次调用都真查一遍"：
    模型只要在计划里写两条措辞相近的 kb 步骤，就会检索两次，
    两次观察还会**都被拼进综合上下文**——既浪费一次嵌入调用，
    又让同一批证据在模型眼里出现两遍（可能被误读成"两处独立佐证"）。

    台账把这件事变成显式的：查过什么、查过几次、能不能再查，
    全部记在这里，调用方每步先问它，而不是自己判断。

    - ``records``：按发生顺序的记录（含复用项与被拒项）；
    - ``contexts``：**证据正文**注入过上下文的观察文本。复用项**不**追加，
      这正是"避免检索结果重复注入模型上下文"的落点，也是唯一能被
      "同一批证据出现了几次"直接验证的字段；
    - ``notes``：非证据性的提示文本（复用说明、被拒说明）。它们**要**注入，
      因为模型需要知道"这一步没有新资料、别去找第二批"；但它们不含证据，
      故与 ``contexts`` 分开统计——混在一起会让"是否重复注入证据"无法验证。
    - ``_done``：已完成检索的查询串 → 记录，供同查询命中时复用。
    """

    question: str = ""
    limit: int = DEFAULT_MAX_RETRIEVALS
    records: list[RetrievalRecord] = field(default_factory=list)
    contexts: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    _done: dict[str, RetrievalRecord] = field(default_factory=dict)

    # ---- 查询归一化：判"是不是同一个查询"的依据 ----
    @staticmethod
    def normalize(query: str) -> str:
        """归一化查询串，用于同查询判定。

        只做大小写折叠 + 压缩空白 + 去首尾标点。**刻意不做**分词或
        同义归并——那会让"秸秆降解菌"和"秸秆降解"被当成同一个查询，
        而它们实际会检出不同结果，误判成复用就是漏检。
        宁可多查一次，也不要把不同的查询合并。
        """
        text = (query or "").strip().lower()
        text = re.sub(r"\s+", "", text)
        return text.strip("，。、；：！？,.!?;:")

    @property
    def count(self) -> int:
        """已**真正执行**的检索次数（复用与被拒都不计入）。"""
        return sum(1 for r in self.records if r.executed)

    @property
    def exhausted(self) -> bool:
        """是否已达本次任务的检索次数上限。"""
        return self.count >= self.limit

    @property
    def executed(self) -> bool:
        """本次任务是否至少检索过一次（含复用）。"""
        return bool(self.records)

    def find(self, query: str) -> RetrievalRecord | None:
        """查找已执行过的同查询记录（同查询判定见 :meth:`normalize`）。"""
        return self._done.get(self.normalize(query))

    def can_retrieve(self, query: str) -> tuple[bool, str]:
        """能否对 ``query`` 执行一次**新**检索，返回 ``(可否, 原因)``。

        三种拒绝理由，都对应一个明确的使用者可见解释：

        - 同查询已查过 → 复用，不再消耗次数；
        - 已达上限 → 拒绝，并说明上限值；
        - 其余 → 允许。
        """
        if self.find(query) is not None:
            return False, "相同查询已执行过，直接复用已有结果（不重复检索）"
        if self.exhausted:
            return False, f"本次任务检索次数已达上限（{self.limit} 次）"
        return True, ""

    def record(self, rec: RetrievalRecord, observation: str | None = None) -> None:
        """登记一次检索。``observation`` 只在**真正执行**时作为证据追加。

        三种登记的语义不同，必须分开处理：

        - **真正执行过**：证据观察进 ``contexts``（供"是否重复注入"验证）、
          进 ``_done``（供同查询复用）、计入次数；
        - **复用**：留痕但不计数、**不重复注入证据正文**——它已经有证据了。
          复用说明（"没有新资料、别去找第二批"）是必要的提示，故单独进
          ``notes``，与证据正文分开，避免污染"证据注入了几次"的统计；
        - **被拒绝**（``MODE_SKIPPED``）：留痕、不计数、说明进 ``notes``，
          且**不进 ``_done``**——它压根没查过，若进了 ``_done``，下次同查询
          会被判成"可复用"，复用一个从未执行过的查询，等于伪造结果。
        """
        self.records.append(rec)
        if rec.reused:
            if observation:
                self.notes.append(observation)
            return
        if rec.mode == MODE_SKIPPED:
            if observation:
                self.notes.append(observation)
            return
        self._done[self.normalize(rec.query)] = rec
        if observation:
            self.contexts.append(observation)

    def status(self) -> dict[str, Any]:
        """本次任务的检索摘要（供界面显示与落库）。

        ``called`` 区分三种情况，**这是界面正确措辞的关键**：

        - ``False``：根本没调用知识库 → 界面应显示"未调用知识库"，
          **不能**显示"检索失败"（那是两件完全不同的事）；
        - ``True`` 且 ``ok``：正常返回（可能无命中，但链路是通的）；
        - ``True`` 且非 ``ok``：检索失败。
        """
        executed = [r for r in self.records if r.executed]
        last_exec = executed[-1] if executed else None
        last = self.records[-1] if self.records else None
        failed = [r for r in executed if r.mode == "failed"]
        # 命中数取"最近一次真正执行"的结果：复用项与拒绝项都不是新事实。
        hits = last_exec.hits if last_exec else 0
        mode = last_exec.mode if last_exec else ""
        return {
            "called": bool(executed),
            "retrievals": self.count,
            "limit": self.limit,
            "reused": sum(1 for r in self.records if r.reused),
            "skipped": sum(1 for r in self.records if r.mode == MODE_SKIPPED),
            "hits": hits,
            "mode": mode,
            # 证据正文注入过几次、非证据提示有几条。分开统计是刻意的：
            # "避免重复注入"只能靠前者验证，后者多一些不代表问题。
            "contexts": len(self.contexts),
            "notes": len(self.notes),
            "last_query": last.query if last else "",
            "original": self.question,
            "ok": bool(executed) and not failed,
            "failed": bool(failed),
            "records": [r.to_dict() for r in self.records],
        }
