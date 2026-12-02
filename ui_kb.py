"""知识库管理界面：状态探测、种子初始化、索引体检与恢复。

职责
----
本模块只负责**知识库这一件事**的界面：当前索引状态、种子资料初始化、
索引一致性体检与从备份恢复。资料上传与文件清单在 ``views/knowledge.py``
（那里是页面编排），这里是被它调用的能力。

设计要点
--------
- **只读盘点先行**：任何"开始初始化"之前，一步都不调用嵌入接口。
- Streamlit 每次交互都从头重跑脚本，故"是否已确认""是否正在跑"必须放进
  ``session_state``，再加一层文件锁兜底多标签页。
- 门禁在界面与后端**各拦一次**：界面负责说清"为什么不能导"，
  后端（``app/seed.py``）负责"即使界面被绕过也拦得住"。
- 索引一旦检出不一致，**先停止写入**再给恢复入口 —— 不默默继续写坏已有资料。
"""
from __future__ import annotations

from html import escape
from pathlib import Path

import streamlit as st

from onboarding import friendly_error
import config

def kb_available() -> bool:
    from app.kb import META_FILE, VECTOR_FILE
    return VECTOR_FILE.exists() and META_FILE.exists()


# ---------------------------------------------------------------------------
# 索引状态读取的**缓存层**（2026-11-25 页面简化重构任务书 §九 · 性能优化）
# ---------------------------------------------------------------------------
# 为什么需要（全部为实测数据，非推测）：
#   · ``meta.json`` 实测 **68 MB**（80,246 块 / 286 份），
#     ``indexed_files()`` 每次完整 ``json.loads`` 耗时 **0.52–0.73 s**；
#   · ``fts_status()`` 需要 ``count()`` 全表扫描，首次 **2.33 s**、其后 0.70 s；
#   · 而知识库页**一次渲染就调用它们 3–5 次**
#     （``_index_overview`` / ``render`` / ``_file_table`` / ``_upload_long_term`` /
#      ``_index_status_and_repair``）—— 切到知识库页因此要等 3–4 秒。
#
# 缓存键 = **文件指纹 (mtime_ns, size)**，不是 TTL。理由（任务书 §九.6）：
#   §九.6 明确"不能为了追求速度而展示过期数据或破坏原有功能"。
#   TTL 会制造一个"入库后 N 秒内仍读到旧值"的窗口；而 mtime+size 是
#   **内容相关**的 —— 入库写完 ``meta.json`` 的瞬间指纹就变，下一次读直接
#   拿到新数据，**不存在任何过期窗口**。这比 TTL 既更快又更正确。
#
# ⚠️ 不改数据来源：缓存函数体内部仍是 ``app.kb`` 的原始实现（只读、
#    不触碰切块 / 向量 / FTS 机制），任务书 §七 的"不修改知识库索引逻辑"依旧成立。


def _file_stamp(path) -> tuple[str, int, int]:
    """单个文件的指纹 ``(路径, mtime_ns, size)``；不存在或读不到时回退 ``(路径, 0, 0)``。

    ⚠️ 用 ``mtime_ns``（纳秒）而不是 ``mtime``（秒）：秒级精度下，同一秒内
    的两次写入会得到相同指纹，缓存就**不会失效**（会读到旧数据）。纳秒
    精度在实际文件系统上足以区分两次入库。

    ⚠️ **指纹里必须带路径**（2026-12-02 公网部署引入）：本函数是本模块
    10 个 ``st.cache_data`` 缓存函数的**唯一缓存键来源**（见 ``index_stamp`` /
    ``backup_dir_stamp`` / ``_seed_stamp``）。而 ``st.cache_data`` 的缓存是
    **跨浏览器会话共用**的进程级缓存 —— 会话级数据隔离下两个会话的
    ``meta.json`` 是两个不同文件，只按 ``(mtime_ns, size)`` 判等时，"同秒写入、
    字节数相同"的两份文件会撞成同一个键，**A 会话会看到 B 会话的资料清单**。
    带上路径后天然互不碰撞，且**所有下游缓存自动跟着隔离**，无需逐个改签名。
    """
    stamp_path = str(path)
    try:
        st_ = path.stat()
        return (stamp_path, st_.st_mtime_ns, st_.st_size)
    except OSError:
        return (stamp_path, 0, 0)


def index_stamp() -> tuple:
    """索引状态读数的缓存键：``meta.json`` + ``kb_fts.db`` 两个文件的指纹。

    ⚠️ 两个文件都要：``indexed_files()`` / ``kb_file_rows()`` 只依赖 ``meta.json``，
    而 ``fts_status()`` 还依赖 ``kb_fts.db``（它要 count 关键词索引）。
    统一取两者的组合，任何一个变化都让缓存失效——宁可多重算一次，
    也不让"关键词索引刚重建完、页面还显示旧块数"这种事发生。
    """
    from app.kb import META_FILE
    from app.kb_fts import FTS_FILE
    return (_file_stamp(META_FILE), _file_stamp(FTS_FILE))


@st.cache_data(show_spinner=False)
def _indexed_files_cached(stamp: tuple) -> list[str]:
    """缓存实现（``stamp`` 只作缓存键，函数体不读它）。"""
    from app.kb import indexed_files
    return list(indexed_files())


def indexed_files() -> list[str]:
    """索引里已有的文件名列表（**带缓存**，供界面显示）。

    语义与 ``app.kb.indexed_files()`` 完全一致，只是走了一层指纹缓存。
    界面统一从这里取，不要直接 import ``app.kb`` 的那个（那会绕过缓存）。
    """
    return _indexed_files_cached(index_stamp())


@st.cache_data(show_spinner=False)
def _kb_file_rows_cached(stamp: tuple, limit: int) -> list[dict]:
    """缓存实现（见 :func:`kb_file_rows` 的原始实现说明）。

    ⚠️ 2026-11-27：改为走 ``app.kb.load_meta()``（**指纹缓存**）而不是自己
    ``json.loads`` 全量 65 MB。两层缓存叠加是**刻意**的：``st.cache_data``
    跨 rerun 复用，``load_meta`` 在同一进程内跨模块复用 —— 后者让
    "本模块缓存被清掉"时不必再付一次 0.9 s 的全量解析。
    语义逐字不变（仍是按 filename 统计块数）。
    """
    from app.kb import load_meta
    try:
        metas = load_meta()
    except Exception:  # noqa: BLE001 - 读取失败不应让页面崩
        return []
    counts: dict[str, int] = {}
    order: list[str] = []
    for m in metas:
        fn = m.get("filename", "")
        if not fn:
            continue
        if fn not in counts:
            counts[fn] = 0
            order.append(fn)
        counts[fn] += 1
    rows = [{"文件名": fn, "类型": _kind_of(fn), "块数": counts[fn]}
            for fn in sorted(order)]
    return rows[:limit] if limit and limit > 0 else rows


@st.cache_data(show_spinner=False)
def _meta_chunk_count_cached(stamp: tuple) -> int:
    """缓存实现：索引总块数（``= len(meta.json)``）。"""
    from app.kb import chunk_count
    return int(chunk_count())


def meta_chunk_count() -> int:
    """索引总块数（**带指纹缓存**，数字与 ``app.kb.chunk_count()`` 逐字同源）。

    ⚠️ 2026-11-29 首屏提速（实测数据驱动）
    -------------------------------------
    首页那条「知识库　已入库 N 份 · M 块」原先取 ``kb_fts_status()["vector_chunks"]``。
    看 ``app/kb.py:fts_status`` 的赋值处可知：``vector_chunks`` 就是
    ``kb.chunk_count()``（= ``len(meta.json)``）；而 ``fts_status()`` **顺带**
    还要去 ``kb_fts.db``（197 MB）做一次 ``count(*)`` 全表扫描——实测首次
    **1.43 s**。

    也就是说：首页为了显示一个"块数"，白等了一次**关键词索引全表扫描**，
    而首页从不显示 ``fts_chunks`` / 对齐状态（那两项是知识库页的职责）。

    故首页改走本函数：**数字同源同义**（都是 ``len(meta.json)``，且共用
    ``app.kb.load_meta`` 的指纹缓存，一次解析两份页面共用），但不再付那次
    全表扫描。知识库页仍走 ``kb_fts_status()``——它要看对齐状态，该付的照付。
    """
    from app.kb import META_FILE
    return _meta_chunk_count_cached(_file_stamp(META_FILE))


@st.cache_data(show_spinner=False)
def _kb_fts_status_cached(stamp: tuple) -> dict:
    """缓存实现：关键词索引状态（失败时返回安全空状态）。"""
    try:
        from app.kb import fts_status
        return dict(fts_status())
    except Exception as exc:  # noqa: BLE001 - 状态查询失败不应影响界面
        return {"available": False, "in_sync": True, "fts_chunks": 0,
                "vector_chunks": 0, "backend": "-", "hint": "", "error": str(exc)[:80]}


#: 文件类型展示（按扩展名归类）。只做**展示用**归类，不改切块/索引机制。
_KIND_BY_EXT = {
    "pdf": "PDF 文献", "docx": "Word 文档", "doc": "Word 文档",
    "md": "Markdown", "txt": "文本", "rtf": "RTF",
    "xlsx": "Excel", "xls": "Excel", "csv": "CSV",
    "pptx": "PPT", "ppt": "PPT",
}


def _kind_of(name: str) -> str:
    """由文件名扩展名推导展示类型（无扩展名 → "文件"）。"""
    _, _, ext = (name or "").rpartition(".")
    return _KIND_BY_EXT.get(ext.lower(), "文件") if ext else "文件"


def kb_file_rows(limit: int = 0) -> list[dict]:
    """已入库资料的**只读**清单（文件名 / 类型 / 块数）——**带缓存**。

    ⚠️ 数据来源是索引元数据 ``meta.json``（``app.kb.META_FILE``），**只读**，
    不触碰切块 / 向量 / FTS 任何机制（计划书 §四 明令"不得修改知识库数据结构、
    不得重建索引"）。

    ⚠️ **入库时间**：索引元数据里**没有**这个字段（只有 filename/doc_id/page/
    chunk_index/text）。按项目"不臆造"的纪律，**不伪造**入库时间——页面上
    如实不显示该列，也不拿文件系统 mtime 冒充（那可能被复制/同步改写，
    不是"入库时刻"）。

    ``limit`` > 0 时只取前 N 份（供概览/预览用）。
    """
    return _kb_file_rows_cached(index_stamp(), limit)


def kb_fts_status() -> dict:
    """关键词索引状态（**带缓存**；查询失败时返回安全空状态，不让界面崩）。"""
    return _kb_fts_status_cached(index_stamp())


def invalidate_index_cache() -> None:
    """主动清掉索引状态缓存（入库 / 重建索引 / 恢复备份后调用）。

    ⚠️ 正常情况下**不需要**手动调用——指纹会自己变。但入库流程里
    ``st.rerun()`` 紧接着发生，而同一进程内的缓存键在文件写完那一刻就已变化，
    所以仍会自动失效。此函数提供给"写入后立即读同一页面"的场景做双保险，
    以及给测试提供"强制回源"的手段。
    """
    _indexed_files_cached.clear()
    _kb_file_rows_cached.clear()
    _kb_fts_status_cached.clear()
    _kb_snapshot_cached.clear()
    # ⚠️ 2026-11-26 新增的两个缓存也要清：否则入库后同一轮 rerun 内
    #    它们仍返回旧值（`index_diagnosis` 会报旧块数、`_meta_names_cached`
    #    会漏掉刚入库的文件）。这两个名字定义在本函数之后的区域，
    #    但**函数体在调用时求值**，故引用合法（不会 NameError）。
    _index_diag_cached.clear()
    _meta_names_cached.clear()


# ---------------------------------------------------------------------------
# 索引体检 / 备份名单的**缓存层**（2026-11-26 聊天界面重塑任务书 §四 · 切换性能）
# ---------------------------------------------------------------------------
# 为什么必须加（全部为实测数据，非推测）：
#   · ``kb.inspect_index()`` 单次 **1.04 s** —— 拆解：``json.loads`` 65 MB
#     ``meta.json`` **686 ms** + ``np.load`` 313 MB ``vectors.npy`` **147 ms**；
#   · ``kb.list_backups()`` 单次 2–9 ms（读若干 manifest.json，轻）；
#   · 而知识库页**一次渲染调用 ``inspect_index()`` 3 次**
#     （``render_backups`` / ``_render_index_health`` / ``kb_snapshot``）
#     ⇒ 合计约 **3.1 s**，其中只有 1 次走过缓存（``kb_snapshot``），
#     另 2 次是裸调用 —— 这就是「科研助手 ↔ 知识库」切换卡顿的**主因**
#     （阶段 0 实测：整页数据读取 1612 ms，见
#      ``tests/_run/kb_path_profiler.py``）。
#
# 缓存键同样用**文件指纹**（与上面那组一致，理由见 ``_file_stamp``）。
# ⚠️ 备份名单的指纹要**把备份目录也纳入**：新增一份备份是**新建目录**，
#    ``meta.json``/``kb_fts.db`` 的 mtime 可能完全不变 ⇒ 只按那两个文件做键
#    会读到过期的备份列表（下架后回滚点不出现，是**静默错误数据**）。
#    目录自身的 mtime 在增删子项时会更新，故一并纳入。


def backup_dir_stamp() -> tuple:
    """备份根目录的指纹（``(路径, mtime_ns, size, 子项个数)``）。

    目录 ``st_size`` 在新文件系统上不可靠，故另取**子项个数**参与指纹 ——
    增删任一备份都会改变它。
    ⚠️ 与 :func:`_file_stamp` 同理，**路径必须进指纹**：会话级隔离下不同会话的
       备份目录是两个不同目录，只按时间/大小判等会跨会话命中同一条缓存。
    """
    try:
        from app.kb import backup_dir
        d = backup_dir()
        if not d.exists():
            return (str(d), 0, 0, 0)
        st_ = d.stat()
        n = sum(1 for _ in d.iterdir())
        return (str(d), st_.st_mtime_ns, st_.st_size, n)
    except OSError:
        return ("", 0, 0, 0)


@st.cache_data(show_spinner=False)
def _index_diag_cached(stamp: tuple) -> dict:
    """缓存实现：索引体检结果（``stamp`` 只作缓存键，函数体不读它）。"""
    from app.kb import inspect_index
    try:
        return dict(inspect_index())
    except Exception as exc:  # noqa: BLE001 - 体检失败不该让页面崩
        return {"exists": False, "readable": False, "consistent": False,
                "vector_rows": 0, "meta_rows": 0, "dim": 0,
                "problem": "inspect_failed", "message": str(exc)[:120]}


def index_diagnosis() -> dict:
    """索引体检（**带缓存**）。

    语义与 ``app.kb.inspect_index()`` 完全一致，只是走了一层指纹缓存。
    界面统一从这里取；直接 import ``app.kb`` 的那个会绕过缓存（单次 1 s）。
    """
    return _index_diag_cached(index_stamp())


@st.cache_data(show_spinner=False)
def _backups_cached(stamp: tuple) -> list[dict]:
    """缓存实现：备份名单（``stamp`` 只作缓存键）。"""
    from app.kb import list_backups
    try:
        return list(list_backups())
    except Exception:  # noqa: BLE001 - 名单读不到按"无备份"处理，页面自行给提示
        return []


def backup_list() -> list[dict]:
    """备份名单（**带缓存**，新的在前）。键含备份目录指纹，新增备份会立即失效。

    ⚠️ 名字刻意不叫 ``backups()``：本模块多处有名为 ``backups`` 的**局部变量**
    （``render_backups`` / ``_render_index_health``），同名函数会被局部变量遮蔽，
    读起来也分不清"这是缓存入口还是本地列表"。
    """
    return _backups_cached(backup_dir_stamp())


def invalidate_backup_cache() -> None:
    """清掉备份名单缓存（``create_backup`` / ``restore_index`` 之后的双保险）。

    ⚠️ **刻意不清** :func:`verify_backup_cached` 的缓存。它的键是**该备份目录的
    内容指纹**（逐文件 ``mtime_ns``+``size``），与父目录增删无关：恢复操作只会
    新增一份备份，不会改写任何**既有**备份的内容 ⇒ 既有键的结论依然成立，
    不存在过期窗口。反之若一并 clear，恢复后紧接着的 rerun 会白付一次
    532 ms 的全量 SHA256 —— 花钱买不到正确性。
    """
    _backups_cached.clear()


# ---------------------------------------------------------------------------
# 备份**完整性校验**的缓存层（2026-11-26 · 交付面 #413 · 切页性能）
# ---------------------------------------------------------------------------
# 为什么必须加（实测，非推测 —— 四段探针 `tests/_run/probe_four_segment.py`）：
#   · 连续切页热态端到端 **761.8 ms**，其中页面 Python 渲染 **596.6 ms**；
#   · 而 `render_backups` 单块 **526.87 ms = 页面 Python 的 88.3%**；
#   · 再往下拆：该块其余部分（`backup_list` / `index_diagnosis`）已走指纹缓存，
#     真正的开销是第 790 行的 `kb.verify_backup()` **每次渲染都对默认选中
#     的备份做全量 SHA256** —— 实测 **532.3 ms / 577.3 MB**
#     （`vectors.npy` 305.5 MB + `meta.json` 63.5 MB + `kb_fts.db` 208.3 MB）。
#   ⇒ 结论：这**不是 Streamlit/DataGrid 的框架级问题**，是本项目代码问题，可修。
#
# 缓存键 = 该备份目录的**内容指纹**（目录名 + 逐文件 ``(name, mtime_ns, size)``）。
#   ⚠️ 为什么不能照搬 :func:`_file_stamp` 只取 ``(mtime_ns, size)``：
#      备份里的三个大文件是 ``shutil.copy2`` 从**同一批源文件**复制来的，
#      mtime 被保留 ⇒ 两份不同备份的同名文件 mtime/size **完全可能相同**，
#      只按它们做键会让两个备份点**共用一份校验结论（串号）**。
#      把**目录名**一并纳入即可区分；同一备份被改动则该文件指纹变化而自动失效。
#   ⚠️ 备份目录由 ``create_backup`` 创建后**只读不变**（不再被写入），
#      故这是**内容相关**的键，与 TTL 不同，**不存在过期窗口** ——
#      与本模块其余缓存（``_index_diag_cached`` 等）同一设计原则。
#
# ⚠️ **安全边界（必须写明）**：本缓存只影响**界面上的"完整性校验"提示文案**。
#   真正写盘的 :func:`app.kb.restore_index` 内部**仍然自己调一次全量
#    ``verify_backup``**（``app/kb.py:976``，未改动）—— 指纹缓存**绕不过**
#    那道门。因此即便出现"同尺寸篡改"这种指纹理论盲区，最坏结果也只是
#    按钮可点、点下去被后端拒绝，**绝不会把损坏备份写回索引**。

def backup_content_stamp(path) -> tuple:
    """单份备份的**内容指纹**：``(目录路径, 逐文件 (名字, mtime_ns, size) 元组)``。

    见上方说明：必须含**目录名**，否则不同备份点会串号（静默错误数据）。
    """
    d = Path(path)
    try:
        names = sorted(p.name for p in d.iterdir() if p.is_file())
    except OSError:
        return (str(d), ())
    return (str(d), tuple((n,) + _file_stamp(d / n) for n in names))


@st.cache_data(show_spinner=False)
def _verify_backup_cached(stamp: tuple, path: str) -> tuple[bool, str]:
    """缓存实现：备份完整性校验（``stamp`` 只作缓存键，函数体不读它）。

    ⚠️ 这里刻意用 ``kb_mod.verify_backup(...)`` 的**调用形式**：一是缓存实现
    仍走 ``app.kb`` 的原始逻辑（本模块不复制、不重写校验算法）；二是
    ``tests/app_test.py`` 有一条源码级断言，检查界面层确实调用了后端校验
    入口（见该文件「恢复前调用 verify_backup 校验完整性」）。改名成
    ``from app.kb import verify_backup`` 会让那条守卫**误判为漏了安全门**。
    """
    from app import kb as kb_mod
    try:
        ok, msg = kb_mod.verify_backup(path)
    except Exception as exc:  # noqa: BLE001 - 校验异常按"不可用"处理，页面不崩
        return False, f"校验异常：{type(exc).__name__}: {str(exc)[:80]}"
    return bool(ok), str(msg)


def verify_backup_cached(path) -> tuple[bool, str]:
    """备份完整性校验（**带内容指纹缓存**）。语义与 ``app.kb.verify_backup`` 一致。

    界面统一从这里取；直接 import ``app.kb`` 的那个会绕过缓存（单次 532 ms）。
    """
    return _verify_backup_cached(backup_content_stamp(path), str(path))


def clear_backup_verify_cache() -> None:
    """强制清掉校验缓存（仅供测试"强制回源"用；正常流程**不需要**调）。

    正常失效靠指纹自动完成；恢复操作也**不必**清（见
    :func:`invalidate_backup_cache` 的说明）。
    """
    _verify_backup_cached.clear()


@st.cache_data(show_spinner=False)
def _kb_snapshot_cached(stamp: tuple) -> dict:
    """缓存实现：知识库现状快照（文件名集合 / 块数 / 一致性 / 中文说明）。

    ⚠️ ``inspect_index()`` 实测 **1.04 s**（``json.loads`` 65 MB
    ``meta.json`` ≈686 ms + ``np.load`` 313 MB ``vectors.npy`` ≈147 ms），
    ``chunk_count()`` 又是**另一次** 65 MB 解析。网站知识采集页每次渲染都会
    走到这里，是本轮第二个被消掉的重复开销。

    ⚠️ 2026-11-26（任务书 §四）**再做一次减法**：原先这里连着调用
    ``kb.indexed_files()`` + ``kb.chunk_count()`` + ``kb.inspect_index()``
    —— 前两个各解析一遍 65 MB meta，第三个**又**解析一遍。
    三份数据其实同源，故改成**只解析一次**：

        · ``chunks``  ← ``diag["meta_rows"]``（``chunk_count()`` 的定义就是
                        ``len(json.loads(meta.json))``，与它同义，
                        见 ``app/kb.py::chunk_count`` 的实现）；
        · ``names``   ← 复用同一次体检的 meta 视图（见下方 ``_meta_names``）；
        · ``consistent`` / ``message`` ← ``diag``。

    ⚠️ **只读**：仍然不触碰任何文件，也不改 ``inspect_index`` 的实现。
    ⚠️ 语义逐字段不变（names / chunks / consistent / message），调用方零改动。
    """
    out: dict = {"names": set(), "chunks": 0, "consistent": True, "message": ""}
    try:
        from app import kb
        # 走带缓存的体检入口，与 render_backups / _render_index_health 共用同一份结果
        info = _index_diag_cached(index_stamp())
        out["chunks"] = int(info.get("meta_rows") or 0)
        out["consistent"] = bool(info.get("consistent"))
        out["message"] = str(info.get("message") or "")
        out["names"] = _meta_names_cached(index_stamp())
    except Exception as exc:  # noqa: BLE001 - 状态读不到不该让页面崩
        out["message"] = str(exc)[:120]
    return out


@st.cache_data(show_spinner=False)
def _meta_names_cached(stamp: tuple) -> set:
    """索引里的去重文件名集合（**带缓存**；只解析一次 ``meta.json``）。

    与 ``app.kb.indexed_files()`` 的返回**语义一致**（去重、排序后的文件名），
    但这里返回 ``set``（调用方 ``kb_snapshot`` 就是拿它做集合比对）。
    """
    from app.kb import indexed_files
    try:
        return {str(x) for x in indexed_files()}
    except Exception:  # noqa: BLE001
        return set()


def kb_snapshot() -> dict:
    """知识库现状快照（**带缓存**；供"是否已在库"的权威比对与安全提示）。"""
    return _kb_snapshot_cached(index_stamp())


# ---------------------------------------------------------------------------
# 种子知识库初始化（阶段五A）
# ---------------------------------------------------------------------------
# 设计要点：
# - **只读盘点**先行。未点"开始初始化"之前，一步都不调用嵌入接口。
# - Streamlit 每次交互都会**从头重跑脚本**，所以"是否已确认""是否正在跑"
#   必须放进 session_state；再加一层文件锁兜底多标签页。
# - 门禁在界面与后端**各拦一次**：界面负责"显示清楚为什么不能导"，
#   后端（app/seed.py）负责"即使界面被绕过也拦得住"。

def _seed_stamp() -> tuple:
    """种子盘点的缓存键：清单 + 状态 + 正文目录，三者指纹的组合。

    为什么要带上**目录**指纹：``app.seed.resolve_file`` 找不到
    ``filename_planned`` 时会在 ``seed/files/`` 里**按前缀扫目录**，因此
    "用户手动往目录里放了一份正文"会改变盘点结果 —— 而清单与状态文件都没变。
    目录自身的 mtime 在**增删文件**时必然变化（NTFS 语义），并入键即可覆盖。
    """
    from app import seed as seed_mod
    return (_file_stamp(seed_mod.manifest_file()),
            _file_stamp(seed_mod.state_file()),
            _file_stamp(seed_mod.files_dir()))


@st.cache_data(show_spinner=False)
def _seed_plan_cached(stamp: tuple) -> dict | None:
    """缓存实现：种子资料盘点（见 :func:`_seed_snapshot` 说明）。"""
    try:
        from app import seed as seed_mod
        return seed_mod.plan()
    except FileNotFoundError:
        return None
    except Exception:  # noqa: BLE001 - 盘点失败不应让界面崩
        return None


def _seed_snapshot() -> dict | None:
    """种子资料盘点（失败时返回 None，由调用方给安全提示）。

    ⚠️ 2026-11-29 性能：``app.seed.plan()`` 实测 **16 ms/次**（它要为每条候选
    资料 ``resolve_file`` —— 文件不存在时还要**扫一遍目录**，30 条资料就是
    30 次目录扫描），而侧栏每次 rerun 都要这份盘点。故加一层
    :func:`_seed_stamp` 指纹缓存。语义不变：清单/状态/正文目录任一变化即失效，
    不存在过期窗口（原因见 :func:`_seed_dir_stamp`）。
    """
    return _seed_plan_cached(_seed_stamp())


def render_seed_init() -> None:
    """侧栏「种子知识库」区域：未初始化 / 初始化前 / 初始化中 / 完成 / 已就绪。"""
    from app import seed as seed_mod

    snap = _seed_snapshot()
    if snap is None:
        st.caption("未找到种子清单（seed/manifest.json）。")
        return

    est = snap["estimate"]
    already = snap["already"]
    todo = snap["importable"]
    blocked = snap["blocked_by_license"]
    missing = snap["missing_file"]

    # ---- 状态一：已有资料导入过 → "已就绪" ----
    if already and not todo:
        st.success("知识库已就绪")
        st.caption(f"种子资料已导入 {len(already)} 份"
                   + (f"，{len(blocked)} 份因许可待核被跳过" if blocked else ""))
        with st.expander("查看资料与导入状态", expanded=False):
            _render_seed_table(snap)
            v = seed_mod.verify_indexes()
            st.caption(f"索引：向量 {v['vector_chunks']} 块 · 关键词 {v['keyword_chunks']} 块 · "
                       + ("已对齐" if v["in_sync"] else "**未对齐**（可在下方重建关键词索引）"))
        if snap["failed"]:
            if st.button("重试失败的资料", key="seed_retry_done"):
                _run_seed_init(snap, only=[i.seed_id for i in snap["failed"]])
        return

    # ---- 状态二：发现可用种子资料，等待用户确认 ----
    if todo:
        st.info(f"发现可用种子资料 {len(todo)} 份，是否初始化知识库？")
    elif missing:
        st.warning("种子资料清单已就绪，但**正文文件尚未下载**。")
    else:
        st.caption("没有可导入的种子资料。")

    with st.expander("查看资料清单 / 许可状态 / 预计工作量", expanded=not already):
        _render_seed_table(snap)
        st.markdown("**预计工作量**")
        # 关键口径：``files``（= estimated_requests）**包含尚需下载的资料** ——
        # 它们下载成功后一定会被嵌入，所以必须计入，不能显示成 0。
        st.caption(
            f"本次将产生嵌入的资料 {est['files']} 份"
            f"（其中已在本地 {est['files_ready']} 份 · **需先下载 {est['files_to_download']} 份**）"
        )
        chunks_txt = f"预计文本块约 {est['estimated_chunks']} 个"
        if est["chunks_unknown_files"]:
            chunks_txt += f"（另有 {est['chunks_unknown_files']} 份清单未登记页数，块数无法估算）"
        st.caption(f"{chunks_txt} · 预计嵌入请求 {est['estimated_requests']} 次（逐文件一次）")
        # 分批后**真正的 HTTP 调用次数**与文件数不再相同，必须分开显示 ——
        # 否则用户按"文件数"去核对请求数会以为出错了。同时把限速参数亮出来，
        # 让"为什么这么慢"有据可查（限速是有意的保守策略，不是卡住了）。
        if est.get("estimated_api_calls"):
            st.caption(
                f"分批提交：每批最多 {est['embed_batch_size']} 块 → "
                f"实际接口调用约 **{est['estimated_api_calls']} 次**；"
                f"每分钟 token 预算 {est['embed_tpm_budget']}（超出则等待下一个时间窗口）"
            )
        st.caption(f"嵌入模型：`{est['model']}`"
                   + ("" if est["configured"] else "（**尚未配置**，导入会失败）"))
        if not est["configured"]:
            st.warning("嵌入通道尚未配置，请先在「配置」中填写后再初始化。")
        st.caption(f"预计值为**估算**：{est['chunks_basis']}。"
                   "若实际处理份数超过上面的数字，程序会暂停并再次向你确认。")
        if est["missing_files"]:
            st.caption(f"另有 {len(est['missing_files'])} 份许可已通过但正文未下载，"
                       "初始化时会先尝试自动下载（下载本身不消耗嵌入额度）。")
        if est["no_source"]:
            st.caption(f"另有 {len(est['no_source'])} 份许可已通过、正文缺失且无下载地址，"
                       "本次不会处理（需你手动放入 `seed/files/`）。")
        if est["skipped_by_license"]:
            st.markdown("**因许可被跳过的资料**（不会下载、不会导入）")
            for s in est["skipped_by_license"]:
                st.caption(f"· `{s['seed_id']}` {s['title'][:38]}… —— {s['reason']}")

    # ---- 执行按钮：用户确认后才开始 ----
    ready = bool(todo) or bool(missing)
    if st.button("开始初始化知识库", key="seed_go", disabled=not ready,
                 type="primary", width="stretch"):
        _run_seed_init(snap)

    if snap["failed"]:
        st.warning(f"{len(snap['failed'])} 份资料上次导入失败。")
        if st.button("仅重试失败的资料", key="seed_retry", width="stretch"):
            _run_seed_init(snap, only=[i.seed_id for i in snap["failed"]])

    if snap["stale_importing"]:
        st.warning("检测到上次导入未完成的痕迹，本次会重新处理这些资料。")

    _render_index_health()


def _render_index_health() -> None:
    """索引体检与恢复入口（E1/E5）。

    平时不占版面；一旦检出不一致，**先明确告诉用户"已停止写入"**，
    再给出可操作的恢复按钮 —— 而不是默默继续写、把已有资料写坏。

    ⚠️ 2026-11-25 阶段 3（自查发现并修掉的**重复渲染**）：
    本函数原先在"索引正常且有备份"时还会展开一个
    ``索引备份（N 份）`` 的**只读**列表（纯文本、不可操作）。
    阶段 3 在知识库页新增了「备份与恢复」区块（`render_backups()`），
    功能是它的**超集**（可校验、可选点恢复、显示块数差）——
    两者同时渲染会让同一页出现**两个「索引备份」展开框**
    （实测：`索引备份（5 份 · 约 2661 MB）` 与 `索引备份（5 份）`）。
    这正是 #356 抓到的同类缺陷：**同一页出现同名区块**。
    修法：正常态的备份展示**只由 `render_backups()` 承担**，这里删掉；
    异常态的告警与自愈按钮**保留**（那是另一条路径：自动挑"快照时本就自洽"
    的备份做 `repair_index`，与用户手动选点恢复语义不同）。
    """
    from app import kb as kb_mod

    # ⚠️ 2026-11-26 聊天界面重塑任务书 §四：改走**带指纹缓存**的版本
    #    （``index_diagnosis()`` / ``backups()``）。原因：``inspect_index()``
    #    单次 1.04 s，而本函数与 ``render_backups`` / ``kb_snapshot`` 共用同一页，
    #    原先三处各调一次 = 3.1 s。走缓存后同一页内只真正算一次。
    #    语义完全一致（缓存实现内部就是调 ``kb_mod`` 的原始函数），
    #    且**索引文件一变指纹就变**，不存在过期窗口。
    try:
        diag = index_diagnosis()
        backups = backup_list()
    except Exception as exc:  # noqa: BLE001 - 体检异常不应拖垮界面
        st.caption(f"索引体检暂不可用：{str(exc)[:100]}")
        return

    if not diag["exists"]:
        return

    if diag["consistent"] and diag["readable"]:
        # 正常态：只报一行状态，备份展示交给页面上的「备份与恢复」区块
        # （避免同一页出现两个「索引备份」展开框，见 docstring）。
        return

    # ---- 检出问题：明确报告 + 停止写入 + 给出恢复入口 ----
    st.error(f"索引状态异常：{diag['message']}")
    st.caption("为避免把已有资料写坏，**本次已停止向索引写入**。"
               "请先用下面的按钮从备份恢复；若无可用备份，程序不会清空索引。")
    if backups:
        st.caption(f"检测到 {len(backups)} 份备份，最近一份：{backups[0].get('created_at', '?')}")
        if st.button("从最近的完整备份恢复索引", key="seed_restore", width="stretch"):
            ok, msg = kb_mod.repair_index()
            if ok:
                st.success(msg)
            else:
                st.warning(msg)
            st.rerun()
        st.caption("如需**指定其他备份点**（而不是自动挑最近的），"
                   "请用页面上方的「备份与恢复」区块。")
    else:
        st.warning("没有可用备份。原始索引文件已保留，未做任何删除。"
                   "如需重建，请先手动备份 `index/` 目录再删除它。")


# ---------------------------------------------------------------------------
# 资料下架（阶段 3 · 危险操作区）
# ---------------------------------------------------------------------------
# 设计口径（详见 docs/阶段3-知识库管理闭环-设计与风险.md）：
# - **预演先行**：界面主按钮是"预演（不写入）"，真实删除必须再勾选一次确认。
#   后端 `remove_files` 本身默认 `dry_run=True`，界面只是把这个默认值**显式化**，
#   并在它之上加一层"人必须眼过预演结果"的门。两道门**各拦一次**（与种子初始化同构）。
# - **危险操作与常规操作物理分离**：删除在下架区、恢复在备份区，中间不挨着，
#   避免"想恢复却按成删除"（方向相反的两件事）。
# - **回滚点必须当场可见**：删除成功后立刻显示备份名 + 一键回滚，
#   否则"删错了怎么办"没有答案，人就不敢用这个功能。

#: 预演结果在 session_state 里的键（同一次运行/跨 rerun 都读它）。
_OFFER_KEY = "_kb_offers_preview"
#: 确认下架勾选框的键。
_OFFER_CONFIRM_KEY = "_kb_offers_confirm"
#: 待回滚的备份名（删除成功后写入，供"回滚"按钮使用）。
_OFFER_ROLLBACK_KEY = "_kb_offers_rollback"


def _seed_filename_index() -> dict:
    """``filename_planned`` → :class:`app.seed.SeedEntry`（供 R2 联动提示）。

    ⚠️ **只读**，失败一律返回空 dict：种子清单是可选资源，
    它读不到**不能**影响下架这件正经事（铁律：辅助信息缺失不阻塞主流程）。
    """
    try:
        from app import seed as seed_mod
        return {e.filename_planned: e for e in seed_mod.load_entries()
                if e.filename_planned}
    except Exception:  # noqa: BLE001 - 清单缺失/损坏不阻塞下架
        return {}


def _offer_candidates() -> list[dict]:
    """下架候选清单：取索引元数据的**真实**文件名与块数（不臆造）。"""
    return kb_file_rows()


def _render_offers_preview(result: dict, seed_map: dict) -> None:
    """把 ``remove_files(dry_run=True)`` 的返回渲染成"将发生什么"的清单。"""
    n_rm = int(result.get("removed_blocks") or 0)
    if not n_rm:
        st.info("所选资料在索引里都不存在，未发现可下架的内容（未改动任何文件）。")
        if result.get("missing"):
            st.caption("未找到：" + "、".join(f"`{m}`" for m in result["missing"]))
        return

    st.markdown(
        '<div class="ahu-panel">'
        '<div class="ahu-panel-head"><span class="ahu-panel-ico">▤</span>'
        '预演结果（尚未写入）'
        '<span class="ahu-panel-tag">未改动</span></div>'
        f'<div class="ahu-panel-row"><span class="ahu-panel-k">命中资料</span>'
        f'<span class="ahu-panel-v"><b>{len(result["matched"])}</b> 份</span></div>'
        f'<div class="ahu-panel-row"><span class="ahu-panel-k">待删文本块</span>'
        f'<span class="ahu-panel-v"><b>{n_rm}</b> 块</span></div>'
        f'<div class="ahu-panel-row"><span class="ahu-panel-k">下架后</span>'
        f'<span class="ahu-panel-v">{result["total_before"]} 块 → '
        f'<b>{result["total_after"]}</b> 块</span></div>'
        '</div>', unsafe_allow_html=True)

    per = result.get("per_file") or {}
    rows = [{"文件名": fn, "块数": per.get(fn, 0)} for fn in result["matched"]]
    st.dataframe(rows, width="stretch", hide_index=True)

    if result.get("missing"):
        st.warning("以下文件名在索引里**不存在**（可能拼写不同或早已下架）："
                   + "、".join(f"`{m}`" for m in result["missing"]))

    # ---- R2：命中种子清单 → 必须提示"下次初始化会装回来" ----
    planted = [fn for fn in result["matched"] if fn in seed_map]
    if planted:
        st.warning("⚠️ 其中 "
                   + "、".join(f"`{p}`" for p in planted)
                   + f"（共 {len(planted)} 份）**在种子资料清单内** —— "
                   "只删索引，下次点「开始初始化知识库」仍会把它装回来。"
                   "如需永久不再收集，请另行告知（需改动种子清单的许可状态）。")

    st.caption(f"执行时会先自动备份（实测约 0.3 秒）；"
               f"备份份数上限 {_max_backups()}，超出后最旧一份会被自动清理。")


def _max_backups() -> int:
    """备份保留上限（读后端常量，**不硬编码**——改了后端这里自动跟随）。"""
    try:
        from app.kb import MAX_BACKUPS
        return int(MAX_BACKUPS)
    except Exception:  # noqa: BLE001
        return 5


def render_offers() -> None:
    """「资料下架」区块：危险操作，需预演 + 勾选两道门。

    ⚠️ 2026-11-30（第 56 轮 · 任务书 §4「页面只展示状态，改动才弹窗」）：
    本函数现在**只被** ``views/knowledge.py::_offer_dialog`` 调用（弹窗内）。
    ⇒ 原来那层 ``expanded=False`` 的折叠壳**必须打开并改名**，否则用户要在
    弹窗里再点一次才看得见操作，而折叠标题还和弹窗标题重复（"资料下架"
    出现两遍）——正是任务书点名的"标题与折叠框名称重复"。
    ⚠️ 安全门**一道未减**：仍要先勾选、再点「① 预演（不写入）」、预演通过后
    才出现「② 确认下架」。折起来的那一层从来不承担安全职责（它只是隐藏），
    真正的门是预演与勾选。
    """
    from app import kb as kb_mod

    rows = _offer_candidates()
    with st.expander("选择资料 → 预演 → 确认（不改动原件）", expanded=True):
        if not rows:
            st.caption("知识库为空，没有可下架的资料。")
            return

        st.caption("选择要从知识库**下架**的资料：下架后提问不再检索到它们，"
                   "但文件名与块数的**其余部分逐块保留、不错位**。"
                   "全程**不调用嵌入接口**（不消耗额度）。")
        names_all = [r["文件名"] for r in rows]
        picked = st.multiselect(
            "选择要下架的资料（可多选）",
            options=names_all,
            key="kb_offers_pick",
            help="清单与块数取自索引元数据，真实值。",
        )
        total_pick = sum(r["块数"] for r in rows if r["文件名"] in set(picked))
        if picked:
            st.caption(f"已选 **{len(picked)}** 份 · 合计 **{total_pick}** 块 · "
                       f"当前索引 {len(rows)} 份")

        # 门一：预演（默认动作，绝不写盘）
        if st.button("① 预演（不写入）", key="kb_offers_dry",
                     disabled=not picked, width="stretch"):
            try:
                res = kb_mod.remove_files(picked, dry_run=True)
                st.session_state[_OFFER_KEY] = res
                st.session_state[_OFFER_CONFIRM_KEY] = False   # 换了一批选择 → 重新确认
            except Exception as exc:  # noqa: BLE001
                st.session_state.pop(_OFFER_KEY, None)
                st.error(f"预演失败：{friendly_error(exc)}")

        preview = st.session_state.get(_OFFER_KEY)
        if preview and preview.get("requested"):
            _render_offers_preview(preview, _seed_filename_index())

            # 门二：勾选确认（每次预演后都要重新勾）
            if preview.get("removed_blocks"):
                st.checkbox(
                    f"我已核对预演结果，确认下架这 {len(preview['matched'])} 份资料",
                    key=_OFFER_CONFIRM_KEY)
                go = st.button("② 确认下架", key="kb_offers_go", type="primary",
                               disabled=not st.session_state.get(_OFFER_CONFIRM_KEY),
                               width="stretch")
                if go:
                    _do_offers(kb_mod, preview)

        # ---- 回滚点：删除成功后当场可见 ----
        rollback = st.session_state.get(_OFFER_ROLLBACK_KEY)
        if rollback:
            st.divider()
            st.success(f"已下架。回滚点：`{rollback['name']}`"
                       f"（{rollback.get('created_at', '')}）")
            st.caption("若刚才下架错了，可从这里一键回到下架**之前**的状态。")
            if st.button("回滚到删除前", key="kb_offers_rollback_btn",
                         width="stretch"):
                ok, msg = kb_mod.restore_index(
                    kb_mod.backup_dir() / rollback["name"])
                if ok:
                    st.session_state.pop(_OFFER_ROLLBACK_KEY, None)
                    st.session_state.pop(_OFFER_KEY, None)
                    st.success(f"已回滚：{msg}")
                    st.rerun()
                else:
                    st.error(f"回滚失败：{msg}")


def _do_offers(kb_mod, preview: dict) -> None:
    """真正执行下架（``dry_run=False``）。两道防线防重复触发。

    防线一（会话态）：执行前先摘掉确认标志 —— Streamlit 每次交互都从头重跑，
    这里再 ``st.rerun()`` 时下一次运行**不会**再满足"已勾选"条件。

    防线二（回滚点定位）：**不用** ``kb.LAST_COMMIT_BACKUP``（模块级全局）。
    本项目的交付形态是**公网链接**，可能同时有多位访客，各自的删除/入库任务
    都会覆盖那个变量 → 会拿到**别人的**备份名，回滚就滚错状态
    （与第 45 轮取消探针必须用 ``threading.local`` 同源）。
    改为**比对删除前后的备份名单差集**：新增的那一份就是本次的（本地赋值，无共享态）。

    ⚠️ 2026-11-26（任务书 §四 性能优化时的**刻意例外**）：本函数内的
    ``kb_mod.list_backups()`` **保持裸调用、不走** :func:`backup_list` 缓存。
    理由：这里算的是**写入前后的差集**，差集算错会直接把回滚点定位到别人的备份
    （滚错状态、用户丢数据）。虽然缓存键含备份目录指纹、理论上会失效，但
    "理论上"不足以支撑一个**破坏性操作的回滚点**——宁可多花 2–9 ms 读实时名单。
    判据：**关键写路径不依赖缓存，只读展示路径才走缓存。**
    """
    st.session_state[_OFFER_CONFIRM_KEY] = False

    def _names() -> set:
        try:
            return {b["name"] for b in kb_mod.list_backups()}
        except Exception:  # noqa: BLE001 - 名单读不到则不做差集，不影响删除本身
            return set()

    before = _names()
    try:
        res = kb_mod.remove_files(preview["matched"], dry_run=False)
    except Exception as exc:  # noqa: BLE001 - 下架失败必须显示原因，不静默
        st.error(f"下架失败（索引未改动）：{friendly_error(exc)}")
        st.caption("常见原因：既有索引不一致（系统会拒绝在坏数据上做减法）、"
                   "备份写入失败、磁盘空间不足。可先到下方「备份与恢复」检查。")
        return

    if not res.get("removed_blocks"):
        st.info("没有实际删除任何块（可能所选资料已不在索引中）。")
        return

    # ---- 本次删除前的备份 = 名单里**新增**的那一份 ----
    fresh = _names() - before
    st.session_state[_OFFER_KEY] = None
    if fresh:
        newest = sorted(fresh)[-1]
        info = next((b for b in kb_mod.list_backups() if b["name"] == newest), None)
        st.session_state[_OFFER_ROLLBACK_KEY] = info or {"name": newest}

    st.success(f"已下架 {len(res['matched'])} 份 / {res['removed_blocks']} 块；"
               f"索引现 {res['total_after']} 块（下架前 {res['total_before']} 块）。")
    if res.get("missing"):
        st.caption("未找到：" + "、".join(f"`{m}`" for m in res["missing"]))
    if not fresh:
        st.caption("⚠️ 未能定位本次备份（可能是备份目录已满、最旧一份被清理后"
                   "又挤掉了新记录）。删除已完成，请到下方「备份与恢复」核对。")
    st.rerun()


# ---------------------------------------------------------------------------
# 备份与恢复（阶段 3 · 常规区，索引正常时也可见）
# ---------------------------------------------------------------------------

def render_backups() -> None:
    """「备份与恢复」区块：备份列表可校验 / 可恢复（**正常状态下也能用**）。

    与 :func:`_render_index_health` 的分工：那个函数只在**检出异常**时才给恢复按钮，
    本函数让正常状态下也随时能查备份、校验完整性、选点恢复 ——
    因为"想回到某个早先状态"是一个正常需求，不该以索引先坏掉为前提。

    ⚠️ 2026-11-26 任务书 §四：``list_backups()`` / ``inspect_index()`` 改走
    **带指纹缓存**的 :func:`backup_list` / :func:`index_diagnosis`。
    原先本函数是全页**唯一**会加载 65 MB meta 的裸调用点之一（单次 1.04 s）。
    """
    from app import kb as kb_mod

    try:
        backups = backup_list()
        diag = index_diagnosis()
    except Exception as exc:  # noqa: BLE001 - 状态读取失败不应让页面崩
        st.caption(f"备份信息暂不可用：{str(exc)[:100]}")
        return

    if not backups:
        st.caption("暂无备份。索引写入前会自动备份（首次入库时无物可保护，故没有备份）。")
        return

    total_bytes = 0
    for b in backups:
        try:
            total_bytes += sum((Path(b["path"]) / n).stat().st_size
                               for n in (b.get("files") or []))
        except Exception:  # noqa: BLE001 - 个别文件取不到大小不应影响列表
            pass
    size_txt = f"{total_bytes / 1048576:.0f} MB" if total_bytes else "大小未知"

    with st.expander(f"索引备份（{len(backups)} 份 · 约 {size_txt}）", expanded=False):
        st.caption(f"保留最近 {_max_backups()} 份，超出后最旧一份自动清理。"
                   "**恢复会把索引回滚到该时点**，此后入库的资料会消失。")

        cur = int(diag.get("vector_rows") or 0)
        rows = []
        for b in backups:
            rows.append({
                "时间": (b.get("created_at") or "")[:19].replace("T", " "),
                "原因": (b.get("reason") or "")[:34],
                "块数": int(b.get("meta_rows") or 0),
                "完整性": "已登记" if b.get("valid") else "清单损坏",
            })
        st.dataframe(rows, width="stretch", hide_index=True)

        pick = st.selectbox(
            "选择备份点",
            options=[b["name"] for b in backups],
            key="kb_restore_pick",
            format_func=lambda n: next(
                (f"{(b.get('created_at') or '')[:19].replace('T', ' ')} · "
                 f"{int(b.get('meta_rows') or 0)} 块"
                 for b in backups if b["name"] == n), n),
        )
        chosen = next((b for b in backups if b["name"] == pick), None)

        if chosen:
            # ⚠️ 2026-11-26 · 交付面 #413：改走**带内容指纹缓存**的
            #    :func:`verify_backup_cached`。原先是裸调 ``kb_mod.verify_backup``
            #    ⇒ 每次渲染都对默认选中备份做**全量 SHA256**（577 MB / 532 ms），
            #    实测占本页 Python 渲染的 **88.3%**（`render_backups` 526.87 /
            #    页面 596.6 ms），是「科研助手 ↔ 知识库」切页卡顿的真正主因。
            #    缓存实现内部**仍然是** ``kb_mod.verify_backup``（算法零改动）；
            #    键 = 该备份目录内容指纹，备份只读不变 ⇒ 无过期窗口。
            #    写盘那道门在后端 `restore_index` 里**另有一次**独立全量校验，
            #    不受本缓存影响（见 :func:`verify_backup_cached` 上方说明）。
            ok, msg = verify_backup_cached(chosen["path"])
            (st.success if ok else st.error)(f"完整性校验：{msg}")
            target = int(chosen.get("meta_rows") or 0)
            if ok and target != cur:
                st.warning(f"⚠️ 回滚范围：当前 **{cur}** 块 → 该备份 **{target}** 块"
                           f"（相差 **{cur - target:+d}** 块）。"
                           "这期间的入库成果会消失。")

            confirm = st.checkbox(
                f"我已确认要把索引回滚到该备份（{target} 块）",
                key="kb_restore_confirm", disabled=not ok)
            if st.button("从该备份恢复", key="kb_restore_go", type="primary",
                         disabled=not (ok and confirm), width="stretch"):
                # 恢复前把**当前**索引另存一份（后端会自己做，界面如实告知）。
                ok2, msg2 = kb_mod.restore_index(chosen["path"])
                if ok2:
                    st.session_state["kb_restore_confirm"] = False
                    # ⚠️ 恢复是**写操作**：后端会 (a) 回写索引三件套、(b) 另存
                    #    一份"恢复前状态"备份 ⇒ 既改了索引指纹、又改了备份目录。
                    #    两个缓存都必须显式失效：
                    #      · 索引指纹变了 → 三个索引读数缓存本会自动失效，但这里
                    #        同一轮 rerun 内已读过旧值，故一并清掉更稳；
                    #      · 备份目录指纹虽也变了，但**同一轮内**上面已经把备份列表
                    #        读进内存了，不清就会在本次 rerun 里继续用旧列表。
                    invalidate_index_cache()
                    invalidate_backup_cache()
                    st.success(msg2)
                    st.rerun()
                else:
                    st.error(msg2)


def _render_seed_table(snap: dict) -> None:
    """把资料清单渲染成一张紧凑表（seed_id / 许可 / 文件 / 状态）。"""
    from app import seed as seed_mod

    removed_status = seed_mod.STATUS_REMOVED_BY_USER
    rows = []
    for i in snap["items"]:
        if i.imported:
            state = "已导入"
        elif i.seed.verify_status == removed_status:
            # 与「许可待核」分开显示：本类资料的许可**是通过的**，
            # 只因用户指令不再收集。混为一谈会让人以为有版权问题。
            state = "已移除·不再收集"
        elif not i.seed.importable:
            state = "许可待核·已拦截"
        elif not i.has_file:
            state = "待下载"
        else:
            state = "可导入"
        rows.append({
            "seed_id": i.seed_id,
            "许可": i.seed.license_name,
            "许可状态": i.seed.verify_status,
            "文件": "有" if i.has_file else "缺",
            "导入": state,
        })
    st.dataframe(rows, width="stretch", hide_index=True)


def _run_seed_init(snap: dict, only: list[str] | None = None) -> None:
    """执行初始化：先抢锁，再逐文件导入，最后释放锁。

    **锁的意义**：Streamlit 重跑可能让同一段代码被执行多次。锁能保证
    同一时刻只有一个初始化在跑；重复触发时明确提示"另一个正在运行"，
    而不是静默地再消耗一遍额度。
    """
    from app import seed as seed_mod

    # 过期阈值取"与嵌入任务预计时长挂钩"的默认值（≥3600 秒），而不是旧写死的
    # 900 秒：847 页资料按默认限速要跑约 39 分钟，用 15 分钟做阈值会让**活着的**
    # 长任务被判过期，第二个标签页就能接管并从头重复嵌入 3201 块。
    got, why = seed_mod.acquire_lock(lock_dir=config.data_dir(),
                                     stale_seconds=seed_mod.default_stale_seconds())
    if not got:
        st.warning(why or "另一个初始化进程正在运行，请稍候。")
        st.caption("若确认上一次运行已崩溃，可重新点击（崩溃残留的锁会自动接管）。")
        return

    try:
        targets = [i for i in snap["items"] if (not only or i.seed_id in set(only))]
        n_todo = len([i for i in targets
                      if i.seed.importable and (i.has_file or i.seed.download_url)])
        progress = st.progress(0.0, text="准备中…")
        status_line = st.empty()
        counters = {"ok": 0, "fail": 0, "skip": 0}

        def _on_progress(idx, total, item, res, state):
            if res.ok:
                counters["ok"] += 1
            elif res.status == "failed":
                counters["fail"] += 1
            else:
                counters["skip"] += 1
            progress.progress(min(1.0, idx / max(1, total)),
                              text=f"({idx}/{total}) {item.seed_id}")
            status_line.caption(
                f"当前：{item.seed.title[:30]}… · "
                f"成功 {counters['ok']} · 失败 {counters['fail']} · 跳过 {counters['skip']}"
            )

        # 不传 on_exceed：默认行为就是"暂停"，把决定权交回用户 ——
        # 界面提示后用户再点一次，那时预估已按新盘点重算，闸门自然放行。
        # 传 lock_dir：让每批嵌入结束后刷新任务锁心跳（长任务不刷新会被判过期）。
        result = seed_mod.initialize(download=True, only=only,
                                     on_progress=_on_progress,
                                     lock_dir=config.data_dir(),
                                     expected_requests=n_todo)
        progress.progress(1.0, text="完成")

        if result.get("quota_guard", {}).get("paused"):
            # 不用 st.stop()：它抛的是异常，会被下面的 except 捕获并误报成"初始化出错"。
            st.warning(result["quota_guard"]["message"])
            st.caption("已在状态文件中记录本次暂停原因。确认无误后请再次点击初始化。")
            return

        st.success(f"初始化完成：成功 {result['ok_count']} 份"
                   + (f" · 失败 {result['fail_count']} 份" if result["fail_count"] else ""))
        for d in result["downloaded"]:
            if not d["ok"]:
                st.caption(f"· {d['seed_id']} 下载未成功：{d['message']}")
        v = seed_mod.verify_indexes()
        st.caption(f"索引：向量 {v['vector_chunks']} 块 · 关键词 {v['keyword_chunks']} 块"
                   + (" · 已对齐" if v["in_sync"] else " · **未对齐**"))
        if n_todo == 0 and result["ok_count"] == 0:
            st.info("没有需要导入的资料（可能已全部导入）。")
        st.rerun()
    except Exception as exc:  # noqa: BLE001 - 初始化异常要显示给用户，不静默
        st.error(f"初始化出错：{friendly_error(exc)}")
        st.caption("种子初始化需要下载资料并调用嵌入通道；请检查网络与「配置模型通道」中的嵌入设置。")
    finally:
        seed_mod.release_lock(lock_dir=config.data_dir())
