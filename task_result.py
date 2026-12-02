"""任务结果的**纯数据汇总**（无 UI 依赖）。

为什么单独成一个模块
--------------------
这些函数原先住在 ``ui_render.py``。但 ``ui_render`` 顶部 ``import streamlit``
——而 V3 的**后台工作线程不能碰 Streamlit**（跨线程访问 session_state 是官方
禁止的），却在收尾时需要它们把工具结果汇总成"依据 / 方案预审"。

把纯数据逻辑抽到这里，两边都能用：
    工作线程  → ``import task_result``（干净，不牵入 streamlit）
    界面层    → ``from task_result import ...`` 再导出（符号名不变）

⚠️ 本模块**只允许**标准库与纯数据依赖：不 import streamlit、不 import ui_*。
"""
from __future__ import annotations


def evidence_key(item: dict) -> str:
    """证据去重键：优先 ``chunk_id``（库内唯一且含页码），缺失时按位置+内容兜底。

    ``chunk_id`` 是阶段二为跨通道对齐引入的唯一标识，正好也适合做去重键；
    老数据（改造前落库）没有该字段，则退回"文件名+页码+块序号+正文前段"，
    保证同一块不会被列两遍、不同块也不会被误并。
    """
    cid = item.get("chunk_id")
    if cid:
        return str(cid)
    text = (item.get("text") or "")[:80]
    return f"{item.get('filename')}|{item.get('page')}|{item.get('chunk_index')}|{text}"


#: 安全拒绝的标志位名（与 ``parser.REJECTED_FLAG`` 同值）。
#:
#: 为什么在这里复制成常量而不 ``import parser``：本模块的硬约束是"只允许标准库"，
#: 好让后台工作线程与界面层都能安全导入（见模块头）。标志位名是**跨模块契约**，
#: 两边取值必须一致 —— ``tests/security_test.py`` 有一个断言专门锁这对常量相等。
REJECTED_FLAG = "rejected"


def is_rejected(item: dict) -> bool:
    """该工具结果是否是**安全拒绝**（而不是正常结果 / 零命中）。"""
    return isinstance(item, dict) and item.get(REJECTED_FLAG) is True


def rejections_of(tool_results: list[dict]) -> list[dict]:
    """本次任务里**被安全拒绝**的工具调用。

    为什么需要单独取出来：拒绝对象的 ``hits`` 是空列表（为下游结构兼容而保留），
    若只按 ``hits`` 判断，界面会把它显示成"检索完成、命中 0 条"——
    那是把"没让结果进来"说成"查了但没有"，与决策明确禁止的"用空 hits 伪装成功"
    是同一个错误。故拒绝必须**被取出来单独展示**，而不是混进证据或零命中里。
    """
    return [tr for tr in (tool_results or []) if is_rejected(tr)]


def collect_evidence(tool_results: list[dict]) -> list[dict]:
    """汇总本次任务**全部** kb 检索的命中条目，并按 :func:`evidence_key` 去重。

    改这里的直接原因是一个真实缺陷：原实现是

        for tr in results:
            if tr.get("kind") == "kb":
                evidence = tr.get("hits", [])      # 直接覆盖

    即"最后一次覆盖"——模型只要在计划里写两步 kb（先查主题、再查补充），
    第一步检索到的依据会被**静默丢掉**：回答里引用着它，依据区却查不到。
    现在改为累加：多次检索的证据都在，且同一块只列一次。
    """
    merged: list[dict] = []
    seen: set[str] = set()
    for tr in tool_results or []:
        if not isinstance(tr, dict) or tr.get("kind") != "kb":
            continue
        # 阶段 2A′：安全拒绝**不是**"检索了没命中"，其空 hits 不得并入证据区。
        if is_rejected(tr):
            continue
        for item in tr.get("hits") or []:
            if not isinstance(item, dict):
                continue
            key = evidence_key(item)
            if key in seen:
                continue
            seen.add(key)
            merged.append(item)
    return merged


def cite_of(item: dict) -> str:
    """取引文串；历史数据可能缺 citation 字段，按文件名+页码兜底重建。"""
    if item.get("citation"):
        return item["citation"]
    name = item.get("filename", "未知来源")
    page = item.get("page")
    return f"{name} 第{page}页" if page else name


def protocol_of(tool_results: list[dict]) -> dict | None:
    """从工具原始结果中取出方案预审结果（可能没有）。"""
    for tr in tool_results or []:
        if isinstance(tr, dict) and tr.get("kind") == "protocol":
            return tr
    return None


def charts_of(tool_results: list[dict]) -> list[dict]:
    """汇总本次任务**全部**图表规格（F 块），按 ``(标题, 来源文件)`` 去重。

    与 :func:`collect_evidence` 同一条理由：模型在计划里可能分两步出图
    （先分组比较、再分布），"取最后一个"会把先画的丢掉。这里累加，
    并保持**出现顺序**（先分组比较图、后箱线图，与工具产出顺序一致）。

    ⚠️ 返回的是**规格**（含真实统计数字 ``payload``），不含 SVG 字符串——
    SVG 由渲染层用 ``app.chart_svg.render_spec`` 现画（见该模块模块头）。
    这样库里存的是数字，历史回看重画的图与数据永远同源。
    """
    merged: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for tr in tool_results or []:
        if not isinstance(tr, dict) or tr.get("kind") != "chart":
            continue
        for spec in tr.get("charts") or []:
            if not isinstance(spec, dict):
                continue
            key = (str(spec.get("title") or ""), str(spec.get("filename") or ""))
            if key in seen:
                continue
            seen.add(key)
            merged.append(spec)
    return merged


def plan_of(result) -> list:
    """取任务规划（``[(描述, 工具), ...]``），无规划时返回空列表。"""
    return list(getattr(result, "plan", None) or [])


def reports_requested(tool_results: list[dict]) -> bool:
    """本次任务是否**登记过**报告导出（F 块 ``save_report``）。

    与 :func:`charts_of` 同族：只读 ``kind == "save_report"`` 的工具结果，
    不解析正文、不猜意图。返回布尔而不是列表——因为"导出"是**单次动作**
    （一份结论导出一个 Word + 一个 PDF），重复登记没有语义差异。

    ⚠️ 为什么只判"有没有登记过"而不看请求次数：模型若在两步里都标了
    ``save_report``（先登记、后又补一次），导出**一次**即可；导出两次会产生
    两份内容相同的文件，反而让用户困惑。这与 `collect_evidence` 的"累加去重"
    目标一致：**同一件事只做一次**。
    """
    for tr in tool_results or []:
        if isinstance(tr, dict) and tr.get("kind") == "save_report":
            return True
    return False
