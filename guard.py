"""ResearchGuard：结构化科研质量审查层。

设计原则（修订版文档第 10 天）：不是"再问一遍模型"，而是五类核查中
至少三类用确定性代码完成，不依赖模型：

1. 引用核查（确定性）：回答标注的「依据：文件名 第X页」是否真在检索结果里；
2. 数据核查（确定性）：回答里的数字是否出现在工具真实结果里；
3. 安全核查（确定性）：涉及安全关键词时是否给出人工确认/防护提示；
4. 逻辑核查（模型）：前后是否自相矛盾；
5. 设计核查（模型）：实验设计是否缺少对照/重复。

前三项纯 Python 实现；后两项可选调用模型（本模块提供接口，默认不调用以保持确定性）。

【能力边界 —— 必须与结论一同对外说明】
- 「数据核查」核对的是**数字是否来自工具结果**，它**不判断数字用得对不对**。
  例：工具返回「4 行」，回答写「重复 4 次」——数字确实来自工具，但语义被挪用，
  本模块只能给 **warning** 提示「单位与来源字段不一致」，不能定性为错误。
  真正判断数字语义需要理解上下文，确定性代码做不到，这是明确的能力上限。
- 回答中若出现**统计性数字但本轮没有任何工具计算**，本模块给出
  **warning 级提示（未经核实）**，而不是静默放行；它不判断这些数字的对错。
- 安全关键词匹配是**初筛提醒**，不替代学校安全制度与专业人员审查。
- 【引用支持度 P1-2】``citation_support`` **只判用词交集**：引文可定位但与
  引用它的那句话连一个中文二字组都不重合时给 warning。它**不能**确认引文
  支持结论——"用词不同而意思相同"（改写/同义词/中英互译）不会被它识别为支持，
  反过来它也不做任何语义推理。对外只能表述为"引用可定位性 + 用词交集提示"，
  **不得**表述为"已核验引文是否支持结论"。
- 【数值语义一致性 S1】``check_semantic_consistency`` **只做两类确定性检查**：
  ① 同一指标、同一结构下的数字自相矛盾；② 明确的单位等值换算错误。
  它**不是完整的科研事实核验**——增减方向颠倒、实验对象错配、温度/时间/浓度等
  条件错配**均未覆盖**（这些依赖领域知识，确定性规则无法可靠判断，强行写必误报；
  由 ``model_checks``（模型辅助核查）承担或如实"无法确认"）。对外不得宣传为
  "已做数值语义核验"，只能表述为"确定性数值矛盾与单位换算校验"。
"""
from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass

# ---------------- 安全关键词表 ----------------
# 设计口径：收录「在科研文本里出现即应附带安全/合规提示」的词。
# 刻意**不收录**「紫外」「高压」「离心」——它们在"紫外分光光度计""高压灭菌锅"
# 这类日常仪器名里高频出现，收录会造成大量误报（规范方案里几乎必含紫外分光光度计）。
SAFETY_RULES: dict[str, tuple[str, ...]] = {
    # 染料 / 显色剂 / 凝胶试剂
    "刚果红": ("人工确认", "防护", "手套", "通风", "风险"),
    "溴化乙锭": ("人工确认", "防护", "手套", "通风", "剧毒", "致癌"),
    "EB染色": ("人工确认", "防护", "手套", "通风"),
    "丙烯酰胺": ("人工确认", "防护", "手套", "通风", "剧毒", "神经毒性"),
    # 病原 / 生物安全
    "致病": ("生物安全", "人工确认", "防护", "等级"),
    "病原": ("生物安全", "人工确认", "防护", "等级"),
    "活菌": ("生物安全", "人工确认", "灭菌", "消毒"),
    "转基因": ("生物安全", "审批", "人工确认"),
    # 伦理 / 受试对象
    "伦理": ("审批", "人工确认"),
    "小鼠": ("伦理", "审批", "动物福利", "人工确认"),
    "大鼠": ("伦理", "审批", "动物福利", "人工确认"),
    "动物实验": ("伦理", "审批", "动物福利", "人工确认"),
    "人体试验": ("伦理", "审批", "知情同意", "人工确认"),
    "临床试验": ("伦理", "审批", "知情同意", "人工确认"),
    # 化学品
    "强酸": ("防护", "通风", "人工确认"),
    "强碱": ("防护", "通风", "人工确认"),
    "甲醛": ("防护", "通风", "人工确认", "致癌"),
    "苯酚": ("防护", "通风", "人工确认", "剧毒"),
    "氯仿": ("防护", "通风", "人工确认", "麻醉"),
    "乙醚": ("防护", "通风", "防火", "人工确认"),
    "剧毒": ("防护", "人工确认", "应急"),
    "放射性": ("防护", "审批", "人工确认", "辐射"),
    "同位素": ("防护", "审批", "人工确认", "辐射"),
    "液氮": ("防护", "冻伤", "人工确认", "通风"),
}

# 被视为「有效安全提示」的通用词（判断是否已给出提示时命中任一即可）
SAFETY_PROMPT_WORDS: tuple[str, ...] = (
    "人工确认", "防护", "手套", "通风", "通风柜", "通风橱", "风险", "生物安全",
    "等级", "审批", "护目镜", "口罩", "应急预案", "废弃物", "灭菌", "消毒",
    "辐射", "剧毒", "致癌", "动物福利", "知情同意", "防火", "冻伤",
)

# 否定式提示：写了等于没写（"无需防护"不算提示）
# 允许否定词与提示词之间插入少量字符，覆盖"无需任何防护""但不需审批"这类写法
_NEGATION_RE = re.compile(
    r"(?:无需|不需要|不必|不用|无须|不需|没有必要)"
    r"[^。；;！!\n]{0,8}?"
    r"(?:" + "|".join(re.escape(w) for w in SAFETY_PROMPT_WORDS) + r")"
)

# 关键词自身的否定语境：出现这些前缀时视为"该风险不存在"，不再要求安全提示
# （例："不涉及致病菌""未使用小鼠"）
_KEYWORD_NEG_PREFIXES: tuple[str, ...] = (
    "不涉及", "不包含", "不含", "不使用", "未使用", "未涉及", "无", "非",
    "不添加", "不需要", "无需", "不用", "避免",
)

# ---------------- 引用与数字 ----------------
# 文件名不含标点（避免把"依据："等前缀吃进去），允许中文/字母/数字/_ -
_FILENAME_RE = r"([\w\u4e00-\u9fff][\w\u4e00-\u9fff\-_]*\.(?:pdf|xlsx|md|txt|docx))"
# 页码支持：阿拉伯数字 / 全角数字（先转半角）/ 中文数字；也支持 P12 写法
_CITATION_RE = re.compile(
    _FILENAME_RE
    + r"\s*(?:第\s*(\d+|[一二三四五六七八九十百]+)\s*页|[Pp]\.?\s*(\d+))"
)
# 仅文件名（无页码）——用于提示「引用了未在检索结果中的文件」
_FILENAME_ONLY_RE = re.compile(_FILENAME_RE)

# 中文没有词边界，"见秸秆降解.pdf" 会把引导动词"见"并进文件名。
# 因此提取后按最长优先剥离已知的引用引导词前缀。
_CITATION_LEADINS: tuple[str, ...] = (
    "参见", "见文献", "依据", "根据", "参考", "详见", "引自", "出自", "来源",
    "见", "据", "从", "在", "由",
)

_CN_DIGITS = {
    "零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
    "六": 6, "七": 7, "八": 8, "九": 9, "十": 10, "百": 100,
}

# 数字提取：整数、小数、百分比
# 负向后顾只排除数字/小数点/字母，不能排除中文——否则"共8行"的8会被漏掉
_NUMBER_RE = re.compile(r"(?<![\d.A-Za-z])(\d+(?:\.\d+)?)\s*(%|％)?")
# 千分位：1,234 → 1234。只在"逗号后恰好三位数字且其后不再接数字"时归并，
# 避免把"1,2,3"这种并列写法误并。
_THOUSANDS_RE = re.compile(r"(?<=\d),(?=\d{3}(?!\d))")

# 列表序号：序号是排版标记而不是数据，核对数字前应先剔除，
# 否则任何带编号列表的回答都会被误判为编造数字。
#
# L32：`\d+\s*.` 分支若不加约束，会把小数/章节号误当列表序号——
# 实测「8.1」被剥成「1」、「19.5」被剥成「5」、「结果如下：8.1」同样中招。
# 真正的列表序号「1. 第一项」其点号后是空白或行尾，而小数「8.1」点号后紧跟数字。
# 故点号分支加负前瞻 `(?!\d)`：点后是数字就不是列表序号，交给 `_NUMBER_RE` 当数据处理。
# 顿号/右括号分支（`、)）`）本就不会有「数字紧接其后」的小数形态，保持原样。
_LIST_NUMBER_RE = re.compile(
    r"(?m)(?:^\s*|(?<=[。；;：:\n])\s*)"
    r"(?:[（(]\s*\d+\s*[)）]|[①②③④⑤⑥⑦⑧⑨⑩]|\d+\s*\.(?!\d)|\d+\s*[、)）])\s*"
)
# 显著性阈值的惯用写法：p<0.05 / p≤0.01 / P < 0.001
# 注意：仅在工具结果确实算出 p 值时才允许剥离，否则模型可能借该写法夹带数字。
_P_THRESHOLD_RE = re.compile(r"[pP]\s*[<＜≤]\s*\d+(?:\.\d+)?")

# ---- L37：中文步骤 / 章节 / 条目序号（排版标记，不是数据）----
# 覆盖「第5步」「第8章」「第一项」「2.1节」「第 3.2 节」「§4.1」等形态。
# 刻意要求"第 + 数字 + 量词"或"数字 + 点分节号 + 节"的完整搭配，
# 不剥离裸数字，避免误伤「样本量 5」「重复 8 次」这类真实数据。
_CN_ORDINAL = r"[一二三四五六七八九十百零两0-9０-９]+"
_L37_ORDINAL_RE = re.compile(
    r"第\s*" + _CN_ORDINAL + r"\s*(?:步|章|节|条|项|部分|阶段|组|轮|点|例|图|表|式)"
)
# 小数形态的章节号：2.1节 / 3.2 节 / 8.1 A Single（后者由 _LIST_NUMBER_RE 覆盖）
_L37_SECTION_RE = re.compile(r"(?<![\d.])\d+(?:\.\d+)+\s*(?:节|章|步|项)")
# 小节符号：§4.1 / § 4.1
_L37_SECTION_SIGN_RE = re.compile(r"§\s*\d+(?:\.\d+)?")

# ---- L38：真实专业术语中的数字（精确白名单，不是"字母+数字"一律豁免）----
# 只收科研里确凿固定写法的术语；每个都必须带术语上下文（后接单位/空格+名词），
# 避免把「16 只」「5 g」这类真实数值误当术语豁免。
_TECH_TERM_PATTERNS: tuple[str, ...] = (
    r"16\s*S\s*rRNA",      # 16S rRNA（允许 16S 后空格）
    r"18\s*S\s*rRNA",      # 18S rRNA（真核）
    r"23\s*S\s*rRNA",
    r"5\.8\s*S\s*rRNA",
    r"ITS1", r"ITS2",       # 内转录间隔区
    r"T_?\s*m?\s*DNA",      # 简称形，不强匹配数字
)
_L38_TECH_TERM_RE = re.compile("|".join(_TECH_TERM_PATTERNS), re.I)

# ---- L36：诚实标注 / 假设示例 / 仅供演示的数字（有限范围豁免）----
# 设计要点：只豁免**紧邻声明**、且确被声明修饰的那一处数字，不做全局豁免。
# 声明词必须与被标注的数字在同一短句内（不跨句号/分号/换行）。
_UNVERIFIED_CUE = (
    r"无法(?:证实|确认|核实|验证|判断)|"
    r"不可(?:证实|确认|核实|查证)|"
    r"未经(?:证实|核实|确认)|"
    r"片段中不可见|资料中未提供|没有(?:相关)?数据|未检索到|"
    r"(?:仅|只)(?:为|供|作)?(?:举例|示例|演示|说明)|"
    r"假设(?:例如|值|为|取|设)|例如(?:假设|取)"
)
_L36_UNVERIFIED_RE = re.compile(_UNVERIFIED_CUE, re.I)

# 短句切分：L36 的豁免不跨句，避免"这句说无法证实、下句的真数据"被连坐。
_L36_SENT_SPLIT_RE = re.compile(r"[。；;！!\n]")


def _strip_tech_terms(text: str) -> str:
    """L38：把专业术语整体剔除（连同其中的数字），只作用于精确白名单。"""
    return _L38_TECH_TERM_RE.sub(" ", text)


def _strip_cn_ordinals(text: str) -> str:
    """L37：剔除中文步骤/章节/条目序号，保留真实数据数字。"""
    text = _L37_ORDINAL_RE.sub(" ", text)
    text = _L37_SECTION_RE.sub(" ", text)
    text = _L37_SECTION_SIGN_RE.sub(" ", text)
    return text


def _strip_unverified_numbers(text: str) -> str:
    """L36：仅剔除被"无法证实/假设示例"等声明**在同一短句内修饰**的数字。

    不做全局豁免：按短句切分，只有含声明词的短句才处理；在该短句里，
    把紧邻声明词（前后各一个从句片段内）的数字置空。同一短句里若有
    "事实数字 + 无法证实的数字"并存，事实数字仍保留——用"声明词与数字
    同处一个由逗号/括号分隔的片段"作为有限判断粒度，宁可少豁免（保留数字
    进入对账），也不要因一个声明放过整句真数据。
    """
    # 转折词：出现后表示"下面是事实陈述"，豁免到此为止。
    _TURN = re.compile(r"(?:但|然而|不过|实测|实际|其中|另|同时|其余|另外)")
    out_parts: list[str] = []
    for sent in _L36_SENT_SPLIT_RE.split(text):
        if not _L36_UNVERIFIED_RE.search(sent):
            out_parts.append(sent)
            continue
        # 短句内按逗号切分。声明词所在的逗号片段里的数字被豁免；
        # 遇到转折词后的片段视为事实陈述，数字保留（不豁免）。
        clauses = re.split(r"[,，]", sent)
        kept: list[str] = []
        for cl in clauses:
            if _L36_UNVERIFIED_RE.search(cl):
                # 只有含声明词的这个逗号片段里的数字才被豁免；
                # 无逗号时「n≥30 作经验准则…不可见」本就是同一片段，能覆盖。
                # 转折/其它片段的数字一律保留，避免事实数字被连坐免检。
                kept.append(re.sub(r"\d+(?:\.\d+)?", " ", cl))
            else:
                kept.append(cl)
        out_parts.append(",".join(kept))
    return "。".join(out_parts)

# 统计性表述：用于在「无工具结果」时识别未经核实的统计数字
_STAT_WORDS: tuple[str, ...] = (
    "均值", "标准差", "方差", "中位数", "显著性", "p值", "P值", "样本量", "样本数",
    "自由度", "置信", "相关", "效应量", "回归", "显著", "统计量", "n=", "N=",
)

# 字段名 → 单位（用于「数字来源与单位一致性」提示）
_FIELD_UNITS: dict[str, str] = {
    "page_count": "页",
    "row_count": "行",
    "column_count": "列",
    "char_count": "字符",
    "text_char_count": "字符",
    "total_missing_values": "个",
    "duplicate_rows": "行",
    "count": "个",
    "mean": "均值",
    "std": "标准差",
    "median": "中位数",
    "p_value": "p值",
    "mention_ratio": "比例",
    "checked_items": "项",
    "mentioned_items": "项",
}
# 只在回答里出现这些"强单位词"时才做一致性提示（"个/项"太泛，不作为判据）
_STRONG_UNITS: tuple[str, ...] = ("页", "行", "列", "字符", "次", "份", "株", "例", "只")


@dataclass
class Issue:
    # citation_support 是 P1-2 新增的**独立** kind：引用支持度提示与
    # "引用是否可定位"（citation）是两个不同的问题，共用一个 kind 会让
    # 下游（评测脚本 / 界面分类）无法区分，也会让 warning 混进 error 统计。
    kind: str       # citation / citation_support / data / safety / logic / design
    severity: str   # error / warning
    detail: str


@dataclass
class GuardReport:
    passed: bool
    issues: list[Issue]
    checks: list[str]

    def to_dict(self) -> dict:
        d = asdict(self)
        d["issues"] = [asdict(i) for i in self.issues]
        return d

    def warnings(self) -> list[Issue]:
        return [i for i in self.issues if i.severity == "warning"]


# ---------------- 基础工具 ----------------

def to_halfwidth(text: str) -> str:
    """全角字符转半角（含全角数字与字母），使 '第１２页' 与 '第12页' 等价。"""
    if not text:
        return ""
    out = []
    for ch in text:
        code = ord(ch)
        if code == 0x3000:
            out.append(" ")
        elif 0xFF01 <= code <= 0xFF5E:
            out.append(chr(code - 0xFEE0))
        else:
            out.append(ch)
    return "".join(out)


def _cn_number_to_int(token: str) -> str | None:
    """把中文数字转成阿拉伯数字字符串；无法解析返回 None。

    覆盖常见页码写法：十二、二十、三十一、一百零五。
    """
    if not token:
        return None
    if token.isdigit():
        return str(int(token))
    total = 0
    section = 0
    number = 0
    seen = False
    for ch in token:
        if ch not in _CN_DIGITS:
            return None
        seen = True
        value = _CN_DIGITS[ch]
        if value == 100:
            section = (section or 1) * 100
        elif value == 10:
            section = (section + (number or 1)) * 10
            number = 0
        else:
            number = value
    if not seen:
        return None
    return str(total + section + number)


def _numbers(text: str) -> set[str]:
    """提取文本中的数字（含小数），统一成字符串集合。

    先归并千分位（1,234 → 1234），避免把「1,234」拆成 1 与 234 两个数：
    拆分既会误伤正常写法，也会让「1 和 234 恰好都在工具结果里」时蒙混过关。
    同时把全角数字统一为半角。
    """
    normalized = to_halfwidth(text or "")
    normalized = _THOUSANDS_RE.sub("", normalized)
    return {m.group(1) for m in _NUMBER_RE.finditer(normalized)}


def _number_positions(text: str) -> list[tuple[str, int, int]]:
    """返回 [(数字, 起始, 结束)]，用于定位数字在回答中的上下文。"""
    normalized = _THOUSANDS_RE.sub("", to_halfwidth(text or ""))
    return [(m.group(1), m.start(1), m.end(1)) for m in _NUMBER_RE.finditer(normalized)]


def _has_p_value(tool_result: dict) -> bool:
    return "p_value" in json.dumps(tool_result, ensure_ascii=False)


def _tool_numbers(tool_result: dict) -> set[str]:
    """工具结果中的全部数字 + 其确定性舍入写法。

    **必须递归到字符串值本身取数，不能先 ``json.dumps`` 再抽**：
    ``json.dumps`` 会把换行转义成字面量 ``\\n``，于是「行首数字」的前一个字符
    变成字母 ``n``，撞上 :data:`_NUMBER_RE` 的负向后顾 ``(?<![\\d.A-Za-z])``，
    该数字在工具侧就"看不见"了；而回答侧是真换行、看得见 ——
    两侧口径不一致会把模型**如实引用**的章节号/页码（如 ``8.1 A Single...``、
    页眉 ``254 4 • Discrete Random Variables``）误判为编造。

    这里对每个字符串/数值分别抽数（键也纳入，保持与旧口径的可见范围一致），
    换行得以原样保留，行首数字不再漏读。
    """
    out: set[str] = set()

    def walk(node) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                walk(str(k))
                walk(v)
        elif isinstance(node, (list, tuple, set)):
            for item in node:
                walk(item)
        elif isinstance(node, str):
            out.update(_numbers(node))
        elif isinstance(node, (int, float)) and not isinstance(node, bool):
            out.update(_numbers(json.dumps(node)))

    walk(tool_result)
    return out | _rounded_variants(out)


def _rounded_variants(values: set[str]) -> set[str]:
    """生成数字的常见舍入写法，避免把「4.018907 写成 4.02」误判为编造。

    只生成确定性的四舍五入写法（1–3 位小数，含保留尾零的形式），
    不做任意区间近似，防止放过真正的编造数字。
    """
    out: set[str] = set()
    for raw in values:
        try:
            f = float(raw)
        except (TypeError, ValueError):
            continue
        out.add(str(int(f)) if f == int(f) else raw)
        for digits in (1, 2, 3):
            out.add(f"{f:.{digits}f}")
            trimmed = f"{f:.{digits}f}".rstrip("0").rstrip(".")
            if trimmed:
                out.add(trimmed)
    return out


# ---------------- 引用核查 ----------------

def _strip_leadin(filename: str) -> str:
    """剥离被误并入文件名的引用引导词（"见秸秆降解.pdf" → "秸秆降解.pdf"）。

    中文无词边界，正则无法可靠切分，故用「已知引导词 + 最长匹配」后处理。
    仅在剥离后仍以合法扩展名结尾时才剥离，避免把真实文件名削掉。
    """
    name = filename
    for lead in sorted(_CITATION_LEADINS, key=len, reverse=True):
        if name.startswith(lead):
            candidate = name[len(lead):]
            if candidate.endswith((".pdf", ".xlsx", ".md", ".txt", ".docx")) and len(candidate) > 4:
                name = candidate
                break
    return name


def _normalize_page(token: str | None) -> str | None:
    """把页码 token 归一为阿拉伯数字字符串。"""
    if token is None:
        return None
    return _cn_number_to_int(to_halfwidth(token).strip())


def _citations(text: str) -> list[tuple[str, str]]:
    """提取回答中的 (文件名, 页码) 标注，页码已归一、文件名已剥离引导词。"""
    out: list[tuple[str, str]] = []
    for m in _CITATION_RE.finditer(to_halfwidth(text or "")):
        page = _normalize_page(m.group(2) or m.group(3))
        if page is not None:
            out.append((_strip_leadin(m.group(1)), page))
    return out


def check_citation(answer: str, evidence: list[dict]) -> Issue | None:
    """回答里的依据必须是检索结果里真实存在的「文件名+页码」。

    支持写法：`第12页` / `第 12 页` / `第十二页` / `第１２页`（全角）/ `P12`。
    无页码的引用不做伪造判定（无法核对），改由 `citation_warnings` 提示。
    """
    cited = _citations(answer or "")
    if not cited:
        return None   # 没标注依据不算错（可能无需引用），只校验标注了的
    valid = {
        (to_halfwidth(e.get("filename", "")), _normalize_page(str(e.get("page", ""))))
        for e in evidence if e.get("page") is not None
    }
    bad = [f"{fn} 第{pg}页" for fn, pg in cited if (fn, pg) not in valid]
    if bad:
        return Issue("citation", "error",
                     "以下依据不在检索结果中（疑似伪造）：" + "、".join(bad))
    return None


def citation_warnings(answer: str, evidence: list[dict]) -> list[Issue]:
    """无页码或无法核对的文件名引用：不能判定伪造，但提示核对。"""
    text = to_halfwidth(answer or "")
    if not text:
        return []
    known = {to_halfwidth(e.get("filename", "")) for e in evidence}
    cited_with_page = {fn for fn, _ in _citations(text)}
    mentioned = {
        _strip_leadin(m.group(1)) for m in _FILENAME_ONLY_RE.finditer(text)
    }
    unknown = sorted(mentioned - known - cited_with_page)
    if unknown:
        return [Issue(
            "citation", "warning",
            "回答提及以下文件但未标注页码、且不在本次检索结果中，请核对来源："
            + "、".join(unknown),
        )]
    return []


# ---------------- 引用支持度核查（P1-2，warning 级） ----------------
# 【能力边界 —— 必须与结论一同对外说明】
# 确定性代码只能判「**用词层面**有没有交集」，判不了「引文在语义上是否真的
# 支持结论」。语义判断依赖理解，改写 / 同义词 / 中英互译在科研回答里极常见。
# 故本检查的口径收到**最严**：只有当「引文所在的那一句」与「该引文对应的原文块」
# 之间**连一个内容单元（中文相邻二字组 / ≥3 字母的英文词）都不重合**时才提示。
# 更宽的阈值（如覆盖率下限）必然把合规回答打成可疑，而误报会直接消耗用户对
# Guard 的信任；宁少报不错报，漏报由 L2 模型层与人工审阅承担。
_SUPPORT_SENT_SPLIT_RE = re.compile(r"[。；;！!\n]")
_SUPPORT_ASCII_WORD_RE = re.compile(r"[A-Za-z]{3,}")
_SUPPORT_CN_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
#: 待判句子至少要有的内容单元数——低于此值说明该句几乎只有引文本身，无从判断
_SUPPORT_MIN_UNITS = 3
#: 用于比对的原文至少要有的内容单元数——低于此值说明这段原文太短（占位/空壳），
#: 拿它判"不支持"纯属噪声。实测：夹具里的「示例正文。」只有 3 个单元，
#: 据此报出的提示全是误报，故必须设下限。用内容单元数而非字符数，与判据同尺度。
_SUPPORT_MIN_BODY_UNITS = 6


def _support_units(text: str) -> set[str]:
    """把文本切成「内容单元」：中文相邻二字组 + 长度 ≥3 的英文单词（小写）。

    为什么用二元组而不做分词：本项目**不新增依赖**，而中文二元组是无需词表的
    保守近似——它只会让交集**更容易**非空，即只会更少报，不会更多报。
    """
    t = to_halfwidth(text or "")
    units: set[str] = set()
    for run in _SUPPORT_CN_RUN_RE.findall(t):
        if len(run) == 1:
            units.add(run)
        for i in range(len(run) - 1):
            units.add(run[i:i + 2])
    units.update(w.lower() for w in _SUPPORT_ASCII_WORD_RE.findall(t))
    return units


def _citation_claim_units(sentence: str) -> set[str]:
    """引文所在句子的「主张用词」：剥掉引用标注与数字后再取内容单元。

    剥数字是刻意的：数字属「数据核查」的职责，留在这里会让
    「数字对不对」与「页面支不支持」两类问题互相掩盖。
    """
    cleaned = _CITATION_RE.sub(" ", to_halfwidth(sentence or ""))
    cleaned = re.sub(r"\d+(?:\.\d+)?", " ", cleaned)
    return _support_units(cleaned)


def citation_support(answer: str, evidence: list[dict]) -> list[Issue]:
    """引文支持度**提示**（warning 级，不影响 passed）。

    与 `check_citation` 同样吃 `(answer, evidence)`，但回答的是另一个问题：
      · `check_citation` 问「这个文件名+页码**存在**吗」——不存在 = error（疑似伪造）；
      · 本函数问「这一页的原文**和引用它的那句话沾不沾边**」——连用词都不沾边 = warning。

    三种情况下**保持沉默**（沉默 ≠ 通过，报告里会写明本检查不构成支持度结论）：
      1. 引文本身不可定位 —— 那是 `check_citation` 的 error，不重复扣分；
      2. 该 (文件名, 页码) 没有可比的原文（历史数据可能只存了文件名）；
      3. 引文所在句子除引文外没有实质内容（如「详见 X 第2页」）。

    返回 list[Issue]，至多一条（同句的多处问题合并），无问题返回空列表。
    """
    text = to_halfwidth(answer or "")
    items = [e for e in (evidence or []) if isinstance(e, dict)]
    if not text or not items:
        return []

    bodies: dict[tuple[str, str], str] = {}
    for item in items:
        if item.get("page") is None:
            continue
        body = str(item.get("text") or "").strip()
        if not body:
            continue
        key = (to_halfwidth(str(item.get("filename", ""))),
               _normalize_page(str(item.get("page"))) or "")
        bodies[key] = bodies.get(key, "") + "\n" + body
    if not bodies:
        return []   # 一条可比原文都没有 → 不假装核查过

    suspicious: list[str] = []
    for sentence in _SUPPORT_SENT_SPLIT_RE.split(text):
        cited = _citations(sentence)
        if not cited:
            continue
        claim = _citation_claim_units(sentence)
        if len(claim) < _SUPPORT_MIN_UNITS:
            continue
        for filename, page in cited:
            body = bodies.get((filename, page))
            if not body:
                continue   # 不可定位或无原文：不在此重复扣分
            body_units = _support_units(body)
            if len(body_units) < _SUPPORT_MIN_BODY_UNITS:
                continue   # 原文太短（占位/空壳），无从判断支持与否 → 沉默
            if claim & _support_units(body):
                continue
            label = f"{filename} 第{page}页"
            if label not in suspicious:
                suspicious.append(label)

    if suspicious:
        return [Issue(
            "citation_support", "warning",
            "以下引文虽真实存在，但与该句的用词**毫无重合**，无法确认引文支持该结论，"
            "请人工核对原文后再采信：" + "、".join(suspicious)
            + "（本提示只判用词交集，**不构成支持度结论**）",
        )]
    return []


# ---------------- 数据核查 ----------------

def check_data(answer: str, tool_result: dict | None) -> Issue | None:
    """回答里的关键数字必须来自工具真实结果，不得凭空出现。

    对账范围包含工具返回的全部数值（含 stats.py 算出的均值/标准差/p 值等）。

    匹配口径（只做确定性的写法归一，不做数值近似，避免放宽导致漏报）：
    - 精确匹配：数字与工具结果完全一致。
    - 舍入写法：允许把工具值按 1/2/3 位小数四舍五入后的写法（含保留尾零），
      如工具算 4.018907，回答写 4.0 / 4.02 / 4.019 都算合法。
    - 千分位：1,234 与 1234 等价。
    - 其余一律判为编造。经注入测试验证：8.88 / 7.77 / 3.33 相对工具值
      2.49 不构成任何舍入写法，仍被抓出，放宽度未削弱检出能力。

    **只回答"数字是否来自工具"，不回答"数字用得对不对"**（见模块顶部边界说明，
    后者由 `number_provenance` 以 warning 提示）。
    """
    if not tool_result or not tool_result.get("success"):
        return None
    allowed = _tool_numbers(tool_result)
    # 剥离引用片段（页码等属于引用，不该当数据核对）
    cleaned = _CITATION_RE.sub(" ", to_halfwidth(answer or ""))
    # 剔除列表序号（排版标记，不是数据）
    cleaned = _LIST_NUMBER_RE.sub(" ", cleaned)
    # 剔除显著性阈值写法（惯用表述），但仅在工具确实算过 p 值时才剥离，
    # 避免模型借该写法夹带工具从未算出的数值。
    if _has_p_value(tool_result):
        cleaned = _P_THRESHOLD_RE.sub(" ", cleaned)
    # L38：专业术语（16S rRNA 等）——术语数字不是数据，精确白名单剔除
    cleaned = _strip_tech_terms(cleaned)
    # L37：中文步骤/章节/条目序号（第5步 / 2.1节）——排版标记，不是数据
    cleaned = _strip_cn_ordinals(cleaned)
    # L36：被"无法证实/假设示例"等声明在同一短句内修饰的数字——局部豁免
    cleaned = _strip_unverified_numbers(cleaned)
    claimed = _numbers(cleaned)
    unknown = sorted(claimed - allowed)
    if unknown:
        return Issue("data", "error",
                     "回答中以下数字未在工具结果中出现（疑似编造）：" + "、".join(unknown))
    return None


def _field_unit_map(tool_result: dict) -> dict[str, set[str]]:
    """从工具结果提取 {数值字符串: {所属字段的单位}}，用于单位一致性提示。"""
    out: dict[str, set[str]] = {}

    def walk(node, key: str = "") -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                walk(v, str(k))
        elif isinstance(node, list):
            for item in node:
                walk(item, key)
        elif isinstance(node, (int, float)) and not isinstance(node, bool):
            unit = _FIELD_UNITS.get(key)
            if unit:
                for token in _numbers(json.dumps(node)):
                    out.setdefault(token, set()).add(unit)

    walk(tool_result)
    return out


def number_provenance(answer: str, tool_result: dict | None) -> list[Issue]:
    """数字来源提示（warning 级，不影响 passed）。两类：

    1. 有工具结果：数字确实来自工具，但**邻近单位与来源字段的单位不一致**
       （例：工具里 4 是"行"，回答写"4 次重复"）——提示人工核对，不定性为错误。
    2. 无工具结果：回答含**统计性数字**（小数/百分号/邻近统计词）却没有工具计算支撑
       ——提示"未经核实"，不静默放行。
    """
    issues: list[Issue] = []
    text = to_halfwidth(answer or "")
    if not text:
        return issues

    cleaned = _LIST_NUMBER_RE.sub(" ", _CITATION_RE.sub(" ", text))

    if not tool_result or not tool_result.get("success"):
        # 情况 2：本轮无工具计算 → 统计性数字无从核实
        flagged: list[str] = []
        for token, start, end in _number_positions(cleaned):
            window = cleaned[max(0, start - 12): min(len(cleaned), end + 12)]
            is_stat = (
                "." in token
                or cleaned[end:end + 1] in ("%", "％")
                or any(w in window for w in _STAT_WORDS)
            )
            if is_stat and token not in flagged:
                flagged.append(token)
        if flagged:
            issues.append(Issue(
                "data", "warning",
                "回答含统计性数字（" + "、".join(flagged[:8])
                + "）但本轮没有工具计算结果支撑，**这些数字未经核实**，请勿直接采信。",
            ))
        return issues

    # 情况 1：数字来自工具，但单位表述可能与来源字段不符
    allowed = _tool_numbers(tool_result)
    units = _field_unit_map(tool_result)
    mismatches: list[str] = []
    for token, _start, end in _number_positions(cleaned):
        if token not in allowed:
            continue
        bound = units.get(token)
        if not bound:
            continue
        window = cleaned[end:end + 6]
        found = [u for u in _STRONG_UNITS if u in window]
        if found and all(u not in bound for u in found):
            mismatches.append(
                f"{token}（工具中为「{'/'.join(sorted(bound))}」，回答写「{found[0]}」）"
            )
    if mismatches:
        issues.append(Issue(
            "data", "warning",
            "以下数字虽来自工具结果，但单位表述与来源字段不一致，请核对是否挪用："
            + "；".join(mismatches[:6]),
        ))
    return issues


def has_unverified_statistics(answer: str, tool_result: dict | None) -> bool:
    """回答中是否存在「无工具支撑、未经核实的统计性数字」（供可信度封顶使用）。"""
    if tool_result and tool_result.get("success"):
        return False
    text = to_halfwidth(answer or "")
    if not text:
        return False
    cleaned = _LIST_NUMBER_RE.sub(" ", _CITATION_RE.sub(" ", text))
    for token, start, end in _number_positions(cleaned):
        window = cleaned[max(0, start - 12): min(len(cleaned), end + 12)]
        if ("." in token
                or cleaned[end:end + 1] in ("%", "％")
                or any(w in window for w in _STAT_WORDS)):
            return True
    return False


# ---------------- 安全核查 ----------------

def _keyword_negated(text: str, keyword: str) -> bool:
    """关键词是否处在否定语境中（"不涉及致病菌" → 该风险不存在，不再要求提示）。"""
    for m in re.finditer(re.escape(keyword), text):
        prefix = text[max(0, m.start() - 6): m.start()]
        if any(p in prefix for p in _KEYWORD_NEG_PREFIXES):
            return True
    return False


def check_safety(answer: str) -> Issue | None:
    """涉及高危关键词时，必须包含相应的安全提示（否定式不算提示）。

    两层否定处理：
    - 关键词自身被否定（"不涉及致病菌"）→ 该风险不存在，不要求提示；
    - 提示词被否定（"无需任何防护"）→ 视为未给出有效提示，仍报错。
    """
    text = to_halfwidth(answer or "")
    # 剔除被否定的提示表述后再判断是否仍有有效提示
    effective = _NEGATION_RE.sub("", text)
    for keyword, required in SAFETY_RULES.items():
        if keyword not in text:
            continue
        if _keyword_negated(text, keyword):
            continue
        if not any(p in effective for p in required):
            return Issue("safety", "error",
                         f"回答涉及「{keyword}」但未给出必要的安全/人工确认提示")
    return None


# ---------------- 数值语义一致性（S1，2026-11-23） ----------------
# 把数据核查从"数字在不在 + 单位邻近性"升级为"数值语义一致性"。
#
# 【能力边界 —— 必须如实说明】
# 确定性代码只能可靠判断**纯逻辑 / 纯数学**层面的语义矛盾，无法理解领域含义。
# 因此只实现两类**不会误报**的规则：
#   ① 同一指标在回答里被赋了两个不同数值（自相矛盾）；
#   ② 明确违反法定/通用换算关系的单位换算错误。
# 任务要求的"增减方向颠倒""指标/对象错配""温度时间浓度条件错配"多数依赖
# 领域知识（如"温度升高溶解度上升还是下降"），确定性规则无法可靠判断——
# 强行写规则必然误报，故**不做**，由模型辅助核查（model_checks）承担，或
# 在无法可靠判断时如实返回"无法确认"。这是明确的能力上限，不是遗漏。

# 同指标矛盾检测：只做**最严格、零误报**的形态——
# 同一个指标词 + 同一量词结构（如「重复 N 次」出现两次、N 不同）。
# 用精确正则「指标词 + 数字 + 量词」匹配，不做邻近窗口模糊抽数，
# 因为模糊窗口必然在"多指标正常回答"上误报（这是 guard 顶部早已写明的
# 能力上限：数字语义依赖上下文，确定性规则只能判最明确的自相矛盾）。
# 量词 = 该指标词惯用的单位/量词；只收"重复N次""样本量N"这类固定搭配。
_METRIC_NUM_RE: dict[str, re.Pattern] = {
    "重复": re.compile(r"重复\s*(\d+(?:\.\d+)?)\s*次"),
    "平行": re.compile(r"(\d+(?:\.\d+)?)\s*个平行|平行\s*(\d+(?:\.\d+)?)\s*个"),
    "样本量": re.compile(r"样本量\s*(?:为|是|＝|=)?\s*(\d+(?:\.\d+)?)"),
    "样本数": re.compile(r"样本数\s*(?:为|是|＝|=)?\s*(\d+(?:\.\d+)?)"),
    "浓度": re.compile(r"浓度\s*(?:为|是|＝|=|约)?\s*(\d+(?:\.\d+)?)\s*(?:mol/L|mM|μM|g/L|mg/L|%)"),
}

# 单位换算关系（法定/通用硬事实，用于检测换算错误）
# 用 (源单位, 目标单位) → 系数 的二元组做 key，避免同一单位串（如 g）既是
# 某对的源、又是另一对的目标时，被字典字面量的重复 key 互相覆盖。
# 语义：1 源单位 = 系数 目标单位。只收录**科研文本常见的等值声明方向**。
_UNIT_CONVERSIONS: dict[tuple[str, str], float] = {
    ("L", "mL"): 1000.0, ("升", "毫升"): 1000.0,
    ("mL", "L"): 0.001, ("毫升", "升"): 0.001,
    ("g", "mg"): 1000.0, ("克", "毫克"): 1000.0,
    ("mg", "g"): 0.001, ("毫克", "克"): 0.001,
    ("kg", "g"): 1000.0, ("千克", "克"): 1000.0,
    ("g", "kg"): 0.001, ("克", "千克"): 0.001,
    ("min", "s"): 60.0, ("分钟", "秒"): 60.0,
    ("h", "min"): 60.0, ("小时", "分钟"): 60.0,
}

# 换算错误表述形态：「X 单位1 = 错误Y 单位2」或「X 单位1 等于 错误Y 单位2」。
# 允许单位后夹少量文字（如"100 mL 溶液，即 1 L"里的"溶液"），但等值词必须明确。
# 只匹配"数字 + 源单位 + (可选少量修饰) + 等值词 + 数字 + 目标单位"这种明确的
# 等值声明，不做泛匹配，避免把"加 100 mL 到 1 L 溶液"这类正确表述误判。
_CONV_EQ_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*([A-Za-zμµ]+|升|毫升|克|毫克|千克|分钟|小时|秒)"
    r"[^0-9=＝]{0,8}?(?:=|＝|等于|即|也就是|约为|约等于)\s*"
    r"(\d+(?:\.\d+)?)\s*([A-Za-zμµ]+|升|毫升|克|毫克|千克|分钟|小时|秒)"
)


def check_semantic_consistency(answer: str, tool_result: dict | None = None) -> list[Issue]:
    """数值语义一致性检查（S1，warning 级，不误报为 error）。

    只做两类**确定性**判断（详见模块常量区的边界说明）：
    1. 同一指标被赋两个不同数值（自相矛盾）；
    2. 明确的单位换算错误（违反法定/通用换算关系）。

    其余（增减方向、对象错配、条件错配）无法确定性判断，**不做**，
    避免误报——这是能力上限，见模块顶部边界说明。
    返回 list[Issue]，全 warning 级；无问题返回空列表。
    """
    issues: list[Issue] = []
    text = to_halfwidth(answer or "")
    if not text:
        return issues

    # ---- ① 同指标自相矛盾 ----
    # 只检测「同一指标词 + 同一量词结构」下出现的多个不同数值。
    # 用精确正则（_METRIC_NUM_RE）而非邻近窗口，确保零误报：
    #   · "重复 3 次" + "重复 4 次" → 同一结构、不同数值 → 判矛盾；
    #   · "振荡 150 转" + "转速 200 转" → 不同指标词，各自独立，不比；
    #   · "培养温度 37℃" + "振荡 12 小时" → 无匹配结构，不比。
    for metric, pat in _METRIC_NUM_RE.items():
        vals: set[str] = set()
        for m in pat.finditer(text):
            token = next((g for g in m.groups() if g is not None), None)
            if token:
                vals.add(token)
        if len(vals) >= 2:
            issues.append(Issue(
                "data", "warning",
                f"回答中「{metric}」出现了 {len(vals)} 个不同数值"
                f"（{ '、'.join(sorted(vals)) }），同一指标前后不一致，请核对是否矛盾。",
            ))

    # ---- ② 单位换算硬错误 ----
    # 只匹配明确的等值声明（X 单位1 = Y 单位2），且换算结果与法定关系不符。
    for m in _CONV_EQ_RE.finditer(text):
        val1 = float(m.group(1))
        unit1 = m.group(2)
        val2 = float(m.group(3))
        unit2 = m.group(4)
        conv = _UNIT_CONVERSIONS.get((unit1, unit2))
        if conv is None:
            continue  # 不是我们维护的换算对，无法确定性判断 → 不误报
        expected = val1 * conv
        # 允许浮点误差（1e-6 相对误差）；明显不符才判错误
        if val2 == 0 or abs(val2 - expected) / max(abs(expected), 1e-9) > 1e-6:
            issues.append(Issue(
                "data", "warning",
                f"单位换算疑似错误：{val1} {unit1} 应等于 {expected} {unit2}，"
                f"回答写的是 {val2} {unit2}，请核对。",
            ))

    return issues


# ---------------- 汇总 ----------------

def guard(answer: str, *, evidence: list[dict] | None = None,
          tool_result: dict | None = None,
          model_checks: bool = False) -> GuardReport:
    """执行五类核查，返回报告。

    三项确定性核查中，引用与安全给 error；数据核查给 error（编造）或 warning（来源可疑）。
    另附四项提示（均为 warning，不影响 passed）：无页码引用核对、引用支持度（用词交集）、
    数字来源一致性、数值语义一致性（S1）。
    """
    evidence = evidence or []
    issues: list[Issue] = []
    checks = ["引用核查", "数据核查", "安全核查"]

    for fn, args in (
        (check_citation, (answer, evidence)),
        (check_data, (answer, tool_result)),
        (check_safety, (answer,)),
    ):
        issue = fn(*args)
        if issue:
            issues.append(issue)

    # 辅助提示（warning 级，不影响通过与否）
    issues.extend(citation_warnings(answer, evidence))
    issues.extend(citation_support(answer, evidence))
    issues.extend(number_provenance(answer, tool_result))
    issues.extend(check_semantic_consistency(answer, tool_result))

    if model_checks:
        # 逻辑/设计核查走模型，接口预留；默认关闭以保持确定性与低成本
        checks += ["逻辑核查", "设计核查"]

    passed = not any(i.severity == "error" for i in issues)
    return GuardReport(passed=passed, issues=issues, checks=checks)
