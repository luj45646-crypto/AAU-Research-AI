# -*- coding: utf-8 -*-
"""知识库页的「网站知识采集」区块（规格书第三条）。

⚠️ 一条关键设计（否则"刷新后状态可靠"就做不到）
-----------------------------------------------
**状态一律从 SQLite 读，不复用 session_state 存业务事实。**
``session_state`` 只放两样东西：
1. 当前正在查看的 ``task_id``（一个指路字符串）；
2. 本次浏览器会话的"操作中的临时标志"（例如"正在扫描"）。

页数、文件数、清单、导入结果**全部**来自
:class:`app.webcollect.store.CollectorStore` —— 这与项目里"共享单实例部署、
评委各自打开一个浏览器会话"的现实相符：刷新、换标签页、换评委，
看到的都是同一个任务库的真实状态。

⚠️ 另一条：**扫描是长任务**
---------------------------
一页一页温和抓取，几十页要跑一两分钟。Streamlit 的脚本模型是"一次交互
跑一遍"，长任务必须用进度占位符**边跑边刷**，否则用户看到的就是长时间无响应。
本区块用一个"状态行 + 进度条"占位符，在每个页面上报时刷新真实数字
（**不发明进度百分比**：页数上限是用户设的，就用"已访问 / 上限"这个真实比值）。
"""
from __future__ import annotations

from html import escape

import streamlit as st

from app.webcollect import safety, store
from app.webcollect.fetch import CrawlPolicy
from app.webcollect.pipeline import Collector, cleanup_temp, temp_root
from app.webcollect.safety import SiteScope, UrlRejected
from app.webcollect.store import CollectorStore

#: ``session_state`` 里只存"当前在看哪个任务"与"本轮是否在跑"。
SS_TASK = "wc_view_task_id"
SS_RUNNING = "wc_running"
SS_SELECTED = "wc_selected_ok"      # 勾选结果（界面态，可从清单重建）
SS_LAST_SCAN = "wc_last_scan_summary"

#: ⚠️ 采集任务的**归属键**（界面层隔离，2026-11-25 阶段 5 · P5-2/P5-5）。
#:
#: 为什么需要它（**修的是真实跨访客泄漏**）：本区块的"采集历史"与"恢复现场"
#: 原先直接用 ``store.list_tasks(limit=8)`` 与 ``store.latest_unfinished()``
#: —— 两者都**不按会话过滤**，而 ``app/webcollect`` 的 ``task`` 表**没有
#: 归属字段**。交付形态是"公网链接、评委自己跑"，多评委同时访问是默认场景，
#: 于是评委 B 打开采集区块会看到评委 A 采集过的站点 URL（甚至未完成任务的
#: 进度），刷新还会**自动接管** A 正在跑的任务（``SS_TASK`` 被写成 A 的 id）。
#:
#: ⚠️ **为什么不用"纯 session_state 归属表"（我先写的那版，已废弃）**：
#: 那版在**真实回归里就红了** —— ``webcollect_ui_test`` 的核心用例是
#: "扫描 → 按 F5 → 现场仍在"，而 session_state 刷新即丢，该用例直接失败。
#: 规格书第八节明确要求"任务状态须持久化，不能只依赖 session_state"。
#: 所以归属**必须随任务一起落库**。
#:
#: ⚠️ **为什么不动表结构**：``store.py`` 表结构属项目红线（不得改动）。
#: 但 ``task`` 表**已经有** ``scope_json`` 这个结构化持久列（存 entry_host /
#: bases / allow_subdomains / extra_hosts / text），且现有消费方
#: （``views/web_collect.py`` 的"允许范围"行）**只读那几个键**。
#: 于是把归属写进同一列的一个**新键** ``owner_sid`` —— 零表结构改动、
#: 零迁移、对既有读法完全透明（多一个键没人会读到）。
SS_TASK_OWNER = "wc_task_owner"

#: ``scope_json`` 里承载"归属会话"的键名（与既有 scope 键同处一列）。
SCOPE_OWNER_KEY = "owner_sid"


def _current_sid() -> str:
    """当前访客的会话 id（归属判据的唯一来源）。"""
    return str(st.session_state.get("session_id") or "")


def _remember_task(task_id: str) -> None:
    """把采集任务记为本访客所有（**落库**，刷新后仍有效）。

    写进 ``scope_json.owner_sid``。失败**不抛**：归属记录失败不应中断采集，
    但失败会导致该任务在"采集历史"里看不到自己（**偏安全**方向）。

    ⚠️ 2026-11-27 审计 C-7（F-4）联动修正：**归属需要会话身份，而会话现在
    是"首个写库动作时才建"**。改造前 `bootstrap_session` 打开页面就建会话，
    所以这里 `_current_sid()` 一定有值；改造后首次访问该页时它是**空串**，
    归属写不进去 → 刷新后现场丢失（`webcollect_ui_test` 实测 5 项 FAIL）。

    因此本函数在**真正要写归属**（即真的要采集落库）时，通过
    :func:`ui_nav.ensure_session_for_turn` 补建会话 —— 这与
    "首个提问才建会话"是**同一条原则**：只在真实产生数据的动作上建，
    单纯打开页面看什么都不留痕。
    """
    if not task_id:
        return
    sid = _current_sid()
    if not sid:
        # 首次采集：此刻建会话（走统一入口，同时写 URL 与侧栏候选集）。
        try:
            import ui_nav
            sid = ui_nav.ensure_session_for_turn()
        except Exception:  # noqa: BLE001 - 建会话失败不该阻断采集
            sid = ""
    if not sid:
        return
    try:
        cs = _store()
        row = cs.get_task(task_id) or {}
        scope = dict(row.get("scope") or {})
        if scope.get(SCOPE_OWNER_KEY) == sid:
            return                       # 已是本会话，省一次写
        scope[SCOPE_OWNER_KEY] = sid
        cs.update_task_scope(task_id, scope)
    except Exception:  # noqa: BLE001 - 归属失败不阻断采集
        pass
    # 同时在 session_state 里留一份内存缓存（同一次访问内少查库、更稳）。
    st.session_state.setdefault(SS_TASK_OWNER, {})[str(task_id)] = sid


def _task_owner(task_id: str) -> str:
    """取任务的归属会话 id（**以库为准**，库读不到再退回内存缓存）。

    ⚠️ 顺序很重要：**先库后内存**。库里的是持久事实（刷新后仍在），
    内存那份只是同一次访问内的加速缓存。反过来会让刷新后的判据失真。
    """
    try:
        row = _store().get_task(task_id) or {}
        owner = str((row.get("scope") or {}).get(SCOPE_OWNER_KEY) or "")
        if owner:
            return owner
    except Exception:  # noqa: BLE001
        pass
    return str((st.session_state.get(SS_TASK_OWNER) or {}).get(str(task_id)) or "")


def _my_task_ids(rows: list[dict]) -> list[dict]:
    """从候选行里筛出**本访客**的采集任务。

    判据：任务的 ``scope_json.owner_sid`` 等于当前会话 id。
    无法判定归属的任务一律**不显示**（宁可少显示，也不显示别人的）。

    ⚠️ **必须有"无会话身份 → 直接返回空"这一条早退**（2026-11-25 探针
    实测抓出的漏洞，**不是**冗余防御）：
    没有它时，``sid`` 为空串/None，而"取不到归属"也返回空 —— 两个"空值"
    相等 → **未登记归属的任务反而被放行**，隔离直接失效。这类"两个默认值
    相等"的判据错误很难靠读代码发现，是
    :mod:`tests._run.p5_probe_webcollect` 的"无 session_id"用例把它逼出来的。
    """
    sid = _current_sid()
    if not sid:
        return []                     # 无会话身份 → 一条都不显示（失败方向安全）
    out = []
    for r in rows:
        tid = str(r.get("task_id") or "")
        if tid and _task_owner(tid) == sid:
            out.append(r)
    return out


#: 状态中文名（清单与统计共用同一份，避免两处口径不一致）。
STATUS_LABEL = {
    "discovered": "待下载",
    "downloaded": "已下载",
    "imported": "已导入",
    "duplicate": "重复",
    "unsupported": "不支持",
    "failed": "失败",
    "skipped": "未选中",
    "stale": "已变化",
}


def _store() -> CollectorStore:
    """采集状态库（**独立文件**，与知识库索引物理分开）。

    ⚠️ 路径**只能**取自 :func:`app.webcollect.store.default_db_path`，不得
    在这里自己拼 ``data_dir()/...`` —— 那是**两处来源**：``default_db_path``
    读环境变量覆盖，本地拼路径不读，于是界面在测试里仍会往**真实数据目录**
    写库（实测踩过：一次"只是打开知识库页"的测试就在生产 ``data/`` 里
    留下了 ``webcollect.db``）。共享常量必须单一来源。

    ⚠️ 2026-11-30（阶段 5 · 5-4）：原文写的是"保证整个会话只建一次连接"，
    这个说法有两处不准，纠正如下（并发下会读错的正是这类注释）：

      ① ``st.cache_resource`` 的作用域是**整个进程**，不是"一个会话" ——
         Streamlit 是单进程多会话，所以这个对象是**所有会话共享**的；
      ② 它缓存的其实是 **``CollectorStore`` 对象**，不是"一个长连接"：
         文件库每次操作都现开现关连接（只有 ``:memory:`` 才在 ``_shared``
         里留连接）。正因如此，跨线程共享该对象是安全的 —— 若将来有人在
         ``CollectorStore`` 里留长连接，就必须同时处理跨线程使用问题
         （``sqlite3`` 默认禁止跨线程复用同一连接）。

    内存库不能用它（进程级缓存会让"每次 rerun 重建"的语义失效，状态反而被
    永久固化），故本模块始终用文件库。
    """
    @st.cache_resource(show_spinner=False)
    def _make(path: str) -> CollectorStore:
        return CollectorStore(path)
    return _make(str(store.default_db_path()))


def _kb_snapshot() -> dict:
    """知识库现状（用于"是否已在库"的权威比对与安全提示）。

    ⚠️ 2026-11-25 任务书 §九（性能）：改为委托 ``ui_kb.kb_snapshot()`` ——
    它带 mtime+size 指纹缓存。原实现在本页每次渲染都调用
    ``kb.indexed_files()``（解析 68 MB meta.json）+ ``kb.chunk_count()``
    （再解析一次）+ ``kb.inspect_index()``（load vectors.npy 行数），
    实测合计约 **1.1 s** 纯等待，且知识库页此前已为同一份数据付过一次代价。
    ⚠️ 返回值语义**逐字段不变**（names / chunks / consistent / message），
    调用方无需任何改动。
    """
    try:
        from ui_kb import kb_snapshot
        return kb_snapshot()
    except Exception as exc:  # noqa: BLE001 - 状态读不到不该让页面崩
        return {"names": set(), "chunks": 0, "consistent": True,
                "message": f"读取知识库状态失败：{str(exc)[:80]}"}


# ---------------------------------------------------------------- 渲染工具


def _kv_rows(rows: list[tuple[str, str]]) -> str:
    return "".join(
        f'<div class="ahu-panel-row"><span class="ahu-panel-k">{escape(k)}</span>'
        f'<span class="ahu-panel-v">{v}</span></div>' for k, v in rows)


def _stat_panel(title: str, rows: list[tuple[str, str]], *, tag: str = "",
                tag_idle: bool = False, ico: str = "▤") -> None:
    cls = "ahu-panel-tag idle" if tag_idle else "ahu-panel-tag"
    t = f'<span class="{cls}">{escape(tag)}</span>' if tag else ""
    st.markdown(
        f'<div class="ahu-panel"><div class="ahu-panel-head">'
        f'<span class="ahu-panel-ico">{ico}</span>{escape(title)}{t}</div>'
        f'{_kv_rows(rows)}</div>', unsafe_allow_html=True)


def _ui_net_kwargs() -> dict:
    """界面侧做 URL 校验时该带的**全部网络口径参数**（单一来源）。

    ⚠️ 为什么必须抽成一个函数：界面里**有三处**都要校验同一个 URL
    （范围预览 / ``Collector.start`` / 下载导入）。如果只给其中一处
    带上这些参数，就会出现"预览说不可用、但真跑起来其实能跑"（或反之）
    的**两套口径**。实测踩过两次：

      · 第一次：``_scope_preview`` 漏传 ``allowed_private``/``allowed_ports``
        → 本地模拟站被拒在预览阶段，扫描根本没开始；
      · 第二次：``_scope_preview`` 漏了 ``require_https``，
        而 :class:`Collector` 用的是 ``False`` → 预览说"要求 HTTPS"、
        真跑却不要求，同一份代码里两个答案。

    口径与 :class:`app.webcollect.pipeline.Collector` 的默认值**必须一致**：
    规格书第五条第 4 点只要求"只允许 HTTP/HTTPS"，未要求强制 HTTPS，
    而大量学校官网入口仍是 http，故 ``require_https=False``。

    生产部署下两个放行环境变量都不设 → ``allowed_private`` 为 ``None``、
    ``allowed_ports`` 为 ``None``，限制回到"只允许公网 80/443"。
    """
    return {
        "require_https": False,
        "allowed_private": safety.private_allow_from_env() or None,
        "allowed_ports": safety.allowed_ports_from_env(),
    }


def _scope_preview(entry: str, allow_sub: bool, extra: str) -> tuple[bool, str, str]:
    """把用户填的范围**回显**成一句人话，并做基础校验。

    为什么要先回显：规格书要求"必须严格限制跨域访问"。若用户不知道自己
    到底授权了哪些主机，就无法判断这个限制是否合理。因此把最终会放行的
    主机列表直接呈现在界面上（挑明"入口是 www.x.edu.cn 时 x.edu.cn 及其
    子域也在范围内"这条规则），而不是藏在代码里。
    """
    raw = (extra or "").replace("，", ",").replace(";", ",")
    hosts = [h.strip() for h in raw.split(",") if h.strip()]
    try:
        target = safety.validate_url(entry, resolve=True, **_ui_net_kwargs())
    except UrlRejected as exc:
        return False, exc.reason, ""
    scope = SiteScope(entry_host=target.host, extra_hosts=tuple(hosts),
                      allow_subdomains=bool(allow_sub))
    return True, "", scope.describe()

# ---------------------------------------------------------------- 主区块


def _render_latest_tasks() -> None:
    """最近任务的入口（刷新后**回到现场**的路径）。

    ⚠️ 2026-11-25（阶段 5 · P5-2）：候选**只列本访客的**采集任务。
    原先直接 ``store.list_tasks(limit=8)`` 会列出这台机器上所有访客的
    采集任务（含其录入的站点 URL）—— 公网多评委场景下即跨访客泄漏。
    详见 :data:`SS_TASK_OWNER` 的说明。
    """
    store_ = _store()
    try:
        rows = store_.list_tasks(limit=50)      # 多取候选，再按归属筛
    except Exception as exc:  # noqa: BLE001
        st.caption(f"读取采集历史失败：{str(exc)[:80]}")
        return
    tasks = _my_task_ids(rows)
    if not tasks:
        return
    with st.expander(f"采集历史（{len(tasks)} 个任务）", expanded=False):
        for t in tasks:
            cols = st.columns([3, 1.2, 1.2, 1])
            with cols[0]:
                st.caption(f"`{t['task_id']}` · {t['entry_url'][:60]}")
            with cols[1]:
                st.caption(f"{STATUS_LABEL.get(str(t['status']), t['status'])}"
                           f" · {t['pages_visited']} 页")
            with cols[2]:
                st.caption(f"发现 {t['files_found']} · 入库 {t['files_imported']}")
            with cols[3]:
                if st.button("查看", key=f"wc_open_{t['task_id']}",
                             width="stretch"):
                    _remember_task(t["task_id"])       # 打开即记归属
                    st.session_state[SS_TASK] = t["task_id"]
                    st.rerun()


def _render_stats(store: CollectorStore, task_id: str) -> dict | None:
    """展示**真实的**扫描与导入统计（规格书第三条第 3/5 点）。"""
    task = store.get_task(task_id)
    if not task:
        return None
    counts = store.recount_task(task_id)
    policy = task.get("policy") or {}
    pages_cap = int(policy.get("max_pages") or 0)
    status_txt = {
        "pending": "待开始", "scanning": "扫描中", "ready": "扫描完成 · 待确认",
        "importing": "导入中", "done": "已完成", "stopped": "已停止", "failed": "失败",
    }.get(str(task["status"]), str(task["status"]))

    rows = [
        ("入口地址", f'<span class="ahu-mono">{escape(str(task["entry_url"])[:70])}</span>'),
        ("允许范围", escape(str((task.get("scope") or {}).get("text") or "-"))),
        ("任务状态", f"<b>{escape(status_txt)}</b>"),
        ("已访问页数", f"<b>{counts['pages_visited']}</b>"
                    + (f" / 上限 {pages_cap}" if pages_cap else "")),
        ("其中失败/受限", f"{counts['pages_failed']} 页"),
        ("已发现文件", f"<b>{counts['files_found']}</b> 个"),
    ]
    tag = "已停止" if task["status"] == "stopped" else (
        "进行中" if task["status"] in ("scanning", "importing") else "就绪")
    _stat_panel("本次采集统计", rows, tag=tag,
                tag_idle=task["status"] not in ("scanning", "importing"),
                ico="⌛")
    if task.get("stop_reason"):
        st.warning(f"任务已停止：{task['stop_reason']}")
    return {"task": task, "counts": counts}


def _render_file_table(store: CollectorStore, task_id: str,
                       kb_names: set[str]) -> list[str]:
    """文件清单（规格书第三条第 4 点）：可看、可筛、可勾选。"""
    files = store.list_files(task_id)
    if not files:
        st.info("本次扫描还没有发现文件。若刚扫描完仍为空，"
                "可能是入口页没有指向文件的链接，或该站资料都在别的域下。")
        return []

    by_status: dict[str, int] = {}
    for f in files:
        by_status[f["status"]] = by_status.get(f["status"], 0) + 1
    chips = " · ".join(
        f"{STATUS_LABEL.get(k, k)} {v}" for k, v in
        sorted(by_status.items(), key=lambda kv: -kv[1]))
    st.caption(f"共 {len(files)} 个候选：{chips}")

    # ---- 筛选 ----
    opts = ["全部"] + [STATUS_LABEL.get(k, k)
                       for k in sorted(by_status)]
    c1, c2, c3 = st.columns([2, 1.4, 1.4])
    with c1:
        flt = st.selectbox("按状态筛选", opts, key="wc_filter_status")
    with c2:
        only_new = st.checkbox("只看可导入（未被库中已有）",
                               value=True, key="wc_filter_new")
    with c3:
        exts = sorted({f["ext"] or "(无扩展名)" for f in files})
        ext_pick = st.selectbox("按类型筛选", ["全部"] + exts,
                                key="wc_filter_ext")

    def _keep(f: dict) -> bool:
        if flt != "全部" and STATUS_LABEL.get(f["status"], f["status"]) != flt:
            return False
        if ext_pick != "全部" and (f["ext"] or "(无扩展名)") != ext_pick:
            return False
        if only_new and f["status"] in ("imported", "duplicate"):
            return False
        return True

    shown = [f for f in files if _keep(f)]
    if not shown:
        st.caption("当前筛选条件下没有文件。")
        return []

    # ---- 勾选（用 data_editor：可批量、可多选，且**真实反映**能否勾选）----
    import pandas as pd
    rows = []
    for f in shown:
        in_kb_now = (f["filename"] in kb_names)
        note = f["import_message"] or ""
        if in_kb_now and f["status"] not in ("imported",):
            note = "知识库已有同名文件（同名≠同内容），默认不勾选"
        rows.append({
            "选": f["status"] in ("discovered", "downloaded", "stale", "failed"),
            "文件名": f["filename"],
            "类型": f["ext"] or "-",
            "大小": ("" if not f["size_bytes"]
                     else f"{f['size_bytes'] / 1024:.0f} KB"),
            "状态": STATUS_LABEL.get(f["status"], f["status"]),
            "已在库": "是" if (in_kb_now or f["status"] == "imported") else "",
            "来源网页": f["from_page"][:70],
            "下载地址": f["url"][:80],
            "说明": note[:90],
        })
    df = pd.DataFrame(rows)
    edited = st.data_editor(
        df, hide_index=True, width="stretch", height=min(420, 60 + 35 * len(df)),
        column_config={
            "选": st.column_config.CheckboxColumn(
                "选", help="勾选后点下方按钮下载并导入知识库", default=False),
            "说明": st.column_config.TextColumn("说明", width="large"),
            "来源网页": st.column_config.TextColumn("来源网页", width="medium"),
            "下载地址": st.column_config.TextColumn("下载地址", width="medium"),
        },
        disabled=["文件名", "类型", "大小", "状态", "已在库", "来源网页",
                  "下载地址", "说明"],
        key=f"wc_editor_{task_id}",
    )
    picked = [shown[i]["url"] for i, v in enumerate(edited["选"].tolist()) if v]
    return picked


def _do_scan(store: CollectorStore, entry: str, *, allow_sub: bool,
             extra_hosts: str, policy: CrawlPolicy) -> None:
    """执行扫描（长任务：边跑边刷真实进度）。"""
    extra = [h.strip() for h in
             (extra_hosts or "").replace("，", ",").split(",") if h.strip()]
    col = Collector(store=store, policy=policy, **_ui_net_kwargs())
    try:
        col.start(entry, allow_subdomains=allow_sub, extra_hosts=extra)
    except UrlRejected as exc:
        st.error(f"该地址不能采集：{exc.reason}")
        return
    except Exception as exc:  # noqa: BLE001
        st.error(f"建立采集任务失败：{str(exc)[:120]}")
        return

    st.session_state[SS_TASK] = col.task_id
    # P5-2/P5-5：创建即**落库**登记归属（``scope_json.owner_sid``），
    # 刷新后仍能认出"这个任务是我的" —— 纯 session_state 做不到（见
    # 常量说明里记录的回归红，故归属必须持久化）。
    _remember_task(col.task_id)
    bar = st.progress(0.0, text="正在读取 robots.txt 与站点地图…")
    line = st.empty()
    log = st.empty()
    recent: list[str] = []

    def _on_event(kind: str, info: dict) -> None:
        if kind == "page":
            done = int(info.get("pages_done") or 0)
            cap = max(1, int(col.policy.max_pages))
            bar.progress(min(1.0, done / cap),
                         text=f"正在扫描 · 已访问 {done}/{cap} 页")
            line.caption(f"已发现文件 {info.get('files') or 0} 个")
            u = str(info.get("url") or "")
            recent.append(("✓ " if info.get("ok") else "✗ ") + u[:90])
            del recent[:-6]
            log.code("\n".join(recent), language=None)
        elif kind == "rate_limited_pause":
            line.caption(f"对方限流，按 Retry-After 等待 "
                         f"{info.get('wait')}s 后继续……")
        elif kind == "stopped":
            line.caption(f"已停止：{info.get('reason')}")

    col._on_event = _on_event
    col.fetcher._on_event = _on_event

    rep = col.scan()
    bar.progress(1.0, text=f"扫描结束 · 访问 {rep.pages_visited} 页 · "
                           f"发现 {rep.files_found} 个文件")
    line.empty()
    log.empty()
    st.session_state[SS_LAST_SCAN] = {
        "task_id": rep.task_id, "pages": rep.pages_visited,
        "failed": rep.pages_failed, "files": rep.files_found,
        "stop": rep.stop_reason, "sitemaps": rep.sitemaps,
        "robots": rep.robots_note,
    }
    if rep.stop_reason:
        st.warning(f"扫描提前结束：{rep.stop_reason}")
    else:
        st.success(f"扫描完成：访问 {rep.pages_visited} 页（失败 {rep.pages_failed}），"
                   f"发现 {rep.files_found} 个候选文件。")

    # ---- 如实汇报"受限/失败页"与"不支持类型"（规格书第三条要求）----
    if rep.page_errors:
        grouped: dict[str, int] = {}
        for e in rep.page_errors:
            grouped[e["outcome"]] = grouped.get(e["outcome"], 0) + 1
        with st.expander(f"⚠️ {len(rep.page_errors)} 个页面未能正常读取"
                         "（点击看原因分类）"):
            st.caption(" · ".join(f"{k}：{v}" for k, v in grouped.items()))
            for e in rep.page_errors[:40]:
                st.caption(f"· [{e.get('status') or e['outcome']}] "
                           f"{e['url'][:80]} — {e['message'][:60]}")
    if rep.unsupported:
        with st.expander(f"ℹ️ {len(rep.unsupported)} 个文件类型本版本不能入库"
                         "（已登记，未下载）"):
            for u in rep.unsupported[:40]:
                st.caption(f"· {u['filename']} — {u['reason']}")


def _render_import_area(store: CollectorStore, task_id: str,
                        kb: dict) -> None:
    """确认并批量导入（规格书第三条第 5 点）。"""
    picked = _render_file_table(store, task_id, kb["names"])
    n_ready = sum(1 for f in store.list_files(task_id)
                  if f["status"] in ("discovered", "stale"))
    c1, c2 = st.columns([1.6, 1])
    with c1:
        note = (f"已勾选 **{len(picked)}** 个文件。"
                + (f"其中 {n_ready} 个还需先下载。" if n_ready else ""))
        st.caption(note)
    with c2:
        do_dl = st.button("① 下载选中文件", width="stretch",
                          key=f"wc_dl_{task_id}")
        do_imp = st.button("② 下载并导入知识库", width="stretch", type="primary",
                           key=f"wc_imp_{task_id}",
                           disabled=not picked)

    if do_dl and picked:
        col = Collector(store=store,
                        policy=_policy_from_task(store, task_id),
                        **_ui_net_kwargs())
        with st.spinner(f"正在下载并校验 {len(picked)} 个文件…"):
            res = col.download_selected(picked)
        st.success(f"下载完成：成功 {res['downloaded']} · 重复跳过 "
                   f"{res['duplicate']} · 不支持 {res['unsupported']} · "
                   f"失败 {res['failed']}")
        st.rerun()

    if do_imp and picked:
        col = Collector(store=store,
                        policy=_policy_from_task(store, task_id),
                        **_ui_net_kwargs())
        bar = st.progress(0.0, text="准备下载…")

        def _prog(info: dict) -> None:
            g, gs = int(info.get("group") or 0), int(info.get("groups") or 0) or 1
            fd = int(info.get("files_done") or 0)
            ft = int(info.get("files_total") or len(picked)) or 1
            bar.progress(min(1.0, fd / ft),
                         text=f"向量化入库中 · 第 {g}/{gs} 组 · {fd}/{ft} 份")

        with st.spinner("正在下载并做格式校验…"):
            col.download_selected(picked)
        try:
            res = col.import_selected(picked, on_progress=_prog)
        finally:
            bar.progress(1.0, text="导入流程结束")
        _render_import_result(res)
        if res.get("ok") or res.get("imported"):
            st.rerun()


def _render_import_result(res: dict) -> None:
    """导入结果（规格书第三条第 5 点要求的六项统计 + 失败原因）。"""
    counts = res.get("counts") or {}
    rows = [
        ("发现文件", f"{counts.get('files_found', 0)} 个"),
        ("成功下载", f"{counts.get('files_downloaded', 0)} 个"),
        ("成功导入", f'<b>{counts.get("files_imported", 0)}</b> 个'),
        ("重复跳过", f"{counts.get('files_duplicate', 0)} 个"),
        ("不支持/未选中", f"{counts.get('files_unsupported', 0)}"
                       f" / {counts.get('files_skipped', 0)} 个"),
        ("失败", f"{counts.get('files_failed', 0)} 个"),
        ("知识库现有", f"{res.get('total_chunks', 0)} 块"),
    ]
    _stat_panel("导入结果", rows, tag="完成" if res.get("ok") else "部分完成",
                tag_idle=not res.get("ok"), ico="✔")
    if res.get("message"):
        st.warning(res["message"])
    if not res.get("ok") and res.get("reason_code") == "index_inconsistent":
        st.error("为避免在已不一致的索引上继续追加，本次导入已停止。"
                 "请在下方「索引状态与维护」里修复后再试。")
    imp = res.get("imported") or []
    if imp:
        st.caption("已导入：" + "、".join(d["filename"] for d in imp[:12])
                   + ("…" if len(imp) > 12 else ""))
    for label, items in (("失败", res.get("failed")),
                         ("重复跳过", res.get("duplicate")),
                         ("未处理", res.get("skipped"))):
        if not items:
            continue
        with st.expander(f"{label}明细（{len(items)} 项）", expanded=(label == "失败")):
            for it in items[:60]:
                name = it.get("filename") or it.get("url") or "-"
                reason = it.get("reason") or ""
                st.caption(f"· {name} — {reason[:110]}")


def _policy_from_task(store: CollectorStore, task_id: str) -> CrawlPolicy:
    """任务参数快照 → 策略对象（保证同一任务前后两阶段用**同一套**参数）。

    为什么必须从任务里读：如果导入阶段重新构造默认策略，而扫描时用户把
    页面上限调成了 30，两阶段就会不一致 —— 界面上写着 30、实际却按 200 跑，
    这类"数字对不上"是最难发现的不如实。
    """
    task = store.get_task(task_id) or {}
    saved = task.get("policy") or {}
    pol = CrawlPolicy()
    for k, v in saved.items():
        if hasattr(pol, k):
            try:
                setattr(pol, k, type(getattr(pol, k))(v))
            except (TypeError, ValueError):
                pass
    return pol


# ---------------------------------------------------------------- 区块入口


def _web_collect_entry() -> None:
    """网站知识采集区块（替换原先的"未实现"占位）。

    ⚠️ 2026-11-25（#356 验收抓到重复标题）：本函数原先自带一行
    ``.ahu-sec`` 区块标题「② 网站知识采集」。但本模块是被
    ``views/knowledge.py`` 的 ``_web_collect_entry()`` 包在 **expander 内部**
    调用的 —— 外层已渲染过「网站知识采集」标题，于是同一页出现**两个同名
    区块标题**、且编号互相矛盾（外层 ③、内层 ②）。

    修法：**页面结构归知识库页，本模块只渲染区块内容**（去掉自带标题）。
    这样也避免将来被别的页面以别的方式复用时又冒出一个标题。
    """
    st.caption("给一个学校/学院/科研机构的网址，系统会**温和地**发现站内公开文件，"
               "列成清单让你确认，再批量导入知识库。只访问你指定网站（含其子域），"
               "不跨域、不绕过登录与验证码、不采集可执行文件。")

    kb = _kb_snapshot()
    if not kb["consistent"]:
        st.error("知识库索引当前不一致，**暂不能导入**（扫描仍可用）。"
                 "请先在下方「索引状态与维护」里修复。")

    # ---------- 表单：地址与范围 ----------
    with st.form("wc_form", clear_on_submit=False):
        entry = st.text_input(
            "① 网站地址", placeholder="例如 https://www.example.edu.cn/",
            help="填学校、学院或科研机构的主页地址。http/https 都可。")
        c1, c2 = st.columns([1, 1])
        with c1:
            allow_sub = st.checkbox("允许其**子域**（推荐）", value=True,
                                    help="例如 lib.example.edu.cn。"
                                         "关掉则只访问入口主机本身。")
        with c2:
            extra_hosts = st.text_input(
                "补充允许的主机（可选，逗号分隔）",
                placeholder="news.example.edu.cn, kjc.example.edu.cn",
                help="入口之外的**同机构**站点。跨机构域名不会被接受。")
        st.markdown("**② 采集范围**")
        c3, c4, c5 = st.columns(3)
        with c3:
            max_pages = st.number_input("最多访问页面", 5, 200, 60, step=5,
                                        help="上限 200（硬上限，无法放开）")
        with c4:
            max_files = st.number_input("最多发现文件", 1, 50, 30, step=1,
                                        help="上限 50（硬上限，无法放开）")
        with c5:
            gap = st.selectbox("请求间隔", ["1 秒", "1.5 秒", "2 秒", "3 秒"],
                               index=1,
                               help="同站两次请求之间等待的时间。"
                                    "调小会更快，也更容易被对方限流。")

        submitted = st.form_submit_button("③ 开始扫描", type="primary",
                                          width="stretch")

    # ⚠️ 先**明确初始化**再进分支。原写法把三个变量都塞在 ``if entry:`` 里，
    # 只因为下面 ``submitted`` 分支第一个条件恰好是 ``not entry.strip()``
    # 才没有 NameError —— 这种"靠兄弟分支的顺序兜住"是隐式依赖，改一行就炸。
    ok, why, text = False, "请先填写网站地址", ""
    if entry:
        ok, why, text = _scope_preview(entry, allow_sub, extra_hosts)
        if ok:
            st.caption(f"将访问：**{text}**（这是本次采集的全部范围，"
                       "其余域名一律不访问）")
        else:
            st.warning(f"地址不可用：{why}")

    if submitted:
        if not entry.strip():
            st.error("请先填写网站地址。")
        elif not ok:
            st.error(f"地址不可用：{why}")
        elif st.session_state.get(SS_RUNNING):
            st.warning("上一个扫描还在进行，请稍候。")
        else:
            gap_map = {"1 秒": 1.0, "1.5 秒": 1.5, "2 秒": 2.0, "3 秒": 3.0}
            base = gap_map.get(gap, 1.5)
            pol = CrawlPolicy(min_delay=base, max_delay=base * 1.6,
                              max_pages=int(max_pages),
                              max_files=int(max_files)).clamped()
            st.session_state[SS_RUNNING] = True
            try:
                _do_scan(_store(), entry.strip(), allow_sub=allow_sub,
                         extra_hosts=extra_hosts, policy=pol)
            finally:
                st.session_state[SS_RUNNING] = False

    # ---------- 当前任务：统计 + 清单 + 导入 ----------
    task_id = st.session_state.get(SS_TASK) or ""
    store = _store()
    if not task_id:
        # ⚠️ 2026-11-25（阶段 5 · P5-5）：**恢复现场必须限本访客**。
        #
        # 原先这里直接取 ``store.latest_unfinished()`` —— 那个查询是
        # "全局最近一条未完成任务"，**不带任何归属过滤**。公网多评委场景下，
        # 评委 B 一打开采集区块就会被**自动接管**到评委 A 正在跑的任务上
        # （``SS_TASK`` 被写成 A 的 task_id，进度区开始显示 A 的扫描进度）。
        #
        # 修法：候选收窄为"本访客归属表里、且仍未完成"的任务。
        # 若归属表为空（浏览器刷新后必然如此），则**不自动恢复** ——
        # 用户仍可通过「采集历史」展开框手动点开自己的任务（那里同样已过滤）。
        # 宁可少一次"自动回到现场"，也绝不落到别人的任务上。
        last = store.latest_unfinished()
        if last and _my_task_ids([last]):
            task_id = str(last["task_id"])
            st.session_state[SS_TASK] = task_id
    if task_id:
        # ⚠️ 最后一道校验（P5-5）：``SS_TASK`` 可能来自**不属于本访客**的残留
        # （例如用户从别人的链接进来、或 session_state 被复用）。渲染前再核一次
        # 归属 —— 不属于本会话就当作"没有当前任务"，绝不显示别人的采集内容。
        if not _my_task_ids([{"task_id": task_id}]):
            st.session_state[SS_TASK] = ""
            task_id = ""
    if task_id:
        st.divider()
        stats = _render_stats(store, task_id)
        if stats and str(stats["task"]["status"]) != "scanning":
            _render_import_area(store, task_id, kb)
        _render_temp_usage(task_id)

    st.divider()
    _render_latest_tasks()


def _render_temp_usage(task_id: str) -> None:
    """临时目录占用与清理（规格书第五条第 4 点：临时路径须安全管理）。"""
    root = temp_root()
    d = root / task_id
    if not d.exists():
        return
    size = 0
    n = 0
    for p in d.rglob("*"):
        if p.is_file():
            n += 1
            try:
                size += p.stat().st_size
            except OSError:
                pass
    with st.expander(f"临时文件：{n} 个 / {size / 1048576:.1f} MB"
                     "（导入完成后可清理）", expanded=False):
        st.caption("下载的文件先落在这里，**导入成功后才会进入知识库**。"
                   "清理它们不影响已入库的内容。")
        if st.button("清理本次临时文件", key=f"wc_clean_{task_id}"):
            res = cleanup_temp(task_id)
            st.info(res["message"] if res["ok"] else f"未清理：{res['message']}")
            st.rerun()


__all__ = ["_web_collect_entry"]
