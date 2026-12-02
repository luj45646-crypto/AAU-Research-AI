"""入库进度的**落盘快照**（2026-11-30 · AHAU 界面优化提示词 §5.2）。

为什么需要这个模块
------------------
任务书 §5.2 对「入库资料」弹窗有一条硬要求：

    「入库是可能持续数分钟的长任务，进度状态**不得只存在于弹窗里**。
      弹窗被关闭或页面刷新后，页面上仍要有一条持续显示的进度条或状态条
      （沿用现有可恢复嵌入与断点续跑机制，**进度从库里读**，
      不依赖弹窗是否打开）。」

改造前，知识库页的入库进度是 ``st.progress`` 局部变量 —— 它活在**那一次
script run 的渲染树**里：弹窗一关、页面一刷新，进度条连同"正在入库"这个
事实一起消失，用户只能靠"资料数变没变"反推。

⚠️ 本模块只解决**"事实的可见性"**，不改变入库本身：
    · 它**不碰** ``app.kb.ingest_files`` 的任何参数与行为，只在外面**记录**
      "开始了 / 到第几份了 / 成了还是败了"；
    · 它**不是**第二种断点续跑机制 —— 真正的可恢复分批嵌入仍是
      :mod:`app.embed_stage`（本模块只**读**它的任务清单来展示"暂存的索引任务"）；
    · 写失败一律**吞掉异常**：进度记录是**旁路信息**，
      它出问题绝不能把一次真实入库搞失败。

⚠️ 与 ``app.embed_stage`` 的分工（这是最容易混淆的一点）：
    · ``embed_stage``：**权威**的分批暂存状态，决定"能不能提交"，必须持久化；
    · 本模块：**展示**用的一次性快照，丢了只影响"看得见看不到"，不影响正确性。
      故它允许被覆盖、允许损坏、允许被清理。
"""
from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import config

#: 快照文件名（落在数据目录里，与索引/数据库同处一个可备份目录）。
RECORD_FILE = "kb_ingest_progress.json"

#: 状态取值。刻意只三档，避免界面出现"第四种没见过的状态"。
STATE_RUNNING = "running"
STATE_DONE = "done"
STATE_FAILED = "failed"


def record_file() -> Path:
    """快照文件路径（每次调用都重算 —— 数据目录可被配置改写）。"""
    return config.data_dir() / RECORD_FILE


def _now() -> str:
    """本地时区的 ISO 时间串（只用于人工排查，不做跨机比较）。"""
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _write(payload: dict[str, Any]) -> None:
    """原子写（临时文件 + replace）：避免刷新正好撞上"半个 JSON"。

    ⚠️ 全程 ``except Exception``：见模块 docstring 第 3 条 —— 展示用旁路信息
    写失败**不得**影响入库本身（宁可没有进度条，不能把入库搞失败）。

    ⚠️ 写盘前**剔除派生字段** ``interrupted``：它是 :func:`read` 每次按 pid
    现算出来的结论，不是事实本身。``update()`` / ``finish()`` 拿到的是
    ``read()`` 的返回值，若不剔除就会把"上一次算出来的中断结论"当成数据存下去
    —— 盘上留一个会过期的字段，读的时候还要再覆盖一遍，纯属给自己埋雷。
    """
    if isinstance(payload, dict) and "interrupted" in payload:
        payload = {k: v for k, v in payload.items() if k != "interrupted"}
    try:
        path = record_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False)
            os.replace(tmp, path)
        except Exception:  # noqa: BLE001
            try:
                os.unlink(tmp)
            except OSError:
                pass
    except Exception:  # noqa: BLE001
        pass


def _pid_alive(pid: int | None) -> bool:
    """进程是否还活着（**复用** :mod:`app.embed_stage` 的同一实现）。

    ⚠️ 为什么不自己写一份：Windows 下判断"进程在不在"要绕开 ``os.kill(pid, 0)``
    的语义差异（会真发信号），``embed_stage.pid_alive`` 已经处理过这件事。
    但它是**进程存活**的问题，与本模块"纯展示"的定位无关 —— 故 import 失败时
    **退回保守判断**（宁可说"还在跑"也不要误报"中断"）。
    """
    if not pid:
        return False
    try:
        from app.embed_stage import pid_alive
        return bool(pid_alive(int(pid)))
    except Exception:  # noqa: BLE001 - 纯展示用，取不到就不下"已中断"的结论
        return True


def start(names: list[str]) -> None:
    """登记"一次入库开始了"。

    ``names`` 只存**文件名**（不存内容）：进度条要显示"到第几份"，
    而文件名列表本身也是用户想看的东西。
    """
    _write({
        "status": STATE_RUNNING,
        "total": len(names),
        "done": 0,
        "chunks": 0,
        "names": list(names),
        "pid": os.getpid(),
        "started_at": _now(),
        "updated_at": _now(),
        "ok_files": 0,
        "failed": [],
        "note": "",
    })


def update(*, done: int | None = None, chunks: int | None = None,
           total: int | None = None) -> None:
    """就地推进进度（保留原有字段，只改传进来的那几项）。

    ⚠️ **不做自增**（``done += 1`` 那种）：入库回调给的是**绝对进度**
    （``files_done`` / ``files_total``），自增在"重跑同一份"或"回调乱序"时
    会算出比真实值大的数 —— 进度条给出**比事实乐观**的数字是本项目的红线。
    """
    rec = read() or {}
    if not rec:
        return
    if total is not None:
        rec["total"] = int(total)
    if done is not None:
        rec["done"] = int(done)
    if chunks is not None:
        rec["chunks"] = int(chunks)
    rec["status"] = STATE_RUNNING
    rec["updated_at"] = _now()
    _write(rec)


def finish(*, ok_files: int, failed: list[dict], chunks: int,
           total: int) -> None:
    """入库**正常返回**后的收尾（无论有没有失败，都不再是 running）。

    ⚠️ 一份都没成且确有失败 → ``failed``；否则 ``done``（**部分成功也是 done**，
    失败明细由 ``failed`` 字段单独承担 —— 把"部分成功"标成"失败"同样是
    与事实相反的展示）。
    """
    rec = read() or {}
    rec.update({
        "status": STATE_FAILED if (failed and not ok_files) else STATE_DONE,
        "ok_files": int(ok_files),
        "failed": list(failed or []),
        "chunks": int(chunks),
        "total": int(total),
        # ⚠️ done 取**本次传进来的** total，不取 rec 里的旧 total：
        #    入库正常返回即代表"这一批都过了一遍"，若旧 total 是 0（或比实际小），
        #    用旧值会写出 done=0 而 total=N 的记录 —— 界面上就是"已完成但进度条
        #    是空的"，自己跟自己矛盾。
        "done": int(total),
        "finished_at": _now(),
        "updated_at": _now(),
        "pid": 0,
    })
    _write(rec)


def abort(reason: str) -> None:
    """入库**抛异常**时的收尾（如嵌入通道未配置 / 网络不通）。"""
    rec = read() or {}
    rec.update({
        "status": STATE_FAILED,
        "note": str(reason)[:200],
        "failed": list(rec.get("failed") or []) + [{"name": "（整批）",
                                                    "reason": str(reason)[:200]}],
        "finished_at": _now(),
        "updated_at": _now(),
        "pid": 0,
    })
    _write(rec)


def read() -> dict[str, Any]:
    """读取快照；文件不存在/损坏时返回 ``{}``（**不抛异常**）。

    额外给出两个**派生字段**（不改盘上内容）：
      · ``interrupted``：状态是 running，但记下的 pid 已经不存在
        ⇒ 上次入库**被中断**（关页面/关服务/进程被杀），不是"还在跑"。
        ⚠️ 这条判断是为了**不谎报**：把中断说成"进行中"会让用户一直等。
    """
    path = record_file()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - 损坏/缺失都按"没有记录"处理
        return {}
    if not isinstance(data, dict):
        return {}
    data["interrupted"] = bool(
        data.get("status") == STATE_RUNNING and not _pid_alive(data.get("pid"))
    )
    return data


def clear() -> None:
    """删除快照（界面上的"知道了，收起这条"）。"""
    try:
        record_file().unlink()
    except OSError:
        pass


def summary(rec: dict[str, Any] | None = None) -> dict[str, Any]:
    """给界面用的**只读**摘要：进度比例、状态词、下一步建议。

    界面不自己算比例 —— 一起算在模块里，是为了让"弹窗里的条"与
    "页面上的条"用**同一个分母**（否则两处显示可能不一致）。
    """
    rec = rec if rec is not None else read()
    if not rec:
        return {"has": False}
    total = max(int(rec.get("total") or 0), 0)
    done = max(int(rec.get("done") or 0), 0)
    done = min(done, total) if total else done
    status = str(rec.get("status") or "")
    if status == STATE_RUNNING and rec.get("interrupted"):
        status = "interrupted"
    ratio = (done / total) if total else (1.0 if status == STATE_DONE else 0.0)
    labels = {
        STATE_RUNNING: "正在入库",
        STATE_DONE: "入库已完成",
        STATE_FAILED: "入库未成功",
        "interrupted": "上次入库被中断",
    }
    return {
        "has": True,
        "status": status,
        "label": labels.get(status, "入库状态未知"),
        "total": total,
        "done": done,
        "chunks": int(rec.get("chunks") or 0),
        "ok_files": int(rec.get("ok_files") or 0),
        "failed": list(rec.get("failed") or []),
        "names": list(rec.get("names") or []),
        "ratio": max(0.0, min(1.0, ratio)),
        "note": str(rec.get("note") or ""),
        "updated_at": str(rec.get("updated_at") or ""),
    }
