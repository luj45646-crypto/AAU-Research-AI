"""科研质量审查：**有证据锚点**的七项审查结构（零依赖，纯规则）。

【本模块存在的理由 —— 以及它刻意不做的事】
外部评测很容易把"质量审查"做成"再问一遍模型给个分"。那不可复核、
不可解释，且**没有证据时给论文打分数**是本项目明令禁止的。

本模块只做**确定性、可复核**的一件事：**为七项审查要点，逐项确定
"论文到底有没有报告这件事"，并把原文证据 + 页码交给模型/人**：

    审查要点              确定性判据（扫描**全文**，不只本轮证据）
    ─────────────────────────────────────────────────────────────
    1 问题与设计匹配       研究问题/假设/研究设计 的表述是否存在
    2 样本材料条件         样本量/材料/条件/重复 的表述是否存在
    3 方法与测量指标       方法/仪器/指标/表征 的表述是否存在
    4 统计与设计匹配       统计方法/显著性/检验 的表述是否存在
    5 结果支持结论         结果数值 + 结论 的表述是否**同时**存在
    6 混杂偏倚与证据缺口   混杂/偏倚/局限/不确定性 的表述是否存在
    7 局限性讨论           局限/不足/未来研究 的表述是否存在

【三态严格区分（这是任务书点名要求的，也是本模块的核心价值）】
- ``NO_REPORT``「论文没有报告」：**全文扫描**（含未入选证据的页）都找不到相关表述
  → 这是可确定的结论："该文未报告此项"。
- ``CANNOT_CONFIRM``「当前无法确认」：全文**有**相关表述，但它**不在本轮选中的
  证据块里**（预算未覆盖）→ 只能说"本轮证据未覆盖，无法确认"，**不得**推断为"没有报告"。
- ``CONCERN``「方法或设计存在可疑处」：**仅在论文自身文本给出明确问题性表述时**
  才置位（如自述"未设对照""样本量不足""存在混杂"）。**由关键词缺失一律不判 CONCERN**
  ——缺失只能说明"没提到"，不能推出"有问题"。

【能力边界 —— 必须与结论一同对外说明】
① 判据是**字面匹配**：论文用完全不同的措辞表达同一要素时会漏判（关键词方案固有上限）。
② 本模块**不判断方法是否正确、统计是否得当、结论是否成立**；
   它只回答"论文有没有报告、证据在哪一页"。实质判断属模型与人。
③ 七项**不给分、不分等级、不排名**——没有证据支撑的分数是假精确。
   最终判断由模型在证据块内作出，并要求逐项标注证据充分程度。
"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field

# 三态（措辞即对外口径，勿改）
NO_REPORT = "论文没有报告"
CANNOT_CONFIRM = "当前无法确认"
CONCERN = "方法或设计存在可疑处"
PENDING = "需结合证据判断"

STATE_ORDER = {NO_REPORT: 0, CANNOT_CONFIRM: 1, PENDING: 2, CONCERN: 3}

#: 常见英文词形变化的后缀（用于把 `limitation` 扩到 `limitations`，
#: 避免为每个词手工枚举单复数）。
_PLURAL = ("", "s", "es")


def _variants(word: str) -> tuple[str, ...]:
    return tuple(word + suf for suf in _PLURAL)


#: ASCII 关键词的**左词界**匹配（2026-11-20 真实论文逐字核验后新增）。
#:
#: 为什么必须有：原先的匹配是**裸子串包含**（``v in low``），短词会被任何
#: 以它结尾的无关词命中。实测（4078 + 4542 两篇综述，合并 220756 字符）：
#:   · ``ratio`` 共 81 次命中，**59 次来自无关词尾部** —— ``incineration`` 16、
#:     ``preparation`` 15、``integration`` 4、``operation`` 3、``generation`` 3、
#:     ``sequestration`` 3、``administration`` 2 …… **没有一次是配比**；
#:   · ``mixture`` 命中的 8 次是 ``admixture(s)``（混凝土外加剂，不是"混合料"）；
#:   · 缩写 ``sem``（扫描电镜）会被 ``semantic`` / ``assembly`` 一类词命中。
#: 这些都是"字面命中≠语义正确"，与任务书"检查证据引用是否真实"直接冲突。
#:
#: 为什么**只加左边界、不加右边界**：
#:   · 加左界即消除"无关词尾部"（`incineration` 不再命中 `ratio`）；
#:   · 不加右界才能保住**合法派生词**，实测 ``method`` 需命中 ``methodology``、
#:     ``result`` 需命中 ``resulting``/``resulted``、``demonstrate`` 需命中
#:     ``demonstrated`` —— 它们语义同源，删掉会造成**漏检**（比误报更隐蔽）。
#: 实测该口径下七维判定状态**零变化**，仅去掉假命中。
_LEFT_BOUND = r"(?<![a-z])"

#: 缩写型短词（≤ 4 个纯字母）需**双向**词界（2026-11-20 构造探针核验）。
#: 实测 ``sem``（扫描电镜）在只加左界时仍会命中 ``semantic`` —— ``sem`` 位于
#: 词首、左侧无字母，左界拦不住。``xrd`` / ``tga`` / ``ftir`` 同理。
#: 缩写本就是独立成词，双向词界**不会有漏检**；长词仍只加左界以保留
#: ``method→methodology`` 这类合法派生。
_SHORT_WORD_MAX = 4


def _present(low: str, word: str) -> bool:
    """ASCII 词在 ``low``（已小写）中是否作为**独立词**出现。

    长词：左侧非字母（左词界）+ 允许 ``_PLURAL`` 后缀，右侧不限——
    以保留 ``method→methodology``、``result→resulting`` 这类合法派生词形；
    短缩写（≤ 4 个纯字母）：左右皆为词界（``sem`` 不得命中 ``semantic``）。
    """
    if len(word) <= _SHORT_WORD_MAX and word.isalpha():
        return re.search(
            _LEFT_BOUND + re.escape(word) + r"(?![a-z])", low) is not None
    for v in _variants(word):
        if re.search(_LEFT_BOUND + re.escape(v), low):
            return True
    return False


@dataclass
class CheckItem:
    """一项审查要点的确定性判据与结论。"""

    key: str
    name: str
    question: str
    #: 全文是否出现该要点的相关表述（在**未截断的全文**上判定）
    mentioned_in_document: bool = False
    #: 命中词
    matched: list[str] = field(default_factory=list)
    #: 关键词命中的页码（全文范围，取自 parse_pdf 的 pages）
    doc_pages: list[int] = field(default_factory=list)
    #: 其中**已进入本轮证据块**的页码
    evidence_pages: list[int] = field(default_factory=list)
    #: 命中词是否**逐字出现在本轮证据正文里**
    #:
    #: ⚠️ 这是与 ``evidence_pages`` **不等价**的更强条件（2026-11-20 真实运行发现）：
    #: 某页被证据块覆盖，**不等于**该页上含关键词的那句话被切进了块里
    #: （块是有预算的子集，页却是整页）。实测 4078 的 ``further research``
    #: 命中页 7/14/17/19 全被覆盖，但 22 个证据块里**没有一句**含该词——模型因此
    #: 被骨架误导去"引用"根本不存在的原文，只能自己发现并声明"未见可逐字引用的原句"。
    #: 仅凭页码重叠就断言"证据已进入上下文"，正是任务书要求排查的**证据引用不实**。
    keyword_in_evidence: bool = False
    #: 三态之一
    state: str = PENDING
    #: 论文自述的问题性表述（仅此才能判 CONCERN）
    self_reported_problems: list[str] = field(default_factory=list)
    #: 证据充分程度（确定性口径，非模型自评）
    sufficiency: str = ""
    note: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


#: 七项审查要点。``keywords`` 为英文文献用词（本项目验证论文为英文 MDPI），
#: ``cn`` 为中文用词（用户中文提问 / 中文文献场景）。
CHECKLIST: tuple[dict, ...] = (
    {
        "key": "question_design",
        "name": "研究问题与研究设计是否匹配",
        "question": "论文是否明确陈述了研究问题/目标？是否说明了与研究问题相匹配的研究设计？",
        # ⚠️ 词表扩充依据（2026-11-20 真实论文逐字核验）：
        # 原表是**实证研究**的说法（objective / hypothesis / we investigated），
        # 而综述类文献用 ``This review supplies an overview of …`` /
        # ``scope of this review`` 一类表述陈述写作目标——实测 4542 全文
        # objective/aim/hypothesis 各 0 次，却**明确写出了综述目标**，
        # 于是被判"论文没有报告研究问题"（不实）。补齐综述常用表述。
        "keywords": ("objective", "aim of", "this study", "research question",
                     "hypothesis", "we investigated", "the purpose of",
                     "this review", "this paper", "this work", "this article",
                     "scope of", "aims to", "is intended to", "focuses on"),
        "cn": ("研究问题", "研究目标", "研究假设", "本研究的目的是",
               "本文", "综述", "旨在", "着眼于"),
    },
    {
        "key": "sample_condition",
        "name": "样本、材料及实验条件是否充分说明",
        "question": "是否给出样本量/材料来源/实验条件/重复设置等可复现信息？",
        "keywords": ("sample size", "specimen", "raw material", "mixture",
                     "ratio", "curing", "temperature of", "wt%", "weight percent",
                     "humidity", "replicates"),
        "cn": ("样本量", "原材料", "配比", "养护", "重复"),
    },
    {
        "key": "method_measure",
        "name": "方法与测量指标是否合理说明",
        "question": "是否说明所用方法、仪器与测量指标（含表征手段）？",
        "keywords": ("method", "measured", "measurement", "instrument",
                     "spectroscopy", "ftir", "sem", "xrd", "tga", "standard test",
                     "testing machine", "performed according"),
        "cn": ("方法", "仪器", "表征", "测量指标"),
    },
    {
        "key": "statistics",
        "name": "统计分析是否与研究设计匹配",
        "question": "是否说明统计方法（检验类型、显著性水平、重复次数）？",
        # ⚠️ 词表收窄依据（2026-11-20 真实论文逐字核验）：
        # 原表含裸词 ``statistical``，实测 4078 的**两次命中全部是机构名与参考文献标题**
        # ——``Polish Central Statistical Office``（p1，统计数据来源机构）、
        # ``Statistical Data June 2021``（p23，参考文献题名）——
        # **两者都不是本论文使用的统计方法**，却被判成"论文报告了统计方法"。
        # 这是"字面命中≠语义正确"的典型误报，与任务书"检查证据引用是否真实"直接冲突。
        # 故删除裸词 ``statistical``，改为**必须指向统计推断本身**的短语；
        # ``standard deviation`` 这类统计量保留（无法被机构名冒充）。
        "keywords": ("statistically significant", "statistical analysis",
                     "statistical test", "p <", "p<", "p =", "anova",
                     "standard deviation", "mean ±", "significance level",
                     "confidence interval", "t-test"),
        "cn": ("统计分析", "显著性", "标准差", "方差分析", "检验"),
    },
    {
        "key": "results_support",
        "name": "结果是否支持作者结论",
        "question": "是否同时给出结果数据与由该数据导出的结论？",
        # 本要点是"两者**同时**存在"，故用两组词分别判定
        "keywords": ("result", "found that", "showed that", "increased",
                     "decreased", "improved"),
        "cn": ("结果表明", "结果显示"),
        "pair_keywords": ("conclude", "conclusion", "suggest that", "indicate that",
                          "demonstrate", "therefore", "we can state"),
        "pair_cn": ("结论", "说明", "表明", "可以认为"),
    },
    {
        "key": "confounding",
        "name": "是否存在混杂因素、偏倚或证据缺口",
        "question": "是否讨论了混杂因素、偏倚来源、结果不确定性或证据缺口？",
        # ⚠️ 词表扩充依据（2026-11-20 真实论文逐字核验，非凭空加词）：
        # 原表只有 confound/bias/uncertain/variability 一类**统计术语**，
        # 实测 4078（综述）这几个词全文各 0 次，于是"论文没有报告"，**但同一篇论文
        # 实际是报告了适用范围与困难的**，原话如：
        # - ``Chemical recycling has a major disadvantage: …``（p11，工艺缺点）
        # - ``which is a great difficulty in such a process``（p16，硫磺黏结剂温度窗窄）
        # - ``attention should be paid to the amount of fiber added to concrete``（p10，掺量须控制）
        # - ``These research results should be an incentive for further research``（p19）
        # - ``makes it difficult to unload later``（p13，触变性导致卸料困难）
        # 综述类文献**不以"偏倚/混杂"这类实验统计术语**讨论局限，而用
        # difficulty / disadvantage / drawback / caution 一类表述——只认前者
        # 会把"论文已报告适用条件与困难"错判成"论文没有报告"，
        # 正是任务书禁止的那种混淆。故补充**高精度**的困难/注意事项词。
        "keywords": ("confound", "bias", "conflicting", "inconsistent",
                     "uncertain", "variability", "could not be determined",
                     "scarcity of data", "difficult", "disadvantage", "drawback",
                     "challenge", "trade-off", "factors to consider"),
        "cn": ("混杂", "偏倚", "不确定", "数据缺乏", "证据不足",
               "不足", "缺点", "难点", "需注意", "有待"),
    },
    {
        "key": "limitations",
        "name": "局限性是否充分讨论",
        "question": "是否设置了局限性/未来研究方向并给出具体内容？",
        # ⚠️ 词表收窄依据（2026-11-20 真实论文逐字核验）：
        # 裸词 ``outlook`` 实测命中的是参考文献里的
        # ``global environmental outlook-6``（联合国环境展望报告题名，p23），
        # **不是论文自身的展望章节**；删裸词，改用带限定的 ``future outlook`` /
        # ``future perspective``（无法被外部报告题名冒充）。
        # ``limitation``/``future research`` 等词实测命中均为论文自述（已逐条核验）。
        "keywords": ("limitation", "future research", "future studies",
                     "further study", "further research", "future outlook",
                     "future perspectives", "not been fully", "remains to be"),
        "cn": ("局限", "不足", "未来研究", "有待进一步"),
    },
)

#: 论文**自述问题**的句式（仅命中这些才允许判 CONCERN）。
#: 设这一层是防止"没提到"被误读成"有问题"——两者是完全不同的结论。
_SELF_PROBLEM_PATTERNS: tuple[str, ...] = (
    r"lack(?:s|ing)?\s+of\s+\w+",
    r"no\s+controls?\b",
    r"without\s+(?:a\s+)?controls?\b",
    r"small\s+sample\s+size",
    r"limited\s+(?:sample|data|number)",
    r"insufficient\s+(?:data|sample|replicates?)",
    r"not\s+statistically\s+significant",
    r"large\s+variability",
    r"high\s+standard\s+deviation",
    r"confound(?:ed|ing)?",
    r"bias(?:ed|es)?\b",
    r"cannot\s+be\s+(?:directly\s+)?compared",
    r"difficult\s+to\s+compare",
    r"heterogene(?:ity|ous)",
    r"scarcity\s+of\s+data",
    r"research\s+gap",
    r"未设对照",
    r"样本量不足",
    r"存在混杂",
)
_SELF_PROBLEM_RE = re.compile("|".join(_SELF_PROBLEM_PATTERNS), re.I)


@dataclass
class QualityReview:
    """七项审查的确定性骨架（**不含分数、不含等级**）。"""

    items: list[CheckItem] = field(default_factory=list)
    doc_char_count: int = 0
    scanned_full_text: bool = True
    text_truncated: bool = False
    evidence_blocks: int = 0
    evidence_pages: list[int] = field(default_factory=list)
    caveats: list[str] = field(default_factory=list)

    def state_counts(self) -> dict[str, int]:
        out = {NO_REPORT: 0, CANNOT_CONFIRM: 0, PENDING: 0, CONCERN: 0}
        for it in self.items:
            out[it.state] = out.get(it.state, 0) + 1
        return out

    def to_dict(self) -> dict:
        return {
            "items": [i.to_dict() for i in self.items],
            "state_counts": self.state_counts(),
            "doc_char_count": self.doc_char_count,
            "scanned_full_text": self.scanned_full_text,
            "text_truncated": self.text_truncated,
            "evidence_blocks": self.evidence_blocks,
            "evidence_pages": list(self.evidence_pages),
            "caveats": list(self.caveats),
        }


def _page_texts(result: dict) -> list[tuple[int, str]]:
    out: list[tuple[int, str]] = []
    for i, p in enumerate(result.get("pages") or []):
        if isinstance(p, dict):
            out.append((int(p.get("page") or i + 1), p.get("text") or ""))
        else:
            out.append((i + 1, str(p or "")))
    return out


def _find_hits(text: str, words) -> list[str]:
    """返回在该文本中命中的词（大小写不敏感，ASCII 词按**左词界**匹配）。

    ASCII 词用 :func:`_present`（左词界 + 复数后缀），避免 ``ratio`` 被
    ``incineration`` 一类无关词尾部命中；中文词无词界，仍按子串匹配。
    """
    low = (text or "").lower()
    hits: list[str] = []
    for w in words:
        if w.isascii():
            if _present(low, w.lower()):
                hits.append(w)
        elif w in (text or ""):
            hits.append(w)
    return hits


def review_quality(result: dict, *, evidence_pages: list[int] | None = None,
                   evidence_text: str = "", evidence_blocks: int = 0,
                   filename: str = "") -> QualityReview:
    """在**全文**上扫描七项要点，并按"是否进入本轮证据"定三态。

    :param result: ``parse_pdf`` 返回字典（用其 ``pages`` 做全文扫描）
    :param evidence_pages: 本轮证据块覆盖的页码
    :param evidence_text: 本轮证据块的**原文拼接**（用于定位自述问题句）
    :param evidence_blocks: 本轮证据块个数（仅用于回报，不参与判定）
    :param filename: 仅用于告警文案

    关键设计：**全量扫描与预算选块是两件事**。
    预算限制的是"注入多少给模型"，而"论文有没有报告"必须看**全文**，
    否则一处没选中的证据会被误判成"论文没有报告"——那正是任务书禁止的混淆。
    """
    pages = _page_texts(result)
    full_text = "\n".join(t for _, t in pages)
    ev_pages = set(int(p) for p in (evidence_pages or []))
    # 字符数口径与 parse_pdf 的 ``text_char_count``（逐页 len 求和）保持一致，
    # 避免同一篇论文出现两个"总字符数"（项目内已因口径不一致踩过一次坑）。
    doc_chars = sum(len(t) for _, t in pages)
    review = QualityReview(
        doc_char_count=doc_chars,
        text_truncated=bool(result.get("text_truncated")),
        evidence_pages=sorted(ev_pages),
        evidence_blocks=int(evidence_blocks or 0),
        scanned_full_text=not bool(result.get("text_truncated")),
    )

    for spec in CHECKLIST:
        item = CheckItem(key=spec["key"], name=spec["name"],
                         question=spec["question"])
        words = tuple(spec.get("keywords") or ()) + tuple(spec.get("cn") or ())

        # ---- 全文扫描（逐页，记录页码）----
        for pno, text in pages:
            hits = _find_hits(text, words)
            if hits:
                item.matched.extend(h for h in hits if h not in item.matched)
                if pno not in item.doc_pages:
                    item.doc_pages.append(pno)
        # 结果-结论配对项：第二组词也必须出现，才算"两者同时存在"
        if spec.get("pair_keywords"):
            pair = tuple(spec["pair_keywords"]) + tuple(spec.get("pair_cn") or ())
            pair_pages: list[int] = []
            for pno, text in pages:
                if _find_hits(text, pair):
                    pair_pages.append(pno)
            if not pair_pages:
                item.note = "仅见结果表述，未见由该结果导出的结论表述"
            else:
                item.matched.extend(
                    f"↔{h}" for h in _find_hits(full_text, pair) if f"↔{h}" not in item.matched)
                item.doc_pages = sorted(set(item.doc_pages) | set(pair_pages))

        item.mentioned_in_document = bool(item.matched)
        item.doc_pages.sort()
        item.evidence_pages = sorted(p for p in item.doc_pages if p in ev_pages)

        # ---- 关键词是否**逐字进入**本轮证据正文（比"页码重叠"更强的条件）----
        # 逐页比对不够：要拿证据正文本身去查关键词是否真的出现。
        if evidence_text:
            item.keyword_in_evidence = bool(_find_hits(evidence_text, words))

        # ---- 论文自述问题（仅在证据正文中找，避免脱离上下文误判）----
        if evidence_text:
            for m in _SELF_PROBLEM_RE.finditer(evidence_text):
                snippet = evidence_text[max(0, m.start() - 40): m.end() + 40]
                snippet = " ".join(snippet.split())
                if snippet not in item.self_reported_problems:
                    item.self_reported_problems.append(snippet)
                if len(item.self_reported_problems) >= 3:
                    break

        # ---- 三态判定（顺序不可调换）----
        if item.self_reported_problems and item.evidence_pages:
            item.state = CONCERN
            item.sufficiency = "论文自述 + 原文在证据块内，可逐字复核"
        elif not item.mentioned_in_document:
            item.state = NO_REPORT
            item.sufficiency = (
                "全文扫描未发现相关表述（可确定：该文未报告此项；"
                "**未报告 ≠ 质量缺陷**，是否属缺陷须结合研究类型判断）"
            )
        elif not item.evidence_pages:
            item.state = CANNOT_CONFIRM
            item.sufficiency = (
                f"全文第 {_fmt(item.doc_pages)} 页有相关表述，"
                "但这些页**未进入本轮证据块**（预算未覆盖），无法确认"
            )
        elif not item.keyword_in_evidence:
            # ⚠️ 关键修正（2026-11-20 真实运行发现）：命中页**被覆盖**，
            # 但含关键词的那句话**没被切进任何证据块**。此时若仍写"证据已进入
            # 本轮上下文、可由证据判断"，模型会去找本该存在的原句而找不到，
            # 甚至可能凭印象补写——正是"证据引用不实"。
            # 如实降为"页码覆盖但原句未入选"，并**明确指示不得引用**。
            item.state = CANNOT_CONFIRM
            item.sufficiency = (
                f"全文第 {_fmt(item.doc_pages)} 页有相关表述，且这些页**已被本轮证据块覆盖**，"
                "但含该关键词的**原句未切进证据块**（块是预算内的子集，页是整页）——"
                "**不得引用未出现的原文**；如需据此判断，请回原文核对"
            )
        else:
            item.state = PENDING
            item.sufficiency = (
                f"该关键词原句**已逐字进入本轮上下文**（第 {_fmt(item.evidence_pages)} 页），"
                "可由证据判断"
            )
        review.items.append(item)

    # ---- 汇总限定说明（必须随结论一并给出）----
    review.caveats.append(
        "本审查为**基于原文证据的结构化检查**，不含质量分数、不做等级评定："
        "没有证据支撑的分数是假精确。"
    )
    review.caveats.append(
        "「论文没有报告」只在**全文扫描**无相关表述时给出；"
        "「当前无法确认」表示全文有相关表述但本轮预算未覆盖该页——"
        "两者结论完全不同，不得互相替换。"
    )
    review.caveats.append(
        "「方法或设计存在可疑处」只在**论文自述**问题性表述（如自述未设对照、"
        "样本量不足）时标出；**关键词缺失只能说明「没提到」，不能推出「有问题」**。"
    )
    review.caveats.append(
        "逐项判据是字面关键词匹配，论文若以完全不同的措辞表达同一要素，仍会漏判。"
    )
    # ⚠️ 文类适配（2026-11-20 真实复验补充）：本项目验证对象是**综述类文献**，
    # 其研究设计本就是"文献综合"而非"实验对照"，因此**不存在**统计检验、
    # 样本量、对照设置等内容。实测 4078/4542 的 ``statistically significant`` /
    # ``p <`` / ``anova`` / ``standard deviation`` 全文命中**均为 0 次**——
    # "论文没有报告统计分析"对综述而言是**正常且恰当的**，
    # **绝不能据此判为研究质量差**（任务书点名禁止的混淆）。
    review.caveats.append(
        "**文类适配**：综述/述评类文献的研究设计即「文献综合」，本就不设统计检验、"
        "样本量与对照组，相关要点判为「论文没有报告」属**正常**，"
        "不构成质量缺陷；只有实验/实证类研究缺这些项才构成缺陷。"
        "本审查**不判断研究类型**——该判断须由模型/人结合证据作出。"
    )
    if result.get("requires_ocr"):
        review.caveats.append("该 PDF 无文本层（扫描版），**全文扫描未取得任何文本**，七项均无法判断。")
    if review.text_truncated:
        review.caveats.append(
            "正文超过解析上限被截断，「论文没有报告」的结论**只对已解析部分成立**。"
        )
    if filename:
        review.caveats.append(f"审查对象：{filename}")
    return review


def _fmt(pages) -> str:
    pages = sorted(set(int(p) for p in (pages or [])))
    if not pages:
        return "—"
    runs: list[str] = []
    start = prev = pages[0]
    for p in pages[1:]:
        if p == prev + 1:
            prev = p
            continue
        runs.append(str(start) if start == prev else f"{start}–{prev}")
        start = prev = p
    runs.append(str(start) if start == prev else f"{start}–{prev}")
    return "、".join(runs)


def render_review_scaffold(review: QualityReview, limit: int = 7) -> str:
    """把审查骨架渲染成注入模型的文本（**证据锚点，不是判断结论**）。"""
    counts = review.state_counts()
    lines = [
        "【科研质量审查骨架（代码确定性产出，非结论）】"
        f"全文 {review.doc_char_count} 字符已扫描；"
        f"本轮证据块 {review.evidence_blocks} 个，覆盖页码 {_fmt(review.evidence_pages)}。",
        f"七项状态分布：论文没有报告 {counts[NO_REPORT]} 项 / "
        f"当前无法确认 {counts[CANNOT_CONFIRM]} 项 / 需结合证据判断 {counts[PENDING]} 项 / "
        f"论文自述可疑 {counts[CONCERN]} 项。",
    ]
    for it in review.items[:limit]:
        seg = [f"- [{it.state}] {it.name}"]
        if it.matched:
            seg.append("命中词：" + "、".join(it.matched[:6]))
        if it.doc_pages:
            seg.append(f"全文位置：第 {_fmt(it.doc_pages)} 页")
        # ⚠️ 「页被覆盖」与「原句在证据里」必须分开表述（2026-11-20 真实运行发现）：
        # 原先只报"本轮证据已覆盖：第 X 页"，模型据此去找原文却找不到，
        # 结果只能自行声明"未见可逐字引用的原句"。现改为两级如实标注。
        if it.evidence_pages:
            seg.append(f"本轮证据块覆盖到这些页：第 {_fmt(it.evidence_pages)} 页")
        if it.keyword_in_evidence:
            seg.append("✅ 该关键词原句已逐字进入证据块，可直接引用")
        elif it.evidence_pages:
            seg.append("⚠️ 但含该关键词的**原句未进入证据块**，"
                       "不得引用未出现的原文；需据此判断请回原文核对")
        seg.append(f"判断依据：{it.sufficiency}")
        if it.self_reported_problems:
            seg.append("论文自述：«" + "» «".join(it.self_reported_problems[:2]) + "»")
        lines.append("｜".join(seg))
    lines.append(
        "【四态必须严格区分（任务书要求）】"
        "① 论文明确报告：论文原文写出了该要素；"
        "② 论文未报告：**全文扫描**确实找不到该要素；"
        "③ 当前证据不足：全文有相关表述但本轮证据未覆盖该页 → 只能说无法确认；"
        "④ 方法或设计存在实际问题：**仅当论文自述**问题（如自述未设对照、样本量不足）时才可下此判断。"
        "**禁止把 ② 写成 ④**（未报告 ≠ 有问题）；**禁止凭常识补写论文中没有的"
        "实验条件、样本量或结果数值**。"
    )
    lines.append(
        "【使用要求】逐项必须标注：① 原文证据（须逐字可在此前证据块中找到）；"
        "② 页码（只能用它标注的原文页码）；③ 你的判断；④ 判断依据；"
        "⑤ 证据充分程度。**不得**把「论文没有报告」写成「方法有问题」，"
        "也不得给出质量分数或「合格/不合格」结论。"
    )
    lines.append(
        "【报告结构要求】最后必须包含完整的三段："
        "① **结论**（逐项判定汇总，标明各项属于上述四态中的哪一种）；"
        "② **局限性**（区分「作者自述的局限」与「审查者发现的证据缺口」，两者不得混写）；"
        "③ **改进建议**（针对 ④ 类问题与 ③ 类证据缺口给出可操作建议，"
        "并说明该建议属「审查者意见」而非论文结论）。"
    )
    return "\n".join(lines)
