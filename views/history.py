"""历史记录页：任务列表 → 详情 → 完整结果与引用 → 一键导出 Word / PDF。

改造前的问题
------------
"本次对话""历史记录""审查口径"全挤在侧栏里：任务列表只显示 20 条截断标题，
点开只是在同一页把内容插进对话流；**没有任何导出**——评委想留一份结果
只能自己截图。

本页把它做成独立空间：
    · 左列：任务列表（全部任务，含时间/通道/步数），点选即在右列展开；
    · 右列：该任务的完整结果（六段正文 + 知识库引用 + 检索状态 + 执行轨迹
      + ResearchGuard 核查 + 可信度 + 方案预审），并提供 **Word / PDF 下载**。

⚠️ 导出格式为 .docx / .pdf，两条路径**零新增依赖**（详见 ``ui_export.py``）；
内容取自任务记录本身（库里的真实产物），不新增未经核查的表述。
"""
from __future__ import annotations

from datetime import datetime

import streamlit as st

import store
import task_manager
import ui_export
import ui_nav
import failure          # V3 阶段四 #323：失败分环节归因（纯数据）
from ui_render import (md_body, normalize_tildes, plain_answer_text,
                       render_answer, render_copy_bar, render_secondary)


def _to_record(task: dict) -> dict:
    """把 ``store.get_task()`` 的结果归一成渲染层认识的记录结构。"""
    return {
        "id": task.get("id"),
        "user": task.get("user_input"),
        "user_input": task.get("user_input"),
        "created_at": task.get("created_at"),
        "channel": task.get("channel"),
        "sections": task.get("sections"),
        "raw": task.get("raw"),
        "steps": task.get("steps") or [],
        "evidence": task.get("evidence") or [],
        # V3 阶段二起检索摘要**已落库**（retrieval_json 列）。旧记录没有该列
        # → 取到 None，由渲染层按轨迹还原（与改造前行为一致）。
        "retrieval": task.get("retrieval"),
        # ⚠️ store.get_task 现在同时给 guard 与 guard_report（键名统一），
        # 否则历史回看时 ResearchGuard 报告与右栏"审查状态"会整块丢失。
        "guard": task.get("guard") or task.get("guard_report"),
        "credibility": task.get("credibility"),
        "protocol": task.get("protocol"),
        # F 块：统计图**规格**（真实数字，非 SVG）。渲染层现画，
        # 因此历史回看与刚跑完看到的图完全一致。
        "charts": task.get("charts") or [],
        # F 块：报告导出产物清单（save_report）。历史回看时同样列出来，
        # 让"这个任务当初导过报告"可追溯。
        "reports": task.get("reports") or [],
        # 本次任务用到的附件（仅元信息：名称/类型/大小）。
        # 临时附件不入库二进制，因此这里能还原的只是"当初用了哪些文件"。
        "attachments": task.get("attachments") or [],
        # V3 阶段三：任务状态（详情区据此区分"已完成"与"未完成"）。
        "status": task.get("status") or store.TASK_COMPLETED,
        # V3 阶段四 #322：该任务是"对哪个任务的重做"（无则 None）。
        # 只读 messages.meta，历史页因此能显示"已重新生成过 #N"。
        "regenerate_of": task_manager.regenerate_of(int(task["id"])),
        "regenerations": task_manager.regenerations_of(int(task["id"])),
    }


def _export_buttons(record: dict) -> None:
    """一键导出 Word / PDF（生成字节流交给 download_button）。"""
    stamp = datetime.now().strftime("%Y%m%d")
    # 品牌前缀走 ``ui_export.REPORT_STEM_BRAND``（唯一来源）：历史页的下载文件名
    # 与「保存报告」落盘的文件名必须是同一个抬头（第 63 轮任务书 §问题二）。
    base = f"{ui_export.REPORT_STEM_BRAND}_{stamp}_{ui_export.safe_filename(record.get('user_input'))}"
    cols = st.columns(2, gap="small")

    with cols[0]:
        try:
            docx_bytes = ui_export.record_to_docx(record)
            st.download_button(
                "⬇ 导出 Word（.docx）", data=docx_bytes,
                file_name=f"{base}.docx",
                mime="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                width="stretch", key=f"dl_docx_{record.get('id')}",
            )
        except Exception as exc:  # noqa: BLE001 - 导出失败要说清，不能静默
            st.button("⬇ 导出 Word（.docx）", disabled=True, width="stretch",
                      key=f"dl_docx_off_{record.get('id')}")
            st.caption(f"Word 导出不可用：{str(exc)[:120]}")

    with cols[1]:
        try:
            pdf_bytes = ui_export.record_to_pdf(record)
            st.download_button(
                "⬇ 导出 PDF", data=pdf_bytes,
                file_name=f"{base}.pdf", mime="application/pdf",
                width="stretch", key=f"dl_pdf_{record.get('id')}",
            )
        except Exception as exc:  # noqa: BLE001
            st.button("⬇ 导出 PDF", disabled=True, width="stretch",
                      key=f"dl_pdf_off_{record.get('id')}")
            st.caption(f"PDF 导出不可用：{str(exc)[:120]}")

    st.caption("导出内容 = 该任务的完整记录（结论正文 / 知识库依据 / 检索状态 / "
               "执行轨迹 / ResearchGuard 核查 / 可信度）。两条路径均为本地生成，"
               "不消耗任何模型额度。")
    # F 块如实说明（能力边界）：统计图目前**只在页面上显示**，未进导出文件。
    # 原因：导出是零依赖手写 .docx/.pdf，内嵌 SVG 需转栅格图，本机无可用转换器
    #（matplotlib 未安装，且不许引入新依赖）。宁可写明边界，也不让评委误以为
    # 导出件里有图却发现没有。
    if record.get("charts"):
        st.caption("说明：本次的统计图在页面上查看，**暂不包含在导出的 Word/PDF 中**"
                   "（导出为零依赖本地生成，见上方说明）。")


def _stat_overview(stat: dict) -> None:
    """小型数据概览（计划书 §五："统计信息可以简化为小型数据概览"）。

    ⭐ 2026-11-25 UI 重构：原实现是三张 ``st.metric`` 大卡，占满页面顶部。
    改为**一行紧凑的 chip 行**（会话 / 任务 / 执行轨迹），信息一项未减，
    只是不再抢页面主体空间。用自写 HTML（非 ``st.metric``）以贴合产品语言。
    """
    items = (("会话", stat.get("sessions", 0)),
             ("任务", stat.get("tasks", 0)),
             ("执行轨迹", stat.get("steps", 0)))
    chips = "".join(
        f'<span class="ahu-stat-chip"><span class="ahu-stat-chip-n">{n}</span>'
        f'<span class="ahu-stat-chip-l">{lbl}</span></span>'
        for lbl, n in items
    )
    st.markdown(f'<div class="ahu-stat-line">{chips}</div>',
                unsafe_allow_html=True)


#: 任务时间分组的展示顺序。
_TASK_BUCKETS = ("今天", "昨天", "最近 7 天", "更早")


def _task_bucket(created_at: str) -> str:
    """把任务创建时间归入"今天/昨天/最近 7 天/更早"（与侧栏同一口径）。"""
    try:
        ts = datetime.strptime((created_at or "")[:19], "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return "更早"
    delta = (datetime.now().date() - ts.date()).days
    if delta <= 0:
        return "今天"
    if delta == 1:
        return "昨天"
    if delta <= 7:
        return "最近 7 天"
    return "更早"


def _task_label(t: dict) -> str:
    """任务列表项的展示文案（状态标记 + 截断标题 + 时间 + 步数）。"""
    title = (t["user_input"] or "").strip().replace("\n", " ")
    if len(title) > 20:
        title = title[:20] + "…"
    mark = ""
    if t.get("status") and t["status"] != store.TASK_COMPLETED:
        mark = f"〔{task_manager.status_label(t['status'])}〕"
    return f"{mark}{title}\n\n{t['created_at'][5:16]} · {t.get('step_count', 0)} 步"


def _render_task_detail(record: dict) -> None:
    """右列：任务完整结果。"""
    st.markdown(f"#### 任务 #{record.get('id')}")
    status = record.get("status") or store.TASK_COMPLETED
    status_tag = ("" if status == store.TASK_COMPLETED
                  else f" · 〔{task_manager.status_label(status)}〕")
    st.caption(f"提问时间：{record.get('created_at')} · 通道：{record.get('channel')} "
               f"· 调度 {len(record.get('steps') or [])} 步{status_tag}")
    # V3 阶段四 #322：重新生成关系（两个方向都如实列出，原任务记录不动）。
    if record.get("regenerate_of"):
        st.caption(f"↻ 本任务是 #{record['regenerate_of']} 的重新生成"
                   "（原任务独立保留，可对照查看）。")
    redos = record.get("regenerations") or []
    if redos:
        st.caption("↳ 已被重新生成为：" + "、".join(
            f"#{r['task_id']}" for r in redos))
    st.markdown(f"**提问**：{normalize_tildes(record.get('user_input') or '—')}")
    # 附件清单：回看时才知道当初喂了哪些材料（只列元信息，不含文件内容）。
    attachments = [a for a in (record.get("attachments") or [])
                   if isinstance(a, dict)]
    if attachments:
        st.caption("📎 本次使用的附件：" + "、".join(
            f"{a.get('name')}（{a.get('kind') or '文件'} · {a.get('size') or '—'}）"
            for a in attachments))
    st.divider()

    # ⚠️ 2026-11-27 对话体验专项审计 F-1：判据原为 ``len(...) == 6``（魔数，
    #    三处之一）。六段只是"复杂科研规划类任务"的一种呈现方式，
    #    不是渲染的前置条件 —— 有可用小节就交给渲染层按内容呈现。
    if record.get("sections"):
        render_answer(record["sections"], record.get("raw"))
    elif record.get("raw"):
        md_body(record["raw"])
    elif status != store.TASK_COMPLETED:
        # 未完成任务没有正文：说明真实状态，不显示"_（无内容）_"这类像系统出错的占位。
        st.info(f"该任务未完成（{task_manager.status_label(status)}），没有保存正文内容。")
    else:
        st.info("该任务没有保存正文内容。")

    # 任务书 §七：历史详情同样给复制入口（离线回看是"想留一份"的主要场景）。
    # 未完成任务的正文是半成品，不给复制（与助手页判据一致）。
    if status == store.TASK_COMPLETED:
        render_copy_bar(plain_answer_text(record.get("sections"), record.get("raw")),
                        key=f"hist_{record.get('id')}")

    # V3 阶段四 #323：失败任务给**分环节反馈**（环节 / 部分工作 / 中间结果 / 可否重试）。
    # 与科研助手页同一套归因（``failure`` 模块），避免同一条任务在两个页面
    # 说法不一致。取消/中断也给"已保留的部分工作"，口径与助手页对齐。
    # ⚠️ 历史页是**离线回看**：没有"运行时"的事件流，但中间正文已落进
    # ``tasks.raw``，因此直接用它的长度当"已保留的中间结果"，比读事件更准。
    _body_chars = len(record.get("raw") or "")
    if status == store.TASK_FAILED:
        facts = failure.attribute(error=record.get("error") or "",
                                  steps=record.get("steps") or [],
                                  body_chars=_body_chars)
        st.error(f"任务执行失败：{facts['friendly']}")
        if facts.get("stage"):
            st.markdown(f"**失败环节**：{facts['stage']}")
        if facts.get("partial_work"):
            st.caption(f"已完成的部分工作：{facts['done_steps']} 步"
                       "（轨迹见下方折叠区）。")
        if facts.get("body_kept"):
            st.caption(f"中间结果：已生成的正文保留在上方（约 {facts['body_chars']} 字）。")
        if facts.get("retryable"):
            st.info(f"**可以重试**。{facts['retry_hint']}")
        else:
            st.warning(f"**不建议直接重试**。{facts['retry_hint']}")
    elif status in (store.TASK_CANCELLED, store.TASK_INTERRUPTED):
        facts = failure.attribute(error=record.get("error") or "",
                                  steps=record.get("steps") or [],
                                  body_chars=_body_chars)
        if facts.get("kept"):
            bits = []
            if facts["done_steps"]:
                bits.append(f"已完成 {facts['done_steps']} 步")
            if facts["body_kept"]:
                bits.append(f"已生成正文约 {facts['body_chars']} 字")
            if bits:
                st.caption("已保留的部分工作：" + " · ".join(bits) + "。")

    # 完整引用与过程信息（检索状态按轨迹还原、依据、轨迹、核查、可信度、预审）
    # scope="hist"：把"哪一页在渲染"也编进元素 key（`ui_render._el_key`）。
    # 本页此刻**只渲染一条**（`radio` 选中的那条，见下方 ``render()``），
    # 单看这里其实撞不了 ID —— 真正的撞车点在**科研助手页**：它一轮脚本里
    # 把整段对话的 N 条记录逐个渲染，`st.popover("本次检索明细")` 参数相同
    # 就会抛 ``StreamlitDuplicateElementId``、整轮中断。
    # 这里仍显式带上 scope，是为了让"同一条记录在不同页面/不同面板出现"这件事
    # 有一个统一的、不依赖调用顺序的 key 口径（将来本页若改成并列多条也不会回退）。
    render_secondary({**record, "retrieval": record.get("retrieval")},
                     scope="hist")

    # ⚠️ 2026-11-26：此处原有 `st.divider()` 已删 —— 紧随其后的 `.ahu-sec`
    #    「导出完整结果」自带 1.6rem 上间距，足以分区；再加横线是双重分隔
    #    （任务书 §三"克制留白、低噪声"）。上方那条（正文与过程信息之间）保留：
    #    它隔的是"结论"与"依据"，属语义断层，需要可见的分界。
    st.markdown('<div class="ahu-sec">导出完整结果</div>', unsafe_allow_html=True)
    _export_buttons(record)


def _my_session_ids() -> list[str]:
    """本访客用过的会话 id（**隔离候选集**，与侧栏同一来源）。

    ⚠️ 为什么必须有这一层（2026-11-25 阶段 5 · P5-1 修的是**真实泄漏**）：
    原先本函数上游直接调 ``store.list_sessions()`` —— 那个函数 **SQL 零过滤**，
    会把这台机器上**所有访客**的会话一起列出来。交付形态是"公网链接、评委
    自己跑"，多评委同时访问是**默认场景**，实测以访客 B 身份打开本页时，
    下拉里出现"访客A的会话"，切过去后 A 的**提问摘要与结论正文全部可见**，
    还给了「打开此会话并继续对话」按钮 —— B 可直接接管 A 的会话。

    这与项目三处书面口径**直接冲突**，任一条都说明隔离是既定设计：
      · ``ui_nav.py`` §MY_SESSIONS_KEY：「绝不在此填入 ``store.list_sessions()``
        的全量结果」「绝不调用 ``store.list_sessions()`` 全量列出——
        那会让评委 A 看到评委 B 的会话」；
      · 本页自己的说明文案：「会话列表按访客隔离（由地址栏 ``?sid=`` 决定）」。

    故候选集改为与侧栏 ``_render_history_list()`` **完全同源**：
    ``ui_nav.MY_SESSIONS_KEY``（本访客本次访问期间创建/进入过的会话 id）。
    两处口径统一后，"侧栏看到几个会话，本页就能看到几个"，不会再出现
    本页比侧栏多出一堆别人会话的怪象。

    ⚠️ **如实标注局限**（与侧栏同一局限，非本次新增）：该列表存在
    ``session_state``，浏览器刷新后丢失，此时候选集退化为"只有当前 ``?sid=``
    一个会话"。**宁可看不到，也不泄漏** —— 这个失败方向是刻意选的。
    """
    ids = list(st.session_state.get(ui_nav.MY_SESSIONS_KEY) or [])
    current = st.session_state.get("session_id")
    if current and current not in ids:
        ids.append(current)          # 兜底：当前会话一定可见
    return ids


def _render_session_picker() -> str:
    """会话选择（V3 阶段三：每个访客有自己的会话）。

    返回**当前正在浏览的会话 id**。选中的只是"看哪个会话的任务"，
    **不会改变**当前活动会话 —— 改变活动会话是下面"打开并继续"按钮的事。
    两者刻意分开：浏览历史时不应该把用户当前正在用的会话悄悄换掉。

    ⚠️ 2026-11-25（阶段 5 · P5-1）：候选集**不再**用 ``store.list_sessions()``
    全量列，改为 :func:`_my_session_ids` 的隔离候选集（见该函数 docstring
    里记录的泄漏实测证据）。这是本阶段最要紧的一处修复。
    """
    # 候选集：本访客用过的会话（逐个 get_session 取回，跳过已删除的）。
    sessions = []
    for sid in _my_session_ids():
        s = store.get_session(sid)
        if s:
            sessions.append(s)
    if not sessions:
        # ⚠️ 用 ``.get()`` 而非直接下标：C-7 修复后「首次打开未提问」的
        #    会话 id 是**空串**（合法的"还没有会话"状态），仍可能此键不存在。
        return st.session_state.get("session_id") or ""
    # 按创建时间倒序（与侧栏一致）；``get_session`` 现在带 ``task_count``，
    # 与 ``list_sessions`` 同构，故标签写法无需分叉。
    sessions.sort(key=lambda s: (s.get("created_at") or ""), reverse=True)
    labels = [f"{s['title']}（{s.get('task_count', 0)} 条 · "
              f"{(s.get('created_at') or '')[:10]}）"
              for s in sessions]
    ids = [s["id"] for s in sessions]
    default_idx = 0
    current = st.session_state.get("session_id")
    if current in ids:
        default_idx = ids.index(current)
    picked = st.selectbox("会话", options=range(len(ids)),
                          format_func=lambda i: labels[i], index=default_idx,
                          key="hist_session")
    picked_id = ids[picked]

    # ⭐ V3 阶段三：**打开会话继续对话**（需求第五.2"历史会话重新打开"）。
    # 之前历史页只能"看"，不能把某个历史会话接着往下聊 —— 这是缺口。
    is_current = picked_id == current
    if is_current:
        st.caption("◉ 当前正在使用的会话。")
    else:
        if st.button("打开此会话并继续对话", width="stretch", key="open_session"):
            # 切换活动会话：同时改 session_id 与 URL 的 ?sid=（见 ui_nav.switch_session），
            # 然后跳到科研助手页 —— 直接带着新会话继续，而不是留在历史页。
            ui_nav.switch_session(picked_id)
            st.session_state["pending_prompt"] = ""
            _goto_assistant()
        st.caption("打开后「科研助手」页将接着这个会话继续，互不污染其他会话。")

    # ⭐ P5-4（阶段 5）：**删除会话**入口搬到本页。
    #
    # 原先只有「系统设置 → 清空本会话」能删，而用户是在**历史记录页**浏览
    # 会话的 —— 想删一个看得见的会话却要跑到另一页，且那页只能删"当前"会话。
    # 这里补上"删正在浏览的这个"，两页职责因此清晰：设置页管"当前会话"，
    # 本页管"我看得见的任意会话"。
    #
    # ⚠️ 两道门（删除不可逆，且本页**没有**备份可回滚 —— 与知识库资料下架不同，
    #    ``store.delete_session`` 直接删行）：
    #    ① 勾选"我确认删除这个会话及其全部任务"；
    #    ② 再点「删除此会话」。
    #    删除后立刻把 URL 切到新会话 —— 旧 sid 已失效，留着会让刷新命中
    #    "已删会话"分支（见 ui_nav._resolve_session_from_url 的第三分支）。
    _render_delete_session(picked_id, is_current=(picked_id == current))
    return picked_id


def _render_delete_session(sid: str, *, is_current: bool) -> None:
    """删除**正在浏览的**会话（P5-4）。默认收起，需勾选确认才可点。"""
    _KEY_CONFIRM = "hist_del_confirm"
    # 换会话时清掉上一次的勾选（否则"确认"会跨会话残留 → 手滑删错）。
    if st.session_state.get("_hist_del_owner") != sid:
        st.session_state[_KEY_CONFIRM] = False
        st.session_state["_hist_del_owner"] = sid

    with st.expander("删除此会话（不可恢复）", expanded=False):
        sess = store.get_session(sid) or {}
        st.warning(f"将删除会话「{sess.get('title') or '新会话'}」及其 "
                   f"**{sess.get('task_count', 0)} 条任务**，"
                   "包含全部提问、结论正文与执行轨迹。**本操作不可恢复**"
                   "（与知识库的「资料下架」不同，这里没有备份可回滚）。")
        st.checkbox("我确认删除这个会话及其全部任务", key=_KEY_CONFIRM)
        if st.button("删除此会话", key="hist_del_btn", type="secondary",
                     disabled=not st.session_state.get(_KEY_CONFIRM)):
            store.delete_session(sid)
            st.session_state[_KEY_CONFIRM] = False
            # 从"本访客用过的会话"里摘掉，否则侧栏/本页还会显示一个死会话。
            lst = st.session_state.get(ui_nav.MY_SESSIONS_KEY) or []
            if sid in lst:
                lst.remove(sid)
            # 立刻切到新会话：旧 sid 已失效，留着地址栏会让刷新命中"已删会话"分支。
            ui_nav.switch_session("", new_title="新会话")
            st.rerun()


def _goto_assistant() -> None:
    """跳到「科研助手」页（带上会话参数，否则切页会把 ?sid= 丢掉）。"""
    pages = st.session_state.get("_nav_pages") or {}
    target = pages.get("assistant")
    if target is None:
        st.rerun()
        return
    st.switch_page(target, query_params=ui_nav.nav_query_params())


def render() -> None:
    """页面入口（由 ``st.navigation`` 调用）。"""
    # ⚠️ 不重复渲染主区品牌头（左导航已常驻产品名），以页面标题开篇。
    # ⚠️ 2026-11-28 第 54 轮（方案 §4.2 + §9.3）：本页版心收窄到 **1000px**，
    #    突出列表阅读体验（比知识库略窄）。页面标识类供 CSS 按页差异化限宽。
    st.markdown('<div class="ahu-page-title ahu-page-hist">历史记录</div>',
                unsafe_allow_html=True)
    # ⚠️ 2026-11-26 最终一轮 UI 定稿（任务书 §三「克制留白、低噪声」）：
    #    标题下由**两句 caption** 收成**一句**。第二句（"ℹ️ 会话列表按访客隔离
    #    （由地址栏 ?sid= 决定）…"）讲的是**实现细节**，不是用户要做什么；
    #    而 `?sid=` 的作用对使用者无需解释，页面里每个会话条目本身就带"打开此
    #    会话并继续对话"入口。参考图的页面说明都只有一句话、只讲"这里能干什么"。
    #    ⚠️ 隔离能力本身一字未动（仍按 `?sid=` 过滤，见 ui_nav 隔离红线注释）。
    st.caption("每次提问的完整记录都保存在本地；点选任务查看完整结果与引用，"
               "可一键导出 Word / PDF，也可接着往下聊。")

    stat = store.stats()
    _stat_overview(stat)

    sid = _render_session_picker()
    tasks = store.list_tasks(sid, limit=200)

    if not tasks:
        # ⭐ 2026-11-28 第 54 轮（UI 美化方案 §4.2）：空状态由"页面左上角一行
        #    提示 + 下方大片留白"改为**居中的轻量状态面板 + 下一步入口**。
        #    方案 §一 的观察结论："内容集中在顶部，下面留白很大 → 空白像未完成
        #    页面，缺少明确的空状态引导"；§4.2 给的处方是本面板。
        # ⚠️ 两种情形**必须区分**（方案 §4.2 表格），否则用户会把"还没有记录"
        #    误读成"加载失败"：
        #      · 本会话为空 / 库里一条都没有 → 说明"任务完成后会自动保存"
        #      · 这一层判据用 stat['tasks']（真实库统计，非本会话），如实取数
        # ⚠️ 功能未减：原有"去科研助手页提问"的引导保留，并升级为**可点按钮**
        #    （方案原文点名要"提供『前往科研助手』入口"）。
        total_tasks = int(stat.get("tasks") or 0)
        if total_tasks == 0:
            _title, _desc = (
                "还没有任何记录",
                "完成一次科研任务后，完整过程（提问、结论、依据与执行轨迹）"
                "会自动保存在这里。本地保存，不需要手动导出。",
            )
        else:
            _title, _desc = (
                "本会话暂无记录",
                "完成一次科研任务后，完整过程会自动保存在这里。"
                "其他会话已有记录，可从上方切换查看。",
            )
        st.markdown(
            '<div class="ahu-empty">'
            '<div class="ahu-empty-ico">◷</div>'
            f'<div class="ahu-empty-t">{_title}</div>'
            f'<div class="ahu-empty-d">{_desc}</div>'
            '</div>',
            unsafe_allow_html=True,
        )
        # ⚠️ 按钮用**原生列居中**，不用 "markdown 开一个 div + button + 关 div"：
        #    Streamlit 把每个元素渲染成独立块，markdown 的 div 无法跨元素包裹
        #    （那样只会产生一个空 div + 一个左对齐按钮，即"看起来没生效"）。
        _c_l, _c_m, _c_r = st.columns([1, 1.5, 1])
        with _c_m:
            if st.button("前往科研助手", width="stretch",
                         key="hist_goto_assistant"):
                _goto_assistant()
        return

    list_col, detail_col = st.columns([1, 2.3], gap="large")

    with list_col:
        st.markdown('<div class="ahu-sec">任务列表</div>', unsafe_allow_html=True)
        # ⭐ 2026-11-25 UI 重构（计划书 §五）：任务列表**按时间分组**展示
        #（今天 / 昨天 / 最近 7 天 / 更早）。分组标题用小标题，组内各是一个
        # 原生的 ``st.radio`` 列表（保留既有"选中态清晰"的优点与测试契约）。
        buckets: dict[str, list[dict]] = {}
        for t in tasks:
            buckets.setdefault(_task_bucket(t.get("created_at")), []).append(t)
        # 用 tasks 的顺序（倒序）决定分组顺序；只在有该组时才渲染。
        selected_id = None
        for bucket in _TASK_BUCKETS:
            group = buckets.get(bucket)
            if not group:
                continue
            st.markdown(f'<div class="ahu-side-group">{bucket}</div>',
                        unsafe_allow_html=True)
            labels = [_task_label(t) for t in group]
            idx = st.radio(
                f"选择任务（{bucket}）", options=range(len(group)),
                format_func=lambda i, lb=labels: lb[i],
                key=f"hist_task_{bucket}", label_visibility="collapsed")
            picked = group[idx]["id"]
            # 默认选中"最新分组里的第一条"（分组按 今天→更早 排列，第一个非空
            # 分组的第一条即最新任务）。
            if selected_id is None:
                selected_id = picked

    with detail_col:
        task = store.get_task(selected_id) if selected_id else None
        if not task:
            st.warning("该任务已被删除（可能有人清空了会话）。")
            return
        _render_task_detail(_to_record(task))
