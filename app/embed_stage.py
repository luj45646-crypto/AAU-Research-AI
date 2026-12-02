# -*- coding: utf-8 -*-
"""可恢复的分批嵌入（阶段五A·大型知识库）。

为什么需要它
------------
``kb.build_index()`` 的语义是"全有或全无"：向量由 :func:`kb.embed_texts`
一次性算完，任一失败即抛异常、不返回数组，因此**不存在部分写入**。
这个语义对 200 块的论文很合适，但对 847 页 / 3201 块的教材就是灾难：

- 按默认限速（25000 token/分钟）需等待约 **2341.9 秒（39 分钟）**；
- :data:`app.embed_batch.DEFAULT_TOTAL_WAIT`（180 秒）是**每一次调用**的
  累计等待上限，实测在**第 7 批就抛错中止**（6/81）；
- 而中止意味着前面的 6 批**全部作废**——重新跑要再等 39 分钟。

本模块把这件事拆成**两个阶段**，从"全有或全无"变成"可断可续"：

1. **嵌入阶段**（消耗额度）：逐批调用生产嵌入接口，每批成功立刻把向量与
   校验信息写进**独立暂存目录**。中断后重启只补未完成的批次。
2. **提交阶段**（纯本地）：全部批次就绪后，一次性把暂存向量交给
   :func:`app.kb._commit_index` 落盘。这一步不调用任何嵌入接口。

于是"提交失败"的代价从"重跑 39 分钟"降到"重做一次本地拼接 + 落盘"。

三条不变量（不可放宽）
----------------------
1. **暂存区与正式索引隔离**。暂存落在 ``INDEX_DIR/.staging/``，正式三件套
   （``vectors.npy`` / ``meta.json`` / ``kb_fts.db``）在整个嵌入阶段
   **一个字节都不写**。因此"嵌入跑到一半"永远不会让正式库处于中间态。
2. **身份不匹配就拒绝使用**。恢复时逐个复核源文件 SHA256、模型 ID、
   向量维度、切块配置（块长/重叠/切块器版本）、以及**有序块摘要**
   （``chunks_digest``）。任一不符即拒绝续跑并如实报告 —— **绝不按
   "已完成批次数"来判断**（批次数相同、内容不同是完全可能的：
   换模型、改切块参数、源文件被替换）。
3. **全部批次通过身份校验后才允许提交**。``status != "staged"`` 一律拒绝。

为什么"部分批次损坏"要整批重跑而不是局部补
------------------------------------------
批次之间共享同一个限速窗口、且靠"下标连续"保证保序。若允许"跳过第 12 批、
补跑第 13 批"，那么 token 记账、顺序、以及"哪一批对应哪些块"三件事同时
失去可证性。因此判定规则是：**从第一个损坏/缺失批开始，其后全部重跑**。

依赖：仅标准库 + numpy + 本项目模块。零新增第三方包。
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable

import numpy as np

import config
from app import embed_batch, kb, kb_fts

# ---------------------------------------------------------------- 常量

#: 暂存格式版本。**格式一改就 +1**，旧暂存会被识别为不兼容而拒绝续跑
#: （而不是"尽力解析"—— 解析出来的是错数据比读不出来危险得多）。
STAGE_SCHEMA_VERSION = 1

#: 切块器版本。``kb._split_text`` / ``chunk_pdf`` 的逻辑一旦改动，
#: 同一份 PDF 就会切出**不同的块**。不记这个，"恢复"会把 A 版本的向量
#: 配上 B 版本的文本 —— 那是索引里最难被发现的静默错误。
CHUNKER_VERSION = "kb-split-v1"

#: 心跳刷新间隔（秒）。每批完成后必刷；批间等待超过这个间隔时兜底再刷一次。
DEFAULT_HEARTBEAT_SECONDS = 30.0

#: 判定"另一个进程已死、可以接管"的心跳过期阈值（秒）。
#: 必须远大于 39 分钟级别的单批等待，否则活着的长任务会被误接管。
DEFAULT_TAKEOVER_SECONDS = 3600.0

#: 批次文件名前缀/后缀（``batch-000.npy`` / ``batch-000.json``）。
BATCH_PREFIX = "batch-"

TASK_FILE = "task.json"
PLAN_FILE = "plan.json"
COMMIT_FILE = "commit.json"

#: 任务状态机。
STATE_PLANNED = "planned"      # 已计划，尚未嵌入任何批次
STATE_RUNNING = "running"      # 正在逐批嵌入
STATE_STAGED = "staged"        # **全部批次就绪**，允许提交
STATE_COMMITTING = "committing"  # 正在提交（此状态下中断需人工确认）
STATE_COMMITTED = "committed"  # 已提交进正式索引
STATE_FAILED = "failed"        # 嵌入阶段失败（可续跑）
STATE_CORRUPT = "corrupt"      # 身份校验不通过（**不可续跑**）

TERMINAL_OK = (STATE_COMMITTED,)
BLOCKING = (STATE_COMMITTING, STATE_CORRUPT)

#: 重跑时**必须保留**、不得被覆盖回 ``planned``/``running`` 的状态。
#:
#: ``committed`` 是终态：正式索引里已经有这批块了。若重跑计划把它改回
#: ``planned``，接口上就会表现出"这个任务还没提交"，继而允许再次
#: ``commit()`` —— 那是把同一批块**重复追加**进索引。故必须一并保留。
#: ``BLOCKING`` 的两个状态同理会掩盖"需人工确认"这件事。
_PRESERVE_STATUS = BLOCKING + TERMINAL_OK


# ---------------------------------------------------------------- 异常


class StageError(RuntimeError):
    """暂存/恢复链路的统一异常出口。"""


class StageIdentityError(StageError):
    """身份不匹配（源文件、模型、维度、切块配置或块摘要变了）。

    **不可续跑**：暂存数据属于另一个"身份"，继续用它一定产出废数据。
    """


class StageCorruptError(StageError):
    """暂存文件缺失、截断或校验值不符。允许从断点之后重跑。"""


class StageStateError(StageError):
    """状态机不允许的操作（如未 staged 就提交、另一进程正在跑）。"""


class StageBaselineError(StageError):
    """正式索引与任务启动时的基线不一致 —— 拒绝提交以免叠加出废索引。"""


# ---------------------------------------------------------------- 小工具


def _now_iso() -> str:
    """ISO 8601 带时区（与 seed_state 的写法保持一致，便于人读）。"""
    return datetime.now().astimezone().replace(microsecond=0).isoformat()


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: str | Path) -> str:
    """文件 SHA256（分块读，避免大 PDF 一次性进内存）。"""
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for blk in iter(lambda: fh.read(1 << 20), b""):
            h.update(blk)
    return h.hexdigest()


def _sha256_array(arr: np.ndarray) -> str:
    """向量数组的校验值。

    先把**形状**混进摘要：否则 ``(40, 1024)`` 与 ``(20, 2048)`` 这种
    "元素个数相同、形状不同"的损坏有概率算出相同摘要。
    """
    a = np.ascontiguousarray(np.asarray(arr, dtype=np.float32))
    h = hashlib.sha256()
    h.update(str(tuple(int(x) for x in a.shape)).encode("ascii"))
    h.update(b"|")
    h.update(a.tobytes())
    return h.hexdigest()


def chunker_version() -> str:
    """当前切块器版本（供身份校验；改切块逻辑时须同步 :data:`CHUNKER_VERSION`）。"""
    return CHUNKER_VERSION


def _chunk_id(chunk: Any) -> str:
    """块的稳定标识。**复用两路检索共用的同一个函数**，不另造概念。"""
    return kb_fts.chunk_id_of(getattr(chunk, "doc_id", None),
                              getattr(chunk, "page", None),
                              getattr(chunk, "chunk_index", None))


def _order_digest(chunks: Iterable[Any]) -> str:
    """**有序**块摘要：逐块 ``chunk_id \\0 sha256(text)`` 拼接后取 sha256。

    这是整套身份校验里最强的一环 —— 它同时锁住"顺序"和"内容"：

    - 只比对块数：换切块参数（700/80 → 600/60）块数可能恰好相同；
    - 只比对正文集合：顺序被打乱也检查不出来，而向量是按序计算的；
    - 两者都带上、且带上 ``chunk_id``（含页码），才真正把"这批向量是这批
      文本按这个顺序算出来的"钉死。
    """
    h = hashlib.sha256()
    for c in chunks:
        cid = _chunk_id(c)
        text = str(getattr(c, "text", "") or "")
        h.update(cid.encode("utf-8"))
        h.update(b"\0")
        h.update(_sha256_bytes(text.encode("utf-8")).encode("ascii"))
        h.update(b"\n")
    return h.hexdigest()


def _texts_digest(texts: Iterable[str]) -> str:
    """单个批次的文本摘要（有序）。"""
    h = hashlib.sha256()
    for t in texts:
        h.update(_sha256_bytes(str(t or "").encode("utf-8")).encode("ascii"))
        h.update(b"\n")
    return h.hexdigest()


# ---------------------------------------------------------------- 进程存活


def pid_alive(pid: int | None) -> bool:
    """判断进程是否仍在运行（用于"另一个进程是否真的死了"）。

    **不能用 ``os.kill(pid, 0)`` 在 Windows 上判断** —— CPython 在 Windows
    上把 ``os.kill`` 实现为 ``TerminateProcess``，``sig=0`` 会**直接把目标
    进程杀掉并返回成功**。用它做"探活"等于把正在跑的任务杀掉，是本模块
    绝不能犯的错误。故 Windows 走 ``OpenProcess + GetExitCodeProcess``。
    """
    try:
        pid = int(pid or 0)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True

    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            SYNCHRONIZE = 0x00100000
            STILL_ACTIVE = 259
            k32 = ctypes.windll.kernel32
            handle = k32.OpenProcess(
                PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE, False, pid)
            if not handle:
                # 打不开：进程多半已不存在（同用户的活进程通常能打开）。
                return False
            try:
                code = wintypes.DWORD()
                if not k32.GetExitCodeProcess(handle, ctypes.byref(code)):
                    return True   # 读不到退出码 → 保守认为还活着
                return code.value == STILL_ACTIVE
            finally:
                k32.CloseHandle(handle)
        except Exception:  # noqa: BLE001 - 探活失败一律保守认为活着
            return True

    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return True
    return True


# ---------------------------------------------------------------- 身份与键


@dataclass
class TaskIdentity:
    """一次嵌入任务的完整身份。**任一项变化都意味着"这是另一个任务"**。"""

    seed_id: str
    source_sha256: str
    source_name: str = ""
    model: str = ""
    dim: int = 0
    chunk_size: int = kb.DEFAULT_CHUNK_SIZE
    overlap: int = kb.DEFAULT_CHUNK_OVERLAP
    chunker_version: str = CHUNKER_VERSION
    batch_size: int = 0
    token_budget: int = 0
    source_bytes: int = 0

    def as_dict(self) -> dict:
        return {
            "seed_id": self.seed_id,
            "source_sha256": self.source_sha256,
            "source_name": self.source_name,
            "source_bytes": int(self.source_bytes),
            "model": self.model,
            "dim": int(self.dim),
            "chunk_size": int(self.chunk_size),
            "overlap": int(self.overlap),
            "chunker_version": self.chunker_version,
            "batch_size": int(self.batch_size),
            "token_budget": int(self.token_budget),
        }

    def key(self) -> str:
        """暂存目录名。**刻意不含 dim**（维度要第一批之后才知道），
        但含其余全部身份 —— 换模型/换切块参数/换源文件都会得到新目录，
        旧暂存在物理上就不可能被误用。"""
        payload = "|".join([
            "v%d" % STAGE_SCHEMA_VERSION,
            self.seed_id,
            self.source_sha256,
            self.source_name,
            self.model,
            str(int(self.chunk_size)),
            str(int(self.overlap)),
            self.chunker_version,
            str(int(self.batch_size)),
        ])
        return _sha256_bytes(payload.encode("utf-8"))[:16]


def current_model() -> str:
    """当前配置的嵌入模型名。

    **只读配置，不构造客户端** —— 构造客户端会要求 Key，而"计划一个任务"
    不应该需要凭据（也不该在无凭据时失败）。
    """
    return str(config.get("EMBEDDING_MODEL") or "BAAI/bge-m3")


# ---------------------------------------------------------------- 任务

@dataclass
class BatchSlot:
    """一个批次在计划中的位置（**不存正文**，只存可校验的摘要）。"""

    index: int
    batch_id: str
    start: int
    end: int
    count: int
    first_chunk_id: str
    last_chunk_id: str
    page_min: int | None
    page_max: int | None
    estimated_tokens: int
    texts_sha256: str

    def as_dict(self) -> dict:
        return {
            "index": self.index, "batch_id": self.batch_id,
            "start": self.start, "end": self.end, "count": self.count,
            "first_chunk_id": self.first_chunk_id,
            "last_chunk_id": self.last_chunk_id,
            "page_min": self.page_min, "page_max": self.page_max,
            "estimated_tokens": self.estimated_tokens,
            "texts_sha256": self.texts_sha256,
        }


class StageTask:
    """一个可恢复的分批嵌入任务。

    典型用法（**不涉及任何复杂界面**）::

        task = embed_stage.open_task("seed-exp-001", pdf_path)
        task.run(on_batch=print)       # 可中断；重复调用只补未完成的批
        task.verify()                  # 身份 + 逐批校验
        task.commit()                  # 一次性追加进正式索引

    本类**不 import app.seed**（避免循环依赖与职责混淆）。调用方若要
    联动任务锁心跳，把 ``seed.heartbeat_lock`` 作为 ``heartbeat`` 传进
    :meth:`run` 即可。
    """

    def __init__(self, identity: TaskIdentity, root: Path,
                 task_data: dict, *, fresh: bool = False):
        self.identity = identity
        self.root = Path(root)
        self._data = task_data
        self._fresh = fresh
        self._chunks: list[Any] | None = None
        self._plan: list[BatchSlot] | None = None

    # ------------------------------------------------------------ 只读视图

    @property
    def seed_id(self) -> str:
        return self.identity.seed_id

    @property
    def status(self) -> str:
        return str(self._data.get("status") or STATE_PLANNED)

    @property
    def total_chunks(self) -> int:
        return int(self._data.get("total_chunks") or 0)

    @property
    def total_batches(self) -> int:
        return int(self._data.get("total_batches") or 0)

    @property
    def prompt_tokens_total(self) -> int:
        return int(self._data.get("prompt_tokens_total") or 0)

    @property
    def requests_total(self) -> int:
        return int(self._data.get("requests_total") or 0)

    def done_batches(self) -> int:
        """已完成（暂存里校验可用）的**连续**批数。

        刻意用"连续"而不是"计数"：若第 5 批损坏而 0–4 与 6–9 都在，
        续跑点必须是 5 而不是 10。
        """
        return int(self._data.get("done_batches") or 0)

    def status_dict(self) -> dict:
        """只读摘要（供命令行/日志/后续界面使用）。"""
        return {
            "seed_id": self.identity.seed_id,
            "status": self.status,
            "root": str(self.root),
            "task_key": self.root.name,
            "model": self.identity.model,
            "dim": int(self._data.get("dim") or 0),
            "total_chunks": self.total_chunks,
            "total_batches": self.total_batches,
            "done_batches": self.done_batches(),
            "prompt_tokens_total": self.prompt_tokens_total,
            "requests_total": self.requests_total,
            "owner_pid": int(self._data.get("owner_pid") or 0),
            "heartbeat_at": str(self._data.get("heartbeat_at") or ""),
            "error": str(self._data.get("error") or ""),
        }

    # ------------------------------------------------------------ 内部持久化

    def _write_json(self, name: str, payload: dict | list) -> Path:
        """原子写一个 JSON（临时文件 + ``os.replace``）。

        **必须原子**：``task.json`` 是"恢复到哪一批"的唯一依据，写一半断电
        会让下次启动读到半截 JSON，轻则重跑（白花额度），重则解析失败。
        """
        self.root.mkdir(parents=True, exist_ok=True)
        p = self.root / name
        tmp = p.with_name(p.name + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                       encoding="utf-8")
        os.replace(tmp, p)
        return p

    def _save_task(self, *, heartbeat: bool = False) -> None:
        if heartbeat:
            self._data["heartbeat_at"] = _now_iso()
            self._data["owner_pid"] = os.getpid()
        self._write_json(TASK_FILE, self._data)

    def _touch_heartbeat(self) -> None:
        self._save_task(heartbeat=True)

    # ------------------------------------------------------------ 计划

    def preload_chunks(self, chunks: list[Any]) -> None:
        """预置已切好的块，避免调用方与 :meth:`_load_chunks` 重复切块。

        存在的理由：:func:`app.seed.import_one` 为了"空文本"门禁必须先切一次块，
        而 :meth:`run` 内部也要切块。847 页教材切两次是纯粹的浪费，
        且两次结果必然相同（同一函数、同一默认参数）。

        **调用方必须保证传入的块与 :meth:`_load_chunks` 的产出等价**
        （同一 ``chunk_pdf``/``chunk_text_file`` + 同参数 + 已滤空块）。
        若不确定，宁可不调用 —— 本方法只做缓存，不做校验。
        """
        self._chunks = list(chunks)
        self._plan = None   # 计划须按新块重算

    def _load_chunks(self) -> list[Any]:
        """重新切块（本地操作，零 API）。实例内缓存，避免重复切块 847 页。

        为什么恢复时要**重新切块**而不是把正文存进暂存：存正文会让暂存
        体积等于原始资料（exp-001 是 160 万字符），而切块是本地毫秒级操作。
        更重要的是——重新切块得到的结果可以被 :func:`_order_digest` 校验，
        这恰好证明"暂存里的向量确实对应这份文本、这个顺序"。
        """
        if self._chunks is not None:
            return self._chunks
        src = getattr(self, "_source_path", None)
        if src is None:
            raise StageError("任务缺少源文件绝对路径（open_task 未正确设置）")
        suffix = Path(src).suffix.lower()
        if suffix == ".pdf":
            chunks = kb.chunk_pdf(src, self.identity.chunk_size, self.identity.overlap)
        else:
            chunks = kb.chunk_text_file(src, self.identity.chunk_size,
                                        self.identity.overlap)
        # 与 seed.import_one 的口径一致：空白块不进索引。
        self._chunks = [c for c in chunks if (str(getattr(c, "text", "") or "")).strip()]
        return self._chunks

    def ensure_plan(self) -> list[BatchSlot]:
        """切块 + 分批，落盘 ``plan.json``。已有计划则**校验后复用**。"""
        chunks = self._load_chunks()
        batches = embed_batch.plan_batches(
            [c.text for c in chunks],
            batch_size=self.identity.batch_size,
            token_budget=self.identity.token_budget,
        )
        counts = embed_batch.estimate_tokens_of([c.text for c in chunks])
        slots: list[BatchSlot] = []
        for i, idx in enumerate(batches):
            sub = [chunks[j] for j in idx]
            pages = [int(p) for p in (getattr(c, "page", None) for c in sub)
                     if isinstance(p, int)]
            slots.append(BatchSlot(
                index=i,
                batch_id=f"{BATCH_PREFIX}{i:03d}",
                start=int(idx[0]), end=int(idx[-1]) + 1,
                count=len(sub),
                first_chunk_id=_chunk_id(sub[0]),
                last_chunk_id=_chunk_id(sub[-1]),
                page_min=(min(pages) if pages else None),
                page_max=(max(pages) if pages else None),
                estimated_tokens=int(sum(counts[j] for j in idx)),
                texts_sha256=_texts_digest([c.text for c in sub]),
            ))

        digest = _order_digest(chunks)
        existing = self._read_plan()
        if existing is not None:
            self._verify_plan_identity(existing, digest, len(chunks), len(slots))
            self._plan = [BatchSlot(**s) for s in existing["batches"]]
            return self._plan

        self._write_json(PLAN_FILE, {
            "schema_version": STAGE_SCHEMA_VERSION,
            "created_at": _now_iso(),
            "chunker_version": self.identity.chunker_version,
            "chunk_size": self.identity.chunk_size,
            "overlap": self.identity.overlap,
            "total_chunks": len(chunks),
            "total_batches": len(slots),
            "chunks_digest": digest,
            "batches": [s.as_dict() for s in slots],
            "texts_stored": False,   # 正文**不进暂存**（体积 + 无必要）
        })
        self._data.update({"total_chunks": len(chunks),
                           "total_batches": len(slots),
                           "chunks_digest": digest,
                           # 已提交（或正在提交/损坏）的任务，重跑计划**不得**把
                           # 状态降级回 planned —— 否则"已提交"这件事会被抹掉，
                           # 调用方就会以为还能再提交一次。见 :meth:`run` 的同类保护。
                           "status": (self.status if self.status in _PRESERVE_STATUS
                                      else STATE_PLANNED)})
        self._save_task()
        self._plan = slots
        return slots

    def _read_plan(self) -> dict | None:
        p = self.root / PLAN_FILE
        if not p.exists():
            return None
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            raise StageCorruptError(f"plan.json 无法解析：{type(exc).__name__}") from exc
        if not isinstance(data, dict) or not isinstance(data.get("batches"), list):
            raise StageCorruptError("plan.json 结构不正确")
        return data

    def _verify_plan_identity(self, plan: dict, digest: str, n_chunks: int,
                              n_batches: int) -> None:
        """计划文件的身份复核（切块配置 + 块数与块摘要）。"""
        checks: list[tuple[str, bool, str]] = [
            ("暂存格式版本", int(plan.get("schema_version") or 0) == STAGE_SCHEMA_VERSION,
             f"{plan.get('schema_version')} != {STAGE_SCHEMA_VERSION}"),
            ("切块器版本", plan.get("chunker_version") == self.identity.chunker_version,
             f"{plan.get('chunker_version')} != {self.identity.chunker_version}"),
            ("切块块长", int(plan.get("chunk_size") or 0) == int(self.identity.chunk_size),
             f"{plan.get('chunk_size')} != {self.identity.chunk_size}"),
            ("切块重叠", int(plan.get("overlap") or -1) == int(self.identity.overlap),
             f"{plan.get('overlap')} != {self.identity.overlap}"),
            ("块总数", int(plan.get("total_chunks") or 0) == n_chunks,
             f"{plan.get('total_chunks')} != {n_chunks}"),
            ("批次总数", int(plan.get("total_batches") or 0) == n_batches,
             f"{plan.get('total_batches')} != {n_batches}"),
            ("有序块摘要（顺序 + 内容）", plan.get("chunks_digest") == digest,
             f"{str(plan.get('chunks_digest'))[:12]}… != {digest[:12]}…"),
        ]
        bad = [f"{name}（{detail}）" for name, ok, detail in checks if not ok]
        if bad:
            raise StageIdentityError(
                "暂存计划与当前身份不匹配，拒绝续跑：" + "；".join(bad)
            )

    def verify_identity(self) -> dict:
        """**纯只读**身份核验（不切块、不写文件）。

        核验源文件 SHA256 / 大小、模型、维度、切块配置、暂存版本。
        返回 ``{"ok": bool, "problems": [...], "checks": {...}}``。
        """
        problems: list[str] = []
        checks: dict[str, Any] = {}

        # ---- 源文件 ----
        src = getattr(self, "_source_path", None)
        if src is None:
            problems.append("缺少源文件路径")
        else:
            sp = Path(src)
            if not sp.exists():
                problems.append(f"源文件不存在：{sp}")
            else:
                size = sp.stat().st_size
                checks["source_bytes"] = size
                if int(self.identity.source_bytes) and size != int(self.identity.source_bytes):
                    problems.append(
                        f"源文件大小变化（记录 {self.identity.source_bytes} / 实际 {size}）")
                actual = _sha256_file(sp)
                checks["source_sha256"] = actual
                if actual != self.identity.source_sha256:
                    problems.append(
                        f"源文件 SHA256 不符（记录 {self.identity.source_sha256[:12]}… / "
                        f"实际 {actual[:12]}…）")

        # ---- 模型与维度 ----
        checks["model"] = self.identity.model
        stored_model = str(self._data.get("model") or "")
        if stored_model and stored_model != self.identity.model:
            problems.append(f"模型 ID 不符（暂存 {stored_model} / 当前 {self.identity.model}）")
        stored_dim = int(self._data.get("dim") or 0)
        checks["dim"] = stored_dim
        if int(self.identity.dim) and stored_dim and int(self.identity.dim) != stored_dim:
            problems.append(f"向量维度不符（暂存 {stored_dim} / 当前 {self.identity.dim}）")

        # ---- 切块配置与暂存版本 ----
        checks["chunk_size"] = self.identity.chunk_size
        checks["overlap"] = self.identity.overlap
        checks["chunker_version"] = self.identity.chunker_version
        if int(self._data.get("schema_version") or 0) != STAGE_SCHEMA_VERSION:
            problems.append(f"暂存格式版本不符（{self._data.get('schema_version')} "
                            f"!= {STAGE_SCHEMA_VERSION}）")
        for key, want in (("chunk_size", self.identity.chunk_size),
                          ("overlap", self.identity.overlap),
                          ("chunker_version", self.identity.chunker_version)):
            got = self._data.get(key)
            if got is not None and str(got) != str(want):
                problems.append(f"切块配置不符：{key}（暂存 {got} / 当前 {want}）")

        return {"ok": not problems, "problems": problems, "checks": checks}

    # ------------------------------------------------------------ 批次读写

    def _batch_npy(self, batch_id: str) -> Path:
        return self.root / f"{batch_id}.npy"

    def _batch_json(self, batch_id: str) -> Path:
        return self.root / f"{batch_id}.json"

    def _read_batch_sidecar(self, batch_id: str) -> dict | None:
        p = self._batch_json(batch_id)
        if not p.exists():
            return None
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 - 损坏侧车按"缺失"处理
            return None

    def batch_ok(self, slot: BatchSlot) -> tuple[bool, str]:
        """判定某批是否**可用**（需同时通过存在性、形状、摘要三重检查）。

        判定顺序刻意是"先侧车、后向量"：侧车**在向量之后**写（见
        :meth:`_store_batch`），所以"侧车存在"就蕴含"向量已完整落盘"。
        """
        side = self._read_batch_sidecar(slot.batch_id)
        npy = self._batch_npy(slot.batch_id)
        if side is None or not npy.exists():
            return False, "缺少向量或侧车"
        if int(side.get("count") or -1) != slot.count:
            return False, f"条数不符（{side.get('count')} != {slot.count}）"
        if side.get("texts_sha256") != slot.texts_sha256:
            return False, "文本摘要不符"
        if side.get("first_chunk_id") != slot.first_chunk_id \
                or side.get("last_chunk_id") != slot.last_chunk_id:
            return False, "块身份范围不符"
        try:
            arr = np.load(npy)
        except Exception as exc:  # noqa: BLE001
            return False, f"向量无法读取（{type(exc).__name__}）"
        if arr.ndim != 2 or int(arr.shape[0]) != slot.count:
            return False, f"向量形状不符（{getattr(arr, 'shape', '?')}）"
        dim = int(self._data.get("dim") or 0)
        if dim and int(arr.shape[1]) != dim:
            return False, f"维度不符（{arr.shape[1]} != {dim}）"
        if side.get("vectors_sha256") != _sha256_array(arr):
            return False, "向量校验值不符（内容已损坏）"
        return True, "可用"

    def _store_batch(self, slot: BatchSlot, arr: np.ndarray, *,
                     estimated_tokens: int, prompt_tokens: int,
                     attempts: int, requests: int, wait_seconds: float) -> None:
        """把一批向量与校验信息落盘。

        **写序不可颠倒**：先 ``.npy``、后侧车。侧车是"该批可用"的唯一凭证，
        若先写侧车再写向量，中间断电会留下"侧车在、向量残缺"的状态 ——
        那正是最危险的一类（校验通过、数据是坏的）。
        """
        npy = self._batch_npy(slot.batch_id)
        tmp_npy = npy.with_name(npy.name + ".tmp")
        # 用文件对象而非路径：np.save 见路径不以 .npy 结尾会**自动追加** .npy，
        # 那样临时文件名就不是我们要 replace 的那个了（阶段五A 已踩过）。
        with open(tmp_npy, "wb") as fh:
            np.save(fh, np.asarray(arr, dtype=np.float32))
        os.replace(tmp_npy, npy)

        side = {
            "batch_id": slot.batch_id,
            "index": slot.index,
            "count": slot.count,
            "start": slot.start,
            "end": slot.end,
            "first_chunk_id": slot.first_chunk_id,
            "last_chunk_id": slot.last_chunk_id,
            "page_min": slot.page_min,
            "page_max": slot.page_max,
            "texts_sha256": slot.texts_sha256,
            "vectors_sha256": _sha256_array(np.asarray(arr, dtype=np.float32)),
            "dim": int(np.asarray(arr).shape[1]),
            "estimated_tokens": int(estimated_tokens),
            "prompt_tokens_actual": int(prompt_tokens),
            "attempts": int(attempts),
            "requests": int(requests),
            "wait_seconds": round(float(wait_seconds), 3),
            "source_sha256": self.identity.source_sha256,
            "model": self.identity.model,
            "chunker_version": self.identity.chunker_version,
            "saved_at": _now_iso(),
            "status": "ok",
        }
        self._write_json(self._batch_json(slot.batch_id).name, side)

    # ------------------------------------------------------------ 某批的嵌入

    def _embed_one_batch(self, slot: BatchSlot, texts: list[str]) -> tuple[np.ndarray, dict]:
        """逐批调用**生产**嵌入接口（``kb.embed_texts``）。

        每次只提交一批文本。**刻意不传任何关键字参数**（``batch_size`` 等），
        原因有两条：

        1. **兼容性**：``kb.embed_texts`` 被多套测试以单参数假实现替换
           （``fake_embed(texts)``）—— 传关键字会直接把这些既有隔离手段打坏。
        2. **无必要**：本模块的槽位本身来自 ``plan_batches(batch_size=...)``，
           每槽块数必然 ≤ 批大小，故 ``embed_texts`` 内部不会再切分，
           一次调用 = 一个槽位 = 一次 HTTP 请求（含受控重试）。

        附带好处：``total_wait``（默认 180 秒）是**每次调用**的累计上限。
        逐批调用让每批都有新鲜预算，而单批自身等待上限只有 70 秒 ——
        180 秒那道闸门再也不会因为"整次任务要等 39 分钟"而触发。
        限速窗口走 ``kb._shared_window``（进程内共享），逐批调用
        **不会**重置 TPM 记账，限速语义完整保留。
        """
        arr = kb.embed_texts(list(texts))
        last = getattr(embed_batch, "LAST_EMBED_RUN", None) or {}
        usage = getattr(kb, "LAST_EMBED_USAGE", None) or {}
        # 本批的尝试次数取自 ``LAST_EMBED_RUN`` 的**最后一条**批次记录
        # （本次调用只提交一批，故那条记录就是本批）。
        records = last.get("batches") or []
        attempts = 1
        if records and isinstance(records[-1], dict):
            attempts = max(1, int(records[-1].get("attempts") or 1))
        info = {
            # 估算值（刻意偏高，用于限速规划）与实际值（服务端 reported）分开记录。
            "estimated_tokens": int(sum(
                embed_batch.estimate_tokens(t) for t in texts)),
            "prompt_tokens_actual": int(usage.get("prompt_tokens") or 0),
            "attempts": int(attempts),
            "requests": int(last.get("requests") or 0),
            "wait_seconds": float(last.get("wait_seconds") or 0.0),
        }
        return np.asarray(arr), info

    # ------------------------------------------------------------ 主循环

    def claim(self, *, force: bool = False,
              stale_seconds: float = DEFAULT_TAKEOVER_SECONDS) -> tuple[bool, str]:
        """尝试成为任务的执行者（防止多个进程/会话重复嵌入同一任务）。

        判定依据是**进程存活**为主、**心跳新鲜度**为辅：

        - 持有者是本进程 → 允许（同一会话重入）；
        - 持有者进程**确认已死** → 允许接管（崩溃可恢复）；
        - 其余情况 → 拒绝：
          · 心跳新鲜且持有者存活/探活不确定 → 拒绝（正在干活）；
          · 心跳过期但持有者仍存活 → 拒绝（可能正在长等待）。

        **为什么心跳新鲜也要看进程存活（2026-11-20 修正）**：心跳只在
        "每批落盘后"与"批间间隔到时"刷新；进程被强杀（断电、关窗口、
        ``taskkill``）时，心跳会**冻结在死亡那一刻**，此后 ``stale_seconds``
        时间窗（默认 1 小时）内它看起来一直"很新鲜"。若只看心跳，崩溃后的
        续跑要等满 1 小时才被允许 —— 断点恢复实际上失效（2026-11-20 真实
        断点续跑验证时实测到：工作进程被强杀后心跳停在 28 秒前，新进程
        被判"另一个进程正在运行"而拒绝接管）。

        **保守方向没有改变**：只有"确认已死"（``OpenProcess`` 打不开句柄，
        或退出码非 STILL_ACTIVE）才接管；探活抛异常一律按"活着"处理。
        这样"进程真死了"必然可恢复，而"探活不确定"仍然拒绝 ——
        宁可让人多等或显式 ``force`` 接管，也不冒**静默重复扣费**的风险。
        """
        if force:
            self._data["owner_pid"] = os.getpid()
            self._touch_heartbeat()
            return True, "已强制接管"

        owner = int(self._data.get("owner_pid") or 0)
        hb = str(self._data.get("heartbeat_at") or "")
        if not owner or not hb:
            self._data["owner_pid"] = os.getpid()
            self._touch_heartbeat()
            return True, "任务无持有者，已接管"

        # ---- 持有者已死 → 无论心跳新旧都允许接管（崩溃可恢复）----
        # 放在心跳判断**之前**是有意的：崩溃残留的心跳可能"看起来很新鲜"。
        if owner != os.getpid() and not pid_alive(owner):
            self._data["owner_pid"] = os.getpid()
            self._data["takeover_at"] = _now_iso()
            self._data["takeover_from"] = owner
            self._touch_heartbeat()
            return True, f"持有者（PID {owner}）已不存在，已接管"

        age = self._heartbeat_age()
        if age is not None and age <= float(stale_seconds):
            if owner == os.getpid():
                self._touch_heartbeat()
                return True, "本进程已持有"
            return False, (f"另一个进程（PID {owner}）正在运行该任务"
                           f"（心跳 {int(age)} 秒前）")

        if pid_alive(owner) and owner != os.getpid():
            return False, (f"持有者进程（PID {owner}）仍存活，但心跳已过期 "
                           f"{int(age) if age is not None else -1} 秒，"
                           "可能正在长等待，暂不接管")

        self._data["owner_pid"] = os.getpid()
        self._data["takeover_at"] = _now_iso()
        self._data["takeover_from"] = owner
        self._touch_heartbeat()
        return True, f"持有者（PID {owner}）已不存在，已接管"

    def _heartbeat_age(self) -> float | None:
        hb = str(self._data.get("heartbeat_at") or "")
        if not hb:
            return None
        try:
            t = datetime.fromisoformat(hb)
        except ValueError:
            return None
        return max(0.0, (datetime.now(t.tzinfo) - t).total_seconds())

    def release(self, *, status: str | None = None) -> None:
        """交还持有权（清空 owner，**不删暂存**）。"""
        if status:
            self._data["status"] = status
        self._data["owner_pid"] = 0
        self._data["released_at"] = _now_iso()
        self._save_task()

    def run(self, *, on_batch: Callable[[dict], None] | None = None,
            should_stop: Callable[[], bool] | None = None,
            heartbeat: Callable[[], None] | None = None,
            force: bool = False,
            stale_seconds: float = DEFAULT_TAKEOVER_SECONDS) -> dict:
        """逐批嵌入直到全部完成（**可重复调用**，只补未完成的批次）。

        - ``on_batch(info)``：每批落盘后回调一次，便于外部刷新心跳/进度。
        - ``should_stop()``：返回 True 时在**下一批开始前**优雅停止
          （已完成批次照常留在暂存里，额度不浪费）。
        - ``heartbeat()``：外部心跳刷新（如 ``seed.heartbeat_lock``）。

        **已提交（``committed``）的任务是终态**：本方法直接返回汇总、不取持有权、
        不写 ``task.json``、不发任何请求 —— 因为正式索引里已经有这批块了，
        把它改回 ``staged`` 会让调用方以为还能再提交一次（见 :meth:`commit`）。

        返回汇总字典。**任何一批失败都抛异常**，已完成批次不受影响。
        """
        # ---- 已提交的任务：直接返回，不取持有权、不写盘、不发请求 ----
        # 正式索引里已经写进这批块了。此时若继续往下走，会把状态改回
        # running/staged（**状态说谎**），调用方据此就会认为还能再提交一次，
        # 进而把同一批块重复追加进索引。故这里必须最先拦下。
        if self.status == STATE_COMMITTED and not force:
            return self._summary(self.done_batches(), 0, stopped=False)

        ok, why = self.claim(force=force, stale_seconds=stale_seconds)
        if not ok:
            raise StageStateError(why)

        slots = self.ensure_plan()
        chunks = self._load_chunks()

        if self.status in BLOCKING and not force:
            raise StageStateError(
                f"任务状态为 {self.status}，需人工确认后才能继续（见 task.json）")

        # ---- 找到续跑点：**连续**可用前缀 ----
        start_at = 0
        for slot in slots:
            good, _ = self.batch_ok(slot)
            if not good:
                break
            start_at = slot.index + 1

        self._data["status"] = STATE_RUNNING
        self._data["done_batches"] = start_at
        self._save_task(heartbeat=True)

        reused = start_at
        did = 0
        last_hb = time.monotonic()
        interval = float(DEFAULT_HEARTBEAT_SECONDS)

        for slot in slots[start_at:]:
            if should_stop is not None and should_stop():
                self._data["stopped_at"] = _now_iso()
                self._data["status"] = STATE_FAILED
                self._data["error"] = "用户请求停止（已完成批次保留，可续跑）"
                self._save_task()
                return self._summary(reused, did, stopped=True)

            texts = [chunks[j].text for j in range(slot.start, slot.end)]
            arr, info = self._embed_one_batch(slot, texts)

            # ---- 防御式核对：本批行数必须与计划一致 ----
            if int(arr.shape[0]) != slot.count:
                self._data["status"] = STATE_FAILED
                self._data["error"] = (
                    f"{slot.batch_id} 返回向量数 {arr.shape[0]} 与计划 {slot.count} 不符")
                self._save_task()
                raise StageError(self._data["error"])

            # 维度：第一批定下来，此后必须一致
            dim = int(self._data.get("dim") or 0)
            if dim and int(arr.shape[1]) != dim:
                self._data["status"] = STATE_FAILED
                self._data["error"] = (
                    f"{slot.batch_id} 维度 {arr.shape[1]} 与已记录 {dim} 不符")
                self._save_task()
                raise StageError(self._data["error"])
            if not dim:
                self._data["dim"] = int(arr.shape[1])

            self._store_batch(
                slot, arr,
                estimated_tokens=info["estimated_tokens"],
                prompt_tokens=info["prompt_tokens_actual"],
                attempts=info["attempts"],
                requests=info["requests"],
                wait_seconds=info["wait_seconds"],
            )

            did += 1
            self._data["done_batches"] = slot.index + 1
            self._data["prompt_tokens_total"] = (
                self.prompt_tokens_total + int(info["prompt_tokens_actual"]))
            self._data["requests_total"] = (
                self.requests_total + int(info["requests"]))
            self._save_task()

            now = time.monotonic()
            if now - last_hb >= interval:
                self._touch_heartbeat()
                if heartbeat is not None:
                    try:
                        heartbeat()
                    except Exception:  # noqa: BLE001 - 外部心跳失败不影响嵌入
                        pass
                last_hb = now

            if on_batch is not None:
                try:
                    on_batch({
                        "batch_id": slot.batch_id,
                        "batch": slot.index + 1,
                        "total_batches": len(slots),
                        "chunks": slot.count,
                        "done_chunks": sum(s.count for s in slots[:slot.index + 1]),
                        "total_chunks": len(chunks),
                        "estimated_tokens": info["estimated_tokens"],
                        "prompt_tokens_actual": info["prompt_tokens_actual"],
                        "requests": info["requests"],
                        "wait_seconds": info["wait_seconds"],
                        "reused": False,
                    })
                except Exception:  # noqa: BLE001
                    pass

        if heartbeat is not None:
            try:
                heartbeat()
            except Exception:  # noqa: BLE001
                pass

        self._data["status"] = STATE_STAGED
        self._data["staged_at"] = _now_iso()
        self._data["error"] = ""
        self._data["done_batches"] = len(slots)
        self._save_task(heartbeat=True)
        return self._summary(reused, did, stopped=False)

    def _summary(self, reused: int, did: int, *, stopped: bool) -> dict:
        return {
            "seed_id": self.identity.seed_id,
            "status": self.status,
            "done_batches": self.done_batches(),
            "total_batches": self.total_batches,
            "reused_batches": int(reused),
            "embedded_batches": int(did),
            "stopped": bool(stopped),
            "prompt_tokens_total": self.prompt_tokens_total,
            "requests_total": self.requests_total,
            "root": str(self.root),
        }

    # ------------------------------------------------------------ 校验

    def verify(self) -> dict:
        """**完整**校验：身份 + 计划 + 逐批。返回结构化结果，**不抛异常**。"""
        out: dict = {"ok": False, "problems": [], "identity": {},
                     "done_batches": 0, "total_batches": 0,
                     "first_bad_batch": None}
        ident = self.verify_identity()
        out["identity"] = ident
        if not ident["ok"]:
            out["problems"].extend(ident["problems"])
            return out

        try:
            slots = self.ensure_plan()
        except StageError as exc:
            out["problems"].append(f"计划校验失败：{exc}")
            return out

        out["total_batches"] = len(slots)
        done = 0
        for slot in slots:
            good, why = self.batch_ok(slot)
            if not good:
                out["first_bad_batch"] = slot.batch_id
                out["problems"].append(f"{slot.batch_id}：{why}")
                break
            done = slot.index + 1
        out["done_batches"] = done
        out["ok"] = not out["problems"] and done == len(slots)
        if done != len(slots) and not out["problems"]:
            out["problems"].append(f"仅完成 {done}/{len(slots)} 批")
        return out

    # ------------------------------------------------------------ 提交

    def commit(self, *, force: bool = False, on_log: Callable[[str], None] | None = None,
               expected_baseline: dict | None = None) -> dict:
        """把暂存的全部向量**一次性**追加进正式索引。

        前置门禁（任一不满足即拒绝，且**不写任何文件**）：

        1. ``status == "staged"``（全部批次通过身份校验）；
        2. 完整校验通过（:meth:`verify`）；
        3. 正式索引仍与任务启动时的基线一致（防止"跑任务期间库被改了"）；
        4. 显式写前备份**且确认成功**（备份失败绝不写入）。

        返回 ``{"ok", "message", "backup", "vector_rows", "meta_rows",
        "fts_chunks", "fts_ok"}``。
        """
        def log(msg: str) -> None:
            if on_log is not None:
                try:
                    on_log(msg)
                except Exception:  # noqa: BLE001
                    pass

        if self.status == STATE_COMMITTED and not force:
            return {"ok": False, "message": "该任务已提交过（不重复写入）",
                    "backup": "", "vector_rows": 0, "meta_rows": 0,
                    "fts_chunks": -1, "fts_ok": False}
        if self.status != STATE_STAGED and not force:
            raise StageStateError(
                f"任务状态为 {self.status}，未达到 staged（全部批次就绪）之前不允许提交")

        report = self.verify()
        if not report["ok"]:
            raise StageCorruptError(
                "暂存校验未通过，拒绝提交：" + "；".join(report["problems"][:5]))

        slots = self.ensure_plan()
        chunks = self._load_chunks()

        # ---- 4. 基线校验：正式索引必须仍是任务启动时的样子 ----
        base = expected_baseline or self._data.get("target_index_before") or {}
        self._check_baseline(base)

        # ---- 5. 写前备份：**由 _commit_index 统一负责**（本函数不再自行备份）----
        #
        # 2026-11-20 收敛（原实现每提交一次留两份备份）：
        # ``_commit_index`` 是唯一的正式落盘入口，备份必须与写入紧挨着，
        # 中间不能隔着别的代码 —— 否则"备份成功、写入前"的窗口里数据可能
        # 已被改动，那份备份就不再对应被写的数据。故：
        #   · 备份发生地唯一 = ``kb._commit_index``（见 kb.LAST_COMMIT_BACKUP）；
        #   · 本函数只负责**读结果**并写进报告 / ``commit.json``；
        #   · **备份失败即拒写**这条安全机制仍由 ``_commit_index`` 保证
        #     （它抛 ``IndexWriteError``，被下面的 except 捕获后如实返回）。
        backup_name = ""
        diag_before = kb.inspect_index()
        if not diag_before["exists"]:
            log("正式索引尚不存在（首次入库），按设计跳过备份")

        self._data["status"] = STATE_COMMITTING
        self._data["commit_started_at"] = _now_iso()
        self._save_task()

        # ---- 6. 读暂存 → 按计划顺序拼接 ----
        parts = [np.load(self._batch_npy(s.batch_id)) for s in slots]
        raw = np.vstack(parts) if parts else np.zeros((0, 0), np.float32)
        if int(raw.shape[0]) != len(chunks):
            self._data["status"] = STATE_STAGED
            self._data["error"] = (
                f"暂存向量总数 {raw.shape[0]} 与块数 {len(chunks)} 不符")
            self._save_task()
            raise StageCorruptError(self._data["error"])
        log(f"暂存读取完成：{raw.shape[0]} 块 × {raw.shape[1]} 维")

        # ---- 7. 一次性落盘（复用 _commit_index，保护机制一条不少）----
        #
        # 调之前**显式清空** ``LAST_COMMIT_BACKUP``：该全局量由 ``_commit_index``
        # 填写，但它若在函数开头就抛错（或整段被替换），就来不及清空 ——
        # 那样本函数会读到**上一次提交**留下的陈旧备份名，把"别人那次提交前"
        # 的状态当成"本次提交前"来告诉用户。备份名是有语义的（对应哪一份基线），
        # 陈旧值会直接导致误判，故不依赖被调函数清理。
        kb.LAST_COMMIT_BACKUP = None
        try:
            total = kb._commit_index(
                chunks, raw, append=True,
                reason=f"embed_stage 提交：{self.identity.seed_id}",
            )
        except Exception as exc:  # noqa: BLE001 - 如实报错，暂存保留可重试
            self._data["status"] = STATE_STAGED
            self._data["error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
            self._data["commit_failed_at"] = _now_iso()
            self._save_task()
            log(f"提交失败：{self._data['error']}")
            name, hint = self._restore_hint(base)
            return {"ok": False, "message": self._data["error"],
                    "backup": name,
                    "vector_rows": 0, "meta_rows": 0,
                    "fts_chunks": -1, "fts_ok": False,
                    "restore_hint": hint}

        # ---- 8. 三方一致性核验（向量 / meta / 关键词索引）----
        # 用 kb.verify_triplet() 而不是自己读字段：字段名（fts_chunks）
        # 与判定口径两处调用方必须一致，否则会出现"一方成功、另一方不一致"。
        tri = kb.verify_triplet()
        backup_name = self._backup_name()
        fts_chunks = int(tri["fts_chunks"])
        fts_ok = bool(tri["ok"])
        self._write_json(COMMIT_FILE, {
            "committed_at": _now_iso(),
            "seed_id": self.identity.seed_id,
            "backup": backup_name,
            "baseline": base,
            "vector_rows": tri["vector_rows"],
            "meta_rows": tri["meta_rows"],
            "dim": tri["dim"],
            "fts_chunks": fts_chunks,
            "fts_ok": fts_ok,
            "triplet_message": tri["message"],
            "fts_last_sync": kb.LAST_FTS_SYNC,
            "staged_batches": len(slots),
        })
        self._data["status"] = STATE_COMMITTED
        self._data["committed_at"] = _now_iso()
        self._data["commit_backup"] = backup_name
        self._data["error"] = ""
        self._save_task()

        if not fts_ok:
            log(f"{tri['message']} —— 可用 kb.rebuild_fts() 从 meta 重建，无需重新嵌入")
        return {
            "ok": True,
            "message": f"已提交 {len(slots)} 批 / {len(chunks)} 块",
            "backup": backup_name,
            "vector_rows": tri["vector_rows"],
            "meta_rows": tri["meta_rows"],
            "dim": tri["dim"],
            "fts_chunks": fts_chunks,
            "fts_ok": fts_ok,
            "triplet_message": tri["message"],
            "total_from": int(total),
        }

    def _backup_name(self) -> str:
        """本次提交对应的备份目录名（**只读**，不自行备份）。

        **只认** :data:`kb.LAST_COMMIT_BACKUP` —— 即 ``_commit_index`` 本次
        真正执行的那次备份。取不到就返回空串，**不回退去拿盘上"最新一份"**。

        为什么不回退（2026-11-20 修正）：备份是有语义的，它对应"某一次写入
        之前的状态"。盘上最新那份可能是**别的任务**留下的，与本次基线无关；
        把它当作"本次的回退点"报给用户，会让人按提示 ``restore_index`` 之后
        **回退过头**，丢掉基线之后的全部数据 —— 比说"没有备份"危险得多。
        宁可如实说"本次没有可回退的备份"（见 :meth:`_restore_hint`）。

        唯一的例外（**仍限于这一次备份**）：2026-11-20 之前的旧 manifest 没有
        ``name`` 字段，此时按 ``created_at`` 到盘上**精确匹配同名时间戳**；
        匹配不到仍返回空串，绝不退化为"拿最新一份"。
        """
        m = kb.LAST_COMMIT_BACKUP
        if not isinstance(m, dict):
            return ""
        name = str(m.get("name") or "")
        if name:
            return name
        # ---- 兼容旧 manifest（无 name）：按 created_at 精确反查目录名 ----
        stamp = str(m.get("created_at") or "")
        if not stamp:
            return ""
        try:
            for it in kb.list_backups():
                if str(it.get("created_at") or "") == stamp:
                    return str(it.get("name") or "")
        except Exception:  # noqa: BLE001
            pass
        return ""

    def _restore_hint(self, base: dict | None = None) -> tuple[str, str]:
        """提交失败后给出**诚实且可执行**的处置提示。返回 ``(备份名, 提示文案)``。

        三种情形分开说，不含糊：

        1. **本次确有备份** → 给出 ``kb.restore_index(...)`` 的具体路径；
        2. **本次无备份，但正式索引仍与基线一致** → 说明"数据没被写坏，无需
           恢复"，并指出暂存仍在、可直接重试（这是首次入库 / 基线本身就没有
           备份时的常见情形，此时说"首次入库"以外的模糊话反而让人以为坏了）；
        3. **本次无备份，且索引已偏离基线** → 如实说明无自动回退手段，提示用
           ``inspect_index`` / ``repair_index`` 人工确认，**不瞎指一份备份**。
        """
        name = self._backup_name()
        if name:
            return name, (f"可用 kb.restore_index('{name}') 回到提交前状态")

        diag = kb.inspect_index()
        drift = ""
        if base:
            want_v = int(base.get("vector_rows") or 0)
            want_m = int(base.get("meta_rows") or 0)
            got_v = int(diag.get("vector_rows") or 0)
            got_m = int(diag.get("meta_rows") or 0)
            if bool(base.get("existed")) != bool(diag.get("exists")) \
                    or want_v != got_v or want_m != got_m:
                drift = (f"正式索引已偏离提交前基线（{want_v}/{want_m} → "
                         f"{got_v}/{got_m}）")

        if not drift:
            return "", ("本次提交未产生备份，且正式索引仍与提交前一致"
                        "（数据完好，无需恢复）。暂存批次保留，可直接重试提交；"
                        "如需人工核对可调用 kb.inspect_index()")
        return "", (f"本次提交未产生备份，但{drift}，无自动回退点。"
                    "请先 kb.inspect_index() 确认现状，"
                    "必要时用 kb.repair_index() 修复后再重试")

    def _check_baseline(self, base: dict) -> None:
        """基线校验：正式索引必须仍是任务启动时的形态。"""
        diag = kb.inspect_index()
        if not base:
            return
        if bool(base.get("existed")):
            if not diag["exists"]:
                raise StageBaselineError(
                    "任务启动时正式索引存在，现在却不存在 —— 拒绝提交")
            if (int(diag["vector_rows"]) != int(base.get("vector_rows") or 0)
                    or int(diag["meta_rows"]) != int(base.get("meta_rows") or 0)):
                raise StageBaselineError(
                    f"正式索引已被改动（基线 {base.get('vector_rows')}/"
                    f"{base.get('meta_rows')} → 现 {diag['vector_rows']}/"
                    f"{diag['meta_rows']}），拒绝提交以免叠加出废索引。"
                    "请先确认这次改动，再重新计划任务。")
            if int(base.get("dim") or 0) and int(diag["dim"]) != int(base["dim"]):
                raise StageBaselineError(
                    f"正式索引维度已变化（{base.get('dim')} → {diag['dim']}），拒绝提交")
        else:
            if diag["exists"]:
                raise StageBaselineError(
                    "任务启动时正式索引为空，现在却已存在 —— 拒绝提交")

    # ------------------------------------------------------------ 清理

    def reset(self) -> int:
        """删除暂存目录（**仅暂存**，绝不触碰正式索引）。返回删除的文件数。"""
        n = 0
        if self.root.exists():
            for p in sorted(self.root.rglob("*"), reverse=True):
                try:
                    if p.is_file():
                        p.unlink()
                        n += 1
                    elif p.is_dir():
                        p.rmdir()
                except OSError:
                    pass
            try:
                self.root.rmdir()
            except OSError:
                pass
        self._chunks = None
        self._plan = None
        return n

    def drop_batches_from(self, index: int) -> int:
        """删除从 ``index`` 起的暂存批次（用于"身份不符后重跑尾段"）。"""
        n = 0
        for p in sorted(self.root.glob(f"{BATCH_PREFIX}*")):
            stem = p.name.split(".")[0]
            try:
                num = int(stem[len(BATCH_PREFIX):])
            except ValueError:
                continue
            if num >= int(index):
                try:
                    p.unlink()
                    n += 1
                except OSError:
                    pass
        if n:
            self._data["done_batches"] = int(index)
            self._data["status"] = STATE_FAILED
            self._data["error"] = f"已删除从 {index} 起的暂存批次，需重跑"
            self._save_task()
        return n


# ---------------------------------------------------------------- 入口


def staging_dir_for(identity: TaskIdentity) -> Path:
    """该身份对应的暂存目录（**动态**跟随 ``kb.INDEX_DIR``）。"""
    return kb.staging_root() / identity.key()


def build_identity(seed_id: str, source_path: str | Path, *,
                   model: str | None = None,
                   dim: int | None = None,
                   chunk_size: int | None = None,
                   overlap: int | None = None,
                   batch_size: int | None = None,
                   token_budget: int | None = None) -> TaskIdentity:
    """由源文件与当前配置构造身份（会读文件算 SHA256，不切块、不调 API）。"""
    src = Path(source_path)
    if not src.exists():
        raise StageIdentityError(f"源文件不存在：{src}")
    cfg = kb.embed_settings()
    return TaskIdentity(
        seed_id=str(seed_id),
        source_sha256=_sha256_file(src),
        source_name=src.name,
        source_bytes=src.stat().st_size,
        model=str(model or current_model()),
        dim=int(dim or 0),
        chunk_size=int(chunk_size if chunk_size is not None else kb.DEFAULT_CHUNK_SIZE),
        overlap=int(overlap if overlap is not None else kb.DEFAULT_CHUNK_OVERLAP),
        chunker_version=CHUNKER_VERSION,
        batch_size=int(batch_size if batch_size is not None else cfg["batch_size"]),
        token_budget=int(token_budget if token_budget is not None else cfg["tpm_budget"]),
    )


def open_task(seed_id: str, source_path: str | Path, *,
              model: str | None = None,
              dim: int | None = None,
              chunk_size: int | None = None,
              overlap: int | None = None,
              batch_size: int | None = None,
              token_budget: int | None = None,
              baseline: dict | None = None) -> StageTask:
    """打开（或新建）一个可恢复的嵌入任务。

    已存在同身份的暂存目录 → **续跑**（不会重新嵌入已完成的批次）；
    不存在 → 新建（记录当前正式索引形态作为 ``target_index_before`` 基线）。

    身份不符（换模型/换切块参数/换源文件）会落到**另一个** ``task_key``
    目录上，因此不可能误用旧暂存 —— 这是"目录名即身份"带来的免费保护。
    """
    identity = build_identity(
        seed_id, source_path, model=model, dim=dim, chunk_size=chunk_size,
        overlap=overlap, batch_size=batch_size, token_budget=token_budget)
    root = staging_dir_for(identity)
    fresh = not (root / TASK_FILE).exists()

    if fresh:
        diag = kb.inspect_index()
        data = {
            "schema_version": STAGE_SCHEMA_VERSION,
            "created_at": _now_iso(),
            "status": STATE_PLANNED,
            "seed_id": identity.seed_id,
            "model": identity.model,
            "dim": int(dim or 0),
            "chunk_size": identity.chunk_size,
            "overlap": identity.overlap,
            "chunker_version": identity.chunker_version,
            "batch_size": identity.batch_size,
            "token_budget": identity.token_budget,
            "total_chunks": 0,
            "total_batches": 0,
            "done_batches": 0,
            "prompt_tokens_total": 0,
            "requests_total": 0,
            "owner_pid": 0,
            "heartbeat_at": "",
            "error": "",
            # ---- 提交基线：**任务启动时**的正式索引形态 ----
            "target_index_before": {
                "existed": bool(diag["exists"]),
                "vector_rows": int(diag["vector_rows"]),
                "meta_rows": int(diag["meta_rows"]),
                "dim": int(diag["dim"]),
            },
        }
    else:
        try:
            data = json.loads((root / TASK_FILE).read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            raise StageCorruptError(
                f"task.json 无法解析（{type(exc).__name__}）：{root}") from exc
        if not isinstance(data, dict):
            raise StageCorruptError("task.json 结构不正确")
        data.setdefault("target_index_before", {})

    task = StageTask(identity, root, data, fresh=fresh)
    # 源文件绝对路径**不进 task.json**（换机器会失效），只放实例上。
    task._source_path = str(Path(source_path))
    if not fresh:
        ident = task.verify_identity()
        if not ident["ok"]:
            data["status"] = STATE_CORRUPT
            task._save_task()
            raise StageIdentityError(
                "暂存身份校验不通过，拒绝使用该暂存（可从断点重跑）："
                + "；".join(ident["problems"]))
    return task


def list_tasks() -> list[dict]:
    """列出全部暂存任务（只读，供诊断/后续界面使用）。"""
    root = kb.staging_root()
    if not root.exists():
        return []
    out: list[dict] = []
    for d in sorted([p for p in root.iterdir() if p.is_dir()],
                    key=lambda p: p.name, reverse=True):
        tf = d / TASK_FILE
        info = {"task_key": d.name, "path": str(d), "valid": False}
        try:
            m = json.loads(tf.read_text(encoding="utf-8"))
            info.update({
                "seed_id": m.get("seed_id", ""),
                "status": m.get("status", ""),
                "total_chunks": m.get("total_chunks", 0),
                "total_batches": m.get("total_batches", 0),
                "done_batches": m.get("done_batches", 0),
                "created_at": m.get("created_at", ""),
                "heartbeat_at": m.get("heartbeat_at", ""),
                "owner_pid": m.get("owner_pid", 0),
                "error": m.get("error", ""),
            })
            info["valid"] = True
        except Exception:  # noqa: BLE001 - 损坏的暂存如实标 invalid
            pass
        out.append(info)
    return out


def probe_task(seed_id: str, source_path: str | Path, *,
               model: str | None = None) -> dict | None:
    """**只读**探测该资料是否已有暂存任务（**绝不创建目录、绝不写文件**）。

    供 :func:`app.seed.import_one` 在"上次提交成功但种子状态没写进去"时
    做补记判断。与 :func:`open_task` 的关键区别：``open_task`` 在身份不符时
    会落到**另一个** task_key 目录并**新建**它（正常功能，但探测不该有副作用）。

    返回 ``{"task_key", "root", "status", "committed_at", "total_chunks",
    "total_batches", "done_batches", "prompt_tokens_total", "requests_total",
    "target_index_before", "error"}``；无任务时返回 ``None``。
    身份计算会读源文件（算 SHA256），不改任何状态。
    """
    try:
        identity = build_identity(seed_id, source_path, model=model)
    except Exception:  # noqa: BLE001 - 源文件不存在等 → 视为无任务
        return None
    root = staging_dir_for(identity)
    tf = root / TASK_FILE
    if not tf.exists():
        return None
    try:
        data = json.loads(tf.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - 损坏的 task.json 由 open_task 负责报错
        return None
    if not isinstance(data, dict):
        return None
    return {
        "task_key": root.name,
        "root": str(root),
        "status": str(data.get("status") or ""),
        "committed_at": str(data.get("committed_at") or ""),
        "total_chunks": int(data.get("total_chunks") or 0),
        "total_batches": int(data.get("total_batches") or 0),
        "done_batches": int(data.get("done_batches") or 0),
        "prompt_tokens_total": int(data.get("prompt_tokens_total") or 0),
        "requests_total": int(data.get("requests_total") or 0),
        "target_index_before": data.get("target_index_before") or {},
        "error": str(data.get("error") or ""),
    }


def discard_task(seed_id: str, source_path: str | Path, *,
                 model: str | None = None) -> int:
    """**删除**该身份对应的暂存目录（仅暂存）。返回删除的文件数。

    用于"暂存说已提交、但正式索引里其实找不到这份资料"的情形
    （例如用户从备份回退过索引）：此时旧暂存已不可信，必须丢弃后重新嵌入，
    否则 :meth:`StageTask.run` 会因"已提交"而拒绝干活。
    """
    try:
        identity = build_identity(seed_id, source_path, model=model)
    except Exception:  # noqa: BLE001
        return 0
    return cleanup_task(staging_dir_for(identity))


def cleanup_task(path: str | Path) -> int:
    """删除某个暂存目录（**仅暂存**）。"""
    root = Path(path)
    n = 0
    if root.exists():
        for p in sorted(root.rglob("*"), reverse=True):
            try:
                if p.is_file():
                    p.unlink()
                    n += 1
                elif p.is_dir():
                    p.rmdir()
            except OSError:
                pass
        try:
            root.rmdir()
        except OSError:
            pass
    return n
