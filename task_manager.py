"""任务生命周期管理：创建 / 启动 / 查询 / 进度 / 结果 / 取消 / 恢复。

为什么需要本模块（V3 阶段二，根因见 ``docs/V3核心体验升级审计报告.md``）
------------------------------------------------------------------------
改造前任务在页面渲染流里**同步直调** ``run_agent()``：任务的阶段、轨迹、
流式正文全靠同一条调用栈里的 ``st.empty()`` 占位符重绘。后果是
**切页 = 中断脚本 = 任务被丢弃**，且失败任务完全不落库。

本模块把"任务"变成**独立于页面的数据**：
    提交 → ``create_task``（先落库）→ 后台线程跑 → 事件流写 ``task_events``
    → ``finish_task`` 回填结果。
页面只负责**读**状态与渲染。**页面不再是任务生命周期的控制条件。**

⚠️ 两条铁律
------------
1. **本模块不 import streamlit**。它是纯数据层，可被后台线程安全调用。
   UI 侧需要的"展示文案"由视图层根据结构化字段自行决定——这样
   "任务数据"与"界面措辞"解耦，改文案不会动到状态机。
2. **不做并发假装**：同会话同时只允许 1 个 running 任务
   （见 :func:`can_start`）。Streamlit 每浏览器会话是单线程执行模型，
   如实声明"每会话单任务"，不假装支持多任务并发。
"""
from __future__ import annotations

import store

#: 阶段是否属于"真正的执行期"（用于启动时判断遗留 running 任务）。
ACTIVE_STATUSES = (store.TASK_PENDING, store.TASK_RUNNING)

#: 状态 → 中文标签（**唯一来源**：界面与侧栏都从这里取，避免两处口径不一致）。
STATUS_LABELS = {
    store.TASK_PENDING: "等待执行",
    store.TASK_RUNNING: "正在执行",
    store.TASK_COMPLETED: "已完成",
    store.TASK_FAILED: "执行失败",
    store.TASK_CANCELLED: "已取消",
    store.TASK_INTERRUPTED: "执行中断",
}


def status_label(status: str) -> str:
    """状态的中文标签（未知状态如实回显原值，不编造）。"""
    return STATUS_LABELS.get(status or "", status or "未知")


# ---------------- 创建与启动 ----------------

def can_start(session_id: str) -> tuple[bool, dict | None]:
    """同会话是否还能启动新任务。返回 ``(可否, 冲突中的任务)``。

    策略：**每会话单任务**（见模块头注释第 2 条）。若该会话已有
    pending/running 任务，返回冲突任务，由界面提示"请等它跑完或先取消"，
    **不静默排队、也不重复启动**（需求第四.3 第 10 条"防止重复执行"）。
    """
    actives = store.list_active_tasks(session_id)
    if actives:
        return False, actives[0]
    return True, None


def create(session_id: str, user_input: str,
           attachments: list | None = None,
           *, regenerate_of: int | None = None) -> int:
    """创建一个待执行任务（**先落库再执行**：提交过就有痕）。

    同时把"用户问题"作为一条 ``user`` 消息写入 —— 让对话记录成为
    稳定数据，而不是页面里的临时显示内容（需求第五.1）。

    ``regenerate_of``（V3 阶段四「重新生成」）：本次任务是对哪个任务的重做。
    ⚠️ **落在 ``messages.meta_json``，不新增表/列** —— 禁止事项⑦「不改历史存储」。
    取该消息的 ``meta`` 里 ``regenerate_of`` 即为关联关系；一次任务最多一条
    （``create`` 每个任务只写一条 user 消息），因此无需额外索引。
    **信息只写一份**：不与 ``tasks`` 冗余存一份，避免两处口径漂移。
    """
    task_id = store.create_task(session_id, user_input, attachments=attachments)
    meta: dict = {"attachments": attachments or []}
    if regenerate_of:
        # 带上原任务的提问，便于界面直接说"这是对 #N 的重做"（不查原任务也行）。
        origin = store.get_task_status(int(regenerate_of)) or {}
        meta["regenerate_of"] = int(regenerate_of)
        if origin.get("user_input"):
            meta["regenerate_origin_question"] = origin["user_input"]
    store.append_message(session_id, store.ROLE_USER, user_input,
                         task_id=task_id, meta=meta)
    return task_id


def start(task_id: int) -> None:
    """把任务标记为 running（由工作线程在真正开跑前调用）。"""
    store.set_task_status(task_id, store.TASK_RUNNING)


# ---------------- 查询 ----------------

def status(task_id: int) -> dict | None:
    """查任务状态摘要（不含六段等大字段，供 UI 高频轮询）。"""
    return store.get_task_status(task_id)


def progress(task_id: int) -> dict:
    """查任务进度：``{phase, steps, label}``（全部来自真实事件，非编造）。"""
    snap = (store.get_task_status(task_id) or {}).get("progress") or {}
    snap = dict(snap)
    snap.setdefault("steps", 0)
    return snap


def events(task_id: int, kinds: tuple[str, ...] | None = None) -> list[dict]:
    """查任务事件流（阶段/步骤/正文快照）。"""
    return store.list_events(task_id, kinds)


def resumed_body(task_id: int) -> str:
    """取最近一次正文快照（刷新/切页回来时恢复"流到哪了"）。"""
    return store.latest_body_snapshot(task_id)


def latest_active(session_id: str) -> dict | None:
    """该会话当前在跑的任务（没有则 None）。"""
    actives = store.list_active_tasks(session_id)
    return actives[0] if actives else None


# ---------------- 重新生成（V3 阶段四 · #322） ----------------

def regenerate_of(task_id: int) -> int | None:
    """该任务是"对哪个任务的重做"（不是重做则 ``None``）。

    读的是该任务那条 ``user`` 消息的 ``meta.regenerate_of``（见 :func:`create`）。
    只读，不改任何结构。
    """
    sid = (store.get_task_status(task_id) or {}).get("session_id")
    if not sid:
        return None
    for m in store.list_messages(sid):
        if m.get("task_id") == int(task_id) and m.get("role") == store.ROLE_USER:
            rid = (m.get("meta") or {}).get("regenerate_of")
            try:
                return int(rid) if rid else None
            except (TypeError, ValueError):
                return None
    return None


def regenerations_of(task_id: int) -> list[dict]:
    """该任务被"重新生成"出来的后继任务清单（供界面显示"已有重做"）。

    **只读**：按会话取消息、筛 ``meta.regenerate_of == task_id``。
    ⚠️ 这是**如实**的关联展示，不改变任何任务的状态或内容（任务书 §六.3
    "重新生成不会与原任务发生冲突"——原任务与其结果**原样保留**）。
    """
    sid = (store.get_task_status(task_id) or {}).get("session_id")
    if not sid:
        return []
    out: list[dict] = []
    for m in store.list_messages(sid):
        meta = m.get("meta") or {}
        if m.get("role") != store.ROLE_USER:
            continue
        try:
            origin = int(meta.get("regenerate_of") or 0)
        except (TypeError, ValueError):
            continue
        if origin == int(task_id) and m.get("task_id"):
            out.append({"task_id": int(m["task_id"]),
                        "question": m.get("content") or "",
                        "created_at": m.get("created_at") or ""})
    return out


# ---------------- 收尾 ----------------

def finish(task_id: int, *, result=None, error: str | None = None,
           session_id: str | None = None) -> None:
    """任务收尾：**成功回填结果 / 失败记录原因**，两者都更新状态。

    改造前失败任务**完全不落库**（``save_task`` 只在成功路径调用），
    导致失败后连痕迹都没有、无法复盘、也无法"保留已完成步骤再重试"。
    这里让失败同样落库并写明错误。
    """
    if error:
        store.set_task_status(task_id, store.TASK_FAILED, error=error)
        if session_id:
            store.append_message(session_id, store.ROLE_SYSTEM,
                                 f"任务执行失败：{error}", task_id=task_id,
                                 meta={"kind": "error"})
        return
    store.finish_task(
        task_id,
        channel=getattr(result, "channel", None),
        raw=getattr(result, "raw", None),
        sections=getattr(result, "sections", None),
        guard_report=None,
        retrieval=getattr(result, "retrieval", None),
        plan=getattr(result, "plan", None),
        steps=getattr(result, "steps", None),
    )
    if session_id and getattr(result, "raw", None):
        store.append_message(session_id, store.ROLE_ASSISTANT, result.raw,
                             task_id=task_id,
                             meta={"channel": getattr(result, "channel", None)})


def save_guard(task_id: int, *, evidence: list | None, guard_report: dict | None,
               credibility: dict | None, protocol: dict | None,
               charts: list | None = None, reports: list | None = None) -> None:
    """回填审查类结果（Guard / 可信度 / 方案预审 / 统计图规格 / 报告产物）。

    与 :func:`finish` 分开的原因：这些结果由**界面层**在拿到 ``AgentResult``
    之后调用 ``guard()`` / ``assess_credibility()`` 算出（它们属于科研审查口径，
    是业务逻辑，不属于后台执行器的职责）。分开后，若将来审查口径变化，
    只动界面侧调用，任务机制不受影响。

    ``charts`` 为 F 块的**统计图规格**（真实数字，非 SVG）；``reports`` 为
    F 块报告导出的**产物清单**（文件名 / 格式 / 字节数）。缺省 ``None`` 表示
    本次没有 —— 与其它字段一样走 ``COALESCE``：没给就保留原值。
    """
    store.finish_task(
        task_id,
        evidence=evidence,
        guard_report=guard_report,
        credibility=credibility,
        protocol=protocol,
        charts=charts,
        reports=reports,
    )


def cancel(task_id: int, *, reason: str = "用户取消") -> None:
    """取消任务。

    ⚠️ **只改状态，不强行杀线程**：Python 无法安全地强制终止一个正在
    阻塞在模型调用里的线程（``Thread.kill`` 不存在）。正确做法是把
    "取消"记为**协作式信号**——工作线程在每次回调时检查状态，
    发现已 cancelled 就**停止推进后续步骤**并优雅收尾。
    这样既不误删已生成内容，也不会留下僵尸线程。
    """
    st = store.get_task_status(task_id) or {}
    if st.get("status") in (store.TASK_COMPLETED, store.TASK_CANCELLED):
        return
    store.set_task_status(task_id, store.TASK_CANCELLED, error=reason)
    if st.get("session_id"):
        store.append_message(st["session_id"], store.ROLE_SYSTEM,
                             f"任务已取消：{reason}", task_id=task_id,
                             meta={"kind": "cancelled"})


def is_cancelled(task_id: int) -> bool:
    """协作式取消检查（工作线程在每轮回调里调用）。"""
    st = store.get_task_status(task_id) or {}
    return st.get("status") == store.TASK_CANCELLED


# ---------------- 启动恢复（应用重启后） ----------------

def recover_stale(timeout_seconds: int = 180) -> list[dict]:
    """应用启动时处理**遗留的 pending/running 任务**，返回处理清单。

    判据（需求第四.6，**不盲目重跑**）
    ---------------------------------
    - 无 ``task_events``：从未真正开跑（建库后立刻崩）→ 标 ``interrupted``；
    - 最后事件距今 **< timeout_seconds**：可能只是页面在刷、线程还活着
      → **保持原状**，交给 UI 继续观察；
    - 最后事件距今 **>= timeout_seconds**：线程早已随进程消失
      → 标 ``interrupted``（**不自动重跑**，避免重复调用模型产生费用）。

    ⚠️ 为什么不自动重跑：模型调用有费用。一个"看起来没跑完"的任务
    重跑一次就是重复付费，且可能产出两份不一致的结论。标记为中断、
    让用户自己决定是否重试，是更负责的默认行为。

    返回 ``[{"id", "session_id", "user_input", "status", "action"}]``。
    """
    from datetime import datetime, timedelta

    out: list[dict] = []
    now = datetime.now()
    for task in store.list_active_tasks():
        evs = store.list_events(task["id"])
        row = {"id": task["id"], "session_id": task["session_id"],
               "user_input": task["user_input"], "status": task["status"],
               "action": ""}
        if not evs:
            store.set_task_status(task["id"], store.TASK_INTERRUPTED,
                                  error="任务未真正开始（进程退出）")
            row["action"] = "interrupted_no_events"
        else:
            last = evs[-1].get("created_at") or ""
            try:
                t = datetime.strptime(last, "%Y-%m-%d %H:%M:%S.%f")
                fresh = (now - t) < timedelta(seconds=timeout_seconds)
            except ValueError:
                fresh = False
            if fresh:
                row["action"] = "keep_waiting"
            else:
                store.set_task_status(task["id"], store.TASK_INTERRUPTED,
                                      error="执行中断（进程已重启）")
                row["action"] = "interrupted_stale"
        out.append(row)
    return out
