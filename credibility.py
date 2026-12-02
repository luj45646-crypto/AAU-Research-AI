"""可信度分级：用确定性规则给科研结论标注证据支持等级。

设计原则（这是本模块存在的全部理由）：
- **等级由代码算，不由模型自评**。模型给自己打分是不可验证的，评委一问就塌。
  这里每一条等级的升降都对应一个可复核的观测量：引用是否命中、证据条数、
  依据是否可定位到页码、工具是否真实计算过、Guard 是否报错。
- 等级是「系统内部的证据支持程度」，**不是统计学概率，也不是真实性证明**。
  对外表述必须带这层限定，不能写成"可信度 95%"。

等级定义（A > B > C > D）：
- A 证据充分：有知识库依据且都可定位（带页码），Guard 未报错，关键数字有工具结果支撑。
- B 含推断：有依据，但存在「无法定位页码」的来源，或未涉及数字工具的结论含推测成分。
- C 依据不足：没有任何知识库依据，仅靠模型生成。
- D 存在风险：Guard 报出 error 级问题（伪造引用/编造数字/安全缺失）。

计分口径（透明可复核）：
    基础分 0
    + 40  有至少一条可定位依据（带文件名与页码）
    + 20  依据条数 >= 2（多来源交叉）
    + 25  Guard 通过（无 error 级问题）
    + 15  涉及数字且有工具真实计算结果
    扣分：
    - 100 Guard 报 error  -> 直接 D
    - 30  有依据但全部无法定位页码
    - 20  出现显式绝对化断言，且依据不足以支撑（依据 < 2 条）
    映射：>=80 为 A，>=55 为 B，其余为 C；
         任何 Guard error 一律 D（不参与分数比较）。
    说明：D 只代表「独立核查发现明确问题」，不用于表示「依据不足」——
         依据不足由 C 承担，避免把"没查到资料"误读成"结论有问题"。

⭐ 回答正文为空时的口径（2026-12-01 第 66 轮 · BUG-003 修复）
------------------------------------------------------------
本模块评的是「**这份结论**被证据支持到什么程度」。因此 ``answer`` 去空白后
为空时，**没有可评的对象**，必须与"有正文但依据不足"区分开：

  · 不给 ``+25 Guard 通过`` —— Guard 核查的是正文里的引用/数字/安全，
    正文为空时它**什么也没核**（"没报错"只是"没东西可报"）。改造前这里照给
    ``+25 独立核查未发现引用伪造、数字编造或安全缺失``，等于凭空发一张
    "已核查通过"的证书，用户看到的就是一条**虚假依据**。
  · 等级**封顶到 C** —— 依据条数再多也证明不了一个**不存在的结论**；
    改造前「有 2 条知识库命中」就能把空回答顶到 B 甚至 A，语义完全错位。
  · Guard 报 error 时仍判 D（确有问题就是有问题，不因正文空而降格）。

判据只看 ``answer`` 这一个真实入参，不猜"为什么没正文"（那是 ``agent_core``
的 ``empty_result`` 分类负责的事，见 task_worker/助手页的零产出说明）。


关于绝对化断言检测的能力边界（必须如实说明）：
本模块只能识别**显式**的绝对化表述（词表见 ABSOLUTE_CLAIMS），
它是确定性关键词匹配，**不等于完整的逻辑核查**。措辞隐蔽的过度推断、
以及实验设计层面的缺陷，仍属于模型辅助核查的范围，不能靠本规则覆盖。
"一定浓度""一定时间"这类科研常用搭配不在词表中，避免误伤。
"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field

# 等级阈值
LEVEL_A = 80
LEVEL_B = 55


def _tool_env(tool_results: list[dict] | None) -> dict | None:
    """把 Agent 的工具结果列表合成 guard.check_data 期望的单个环境字典。

    口径与 app.py 传给 guard 的 merged 结构保持一致，避免"界面看到的"
    与"可信度算的"两套标准。仅含数字型结果（排除 kb 检索）。
    """
    if not tool_results:
        return None
    usable = [
        tr for tr in tool_results
        if isinstance(tr, dict) and tr.get("success") and tr.get("kind") != "kb"
        # 阶段 2A′：安全拒绝的对象带 ``rejected=True`` 且没有 ``success`` 键，
        # 逻辑上已经被上一条件排除。这里仍显式写出来：**不能靠"恰好没有 success"
        # 来排除**——哪天拒绝对象补上 success 字段，这里会静默把"没拿到数据"
        # 算成"有计算支撑"，可信度就会虚高。显式优于巧合。
        and tr.get("rejected") is not True
    ]
    if not usable:
        return None
    return {"success": True, "results": usable}

# 绝对化表述分两类，降级规则不同（这是本模块对"过度推断"的建模口径）
#
# 一、强度词：只是语气强，若有充分依据支撑则不算问题，仅提示复核。
#     如"必然""必定"——两篇文献一致支持时，说"必然"是可接受的。
# 二、外推词：把有限样本结论推广到全体/直接落地，属外推谬误，
#     **无论多少条依据都无法支撑**（文献再一致也不能推出"适用于所有秸秆"），
#     因此始终降级。
#
# 刻意不收录"一定浓度""一定时间""一般""主要""通常"等科研常用搭配，
# 避免把正常表述误判为过度推断。
STRENGTH_WORDS: tuple[str, ...] = (
    "必然", "必定", "无疑", "毫无疑问", "绝对", "百分之百", "一定能", "彻底解决",
)
# 外推词：把有限样本结论推广到全体/直接落地。补充了「隐晦外推」一类——
# 原词表只收"适用于所有""可直接投产"这种直白写法，实测漏掉了
# "具备普适性""可推广至各类场景""不存在失败可能"等隐性外推。
#
# 收录口径（关键，决定误报率）：只收**断言适用范围无限扩大**或**否认进一步验证必要性**的表述。
# 不收"可能""有望""初步表明""在其他条件下或许"这类正常的谨慎表述。
EXTRAPOLATION_WORDS: tuple[str, ...] = (
    # 直白外推
    "适用于所有", "对所有", "均可直接", "可立即推广", "直接推广", "直接投产",
    "无需进一步验证", "无需验证", "普遍适用", "放之四海",
    # 隐晦外推（断言普适性）
    "具备普适性", "具有普适性", "普适性", "普适规律", "通用规律",
    "可推广至各类", "可推广至所有", "推广至各类", "适用于各类", "适用于任何",
    "适用于全部", "适用于各个", "适用于各种", "在任何情况下都", "在任何条件下都",
    "各类场景均可", "所有场景", "全行业", "各行业均",
    # 否认验证必要性 / 断言零风险
    "不存在失败可能", "不可能失败", "无失败风险", "零风险", "没有风险",
    "必然成功", "肯定成功", "无需再验证", "无需再做验证", "不必验证",
)
_STRENGTH_RE = re.compile("|".join(re.escape(w) for w in STRENGTH_WORDS))
_EXTRAPOLATION_RE = re.compile("|".join(re.escape(w) for w in EXTRAPOLATION_WORDS))

# 强度词触发降级所需的最小依据条数（依据充分则允许强结论）
MIN_EVIDENCE_FOR_STRONG_CLAIM = 2

LEVEL_LABEL = {
    "A": "证据充分",
    "B": "含推断",
    "C": "依据不足",
    "D": "存在风险",
}

# 等级对应的对外说明（避免被读成"真实性证明"）
LEVEL_NOTE = {
    "A": "结论所引依据均可在知识库中定位，独立核查未发现问题。",
    "B": "结论有依据支撑，但包含基于证据的推断或部分来源无法定位页码。",
    "C": "结论缺少可定位的知识库依据，主要由模型生成，需人工核实。",
    "D": "独立核查发现明确问题（引用/数据/安全），结论不可直接采信。",
}

#: 正文为空时的对外说明（**不给等级解释**，因为根本没有结论可解释）。
#: 用 C 级的通用解释（"主要由模型生成"）来描述一个空回答是同一种误述：
#: 空回答的问题不是"依据不足"，而是"没有回答"。
NO_BODY_NOTE = "本次回答没有产出正文，没有可供评级的结论（等级不代表内容质量）。"


@dataclass
class Credibility:
    level: str
    label: str
    score: int
    reasons: list[str] = field(default_factory=list)   # 加分/扣分依据（逐条可复核）
    evidence_total: int = 0
    evidence_locatable: int = 0        # 带页码、可定位的来源数
    guard_passed: bool = True
    has_tool_numbers: bool = False
    absolute_claims: list[str] = field(default_factory=list)
    unverified_numbers: bool = False   # 回答含统计数字但本轮无工具计算支撑
    capped: bool = False               # 是否因"未核实数字"被封顶
    warnings: list[str] = field(default_factory=list)   # Guard 的 warning 级提示（不影响等级）
    #: 回答正文是否非空（第 66 轮 BUG-003）。False 表示本次评级**没有对象**：
    #: 界面对外说明必须换成 :data:`NO_BODY_NOTE`，不能再讲"依据怎样"。
    has_body: bool = True

    def to_dict(self) -> dict:
        return asdict(self)

    def summary(self) -> str:
        return (
            f"{self.level}级 · {self.label}（证据支持分 {self.score}）"
            f"｜可定位依据 {self.evidence_locatable}/{self.evidence_total} 条"
        )


def assess(
    *,
    evidence: list[dict] | None = None,
    guard_report: dict | None = None,
    tool_results: list[dict] | None = None,
    answer: str | None = None,
) -> Credibility:
    """按观测量计算可信度等级。

    evidence:    知识库检索结果（每条含 filename / page / score）
    guard_report: ResearchGuard 报告（含 passed / issues）
    tool_results: Agent 工具调用原始结果（用于判断是否有真实计算支撑）
    answer:      回答原文（用于识别显式绝对化断言；不传则跳过该维度）
    """
    evidence = evidence or []
    tool_results = tool_results or []

    reasons: list[str] = []
    score = 0

    # ⭐ 第 66 轮 BUG-003：**先判有没有可评的对象**（见模块头「回答正文为空时的口径」）。
    # 只看 answer 这一个真实入参，不猜"为什么没正文"。
    has_body = bool((answer or "").strip())

    total = len(evidence)
    locatable = sum(1 for e in evidence if e.get("page") is not None)
    has_locatable = locatable > 0

    # 有可定位依据
    if has_locatable:
        score += 40
        reasons.append(f"+40 有 {locatable} 条可定位依据（含文件名与页码）")
    elif total > 0:
        score -= 30
        reasons.append(f"-30 有 {total} 条依据但均无法定位页码（可能是纯文本资料）")
    else:
        reasons.append("+0 未检索到知识库依据")

    # 多来源交叉
    if locatable >= 2:
        score += 20
        reasons.append(f"+20 依据来源 >= 2 条，具备交叉验证基础（{locatable} 条）")

    # 外推词：把有限结论推广到全体，任何依据都支撑不了，始终降级
    extrapolations: list[str] = []
    if answer:
        extrapolations = sorted(set(_EXTRAPOLATION_RE.findall(answer)))
    if extrapolations:
        score -= 30
        reasons.append(
            f"-30 出现外推性表述（{'、'.join(extrapolations)}）："
            "把有限样本结论推广到全部情形，依据再多也无法支撑"
        )

    # 强度词：语气强但可能合理，依据不足时才降级
    strengths: list[str] = []
    if answer:
        strengths = sorted(set(_STRENGTH_RE.findall(answer)))
    hits = extrapolations + strengths
    if strengths and locatable < MIN_EVIDENCE_FOR_STRONG_CLAIM:
        score -= 20
        reasons.append(
            f"-20 出现强断言（{'、'.join(strengths)}）但可定位依据仅 {locatable} 条，不足以支撑"
        )
    elif strengths:
        reasons.append(
            f"+0 出现强断言（{'、'.join(strengths)}），但依据 >= {MIN_EVIDENCE_FOR_STRONG_CLAIM} 条，"
            "未降级；建议人工复核表述强度"
        )

    # Guard 核查结果
    issues = (guard_report or {}).get("issues") or []
    guard_passed = bool((guard_report or {}).get("passed", True))
    has_error = any(i.get("severity") == "error" for i in issues)
    warnings = [
        f"{i.get('kind')}：{i.get('detail')}" for i in issues
        if i.get("severity") == "warning"
    ]
    if not has_body:
        reasons.append(
            "+0 回答正文为空：独立核查**没有核查对象**（没报错不等于核查通过），"
            "不计「核查通过」加分"
        )
    elif guard_passed and not has_error:
        score += 25
        reasons.append("+25 独立核查未发现引用伪造、数字编造或安全缺失")
    elif has_error:
        reasons.append("-100 独立核查报出 error 级问题，等级直接判为 D")
    else:
        reasons.append("+0 独立核查存在 warning 级提示")
    if warnings:
        reasons.append(
            f"提示 {len(warnings)} 项 warning（不影响等级，但需人工留意）："
            + "；".join(w[:60] for w in warnings[:3])
        )

    # 工具真实计算
    # 说明：protocol（方案预审）的计数、提及率同样由代码确定性算出，
    # 属于"可复核的工具结果"，因此一并计入；但它不涉及实验数据计算，
    # 不能与 stats.py 的统计结果等价看待——这里只用于加分判定，不改变等级语义。
    has_tool_numbers = False
    for tr in tool_results:
        if not isinstance(tr, dict):
            continue
        if tr.get("kind") == "kb":
            continue
        sheets = tr.get("sheets") or []
        if sheets or tr.get("page_count") is not None or tr.get("statistics"):
            has_tool_numbers = True
            break
        if tr.get("kind") == "protocol" and tr.get("success") and tr.get("review"):
            has_tool_numbers = True
            break
    if has_tool_numbers:
        score += 15
        reasons.append("+15 结论涉及的数字有工具真实计算/解析结果支撑")

    # 未核实的统计数字：回答含统计性数字但本轮无工具计算支撑
    # 判定复用 guard 的口径，保证"Guard 标注什么、可信度就按什么封顶"，口径一致。
    # 这里**只做标记，不扣分**：扣分与封顶是两种不同机制，同时用会重复惩罚；
    # 封顶语义更准确——"数字未核实"不否定文献依据，只是不足以称"证据充分"。
    unverified_numbers = False
    if answer:
        try:
            from guard import has_unverified_statistics
            unverified_numbers = has_unverified_statistics(answer, _tool_env(tool_results))
        except Exception:  # noqa: BLE001 - 判定失败不影响主流程
            unverified_numbers = False
    if unverified_numbers:
        reasons.append(
            "注意：回答含统计性数字但本轮无工具计算结果支撑，数字部分未经核实"
        )

    # 任务类型说明：方案预审类任务没有知识库文献依据，但其结论来自确定性工具输出，
    # 不是模型生成。若不说明，C 级的通用解释（"主要由模型生成"）会误述这类任务的性质。
    has_protocol = any(
        isinstance(tr, dict) and tr.get("kind") == "protocol" and tr.get("success")
        for tr in tool_results
    )
    if has_protocol and not has_locatable:
        reasons.append(
            "说明：本任务结论来自方案预审工具的确定性检查结果（非知识库文献依据），"
            "此处的低分表示「无文献依据可交叉验证」，不代表结论由模型编造。"
        )

    # 等级映射
    # D 专留给「独立核查发现明确问题」，避免把「依据不足」也误标成风险。
    # 因此无 error 时最低落 C，不落 D。
    if has_error:
        level = "D"
    elif score >= LEVEL_A:
        level = "A"
    elif score >= LEVEL_B:
        level = "B"
    else:
        level = "C"

    capped = False

    # ---- 封顶规则①：没有正文 ⇒ 没有可评级的东西（第 66 轮 BUG-003）----
    # 为什么必须封顶：A/B 的语义分别是"证据充分/含推断"，都在描述**一份结论**
    # 与证据的关系；正文为空时这个关系不存在。若不封顶，只要知识库恰好命中
    # 2 条，空回答就会拿到 B「含推断」——用户看到的是"系统说这份空回答有依据"。
    if not has_body and level in ("A", "B"):
        level = "C"
        capped = True
        reasons.append(
            "↓ 等级封顶至 C：本次没有正文，不存在「被证据支持的结论」，"
            "依据条数不能用来评价一个空回答"
        )

    # ---- 封顶规则②：未核实的统计数字不得拿到 A 级 ----
    # 为什么必须封顶：A 级的语义是"证据充分、可采信"。但数据核查在**无工具结果**时
    # 无从核对数字（见 guard 的说明），此时回答里的"样本量 250、p=0.032"等统计数字
    # 完全未经核实。若不封顶，只要依据条数够就能拿 A，等于在数字侧完全失守。
    # 因此含未核实统计数字时封顶 B：认可文献依据，但明确表示"数字部分待核"。
    if unverified_numbers and level == "A":
        level = "B"
        capped = True
        reasons.append(
            "↓ 等级由 A 封顶至 B：回答含统计性数字但本轮无工具计算结果支撑，"
            "数字部分无法交叉验证（数字未经核实不等于错误，但不足以支撑「证据充分」）"
        )

    return Credibility(
        level=level,
        label=LEVEL_LABEL[level],
        score=score,
        reasons=reasons,
        evidence_total=total,
        evidence_locatable=locatable,
        guard_passed=guard_passed and not has_error,
        has_tool_numbers=has_tool_numbers,
        absolute_claims=hits,
        unverified_numbers=unverified_numbers,
        capped=capped,
        warnings=warnings,
        has_body=has_body,
    )


def summary_line(result: Credibility) -> str:
    """一行式摘要，供界面/报告顶部展示。

    ⚠️ 正文为空时**不讲等级解释**（见 :data:`NO_BODY_NOTE`）：C 级的通用解释
    「主要由模型生成」会把"根本没回答"误述成"答了但没依据"。
    """
    return f"{result.summary()}｜{note_for(result)}"


def note_for(result: Credibility) -> str:
    """取该结果对应的**对外说明**（正文为空时用中性说明，不误述 C 级语义）。"""
    if not getattr(result, "has_body", True):
        return NO_BODY_NOTE
    return LEVEL_NOTE.get(result.level, "")
