"""文献结构解析 + 预算化证据选取 + 统一请求预算（零依赖，纯规则）。

【本模块要解决的问题（已实测钉死）】
改造前，PDF 观察文本是 ``text[:600]``——**整篇只看开头 600 字符**。
实测 materials-2022-15-4078（27 页综述，全文 115372 字符）：

- 600 字符 = 全文的 **0.52%**，只覆盖第 1 页，**止于作者单位**；
- 方法 / 结果 / 局限所在的第 5–27 页**零覆盖**（``extrusion`` / ``FTIR`` /
  ``tensile`` / ``limitation`` / ``future research`` 全未出现）；
- 模型因此在真实基线中如实回答"第 2/3/4 问无文本支撑"。

【为什么不是把 600 直接改成 12000】
``text[:600]`` → ``text[:12000]`` 只是把"只看开头"变成"看更长的开头"：
27 页论文的前 12000 字符仍止步于第 3 页附近，**方法/结果/讨论/局限依然进不来**。
本模块的做法是**按章节优先级 + 预算选块**：

1. **章节识别**（纯规则）：标题 / 摘要 / 引言 / 材料与方法 / 结果 / 讨论 /
   结论 / 局限性 / 参考文献，兼容 MDPI 编号式（``4.2. Use of Hemp Fiber Waste``）
   与不加编号式（``Abstract:`` / ``References`` / ``Conclusions and Future Scopes``）；
   **认不出的编号标题如实归入"正文主体（未归入特定章节）"**，
   不硬塞进"材料与方法"（原实现用关键词包含 + 主类目多数派归并，
   把综述的 ``4. The Use of Biowaste in the Production of Building Materials``
   这类实质章节整批吞成 methods，实测两篇论文 6/6 与 4/4 个顶层章节全误判）；
2. **复用既有切块器**（``app.kb.chunk_upload``，默认 700/80）切块——
   **每块只归属一个原始页**（切块本身按页进行，块不跨页）；
3. **按任务意图排序章节**，在预算内**轮流取块**——避免某个长章节吃掉全部预算，
   优先让"方法 / 结果 / 讨论 / 局限性"进入分析输入；
   当"未归类正文主体"确实承载主体内容（块数占比 ≥
   :data:`_BODY_PROMOTE_RATIO`）时，它按实际规模提升到与"材料与方法"
   同等的优先级槽位，避免"分类修对了、证据却取不到"；
4. **每个块都带原始页码**，绝不由模型生成。

【三条不可让步的口径】
① **页码只用原文页码**：块页码来自 ``pages[i]["page"]``（PyMuPDF 页序 +1），
   注入模型时每个块带 ``【pN｜章节】`` 前缀，模型不得自行推断页码。
② **证据必须逐字原文**：选块只在**块边界**取舍，**绝不截断块内文字**——
   截断会让"原文"与"模型摘录"混淆，破坏可追溯性（宁可少取一块）。
③ **选不到就如实说**：章节识别失败时降级为**逐页采样**（页码不丢），
   并在观察文本里写明降级原因；没有任何正文时明确报"无文本层"，
   **不假装已覆盖全文**。

【已知边界（如实说明，不含糊）】
- 章节归属为**块级**判断：块在页内的字符偏移用 ``str.find`` 定位，
  定位失败时退化为"该页出现的全部章节"（宁可多归、不静默错归），
  并在 ``attribution_exact`` 里报告精确定位比例。
- 同一页若含多个小节标题，页内**首个块之后**的块按偏移精确归属；
  偏移不可得时归入该页最后一个标题（保守选择，可复核）。
- 本模块**不判断论文质量**，只提供"结构 + 原文证据 + 页码"。
  质量判断属模型/人工职责，见 :mod:`app.literature_review`。
"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field

import config


# ---------------- 可配置阈值（统一经 config.py：环境变量 > 用户配置 > .env > 默认） ----------------
def _env_int(name: str, default: int) -> int:
    return config.get_int(name, default)


#: 初始上下文预算（字符）。任务书规定的初始值 12000，允许配置。
DEFAULT_CONTEXT_BUDGET = _env_int("LIT_CONTEXT_BUDGET", 12_000)
#: 单次任务内**全部**模型请求的硬上限（规划 / 分块 / 综合 / 重试统一计数）。
#: 之所以给到 8：正常链路最坏 = 规划重试 2 + 综合重试 2 = 4；
#: 再留出分块精读的余量。它是**硬上限**，超了立即安全停止并如实报告。
DEFAULT_MAX_REQUESTS = _env_int("LIT_MAX_REQUESTS", 8)
#: 逐块精读（deep_read）最多允许的模型请求数（默认关闭，开启时才生效）。
DEFAULT_DEEP_MAX_CALLS = _env_int("LIT_DEEP_MAX_CALLS", 3)
#: 综合阶段上下文上限（字符）。默认按"证据预算 + 2000 余量"自动推导，
#: 否则预算内选出的后半段证据会被旧上限 6000 拦腰截断。
DEFAULT_SYNTH_CTX_EXTRA = _env_int("LIT_SYNTH_CTX_EXTRA", 2_000)

#: 字符 → token 换算（实测口径：第 2 次真实调用 3607 字符 → 1533 prompt token，
#: 即 2.353 字符/token）。刻意只用**实测常数**，不引入分词库依赖。
CHARS_PER_TOKEN = 2.353


def estimate_tokens(chars: int) -> int:
    """按实测换算口径估算 token（用于调用前报数与费用核算，非精确计费）。"""
    return int(round(max(0, int(chars)) / CHARS_PER_TOKEN))


def synth_ctx_limit() -> int:
    """综合阶段上下文上限：证据预算 + 余量（避免预算内证据被二次截断）。"""
    return DEFAULT_CONTEXT_BUDGET + DEFAULT_SYNTH_CTX_EXTRA


# ---------------- 请求预算（统一计数 + 硬上限 + 越限即停） ----------------
class BudgetExhausted(BaseException):
    """请求预算耗尽。**在请求发出之前抛出**，因此不会有"超发的请求"。

    刻意继承 ``BaseException`` 而非 ``Exception``：预算熔断是**控制流中止**，
    不是"这次调用失败了"。若继承 ``Exception``，它会立刻被 :mod:`app.llm`
    通道循环里的 ``except Exception`` 捕获 → 被当成"主通道失败" → 静默切到
    备用通道**继续花钱**，恰恰违背"超限必须停止、不得绕过"。
    与 ``KeyboardInterrupt`` 同类，只有明确的处理点才允许接住它。
    """

    def __init__(self, kind: str, attempts: int, limit: int):
        self.kind = kind
        self.attempts = attempts
        self.limit = limit
        super().__init__(
            f"模型请求已达硬上限（{attempts}/{limit}，触发阶段：{kind}）："
            "为避免静默增加请求，已安全停止后续调用。"
        )


@dataclass
class RequestBudget:
    """统一的请求预算：**规划 / 分块 / 综合 / 重试全部计入同一本账**。

    计数分两层，都如实上报（避免"看起来只调了 2 次、其实发了 4 个请求"）：

    - ``calls``：**逻辑调用**（按用途分类：plan / chunk / synth / retry）；
    - ``attempts``：**实际 HTTP 请求数**（含模型通道内部的空回复重试），
      由 ``app.llm`` 的 ``on_attempt`` 钩子在每个请求发出**之前**回调。

    硬上限约束的是 ``attempts``——那才是真正产生费用与等待的东西。
    ``note_attempt`` 在越限时**先抛异常、再发请求**，故永远不会超发。

    ``calls`` 的每条记录**自带该次调用的 token 增量**（``prompt_tokens`` /
    ``completion_tokens``，见 ``after``），因此可以回答"哪一次调用花了多少"
    ——原始设计只有聚合值（``prompt_tokens`` 总量），无法把账分摊到具体调用。
    """

    limit: int = DEFAULT_MAX_REQUESTS
    calls: list[dict] = field(default_factory=list)
    attempts: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    usage_reports: int = 0
    elapsed_sec: float = 0.0
    stopped: str = ""
    truncated_by_llm: int = 0
    #: 已被 ``after()`` 归集走的 token 累计值（用于逐调用求增量）。
    #: 与 ``prompt_tokens`` 的关系：后者是**总量**（含尚未归集的尾巴），
    #: 两者之差即"最后一次调用还没结算的用量"。
    _billed_prompt: int = 0
    _billed_completion: int = 0

    # ---- 门槛检查（调用前）----
    def before(self, kind: str) -> None:
        """逻辑调用发起前的预检查；已到上限则直接拒绝（不进入 llm）。"""
        if self.attempts >= self.limit:
            self.stopped = kind
            raise BudgetExhausted(kind, self.attempts, self.limit)

    # ---- 每次真实请求前回调（由 llm 钩子调用）----
    def note_attempt(self) -> None:
        if self.attempts + 1 > self.limit:
            self.stopped = self.calls[-1]["kind"] if self.calls else "unknown"
            raise BudgetExhausted(self.stopped, self.attempts, self.limit)
        self.attempts += 1

    def note_usage(self, prompt_tokens, completion_tokens) -> None:
        try:
            if isinstance(prompt_tokens, int):
                self.prompt_tokens += prompt_tokens
            if isinstance(completion_tokens, int):
                self.completion_tokens += completion_tokens
            self.usage_reports += 1
        except Exception:  # noqa: BLE001 - 记账失败绝不影响主流程
            pass

    # ---- 调用收尾（记账）----
    def after(self, kind: str, elapsed: float = 0.0, **extra) -> None:
        """记一次逻辑调用的收尾，并**把本次调用期间产生的 token 增量归到它名下**。

        归属规则（关键设计，避免"按调用顺序配错账"）：

        ``note_usage`` 是**每个 HTTP 响应**回调的（含重试），它只累加总量；
        本方法在调用**收尾时**取"总量 − 已归集量"，得到**本次调用期间的全部
        请求**的 token 之和。因为 ``note_usage`` 必然发生在对应 HTTP 响应之后、
        而 ``after`` 发生在这条逻辑调用结束之时，所以这条"做差"天然把
        同一次逻辑调用内的**重试也一并算进同一条记录** —— 这正是需要的口径
        （重试是这次调用的真实成本），且**不依赖调用顺序**（异常路径下
        ``note_usage`` 已回调、``after`` 走 ``finally``，做差仍然正确）。

        注意：token 可能**晚于最后一条记录**到达（极少数通道在流结束后才补发
        usage），这部分不会被硬塞给某条记录，而是留在总量里并可由
        ``report()["unbilled_tokens"]`` 读出 —— **宁可显式留一笔未归集，
        也不把它猜给某次调用**。
        """
        inc_p = max(0, self.prompt_tokens - self._billed_prompt)
        inc_c = max(0, self.completion_tokens - self._billed_completion)
        self._billed_prompt = self.prompt_tokens
        self._billed_completion = self.completion_tokens
        rec = {"kind": kind, "elapsed_sec": round(float(elapsed), 2),
               "prompt_tokens": inc_p, "completion_tokens": inc_c}
        rec.update(extra)
        self.calls.append(rec)
        self.elapsed_sec = round(self.elapsed_sec + float(elapsed), 2)

    def kind_count(self, kind: str) -> int:
        return sum(1 for c in self.calls if c["kind"] == kind)

    def remaining(self) -> int:
        return max(0, self.limit - self.attempts)

    def report(self) -> dict:
        kinds: dict[str, int] = {}
        for c in self.calls:
            kinds[c["kind"]] = kinds.get(c["kind"], 0) + 1
        # 逐调用明细：**只含结构性字段的白名单副本**，不把整条 rec（可能带
        # 任意 extra）直接抛出去 —— 落库与评测脚本都按固定键读，多带字段会
        # 让"这条记录到底有什么"变得不可预期。
        calls_detail = [
            {"idx": i + 1,
             "kind": c.get("kind"),
             "elapsed_sec": c.get("elapsed_sec", 0.0),
             "prompt_tokens": int(c.get("prompt_tokens") or 0),
             "completion_tokens": int(c.get("completion_tokens") or 0),
             "transport": c.get("transport", "")}
            for i, c in enumerate(self.calls)
        ]
        billed_p = sum(c["prompt_tokens"] for c in calls_detail)
        billed_c = sum(c["completion_tokens"] for c in calls_detail)
        return {
            "limit": self.limit,
            "calls": len(self.calls),
            "calls_by_kind": kinds,
            # 逐调用 token 明细（P3-1）：可按 kind 汇总，给阶段三"优化前后
            # Token 对比"提供**逐调用粒度**的证据，而不只是两个总数。
            "calls_detail": calls_detail,
            # 按用途汇总的 token（从 calls_detail 聚合而来，与明细同源）。
            "tokens_by_kind": self._tokens_by_kind(calls_detail),
            "http_attempts": self.attempts,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.prompt_tokens + self.completion_tokens,
            # 未归集余量：总量 − 已归集。正常为 0；非 0 说明有 usage 在
            # 最后一次 after() 之后才到达，**如实报出而不猜给某次调用**。
            "unbilled_tokens": max(0, (self.prompt_tokens + self.completion_tokens)
                                   - (billed_p + billed_c)),
            "usage_reports": self.usage_reports,
            "elapsed_sec": self.elapsed_sec,
            "exhausted": bool(self.stopped),
            "stopped_at": self.stopped,
            "cost_yuan": 0.0,
            "note": "费用按当前通道计价规则计；学校平台历史计费为 ¥0，故此处报 0。",
        }

    @staticmethod
    def _tokens_by_kind(calls_detail: list[dict]) -> dict[str, dict]:
        """把逐调用明细按用途聚合出 token 小计（供"哪个阶段最花钱"直接可读）。"""
        out: dict[str, dict] = {}
        for c in calls_detail:
            k = c.get("kind") or "unknown"
            slot = out.setdefault(
                k, {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0,
                    "total_tokens": 0})
            slot["calls"] += 1
            slot["prompt_tokens"] += c["prompt_tokens"]
            slot["completion_tokens"] += c["completion_tokens"]
            slot["total_tokens"] += (c["prompt_tokens"] + c["completion_tokens"])
        return out


# ---------------- 章节体系 ----------------
#: 规范章节键（顺序即"文档自然顺序"，用于结构清单展示）
SECTION_ORDER: tuple[str, ...] = (
    "title", "abstract", "keywords", "introduction", "methods",
    "results", "results_discussion", "discussion", "body", "conclusion",
    "limitations", "back_matter", "references", "unknown",
)

#: 规范键 → 中文名（注入模型的是中文，便于模型与用户对齐）
SECTION_NAMES: dict[str, str] = {
    "title": "标题",
    "abstract": "摘要",
    "keywords": "关键词",
    "introduction": "引言",
    "methods": "材料与方法",
    "results": "结果",
    "results_discussion": "结果与讨论",
    "discussion": "讨论",
    "body": "正文主体（未归入特定章节）",
    "conclusion": "结论",
    "limitations": "局限性",
    "back_matter": "文末信息（作者贡献/基金/利益冲突等）",
    "references": "参考文献",
    "unknown": "未识别章节",
}

#: 任务意图 → 章节优先级（越靠前越先取块）
INTENT_ORDER: dict[str, tuple[str, ...]] = {
    # 科研质量审查：方法/结果/讨论/局限是证据主体
    "review": ("limitations", "discussion", "results", "results_discussion",
               "methods", "conclusion", "abstract", "introduction", "body"),
    # 方法分析
    "methods": ("methods", "results", "results_discussion", "discussion",
                "abstract", "introduction", "conclusion", "limitations", "body"),
    # 结果分析
    "results": ("results", "results_discussion", "discussion", "methods",
                "abstract", "conclusion", "limitations", "introduction", "body"),
    # 文献总结
    "summary": ("abstract", "conclusion", "results", "results_discussion",
                "discussion", "introduction", "methods", "limitations", "body"),
    # 通用
    "general": ("abstract", "introduction", "methods", "results",
                "results_discussion", "discussion", "conclusion", "limitations",
                "body"),
}

#: 意图识别的关键词（纯规则，按优先级从上到下匹配；"review" 最优先——
#: 用户问"是否严谨/有无偏倚"时应把方法/结果/局限排到最前）。
_INTENT_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("review", (
        "质量审查", "科研质量", "审查", "评审", "批判", "评价", "严谨", "可信",
        "是否充分", "是否支持", "是否合理", "是否匹配", "偏倚", "混杂", "证据缺口",
        "局限性是否", "设计是否", "论证",
    )),
    ("methods", (
        "研究方法", "方法学", "实验条件", "实验设计", "表征", "手段", "仪器",
        "材料与", "配比", "怎么做的", "如何制备", "技术路线",
    )),
    ("results", (
        "结果数据", "主要结果", "重要结果", "具体数值", "强度", "模量", "数据有哪些",
        "结果是什么", "结果如何",
    )),
    ("summary", (
        "总结", "综述", "摘要", "概述", "讲了什么", "主要内容", "研究现状", "梳理",
    )),
)


def detect_intent(goal: str) -> str:
    """按关键词判定任务意图（纯规则，不调模型）。

    这不是"理解语义"，而是把**用户明确说出的动作词**映射到章节优先级；
    判不出时落到 ``general``（覆盖式阅读），不猜、不编。
    """
    text = (goal or "").lower()
    if not text.strip():
        return "general"
    for intent, words in _INTENT_RULES:
        if any(w.lower() in text for w in words):
            return intent
    return "general"


# ---------------- 标题识别（编号式 / 不加编号式） ----------------
#: 编号式标题：`1.` / `4.1.` / `2.1.1.` + 空格 + 标题（标题长度受限，避免误吃正文行）
_NUMBERED_HEADING_RE = re.compile(r"^(\d{1,2}(?:\.\d{1,3}){0,3})\.\s+(\S.{0,110})$")
#: 非标题前缀：图表题注 / 表列名 / 数据行
_NON_HEADING_RE = re.compile(
    r"^(?:table|figure|fig\.?|scheme|chart|eq\.?|equation|appendix\s+[a-z])\s*\d",
    re.I,
)
#: 纯数据行（只有数字、单位符号、标点）——不是标题
_DATA_LINE_RE = re.compile(r"^[\d\s.,;:±%()\[\]{}<>/\\\-–—+=×*|°'\"°]+$")
#: 参考文献条目行（`12.` 或 `12. Author, A.`）——用于把表格里的 `References` 列名区分开
_REF_ENTRY_RE = re.compile(r"^\d{1,3}\.\s*(?:\S.*)?$")

#: 不加编号的标题 → 规范键（小写匹配，先剥去尾部冒号）
_UNNUMBERED_HEADS: tuple[tuple[str, str], ...] = (
    ("abstract", "abstract"),
    ("keywords", "keywords"),
    ("key words", "keywords"),
    ("introduction", "introduction"),
    ("background", "introduction"),
    ("materials and methods", "methods"),
    ("materials & methods", "methods"),
    ("methods and materials", "methods"),
    ("methodology", "methods"),
    ("methods", "methods"),
    ("experimental section", "methods"),
    ("experimental", "methods"),
    ("procedures", "methods"),
    ("study design", "methods"),
    ("results and discussion", "results_discussion"),
    ("results and discussions", "results_discussion"),
    ("results", "results"),
    ("findings", "results"),
    ("discussion", "discussion"),
    ("conclusions and future scopes", "conclusion"),
    ("conclusions and future work", "conclusion"),
    ("conclusions", "conclusion"),
    ("conclusion", "conclusion"),
    ("concluding remarks", "conclusion"),
    ("summary", "conclusion"),
    ("limitations", "limitations"),
    ("references", "references"),
    ("bibliography", "references"),
    ("author contributions", "back_matter"),
    ("funding", "back_matter"),
    ("acknowledgments", "back_matter"),
    ("acknowledgements", "back_matter"),
    ("conflicts of interest", "back_matter"),
    ("conflict of interest", "back_matter"),
    ("data availability statement", "back_matter"),
    ("institutional review board statement", "back_matter"),
    ("informed consent statement", "back_matter"),
    ("abbreviations", "back_matter"),
    ("ethics statement", "back_matter"),
)

#: 标题关键词 → 规范键（用于**编号式**标题，如 `3. Characteristics of Waste`）。
#:
#: ⚠️ **这里只许放"方法学本名"，不许放"主题论述常用词"**（2026-11-20 修复，
#: 原规则是真实缺陷，不是保守选择）。原表把 ``material`` / ``characteristic`` /
#: ``preparation`` / ``design of`` / ``test set`` / ``measurement`` 也当成 methods
#: 信号，于是综述论文的**实质章节**被整批吞掉——实测两篇真实论文：
#:
#: - 4078 ``4. The Use of Biowaste in the Production of Building Materials``（含 material）、
#:   ``3. Characteristics of Waste``（含 characteristic）、
#:   ``2. Building Material Management—The Selection of Raw Materials and Production``；
#: - 4542 ``2. Categories of Different Alternative Materials``、
#:   ``5. Material Processing and Pretreatment``。
#:
#: 这些章节讲的是**别人的研究怎么用这些废料**，属主题论述，不是本文的材料与方法。
#: 误判后果是级联的：关键词吐出 methods → :func:`_resolve_by_hierarchy` 的
#: dominant 规则把剩余未识别顶层标题也并入 methods → 层级继承扩散到全部子节，
#: 最终 4078 的 6/6、4542 的 4/4 个顶层章节**全部**成了"材料与方法"，
#: 140/212 与 94/193 个块挂着错误章节标签（"依据来源"显示成"材料与方法"）。
#:
#: 现在认不出的编号标题**如实回落 ``body``**（正文主体），
#: 由 :func:`_priority_keys` 按**实际内容占比**决定它是否承担证据主体角色——
#: 既不硬塞进 methods，也不会因为它叫 body 就拿不到预算。
_TITLE_KEYWORD_RULES: tuple[tuple[tuple[str, ...], str], ...] = (
    (("limitation", "研究不足", "局限"), "limitations"),
    (("reference", "bibliograph"), "references"),
    (("author contribution", "conflict", "funding", "acknowledg",
      "data availability", "abbreviation"), "back_matter"),
    (("results and discussion", "results & discussion"), "results_discussion"),
    (("result", "finding"), "results"),
    (("discussion",), "discussion"),
    (("conclusion", "summary", "concluding", "future", "outlook", "perspective"), "conclusion"),
    # ↓ 强方法学信号：只认"方法学本名"，不认"方法学爱用的名词"
    (("materials and methods", "materials & methods", "methods and materials",
      "methodology", "method", "experimental", "procedure",
      "characterization", "characterisation", "sample preparation",
      "test methods", "instrument"),
     "methods"),
    (("introduction", "background", "overview"), "introduction"),
)

#: 弱方法学词 → **只允许"整标题精确匹配"**（``2. Materials`` / ``3. Sample Preparation``）。
#:
#: 为什么必须单列一套而不是并进 :data:`_TITLE_KEYWORD_RULES`：这些词在**主题论述标题**
#: 里极常见，一旦允许"包含即匹配"就会重演本次修复的缺陷——实测反例
#: ``5. Material Processing and Pretreatment``（含 material）、
#: ``2. Categories of Different Alternative Materials``（含 materials）、
#: ``3. Characteristics of Waste``（含 characteristics）都会被吞成"材料与方法"。
#: 但短命名的方法章节（MDPI 研究论文里 ``2. Materials`` 很常见）也真实存在，
#: 若一概不认，这些章节会错落到 ``body``。折中口径 = **整标题相等**：
#: 这是明确的方法章节命名惯例，不含任何主题词，精度足够高。
_METHODS_EXACT_TITLES: frozenset[str] = frozenset({
    "materials", "material", "raw materials", "materials and methods",
    "materials & methods", "methods and materials", "material and methods",
    "method", "methods", "methodology", "research methods", "research method",
    "experimental", "experiment", "experiments", "experimental methods",
    "experimental section", "materials and experimental methods",
    "sample preparation", "samples preparation", "samples and methods",
    "preparation", "preparations", "measurement", "measurements",
    "measurement methods", "test methods", "testing", "testing methods",
    "characterization", "characterisation", "materials and characterization",
})


def _classify_unnumbered(line: str) -> str | None:
    """判定"不加编号的标题行"（``Abstract:`` / ``References`` / ``Results and Discussion``）。

    **只做整行精确匹配**（允许"标题 + 冒号 + 极短括注"）：
    若放宽为关键词包含，正文里 ``...cement-based building materials...`` 这类
    普通句子会因含 ``material`` 被误判成"材料与方法"（实测踩到，一篇 27 页论文
    被识别出 60 多个假标题，结构清单完全失效）。
    """
    text = (line or "").strip()
    if not text or len(text) > 90:
        return None
    low = text.lower().rstrip(":：").strip()
    # 整行就是标题，或"标题：极短括注"（MDPI 的 `Abstract:` / `Keywords:`）
    for head, key in _UNNUMBERED_HEADS:
        if low == head:
            return key
        if low.startswith(head + ":") or low.startswith(head + "："):
            if len(low) - len(head) <= 30:
                return key
    return None


def _norm_title(title: str) -> str:
    """标题归一：去编号残留、去首尾标点、压缩空白、转小写（用于**整标题精确匹配**）。"""
    t = (title or "").strip()
    t = re.sub(r"^\d{1,2}(?:\.\d{1,3}){0,3}\.?\s*", "", t)
    t = t.strip(" :：.-–—\t")
    t = re.sub(r"\s+", " ", t)
    return t.lower()


def _classify_numbered(title: str) -> str | None:
    """判定"编号式标题"（``4.2. Use of Hemp Fiber Waste``）的**关键词**归属。

    编号前缀本身就是强信号（正文行极少以 ``数字.`` 开头），
    因此这里可以用**关键词包含**判定章节归属；仍先试整行精确匹配，
    避免 ``3. Summary`` 被 ``method`` 之类的词带偏。

    返回 ``body`` 表示"标题认出来了，但关键词归不了类"——那类章节
    （如 ``3. Characteristics of Waste``）是**实质正文**，必须参与取块，
    只是不硬塞进"结果/讨论"某个筐里（见 :func:`_resolve_by_hierarchy`）。

    ⚠️ **本次修复的两处真实误判**（2026-11-20）：

    ① 关键词表原先含 ``material``/``characteristic``/``preparation`` 等主题论述常用词，
       使综述的实质章节整批变成"材料与方法"（详见 :data:`_TITLE_KEYWORD_RULES` 注释）。
       现在这些词只在**整标题精确匹配**时才认（:data:`_METHODS_EXACT_TITLES`）。
    ② ``limitation`` 原先无条件归 ``limitations``，而 ``6. Conclusions and Limitations`` /
       ``6. Conclusion and Future Research`` 这类标题主语是**结论**。归属错会让
       "局限性"队列凭空多出一大批结论块、并挤掉真正的结论内容。现在只在
       **标题以 limitations 为主语**（不含 conclusion/summary/future/outlook）时才判局限性。
    """
    exact = _classify_unnumbered(title)
    if exact:
        return exact
    low = (title or "").strip().lower()
    if not low:
        return None
    norm = _norm_title(title)
    if norm in _METHODS_EXACT_TITLES:
        return "methods"

    has_lim = "limitation" in low or "研究不足" in low or "局限" in low
    has_concl = any(w in low for w in ("conclusion", "summary", "concluding",
                                       "future", "outlook", "perspective"))
    # 以 limitation 起头 → 局限章（``7. Limitations and Future Work``，
    # 虽有 future 但主语是局限性；由本组专项测试抓出的真实误判）。
    if has_lim and norm.startswith(("limitation", "局限", "研究不足")):
        return "limitations"
    if has_lim and not has_concl:
        return "limitations"
    if has_lim and has_concl:
        # 结论与局限并提且**结论在前**（``8. Conclusions and Limitations``）：
        # 以"结论"为主（局限性内容仍会在正文里被 review 意图取到，
        # 而结论章漏判会让整个结论拿不到预算）。
        return "conclusion"

    for words, key in _TITLE_KEYWORD_RULES:
        if any(w in low for w in words):
            return key
    return "body"


def _resolve_by_hierarchy(entries: list[dict]) -> None:
    """子节跟随父节做**层级继承**，就地修正每条编号标题的 ``key``。

    这里原本还有一步"主类目判定"（顶层 methods 占比 ≥ 2/3 时把残余 ``body``
    顶层标题**整批**改成 ``methods``），**本轮已删除**——它是真实缺陷：

    - 触发条件太容易满足。4078 的 ``4. The Use of Biowaste...`` 因含
      ``material`` 先被误判成 methods，加上 ``2./5./6./7.`` 一起凑够 2/3，
      于是 ``3. Characteristics of Waste`` 这类残余标题被整批并入 methods；
    - 影响面被层级继承放大。顶层一改，``4.1``/``5.1``–``5.5`` 等**全部子节**跟着走，
      最终 4078 的 6/6 个顶层章节、整篇 140/212 块都成"材料与方法"；
    - 更根本地，它**用统计多数去覆盖逐条判定**：即使某条标题的关键词判定是对的，
      也会被"多数派"推翻。这与"逐条如实识别、认不出就说认不出"相冲突。

    现在只剩层级继承（可复核的确定性规则，且**不改变任何顶层标题的 key**）：
    子节标题里的词（``4.2. Use of Hemp Fiber Waste`` 的 ``Fiber``）不再参与二次判定，
    直接跟随父节，避免同一章节被拆成两类。
    """
    if not entries:
        return
    prefix_key: dict[str, str] = {}
    for e in sorted(entries, key=lambda x: (x["page"], x["offset"])):
        if e["kind"] != "number":
            continue
        path = e["path"]
        parent = path.rsplit(".", 1)[0] if "." in path else ""
        if parent and prefix_key.get(parent):
            e["key"] = prefix_key[parent]
        prefix_key[path] = e["key"]


def _is_heading_candidate(title: str) -> bool:
    """编号式标题的假阳性过滤。"""
    t = (title or "").strip()
    if not t or len(t) > 110:
        return False
    if _NON_HEADING_RE.match(t) or _DATA_LINE_RE.match(t):
        return False
    if not re.search(r"[A-Za-z\u4e00-\u9fff]", t):
        return False
    # 参考文献条目常含大量分号与年份，不像标题
    if t.count(";") >= 3:
        return False
    # 标题不应以句号结尾（正文句 / 参考文献条目常见）
    if t.endswith(".") and len(t) > 40:
        return False
    return True


@dataclass
class Heading:
    """一个章节标题在文档中的位置（页码 + 页内字符偏移）。"""

    key: str
    name: str
    level: int
    page: int
    offset: int
    heading: str


@dataclass
class Section:
    key: str
    name: str
    level: int
    start_page: int
    end_page: int
    heading: str
    char_count: int = 0
    chunk_count: int = 0

    def to_dict(self) -> dict:
        return asdict(self)


def _page_items(pages) -> list[tuple[int, str]]:
    """把 ``pages`` 归一为 [(页码, 正文)]，兼容 dict / tuple 两种形态。"""
    out: list[tuple[int, str]] = []
    for i, p in enumerate(pages or []):
        if isinstance(p, dict):
            pno = int(p.get("page") or i + 1)
            text = p.get("text") or ""
        else:  # (page, text) 或 (text,)
            if isinstance(p, (tuple, list)) and len(p) >= 2:
                pno, text = int(p[0]), p[1] or ""
            else:
                pno, text = i + 1, str(p or "")
        out.append((pno, text))
    return out


def build_headings(pages, meta_title: str = "") -> list[Heading]:
    """扫描全部页面，返回按文档顺序排列的章节标题。

    识别两类写法：
    - **编号式**（MDPI/Elsevier 常见）：``1. Introduction`` / ``4.2. Use of Hemp Fiber Waste``；
    - **不加编号式**：``Abstract:`` / ``Keywords:`` / ``References`` /
      ``Conclusions and Future Scopes``。

    两者的判定强度刻意不同（实测教训）：
    编号前缀是强信号，可用关键词包含判定归属；不加编号的行必须**整行精确匹配**，
    否则正文里含 ``material`` 的普通句子会被大量误判为"材料与方法"。

    参考文献专项处理（**另一个实测踩到的坑**）：表格列名里也会出现整行
    ``References``（实测 materials-2022-15-4542 第 6/9/10/11 页各有一处表头），
    若照单全收会把正文从第 6 页就切断。因此只认"合格"的候选，见
    :func:`_resolve_references`。

    :param meta_title: 已知题名（如内嵌元数据）。**优先于第 1 页版面扫描**——
        有的刊首页前 30 行是 Citation 块，版面扫描拿不到真题名。
    """
    items = _page_items(pages)
    ref_candidates: list[Heading] = []
    total = len(items)
    title = meta_title or _first_page_title(items)
    found: list[dict] = []
    abs_state = {"open": False, "text": ""}

    for pno, text in items:
        if not text:
            continue
        offset = 0
        for raw in text.split("\n"):
            line = raw.strip()
            line_len = len(raw)
            if line:
                key = None
                level = 1
                kind = "plain"
                path = ""
                m = _NUMBERED_HEADING_RE.match(line)
                if m and _is_heading_candidate(m.group(2)):
                    key = _classify_numbered(m.group(2))
                    level = m.group(1).count(".") + 1
                    kind = "number"
                    path = m.group(1)
                else:
                    key = _classify_unnumbered(line)
                if key:
                    abs_state["open"] = False
                    if key == "references":
                        ref_candidates.append(
                            Heading(key, SECTION_NAMES[key], level, pno, offset, line[:200]))
                    else:
                        found.append({"key": key, "level": level, "kind": kind,
                                      "path": path, "page": pno, "offset": offset,
                                      "heading": line[:200]})
                elif kind == "plain":
                    # MDPI 的摘要常写成 ``Abstract: The construction...``——
                    # 标题与正文同行，且有续行。这里把首行与续行累积起来，
                    # 遇到下个标题即封口（只用于结构展示，不参与取块）。
                    m_abs = re.match(r"^Abstract\s*[:：]\s*(.*)$", line, re.I)
                    if m_abs and not abs_state["open"] and not abs_state["text"]:
                        found.append({"key": "abstract", "level": 1, "kind": "plain",
                                      "path": "", "page": pno, "offset": offset,
                                      "heading": "Abstract"})
                        abs_state["open"] = True
                        abs_state["text"] = m_abs.group(1).strip()
                    elif abs_state["open"] and abs_state["text"]:
                        abs_state["text"] += " " + line
            offset += line_len + 1

    _resolve_by_hierarchy(found)
    heads = [Heading(e["key"], SECTION_NAMES.get(e["key"], e["key"]), e["level"],
                     e["page"], e["offset"], e["heading"]) for e in found]
    heads.extend(_resolve_references(ref_candidates, items, total))
    # 保证第 1 页有"标题"锚点：题名不是章节，但缺了它结构清单会从"摘要"开始，
    # 用户看不出这是哪篇文献。仅在**正文里确实没识别到 title 段**时补，
    # 避免同一篇文献出现两行"标题"。
    if title and not any(h.key == "title" for h in heads):
        heads.insert(0, Heading("title", SECTION_NAMES["title"], 0, 1, 0, title))
    if not heads and items and items[0][1].strip():
        heads.append(Heading("title", SECTION_NAMES["title"], 0, items[0][0], 0, ""))
    return heads


def _looks_like_reference_entry(line: str) -> bool:
    return bool(_REF_ENTRY_RE.match((line or "").strip()))


def _resolve_references(candidates: list[Heading], items, total: int) -> list[Heading]:
    """在多处 ``References`` 候选中挑出**真正的**参考文献章节起点。

    判据（任一满足即合格，取最后一处合格者）：
    ① 紧随其后的非空行像参考文献条目（``12.`` 或 ``12. Author…``）；
    ② 位于文档末段（倒数 2 页内）。
    """
    qualified: list[Heading] = []
    for h in candidates:
        nxt = _next_nonempty_line(items, h.page, h.offset)
        if _looks_like_reference_entry(nxt) or h.page >= max(1, total - 2):
            qualified.append(h)
    return [qualified[-1]] if qualified else []


def _next_nonempty_line(items, page: int, offset: int) -> str:
    """取 (page, offset) **所在行之后**的第一个非空行。

    ``offset`` 是标题行的**起始**偏移，因此必须按行偏移跳过这一行本身
    （早期版本用 ``text[offset+1:]``，恰好切在标题词中间，
    于是 ``References`` 的下一个"非空行"变成了 ``eferences``，
    导致参考文献章节永远识别不到——实测踩到并修正）。
    """
    for pno, text in items:
        if pno < page:
            continue
        pos = 0
        for raw in text.split("\n"):
            line_start = pos
            pos += len(raw) + 1
            if pno == page and line_start <= offset:
                continue
            s = raw.strip()
            if s:
                return s
    return ""


def headings_to_sections(headings: list[Heading], page_count: int) -> list[Section]:
    """把标题序列压成章节（每段的 end_page = 下一段起始页）。

    ⚠️ ``char_count`` / ``chunk_count`` 在这里**刻意留 0**：此刻还没切块，
    任何数字都是编的。真实值由 :func:`fill_section_stats` 在切块完成后回填
    （原先这两个字段从未被填充，是"字段存在但恒为 0"的哑字段——实测发现）。
    """
    out: list[Section] = []
    for i, h in enumerate(headings):
        next_page = headings[i + 1].page if i + 1 < len(headings) else page_count
        out.append(Section(
            key=h.key, name=h.name, level=h.level,
            start_page=h.page, end_page=max(h.page, next_page),
            heading=h.heading,
        ))
    return out


def fill_section_stats(sections: list[Section], blocks: list[EvidenceBlock],
                       headings: list[Heading] | None = None) -> None:
    """按**真实切块**回填每个章节的 ``chunk_count`` / ``char_count``（就地）。

    口径：按 :func:`_attribute` 的块级归属统计。**必须定位到"具体哪一个章节"**，
    不能按章节类别（``key``）汇总——同一类别可能对应多个章节实体
    （实测 4078 的 ``body`` 有 17 个章节实体），按类别汇总会让每一行都显示
    全类别的合计（140 块/85218 字符），用户看不出"哪个章节真正有内容"。
    这正是 :func:`_attribute` 额外记录 ``Heading`` 下标（``EvidenceBlock.heading_index``）
    的原因。

    未提供 ``headings``（或下标缺失）时退回按类别汇总，并在文档里说明这一退化。
    """
    if not sections:
        return
    by_idx: dict[int, list[int]] = {}
    by_key: dict[str, list[int]] = {}
    for b in blocks:
        slot_k = by_key.setdefault(b.section, [0, 0])
        slot_k[0] += 1
        slot_k[1] += int(b.chars or 0)
        hi = int(getattr(b, "heading_index", -1))
        if hi >= 0:
            slot = by_idx.setdefault(hi, [0, 0])
            slot[0] += 1
            slot[1] += int(b.chars or 0)

    # 章节实体 → Heading 下标：(start_page, heading) 唯一确定一段
    pos: dict[tuple[int, str], int] = {}
    if headings:
        for i, h in enumerate(headings):
            pos.setdefault((h.page, h.heading), i)

    for s in sections:
        idx = pos.get((s.start_page, s.heading), -1)
        if idx >= 0 and idx in by_idx:
            s.chunk_count, s.char_count = by_idx[idx]
        else:
            s.chunk_count, s.char_count = by_key.get(s.key, [0, 0])


# ---------------- 文档画像 ----------------
_REVIEW_HINT_RE = re.compile(r"\breview\b|systematic review|综述|literature review", re.I)


@dataclass
class DocProfile:
    filename: str
    page_count: int
    char_count: int
    title: str
    doc_type: str                        # review / research / unknown
    mode: str                            # sectioned / page_sample / no_text
    sections: list[Section] = field(default_factory=list)
    requires_ocr: bool = False
    pages_without_text: list[int] = field(default_factory=list)
    truncated: bool = False
    caveats: list[str] = field(default_factory=list)

    def section_of(self, key: str) -> Section | None:
        for s in self.sections:
            if s.key == key:
                return s
        return None

    def has(self, *keys: str) -> bool:
        present = {s.key for s in self.sections}
        return any(k in present for k in keys)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["sections"] = [s.to_dict() for s in self.sections]
        return d


#: **元数据噪声行**（MDPI 的 Citation 块、投稿流程/许可信息）。
#: 实测：4542 的首页把整段 ``Citation: Neitzel, N.; …`` 当成题名，真正题名在其后
#: 30 行处——用它当题名等于告诉模型"这是另一篇文献"。这些行**无论长短都是噪声**。
_PAGE1_META_NOISE_RE = re.compile(
    r"^(?:citation|academic editor|received|revised|accepted|published|"
    r"publisher['’]s note|copyright|licensee|this article is|distributed|"
    r"under the|attribution|\u00a9|https?://|www\.)",
    re.I,
)
#: **期刊栏目名/版式名**（``materials`` / ``Review`` / ``Article``）。
#: **只在整行很短时才算噪声**——否则会把 ``Review of …`` / ``Materials and …``
#: 这类**真实题名开头**一起吃掉（题名以期刊名/栏目名开头并不罕见）。
_PAGE1_JOURNAL_NOISE_RE = re.compile(
    r"^(?:materials|article|communication|review|editor|guest editor|"
    r"journal|volume|issue|doi|open access|erratum|correction|retraction)\b",
    re.I,
)
#: **许可/版权条款的任意位置关键词**：这些声明会换行成多片
#: （``with regard to jurisdictional claims in`` / ``conditions of the Creative Commons``），
#: 逐行前缀匹配拦不住，必须按内容词拦。
_PAGE1_LEGAL_RE = re.compile(
    r"creative\s*commons|licen[cs]e|all rights reserved|jurisdictional|"
    r"permissions?|legal code|published maps|institutional af|"
    r"terms and conditions",
    re.I,
)
#: 单行版式噪声的最大长度（``materials`` / ``Review`` 这类栏目名）。
_PAGE1_ONE_LINE_NOISE_MAX = 25
#: 多行版式/许可声明块的结束标志（行以句终标点收尾）。
_PAGE1_NOISE_END_RE = re.compile(r"[.;:]\s*$")
#: 单 token 的 DOI 后缀行（``ma15134542``）——不是题名
_PAGE1_DOI_TOKEN_RE = re.compile(r"^[a-z]{0,4}\d{6,}[a-z]?$", re.I)
#: **断词续行残片**：PDF 排版在行尾拆词（``institutional afﬁl-`` / ``iations.``），
#: PyMuPDF 逐行提取后会留下 ``iations.`` 这种孤立小写片段。它不是任何题名，
#: 但会被"累积题名行"逻辑拼进题名开头（实测 4542 就拼出了 ``iations. Alternative…``）。
_PAGE1_WORD_FRAGMENT_RE = re.compile(r"^[a-z]{2,14}\.$")
#: 引用块尾行（``Review. Materials 2022, 15, 4542.``）
_PAGE1_CITATION_TAIL_RE = re.compile(r"\b\d{4},\s*\d+,\s*\d+\b")
#: 作者行信号：姓名 + 上标数字/星号（``Nicolas Neitzel 1`` / ``…Białowiec 1,*``）
_PAGE1_AUTHOR_RE = re.compile(
    r"[A-Za-z\u00c0-\u024f'\-]{2,}\s*\d(?:\s*,\s*\d+)*(?:\s*,\s*\*)?\s*$"
)


def _is_page1_noise(line: str) -> bool:
    """第 1 页的"非题名"行判定（期刊页眉 / 元数据 / 栏目名 / 许可声明）。

    分三档，精度优先：
    ① **元数据行**（``Copyright:`` / ``Citation:`` / ``https://…``）→ 总是噪声；
    ② **许可条款内容**（任意位置出现 ``Creative Commons`` / ``License``）→ 噪声；
    ③ **期刊栏目名** → 仅在整行 ≤ 25 字符时才算噪声（长行可能是题名开头）。
    """
    s = (line or "").strip()
    if not s:
        return True
    if _PAGE1_META_NOISE_RE.match(s) or _PAGE1_DOI_TOKEN_RE.match(s):
        return True
    if _PAGE1_WORD_FRAGMENT_RE.match(s):
        return True
    if _PAGE1_LEGAL_RE.search(s):
        return True
    if len(s) <= _PAGE1_ONE_LINE_NOISE_MAX and _PAGE1_JOURNAL_NOISE_RE.match(s):
        return True
    if re.match(r"^(?:materials|www\.|https?://|\d+\s+of\s+\d+)", s, re.I):
        return True
    return False


def _looks_like_page1_author(line: str) -> bool:
    """判定"作者/单位行"——题名到此为止（再往后是署名与通讯地址，不是题名）。

    只用**两类高精度信号**，避免误伤题名本身：
    ① 姓名后紧跟上标数字/星号（``Nicolas Neitzel 1``、``…1,*``）；
    ② 含 ``@`` 或单位名（Department / University / Institute…）。

    ⚠️ **刻意不认"含 and/& 且首字母大写"这类宽判据**：4078 的题名本身就有
    ``The Reuse of Biomass and Industrial Waste…``，宽判据会把它当作者行，
    题名在第 1 行就被截断——这正是"宁可少一条规则，不要一条会误伤的规则"。
    """
    s = (line or "").strip()
    if not s or len(s) > 160:
        return False
    if "@" in s:
        return True
    if re.search(r"\b(?:university|department|institute|faculty|school of|"
                 r"academy|college|laborator|correspondence)\b", s, re.I):
        return True
    return bool(_PAGE1_AUTHOR_RE.search(s))


def _metadata_title(items_pages) -> str:
    """从 PDF 内嵌元数据取题名（**优先于版面扫描**）。

    实测依据：4542 的内嵌 ``title`` 是
    ``Alternative Materials from Agro-Industry for Wood Panel Manufacturing—A Review``
    ——与正文题名逐字一致，而版面扫描（该刊首页前 30 行是 Citation 块）很难稳定还原。
    4078 没有内嵌 ``title``，此时返回空串由版面扫描兜底。
    """
    if not items_pages:
        return ""
    meta = items_pages.get("metadata") or {}
    t = str(meta.get("title") or "").strip()
    t = re.sub(r"\s+", " ", t)
    if not t:
        return ""
    low = t.lower()
    if len(t) < 10 or len(t) > 400:
        return ""
    # 排除"被当成 title 存进去的版本号/文件名/期刊名"等无效值
    if _is_page1_noise(t):
        return ""
    if re.search(r"\.(?:pdf|docx?|tex|indd)$", low):
        return ""
    if "untitled" in low or not re.search(r"[A-Za-z]{3}", t):
        return ""
    return t


def _first_page_title(items: list[tuple[int, str]], result: dict | None = None) -> str:
    """提取题名（纯展示用，不参与章节判定）。**先查内嵌元数据，再扫描第 1 页**。

    版面扫描做法：逐行扫描第 1 页，跳过**元数据/版式噪声**与页眉，累积题名行，
    遇作者行 / 摘要 / 已识别标题即停；并剔除期刊页眉与 DOI。
    它只是给模型和用户一个"这是哪篇文献"的锚点，判错也不影响证据选取。

    ⚠️ **三处实测缺陷（2026-11-20 修复）**：
    ① 扫描窗口只有前 24 行。4542 的题名在第 29–32 行（前面是 8 行 Citation 块
       + 投稿流程信息），窗口内根本没有题名，于是把 Citation 块当成了题名。
       现放宽到前 60 行，并在有内嵌元数据时**直接采用元数据**（更权威）。
    ② 原先不认作者行，4078 把 4 行题名**加上作者署名行**拼进题名。
       现在遇作者行即停（见 :func:`_looks_like_page1_author`）。
    ③ 原先的"噪声块跳过"没有终止条件，从首页第一行
       ``Materials 2022, 15, 4078. https://…``（含句点）就开启块模式，
       直到 ``www.mdpi.com/journal/materials`` 才结束，然后 ``Review`` 又开启一次，
       **把 4 行题名整块吃掉**。现在改为：长噪声行**只跳自身**，
       绝不进入块模式——块模式的唯一入口是 ``Citation:``（有明确终止标志）。
    """
    if result:
        meta_title = _metadata_title(result)
        if meta_title:
            return meta_title[:280]
    if not items:
        return ""
    lines = [l.strip() for l in items[0][1].split("\n") if l.strip()]
    picked: list[str] = []
    in_citation = False
    for l in lines[:60]:
        low = l.lower()
        if in_citation:
            # Citation 块是被引格式（重复作者名与期刊信息），不是题名；
            # 见到引用尾行（``… 2022, 15, 4542.``）即结束跳过。
            if _PAGE1_CITATION_TAIL_RE.search(l):
                in_citation = False
            continue
        if low.startswith("citation"):
            in_citation = True
            continue
        if low.startswith("abstract") or _classify_unnumbered(l):
            break
        if _is_page1_noise(l):
            continue
        if re.match(r"^(?:materials|www\.|https?://|\d+\s+of\s+\d+)", low):
            continue
        if re.search(r"@|university|department of|institute of|institute for|"
                     r"academy of|poland|china|sweden|sp\. z o\.o|"
                     r"correspondence", low):
            continue
        if _looks_like_page1_author(l):
            break
        if len(l) < 8:
            continue          # 期刊栏目名（``Review`` / ``Article``）等短行
        picked.append(l)
        if len(" ".join(picked)) > 240:
            break
    return " ".join(picked)[:280]


def build_profile(result: dict, filename: str = "") -> DocProfile:
    """从 ``parse_pdf`` 的结果构造文档画像（含章节、类型、限定说明）。"""
    pages = _page_items(result.get("pages") or [])
    page_count = int(result.get("page_count") or len(pages))
    char_count = int(result.get("text_char_count") or 0)
    items = pages
    meta_title = _metadata_title(result)
    headings = build_headings(items, meta_title)
    sections = headings_to_sections(headings, page_count)
    title = meta_title or _first_page_title(items)

    requires_ocr = bool(result.get("requires_ocr"))
    head_text = title + " " + " ".join(
        items[i][1][:1500] for i in range(min(2, len(items)))
    )
    if _REVIEW_HINT_RE.search(head_text):
        doc_type = "review"
    elif any(s.key in ("methods", "results", "results_discussion") for s in sections):
        doc_type = "research"
    else:
        doc_type = "unknown"

    effective = [s for s in sections if s.key not in ("references", "back_matter", "title")]
    if requires_ocr or not any(t.strip() for _, t in items):
        mode = "no_text"
    elif len(effective) >= 2:
        mode = "sectioned"
    else:
        mode = "page_sample"

    caveats: list[str] = []
    if requires_ocr:
        caveats.append(
            "该 PDF 未检测到可检索文本层（扫描版/图片型），本系统不执行 OCR，"
            "因此**没有任何正文证据**可供分析。"
        )
    if result.get("pages_without_text_layer"):
        caveats.append(
            "第 " + "、".join(str(p) for p in result["pages_without_text_layer"])
            + " 页缺少文本层（可能是扫描图片），这些页未纳入证据。"
        )
    if result.get("text_truncated"):
        caveats.append(
            "正文超过解析返回上限（200000 字符），文档**末尾已被截断**，"
            "截断之后的内容未纳入证据。"
        )
    if mode == "page_sample":
        caveats.append(
            "未识别出足够的章节结构，已**降级为逐页采样**："
            "证据按页均匀选取，**页码仍为原文页码**，"
            "但不再按「方法/结果/讨论」的优先级排序。"
        )
    if doc_type == "review":
        caveats.append(
            "该文献判定为**综述（Review）**：综述本身通常不含自做实验，"
            "其中的方法、配比与数值多为**转引**他人研究，引用时必须标明「转引」，"
            "不得当作本文原创数据。"
        )
    return DocProfile(
        filename=filename or str(result.get("filename") or ""),
        page_count=page_count, char_count=char_count, title=title,
        doc_type=doc_type, mode=mode, sections=sections,
        requires_ocr=requires_ocr,
        pages_without_text=list(result.get("pages_without_text_layer") or []),
        truncated=bool(result.get("text_truncated")),
        caveats=caveats,
    )


# ---------------- 证据选取 ----------------
@dataclass
class EvidenceBlock:
    page: int
    section: str
    section_name: str
    text: str
    chunk_index: int
    chars: int
    exact: bool = True          # 页内偏移是否精确定位（否则为页级归属）
    has_number: bool = False
    #: 归属到的 ``Heading`` 在标题序列中的下标（-1 = 归属不了）。
    #: 用于"每个章节实体各自多少块"的统计——同一 ``section`` 类别可有多个章节实体
    #: （如 ``body``），只按类别汇总会把合计显示到每一行（见 :func:`fill_section_stats`）。
    heading_index: int = -1


@dataclass
class EvidencePack:
    blocks: list[EvidenceBlock] = field(default_factory=list)
    budget: int = DEFAULT_CONTEXT_BUDGET
    used: int = 0
    mode: str = "sectioned"
    intent: str = "general"
    total_pages: int = 0
    covered_pages: list[int] = field(default_factory=list)
    total_chunks: int = 0
    dropped_by_budget: int = 0
    attribution_exact: int = 0
    sections_used: list[str] = field(default_factory=list)
    sections_present: list[str] = field(default_factory=list)
    degraded: bool = False
    degrade_reason: str = ""
    estimate_tokens: int = 0
    profile: DocProfile | None = None

    def coverage_ratio(self) -> float:
        if not self.total_pages:
            return 0.0
        return len(self.covered_pages) / self.total_pages

    def to_dict(self) -> dict:
        return {
            "budget": self.budget,
            "used": self.used,
            "mode": self.mode,
            "intent": self.intent,
            "total_pages": self.total_pages,
            "covered_pages": list(self.covered_pages),
            "coverage_ratio": round(self.coverage_ratio(), 4),
            "total_chunks": self.total_chunks,
            "selected_blocks": len(self.blocks),
            "dropped_by_budget": self.dropped_by_budget,
            "attribution_exact": self.attribution_exact,
            "sections_used": list(self.sections_used),
            "sections_present": list(self.sections_present),
            "degraded": self.degraded,
            "degrade_reason": self.degrade_reason,
            "estimate_tokens": self.estimate_tokens,
            "blocks": [
                {"page": b.page, "section": b.section, "chars": b.chars,
                 "chunk_index": b.chunk_index, "exact": b.exact,
                 "has_number": b.has_number}
                for b in self.blocks
            ],
        }

    def to_evidence(self, filename: str = "") -> list[dict]:
        """把选中的证据块转成**与知识库命中同构**的证据条目。

        为什么必须做这件事（实测发现的真实断裂）：
        ``app.collect_evidence`` 只认 ``kind == "kb"`` 的结果，因此 PDF 精读的
        原文块**从不进入证据链**。后果是三重的：
        ① Guard 的引用核查把「（文件名）第N页」判成**伪造依据**——而那是模型
           逐字引自本轮注入的原文块；
        ② 可信度算不到可定位依据，取证充分的回答也拿不到 A 级；
        ③ 界面「依据」区看不到 PDF 原文，用户无法复核页码。

        字段刻意与 kb 命中保持一致（``filename``/``page``/``chunk_index``/
        ``chunk_id``/``text``/``citation``），使 ``_evidence_key`` 去重、
        ``check_citation`` 核对、``render_evidence`` 渲染都能直接复用，
        **不新增第二套证据口径**。页码只用原文页码（``b.page``）。
        """
        fname = filename or (self.profile.filename if self.profile else "")
        out: list[dict] = []
        for b in self.blocks:
            out.append({
                "filename": fname,
                "page": b.page,
                "chunk_index": b.chunk_index,
                "chunk_id": f"{fname}#p{b.page}#{b.chunk_index}",
                "text": b.text,
                "citation": f"{fname} 第{b.page}页",
                "source": "pdf_literature",
                "section": b.section,
                "section_name": b.section_name,
            })
        return out


def _section_key_at(headings: list[Heading], page: int, offset: int) -> tuple[str, int]:
    """返回 (page, offset) 处所属章节：取"起点不晚于该位置"的最后一个标题。

    同时返回该标题的**下标**，供"每个章节实体各多少块"的统计使用
    （只返回 key 会让同类别的多个章节无法区分）。
    """
    key = "unknown"
    idx = -1
    for i, h in enumerate(headings):
        if h.page < page or (h.page == page and h.offset <= offset):
            key = h.key
            idx = i
        else:
            break
    return key, idx


def _attribute(chunks, headings: list[Heading], items) -> tuple[list[EvidenceBlock], int]:
    """把切块结果归属到章节，并记录页内偏移是否精确定位。

    归属为**块级**：块页码来自切块器（= 原始页），块在页内的字符偏移用
    ``str.find`` 配合游标定位（切块带 80 字重叠，故游标允许回退 200 字符）。
    定位失败时退化为"该页最后一个标题"（保守归属），并记为非精确，
    以便在报告里如实给出精确定位比例。
    """
    page_text = {pno: text for pno, text in items}
    cursor: dict[int, int] = {}
    blocks: list[EvidenceBlock] = []
    exact = 0
    for c in chunks:
        pno = c.page
        if pno is None:
            continue
        text = (c.text or "").strip()
        if not text:
            continue
        ptxt = page_text.get(pno, "")
        needle = text
        idx = -1
        if needle and ptxt:
            start = max(0, cursor.get(pno, 0) - 200)
            idx = ptxt.find(needle, start)
            if idx < 0:
                idx = ptxt.find(needle)
            if idx >= 0:
                cursor[pno] = idx + len(needle)
        is_exact = idx >= 0
        if is_exact:
            exact += 1
        key, h_idx = _section_key_at(headings, pno, idx if is_exact else 0)
        blocks.append(EvidenceBlock(
            page=pno, section=key, section_name=SECTION_NAMES.get(key, key),
            text=needle, chunk_index=int(c.chunk_index or 0), chars=len(needle),
            exact=is_exact, has_number=bool(re.search(r"\d", needle)),
            heading_index=h_idx,
        ))
    return blocks, exact


#: 不参与证据选取的章节键。参考文献条目与文末声明**不是**研究证据，
#: 放进预算只会挤占方法/结果/讨论的位置（实测：12000 字符预算里有近 1/4
#: 被参考文献列表吃掉，而它对"方法是否合理"毫无帮助）。
EXCLUDED_EVIDENCE_KEYS: frozenset[str] = frozenset(
    {"references", "back_matter", "keywords"}
)


def _stride_order(n: int) -> list[int]:
    """返回 0..n-1 的**覆盖优先**取序：先中位，再四分位，逐层细分。

    为什么不是顺序取前几个：预算只有 12000 字符（约 17 块），
    而这篇 27 页论文的方法类章节横跨第 3–21 页。若按顺序取，
    19 个块全挤在第 3–5 页——正是被驳斥的"只看开头"换了个壳。
    二分取序让同样 17 个块**铺满整段页码范围**。

    ⚠️ **必须按层（广度优先）展开，不能写成深度优先递归**——实测踩到：
    140 块的 methods 队列用深度优先递归得到的取序是
    ``69, 34, 16, 7, 3, 1, 0, 2, ...``，**一路往低页码钻**，
    前 12 块只覆盖第 3–5 页；预算只有 ~17 块，于是第 13–20 页
    （综述的 ``5.1``–``7`` 节，即生物质/矿物废料复用的实质内容）
    **一块都进不去**——"铺满页码范围"彻底落空。按层展开得到的取序是
    ``69, 34, 104, 16, 51, 86, 121, ...``，第 0 层中点、第 1 层四分位、
    第 2 层八分位，每一步都把剩余区间对半劈开，**同样块数铺得更开**。
    """
    if n <= 0:
        return []
    order: list[int] = []
    level: list[tuple[int, int]] = [(0, n - 1)]
    while level:
        nxt: list[tuple[int, int]] = []
        for lo, hi in level:
            if lo > hi:
                continue
            mid = (lo + hi) // 2
            order.append(mid)
            if lo <= mid - 1:
                nxt.append((lo, mid - 1))
            if mid + 1 <= hi:
                nxt.append((mid + 1, hi))
        level = nxt
    return order


#: 各优先级队列的预算权重（第 1 位最重）。用权重而非"每轮各取一块"，
#: 是因为后者会让低优先队列分到与高优先队列**同等**的预算——
#: 实测：标题/引言/摘要三个队列块数多，等权轮询下把方法类章节挤到只剩 3–4 块，
#: 页码覆盖退回到第 3–6 页。权重让"意图最相关的章节"真正拿到大头预算。
_QUEUE_WEIGHTS: tuple[int, ...] = (5, 3, 2, 1, 1)

#: "未归类正文主体"（``body``）被**提升**为证据主体的块数占比阈值。
#:
#: 为什么需要它（本轮修复连带出来的真问题）：``body`` 是"标题识别出来了、
#: 但关键词归不了类"的**兜底桶**，在 :data:`INTENT_ORDER` 里排在最后（权重 1）。
#: 这在研究型论文里是对的——那种论文的 body 只剩页眉/零散行。
#: 但**综述型论文的实质章节恰好都落在 body**：实测 4078 的 ``2.``–``7.``
#: （含 ``3. Characteristics of Waste`` / ``4. The Use of Biowaste...``）
#: 与 4542 的 ``2.``–``5.`` 都因含主题词（material / characteristic）而无法归入
#: 结果/讨论/方法任何一类——它们**确实**不适合硬塞进某个筐，但**确实是该文主体**
#: （4078 占 140/164 竞争块 = 85%，4542 占 94/124 = 76%）。
#: 若继续按"兜底桶"给 1 份权重，配额只有约 1000 字符（≈1 块），
#: 页码覆盖会从 14/27 掉到个位数——"分类修对了、证据却没了"，
#: 用户拿不到任何实质内容，比错分类更糟。
#:
#: 口径：当 ``body`` 块数占比 ≥ 该阈值时，把它放到**与"材料与方法"相同的
#: 优先级槽位**（见 :func:`_priority_keys`）——不是无脑提前，
#: 而是"按其真实规模，占用主体章应得的槽位"。阈值 0.35 留足余量：
#: 正常研究论文的 body 一般远低于此，不会被提升。
_BODY_PROMOTE_RATIO = 0.35


def _priority_keys(by_key: dict[str, list[EvidenceBlock]], intent: str) -> list[str]:
    """按意图顺序排出参与取块的章节键，并处理"主体章落在 body"的情形。

    返回顺序 = 队列优先级顺序（越靠前拿到越重的 :data:`_QUEUE_WEIGHTS` 配额）。
    唯一一处对 ``INTENT_ORDER`` 的调整就是 :data:`_BODY_PROMOTE_RATIO` 描述的
    ``body`` 提升，且**只在 body 确实承载主体内容时**发生。
    """
    order = INTENT_ORDER.get(intent, INTENT_ORDER["general"])
    keys = [k for k in order if k in by_key]
    for k in SECTION_ORDER:          # 未被优先级覆盖的章节按文档顺序补在后面
        if k in by_key and k not in keys:
            keys.append(k)

    total = sum(len(v) for v in by_key.values())
    body_n = len(by_key.get("body", []))
    if "body" in keys and total and body_n / total >= _BODY_PROMOTE_RATIO:
        keys.remove("body")
        if "methods" in keys:
            keys.insert(keys.index("methods"), "body")
        else:
            # 该文没有可用的 methods 队列：把 body 放到"意图顺序里 methods
            # 槽位之前那些**确实有块**的章节之后"，即不抢占意图最相关的章节。
            slot = order.index("methods") if "methods" in order else len(order)
            pos = sum(1 for k in order[:slot] if k in keys)
            keys.insert(min(pos, len(keys)), "body")
    return keys


def _round_robin(queues: list[list[EvidenceBlock]], budget: int) -> tuple[list[EvidenceBlock], int]:
    """按优先级**配额**分配预算取块，配额剩余再顺位补给后面的队列。

    三条不可让步的口径：
    ① **绝不截断块内文字**——预算装不下整块就丢弃该块（截断会让"逐字原文"
       与"模型摘录"混淆，破坏页码追溯）；
    ② **字数按块计**：一个块要么整块进、要么整块不进，保证证据可逐字核对；
    ③ **覆盖优先取序**（:func:`_stride_order`）：每个队列内部先取中位、再四分位，
       让有限预算铺满该章节的页码范围，而不是只吃开头几块。

    返回 (选中块, 因预算丢弃的块数)。丢弃是真实损失，如实计数上抛。
    """
    prepared: list[list[EvidenceBlock]] = []
    weights: list[int] = []
    for i, q in enumerate(queues):
        if not q:
            continue
        seq = _stride_order(len(q))
        prepared.append([q[j] for j in seq])
        weights.append(_QUEUE_WEIGHTS[min(i, len(_QUEUE_WEIGHTS) - 1)])

    picked: list[EvidenceBlock] = []
    used = 0
    dropped = 0
    total_w = sum(weights) or 1
    leftovers: list[EvidenceBlock] = []

    # 第一轮：按权分配配额，各队列在配额内按覆盖优先取序取块
    for idx, q in enumerate(prepared):
        quota = max(1, int(budget * weights[idx] / total_w))
        q_used = 0
        for blk in q:
            if used >= budget:
                break
            if q_used + blk.chars <= quota and used + blk.chars <= budget:
                picked.append(blk)
                used += blk.chars
                q_used += blk.chars
            else:
                leftovers.append(blk)
    # 第二轮：配额没用完/别队列没用到的，按**原优先级顺序**顺位补齐剩余预算
    for blk in leftovers:
        if used + blk.chars <= budget or not picked:
            picked.append(blk)
            used += blk.chars
        else:
            dropped += 1
    return picked, dropped


def build_evidence_pack(result: dict, filename: str = "", *,
                        goal: str = "", budget: int | None = None,
                        profile: DocProfile | None = None,
                        data: bytes | None = None) -> EvidencePack:
    """按章节优先级 + 预算选取原文证据块（**不做任何模型调用**）。

    :param result: ``parse_pdf`` 的返回字典（含 ``pages``）
    :param goal: 用户任务目标，用于判定意图（决定章节优先级）
    :param budget: 证据字符预算，默认 :data:`DEFAULT_CONTEXT_BUDGET`
    :param data: PDF 原始字节；提供了就走 ``kb.chunk_upload``（与知识库同一套
        切块参数，保证"入库的块"与"分析的块"口径一致）。未提供则退化为按页
        本地切分（页码仍不丢），并在证据包里如实标注降级原因。
    """
    from app.kb import chunk_upload  # 惰性导入：复用既有切块器，避免重复造轮子

    budget = int(budget or DEFAULT_CONTEXT_BUDGET)
    prof = profile or build_profile(result, filename)
    intent = detect_intent(goal)
    items = _page_items(result.get("pages") or [])
    pack = EvidencePack(budget=budget, intent=intent, profile=prof)
    pack.total_pages = prof.page_count
    pack.sections_present = [s.key for s in prof.sections]

    if prof.mode == "no_text":
        pack.degraded = True
        pack.degrade_reason = "PDF 无可检索文本层（扫描版/图片型），无正文可选取"
        pack.mode = "no_text"
        return pack

    chunks = []
    if data:
        try:
            chunks = chunk_upload(prof.filename or "document.pdf", data)
        except Exception as exc:  # noqa: BLE001 - 切块失败即降级，绝不伪造证据
            pack.degraded = True
            pack.degrade_reason = f"切块失败（{str(exc)[:60]}），未选取任何证据"
            pack.mode = "no_text"
            return pack
    if not chunks:
        chunks = _page_pseudo_chunks(items)
        if not data:
            pack.degrade_reason = (
                pack.degrade_reason or "未提供 PDF 原始字节，已按页本地切分（页码保留）"
            )
    pack.total_chunks = len(chunks)
    if not chunks:
        pack.degraded = True
        pack.degrade_reason = pack.degrade_reason or "文档未切出任何文本块"
        pack.mode = "no_text"
        return pack

    headings = build_headings(items, prof.title)
    blocks, exact = _attribute(chunks, headings, items)
    pack.attribution_exact = exact
    # 结构清单里的"该章节多少块/多少字符"必须来自真实切块，不能是估算。
    fill_section_stats(prof.sections, blocks, headings)

    if prof.mode == "page_sample":
        pack.degraded = True
        pack.mode = "page_sample"
        pack.degrade_reason = "未识别出足够章节，已降级为逐页采样（页码保留）"
        groups: dict[int, list[EvidenceBlock]] = {}
        for b in blocks:
            groups.setdefault(b.page, []).append(b)
        queues = [sorted(groups[p], key=lambda b: b.chunk_index)
                  for p in sorted(groups)]
    else:
        pack.mode = "sectioned"
        by_key: dict[str, list[EvidenceBlock]] = {}
        for b in blocks:
            if b.section in EXCLUDED_EVIDENCE_KEYS:
                continue          # 参考文献/文末声明不进证据预算
            by_key.setdefault(b.section, []).append(b)
        keys = _priority_keys(by_key, intent)
        queues = []
        for k in keys:
            # 章节内按覆盖优先取序（先中位、再四分位）——长章节也要铺满页范围，
            # 而不是只取开头几块（否则"只看开头"只是换了个层级）。
            items_ = sorted(by_key[k], key=lambda b: (b.page, b.chunk_index))
            if items_:
                queues.append(items_)

    picked, dropped = _round_robin(queues, budget)
    picked.sort(key=lambda b: (b.page, b.chunk_index))
    pack.blocks = picked
    pack.dropped_by_budget = dropped
    pack.used = sum(b.chars for b in picked)
    pack.covered_pages = sorted({b.page for b in picked})
    seen: list[str] = []
    for b in picked:
        if b.section not in seen:
            seen.append(b.section)
    pack.sections_used = seen
    pack.estimate_tokens = estimate_tokens(pack.used)
    if not picked:
        pack.degraded = True
        pack.degrade_reason = (
            pack.degrade_reason or "预算内未选出任何证据块（文档正文过短或预算过小）"
        )
    return pack


def _page_pseudo_chunks(pages):
    """无原始字节时的兜底：按页文本切分，保证页码不丢。

    仅在调用方拿不到 PDF 字节（如离线纯文本重放）时使用；
    正常链路一律走 ``kb.chunk_upload``（与知识库同一套切块参数）。
    """
    from app.kb import Chunk, _split_text

    out: list[Chunk] = []
    for pno, text in _page_items(pages):
        body = (text or "").strip()
        if not body:
            continue
        for i, piece in enumerate(_split_text(body, 700, 80)):
            out.append(Chunk("document.pdf", "document.pdf", pno, i, piece))
    return out


# ---------------- 观察文本渲染 ----------------
def _fmt_pages(pages: list[int]) -> str:
    """把页码列表压成"1–3, 5"这种紧凑写法。"""
    if not pages:
        return "—"
    pages = sorted(set(pages))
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


def structure_lines(prof: DocProfile, limit: int = 20) -> list[str]:
    """结构清单（章节 + 页码范围 + **真实块数/字符数**），供注入与界面展示。

    ⚠️ 为什么必须带块数/字符数（本轮补全）：只报"章节名 + 页码范围"时，
    "``5. Material Processing and Pretreatment``（第17–19页）被归入某某类"
    是否合理**无从核对**——用户在界面上看不出这个章节到底承载了多少内容。
    补上"24 块 / 16980 字符"后，"这是主体章节还是零散段落"一目了然，
    也是本轮"主题章节曾被整批误归 methods"能被发现并复核的判据。
    这些数字来自 :func:`fill_section_stats`（真实切块统计），未切块时为 0，
    此时**不显示**而不显示成"0 块"（避免把"尚未统计"读成"没有内容"）。
    """
    lines: list[str] = []
    for s in prof.sections[:limit]:
        rng = f"第{s.start_page}页" if s.start_page == s.end_page \
            else f"第{s.start_page}–{s.end_page}页"
        head = (": " + s.heading) if s.heading and s.heading != s.name else ""
        size = (f"，{s.chunk_count} 块/{s.char_count} 字符"
                if s.chunk_count or s.char_count else "")
        lines.append(f"- {s.name}（{rng}{size}）{head}")
    if len(prof.sections) > limit:
        lines.append(f"- （其余 {len(prof.sections) - limit} 项略）")
    return lines


def render_observation(pack: EvidencePack, *, goal: str = "",
                       extra_scaffold: str = "") -> str:
    """把证据包渲染成注入模型的观察文本（**页码只用原文页码**）。

    结构固定为五段，缺一不可：
    1. 文件事实（页数、字符数、题名）；
    2. **任务结构骨架**（可选，如科研质量审查的七维三态）；
    3. 章节结构（代码识别所得，含页码范围与识别模式）；
    4. 证据块（``【pN｜章节】`` + **逐字原文**）；
    5. 使用要求（页码不许自造、数值必须能在块中逐字找到、不得把推断写成事实）。

    ⚠️ **骨架必须放在"证据块之前"（2026-11-20 真实运行发现）**：
    综合阶段只注入观察文本的**前** ``synth_ctx_limit()``（14000）字符。
    骨架原先被放在文本**末尾**（第 14633 字符处），实测**整段落在截断之外**——
    七维骨架一个字都没进模型，等于白接（且从账本上看不出来，
    只有对比"注入位置 vs 截断位置"才能发现）。放在证据之前后：
    ① 结构/任务说明属"指令"，永远比"素材"更该优先保住；
    ② 骨架本身很短（约 1.5k 字符），不会挤掉证据预算。
    """
    prof = pack.profile
    if prof is None:  # pragma: no cover - 防御
        return "【PDF 文献解析结果】未能构造文档画像。"

    head = (f"【PDF 文献解析结果】{prof.filename} 共 {prof.page_count} 页，"
            f"正文 {prof.char_count} 字符")
    if prof.title:
        head += f"\n题名（第 1 页）：{prof.title}"
    if prof.requires_ocr:
        return head + "\n" + "\n".join(
            "【限定】" + c for c in prof.caveats
        ) + "\n【使用要求】本轮没有任何正文证据，不得对论文内容作任何推测性描述。"

    lines = [head]
    # 任务结构骨架紧随文件事实之后（见 docstring 的截断说明）
    if extra_scaffold:
        lines.append(extra_scaffold)
    mode_label = {
        "sectioned": "按章节识别选取",
        "page_sample": "章节识别降级 → 逐页采样（页码保留）",
        "no_text": "无正文可选取",
    }.get(pack.mode, pack.mode)
    lines.append(
        f"【文献结构（代码识别，共 {len(prof.sections)} 段）】识别模式：{mode_label}"
    )
    struct = structure_lines(prof)
    lines.extend(struct if struct else ["- （未识别出章节标题）"])

    lines.append(
        f"【本次选取的原文证据】预算 {pack.budget} 字符，实际注入 {pack.used} 字符"
        f"（占预算 {pack.used / pack.budget:.0%}，占全文约 "
        f"{pack.used / max(1, prof.char_count):.1%}）；"
        f"覆盖 {len(pack.covered_pages)}/{pack.total_pages} 页"
        f"（{pack.coverage_ratio():.0%}）；"
        f"来源章节：{'、'.join(SECTION_NAMES.get(k, k) for k in pack.sections_used) or '无'}"
    )
    if pack.dropped_by_budget:
        lines.append(
            f"（另有 {pack.dropped_by_budget} 个块因预算不足未纳入；"
            "未纳入 ≠ 论文没有该内容）"
        )
    if pack.total_chunks:
        lines.append(
            f"（全文共切 {pack.total_chunks} 块；本次注入 {len(pack.blocks)} 块，"
            f"页码覆盖：{_fmt_pages(pack.covered_pages)}）"
        )

    lines.append("【证据块｜页码为 PDF 原始页序，正文逐字原文，未作改写】")
    if not pack.blocks:
        lines.append("（无）")
    for b in pack.blocks:
        lines.append(f"【p{b.page}｜{b.section_name}】{b.text}")

    for c in prof.caveats:
        lines.append("【限定说明】" + c)

    lines.append(
        "【使用要求】"
        "① 引用页码只能使用上面证据块标注的 【pN】，**不得自行推断或生成页码**；"
        "② 任何数值、配比、结论必须能在上面的证据块中**逐字找到**，"
        "找不到就写「当前证据未覆盖」，不得用通用知识补齐；"
        "③ 不得把模型推断写成论文事实——属于推断的必须显式标注「推测」；"
        "④ 本轮是**预算内选块**，未覆盖的页不等于论文没有该内容；"
        "涉及未覆盖部分必须明说「本轮证据未覆盖」，而不是断言论文没有。"
    )
    return "\n".join(lines)
