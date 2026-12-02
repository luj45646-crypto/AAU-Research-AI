# -*- coding: utf-8 -*-
"""种子知识库初始化（阶段五A）。

目标：让 AAU Research AI **开箱即用**——首次启动即有可用知识库。

职责边界（与既有模块严格分开）
------------------------------
本模块**不重新开发知识库**，只做"把种子资料送进既有管道"这一件事：

- 切块 / 向量化 / 写入向量索引  → 复用 :func:`app.kb.chunk_pdf` / ``build_index``
- 关键词索引同步                → 由 ``build_index`` 内部同步（复用 ``app.kb_fts``）
- 检索                          → 完全不动（``hybrid_search`` 等原样使用）

本模块新增的东西**只有三样**：
1. 读 ``seed/manifest.json``（静态资料身份）；
2. 读写 ``seed_state.json``（**动态导入状态**，落在用户数据目录）；
3. 许可门禁 + 额度预估 + 逐文件导入的编排。

两条铁律（违反即出问题）
------------------------
1. **许可门禁**：只有 ``verification.status == "verified"`` 的资料可进入导入。
   ``pending_pdf_notice`` / ``pending`` 一律拦截——**不得"尝试导入看看"**，
   也不得因为资料数量不足而放宽。
2. **身份用 ``seed_id``**：manifest 与 seed_state 之间、以及本次导入与下次启动
   之间的关联，全部经 ``seed_id``。**不以文件名为身份**——同名不同内容会互相
   覆盖状态，且日后改了 doc_id 生成方式状态就会对不上。

数据安全约定
------------
- ``seed_state.json`` 落在 ``config.data_dir()``（用户目录），**不进版本控制**；
- 写入采用"临时文件 + 原子替换"，进程中断不会留下半截 JSON；
- 索引写入沿用 ``build_index(append=True)``：**它是两步落盘的非原子操作**
  （先写 ``vectors.npy`` 再写 ``meta.json``），中断会留下"向量多、meta 少"的
  中间态。故每份资料导入前先写 ``importing`` 标记，正常结束才改写为 ``ok``；
  若下次启动看到残留的 ``importing``，如实提示"上次导入未完成"而非当作成功。
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import config

# ---------------------------------------------------------------- 常量与路径

#: manifest 里"可以进入导入流程"的许可状态。**其余一律拦截。**
IMPORTABLE_STATUS = "verified"

#: 需要人工核对 PDF 内页 Notice 的状态（明确显示等待核查）。
STATUS_PENDING_PDF_NOTICE = "pending_pdf_notice"
#: 无任何许可依据。
STATUS_PENDING = "pending"
#: **许可允许再分发，但按用户指令移除、不再收集**（2026-11-22 新增）。
#:
#: 与 :data:`STATUS_PENDING` / :data:`STATUS_PENDING_PDF_NOTICE` 的本质区别：
#: 那两个是「**许可还没定**」，本状态是「**许可早就定了、而且是通过的**，
#: 只是用户明确不要它了」。门禁效果相同（都在可导入范围之外），但
#: **被拦截的原因完全不同** —— 混在一起报告会让用户以为资料有版权问题，
#: 而事实恰恰相反。故必须单列，不得折叠进 pending 或 rejected。
STATUS_REMOVED_BY_USER = "removed_by_user"

#: seed_state 的单条状态机。
STATE_PENDING = "pending"
STATE_IMPORTING = "importing"
STATE_OK = "ok"
STATE_FAILED = "failed"
STATE_SKIPPED = "skipped"
#: **曾成功导入、后按用户指令从知识库移除**（2026-11-22 新增）。
#:
#: 为什么不能直接删掉整条记录：那会让状态退回 :data:`STATE_PENDING`（"尚未导入"），
#: 与事实（"导过、后来删了"）不符。为什么也不能继续留 :data:`STATE_OK`：
#: 那些块**已经不在索引里**，留 ``ok`` 会让 :func:`verify_indexes` 拿它去和
#: 真实索引比对，产出"三方不一致"的**假警**。
#: 故保留记录（历史 chunks/doc_id 仍在，可追溯）但换成不声称"当前有效"的状态。
STATE_REMOVED = "removed"

#: 本项目默认的嵌入模型名（仅用于状态记录与换模型后的可追溯性）。
DEFAULT_EMBEDDING_MODEL = "BAAI/bge-m3"


def _now() -> str:
    """本地时区的 ISO 8601 时间串（秒级）。"""
    return datetime.now().astimezone().replace(microsecond=0).isoformat()


def seed_dir() -> Path:
    """种子目录（项目内 ``seed/``，随版本控制分发）。"""
    return config.project_root() / "seed"


def manifest_file() -> Path:
    return seed_dir() / "manifest.json"


def files_dir() -> Path:
    """种子资料正文目录（**不随版本控制**，首次初始化时下载/放置于此）。"""
    return seed_dir() / "files"


def state_file() -> Path:
    """导入状态文件，落在**用户数据目录**，不进版本控制。"""
    return config.data_dir() / "seed_state.json"


# ---------------------------------------------------------------- 清单读取


@dataclass
class SeedEntry:
    """manifest 中的一条候选资料（静态信息）+ 运行时判定结果。"""

    seed_id: str
    category: str
    title: str
    filename_planned: str
    download_url: str
    license_name: str
    verify_status: str
    pages: int | None = None
    license_raw: dict = field(default_factory=dict)
    raw: dict = field(default_factory=dict)

    @property
    def importable(self) -> bool:
        """许可状态是否允许进入导入流程。"""
        return self.verify_status == IMPORTABLE_STATUS

    @property
    def blocked_reason(self) -> str:
        """被门禁拦截的原因（可导入时为空串）。"""
        if self.importable:
            return ""
        if self.verify_status == STATUS_PENDING_PDF_NOTICE:
            return "许可待核对：需下载后核对 PDF 内页 Notice（含第三方素材例外）"
        if self.verify_status == STATUS_PENDING:
            return "许可待核实：尚无任何可依据的许可信息"
        if self.verify_status == STATUS_REMOVED_BY_USER:
            # 刻意**不**写成"许可状态为 xxx" —— 那会让人以为资料有版权问题，
            # 而本状态的前提恰恰是"许可已核实为允许再分发，只是用户不要了"。
            return "已按用户指令移除（许可本身允许再分发，非许可问题），不再收集"
        return f"许可状态为 {self.verify_status}，不在可导入范围"


def load_manifest(path: str | Path | None = None) -> dict:
    """读取 ``seed/manifest.json``；不存在或损坏时抛 ``FileNotFoundError``。

    刻意**不吞异常**：清单读不到时若返回空结构，界面会显示"没有种子资料"，
    而真实情况是"清单文件丢了"——两件事的处置不同（前者正常，后者要修）。
    """
    p = Path(path) if path else manifest_file()
    if not p.exists():
        raise FileNotFoundError(f"种子清单不存在：{p}")
    return json.loads(p.read_text(encoding="utf-8"))


def manifest_digest(path: str | Path | None = None) -> str:
    """manifest 文件的 sha256（用于检测"清单改了但状态没跟上"）。"""
    p = Path(path) if path else manifest_file()
    if not p.exists():
        return ""
    return hashlib.sha256(p.read_bytes()).hexdigest()


def load_entries(path: str | Path | None = None) -> list[SeedEntry]:
    """把 manifest 的 entries 解析成 :class:`SeedEntry` 列表。"""
    data = load_manifest(path)
    out: list[SeedEntry] = []
    for e in data.get("entries", []):
        lic = e.get("license") or {}
        ver = e.get("verification") or {}
        _pages = e.get("pages")
        out.append(SeedEntry(
            seed_id=str(e.get("seed_id") or ""),
            category=str(e.get("category") or ""),
            title=str(e.get("title") or ""),
            filename_planned=str(e.get("filename_planned") or ""),
            download_url=str(e.get("download_url") or ""),
            license_name=str(lic.get("name") or ""),
            verify_status=str(ver.get("status") or ""),
            # 缺正文时用它折算块数；清单没登记就是 None（如实，不编造）
            pages=int(_pages) if isinstance(_pages, int) and _pages > 0 else None,
            license_raw=lic,
            raw=e,
        ))
    return out


# ---------------------------------------------------------------- 状态读写


def load_state(path: str | Path | None = None) -> dict:
    """读取 ``seed_state.json``。不存在时返回**空壳结构**（首次运行的正常情形）。

    与 :func:`load_manifest` 的处理刻意不同：清单是随程序分发的**输入**，
    缺了是异常；状态是本机产生的**输出**，首次运行本就没有，属正常。
    """
    p = Path(path) if path else state_file()
    if not p.exists():
        return {"schema_version": 1, "entries": {}}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        # 状态文件损坏时**不静默丢弃**：返回空壳并在 caller 侧据 mtime 提示。
        return {"schema_version": 1, "entries": {}, "_corrupt": True}
    if not isinstance(data.get("entries"), dict):
        data["entries"] = {}
    return data


def save_state(state: dict, path: str | Path | None = None) -> Path:
    """原子写回 ``seed_state.json``（临时文件 + ``os.replace``）。

    为什么必须原子写：本文件是幂等判断的唯一依据。若写到一半断电，
    下次启动会读到半截 JSON，轻则"以为没导入过"而重复消耗嵌入额度，
    重则解析失败。``os.replace`` 在同盘下是原子操作，可规避该风险。
    """
    p = Path(path) if path else state_file()
    p.parent.mkdir(parents=True, exist_ok=True)
    state["updated_at"] = _now()
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, p)
    return p


def entry_state(state: dict, seed_id: str) -> dict:
    """取某条资料的导入状态（不存在时返回一个 in-memory 的初始记录）。"""
    return (state.get("entries") or {}).get(seed_id) or {
        "seed_id": seed_id,
        "status": STATE_PENDING,
        "content_sha256": "",
        "chunks": 0,
        "vector_chunks": 0,
        "keyword_chunks": 0,
        "doc_id": "",
        "attempts": 0,
        "last_attempt_at": "",
        "imported_at": "",
        "embedding_model": "",
        "error": "",
        "notes": "",
    }


def is_done(state: dict, seed_id: str) -> bool:
    """该资料是否已成功导入（幂等判断的核心）。"""
    return entry_state(state, seed_id).get("status") == STATE_OK


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def file_sha256(path: str | Path) -> str:
    """文件内容指纹（标准库 hashlib，零依赖零费用）。

    这是阶段 5B 的前置：5B 要用它区分"内容指纹 / doc_id / chunk_id"三者。
    此处先落位在实际状态里（manifest 只声明方案、不存值）。
    """
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


# ---------------------------------------------------------------- 现状盘点


@dataclass
class SeedItem:
    """一条资料的**运行时全景**：清单 + 文件 + 状态 + 门禁判定。"""

    seed: SeedEntry
    file_path: Path | None
    state: dict

    @property
    def seed_id(self) -> str:
        return self.seed.seed_id

    @property
    def has_file(self) -> bool:
        return self.file_path is not None and self.file_path.exists()

    @property
    def status(self) -> str:
        return str(self.state.get("status") or STATE_PENDING)

    @property
    def imported(self) -> bool:
        return self.status == STATE_OK

    @property
    def importable(self) -> bool:
        """**门禁**：许可通过 且 文件存在 且 尚未导入。"""
        return self.seed.importable and self.has_file and not self.imported

    @property
    def pending_pdf_notice(self) -> bool:
        return self.seed.verify_status == STATUS_PENDING_PDF_NOTICE

    def block_reason(self) -> str:
        """为什么这份资料此刻不能导入（可导入时为空串）。"""
        if self.imported:
            return "已导入"
        if not self.seed.importable:
            return self.seed.blocked_reason
        if not self.has_file:
            return "正文尚未下载（文件不在 seed/files/ 中）"
        return ""


def resolve_file(seed: SeedEntry) -> Path | None:
    """定位该资料的正文文件。

    查找顺序：``filename_planned`` → 目录内同 ``seed_id`` 前缀的文件。
    **不按"文件名相同就是同一份"来判断身份**——这里只用于*找文件*，
    身份始终是 ``seed_id``；找不到就如实返回 None。
    """
    d = files_dir()
    if not d.exists():
        return None
    if seed.filename_planned:
        p = d / seed.filename_planned
        if p.exists():
            return p
    # 兜底：按 seed_id 前缀找（便于用户手动放置时改名）
    for p in sorted(d.glob(f"{seed.seed_id}*")):
        if p.is_file():
            return p
    return None


def plan(state: dict | None = None) -> dict:
    """盘点种子资料的当前局面（**纯只读，不下载、不导入、不调嵌入**）。

    返回结构供界面直接渲染，字段：
    - ``items``：全部资料（含被拦截的）
    - ``importable`` / ``blocked_by_license`` / ``missing_file`` / ``already``
    - ``estimate``：额度预估（见 :func:`estimate_quota`）
    """
    st = state if state is not None else load_state()
    items: list[SeedItem] = []
    for s in load_entries():
        items.append(SeedItem(seed=s, file_path=resolve_file(s), state=entry_state(st, s.seed_id)))

    cls = classify_work(st, items)
    return {
        "items": items,
        "total": len(items),
        "importable": cls["to_import"],
        "blocked_by_license": cls["blocked"],
        # 缺文件但**可下载**的（初始化会自动补下）与**无来源**的分开列，
        # 避免把"下不到"的资料也算进"点一下就会自动搞定"的期待里。
        "missing_file": cls["to_download"] + cls["no_source"],
        "to_download": cls["to_download"],
        "no_source": cls["no_source"],
        "already": cls["done"],
        "failed": [i for i in items
                   if i.status == STATE_FAILED and i.seed.importable and i.has_file],
        "stale_importing": [i for i in items if i.status == STATE_IMPORTING],
        "estimate": estimate_quota(st, items),
    }


# ---------------------------------------------------------------- 额度预估

#: **兜底**粗估口径：只在无法本地精确切块时才用（见 :func:`estimate_chunks`）。
#: 按平均每块 700 字、每页约 3000 字估算，**只给量级概念**。
#: 实测该口径对真实教材误差可达 3~7 倍（见下），故不再是首选路径。
_CHARS_PER_PAGE = 3000
_CHUNK_SIZE = 700

#: 本地精确切块的进程内缓存：``(绝对路径, mtime_ns, size, chunk_size, overlap)``
#: → 块数。界面每次 rerun 都会调预估，缓存避免对同一份 847 页教材反复切块。
#: 文件一变（mtime/size 变化）key 就变，不会返回过期结果。
_CHUNK_COUNT_CACHE: dict = {}
_CHUNK_COUNT_CACHE_MAX = 64


def _exact_chunk_count(path: Path, chunk_size: int, overlap: int) -> int | None:
    """用**生产切块器**在本地算一次真实块数；不可行时返回 ``None``（交由粗估兜底）。

    零 API、零费用、纯本地；847 页教材约 1 秒（:mod:`app.kb` 惰性导入，
    与 :func:`_staged_import` 用的是同一个切块函数与同一组默认参数，
    因此预估块数与真正入库的块数**逐块一致**）。
    """
    try:
        st = path.stat()
    except OSError:
        return None
    if not path.is_file():
        return None
    key = (str(path.resolve()), st.st_mtime_ns, st.st_size, chunk_size, overlap)
    cached = _CHUNK_COUNT_CACHE.get(key)
    if cached is not None:
        return cached

    try:
        from app import kb as _kb
    except Exception:  # noqa: BLE001 - 无 kb 依赖时回退粗估
        return None
    suffix = path.suffix.lower()
    try:
        if suffix == ".pdf":
            chunks = _kb.chunk_pdf(path, chunk_size, overlap)
        elif suffix in (".txt", ".md", ".markdown"):
            chunks = _kb.chunk_text_file(path, chunk_size, overlap)
        else:
            return None
    except Exception:  # noqa: BLE001 - 损坏/扫描版：回退粗估，不编造数字
        return None

    # 与 seed.import_one 的口径一致：空白块不进索引。
    n = len([c for c in chunks if (str(getattr(c, "text", "") or "")).strip()])
    if len(_CHUNK_COUNT_CACHE) >= _CHUNK_COUNT_CACHE_MAX:
        _CHUNK_COUNT_CACHE.clear()
    _CHUNK_COUNT_CACHE[key] = n
    return n


def _estimate_chunks_detail(path: Path, chunk_size: int,
                            overlap: int) -> tuple[int, bool]:
    """返回 ``(块数, 是否精确)``。

    ``是否精确`` 决定调用方在 ``chunks_basis`` 里怎么向用户交代 ——
    "与真实入库一致"和"仅量级参考"是两种可信度，不能混为一谈。
    """
    exact = _exact_chunk_count(path, chunk_size, overlap)
    if exact is not None:
        return exact, True
    return estimate_chunks(path, chunk_size=chunk_size, overlap=overlap), False


def _chunks_basis_text(exact_files: int, rough_files: int,
                       unknown_files: int, total_files: int) -> str:
    """拼出块数口径说明（**如实区分精确 / 粗估 / 未知**）。

    三档可信度必须分开表述，不能一律说"估计"：
    - 有正文 → 生产切块器精确计数，与真实入库块数一致；
    - 有正文但切不了（损坏 / 扫描版）→ 按大小粗估；
    - 无正文 → 按清单登记页数粗估；连页数都没有 → 如实说"无法估算"。
    """
    parts: list[str] = []
    if exact_files:
        parts.append(f"其中 {exact_files} 份已有正文，用生产切块器"
                     "精确计数（与真实入库块数一致）")
    if rough_files:
        parts.append(f"{rough_files} 份有正文但无法切块，仅按文件大小粗估")
    if unknown_files:
        parts.append(f"其中 {unknown_files} 份清单未登记页数，块数无法估算")
    # 其余（无正文但有登记页数）走的折算路径
    accounted = exact_files + rough_files + unknown_files
    if total_files > accounted:
        parts.append(f"{total_files - accounted} 份缺正文，按清单登记页数折算（粗估）")
    if not parts:
        return "无待导入资料"
    return "；".join(parts)


def estimate_chunks(path: Path, *, chunk_size: int | None = None,
                    overlap: int | None = None) -> int:
    """估计文件的文本块数（**不调用嵌入、不联网**）。

    **优先本地精确切块**：正文就在本地时，直接用生产切块器算一次真实块数
    （见 :func:`_exact_chunk_count`）—— 零成本，且与真正入库的块数一致。

    **为什么不再"按文件大小折算"（2026-11-20 修）**：旧口径用 ``size / 90KB``
    反推页数、再按 3000 字/页折算，对真实教材误差极大：

    ============  =========  =========  =========  ==========
    资料           文件大小    旧估页数    旧估块数    实际块数
    ============  =========  =========  =========  ==========
    seed-mat-001    0.62 MB       7 页       30 块     **212**
    seed-mat-002    2.36 MB      27 页      115 块     **193**
    seed-exp-001   22.41 MB     255 页     1092 块    **3201**
    ============  =========  =========  =========  ==========

    exp-001 被低估近 3 倍、mat-001 被低估 7 倍：用户会据此以为"预计十几分钟、
    上千块"，实际却要跑 **39 分钟 / 3201 块**（限速所致）。这直接误导任务
    计划与额度判断，故改为优先精确。

    拿不到真实文本时（无 :mod:`app.kb`、文件损坏、扫描版）**回退**旧的
    按大小粗估 —— 回退是"有话说在先"，由 :func:`estimate_quota` 标注为粗估。
    """
    cs = int(chunk_size if chunk_size is not None else _CHUNK_SIZE)
    ov = int(overlap if overlap is not None else 80)
    exact = _exact_chunk_count(path, cs, ov)
    if exact is not None:
        return exact

    # ---- 兜底：按文件大小粗估（**只给量级**，调用方须标注为粗估）----
    try:
        size = path.stat().st_size
    except OSError:
        return 0
    if path.suffix.lower() == ".pdf":
        # 经验值：普通论文 PDF 每页约 60–120 KB，取 90 KB/页
        pages = max(1, round(size / (90 * 1024)))
        chars = pages * _CHARS_PER_PAGE
    else:
        chars = size  # 文本类按字节近似字符数
    return max(1, chars // _CHUNK_SIZE)


#: 预估时，若缺正文且清单未登记页数，则块数**无法估算**。
#: 这类文件只计"会消耗 1 次请求"，不编造块数（宁可显示"未知"）。
UNKNOWN_CHUNKS = -1


def classify_work(state: dict | None = None,
                  items: list[SeedItem] | None = None) -> dict:
    """把盘点结果分成**五类**（预估与界面共用同一口径，避免两处不一致）。

    分类依据是"这份资料接下来会被怎么处理"，而不是它的文件名或来源：

    ====================  ================================================
    ``to_import``        许可通过、正文已在本地、尚未成功 → **会消耗嵌入额度**
    ``to_download``      许可通过、正文缺失但有下载地址 → **先下载，再消耗额度**
    ``blocked``          许可未通过（``pending_pdf_notice``/``pending``）→ 禁止
    ``done``             已成功导入 → 无需重复处理
    ``no_source``        许可通过、正文缺失且**没有下载地址** → 无从获取，不会消耗额度
    ====================  ================================================

    **为什么把 ``to_download`` 单列**：它在"下载"这一步之前不算"可导入"
    （:attr:`SeedItem.importable` 要求文件存在），但下载成功后**必然**会走
    导入并消耗嵌入额度。预估若只数 ``importable``，就会把这类资料算成 0 ——
    这正是引入本函数的那个缺陷（"显示 0 次，实际却调了好多次嵌入"）。
    """
    st = state if state is not None else load_state()
    if items is None:
        items = [SeedItem(s, resolve_file(s), entry_state(st, s.seed_id))
                 for s in load_entries()]

    out = {"to_import": [], "to_download": [], "blocked": [],
           "done": [], "no_source": []}
    for i in items:
        if not i.seed.importable:
            out["blocked"].append(i)
        elif i.imported:
            out["done"].append(i)
        elif i.has_file:
            out["to_import"].append(i)
        elif i.seed.download_url:
            out["to_download"].append(i)
        else:
            out["no_source"].append(i)
    return out


def estimate_quota(state: dict | None = None, items: list[SeedItem] | None = None) -> dict:
    """导入前的额度预估（5A.3 要求）。

    给出：**预计会被嵌入的文件数**（含尚需下载的）/ 预计块数 / 预计嵌入请求数 /
    模型与额度风险 / 因许可被跳过的资料。

    ``estimated_requests`` 按"逐文件一次调用"计 —— 因为 ``kb.embed_texts``
    是一次性提交本批文本的，分批的唯一手段就是逐文件调用。

    **必须覆盖尚未下载的资料**：``to_download`` 那批在下载成功后一定会导入，
    所以它们同样计入 ``estimated_requests``。否则用户会看到"预计 0 次"，
    确认后却真的调用了嵌入 —— 那是对额度风险的欺骗。

    块数口径：已有正文的按**文件大小**折算；缺正文的优先按清单登记的
    ``pages`` 折算，清单没登记则计入 ``chunks_unknown_files``（**不编造数字**）。
    因此 ``estimated`` 恒为 True，且 ``chunks_basis`` 会说明误差来源。
    """
    st = state if state is not None else load_state()
    if items is None:
        items = [SeedItem(s, resolve_file(s), entry_state(st, s.seed_id))
                 for s in load_entries()]

    cls = classify_work(st, items)

    # ---- 会消耗嵌入额度的，是"已在本地"与"下载后可导入"两类 ----
    embed_items = cls["to_import"] + cls["to_download"]

    est_chunks = 0
    unknown: list[dict] = []
    exact_files = 0        # 本地精确切块（与真实入库块数一致）
    rough_files = 0        # 回退粗估（有正文但无法精确切块）
    for i in embed_items:
        if i.has_file and i.file_path is not None:
            n, is_exact = _estimate_chunks_detail(i.file_path, _CHUNK_SIZE, 80)
            est_chunks += n
            exact_files += 1 if is_exact else 0
            rough_files += 0 if is_exact else 1
            continue
        # 缺正文：只能用清单登记的页数估算；没登记就如实标"未知"
        pages = i.seed.pages
        if isinstance(pages, int) and pages > 0:
            est_chunks += max(1, (pages * _CHARS_PER_PAGE) // _CHUNK_SIZE)
        else:
            unknown.append({"seed_id": i.seed_id, "title": i.seed.title})

    # 模型名：以当前配置为准（未配置时用默认名占位，供用户判断风险）
    model = config.get("EMBEDDING_MODEL") or DEFAULT_EMBEDDING_MODEL
    configured = bool(config.get("EMBEDDING_BASE_URL") and config.get("EMBEDDING_API_KEY"))

    # ---- 分批后的**实际 HTTP 调用次数**（与"文件数"分开报）----
    # 改造前"每份资料 = 1 次调用"，所以文件数就等于请求数；
    # 现在每份资料会切成若干批（默认 ≤40 块/批），请求数**大于**文件数。
    # 两个口径必须分开呈现，否则用户看到的数字与实际发出的请求对不上 ——
    # 这正是我们在额度预估上踩过的同一类坑（显示的数与真实的数不一致）。
    try:
        from app import kb as _kb
        _es = _kb.embed_settings()
        batch_size = int(_es["batch_size"])
        tpm_budget = int(_es["tpm_budget"])
    except Exception:  # noqa: BLE001 - 配置层异常不应让预估整体失败
        batch_size, tpm_budget = 40, 25000
    est_api_calls = math.ceil(est_chunks / batch_size) if est_chunks > 0 else 0

    return {
        # ``files`` / ``estimated_requests`` 含义相同：本次会被嵌入的文件数。
        # 二者都**包含尚需下载的资料**，所以不会出现"显示 0、实际很多"。
        "files": len(embed_items),
        "estimated_chunks": est_chunks,
        "estimated_requests": len(embed_items),
        "estimated_inputs": est_chunks,
        # ---- 分批后的实际接口调用次数（与文件数不同，见上方说明）----
        "estimated_api_calls": est_api_calls,
        "embed_batch_size": batch_size,
        "embed_tpm_budget": tpm_budget,
        # ---- 本次需要先下载的份数（下载本身不消耗嵌入额度）----
        "files_to_download": len(cls["to_download"]),
        "files_ready": len(cls["to_import"]),
        "chunks_unknown_files": len(unknown),
        "chunks_unknown_detail": unknown[:8],
        # ---- 块数可信度（新增，2026-11-20）----
        # 有正文的走**生产切块器精确计数**（与真实入库逐块一致）；
        # 无正文的按清单登记页数粗估；两类不能混为一谈。
        "chunks_exact_files": exact_files,
        "chunks_rough_files": rough_files,
        "chunks_basis": _chunks_basis_text(exact_files, rough_files, len(unknown),
                                           len(embed_items)),
        "model": model,
        "configured": configured,
        "estimated": True,
        # ---- 五类明细（界面直接渲染，口径与 classify_work 完全一致）----
        "to_download_ids": [i.seed_id for i in cls["to_download"]],
        "no_source": [
            {"seed_id": i.seed_id, "title": i.seed.title,
             "reason": "许可已通过但正文缺失，且清单未登记下载地址"}
            for i in cls["no_source"]
        ],
        "done_ids": [i.seed_id for i in cls["done"]],
        "skipped_by_license": [
            {"seed_id": i.seed_id, "title": i.seed.title,
             "status": i.seed.verify_status, "reason": i.seed.blocked_reason}
            for i in cls["blocked"]
        ],
        "missing_files": [
            {"seed_id": i.seed_id, "title": i.seed.title,
             "url": i.seed.download_url, "reason": i.block_reason()}
            for i in cls["to_download"]
        ],
    }


#: 单文件大小上限。超过即判失败 —— 种子资料最大也就几十 MB，
#: 100 MB 足够容纳正常论文，同时挡住"下到无穷大"（恶意/异常重定向）。
MAX_DOWNLOAD_BYTES = 100 * 1024 * 1024

#: 分块读取的块大小（1 MB）。不用 ``resp.read()`` 一次性读取：
#: 那样既无法在执行中超限退出，也拿到不"已收到多少字节"的中间状态。
_DOWNLOAD_CHUNK = 1 << 20

#: **HTTPS 域名白名单**（E4）。依据 ``seed/manifest.json`` 中**实际出现**的
#: 下载域名逐条登记，不凭空添加任何域名。
#:
#: ``www.mdpi.com`` / ``stacks.cdc.gov`` / ``link.springer.com`` 等是 manifest
#: 里真实存在的 ``source_url`` / ``download_url`` 主机；其中
#: ``assets.openstax.org`` 是 OpenStax 的资源 CDN（正式版 PDF 从这里下发），
#: ``res.mdpi.com`` 是 MDPI 的 PDF 分发主机 —— 两者都属"确需的 CDN，已登记用途"。
#:
#: **``mdpi-res.com``（2026-11-19 新增）**：manifest 未登记该域名，但它是
#: ``res.mdpi.com`` 的**已验证 301 跳转目标** —— 只按清单建名单会在重定向处断链。
#: 依据（只读探测，2026-11-19）：``res.mdpi.com``（mat-001 下载地址）返回 **301**，
#: ``Location: https://mdpi-res.com/d_attachment/...``；该主机 TLS 证书由
#: **Google Trust Services** 签发，**SAN 恰为 ``mdpi-res.com`` + ``*.mdpi-res.com``**；
#: 响应 ``Content-Type: application/pdf``、``Server: cloudflare``、
#: ``Content-Disposition: attachment; filename="materials-15-04078.pdf"`` ——
#: 系 MDPI **官方** PDF 分发 CDN，非第三方跳转。两份 MDPI 资料（mat-001/002）
#: 共用同一主机名，故**登记主机名而非单条 URL**。
#:
#: 白名单只约束**下载跳转链的每一跳**；不限制 ``source_url`` 的展示。
#: 一律**精确域名**，不使用通配符；HTTPS 与默认 443 的要求不因本条目放宽。
ALLOWED_DOWNLOAD_HOSTS: dict[str, str] = {
    "res.mdpi.com": "MDPI 论文 PDF 分发主机（mat-001/002 正式版）",
    "mdpi-res.com": "MDPI 官方 PDF 分发 CDN（res.mdpi.com 的已验证 301 跳转目标）",
    "www.mdpi.com": "MDPI 站点（PDF 备用入口 / source 页）",
    "assets.openstax.org": "OpenStax 教材资源 CDN（exp-001 正式版 PDF）",
    "openstax.org": "OpenStax 站点（source 页）",
    "link.springer.com": "Springer 期刊页（exp-002）",
    "pmc.ncbi.nlm.nih.gov": "PMC 全文库（bio-001/bio-002、mat-002 作者稿）",
    "nvlpubs.nist.gov": "NIST 出版物库（data-001）",
    "physics.nist.gov": "NIST 物理实验室站点（data-001 备用入口）",
    "www.nist.gov": "NIST 站点（source 页）",
    "stacks.cdc.gov": "CDC Stacks 仓库（saf-001）",
    "www.sciencedirect.com": "Elsevier 期刊页（bio-002 正式版入口）",
}


class DownloadError(RuntimeError):
    """下载失败（**可预期的失败**，携带给用户看的中文说明）。

    用它把"业务失败"与"代码 bug"分开：``download_file`` 捕获它并转为
    ``(False, msg)``；若是其它异常（真 bug），也应被捕获但措辞不同。
    """


def _host_of(url: str) -> str:
    from urllib.parse import urlparse
    try:
        return (urlparse(url).hostname or "").lower()
    except ValueError:
        return ""


def check_download_url(url: str, *, allowed_hosts: dict | None = None,
                       require_https: bool = True,
                       allowed_ports: set | None = None) -> tuple[bool, str]:
    """校验下载 URL 是否**可以开始下载**（E4：协议 / 端口 / 域名白名单）。

    规则（逐条对应任务书）：
    1. 必须 HTTPS —— 否则拒绝（HTTP 明文可被中间人替换，且本项目无此需要）；
       ``require_https=False`` **只供本地假服务器测试**使用，
       **不得**用它放宽生产白名单。
    2. 端口只能是该协议的默认端口（HTTPS 443 / HTTP 80），拒绝异常端口。
       ``allowed_ports`` 是给**测试**用的例外集合（本地假服务器端口随机）；
       生产调用不传，即"只允许默认端口"。
    3. 主机名必须在白名单内（大小写不敏感，也接受子域）。
    """
    from urllib.parse import urlparse

    hosts = allowed_hosts if allowed_hosts is not None else ALLOWED_DOWNLOAD_HOSTS
    if not url:
        return False, "该资料未提供下载地址"
    try:
        p = urlparse(url)
    except ValueError as exc:
        return False, f"下载地址无法解析：{exc}"
    scheme = p.scheme.lower()
    if require_https:
        if scheme != "https":
            return False, f"下载地址不是 HTTPS（{scheme or '无协议'}），已拒绝"
    elif scheme not in ("http", "https"):
        return False, f"下载地址协议不支持（{scheme or '无协议'}）"
    host = (p.hostname or "").lower()
    if not host:
        return False, "下载地址缺少主机名"
    # 端口：urlparse 的 port 在非法端口时会抛 ValueError
    try:
        port = p.port
    except ValueError:
        return False, "下载地址端口非法"
    default_port = 443 if scheme == "https" else 80
    if port is not None and int(port) != default_port:
        if not (allowed_ports and int(port) in {int(x) for x in allowed_ports}):
            return False, f"下载地址使用非标准端口 {port}，已拒绝"
    if not any(host == h or host.endswith("." + h) for h in hosts):
        return False, f"域名 {host} 不在允许下载的名单内，已拒绝"
    return True, ""


#: 重定向跳数的上限。超过即中止 —— 挡住"跳转打环"把程序卡住。
MAX_REDIRECTS = 5


def _make_opener(allowed_hosts: dict | None, require_https: bool,
                 allowed_ports: set | None = None):
    """构造一个**逐跳校验重定向目标**的 opener。

    ``urllib`` 默认会自动跟随重定向，且**不检查跳到哪**。那样一份资料
    可以从可信域名被 302 到一个完全无关的地址，而我们毫不知情。
    这里接管 ``redirect_request``：每一跳的目标 URL 都要重新过一遍
    :func:`check_download_url`，不通过就直接抛错，让整个下载失败。
    """
    import urllib.request

    class _ValidatingRedirect(urllib.request.HTTPRedirectHandler):
        def __init__(self):
            self.hops = 0

        def redirect_request(self, req, fp, code, msg, headers, newurl):
            self.hops += 1
            if self.hops > MAX_REDIRECTS:
                raise DownloadError(
                    f"重定向超过 {MAX_REDIRECTS} 次（疑似循环跳转），已中止")
            ok, why = check_download_url(newurl, allowed_hosts=allowed_hosts,
                                         require_https=require_https,
                                         allowed_ports=allowed_ports)
            if not ok:
                raise DownloadError(
                    f"重定向目标不被允许：{why}（目标 {str(newurl)[:80]}）")
            return super().redirect_request(req, fp, code, msg, headers, newurl)

    handler = _ValidatingRedirect()
    return urllib.request.build_opener(handler)


def download_file(url: str, dest: Path, *, timeout: int = 60,
                  allowed_hosts: dict | None = None,
                  max_bytes: int = MAX_DOWNLOAD_BYTES,
                  expect_pdf: bool | None = None,
                  skip_if_valid: bool = True,
                  require_https: bool = True,
                  allowed_ports: set | None = None) -> tuple[bool, str]:
    """下载单个种子资料到 ``dest``（标准库 urllib，无第三方依赖）。

    **本函数只在用户明确确认初始化后才被调用**，且只针对 manifest 中
    许可状态为 ``verified`` 的资料 —— 许可未定的一律不下载。

    完整性保障（阶段五A 修复 E3/E4）
    --------------------------------
    1. **域名/协议/端口校验**：起手先查（并可对每一跳重定向复查，见下）。
    2. **分块读取**：不用 ``resp.read()`` 一次性读完；边收边累计字节数，
       超过 ``max_bytes`` 立即中断。
    3. **状态码**：非 200 一律失败（``HTTPError`` 已被 urllib 抛出）。
    4. **长度核对**：有 ``Content-Length`` 时必须与实际收到字节数相等；
       不等（截断）即判失败。
    5. **无 Content-Length 时不能只凭 200 判成功**：改看
       "PDF 结构是否完整"（见 :func:`verify_pdf_bytes`）。
    6. **PDF 结构自检**：魔数 + 尾部 ``%%EOF`` + 解析器能打开且页数 ≥ 1。
       三项都要过。**仅检查 ``%%EOF`` 不足以证明完整** —— 实测把 PDF 截到
       95%/90%/80% 后 PyMuPDF 仍能正常解析出全部页，故必须叠加长度核对。
    7. **先写 ``.part``，校验通过才 ``os.replace``**；失败清理临时文件，
       **绝不覆盖已有的正确文件**。

    返回 ``(是否成功, 说明)``，失败不抛异常（单份失败不应影响其他资料）。
    """
    import urllib.error
    import urllib.request

    ok, why = check_download_url(url, allowed_hosts=allowed_hosts,
                                 require_https=require_https,
                                 allowed_ports=allowed_ports)
    if not ok:
        return False, why

    dest.parent.mkdir(parents=True, exist_ok=True)
    if expect_pdf is None:
        expect_pdf = dest.suffix.lower() == ".pdf"

    # ---- 已有文件先验一次：完整就不重复下载（省流量，也避免"好文件被坏下载覆盖"）----
    damaged_note = ""
    if skip_if_valid and expect_pdf and dest.exists():
        okv, whyv = check_existing_file(dest, expect_pdf=expect_pdf)
        if okv:
            return True, f"已有完整文件，跳过下载（{dest.stat().st_size / 1024:.0f} KB）"
        # 不完整 / 损坏：**明确报告**，随后重新下载覆盖；不当作"已完整"
        damaged_note = f"（原有文件不完整：{whyv}，已重新下载）"

    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                           "AppleWebKit/537.36 (KHTML, like Gecko) "
                           "Chrome/120.0.0.0 Safari/537.36"),
            "Accept": "application/pdf,application/octet-stream,*/*",
        },
    )
    tmp = dest.with_name(dest.name + ".part")
    got = 0
    try:
        # 用接管了重定向校验的 opener，而不是 urlopen（后者不检查跳到哪）
        opener = _make_opener(allowed_hosts, require_https, allowed_ports)
        with opener.open(req, timeout=timeout) as resp:
            # ---- 最终 URL（重定向终点）再复查一次 ----
            final_url = resp.geturl()
            ok2, why2 = check_download_url(final_url, allowed_hosts=allowed_hosts,
                                           require_https=require_https,
                                           allowed_ports=allowed_ports)
            if not ok2:
                return False, f"下载被重定向到不允许的地址（{why2}）"

            status = getattr(resp, "status", None) or resp.getcode()
            if status != 200:
                return False, f"HTTP {status}（未返回文件内容）"

            ctype = (resp.headers.get("Content-Type") or "").lower()
            if "html" in ctype:
                return False, f"对方返回网页而非文件（可能被反爬拦截，HTTP 内容类型 {ctype}）"

            # ---- 长度声明：有就必须核对 ----
            declared = resp.headers.get("Content-Length")
            declared = int(declared) if (declared or "").strip().isdigit() else None
            if declared is not None and declared > max_bytes:
                return False, (f"文件声明大小 {declared / 1048576:.1f} MB，"
                               f"超过单文件上限 {max_bytes / 1048576:.0f} MB")

            # ---- 分块读取，边收边算，超限即断 ----
            buf = bytearray()
            while True:
                blk = resp.read(_DOWNLOAD_CHUNK)
                if not blk:
                    break
                buf.extend(blk)
                got = len(buf)
                if got > max_bytes:
                    return False, (f"下载超过单文件上限 {max_bytes / 1048576:.0f} MB，"
                                   "已中断")
        data = bytes(buf)

        if not data:
            return False, "下载到 0 字节"
        if declared is not None and got != declared:
            return False, (f"下载不完整：服务端声明 {declared} 字节，"
                           f"实际只收到 {got} 字节（传输被截断）")

        # ---- PDF 结构自检（魔数 + 尾部 + 解析器）----
        if expect_pdf:
            okp, whyp = verify_pdf_bytes(data)
            if not okp:
                return False, whyp

        tmp.write_bytes(data)
        os.replace(tmp, dest)
        return True, f"已下载 {len(data) / 1024:.0f} KB{damaged_note}"
    except urllib.error.HTTPError as exc:
        code = exc.code
        if code in (401, 403):
            return False, f"HTTP {code}（反爬拦截，对方拒绝访问）"
        if code == 404:
            return False, "HTTP 404（对方已移除该文件，或下载地址已失效）"
        return False, f"HTTP {code}（服务端错误）"
    except urllib.error.URLError as exc:
        reason = str(getattr(exc, "reason", exc))
        if "timed out" in reason.lower() or "timeout" in reason.lower():
            return False, f"下载超时（{timeout}s），网络不稳定，可稍后重试"
        return False, f"网络不可达：{reason[:100]}"
    except DownloadError as exc:
        return False, str(exc)
    except Exception as exc:  # noqa: BLE001 - 网络异常种类多，统一转成文案
        return False, f"下载失败：{type(exc).__name__}: {str(exc)[:100]}"
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def verify_pdf_bytes(data: bytes) -> tuple[bool, str]:
    """检查一段字节是否是**结构完整**的 PDF。

    三层判据，缺一不可 —— 每一层都对应一个实测过的失败模式：

    1. **魔数**：``%PDF-`` 开头。挡住"HTML 登录页存成 .pdf"。
    2. **尾部标记**：末尾 2 KB 内应出现 ``%%EOF``。挡住"明显截断"。
    3. **解析器能打开且有页**：用产品同一套 PyMuPDF 打开，页数 ≥ 1。
       挡住"魔数和 EOF 都对、但内部结构坏了"。

    **必须说明其局限**：实测把本项目的测试 PDF 截断到 95%/90%/80%/50% 后，
    PyMuPDF **仍能正常打开并解析出全部页** —— 因为 PDF 的交叉引用表在文件
    尾部，而 MuPDF 容忍缺失/损坏会自行修复重建。所以本函数**不能单独保证
    完整性**，必须与调用方的 ``Content-Length`` 核对配合使用
    （见 :func:`download_file` 第 4 条）。仅检查 ``%%EOF`` 同样不足以证明完整。
    """
    if not data:
        return False, "下载到 0 字节"
    if not data[:5].startswith(b"%PDF"):
        return False, "下载内容不是 PDF（缺少 %PDF 魔数，可能被重定向到登录/验证页）"
    tail = data[-2048:]
    if b"%%EOF" not in tail:
        return False, "PDF 结构不完整（文件尾部缺少 %%EOF 结束标记，疑似被截断）"

    import pymupdf

    try:
        doc = pymupdf.open(stream=data, filetype="pdf")
    except Exception as exc:  # noqa: BLE001 - pymupdf 的异常类型较杂
        return False, f"PDF 无法解析（{type(exc).__name__}: {str(exc)[:60]}）"
    try:
        n = int(doc.page_count)
        if n < 1:
            return False, "PDF 解析后页数为 0（文件不完整）"
        # 逐页取一次文本，触发懒加载对象解析：结构坏了会在这里暴露
        for i in range(n):
            doc[i].get_text("text")
    except Exception as exc:  # noqa: BLE001
        return False, f"PDF 内容损坏（逐页解析失败：{type(exc).__name__}）"
    finally:
        doc.close()
    return True, ""


def check_existing_file(path: Path, *, expect_pdf: bool | None = None
                        ) -> tuple[bool, str]:
    """检查**磁盘上已有**的文件是否可用（不下载任何东西）。

    存在的文件不等于完整的文件：上次下载可能恰好断在 99%，
    文件在盘上、大小也对不上，但没人复核过。所以决定"要不要重新下载"
    之前先验一次。
    """
    if not path.exists():
        return False, "文件不存在"
    try:
        size = path.stat().st_size
    except OSError as exc:
        return False, f"无法读取文件信息：{exc}"
    if size == 0:
        return False, "文件为 0 字节"
    if expect_pdf is None:
        expect_pdf = path.suffix.lower() == ".pdf"
    if expect_pdf:
        try:
            data = path.read_bytes()
        except OSError as exc:
            return False, f"无法读取文件：{exc}"
        return verify_pdf_bytes(data)
    return True, ""


# ---------------------------------------------------------------- 导入编排


@dataclass
class ImportResult:
    """单份资料的导入结果。"""

    seed_id: str
    ok: bool
    status: str
    chunks: int = 0
    message: str = ""
    elapsed: float = 0.0


def _prepare_state(state: dict, seed_id: str) -> dict:
    """确保 state 中存在该 seed_id 的记录，返回该记录（原地）。"""
    entries = state.setdefault("entries", {})
    if seed_id not in entries:
        entries[seed_id] = entry_state(state, seed_id)
    return entries[seed_id]


def _staged_import(item: SeedItem, chunks: list, *, lock_dir: Path | None) -> dict:
    """用**可恢复的分批嵌入**（:mod:`app.embed_stage`）完成一份资料的入库。

    这是 :func:`import_one` 的实际执行段，单独成函数的理由：
    "嵌入可断可续"与"seed_state 状态机"是两件事，混在一个函数里会互相遮蔽。

    流程（对齐任务书要求）：

    1. 打开/新建 ``StageTask``（身份 = 源 SHA256 + 模型 + 维度 + 切块配置 +
       批大小；任一项变化即落到**另一个**暂存目录，旧暂存物理上不可能被误用）；
    2. 预置已切好的块（调用方已切过一次，避免 847 页重复切块）；
    3. ``task.run()`` 逐批嵌入、每批成功立即落盘；中断后重跑**只补未完成批**；
    4. ``task.commit()`` 一次性追加进正式索引（内部做基线校验 + 统一备份 +
       三方一致性核验）；
    5. **提交成功**才把 ``committed_at`` 等写进返回值，由调用方落 ``ok``。

    返回 ``{"ok", "chunks", "total", "vector_chunks", "keyword_chunks",
    "committed", "message", "stage_root"}``；失败抛异常（由调用方隔离成
    ``failed``）。**本函数不写 seed_state** —— 那是调用方的事，
    这样才能保证"索引提交成功"与"状态记录成功"是两步、可分辨。
    """
    from app import embed_stage, kb, kb_fts

    if not chunks:
        raise ValueError("未从文件中提取到可入库的文本（可能是扫描版 PDF，无文字层）")

    baseline = _index_baseline()
    task = embed_stage.open_task(
        item.seed_id, item.file_path,
        model=config.get("EMBEDDING_MODEL") or DEFAULT_EMBEDDING_MODEL,
        baseline=baseline,
    )
    task.preload_chunks(chunks)

    # 心跳：可恢复嵌入会跑很久（847 页教材约 39 分钟），期间必须刷任务锁，
    # 否则第二个会话会把活着的长任务判过期并接管（= 静默重复消耗额度）。
    # 仍用**后台看门狗线程**：零签名变更，且 :meth:`StageTask.run` 的
    # ``heartbeat`` 回调只在批间触发，跨不过"单批长等待 70 秒"。
    beat = _start_heartbeat(lock_dir)
    try:
        res = task.run()
    finally:
        _stop_heartbeat(beat)

    # 全部批次就绪才允许提交（run 结束即 staged；未达则 commit 会拒绝）。
    rep = task.commit()
    if not rep.get("ok"):
        raise RuntimeError("提交正式索引失败：" + str(rep.get("message") or ""))

    try:
        kw = int(kb_fts.count())
    except Exception:  # noqa: BLE001 - 计数失败不影响导入结论
        kw = 0

    return {
        "ok": True,
        "chunks": len(chunks),
        "total": int(rep.get("vector_rows") or kb.chunk_count()),
        "vector_chunks": int(rep.get("vector_rows") or 0),
        "meta_rows": int(rep.get("meta_rows") or 0),
        "keyword_chunks": kw,
        "fts_ok": bool(rep.get("fts_ok")),
        "fts_chunks": int(rep.get("fts_chunks") or -1),
        "triplet_message": str(rep.get("triplet_message") or ""),
        "backup": str(rep.get("backup") or ""),
        "status": task.status,
        "staged_batches": int(rep.get("total_from") or 0),
        "reused_batches": int(res.get("reused_batches") or 0),
        "embedded_batches": int(res.get("embedded_batches") or 0),
        "prompt_tokens_total": int(res.get("prompt_tokens_total") or 0),
        "requests_total": int(res.get("requests_total") or 0),
        "stage_root": str(task.root),
        "message": str(rep.get("message") or ""),
    }


def _index_baseline() -> dict:
    """正式索引**当前**形态（供 embed_stage 做"提交前基线校验"）。

    读不到时返回空 dict：embed_stage 的 ``_check_baseline`` 对空基线**不设闸门**
    （"调用方本就未声明基线，无从比较"），这比编造一个假基线安全。
    """
    try:
        from app import kb
        d = kb.inspect_index()
        return {"existed": bool(d["exists"]), "vector_rows": int(d["vector_rows"]),
                "meta_rows": int(d["meta_rows"]), "dim": int(d["dim"])}
    except Exception:  # noqa: BLE001
        return {}


#: 暂存"已提交"与正式索引不吻合时的判定结果（机器可读标签）。
RECONCILE_NONE = ""              # 无暂存任务 / 尚未提交 → 走正常导入
RECONCILE_PATCHABLE = "patchable"    # 暂存已提交且正式索引**确有**这批块 → 只补记状态
RECONCILE_STALE = "stale"            # 暂存说已提交，但正式索引里**找不到** → 丢弃暂存重跑


def _doc_chunk_count(doc_id: str) -> int:
    """正式索引里该 ``doc_id`` 的块数（只读 meta.json，不碰向量）。"""
    try:
        from app import kb
        if not kb.META_FILE.exists():
            return -1
        metas = json.loads(kb.META_FILE.read_text(encoding="utf-8"))
        return sum(1 for m in metas if str(m.get("doc_id") or "") == str(doc_id))
    except Exception:  # noqa: BLE001
        return -1


def _reconcile_committed(item: SeedItem, rec: dict) -> tuple[str, dict]:
    """判定"上次索引提交成功、但 seed_state 没写进去"的情形。

    这个状态**必须能被识别**，因为它同时满足两个危险条件：
    「已经花过额度」+「记录上没完成」。若识别不出来，下次启动就会
    **重新嵌入一遍**（浪费额度）甚至**重复追加进索引**（同一份资料两份块）。

    判据（两条同时成立才算"可补记"）：

    1. 暂存任务的 ``status == committed``（它记录了提交这件事，含时间与基线）；
    2. 正式索引里**确有**该 ``doc_id`` 的块（说明那次提交真的落盘了）。

    第 2 条是必须的：若用户从备份回退过索引，"committed" 就只是历史痕迹，
    此时补记 ``ok`` 会凭空捏造一个不存在的入库事实。那种情形返回
    :data:`RECONCILE_STALE`，由调用方丢弃暂存后重新嵌入。

    **本函数只读**（算一个 SHA256 + 读 meta.json），不写任何文件。
    返回 ``(标签, 证据字典)``。
    """
    from app import embed_stage

    doc_id = item.file_path.name if item.file_path else ""
    try:
        probe = embed_stage.probe_task(
            item.seed_id, item.file_path,
            model=config.get("EMBEDDING_MODEL") or DEFAULT_EMBEDDING_MODEL)
    except Exception:  # noqa: BLE001
        probe = None
    if not probe or probe.get("status") != "committed":
        return RECONCILE_NONE, {}

    n_doc = _doc_chunk_count(doc_id) if doc_id else -1
    evidence = {
        "task_key": probe.get("task_key", ""),
        "stage_root": probe.get("root", ""),
        "committed_at": probe.get("committed_at", ""),
        "doc_id": doc_id,
        "doc_chunks_in_index": n_doc,
        "staged_chunks": int(probe.get("total_chunks") or 0),
        "staged_batches": int(probe.get("total_batches") or 0),
    }
    if n_doc > 0:
        return RECONCILE_PATCHABLE, evidence
    return RECONCILE_STALE, evidence


def _patch_committed(item: SeedItem, rec: dict, ev: dict, state: dict,
                     lock_path: Path | None, started: float) -> ImportResult:
    """**补记**状态：正式索引已含这批块（上次提交成功），只把 seed_state 写成 ``ok``。

    关键点：**不重新嵌入、不重复追加**。块数取"正式索引里该 doc_id 的真实条数"
    而不是暂存里的计划块数 —— 索引是事实来源，暂存只是过程记录。
    """
    from app import kb, kb_fts

    seed_id = item.seed_id
    n_doc = int(ev.get("doc_chunks_in_index") or 0)
    content_sha = ""
    try:
        content_sha = _sha256_bytes(item.file_path.read_bytes())
    except Exception:  # noqa: BLE001
        pass
    try:
        kw = int(kb_fts.count())
    except Exception:  # noqa: BLE001
        kw = 0

    rec["status"] = STATE_OK
    if content_sha:
        rec["content_sha256"] = content_sha
    rec["chunks"] = n_doc
    rec["vector_chunks"] = int(kb.chunk_count())
    rec["keyword_chunks"] = kw
    rec["doc_id"] = str(ev.get("doc_id") or "")
    rec["imported_at"] = rec.get("imported_at") or _now()
    rec["embedding_model"] = config.get("EMBEDDING_MODEL") or DEFAULT_EMBEDDING_MODEL
    rec["error"] = ""
    rec["notes"] = ("索引已提交、状态补记（上次提交成功但 seed_state 未落盘；"
                    f"暂存 {ev.get('task_key')}，提交于 {ev.get('committed_at')}）")
    _persist(state, lock_path)
    return ImportResult(seed_id, True, STATE_OK, n_doc,
                        f"索引已提交，补记状态（{n_doc} 块，未重新嵌入）",
                        time.time() - started)


def import_one(item: SeedItem, state: dict, *,
               lock_path: Path | None = None,
               lock_dir: Path | None = None) -> ImportResult:
    """导入**一份**种子资料（逐文件粒度）。

    流程（每步都可被中断，故状态先行、结果为后）：
    1. 门禁复核：许可未通过 / 文件不存在 → 直接返回，**不消耗任何额度**；
    2. 写 ``importing`` 标记并落盘（中断后会留下它，供下次启动如实提示）；
    3. 读文件 → 切块 → **可恢复的分批嵌入 + 一次性提交**（见
       :func:`_staged_import`）→ 关键词索引随正式索引一并同步；
    4. **正式索引提交成功后**才记录块数、指纹、两路块数，改写为 ``ok``。

    **失败只影响本份**：任何异常都被捕获并记为该条的 ``failed``，
    不让调用方中断其余资料。

    "索引已提交但 seed_state 写失败"是可识别的：此时 :func:`_staged_import`
    已返回、暂存里留着 ``commit.json``，而记录仍是 ``importing``；
    下次启动会走"补记状态"分支（见 :func:`_reconcile_committed`），
    **不重新嵌入、也不重复追加**。
    """
    from app import kb

    started = time.time()
    seed_id = item.seed_id

    if not item.seed.importable:
        return ImportResult(seed_id, False, STATE_SKIPPED, 0,
                            f"许可门禁拦截：{item.seed.blocked_reason}")
    if not item.has_file or item.file_path is None:
        return ImportResult(seed_id, False, STATE_SKIPPED, 0, "正文文件不存在")

    rec = _prepare_state(state, seed_id)
    rec["attempts"] = int(rec.get("attempts") or 0) + 1
    rec["last_attempt_at"] = _now()
    rec["status"] = STATE_IMPORTING
    rec["error"] = ""
    _persist(state, lock_path)

    # ---- 0. 先看"上次是不是已经提交成功、只是状态没写进去" ----
    # 这个位置刻意放在任何嵌入动作之前：一旦命中，**一个请求都不发**。
    try:
        tag, ev = _reconcile_committed(item, rec)
    except Exception:  # noqa: BLE001 - 对账失败不应让导入整体失败
        tag, ev = RECONCILE_NONE, {}
    if tag == RECONCILE_PATCHABLE:
        # 索引里确有这批块 → 只补记状态，不重新嵌入、不重复追加。
        return _patch_committed(item, rec, ev, state, lock_path, started)
    if tag == RECONCILE_STALE:
        # 暂存说提交过，但索引里找不到 → 旧暂存已不可信，丢弃后重跑。
        try:
            from app import embed_stage
            embed_stage.discard_task(
                item.seed_id, item.file_path,
                model=config.get("EMBEDDING_MODEL") or DEFAULT_EMBEDDING_MODEL)
        except Exception:  # noqa: BLE001
            pass

    try:
        raw = item.file_path.read_bytes()
        content_sha = _sha256_bytes(raw)

        if item.file_path.suffix.lower() == ".pdf":
            chunks = kb.chunk_pdf(item.file_path)
        else:
            chunks = kb.chunk_text_file(item.file_path)
        chunks = [c for c in chunks if (c.text or "").strip()]
        if not chunks:
            raise ValueError("未从文件中提取到可入库的文本（可能是扫描版 PDF，无文字层）")

        # 身份用 seed_id，但**写入索引时 doc_id 仍沿用现有规则**（文件名），
        # 不改索引格式、不动既有检索逻辑——这一层留给阶段 5B。
        info = _staged_import(item, chunks, lock_dir=lock_dir)

        rec["status"] = STATE_OK
        rec["content_sha256"] = content_sha
        rec["chunks"] = int(info["chunks"])
        rec["vector_chunks"] = int(info["vector_chunks"])
        rec["doc_id"] = chunks[0].doc_id
        rec["imported_at"] = _now()
        rec["embedding_model"] = config.get("EMBEDDING_MODEL") or DEFAULT_EMBEDDING_MODEL
        rec["keyword_chunks"] = int(info["keyword_chunks"])
        rec["error"] = ""
        _persist(state, lock_path)
        return ImportResult(seed_id, True, STATE_OK, int(info["chunks"]),
                            f"已导入 {info['chunks']} 块", time.time() - started)
    except Exception as exc:  # noqa: BLE001 - 单份失败必须被隔离
        rec["status"] = STATE_FAILED
        rec["error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
        # imported_at 保留上次成功值**不覆盖**（失败不得抹掉"上次成功"的事实）
        _persist(state, lock_path)
        return ImportResult(seed_id, False, STATE_FAILED, 0,
                            rec["error"], time.time() - started)


def import_many(items: list[SeedItem], state: dict, *,
                on_progress=None, lock_path: Path | None = None,
                lock_dir: Path | None = None,
                should_stop=None) -> list[ImportResult]:
    """逐文件导入，**单份失败不影响其他**。

    ``on_progress(index, total, item, result, state)`` 供界面刷新进度；
    ``should_stop()`` 返回 True 时在下一个文件前优雅停止（已完成的照常落盘）。
    ``lock_dir`` 传了才会在导入过程中刷新任务锁心跳（见 :func:`import_one`）。
    """
    results: list[ImportResult] = []
    total = len(items)
    for idx, item in enumerate(items, 1):
        if should_stop is not None and should_stop():
            break
        res = import_one(item, state, lock_path=lock_path, lock_dir=lock_dir)
        results.append(res)
        if on_progress is not None:
            try:
                on_progress(idx, total, item, res, state)
            except Exception:  # noqa: BLE001 - 进度回调失败不影响导入
                pass
    return results


def _persist(state: dict, lock_path: Path | None) -> None:
    """把状态落盘（统一入口，便于测试注入临时路径）。"""
    save_state(state, lock_path)


# ---------------------------------------------------------------- 初始化入口


def initialize(*, download: bool = True, only: list[str] | None = None,
               on_progress=None, lock_path: Path | None = None,
               lock_dir: Path | None = None,
               expected_requests: int | None = None,
               on_exceed=None) -> dict:
    """**开箱即用初始化**：盘点 → （可选）下载 → 逐文件导入。

    参数
    ----
    - ``download``：是否下载缺失的**许可已通过**资料。许可未定的一律不下载。
    - ``only``：只初始化指定的 ``seed_id``（用于"失败资料单独重试"）。
    - ``on_progress``：进度回调。
    - ``lock_path``：状态文件路径（测试用）。
    - ``lock_dir``：任务锁所在目录（测试用；同时也是**心跳刷新**的目标）。
      不传则整个流程不刷新任何锁 —— 保持既有调用方的行为逐字不变。
    - ``expected_requests``：**用户确认过的**预计嵌入文件数。实际待处理数超过它
      时**停下来重新请求确认**（见 :func:`_guard_quota`），不静默扩大消耗。
    - ``on_exceed``：超预估且用户不同意继续时返回的结果（默认停止）。

    返回汇总字典：``downloaded`` / ``results`` / ``state`` / ``blocked`` /
    ``quota_guard``（是否因超预估而暂停）/ ``planned_files``（本次实际待处理数）。
    """
    state = load_state(lock_path)
    # ``manifest_version`` 必须与 ``manifest_digest`` **同一口径**：两者都描述
    # "本状态对应的清单形态"。原实现用 ``setdefault``，首次写入后永不更新 ——
    # 清单从 5A-2 修订到 5A-3 时，digest 已刷新为 5A-3 的值，version 却仍写着
    # 5A-2，两个字段**自相矛盾**（digest 说"清单变了"、version 说"没变"）。
    # 2026-11-20 正式入库后核对时发现并修正为一致刷新。
    # 清单读不到时（``_manifest_version()`` 返回空串）保留既有值，不抹成空 ——
    # 读不到只是"此刻读不到"，不等于"版本是空的"。
    _mv = _manifest_version()
    if _mv:
        state["manifest_version"] = _mv
    else:
        state.setdefault("manifest_version", "")
    state.setdefault("created_at", _now())
    state["manifest_digest"] = manifest_digest()

    snapshot = plan(state)
    items = snapshot["items"]
    if only:
        want = set(only)
        items = [i for i in items if i.seed_id in want]

    # ---- 1. 下载（只针对许可已通过且缺文件的）----
    downloaded: list[dict] = []
    if download:
        for i in items:
            if not i.seed.importable or i.has_file or not i.seed.download_url:
                continue
            if i.imported:
                continue
            dest = files_dir() / (i.seed.filename_planned or f"{i.seed_id}.pdf")
            ok, msg = download_file(i.seed.download_url, dest)
            downloaded.append({"seed_id": i.seed_id, "ok": ok, "message": msg})
            if ok:
                i.file_path = dest

    # ---- 2. 逐文件导入（门禁在 import_one 内再次复核）----
    todo = [i for i in items if i.importable]

    # ---- 2b. 额度护栏：实际待处理数超预估就停下来重新确认 ----
    guard = _guard_quota(todo, expected_requests, on_exceed, state, lock_path)
    if guard["paused"]:
        _persist(state, lock_path)
        return {
            "downloaded": downloaded,
            "results": [],
            "state": state,
            "blocked": snapshot["blocked_by_license"],
            "ok_count": 0,
            "fail_count": 0,
            "quota_guard": guard,
            "planned_files": len(todo),
        }

    results = import_many(todo, state, on_progress=on_progress, lock_path=lock_path,
                          lock_dir=lock_dir)

    # 已导入的记为 skipped（重复启动不重复消耗额度的显式记录）
    for i in items:
        if i.imported and i.seed_id not in {r.seed_id for r in results}:
            rec = _prepare_state(state, i.seed_id)
            if rec.get("status") == STATE_OK:
                rec["notes"] = "本次无需导入（已成功）"
    _persist(state, lock_path)

    return {
        "downloaded": downloaded,
        "results": results,
        "state": state,
        "blocked": snapshot["blocked_by_license"],
        "ok_count": sum(1 for r in results if r.ok),
        "fail_count": sum(1 for r in results if r.status == STATE_FAILED),
        "quota_guard": guard,
        "planned_files": len(todo),
    }


def _guard_quota(todo: list[SeedItem], expected_requests: int | None,
                 on_exceed, state: dict, lock_path: Path | None) -> dict:
    """**额度护栏**：实际待处理文件数与用户确认过的预估数不符时停下。

    典型触发场景：预估时某些资料"正文缺失且无下载地址"（不计入额度），
    确认后用户手动放入文件，或清单里补上了地址 —— 待处理数凭空变多。
    此时**不能**默认"用户已同意，多出来的顺手也做了"：
    多做的部分同样消耗学校模型额度，必须重新请求确认。

    返回 ``{"paused": bool, "expected": int|None, "actual": int, "over": int,
    "message": str}``。``expected_requests is None``（未传预估）时不设闸门 ——
    调用方本就未声明预估，无从比较。
    """
    actual = len(todo)
    if expected_requests is None:
        return {"paused": False, "expected": None, "actual": actual,
                "over": 0, "message": ""}
    expected = int(expected_requests)
    if actual <= expected:
        return {"paused": False, "expected": expected, "actual": actual,
                "over": 0, "message": ""}

    over = actual - expected
    extra_ids = [i.seed_id for i in todo[expected:]]
    message = (f"实际待处理 {actual} 份，多于确认时的预估 {expected} 份"
               f"（多出 {over} 份：{'、'.join(extra_ids[:5])}"
               + ("…" if over > 5 else "") + "）。"
               "为避免超出已确认的额度，已暂停导入，请重新确认后再继续。")

    # 明确记在状态里：用户回来时能看到"上次为何停下、还差哪几份"
    rec = state.setdefault("guards", {})
    rec["last_quota_exceed"] = {
        "at": _now(), "expected": expected, "actual": actual,
        "extra_seed_ids": extra_ids,
    }

    decision = None
    if on_exceed is not None:
        try:
            decision = on_exceed(message)   # True = 用户同意继续
        except Exception:  # noqa: BLE001 - 回调异常一律按"不同意"处理
            decision = None
    return {"paused": not bool(decision), "expected": expected,
            "actual": actual, "over": over, "message": message,
            "extra_seed_ids": extra_ids}


def _manifest_version() -> str:
    try:
        return str(load_manifest().get("manifest_version") or "")
    except Exception:  # noqa: BLE001
        return ""


def verify_indexes(state: dict | None = None) -> dict:
    """核验"两路索引是否一致"，是 5A 验收项之一（供界面显示）。

    同时对照 ``seed_state`` 记录的块数，给出三方比对：
    seed_state / 向量索引（meta.json）/ 关键词索引（kb_fts.db）。
    """
    from app import kb, kb_fts

    st = state if state is not None else load_state()
    vector_total = kb.chunk_count()
    try:
        keyword_total = kb_fts.count()
    except Exception:  # noqa: BLE001
        keyword_total = -1

    per_seed: list[dict] = []
    for sid, rec in (st.get("entries") or {}).items():
        if rec.get("status") != STATE_OK:
            continue
        per_seed.append({
            "seed_id": sid,
            "recorded_chunks": int(rec.get("chunks") or 0),
            "recorded_vector": int(rec.get("vector_chunks") or 0),
            "recorded_keyword": int(rec.get("keyword_chunks") or 0),
            "doc_id": rec.get("doc_id") or "",
        })

    return {
        "vector_chunks": vector_total,
        "keyword_chunks": keyword_total,
        "in_sync": keyword_total >= 0 and vector_total == keyword_total,
        "per_seed": per_seed,
        "index_dir": str(kb.INDEX_DIR),
    }


def acquire_lock(lock_dir: Path | None = None, stale_seconds: int = 900) -> tuple[bool, str]:
    """获取"初始化中"的进程锁，防止 Streamlit 重跑导致重复导入。

    为什么需要它：Streamlit 每次交互都会**从头重跑整个脚本**，
    若导入逻辑写在脚本主体里，一次点击可能触发多轮执行。
    ``st.session_state`` 能挡住同会话的重复点击，但**挡不住多标签页/多进程**，
    故再加一层基于文件的锁作为兜底。

    锁文件内容（**JSON**，2026-11-20 起）::

        {"pid": 1234, "started_at": "...", "heartbeat_at": "...", "note": "..."}

    ``stale_seconds`` 是**判定过期的默认阈值**；调用方通常会传入
    :func:`default_stale_seconds`（与嵌入任务的预计时长挂钩），因为
    一次 847 页资料的分批嵌入要跑约 39 分钟 —— 用 15 分钟做阈值会让
    活着的长任务被判过期、被第二个会话接管并**重复消耗嵌入额度**。

    判定顺序（三重，逐级收紧到"确认已死"才放行）：

    1. 锁不存在 → 获取成功；
    2. **持有进程确认已死 → 允许接管**（崩溃可恢复）。
       这一条放在心跳判断**之前**：进程被强杀（断电、关窗口、``taskkill``）时，
       心跳会**冻结在死亡那一刻**，此后 ``stale_seconds`` 时间窗（默认 1 小时）
       内它看起来一直"很新鲜"。若只看心跳，崩溃后要等满 1 小时才能恢复 ——
       2026-11-20 真实断点续跑验证时实测到该现象（工作进程被强杀后心跳停在
       28 秒前，新进程被判"另一个初始化进程正在运行"）。
    3. 心跳新鲜（``age <= stale_seconds``）且持有者**未确认死亡** → 拒绝。
       心跳新鲜本身就是"有进程刚刚在写"的直接证据，此时**不冒险接管**：
       万一 PID 复用或探活失败，允许接管会造成**静默的重复消耗额度**
       （最难发现的一类问题）；而反过来误拒的代价只是"多等一会 / 显式接管"，
       可由调用方或用户解除。**保守方向仍然选后者。**
    4. 心跳过期但**持有进程仍存活** → 拒绝（可能正在长等待，不是死了）。

    第 3、4 步是 2026-11-20 新增的：只按时间判过期时，一次正常的长任务
    会被误接管；只按进程存活判时，崩溃残留的锁会永久锁死功能（PID 可能被
    复用）。故"确认已死"作为放行条件，两者叠加才能同时避开这两个方向。

    旧格式（非 JSON 的文本行）仍可识别：退回按 mtime 判定，不因为
    "格式升级"就让用户必须手工删锁文件。**注意**：旧格式锁里没有持有者
    PID，无从做存活判断，故对它只保留"按时间过期"这一条老规则 ——
    这是有意的兼容取舍（宁可多接管一次，也不让用户卡在"删不掉锁"上）。
    """
    d = lock_dir or config.data_dir()
    d.mkdir(parents=True, exist_ok=True)
    lp = d / "seed_init.lock"
    if lp.exists():
        info = read_lock(lp)
        age = _lock_age(lp, info)
        # 旧格式锁（无 PID、无心跳）**退回纯时间判定** —— 旧版本写下的锁
        # 里没有持有者身份，无从做存活判断；此时按老规则"过期即可接管"，
        # 既保持兼容，也避免"升级后必须手工删锁文件"。
        can_identify = (bool(info) and not info.get("legacy")
                        and bool(info.get("heartbeat_at")))
        owner = int(info.get("pid") or 0) if info else 0
        fresh = age is not None and age < stale_seconds

        # ---- 持有者确认已死 → 无论心跳新旧都允许接管（崩溃可恢复）----
        # 放在 fresh 判断之前：崩溃残留的心跳会"看起来很新鲜"。
        owner_dead = (can_identify and owner and owner != os.getpid()
                      and not _pid_alive(owner))
        if owner_dead:
            try:
                write_lock(lp, note="seed initialize（接管已退出的持有者）")
            except OSError as exc:
                return False, f"无法创建锁文件：{exc}"
            return True, ""

        if fresh:
            # 心跳新鲜且持有者未确认死亡 → 拒绝（见 docstring 第 3 条）。
            who = f"（PID {owner}）" if owner and can_identify else ""
            return False, f"另一个初始化进程正在运行{who}（{int(age)} 秒前开始）"

        # 心跳已过期：此时才去看进程存活，用于区分"长等待"与"真崩溃"。
        if can_identify and owner and owner != os.getpid() and _pid_alive(owner):
            return False, (f"持有进程（PID {owner}）仍存活，"
                           f"心跳已过期 {int(age) if age is not None else -1} 秒，"
                           "可能正在长等待，暂不接管")
    try:
        write_lock(lp, note="seed initialize")
    except OSError as exc:
        return False, f"无法创建锁文件：{exc}"
    return True, ""


#: 锁的默认过期阈值（秒）。
DEFAULT_LOCK_STALE_SECONDS = 3600


def default_stale_seconds() -> int:
    """默认锁过期阈值（秒）。

    为什么是 3600 而不是原来的 900：一次 847 页教材的可恢复分批嵌入
    按默认限速预计要跑约 **2341.9 秒（39 分钟）**。用 900 秒做阈值时，
    任务跑到第 16 分钟就会被判过期，第二个标签页/会话可以接管并
    **从头重复嵌入 3201 块** —— 这正是本模块要消除的那类静默浪费。

    仍可用 ``SEED_LOCK_STALE_SECONDS`` 覆盖（配置文件/环境变量皆可）。
    """
    try:
        return max(60, config.get_int("SEED_LOCK_STALE_SECONDS",
                                      DEFAULT_LOCK_STALE_SECONDS))
    except Exception:  # noqa: BLE001 - 配置层异常不应让加锁失败
        return DEFAULT_LOCK_STALE_SECONDS


def _pid_alive(pid: int) -> bool:
    """进程存活判断（Windows 走 OpenProcess，**不用 os.kill**）。

    实现与 :func:`app.embed_stage.pid_alive` 同源。此处**刻意重复一份**
    而不是 import：``app.embed_stage`` 依赖 ``app.kb``（进而依赖 openai），
    而本模块被界面与测试在无嵌入凭据的环境下导入，不应因此多一条硬依赖。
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
                return False
            try:
                code = wintypes.DWORD()
                if not k32.GetExitCodeProcess(handle, ctypes.byref(code)):
                    return True
                return code.value == STILL_ACTIVE
            finally:
                k32.CloseHandle(handle)
        except Exception:  # noqa: BLE001
            return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def read_lock(path: Path) -> dict:
    """读取锁文件（兼容旧的纯文本格式）。读不到/格式不符返回空 dict。"""
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return {}
    try:
        data = json.loads(raw)
        if isinstance(data, dict):
            return data
    except (ValueError, TypeError):
        pass
    # 旧格式：第一行是 pid
    first = (raw.splitlines() or [""])[0].strip()
    try:
        return {"pid": int(first), "legacy": True}
    except ValueError:
        return {}


def write_lock(path: Path, *, note: str = "", keep_started: bool = False) -> dict:
    """写入/刷新锁文件（**原子写**）。返回写入的内容。

    ``heartbeat_at`` 每次刷新都更新；``started_at`` 默认重置 —— 长任务由
    :func:`heartbeat_lock` 调用本函数，届时保持原 ``started_at`` 更有用
    （能看出"这个锁已经拿了多久"）。
    """
    info = read_lock(path) if keep_started else {}
    now = _now()
    payload = {
        "pid": os.getpid(),
        "started_at": info.get("started_at") or now,
        "heartbeat_at": now,
        "note": note or info.get("note") or "",
    }
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)
    return payload


def heartbeat_lock(lock_dir: Path | None = None, *, note: str = "") -> bool:
    """刷新锁心跳（长任务期间周期性调用）。

    **只刷新自己持有的锁**：若锁的持有者不是本进程（被接管过），
    不去抢写 —— 那会把接管方的锁覆盖掉，让两个进程都以为自己在跑。
    """
    d = lock_dir or config.data_dir()
    lp = d / "seed_init.lock"
    if not lp.exists():
        return False
    info = read_lock(lp)
    if int(info.get("pid") or 0) not in (os.getpid(), 0):
        return False
    try:
        write_lock(lp, note=note, keep_started=True)
    except OSError:
        return False
    return True


#: 心跳看门狗线程的默认刷新间隔（秒）。远小于阈值 3600，留足冗余。
HEARTBEAT_INTERVAL_SECONDS = 60.0


def _start_heartbeat(lock_dir: Path | None, *,
                     interval: float | None = None):
    """在后台线程里周期性刷新锁心跳，返回可传给 :func:`_stop_heartbeat` 的句柄。

    为什么用后台线程而不是"每批回调一次"：一份 847 页教材会**独占**
    ``build_index`` 数十分钟，其内部循环没有任何外部可挂载的回调点。
    给 ``build_index`` / ``embed_texts`` 加参数会破坏既有测试的隔离手段
    （它们用单参数 ``fake_embed(texts)`` 替换生产函数），代价大于收益。
    线程方案零签名变更，且"单批可能等待 70 秒"这种场景下也有兜底。

    ``lock_dir`` 为 None 时**不起线程**（保持原有调用行为逐字不变 ——
    多数调用方并不持有锁）。
    """
    if lock_dir is None:
        return None
    stop = threading.Event()
    gap = float(interval if interval is not None else HEARTBEAT_INTERVAL_SECONDS)

    def _loop() -> None:
        # 先刷一次，避免"刚拿到锁就进入长批"这段空窗。
        heartbeat_lock(lock_dir, note="seed import heartbeat")
        while not stop.wait(gap):
            if not heartbeat_lock(lock_dir, note="seed import heartbeat"):
                # 锁已易主或消失 → 本进程不再持有，停止刷新（不抢写）。
                return

    t = threading.Thread(target=_loop, name="seed-heartbeat", daemon=True)
    t.start()
    return {"thread": t, "stop": stop}


def _stop_heartbeat(handle) -> None:
    """停止看门狗线程（失败静默 —— 收尾不应影响主流程结论）。"""
    if not handle:
        return
    try:
        handle["stop"].set()
        handle["thread"].join(timeout=2.0)
    except Exception:  # noqa: BLE001
        pass


def lock_status(lock_dir: Path | None = None) -> dict:
    """锁的只读状态（供诊断与界面显示）。"""
    d = lock_dir or config.data_dir()
    lp = d / "seed_init.lock"
    if not lp.exists():
        return {"held": False, "path": str(lp)}
    info = read_lock(lp)
    age = _lock_age(lp, info)
    owner = int(info.get("pid") or 0)
    return {
        "held": True,
        "path": str(lp),
        "pid": owner,
        "alive": _pid_alive(owner) if owner else False,
        "age_seconds": None if age is None else int(age),
        "stale_seconds": default_stale_seconds(),
        "legacy": bool(info.get("legacy")),
        "heartbeat_at": str(info.get("heartbeat_at") or ""),
        "started_at": str(info.get("started_at") or ""),
    }


def _lock_age(path: Path, info: dict) -> float | None:
    """锁的"新鲜度"，以 ``heartbeat_at`` 为准；取不到则退 mtime。

    为什么优先心跳而不是 mtime：刷新心跳用的是原子替换，会产生**新文件**，
    mtime 自然更新；但若某次写失败（磁盘满），mtime 会停在旧值而任务
    还在跑。心跳字段是显式事实，mtime 只是副产物。
    """
    hb = str((info or {}).get("heartbeat_at") or "")
    if hb:
        try:
            t = datetime.fromisoformat(hb)
            return max(0.0, (datetime.now(t.tzinfo) - t).total_seconds())
        except ValueError:
            pass
    try:
        return max(0.0, time.time() - path.stat().st_mtime)
    except OSError:
        return None


def release_lock(lock_dir: Path | None = None) -> None:
    """释放初始化锁（失败静默——锁的清理不应影响主流程）。"""
    d = lock_dir or config.data_dir()
    try:
        (d / "seed_init.lock").unlink(missing_ok=True)
    except OSError:
        pass
