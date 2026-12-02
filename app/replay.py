# -*- coding: utf-8 -*-
"""离线回放：把**一次真实运行**的事件流录下来，之后断网也能演示（P2-2）。

它解决什么问题
--------------
演示现场最怕两件事：断网、额度耗尽。此时"重新跑一遍"不可能，而静态翻历史
记录又演示不出"系统在一步步干活"的过程感。本模块把真实运行的事件流
（``task_events``：phase / step / body / plan）连同最终结果录成一个 JSON，
回放时按**记录里的相对时间**推进，观感与实时一致，但**不联网、不调模型**。

四条不可让步的纪律
------------------
1. **录的是真运行**：录制源是历史库里 ``status='completed'`` 的真实任务，
   不接受"手搓一份好看的事件流"。伪造事件流等于伪造性能证据。
2. **必须显著标注非实时**：:func:`banner_lines` 是唯一的标注来源，
   任何回放画面都必须调它（⚠️ 首页回放**界面**已按 2026-12-01 任务书删除，
   现仅由 ``scripts/replay_record.py --check`` 与测试消费该标注）。回放画面若
   与实时画面无法区分，就是在骗自己。
3. **只读**：本模块只调 ``store.get_task`` / ``store.list_events``（都是读），
   不碰任何写库函数；唯一的写动作是把 JSON 写到 ``demo/replay/``。
   `tests/app_test.py` 里有针对"本模块源码不得出现写库函数名"的静态断言。
4. **与实时任务隔离**：回放用**字符串伪 id**（``replay:<名字>``）而非整数，
   与库里自增的 task_id 不可能撞车；界面在开始回放前曾要求当前没有正在跑的任务
   （该界面已删除，本模块的隔离口径不变）。

数据结构（``demo/replay/<名字>.json``）::

    {
      "schema": 1,
      "name": "任务-示例",
      "note": "…",
      "recorded_at": "2026-11-30 12:00:00",
      "source": {"task_id": 11, "channel": "…", "status": "completed",
                 "created_at": "…", "finished_at": "…", "elapsed_s": 61.2},
      "question": "…",
      "events": [{"seq": 1, "kind": "phase", "t": 0.0, "payload": {...}}, …],
      "final": {"sections": …, "steps": […], "plan": […], "guard": …,
                "credibility": …, "protocol": …, "retrieval": …, "evidence": …}
    }

``t`` 是相对第一个事件的**秒**（原表是毫秒绝对时间，录成相对值才能脱离录制时刻
重放；也避免把本地时间戳当数据到处传）。
"""
from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RECORD_DIR = ROOT / "demo" / "replay"

#: 录制格式版本。字段一旦不兼容就 +1，:func:`load` 会拒绝不认识的版本，
#: 而不是"尽力解析"——回放读错字段会表现为"回放画面怪怪的"，很难查。
SCHEMA = 1

#: 允许出现在录制里的字段（白名单）。``get_task`` 返回一堆列，
#: 全量拷贝会把无关大字段（raw 原文等）也塞进仓库。
_FINAL_KEYS = ("sections", "steps", "plan", "evidence", "retrieval", "guard",
               "credibility", "protocol", "charts", "reports", "raw", "channel")

class ReplayError(RuntimeError):
    """录制/回放失败。带上"为什么"，不静默降级。"""


def _now() -> str:
    from store import _now as _stamp                     # 与库内时间格式同源
    return _stamp()


#: ``task_events.created_at`` 是**文本**（``_now_iso()``：``…%H:%M:%S.%f`` 截到毫秒），
#: 不是毫秒整数。录制成相对秒之前必须先解析——曾按"毫秒整数"假设写过一版，
#: 结果是每个事件 ``t`` 都算成 0.0，回放会"瞬间播完"。两种形态都容错。
_TS_FORMATS = ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S")


def _parse_ts(value):
    from datetime import datetime
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            return datetime.fromtimestamp(float(value) / 1000.0)
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(value, str):
        for fmt in _TS_FORMATS:
            try:
                return datetime.strptime(value, fmt)
            except ValueError:
                continue
    return None


def _safe_name(name: str) -> str:
    """录制文件名：只留安全字符，避免 ``../`` 之类写到仓库外。"""
    cleaned = re.sub(r"[\\/:*?\"<>|\s]+", "-", str(name or "")).strip("-.")
    if not cleaned:
        raise ReplayError("录制名不能为空（且不能只由非法字符组成）")
    return cleaned[:60]


def path_of(name: str) -> Path:
    return RECORD_DIR / f"{_safe_name(name)}.json"


def record_task(task_id: int, *, name: str | None = None, note: str = "") -> dict:
    """把**真实已完成任务**的事件流录成 JSON，返回录制内容。

    只接受 ``status='completed'`` 的任务：录制一个失败/中断的任务当"演示样本"
    会让人误以为那是正常流程。要演示失败态请单独录、单独标注。
    """
    import store

    task = store.get_task(task_id)
    if task is None:
        raise ReplayError(f"任务 {task_id} 不存在（或不属于当前归属）")
    status = str(task.get("status") or "")
    if status != "completed":
        raise ReplayError(f"任务 {task_id} 当前状态是 {status!r}，只有 completed 才可录制")
    events = store.list_events(task_id)
    if not events:
        raise ReplayError(f"任务 {task_id} 没有事件流，无法录制")

    t0 = _parse_ts(events[0].get("created_at"))
    rec_events = []
    unparsable = 0
    for ev in events:
        raw = ev.get("payload")
        if not isinstance(raw, dict):
            try:
                raw = json.loads(ev.get("payload_json") or "{}")
            except (TypeError, ValueError):
                raw = {}
        stamp = _parse_ts(ev.get("created_at"))
        if stamp is not None and t0 is not None:
            rel = round((stamp - t0).total_seconds(), 3)
        else:
            # 时间戳解析不了：**保留事件但记 0 秒**，并在返回里报出条数。
            # 不能悄悄丢掉事件——那会让回放"少了几步"，看起来像功能缺失。
            rel = 0.0
            unparsable += 1
        rec_events.append({"seq": ev.get("seq"), "kind": ev.get("kind"),
                           "t": rel, "payload": raw})

    final = {k: task.get(k) for k in _FINAL_KEYS if task.get(k) is not None}
    payload = {
        "schema": SCHEMA,
        "name": _safe_name(name or f"任务-{task_id}"),
        "note": note,
        "recorded_at": _now(),
        "source": {"task_id": task_id, "channel": task.get("channel"),
                   "status": status, "created_at": task.get("created_at"),
                   "finished_at": task.get("finished_at"),
                   "elapsed_s": rec_events[-1]["t"] if rec_events else 0.0},
        "question": task.get("user_input") or "",
        "events": rec_events,
        # 时间戳解析失败的事件条数（正常应为 0）。>0 说明该任务的事件时间格式
        # 与预期不同，回放时序会失真 —— 如实记在文件里，而不是让它悄悄发生。
        "unparsable_ts": unparsable,
        "final": final,
    }
    RECORD_DIR.mkdir(parents=True, exist_ok=True)
    target = path_of(payload["name"])
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    payload["path"] = str(target.relative_to(ROOT))
    return payload


def available() -> list[dict]:
    """列出可用录制（摘要）。读不了/格式不对的**跳过**，但会在返回里带 ``error``。

    不抛异常：演示前"盘点回放素材"不该因为一个坏文件就整页失败。
    """
    out: list[dict] = []
    if not RECORD_DIR.is_dir():
        return out
    for path in sorted(RECORD_DIR.glob("*.json")):
        item = {"name": path.stem, "path": str(path.relative_to(ROOT))}
        try:
            rep = json.loads(path.read_text(encoding="utf-8"))
            item.update({
                "question": rep.get("question", ""),
                "recorded_at": rep.get("recorded_at", ""),
                "source_task": (rep.get("source") or {}).get("task_id"),
                "elapsed_s": (rep.get("source") or {}).get("elapsed_s"),
                "event_count": len(rep.get("events") or []),
                "error": "" if rep.get("schema") == SCHEMA else
                         f"格式版本 {rep.get('schema')!r} 与当前 {SCHEMA} 不一致",
            })
        except Exception as exc:                          # noqa: BLE001
            item.update({"question": "", "recorded_at": "", "source_task": None,
                         "elapsed_s": None, "event_count": 0,
                         "error": f"{type(exc).__name__}: {exc}"[:120]})
        out.append(item)
    return out


def load(name_or_path: str) -> dict:
    """读取并校验一份录制。校验不过就抛 :class:`ReplayError`，**不尽力猜**。"""
    p = Path(name_or_path)
    if not p.is_file():
        p = path_of(name_or_path)
    if not p.is_file():
        raise ReplayError(f"录制文件不存在：{p}")
    try:
        rep = json.loads(p.read_text(encoding="utf-8"))
    except Exception as exc:                              # noqa: BLE001
        raise ReplayError(f"录制文件不是合法 JSON：{type(exc).__name__}: {exc}") from exc
    if not isinstance(rep, dict):
        raise ReplayError("录制内容不是对象")
    if rep.get("schema") != SCHEMA:
        raise ReplayError(f"录制格式版本 {rep.get('schema')!r} 不受支持（当前 {SCHEMA}）")
    events = rep.get("events")
    if not isinstance(events, list) or not events:
        raise ReplayError("录制里没有事件流，无法回放")
    kinds = {e.get("kind") for e in events if isinstance(e, dict)}
    if "body" not in kinds and "step" not in kinds:
        raise ReplayError(f"录制里既没有正文也没有步骤事件（实际 kind={sorted(kinds)}）")
    if (rep.get("source") or {}).get("status") != "completed":
        raise ReplayError("录制来源任务不是 completed —— 回放失败样本必须显式标注用途")
    rep["path"] = str(p.relative_to(ROOT)) if str(p).startswith(str(ROOT)) else str(p)
    return rep


def duration(rep: dict) -> float:
    """录制总时长（秒）。"""
    events = rep.get("events") or []
    return float(events[-1].get("t") or 0.0) if events else 0.0


def frame(rep: dict, elapsed: float) -> dict:
    """**纯函数**：返回 ``elapsed`` 秒时该显示什么。

    返回 ``{"elapsed", "phase", "steps", "body", "progress", "done"}``；
    与实时链路的语义对齐：``phase`` 取最近一次阶段事件，``steps`` 取此刻已出现的
    步骤（``idx`` 去重，后者覆盖前者），``body`` 用 :func:`store.fold_body_events`
    折叠（**复用同一折叠口径**，否则回放与实时会出现"字数不一样"这种怪现象）。
    """
    from store import fold_body_events
    total = duration(rep)
    elapsed = max(0.0, min(float(elapsed), total))
    visible = [e for e in (rep.get("events") or [])
               if isinstance(e, dict) and float(e.get("t") or 0.0) <= elapsed + 1e-9]
    phase = ""
    steps: dict[int, dict] = {}
    for ev in visible:
        data = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
        kind = ev.get("kind")
        if kind == "phase":
            phase = str(data.get("phase") or data.get("name") or phase)
        elif kind == "step":
            idx = data.get("idx")
            if idx is None:
                idx = len(steps)
            steps[idx] = data
    bodies = [e for e in visible if e.get("kind") == "body"]
    return {
        "elapsed": round(elapsed, 3),
        "phase": phase,
        "steps": [steps[k] for k in sorted(steps)],
        "body": fold_body_events(bodies),
        "progress": round(elapsed / total, 4) if total else 1.0,
        "done": elapsed >= total,
    }


def banner_lines(rep: dict) -> list[str]:
    """回放的**非实时标注**（唯一来源；回放界面已删除，现供 CLI 与测试使用）。

    刻意写得很直白：回放画面与实时画面长得越像，这句就必须越显眼。
    """
    src = rep.get("source") or {}
    return [
        f"回放（非实时）· 录制于 {rep.get('recorded_at') or '—'}",
        f"来源：真实运行 #{src.get('task_id')}（{src.get('finished_at') or '—'} 完成，"
        f"时长 {float(src.get('elapsed_s') or 0):.1f} 秒）",
        "回放不调用模型、不写入历史记录；画面中的耗时是**当时的**耗时，不是本次的。",
    ]


def pseudo_task_id(name: str) -> str:
    """回放用的伪任务 id：**字符串**，与库里自增整数 id 不可能撞车。"""
    return f"replay:{_safe_name(name)}"


__all__ = ["RECORD_DIR", "SCHEMA", "ReplayError", "path_of",
           "record_task", "available", "load", "duration", "frame",
           "banner_lines", "pseudo_task_id"]
