"""耗时打点（结构化、轻量、线程安全）。

为什么单独一个模块
------------------
"流式失效 + 一分钟才出结果"这类抱怨**只能靠实测定位**：口头排查得到的永远是
猜测（"大概是网关慢""大概是 Streamlit 卡"）。本模块提供一套**同源口径**，
让基线测量与优化后测量用同一份代码、同一个起点，数字才可比。

四个里程碑（任务书 §工作方式 明确要求）
--------------------------------------
=============  ==========================================================
``T0``         用户点击发送（``task_worker.submit`` 被调用的那一刻）
``T1``         界面第一次出现反馈（**第一条事件真的写进库**的那一毫秒）
``T2``         首个正文 token 到达（TTFT；**内容块首次进入写侧**的时刻）
``T3``         正文结束（``finish_body`` —— 正文最后一个字可读）
``T4``         全部后处理结束（Guard 核查 / 可信度 / 审查回执落库完毕）
=============  ==========================================================

⚠️ ``T1`` 的口径是"**写进库**"而不是"浏览器画出像素"：读侧是
``st.fragment(run_every=0.15)`` 轮询（见 ``views/assistant.py:_POLL_SECONDS``），
所以用户实际看到的时刻 ≈ ``T1 + ≤0.15s``。用"写进库"作口径是刻意的 ——
它是**代码能保证的**下界，且把"链路慢"与"浏览器慢"分开，避免把两者混成一个数。

设计约束
--------
* **绝不阻塞主链路**：``mark`` / ``span`` 只做 ``perf_counter`` + 一次 dict 写入；
  写日志是**一行 json**（不格式化、不查库、不 flush 每帧）。
* **默认零成本**：未启用时所有函数在第一次比较后就返回，
  ``span()`` 退化成 ``contextlib.nullcontext``。
* **跨线程**：Traces 按 ``task_id`` 登记 —— ``T0`` 发生在 UI 线程，
  ``T1``–``T4`` 发生在工作线程，必须能跨线程累加同一份记录。
"""
from __future__ import annotations

import contextlib
import json
import os
import sys
import threading
import time

#: 里程碑名（**唯一来源**，不要在别处写裸字符串）。
T0 = "T0_submit"
T1 = "T1_first_feedback"
T2 = "T2_first_token"
T3 = "T3_body_end"
T4 = "T4_post_done"

#: 报告里的展示顺序与中文名。
_MILESTONE_ORDER = (T0, T1, T2, T3, T4)
_MILESTONE_LABEL = {
    T0: "点击发送",
    T1: "界面首次反馈",
    T2: "首个正文 token",
    T3: "正文结束",
    T4: "后处理结束",
}

_LOCK = threading.Lock()
_TRACES: dict[object, "Trace"] = {}
#: 最近一次结束的 trace（供探针在任务收尾后取用；只留一份，不增长内存）。
_LAST: dict[str, "Trace"] = {}


def enabled() -> bool:
    """是否启用打点。环境变量 ``HUI_TIMING=1`` 或 config ``LLM_TIMING=1``。

    刻意用环境变量优先：探针脚本能独立开关，不必改用户配置（配置文件是
    用户资产，探针不该为了测一次就改它）。
    """
    env = os.environ.get("HUI_TIMING", "").strip()
    if env:
        return env not in ("0", "false", "False", "off")
    try:
        import config  # noqa: PLC0415 - 延迟导入：本模块要能被无 config 场景导入

        return str(config.get("LLM_TIMING") or "").strip() in ("1", "true", "True", "on")
    except Exception:  # noqa: BLE001 - 打点开关读不到就当关闭，绝不影响主链路
        return False


class Trace:
    """一次任务的耗时账本（同一 ``task_id`` 跨线程共享）。"""

    __slots__ = ("key", "t_start", "marks", "spans", "extra")

    def __init__(self, key) -> None:
        self.key = key
        self.t_start = time.perf_counter()
        self.marks: dict[str, float] = {}
        self.spans: list[dict] = []
        self.extra: dict = {}

    # ---- 里程碑 ----
    def mark(self, name: str, **extra) -> float:
        """记一个里程碑（相对 T0 的秒数）。**同名只记第一次**（TTFT 的语义）。"""
        dt = time.perf_counter() - self.t_start
        with _LOCK:
            if name in self.marks:
                return self.marks[name]
            self.marks[name] = dt
        if extra:
            self.extra.setdefault(name, {}).update(extra)
        _emit({"t": "mark", "task": self.key, "name": name, "at": round(dt, 3),
               **({"extra": extra} if extra else {})})
        return dt

    # ---- 区间 ----
    @contextlib.contextmanager
    def span(self, name: str, **extra):
        t0 = time.perf_counter()
        info: dict = {}
        try:
            yield info
        finally:
            dur = time.perf_counter() - t0
            row = {"name": name, "start": round(t0 - self.t_start, 3),
                   "dur": round(dur, 3)}
            row.update(extra)
            row.update({k: v for k, v in info.items() if v is not None})
            with _LOCK:
                self.spans.append(row)
            _emit({"t": "span", "task": self.key, **row})

    def note_duration(self, name: str, seconds: float, **extra) -> None:
        """记一段**已经量好**的耗时（调用方自己拿 ``perf_counter`` 的场景）。

        典型用途：阶段切换是"上界即下界"的连续区间，用 ``with span`` 反而要
        在多处 return 前收尾；由 ``_phase()`` 在下一次切换时补记上一段更稳。
        """
        row = {"name": name, "dur": round(seconds, 3)}
        row.update({k: v for k, v in extra.items() if v is not None})
        with _LOCK:
            self.spans.append(row)
        _emit({"t": "span", "task": self.key, **row})

    # ---- 读 ----
    def at(self, name: str) -> float | None:
        with _LOCK:
            return self.marks.get(name)

    def snapshot(self) -> dict:
        with _LOCK:
            marks = dict(self.marks)
            spans = list(self.spans)
        return {"task": self.key,
                "marks": {k: round(v, 3) for k, v in marks.items()},
                "spans": spans,
                "extra": dict(self.extra)}

    def table(self) -> str:
        """人类可读的对照表（探针/报告用）。"""
        marks = self.snapshot()["marks"]
        base = marks.get(T0, 0.0)
        lines = ["里程碑（相对 T0 / 秒）:"]
        for name in _MILESTONE_ORDER:
            if name in marks:
                lines.append(f"  {name:<20} {_MILESTONE_LABEL[name]:<12} "
                             f"{marks[name]:8.3f}  (+{marks[name] - base:8.3f})")
        spans = self.snapshot()["spans"]
        if spans:
            lines.append("区间（耗时降序）:")
            for row in sorted(spans, key=lambda r: -r["dur"])[:24]:
                bits = [f"{row['name']:<28}", f"{row['dur']:7.3f}s"]
                for k in ("kind", "model", "stream", "max_tokens", "prompt_tokens",
                          "completion_tokens", "chars", "n", "note"):
                    if k in row:
                        bits.append(f"{k}={row[k]}")
                lines.append("  " + "  ".join(bits))
        return "\n".join(lines)


def _emit(payload: dict) -> None:
    """一行 json 到 stderr（`[timing]` 前缀便于 grep）。"""
    try:
        print("[timing] " + json.dumps(payload, ensure_ascii=False),
              file=sys.stderr, flush=False)
    except Exception:  # noqa: BLE001 - 打点失败绝不影响业务
        pass


#: 线程局部：当前线程正在为哪个任务干活。
#: 为什么需要它：``app/llm.py`` / ``agent_core.py`` 这些**深层模块**不该为打点
#: 多接一个 ``task_id`` 参数（会污染它们的公开契约、并让所有调用点都要改）。
#: 工作线程在开工时 ``set_thread_key(task_id)``，深层模块用 ``thread_key()`` 取。
_TLS = threading.local()


def set_thread_key(key) -> None:
    _TLS.key = key


def thread_key():
    return getattr(_TLS, "key", None)


# ---------------------------------------------------------------------------
# 模块级便捷入口（未启用时全部退化为一次 bool 比较）
# ---------------------------------------------------------------------------
def begin(key) -> Trace | None:
    """开始（或复用）一个 trace。同一 key 再调用**不会**重置 T0。"""
    if not enabled():
        return None
    with _LOCK:
        tr = _TRACES.get(key)
        if tr is None:
            tr = _TRACES[key] = Trace(key)
    return tr


def get(key) -> Trace | None:
    with _LOCK:
        return _TRACES.get(key)


def mark(key, name: str, **extra) -> None:
    tr = get(key)
    if tr is not None:
        tr.mark(name, **extra)


def note_duration(key, name: str, seconds: float, **extra) -> None:
    tr = get(key)
    if tr is not None:
        tr.note_duration(name, seconds, **extra)


def span(key, name: str, **extra):
    tr = get(key)
    if tr is None:
        return contextlib.nullcontext({})
    return tr.span(name, **extra)


def finish(key) -> Trace | None:
    """结束并保留一份快照（供探针读取），随后从活动表移除。"""
    with _LOCK:
        tr = _TRACES.pop(key, None)
        if tr is not None:
            _LAST["last"] = tr
    return tr


def last() -> Trace | None:
    with _LOCK:
        return _LAST.get("last")
