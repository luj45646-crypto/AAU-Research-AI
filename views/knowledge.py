"""知识库页：资料的**集中管理空间**。

改造前的问题
------------
上传控件散落在左侧导航里，与"当前任务""历史""配置"混在一起；使用者
看不出"我的知识库现在有什么、哪些文件、索引对没对齐"。本页把知识库
相关的**全部**操作集中到独立页面：

    · 当前资料清单（文件、块数、索引状态）
    · 上传入库（长期保存）
    · 网站知识采集（输入网址 → 发现公开文件 → 人工确认 → 批量入库）
    · 导入进度 / 索引一致性状态与修复
    · 资料下架（按文件名移除单份/多份，预演 → 确认 → 可回滚）
    · 备份与恢复（备份列表、完整性校验、选点回滚）

⚠️ 页面结构（2026-11-30 第 56 轮 · 任务书 §5.2）
-----------------------------------------------
**页头常驻**：页面标题 + **唯一**主操作「＋ 入库资料」+ ⓘ 气泡（两种上传方式的
区别）+ 索引概览 chip 行 + 入库进度条（**在标签页之外**，切标签也一直可见）。

**三个标签**（平级分类，替代上一轮的 7 个同级折叠框）：

    · 「资料」→ 清单（搜索 / 类型筛选 / 点行看详情弹窗）+ 演示案例
    · 「维护」→ 索引体检 / 备份与恢复 / 资料下架（**弹窗**；后两者与前者
      之间有一条分隔线，见 :func:`_maint_section` 的说明）
    · 「采集与种子库」→ 三步状态引导 + 网站采集 + 种子初始化

⚠️ 为什么从"折叠"再改成"标签 + 弹窗"：折叠能**藏起来**，但**藏起来不等于
有层次** —— 7 个同级折叠标题仍是一次性摊在首屏的 7 行，任务书 §2.1 点名的
"所有功能以**相同权重**呈现"原样存在。标签（一级分类）+ 弹窗（二级动作）
才构成**两级权重**。

⚠️ 弹窗用**页面级标志 + 末尾统一派发**（:data:`DIALOG_KEY` + :func:`_dialogs`），
不是在按钮分支里直接调用 —— 因为"资料详情 → 前往资料下架"是**跨弹窗跳转**，
而 Streamlit 不支持嵌套 dialog；若在分支里直接调，跳转就只能靠复制一份下架
流程，那会造出**第二处下架实现**（安全门必然漂移）。

⚠️ 关于"网站知识采集"（2026-11-22 起已实现）
------------------------------------------
**该能力现已实现**，实现体在 ``app/webcollect/``（安全底座 / 发现 / 抓取 /
状态 / 编排五个模块），界面在 ``views/web_collect.py``，由本页 ``_web_collect_entry()``
做一次**薄封装**（内部 import 失败只降级本区块，不影响本页其余功能）。

它与 ``app/seed.py`` 的**授权模型不同**，这是最容易混淆的一点：

    · ``app/seed.py``：**写死的域名白名单**（``ALLOWED_DOWNLOAD_HOSTS``）+
      HTTPS 强制。它只服务于种子清单里那几个已知站点，用户**不能**指定新站。
    · ``app/webcollect``：用户**当场指定**一个允许采集的站点，系统据此推导
      **站点范围**（入口主机 + 显式允许的子域），范围外的链接一律不跟。
      在此之上叠加 SSRF 防护、robots.txt、限速与硬上限。

两者**共用同一个知识库索引**，不存在两套库：网站采集最终仍调用
``app.kb.ingest_files`` 走现有解析/切块/Embedding/向量索引/FTS5 管线，
扫描阶段**不写入**正式索引，只有用户勾选确认后才入库。

⚠️ 一个上传入口为什么必须写清行为
--------------------------------
改造前侧栏是两个平级区段，各一句 caption 都只说"上传"，看不出区别。
本页只保留**一条**上传路径，它的行为必须一开始就讲明白：

    · 「入库到知识库」（页头按钮「＋ 入库资料」）→ 多份、
      pdf/md/txt/docx、**长期生效**（此后任何提问都能检索到）。

⚠️ 2026-11-30 第 56 轮：这句解释从"页面上的常驻 caption"改为**页头 ⓘ 气泡**。
    判据是任务书 §5.2（把两种上传方式的区别压缩进气泡）；气泡的子元素
    **照样进渲染树**（``st.popover`` 会执行其函数体），故读屏与界面测试
    都取得到 —— 不存在"藏起来就测不到"的问题。

⚠️ 原先的「② 仅本次分析」入口**已按要求移除**（2026-11-21）。它承载的
"临时文件分析"能力**没有删除**，而是**转移到「科研助手」页的对话输入框**——
那里现在原生支持多文件选择与拖拽，选中的文件只作用于当前这一次提问
（不入库、不生成索引与 Embedding），Excel / CSV / 图片也从那里上传。
这样"临时分析"发生在本该发生的位置（提问处），知识库页只负责**长期资产**，
两条路径不再在同一屏里争抢注意力。

交付形态是**无人讲解的公网链接**，评委只能靠文案自己分辨，
所以本页把"长期生效"直接写进标题与说明，而不是只写操作名。

⚠️ 2026-11-28 第 55 轮：原句还写了"与**单份上限**"，**已删除**。理由见
:func:`_upload_long_term` 的说明——那句"单份上限 50 MB"是不成立的**统一宣称**。
"""
from __future__ import annotations

import streamlit as st

from onboarding import friendly_error
# ⚠️ 2026-11-25 任务书 §九（性能）：``indexed_files`` 一律从 **ui_kb** 取
#    （它带 mtime+size 指纹缓存）。直接 `from app.kb import indexed_files`
#    会绕过缓存，每次完整解析 68 MB 的 meta.json（实测 0.52–0.73 s），
#    而本页原本一次渲染就要解析 3 次。
from ui_kb import (indexed_files, kb_available, kb_file_rows, kb_fts_status,
                   render_backups, render_offers, render_seed_init)
from views.demo_case import render_demo_case


def _fmt_num(n: int) -> str:
    """大数字加千分位（80,246）。

    ⚠️ 2026-11-28 第 55 轮（任务书 §4.1）：实测原值是**裸数字** ``80246``，
    六位数没有分隔符，扫读时要在心里数位。``ui-ux-design-pro`` 的
    ``Number Formatting`` 条也点名这条（"Use thousand separators"）。
    纯展示层格式化，**不改任何取数**。
    """
    try:
        return f"{int(n):,}"
    except (TypeError, ValueError):
        return str(n)


def _fmt_size(n: int) -> str:
    """字节数 → 人类可读（只用于弹窗里的**待入库清单**）。

    ⚠️ 不参与任何入库决策：真正的格式/大小校验仍在后端
    ``file_validation`` / ``office_text`` 里，这里显示多少都不会放宽或收紧它们。
    """
    try:
        size = float(n)
    except (TypeError, ValueError):
        return "-"
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return "-"


# ---------------------------------------------------------------------------
# 页面级 Session state 键与轮询参数（2026-11-30 第 56 轮）
# ---------------------------------------------------------------------------
#: 入库进度的轮询间隔（秒）。
#: ⚠️ 只在"确实有入库在跑"时才挂载轮询片段（见 :func:`_ingest_strip`）——
#:    空闲时轮询是纯浪费，本项目对"空闲不空转"有明确纪律（能卸就卸）。
_PERIODIC_SECONDS = 2.0

#: **本次渲染要打开哪个弹窗**。用一个键而不是五个布尔键，是为了保证
#: **同时最多一个弹窗**（Streamlit 不禁止叠两个 dialog，但两层遮罩会让用户
#: 点不到底下的那个）。派发见 :func:`_dialogs`。
DIALOG_KEY = "kb_dialog"
#: 资料详情弹窗看的是哪一份。
DETAIL_KEY = "kb_detail_name"
#: 待入库清单：``文件名 -> (bytes, mime)``（跨弹窗开关保留，见 :func:`_pending`）。
PENDING_KEY = "kb_ingest_pending"


def _upload_limit_mb() -> int:
    """单份上传上限（MB），**与对话框附件同源**。

    ⚠️ 必须复用 ``app.utils.file_validation.MAX_UPLOAD_MB``（配置键
    ``MAX_UPLOAD_MB``，默认 50）而不是在这里另写一个数：对话框附件
    （``views/assistant.py`` 的 ``_ATTACH_LIMIT_MB``）已经用这个源。两个入口
    各写一个数，早晚会一个 50 一个 200 —— 那时"同一个文件在附件里传得进、
    在知识库里传不进"就成了说不清的行为。

    ⚠️ 取不到时回退 50（与 ``file_validation`` 的默认值一致），**不让页面崩**：
    这是提示与限额，不是核心业务。
    """
    try:
        from app.utils.file_validation import MAX_UPLOAD_MB
        return int(MAX_UPLOAD_MB)
    except Exception:  # noqa: BLE001 - 与 assistant._max_upload_mb 同口径兜底
        return 50


#: 单份资料上传上限（MB）。2026-12-02 公网部署：显式传给 ``st.file_uploader``，
#: 让"界面写的上限"与"真正生效的拦截"是同一件事。
_KB_UPLOAD_LIMIT_MB = _upload_limit_mb()
#: 从详情弹窗跳到下架弹窗时，要预选的那一份。
OFFER_PREFILL_KEY = "kb_offer_prefill"
#: 2C：上次上传的**原件留存结果**（跨 rerun 保留 —— 失败必须被看见，
#: 不能因为 ``st.rerun()`` 刷新就消失，否则等于"把失败记成了成功"）。
_ORIGINALS_REPORT_KEY = "kb_originals_last_report"
#: 已处理过的表格行选（幂等闸，防止关掉详情弹窗后又被立刻弹出）。
_ROW_HANDLED = "kb_docs_row_handled"


def _index_overview(files: list[str]) -> None:
    """顶部概览：文件数 / 块数 / 索引一致性（全部取真实状态）。

    ⭐ 2026-11-28 第 54 轮（UI 美化方案 §4.1）：由「三行 label:value 列表」
    改为「一张概览卡 + 三列统计 + 右上角状态」。
    ⭐ **2026-11-28 第 55 轮**（《知识库与系统设置页面 UI 优化任务书》§2.1 + §4.1）：
    再改为**紧凑 chip 行**。任务书原文判据：
      「顶部统计卡片虽然有数字，但缺少清晰的主次和语义分组；'已入库文件、
        向量索引块、关键词索引块'应成为**简洁的状态摘要**，而不是**抢占页面
        视觉中心的大型后台指标**。」
    ⚠️ 为什么上一版（三列 20px/700）不达标：`.ahu-kpi-n` 用的是
      ``--ahu-fs-h2`` + ``font-weight: 700``，比页面标题还抢眼 —— 正是任务书
      点名的"大型后台指标"。而历史记录页那三个数（会话/任务/执行轨迹）
      用的是 ``.ahu-stat-chip``（胶囊、字号回落、与标签同处一行）。
      ⇒ 本页改为**复用历史页同一套类**，两页从此"看着一样"。
    ⚠️ **不新增类名**：曾想加一个"紧凑版 kpi"类，已否决 —— 同类异名会让两页
      在后续微调时各自漂移，而那正是任务书 §二 抱怨的现状成因。
    ⚠️ 信息一项未减：三个指标全在、状态标签仍在、空库态仍如实说明。
    ⚠️ ``files`` 由 ``render()`` 传入（它已经取过一次并带缓存）——避免同页
      重复调用（虽然缓存命中，但"调两次"会让以后换实现时误判调用量）。

    ⭐ **2026-11-30 第 56 轮**（任务书 §5.2 第 1 条）：**对齐时合并**。
    任务书原文判据：「…**避免两个索引数字并列造成重复**」。
      · 向量块数 == 关键词块数 且 ``in_sync`` ⇒ 说成一个「索引块」+ 状态标签；
      · 否则 ⇒ 三个指标**分开列**（已入库文件 / 向量索引块 / 关键词索引块）
        + 不一致提示 —— 合并会把"两个索引对不上"抹掉，那才是信息减损。
    """
    fstatus = kb_fts_status()
    vchunks = fstatus.get("vector_chunks") or 0
    fchunks = fstatus.get("fts_chunks") or 0
    in_sync = fstatus.get("in_sync")

    if files:
        # 状态标签用 ``.ahu-panel-tag``（小胶囊），不塞进数字 chip ——
        # 它是"状态词"不是"数值"，混进数值位会让读数失去对齐基准。
        def _chip(num: int, label: str) -> str:
            return (f'<span class="ahu-stat-chip">'
                    f'<span class="ahu-stat-chip-n">{_fmt_num(num)}</span>'
                    f'<span class="ahu-stat-chip-l">{label}</span></span>')

        # ---- 对齐且两块数相等：合并成一个"索引块"（任务书 §5.2 第 1 条）----
        # ⚠️ 合并的**前提**是"这两个数本来就是同一个数"。不相等时若也合并，
        #    就把"两个索引对不上"这个**必须被看见**的事实抹掉了 —— 那才是
        #    真正的信息减损（界面谎报比数字重复严重得多）。
        if in_sync and vchunks == fchunks:
            st.markdown(
                '<div class="ahu-stat-line">'
                + _chip(len(files), "已入库资料")
                + _chip(vchunks, "索引块")
                + '<span class="ahu-panel-tag">索引已对齐</span>'
                + '</div>',
                unsafe_allow_html=True,
            )
            st.caption("「索引块」= 向量索引与关键词索引的**同一个**块数"
                       "（两者相等才合并显示；不相等时会分开列出）。")
            return

        # ---- 不对齐 / 两块数不等：分开列，**绝不合并** ----
        tag = ('<span class="ahu-panel-tag err">未对齐</span>' if not in_sync
               else '<span class="ahu-panel-tag idle">未对齐</span>')
        st.markdown(
            '<div class="ahu-stat-line">'
            + _chip(len(files), "已入库文件")
            + _chip(vchunks, "向量索引块")
            + _chip(fchunks, "关键词索引块")
            + tag
            + '</div>',
            unsafe_allow_html=True,
        )
        st.warning(fstatus.get("hint")
                   or "关键词索引与向量索引块数不一致：检索可能漏召回，"
                      "可在「维护」标签里重建关键词索引。")
        return

    # 空库：与历史记录页**同一套居中状态面板**（``.ahu-empty``）——
    # 任务书 §六「加载、空状态、错误状态…都应沿用同一套视觉语言」。
    st.markdown(
        '<div class="ahu-empty">'
        '<div class="ahu-empty-ico">▤</div>'
        '<div class="ahu-empty-t">知识库还没有资料</div>'
        '<div class="ahu-empty-d">上传资料入库后，提问会自动带出处引用；'
        '索引建好后这里会显示文件数与块数。</div>'
        '</div>',
        unsafe_allow_html=True,
    )


def _render_ingest_strip(state: dict) -> None:
    """把一份进度摘要画成一条状态带（**只读**，不改任何入库状态）。"""
    status = state["status"]
    if status == "running":
        st.progress(state["ratio"],
                    text=f"{state['label']} · 第 {state['done']}/{state['total']} 份")
    elif status == "done":
        msg = f"入库已完成：{state['ok_files']} 份 / {state['chunks']} 块"
        if state["failed"]:
            msg += f"；{len(state['failed'])} 份未入库"
        st.success(msg)
    elif status == "interrupted":
        st.warning("上次入库**被中断**（页面被关闭或服务重启）："
                   "索引里已落地的部分**保留**，不会因此回退。"
                   + (f"中断前完成 {state['done']}/{state['total']} 份。"
                      if state["total"] else ""))
    else:
        st.error("入库未成功" + (f"：{state['note']}" if state["note"] else "。"))
        st.caption("入库需要「嵌入通道」（与对话模型分开配置）；"
                   "请在「系统设置」页检查后重试。")

    if state["failed"]:
        with st.expander(f"⚠️ {len(state['failed'])} 份未入库（点击查看原因）"):
            for item in state["failed"]:
                st.caption(f"· {item.get('name', '?')}："
                           f"{item.get('reason', '未知原因')}")

    st.caption("这条状态**写在数据目录里**（不是弹窗里的临时变量）："
               "关掉弹窗、刷新页面、重开浏览器后仍然看得到。")
    if st.button("知道了，收起这条", key="kb_ingest_strip_clear", width="stretch"):
        from app import ingest_track

        ingest_track.clear()
        st.rerun(scope="app")


@st.fragment(run_every=_PERIODIC_SECONDS)
def _live_ingest_strip() -> None:
    """**正在入库时**才挂载的自动刷新条（每 2 秒重读一次落盘快照）。

    ⚠️ 为什么单独做成片段：``run_every`` 会让这个函数周期性重跑；若把整页
    放进来，286 份资料的表格、备份列表也得跟着每 2 秒重算一遍。
    片段里只有一条进度带，重跑代价可以忽略。
    ⚠️ 跑完立刻 ``st.rerun(scope="app")`` **把片段本身卸掉** —— 不卸的话它
    会永远每 2 秒醒一次（本项目不允许"空闲空转"）。
    """
    from app import ingest_track

    state = ingest_track.summary()
    if not state.get("has") or state["status"] != "running":
        st.rerun(scope="app")
        return
    _render_ingest_strip(state)


def _ingest_strip() -> None:
    """页面级入库进度区（**始终在**，与弹窗是否打开无关）。

    ⚠️ 任务书 §5.2 的硬要求：「入库进度状态**不得只存在于弹窗里**」。
    故它挂在**标签页之外**（切换标签也一直可见），数据来自
    :mod:`app.ingest_track` 的落盘快照（弹窗关掉、页面刷新都抹不掉）。
    """
    from app import ingest_track

    if not ingest_track.read():
        return
    state = ingest_track.summary()
    if state["status"] == "running":
        _live_ingest_strip()
    else:
        _render_ingest_strip(state)


def _open_detail(name: str) -> None:
    """登记"要看哪一份"，并请求打开详情弹窗（真正渲染在 :func:`_dialogs`）。"""
    st.session_state[DETAIL_KEY] = name
    st.session_state[DIALOG_KEY] = "detail"


def _docs_section(files: list[str]) -> None:
    """「资料」标签：清单（搜索 + 筛选 + 表格）+ 详情入口。

    ⭐ **2026-11-30 第 56 轮**（任务书 §5.2）：由"折叠框里一张裸表格"改为
    「搜索 + 类型筛选 + 可点选行的表格 + 详情弹窗」。

    ⚠️ **不臆造列**：任务书 §5.2 提到"入库时间"，但索引元数据里**没有**这个
    字段（见 :func:`ui_kb.kb_file_rows`）。本项目的纪律是"如实不设该列"——
    拿别的字段凑一个"看起来像入库时间"的值属界面谎报。
    故列仍是**文件名 / 类型 / 块数**三列，并在说明里写清为什么没有第四列。

    ⚠️ 表格用 ``on_select="rerun"`` + ``selection_mode="single-row"``，**不做分页**：
    ``st.dataframe`` 前端走虚拟滚动（实测 286 行不会一次性铺满 DOM），
    搜索/筛选的用途是"缩小范围"，不是分页替代品。

    ⚠️ 除了点行，还给了一条 ``selectbox`` + 按钮的路：表格点选对**键盘操作**
    与**读屏**用户不友好（本项目要求界面能被键盘走通），两条路打开的是
    **同一个**详情弹窗，不存在两套详情。
    """
    st.markdown('<div class="ahu-sec">资料清单</div>', unsafe_allow_html=True)
    if not files:
        st.caption("知识库里还没有资料。点页面右上角「＋ 入库资料」开始。")
        return

    rows = kb_file_rows()
    q = st.text_input("搜索资料（按文件名）", key="kb_docs_q",
                      placeholder="例如 2024 / survey / .pdf")
    kinds = sorted({str(r.get("类型") or "-") for r in rows})
    kind = st.selectbox("类型筛选", ["全部类型"] + kinds, key="kb_docs_kind")

    needle = (q or "").strip().lower()
    shown = [r for r in rows
             if (not needle or needle in str(r.get("文件名", "")).lower())
             and (kind == "全部类型" or str(r.get("类型") or "-") == kind)]
    st.caption(f"共 {len(rows)} 份，当前显示 {len(shown)} 份"
               "（取自索引元数据，非本地目录扫描；块数 = 该文件在索引中的"
               "切块数量。索引元数据不含入库时刻，故不显示入库时间列。）")
    if not shown:
        st.info("没有匹配的资料：换个关键字，或把类型筛选设回「全部类型」。")
        return

    # ---- 第一条路：点表格里的一行 ----
    # ⚠️ 2026-11-30（第 56 轮 Phase 4 · 1366×768 实拍发现）：不给列宽时
    #    「文件名」会把宽度全吃掉，「块数」被挤到表格右边缘之外被裁掉
    #    （实测 1366px 下末列只剩半个表头）。故给三列**显式列宽**：
    #    文件名拿大头（它最长），类型/块数收窄 —— 一屏放得下，不出横向滚动。
    ev = st.dataframe(shown, width="stretch", hide_index=True, height=380,
                      on_select="rerun", selection_mode="single-row",
                      key="kb_docs_table",
                      column_config={
                          "文件名": st.column_config.TextColumn(
                              "文件名", width="large"),
                          "类型": st.column_config.TextColumn(
                              "类型", width="small"),
                          "块数": st.column_config.NumberColumn(
                              "块数", width="small"),
                      })
    picked = list(getattr(getattr(ev, "selection", None), "rows", []) or [])
    if picked:
        idx = int(picked[0])
        if 0 <= idx < len(shown):
            target = str(shown[idx].get("文件名", ""))
            stamp = (needle, kind, idx, target)
            # ⚠️ 幂等闸：行选中状态**跨次渲染保留**；不隔一层的话用户关掉
            #    详情弹窗后会立刻又被弹出来（"选择"还在那儿）。
            if st.session_state.get(_ROW_HANDLED) != stamp:
                st.session_state[_ROW_HANDLED] = stamp
                _open_detail(target)

    # ---- 第二条路：键盘 / 读屏（同一个弹窗）----
    c_pick, c_go = st.columns([3, 1], vertical_alignment="bottom")
    with c_pick:
        alt = st.selectbox("或按名称选择一份资料",
                           [r.get("文件名") for r in shown],
                           key="kb_docs_pick", index=None,
                           placeholder="输入关键字搜索文件名…",
                           help="表格支持点选行；这里给键盘操作与读屏用户留的"
                                "同一条路（打开的是同一个详情弹窗）。")
    with c_go:
        if st.button("查看详情", key="kb_docs_detail_btn", width="stretch",
                     disabled=alt is None):
            _open_detail(str(alt))


@st.dialog("资料详情")
def _detail_dialog() -> None:
    """资料详情弹窗：基本信息 + **下架入口**（任务书 §5.2）。

    ⚠️ 这里**不重复实现**下架：下架全项目只有一处实现
    （:func:`ui_kb.render_offers`：预演 → 勾选 → 确认三道门）。本弹窗只做
    一件事：把"要下架哪一份"这支接力棒交过去。
    理由：两处实现必然漂移，而漂移出来的那一处往往会变成**绕过安全门**的近路。
    """
    name = str(st.session_state.get(DETAIL_KEY) or "")
    row = next((r for r in kb_file_rows() if str(r.get("文件名")) == name), None)
    if row is None:
        st.caption(f"这份资料当前不在索引里：{name}")
        st.caption("可能已经下架，或索引刚被重建过。关闭本窗口后刷新列表即可。")
        return

    blocks = int(row.get("块数") or 0)
    st.markdown(
        f'<div class="ahu-panel">'
        f'<div class="ahu-panel-head">{name}</div>'
        f'<div class="ahu-panel-row"><span class="ahu-panel-k">类型</span>'
        f'<span class="ahu-panel-v">{row.get("类型") or "-"}</span></div>'
        f'<div class="ahu-panel-row"><span class="ahu-panel-k">索引块数</span>'
        f'<span class="ahu-panel-v">{_fmt_num(blocks)} 块</span></div>'
        f'</div>',
        unsafe_allow_html=True,
    )
    st.caption("块数 = 这份资料在索引中的切块数量；提问命中其中任意一块，"
               "引用里就会带出它。")
    st.caption(_originals_note())

    # ⚠️ 警示文字必须用 **HTML 标签**，不能写 Markdown 的 ``**``：
    #    这一段是 ``unsafe_allow_html=True`` 的 HTML 串，Markdown 不解析，
    #    ``**全部块**`` 会原样显示成星号（第 55 轮踩过的坑，已加探针钉死）。
    st.markdown('<div class="ahu-risk">'
                '下架会从索引中移除这份资料的<b>全部块</b>，且<b>不可撤销</b>'
                '（只能从备份找回，或重新入库）。'
                '</div>', unsafe_allow_html=True)

    if st.button("前往「资料下架」…", key="kb_detail_offer", width="stretch"):
        st.session_state[OFFER_PREFILL_KEY] = name
        st.session_state[DIALOG_KEY] = "offer"
        st.rerun()


def _pending() -> dict:
    """待入库清单（``文件名 -> (bytes, mime)``）。

    ⚠️ 为什么要**自己再存一份**：``st.file_uploader`` 的选择状态属于那一次
    渲染树，弹窗一关就没了。"选了 20 份 → 想起来还要再选 3 份 → 先关掉弹窗
    去看看清单"是再正常不过的操作，而它会把已选内容**全部清空** ——
    那是**界面的责任**，不是用户的失误。故把字节收进 Session state：
    弹窗重开还在，并且能逐条核对、一键清空。
    """
    return st.session_state.setdefault(PENDING_KEY, {})


@st.dialog("入库资料")
def _upload_long_term() -> None:
    """入口 A：入库到知识库（长期生效，可慢，可多选）——**弹窗形态**。

    ⭐ 2026-11-28 第 54 轮（UI 美化方案 §4.1）：方案原文要求
    「把『长期保存』和『临时分析』明确**分成两个入口**。长期入库作为
    **主卡片**，临时分析说明作为**次级提示**，不要让两种用途混在一段长文字中。」
    ⚠️ 改前的实况正是方案点名的那个问题：三条并列 caption
    （长期生效说明 / 50MB+慢的预期 / 临时分析去哪做）**同为弱化小字、无主次**，
    读者要读完整段才能分辨"哪个是这一页能做的、哪个要去别处"。
    ⚠️ 改法（只调呈现，不动任何功能）：
      · 长期入库：区块标题 + **主说明**（只有这一句是"本页主操作"的口吻）
      · 慢与限额：并入主说明下方一行，不再单独占一段
      · 临时分析：抽成**独立次级提示块** ``.ahu-note`` —— 它是"另一个入口"，
        必须与主入口在视觉上分开（有底色、有边界），而不是混在说明流里
    ⚠️ 信息一项未减：三条原本要说的事都在，只是主次分开。

    ⭐ 2026-11-28 第 55 轮：删除"单份上限 **50 MB**"（原为三处：本函数两处
    caption + ``st.file_uploader`` 的 label）。用户原话：「入库到知识库里面的
    文件，它的文本大小不应该被限制。如果没有限制，直接将这句话删掉。」
    ⚠️ **实测证据**（``_faoscratch/r55_struct/probe_size_limit.py``，只读探针）：
      · ``.csv`` / ``.xlsx`` / ``.pptx`` / ``.doc`` … 走 ``office_text``
        → **有** 50 MB 硬校验（``MAX_OFFICE_BYTES``，实测 60 MB 抛 ``FILE_TOO_LARGE``）；
      · ``.pdf`` / ``.txt`` / ``.md`` 走 pymupdf / 直接 decode
        → **无任何长度校验**（实测 60 MB ``.txt`` 一路走到切块，未被拦）；
      · 本上传口**未传** ``max_upload_size``（对比 ``views/assistant.py`` 的
        ``max_upload_size=_ATTACH_LIMIT_MB``）⇒ 兜底是 Streamlit 默认值。
    ⇒ 写"单份上限 50 MB"等于把**部分格式**的校验说成**全局**限制，
      对 PDF / txt / md 是**凭空多出的限制**，属"界面谎报"，故删除。
    ⚠️ 残留如实告知：Office 类超限时**不会静默**——``ingest_files`` 会把该份
      记入 ``report["failed"]``，界面显示「⚠️ N 份未入库（点击查看原因）」+
      真实原因「文件超过 50 MB 上限」。**故删文案不会造成无提示的失败。**
    ⚠️ 刻意**不擅自放宽** ``MAX_OFFICE_BYTES``：它是 ``file_validation`` /
      ``docx_text`` / ``office_text`` **三处共享**的常量，对话框附件路径同样在用，
      改它会越过红线「附件解析逻辑不得改动」。

    ⭐ **2026-11-30 第 56 轮**（任务书 §5.2）：由**页内常驻区块**改为**弹窗**。
    判据（任务书 §4.1 第 1/2 条）：「页面只展示状态与操作入口，具体设置与
    表单放入弹窗」「避免首屏被表单占满」。
    ⚠️ 真正"搬进弹窗"的只有**上传控件与入库按钮**；入库的实现（先存原件、
      再建索引、进度回调、失败明细）**一字未改**。
    ⚠️ "临时分析"那条指路文案**不在本弹窗里**：它被搬到页头 ⓘ 气泡
      （见 :func:`render`）—— 它是"另一个入口"的说明，放进入库弹窗等于又把
      两种用途混回一段话（第 54 轮刚分开的东西不能再粘回去）。
    ⚠️ 原件留存说明与上次留存结果**也不在本弹窗里**：弹窗会关，而"原件存哪、
      上次有没有留存失败"是需要常在的信息，归「维护」标签。
    """
    pend = _pending()
    if kb_available():
        st.caption("入库后**长期生效**：之后任何提问都能检索到这些内容并带出处引用。"
                   "大批量资料（几十份、上百 MB）**慢一些是正常的** —— 系统会分批"
                   "向量化并显示进度。可多选；也可以分几次选，已选的不会丢。")
    else:
        st.info("知识库还是空的。上传资料入库后，提问会自动带出处引用。"
                "可多选；大批量资料会分批向量化并显示进度。")

    kb_files = st.file_uploader(
        "选择要入库的资料（PDF / Word / Excel / PPT / CSV / RTF / MD / TXT，"
        "可多选）",
        type=["pdf", "docx", "doc", "rtf", "md", "txt",
              "xlsx", "xls", "csv", "pptx", "ppt"],
        key="kb_uploader", accept_multiple_files=True,
        # ⚠️ **2026-12-02 公网部署：显式给出上传上限（此前靠 Streamlit 默认 200MB）**。
        #    为什么现在必须显式给：
        #      公网演示实例的**进程内存是固定的**（Streamlit Cloud 约 1GB 级），
        #      而入库走"整份读进内存 → 解析 → 切块 → 向量化"。没人管的话，一份
        #      200MB 的 PDF 就足以把这个实例拖垮 —— 拖垮的不是某个人的会话，
        #      是**同一实例上所有人的页面**。⇒ 上限从"默认值"变成"设计值"。
        #    为什么取 50MB：一份典型的论文/报告 PDF 在 5–20MB，50MB 留了 2 倍余量；
        #      同时与 Office 解析链路上既有的 ``MAX_OFFICE_BYTES``（50MB）**对齐**，
        #      避免出现"PDF 能传 50MB、xlsx 只能传 50MB"之外的第二套口径。
        #    ⚠️ 这与第 55 轮"删掉 50MB 文案"**不矛盾**：那一轮删的是"**没有真正
        #      生效的**全局限制声明"（当时本入口未传 ``max_upload_size``，PDF/txt
        #      实际无校验）。现在上限是**真的在生效**的，文案与行为一致，可以说。
        max_upload_size=_KB_UPLOAD_LIMIT_MB,
        # ⚠️ 上传框里的英文（「Upload」「50MB per file」）是 Streamlit 前端组件库
        #    自带的文案，改不动（CSS 隐藏随版本失效，且会连"可拖入"的提示一起藏掉）。
        #    ⇒ 如实做法：把**上限**与**操作方式**用中文说明贴在 ⓘ 里，
        #    不让用户去猜那行英文是什么意思。
        help=f"点「Browse files」或把文件拖进虚线框即可；单份文件上限 "
             f"{_KB_UPLOAD_LIMIT_MB}MB（超限的文件会被直接拦下，不会入库）。"
             "一次选多份也行，系统会排队逐份入库并显示进度。",
    )
    for item in (kb_files or []):
        pend[item.name] = (item.getvalue(), getattr(item, "type", None))

    # ⚠️ 2026-11-26 UI 定稿（任务书 §三「克制留白、低噪声」）的取舍继续遵守：
    #    此处曾有一行 ``已入库 {N} 份：<前三个文件名>`` 的 caption，**已删除**。
    #    三条理由：① 信息重复（概览 chip 已报份数，资料表格已列全量）；
    #    ② 暴露种子资料的长哈希文件名，对使用者毫无意义，还把视觉重心从
    #    "上传"拉走；③ 参考图里操作区上方不放"库里有什么"的清单。
    #    ⚠️ 信息未丢：份数在概览 chip，完整清单在「资料」标签的表格里。
    if not pend:
        st.caption("还没有选择文件。选好后这里会列出待入库清单，可逐条核对。")
    else:
        _total = sum(len(_b) for _b, _m in pend.values())
        st.caption(f"待入库 **{len(pend)}** 份 · 合计 {_fmt_size(_total)}：")
        with st.expander("核对清单", expanded=False):
            for _n, (_b, _m) in pend.items():
                st.caption(f"· {_n}（{_fmt_size(len(_b))}）")
        if st.button("清空待入库清单", key="kb_ingest_clear", width="stretch"):
            pend.clear()
            st.rerun()

    # ⭐ "临时分析"指路文案已**移出本弹窗**，改挂页头 ⓘ 气泡（见 :func:`render`）：
    #    放进弹窗等于把第 54 轮刚分开的两种用途又粘回一段话。
    # ⚠️ 原件留存说明与"上次留存结果"同样移出（归「维护」标签）：它们讲的是
    #    "库里的原件现状"，与"这次要上传什么"不是同一件事；而且弹窗会关，
    #    这类需要常在的信息不该随弹窗一起消失。
    #
    # ⚠️ 没有待入库文件时**不渲染**入库按钮：空按钮点下去只会报"没有文件"，
    #    不如不给（本项目不许有"点一下就报错的假入口"）。
    if not pend:
        return

    if st.button("入库到知识库", width="stretch", type="primary"):
        from app import ingest_track, originals
        from app.kb import ingest_files

        # 字节只读一次，原件与索引共用（Streamlit 的 UploadedFile 自带缓存）。
        items = [(n, b, m) for n, (b, m) in pend.items()]

        # ---- 第一步：先存**原件**（权威副本，丢了不可再生）----
        # 顺序是刻意的：索引失败可重跑 embedding 换回来，原件没存就真没了。
        tally: dict = {"saved": 0, "reused": 0, "skipped": 0, "failed": []}
        for _name, _data, _mime in items:
            res = originals.save_original(_name, _data, mime=_mime)
            if res["status"] in ("saved", "reused", "skipped"):
                tally[res["status"]] += 1
            else:
                tally["failed"].append({"name": res.get("name", _name),
                                        "reason": res.get("reason", "未知原因")})
        tally["backend"] = originals.durability()["backend"]
        st.session_state[_ORIGINALS_REPORT_KEY] = tally
        _render_originals_report(tally)

        # ---- 第二步：再做**可重建的**索引（原路径、原参数不变）----
        # 入库是"长期存储"路径：**可以慢，但必须可见**。
        #
        # ⭐ 2026-11-30 第 56 轮（任务书 §5.2）：进度**同时**写一份到
        #    :mod:`app.ingest_track`（落盘）。弹窗里的这条 bar 会随弹窗消失，
        #    而页面上那条由落盘快照驱动的状态带**不会** —— 两者分母相同
        #    （都用 ``files_total`` / ``files_done``），不会出现两处数字打架。
        ingest_track.start([n for n, _b, _m in items])
        bar = st.progress(0.0, text=f"准备入库 {len(items)} 份资料…")
        status = st.empty()

        def _on_progress(info: dict) -> None:
            g, gs = int(info.get("group") or 0), int(info.get("groups") or 0) or 1
            fd = int(info.get("files_done") or 0)
            ft = int(info.get("files_total") or len(items)) or 1
            cd = int(info.get("chunks_done") or 0)
            bar.progress(min(1.0, fd / ft), text=f"向量化中 · 第 {g}/{gs} 组")
            status.caption(f"已入库 {fd}/{ft} 份 · {cd} 块")
            ingest_track.update(done=fd, chunks=cd, total=ft)

        try:
            report = ingest_files(
                [(name, data) for name, data, _ in items],
                on_progress=_on_progress,
            )
            ingest_track.finish(ok_files=report["ok_files"],
                                failed=report["failed"],
                                chunks=report["chunks"],
                                total=report["total"])
            bar.progress(1.0, text="向量化完成")
            if report["ok_files"]:
                st.success(f"入库完成：成功 {report['ok_files']} 份 / "
                           f"{report['chunks']} 块，索引现有 {report['total']} 块")
            if report["failed"]:
                with st.expander(f"⚠️ {len(report['failed'])} 份未入库（点击查看原因）"):
                    for item in report["failed"]:
                        st.caption(f"· {item['name']}：{item['reason']}")
            if report["ok_files"] or report["failed"]:
                # 收尾：把已入库的清出待入库清单，免得下次重复入库同一批；
                # 失败的那些**留在清单里**（用户可能只想修好再试一次）。
                _failed_names = {str(i.get("name") or "") for i in report["failed"]}
                for _n in [k for k in pend if k not in _failed_names]:
                    pend.pop(_n, None)
                st.rerun()
            else:
                ingest_track.abort("没有可入库的文本块（文件可能为空或格式不可切块）")
                bar.empty()
                st.warning("没有可入库的文本块（文件可能为空或格式不可切块）。")
        except Exception as exc:  # noqa: BLE001
            # 入库要调嵌入 API，最常见的失败是嵌入 Key 未填/无效/网络不通。
            ingest_track.abort(friendly_error(exc))
            bar.empty()
            status.empty()
            st.error(f"入库失败：{friendly_error(exc)}")
            st.caption("入库需要「嵌入通道」（与对话模型分开配置）；"
                       "请在「系统设置」页检查。")


#: 2C：上次上传的**原件留存结果**（跨 rerun 保留 —— 失败必须被看见，
#: 不能因为 ``st.rerun()`` 刷新就消失，否则等于"把失败记成了成功"）。
_ORIGINALS_REPORT_KEY = "kb_originals_last_report"


def _originals_note() -> str:
    """原件存在哪、能扛住什么（**照实说**，不承诺云端持久 · 约束 4）。"""
    try:
        from app import originals
        info = originals.durability()
    except Exception:  # noqa: BLE001 - 说明性文案不该拖垮整页
        return "原件保存在本机数据目录（blobs/）。"
    return f"原件存放：{info['backend']} —— {info['note']}"


def _render_originals_report(tally: dict) -> None:
    """把"原件留存结果"如实渲染（成功一份不夸，失败一份不漏）。"""
    bits = []
    if tally.get("saved"):
        bits.append(f"新增 {tally['saved']} 份")
    if tally.get("reused"):
        bits.append(f"复用 {tally['reused']} 份")
    if tally.get("skipped"):
        bits.append(f"跳过空文件 {tally['skipped']} 份")
    if bits:
        st.caption("原件已保留：" + " / ".join(bits)
                   + f"（存于 {tally.get('backend', 'blobs')}，可按内容复用）")
    failed = tally.get("failed") or []
    if failed:
        st.warning(f"有 {len(failed)} 份原件**未能保存**"
                   "（这些文件没有留下权威副本，索引即便成功也不代表原件在手）：")
        for item in failed:
            st.caption(f"· {item.get('name', '?')}：{item.get('reason', '未知原因')}")


def _web_collect_entry() -> None:
    """网站资料采集入口（现在归入「采集与种子库」标签）。

    ⭐ **2026-11-30 第 56 轮**（任务书 §5.2）：「网站采集…**放在独立标签**」
    ⇒ 少了外层 ``st.expander``。判据：标签本身已经回答"这块内容在哪"，
    再套一个与区块标题同名的折叠框，就是任务书点名的
    「标题与折叠框名称重复的写法」。

    ⚠️ 那句说明 caption **保留在标签里**（它是"扫描不写库"的关键预期，
    不能随折叠框一起消失）。

    2026-11-22 起，这里**不再是"未实现"占位**，而是真正的采集区块
    （实现见 :mod:`views.web_collect`）。本函数保留为**薄封装**：
    页面结构（区块编号、标题层级）归知识库页，采集逻辑归采集模块。

    ⚠️ 导入失败时**如实降级**：采集模块本身可能因为缺依赖/状态库损坏而
    导入不起来，那种情况下必须显示"该功能当前不可用 + 原因"，
    而不是让整页白屏，也**不能**退回成"点一下就报错"的假入口。
    """
    st.caption("按你给定的站点范围发现公开可下载文件，逐个确认后才入库；"
               "扫描阶段**不写入**正式索引。")
    try:
        from views.web_collect import _web_collect_entry as _render
    except Exception as exc:  # noqa: BLE001 - 依赖异常不应拖垮整页
        st.error(f"网站采集功能当前不可用：{type(exc).__name__}: {str(exc)[:140]}")
        st.caption("其余功能不受影响：本页仍可上传本地文件入库，"
                   "也可在「科研助手」页做临时分析。")
        return
    _render()


def _index_status_and_repair() -> None:
    """索引状态与文件管理操作。"""
    st.markdown('<div class="ahu-sec">索引状态与维护</div>', unsafe_allow_html=True)
    fstatus = kb_fts_status()
    vchunks = fstatus.get("vector_chunks") or 0
    if not vchunks:
        st.caption("尚未建立索引（知识库为空）。")
        return

    if fstatus.get("in_sync"):
        st.caption(f"关键词索引：{fstatus['fts_chunks']} 块 · 已对齐"
                   f"（{fstatus.get('backend', '-')}）")
    else:
        st.warning(fstatus.get("hint") or "关键词索引与向量索引不一致。")
        if st.button("重建关键词索引", width="stretch"):
            from app.kb import rebuild_fts
            ok, message, _ = rebuild_fts()
            if ok:
                st.success(message)
                st.rerun()
            else:
                st.error(message)


# ---------------------------------------------------------------------------
# ⑤ 维护标签：三张卡片 + 三个弹窗（索引体检 / 备份与恢复 / 资料下架）
# ---------------------------------------------------------------------------

def _maint_card(title: str, desc: str, action: str, key: str,
                danger: bool = False) -> bool:
    """画一张维护卡并返回"按钮是否被按下"。

    ⚠️ 卡面是 HTML、按钮是**原生控件**：Streamlit 的按钮没法塞进 markdown 串里。
    故拼法是"上面一块卡面 + 紧贴一个通栏按钮"——视觉上仍是一张卡，
    但按钮保住原生语义（键盘、读屏、自动化测试都走得到）。
    ⚠️ 卡面里**不放**任何 Markdown 星号：这是 ``unsafe_allow_html`` 的 HTML 串，
    ``**`` 不解析、会原样显示成星号（第 55 轮踩过的坑）。
    """
    mark = '<span class="ahu-panel-tag err">不可恢复</span>' if danger else ''
    st.markdown(f'<div class="ahu-panel">'
                f'<div class="ahu-panel-head">{title}{mark}</div>'
                f'<div class="ahu-panel-row">'
                f'<span class="ahu-panel-v">{desc}</span></div>'
                f'</div>', unsafe_allow_html=True)
    return bool(st.button(action, key=key, width="stretch",
                          type="primary" if danger else "secondary"))


@st.dialog("索引体检")
def _health_dialog() -> None:
    """索引体检弹窗（低频动作，不必占首屏）。

    ⚠️ 逻辑一行未改：弹窗里跑的仍是原来的 :func:`_index_status_and_repair`
    （含"重建关键词索引"这类写操作，其自身的确认/提示流程原样保留）。
    """
    _index_status_and_repair()


@st.dialog("备份与恢复")
def _backup_dialog() -> None:
    """备份与恢复弹窗。

    ⚠️ 恢复路径一行未改：仍是原来的 :func:`ui_kb.render_backups`
    （先 ``verify_backup`` 校验、再 ``restore_index`` 换回去）。
    """
    st.caption("恢复会把索引**整个**换回所选时点的样子；恢复前先校验备份完整性。")
    render_backups()


def _maint_section() -> None:
    """「维护」标签：**三张并排卡片**（索引体检 / 备份与恢复 / 资料下架）。

    ⚠️ 卡片里的动作**只负责开弹窗**：按钮本身不做任何写操作，写操作全在弹窗
    内的既有实现里 —— 这样"危险动作必须先点进弹窗"是**结构上**保证的，
    不依赖某个按钮的措辞。

    ⭐ 2026-11-30 第 56 轮（任务书 §5.2「三张并排卡片…每张一个按钮，点开弹窗」）
    —— 三张真的并排了。这里换掉了上一轮那条 ``st.divider()``，理由不是"为了
    好看"，而是**它已经无事可做**：
      · 上一轮三者都在同一屏顺序平铺，分隔线承担"把删除与恢复隔开"的职责；
      · 本轮下架与恢复各自进了**各自的弹窗**（:func:`_offer_dialog` /
        :func:`_backup_dialog`），由 :func:`_dialogs` 按**互斥**的 ``want``
        值派发 —— 同一时刻最多只有一个弹窗存在，两者**在物理上不可能同屏**。
      ⇒ 隔离强度是**升**的（从"一条线"升级为"不同弹窗"），而任务书 §4 第 7 条
        又要求"减少无意义的分隔线"。两条一起看：这条线已无意义，删。
      ⚠️ 契约随之改写（不是放宽）：既有回归从"源码里 render_backups() 与
        render_offers() 之间有 st.divider()"改为**更强的**"两者分别由两个
        不同弹窗承载、且派发互斥"（见 tests/app_test.py 的两处断言）。
    ⚠️ 「资料下架」的危险性靠**三重可见信号**表达，不靠位置：卡片标题写明
      "不可恢复 · 需从备份找回" + 右上角红色小胶囊"不可恢复"（复用既有错误
      色，见 ui_theme.py 的 .ahu-panel-tag.err）+ 弹窗内的 ``.ahu-risk`` 警示条。
    """
    st.markdown('<div class="ahu-sec">维护与备份</div>', unsafe_allow_html=True)
    st.caption("这些是低频或高风险动作，默认都不会自己跑；"
               "点开卡片上的按钮之后再决定。")

    c1, c2, c3 = st.columns(3)
    with c1:
        if _maint_card("索引体检",
                       "查看向量索引与关键词索引是否对齐；不对齐时可重建关键词索引。",
                       "打开索引体检", "kb_open_health"):
            st.session_state[DIALOG_KEY] = "health"
    with c2:
        if _maint_card("备份与恢复",
                       "查看可校验的索引备份，必要时把索引回滚到某个时点。",
                       "打开备份与恢复", "kb_open_backup"):
            st.session_state[DIALOG_KEY] = "backup"
    with c3:
        if _maint_card("资料下架（不可恢复 · 需从备份找回）",
                       "从索引中移除资料：下架后提问不再检索到它们；"
                       "不调用嵌入接口，也不动原件。",
                       "打开资料下架", "kb_open_offers", danger=True):
            st.session_state[DIALOG_KEY] = "offer"

    # ---- 原件留存：需要**常在**的信息，故放这里（不放会关掉的弹窗里）----
    st.caption(_originals_note())
    _last = st.session_state.get(_ORIGINALS_REPORT_KEY)
    if _last:
        _render_originals_report(_last)


@st.dialog("资料下架")
def _offer_dialog() -> None:
    """资料下架弹窗。

    ⚠️ 全项目**唯一**的下架实现仍是 :func:`ui_kb.render_offers`
    （预演 → 勾选 → 确认，三道门原样保留）。本函数只做两件事：
    接住"从资料详情跳过来要预选哪一份"，以及把三道门搬进弹窗。
    """
    pre = st.session_state.pop(OFFER_PREFILL_KEY, None)
    if pre:
        # ⚠️ 必须在 render_offers() **之前**写：widget 一旦在本次 run 里
        #    实例化过，再改它的 key 会直接报错。
        st.session_state["kb_offers_pick"] = [pre]
    # ⚠️ 2026-11-30：这里用 ``.ahu-risk`` 警示条而不是普通 caption ——
    #    本弹窗**就是**危险区，风险说明应当有"读一眼就知道这是警告"的份量。
    #    配色**全部沿用**主题里既有的错误档（见 ui_theme.py 的 .ahu-panel-tag.err
    #    与 .ahu-risk 两段），本文件不写任何色值 ⇒ 新增颜色值 0。
    #    ⚠️ HTML 串里**不能**写 Markdown 的 ``**``（会原样显示星号），用 <b>。
    st.markdown('<div class="ahu-risk">'
                '下架会从索引中移除所选资料的<b>全部块</b>，且<b>不可撤销</b>'
                '（只能从备份找回，或重新入库）。'
                '</div>', unsafe_allow_html=True)
    st.caption("操作仍需**先预演、再勾选确认**两道门。")
    render_offers()


# ---------------------------------------------------------------------------
# ⑥ 采集与种子库标签
# ---------------------------------------------------------------------------

def _collect_steps() -> None:
    """三步采集引导：**当前步由真实状态决定**，不是装饰。

    ⚠️ 判据（任务书 §5.2）：「网站采集改成**三步状态引导**…并显示**当前
    处于哪一步**」。故每一步的"当前/已完成"都从 :mod:`views.web_collect`
    真实写在 Session state 里的键推导；**读不到就老实退回第一步**，不猜
    （猜错会让用户以为扫描已经跑过了）。
    """
    steps = [
        ("填入网站地址并开始扫描",
         "只访问站点内公开可下载的文件；不登录、不越权。"),
        ("核对扫描发现的文件",
         "逐项确认要入库的对象。扫描阶段**不写入**正式索引。"),
        ("确认入库",
         "只把你勾选的文件入库；是否允许下载由站点自己的规则决定。"),
    ]
    try:
        from views import web_collect as _wc

        cur = 1
        if st.session_state.get(getattr(_wc, "SS_RUNNING", ""), False):
            cur = 2
        elif st.session_state.get(getattr(_wc, "SS_TASK", "")):
            cur = 3 if st.session_state.get(getattr(_wc, "SS_SELECTED", "")) else 2
    except Exception:  # noqa: BLE001 - 引导条属展示层，异常不该拖垮采集区
        cur = 1

    for idx, (title, desc) in enumerate(steps, start=1):
        cls = "ahu-step" + (" on" if idx == cur else
                            (" done" if idx < cur else ""))
        no = "✓" if idx < cur else str(idx)
        st.markdown(f'<div class="{cls}">'
                    f'<span class="ahu-step-no">{no}</span>'
                    f'<span>{title}</span>'
                    f'<span class="ahu-step-tool">{desc}</span>'
                    f'</div>', unsafe_allow_html=True)


def _collect_section() -> None:
    """「采集与种子库」标签：三步引导 + 网站采集 + 种子资料初始化。

    ⚠️ 这两个东西放在**同一个标签**里是有理由的：它们都是"把外面的东西
    弄进知识库"，区别只是"从网上"还是"从随项目附带的种子包"。
    ⚠️ 区块标题只保留一个 ``网站知识采集``（**全页唯一**）——
    改造前是"区块标题 + 同名折叠框标题"各一遍（同一句话出现两次）。
    """
    st.markdown('<div class="ahu-sec">网站知识采集</div>', unsafe_allow_html=True)
    _collect_steps()
    _web_collect_entry()

    st.markdown('<div class="ahu-sec">种子资料初始化</div>', unsafe_allow_html=True)
    st.caption("首次建库用：把随项目附带的种子资料导入知识库。"
               "**只打开界面不会导入** —— 必须在这里点按钮。")
    try:
        render_seed_init()
    except Exception as exc:  # noqa: BLE001 - 种子区异常不应拖垮整页
        st.caption(f"种子知识库区域加载异常：{str(exc)[:120]}")


def _dialogs() -> None:
    """页面末尾**统一派发**弹窗（同时最多一个）。

    ⚠️ 为什么用"页面级标志 + 末尾派发"而不是"按钮里直接调用 dialog 函数"：
    详情弹窗里要能**跳到**下架弹窗（跨弹窗导航）。若在按钮的 ``if`` 分支里
    直接调用，跳转就只能靠嵌套 dialog（Streamlit 不支持），或者复制一份
    下架流程（那就是第二处实现 ⇒ 安全门漂移）。
    ⚠️ 用 ``pop`` 而不是 ``get``：标志**用完即弃**，否则用户点 X 关掉弹窗后，
    下一次 rerun 又会把它弹出来（关不掉）。故"关掉"= 标志自然消失。
    """
    want = st.session_state.pop(DIALOG_KEY, "")
    if want == "ingest":
        _upload_long_term()
    elif want == "detail":
        _detail_dialog()
    elif want == "health":
        _health_dialog()
    elif want == "backup":
        _backup_dialog()
    elif want == "offer":
        _offer_dialog()


def render() -> None:
    """页面入口（由 ``st.navigation`` 调用）。

    ⭐ **2026-11-28 第 55 轮**（《知识库与系统设置页面 UI 优化任务书》）：
    由「7 个区块**平铺**、同等权重竖排」改为「**日常区优先 + 维护区折叠**」。

    ⚠️ 改前问题的实证（不是猜）：改造前本函数从概览一路排到种子初始化，
      共 7 个 ``.ahu-sec`` 区块**全部默认可见**，无折叠、无主次 ——
      要滚 3–4 屏才看得到「资料下架」。任务书 §2.1 逐条点名：
        · 「"入库到知识库""只想分析一份文件""索引状态与维护""备份与恢复"
           "资料下架"等内容**连续纵向堆叠**，说明文字较长，区块之间缺少层级节奏」
        · 「索引备份、恢复、资料下架等**低频或高风险操作**应与日常上传操作
          区分，避免所有功能以**相同权重**呈现」

    ⚠️ **第 55 轮只加折叠，不删功能、不改实现**：7 个区块各自仍调用**原来的
      函数**（``_upload_long_term`` / ``render_backups`` / ``render_offers`` /
      ``render_seed_init`` …），只是把「维护与备份」三块包进 ``st.expander``。

    ⭐ **2026-11-30 第 56 轮**（任务书 §5 知识库页方案）：折叠 → **标签页 + 弹窗**。
    ⚠️ 为什么折叠不够：折叠能"藏起来"，但**藏起来不等于有层次** ——
      任务书 §2.1 的原话是「所有功能**以相同权重呈现**」，而折叠只是把 7 个
      同级区块压成 7 个同级折叠框，**权重问题原样存在**（7 个同级折叠标题
      仍然是一次性摊在首屏的 7 行）。
      标签页 + 弹窗才有**两级权重**：一级（标签）回答"这事属于哪一类"，
      二级（卡片/弹窗）回答"具体做哪一件"。

    ⚠️ 本轮的**功能位置表**（判据仍是使用频率，不是"重不重要"）：
        · 页头常驻：唯一主操作「＋ 入库资料」+ 两种上传方式 ⓘ 气泡
        · 首屏常驻：概览 chip 行、入库进度条（**在标签外**，切标签也可见）
        · 「资料」标签：清单（搜索/筛选/点行看详情）+ 演示案例
        · 「维护」标签：索引体检 / 备份与恢复 / 资料下架（后两者与前者分隔）
        · 「采集与种子库」标签：三步引导 + 网站采集 + 种子初始化
      任务书 §4.2 明写「首屏优先展示：页面标题、知识库状态摘要、
      **长期入库入口**、资料列表入口/摘要」「**低频维护操作放在次级区域**，
      不要与上传入口争夺视觉焦点」。

    ⚠️ **一行业务逻辑都没改**：入库仍走 ``kb.ingest_files``（先存原件再建索引）、
      下架仍走 ``kb.remove_files`` 的两道门（预演 + 勾选）、恢复仍走
      ``kb.restore_index``（先 ``verify_backup`` 校验）—— 本轮改的全是
      "这些东西**摆在哪、以什么形态出现**"。

    ⚠️ **不改成左右主从**：任务书 §三 原文「将历史记录页面作为视觉基准，
      **复用其设计语言，而不是机械复制它的页面结构**」。用户也明确要求
      「不是左右主从，是视觉上的变化」。历史页之所以是左右，是因为它有
      "选一条记录看详情"的天然对象；知识库/设置是**功能集合**，
      没有这个对象，强行分栏只会造出空列。
    """
    # ⚠️ 不再渲染主区品牌头：左导航（每页常驻）已经显示产品名，主区再来一次
    # 就是同一个名字在同一屏出现两遍（实测截图确认）。非首页的页面以**页面标题**
    # 开篇，品牌归属由导航承担 —— 首页是例外，那里品牌属"简短欢迎语"的一部分。
    #
    # ⚠️ 2026-11-26 最终一轮 UI 定稿（任务书 §三）：标题下**只留一句**说明。
    # ⚠️ 2026-11-28 第 54 轮（UI 美化方案 §三 + §9.3）：主内容**统一版心**后，
    #    本页按方案允许放宽到 1160px（资料表格列多）。页面标识类 ``ahu-page-kb``
    #    供 CSS 按页差异化限宽（CSS 无法按文字内容选元素，必须有显式钩子）。
    # ⚠️ 2026-11-28 第 55 轮：版心 1160 → **1120px**（与全局同值）。
    #    任务书 §六「建议先以约 1040–1120px 作为桌面端内容最大宽度的审查起点」，
    #    1160 已超出该区间；而资料表格在 1120 下仍有足够宽度（四列：文件名/
    #    类型/块数 + 操作），实测见验收记录。判据是"不拥挤"，不是"越宽越好"。
    # ---- 页头：标题 + 唯一主操作（任务书 §5.2 / §4.1 第 1 条）----
    # ⚠️ 主操作**只有一个**，放右上角 —— 任务书 §3.1「一个页面只保留一个主
    #    操作」。其余动作（体检 / 备份 / 下架 / 采集 / 种子）全部退到标签页或
    #    弹窗里，首屏不再被表单与长说明占满。
    c_title, c_act = st.columns([3, 1], vertical_alignment="bottom")
    with c_title:
        st.markdown('<div class="ahu-page-title ahu-page-kb">知识库</div>',
                    unsafe_allow_html=True)
        st.caption("管理检索资料、索引与备份。")
    with c_act:
        if st.button("＋ 入库资料", key="kb_open_ingest", type="primary",
                     width="stretch"):
            st.session_state[DIALOG_KEY] = "ingest"

    # ---- 两种上传方式的区别：压缩成页头 ⓘ 气泡（任务书 §5.2）----
    # ⚠️ 为什么用 ``st.popover`` 而不是放进入库弹窗：这段文字讲的是"另一条
    #    路在哪里"，放进入库弹窗等于又把两种用途粘回一段话。
    # ⚠️ 气泡里的文字**照样进渲染树**（``st.popover`` 的子元素会被执行），
    #    读屏与界面测试都取得到 —— 不存在"藏起来就测不到"的问题。
    with st.popover("ⓘ 两种上传方式的区别"):
        st.caption("**入库到知识库**（长期保存）：入库后长期生效，之后任何提问"
                   "都能检索到这些内容并带出处引用。可多选；大批量资料会分批"
                   "向量化并显示进度。")
        # ⚠️ 这条空标记 div 给**相邻 caption** 加左色条（``.ahu-callout``）：
        #    做到"1 处文本、2 种用途"—— 文本载体仍是 caption（读屏/测试取得到），
        #    视觉边界由 CSS 承担。
        st.markdown('<div class="ahu-callout"></div>', unsafe_allow_html=True)
        st.caption("只想分析一份文件、**不做长期入库**（含 Excel / CSV / 图片）？"
                   "在「科研助手」页的对话框里直接选文件或拖进去即可 —— "
                   "它只作用于当前这一次提问，**不会改动知识库**。")

    # ---- 状态摘要（首屏）----
    # ⚠️ 取数只在这里做一次，结果传给概览与资料清单两处 —— 避免同页重复调用。
    files: list[str] = []
    try:
        files = indexed_files()   # 带缓存版本（见模块顶部 import 说明）
    except Exception:  # noqa: BLE001
        pass
    _index_overview(files)

    # ---- 入库进度：放在**标签页之外**（切标签也一直可见）----
    _ingest_strip()

    # ---- 三个标签：资料 / 维护 / 采集与种子库 ----
    # ⚠️ 用 ``st.tabs`` 而非"条件渲染"：``st.tabs`` **会执行全部标签体**
    #    （与改造前的全量渲染等价，不构成性能回归），未选标签里的控件也仍在
    #    （按文案断言的既有回归因此继续有效）。改成条件渲染能省下渲染，但会让
    #    "没被选中的标签"里的功能整块从渲染树消失 —— 对一个**只改呈现**的
    #    轮次来说，覆盖面缩水的代价比省下的那点渲染更贵。
    tab_docs, tab_maint, tab_collect = st.tabs(["资料", "维护", "采集与种子库"])
    with tab_docs:
        _docs_section(files)
        # ---- 演示案例（P2-1）：一键载入合成材料 ----
        # ⚠️ 位置判断：这是**演示用**的入库动作，按"低频进折叠"的判据本可更靠后；
        #    但演示当天要"一次点击就找到"，且它**进页面时只读盘点、不写库**，
        #    故放在资料区末尾 —— 不抢"入库"的主操作地位，也不必翻到最底下。
        # ⚠️ 为什么不在科研助手页：它的实际动作是**改知识库索引**，放在提问页
        #    等于让用户在"提问的地方"碰到一个会改库的按钮。
        with st.expander("演示案例（一键载入合成材料 · 会写入知识库）",
                         expanded=False):
            try:
                render_demo_case()
            except Exception as exc:  # noqa: BLE001 - 演示区异常不应拖垮知识库页
                st.caption(f"演示案例区域加载异常：{str(exc)[:120]}")
    with tab_maint:
        _maint_section()
    with tab_collect:
        _collect_section()

    # ---- 弹窗派发：必须**最后**（它读的是本轮页面写下的标志）----
    _dialogs()
