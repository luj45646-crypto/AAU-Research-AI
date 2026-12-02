"""失败归因：把笼统的「执行失败」拆成**四项**可回答的事实（V3 阶段四 · #323）。

任务书 §六.4 的原文要求
----------------------
    「遇到模型调用失败、检索失败、文件解析失败等情况，明确告诉用户：
      - 哪个环节失败。
      - 是否已经完成部分工作。
      - 是否保留中间结果。
      - 是否可以重试。
      不要只显示一个笼统的"执行失败"。」

四项的数据来源（**全部来自真实事件，不做推断性编造**）
--------------------------------------------------
    哪个环节失败   → ① ``steps`` 里 **status=失败** 的那一步（工具名可直接归因）；
                     ② 若失败发生在工具返回之前（如模型通道调用失败），
                        用 ``task_events`` 里 **error 事件之前最后一条 phase 事件**
                        —— 那就是出事时正在做的事，不是猜的。
    已完成部分工作 → ``steps`` 里 status ∈ {已执行, 复用} 的**逐条**条数。
    是否保留中间结果→ 已有步骤 / 已有正文快照（``body`` 事件）分别如实报数。
    是否可重试     → 由**错误分类**决定：配置类错误（密钥/权限/地址）直接重试
                     必然再失败，须先改配置；网络/限流类可稍后重试；
                     预算触顶属预期安全停止，盲目重试即重复计费。

⚠️ 本模块**只允许标准库**：不 import streamlit、不 import ui_*，
   也不 import ``onboarding``（后者顶部 import streamlit）。
   ``onboarding.friendly_error`` 改为**再导出**本模块的实现 —— 单一来源，
   避免"翻译口径"在两处各写一套而慢慢漂移。
"""
from __future__ import annotations

# ---------------------------------------------------------------- 错误分类

#: 分类码。用码而不是直接比中文串：文案可改，判据不该跟着改。
ERROR_AUTH = "auth"                # 密钥无效/过期
ERROR_PERMISSION = "permission"    # 密钥无权访问该模型
ERROR_NOT_FOUND = "not_found"      # 接口地址不正确
ERROR_RATE_LIMIT = "rate_limit"    # 限流/额度用尽
ERROR_TIMEOUT = "timeout"          # 连接超时
ERROR_CONNECTION = "connection"    # 无法连接
ERROR_SSL = "ssl"                  # 证书校验失败
ERROR_BUDGET = "budget"            # 请求预算触顶（预期安全停止）
ERROR_UNKNOWN = "unknown"


def classify(error: str | BaseException) -> str:
    """把一段错误信息归类（**唯一判据来源**，见 :func:`friendly_error`）。"""
    text = error if isinstance(error, str) else str(error or "")
    lowered = text.lower()
    status = getattr(error, "status_code", None) if not isinstance(error, str) else None

    if status == 401 or "401" in text or "unauthorized" in lowered \
            or "invalid api key" in lowered:
        return ERROR_AUTH
    if status == 403 or "403" in text or "forbidden" in lowered:
        return ERROR_PERMISSION
    if status == 404 or "404" in text or "not found" in lowered:
        return ERROR_NOT_FOUND
    if status == 429 or "429" in text or "rate limit" in lowered \
            or "额度" in text:
        return ERROR_RATE_LIMIT
    if "硬上限" in text or "budgetexhausted" in lowered:
        return ERROR_BUDGET
    if "timeout" in lowered or "timed out" in lowered or "超时" in text:
        return ERROR_TIMEOUT
    if "connection" in lowered or "unreachable" in lowered \
            or "getaddrinfo" in lowered:
        return ERROR_CONNECTION
    if "ssl" in lowered or "certificate" in lowered:
        return ERROR_SSL
    return ERROR_UNKNOWN


def friendly_error(exc: Exception) -> str:
    """把底层异常翻译成使用者能看懂的一句话。

    （本实现原在 ``onboarding.py``；V3 阶段四迁到这里，是因为"可否重试"的
    判断必须与翻译用**同一套分类** —— 两处各写一份必然漂移。
    ``onboarding`` 仍再导出同名函数，既有调用方与测试导入口径不变。）
    """
    text = str(exc)
    code = classify(exc)
    if code == ERROR_AUTH:
        return "密钥无效或已过期（401）。请核对 API Key 是否复制完整、有无多余空格。"
    if code == ERROR_PERMISSION:
        return "密钥无权访问该模型（403）。请确认账号已开通对应模型权限。"
    if code == ERROR_NOT_FOUND:
        return "接口地址不正确（404）。请检查地址是否以 /v1 结尾、有无拼写错误。"
    if code == ERROR_RATE_LIMIT:
        return "请求过于频繁或额度用尽（429）。请稍后重试或检查账户余额。"
    if code == ERROR_BUDGET:
        return f"模型请求已达硬上限，已安全停止。{text[:160]}"
    if code == ERROR_TIMEOUT:
        return "连接超时。若使用学校平台，请确认当前处于校园网环境；也可能是服务暂时不可用。"
    if code == ERROR_CONNECTION:
        return "无法连接到该地址。请检查网络是否通畅、地址是否可访问（学校平台通常需要校园网）。"
    if code == ERROR_SSL:
        return "SSL 证书校验失败。请确认地址为 https 且证书有效。"
    return f"连接失败：{text[:200]}"


# ---------------------------------------------------------------- 可否重试

#: 分类 → (能否直接重试, 给用户的一句话)。**不能重试的必须说明"先做什么"**，
#: 否则用户只会反复点重试、每次都撞同一堵墙。
_RETRY = {
    ERROR_AUTH: (False, "这是配置问题：直接重试还会失败，请先在「系统设置」核对 API Key。"),
    ERROR_PERMISSION: (False, "这是配置问题：直接重试还会失败，请先确认账号已开通该模型权限。"),
    ERROR_NOT_FOUND: (False, "这是配置问题：直接重试还会失败，请先核对接口地址。"),
    ERROR_SSL: (False, "这是配置问题：直接重试还会失败，请先确认地址为 https 且证书有效。"),
    ERROR_RATE_LIMIT: (True, "可以稍后重试。若反复出现，请检查账户余额或调低并发。"),
    ERROR_TIMEOUT: (True, "可以重试。若反复超时，请确认网络（学校平台通常需校园网）。"),
    ERROR_CONNECTION: (True, "可以重试。若仍失败，请检查网络连通性。"),
    ERROR_BUDGET: (False, "这是**预期的安全停止**（防止超发请求）。直接重试会重新计费，"
                          "建议换个范围更小的问题，或先在心里确认值得再花这笔调用。"),
    ERROR_UNKNOWN: (True, "可以重试；若再次失败，请把上面的原始错误一并反馈。"),
}


def retry_advice(code: str) -> tuple[bool, str]:
    """按分类给出 ``(可否直接重试, 说明)``。"""
    return _RETRY.get(code, _RETRY[ERROR_UNKNOWN])


# ---------------------------------------------------------------- 环节归因

#: 工具名 → 该工具出问题时**正在做的事**。只列真实工具名；未列出的落通用态。
_TOOL_STAGE = {
    "kb": "正在检索知识库",
    "pdf": "正在分析资料",
    "excel": "正在分析资料",
    "protocol": "正在调用工具（实验方案预审）",
    "img": "正在调用工具（读取图片）",
}

#: 阶段 key → 中文（与 ``agent_core.PHASE_LABEL`` 同源，惰性取；取不到则用本表兜底）。
_PHASE_FALLBACK = {
    "understand": "正在理解需求",
    "plan": "正在规划任务",
    "kb": "正在检索知识库",
    "tool": "正在调用工具",
    "tools": "正在调用工具",
    "analyze": "正在分析资料",
    "review": "正在进行科研审查",
    "synth": "正在生成结果",
    "done": "执行完成",
    "think": "正在判断下一步该做什么",
}


def _phase_label(phase: str) -> str:
    """阶段 key → 中文文案（优先取 agent_core 的**唯一来源**，取不到再兜底）。"""
    key = str(phase or "").strip()
    if not key:
        return ""
    try:
        from agent_core import PHASE_LABEL
        if key in PHASE_LABEL:
            return PHASE_LABEL[key]
    except Exception:  # noqa: BLE001 - 兜底：宁可文案旧一点，也不能让页面崩
        pass
    return _PHASE_FALLBACK.get(key, "")


def _step_get(step, key: str, default=""):
    if isinstance(step, dict):
        return step.get(key, default)
    return getattr(step, key, default)


def facts_from_events(error: str = "", steps=None, events=None) -> dict:
    """从 ``task_events`` 事件流里取出归因素材，再交给 :func:`attribute`。

    **纯函数**（不查库）：``events`` 由调用方传入（``store.list_events`` 的结果）。
    取两样东西，都是真实事件：

      · ``last_phase`` —— **error 事件之前**最后一条 ``phase`` 事件。
        只看 error 之前是刻意的：失败之后可能还有收尾写入的 phase，
        用它会把"出事时在做什么"说成"出事之后在做什么"（归因就反了）。
      · ``body_chars`` —— 事前所有 ``body`` 事件**折叠后**的正文长度（已流出的正文）。
        折叠而非"取最后一条"的原因：2026-11-26 起 ``body`` 事件改为增量格式，
        最后一条只是一个片段（详见 :func:`facts_from_events` 内的说明）。

    两者都取不到时如实留空/归零，由 :func:`attribute` 输出"无记录"，
    **不猜**。
    """
    events = list(events or [])
    last_phase = ""
    body_events: list[dict] = []
    for ev in events:
        kind = ev.get("kind")
        if kind == "error":
            # 出错即停：此后的 phase/body 不属于"出事时已完成的事"。
            break
        if kind == "phase":
            last_phase = (ev.get("payload") or {}).get("phase") or last_phase
        elif kind == "body":
            body_events.append(ev)
    # ⚠️ 已流出正文字数必须走**折叠**口径（2026-11-26 起 body 事件是增量格式）。
    # 旧的"取最后一条 payload.text 的长度"在增量下会得到"最后一个小片段的
    # 长度"（常为几十字甚至 0），表现为失败面板谎报"未保留中间结果"。
    # 折叠逻辑是 `store.fold_body_events` 的**单一来源**；此处惰性 import，
    # 既不破坏本模块"无 UI 依赖"的约束，也不增加加载期耦合。
    body_chars = 0
    if body_events:
        try:
            import store
            body_chars = len(store.fold_body_events(body_events))
        except Exception:  # noqa: BLE001 - 归因取不到就如实报 0，不猜
            body_chars = 0
    return attribute(error=error, steps=steps, last_phase=last_phase,
                     body_chars=body_chars)


def attribute(*, error: str = "", steps=None, last_phase: str = "",
              body_chars: int = 0) -> dict:
    """把一次失败拆成任务书 §六.4 要求的**四项事实**。

    参数（全部由调用方从**真实数据**取出后传入；本函数不查库、不读界面状态）
    -------------------------------------------------------------------
    ``error``      任务级错误原文（``tasks.error``）。
    ``steps``      该任务的执行轨迹（``store`` 的 dict 或 ``Step`` 对象均可）。
    ``last_phase`` 出错前**最后一条真实 phase 事件**的 key（无则空串）。
    ``body_chars`` 已流出的正文字符数（``task_events`` 里 ``body`` 事件**折叠**后）。

    返回 dict（各键都是可直接展示的事实，`notes` 是给未来扩展的补充行）。
    """
    code = classify(error) if error else ERROR_UNKNOWN
    failed: list[dict] = []
    done = reused = skipped = 0
    for s in steps or []:
        status = str(_step_get(s, "status", "") or "")
        if status == "失败":
            failed.append({
                "idx": _step_get(s, "idx", _step_get(s, "index", 0)),
                "description": _step_get(s, "description", ""),
                "tool": _step_get(s, "tool", ""),
                "detail": _step_get(s, "detail", ""),
            })
        elif status in ("已执行", "复用"):
            done += 1
            if status == "复用":
                reused += 1
        elif status == "跳过":
            skipped += 1

    # ---- ① 哪个环节失败 ----
    # 优先用**失败步骤**（工具名直接指向环节）；没有失败步骤（如模型通道挂了、
    # 循环还没走到工具就断）则用**出事时最后一条真实阶段事件**。两者都没有才留空。
    if failed:
        first = failed[0]
        stage = _TOOL_STAGE.get(str(first.get("tool") or "").lower(), "")
        stage_src = "step"
        if not stage:
            stage = _phase_label(last_phase) or "正在调用工具"
    else:
        stage = _phase_label(last_phase)
        stage_src = "phase" if stage else ""

    # ---- ②③ 部分工作与中间结果 ----
    partial_work = bool(done)
    body_kept = int(body_chars or 0) > 0
    kept = partial_work or body_kept

    # ---- ④ 可否重试 ----
    retryable, hint = retry_advice(code)

    notes: list[str] = []
    if skipped:
        notes.append(f"另有 {skipped} 步按数据情况跳过（如未上传对应文件），不计入失败。")
    if last_phase == "review" and not failed:
        notes.append("出错时正在做收尾审查：正文已生成完毕，失败发生在结果核查环节。")

    return {
        "error": error or "",
        "code": code,
        "friendly": friendly_error(Exception(error)) if error else "未记录具体错误原因。",
        "stage": stage,                 # ① 哪个环节失败（无则空串，界面如实省略）
        "stage_source": stage_src,      # "step" / "phase" / "" —— 便于追溯依据
        "failed_steps": failed,         # 失败步骤明细（可逐条列出）
        "done_steps": done,             # ② 已完成部分工作
        "reused_steps": reused,
        "skipped_steps": skipped,
        "partial_work": partial_work,
        "body_chars": int(body_chars or 0),
        "body_kept": body_kept,
        "kept": kept,                   # ③ 是否保留中间结果
        "retryable": retryable,         # ④ 可否重试
        "retry_hint": hint,
        "notes": notes,
    }
