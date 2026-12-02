"""知识库：资料切块 + bge-m3 向量索引 + 余弦检索 + 关键词索引同步。

设计（遵循修订版文档第 5–6 天要求）：
- 资料切成 500–800 字块，每块记录来源文件名与页码；
- 向量存 NumPy 数组，元数据存 JSON，全部本地文件；
- 检索：问题转向量 → 余弦相似度取 Top-K；
- 每个返回段落带「文件名 + 页码」，回答必须附依据，不把模型猜测当知识库事实。

说明：当前版本**不包含重排（rerank）**，Top-K 完全由余弦相似度决定；
后续若要接入 bge-reranker，应在 search() 返回前插入重排步骤。

关键词索引（阶段 1 新增）
-------------------------
除向量索引外，另维护一份**独立**的关键词索引（``app/kb_fts.py``，
落在 ``kb_fts.db``），用于专有名词/缩写的字面检索。两者互不替代：

- 向量索引：``vectors.npy`` + ``meta.json``，语义相似，本模块原有逻辑；
- 关键词索引：``kb_fts.db``，字面命中，由 :func:`build_index` 顺带同步。

同步失败**绝不阻断**向量入库——向量是主索引，关键词是增强。
但失败也不会被吞掉：结果记在 :data:`LAST_FTS_SYNC` 里，并可用
:func:`fts_status()` 查询、:func:`rebuild_fts()` 一键重建（无需重新调用
嵌入接口，因为 ``meta.json`` 里已有全部块信息）。

依赖：嵌入服务 API（EMBEDDING_* 配置项），OpenAI 兼容 /v1/embeddings。
      配置统一经 config.py 读取，不再自行加载 .env。

嵌入调用的安全性（阶段五A 首次真实 Embedding 前的改造）
-------------------------------------------------------
原先本模块把**整份资料的所有块一次性提交**（seed-mat-001 为 212 块 / 约 4.6 万
token 打进一个请求），既可能撞上账户的 TPM 上限，又会因 SDK 的隐式重试在超限时
继续加压，失败粒度还粗到无法定位。

现在实现在独立的 :mod:`app.embed_batch` 里，本模块只负责"怎么发一次请求"：

- **分批**：每批 ≤ ``EMBED_BATCH_SIZE``（默认 40）块，按序调用、按序合并；
- **限速**：进程内共享一个滑动窗口 token 预算（默认 25000/分钟），
  发送前估算、接近预算就等下一个窗口；
- **受控重试**：SDK 隐式重试已**显式关闭**（``max_retries=0``），
  改由本层做有限、可观察的重试（429 尊重 ``Retry-After``）。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import threading
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path

import numpy as np

import config
from app import embed_batch, kb_fts
from app.embed_batch import EmbedBatchError, TokenWindow

DEFAULT_CHUNK_SIZE = 700  # 字，落在文档建议的 500–800 区间
DEFAULT_CHUNK_OVERLAP = 80
DEFAULT_TOP_K = 8

# ---------------------------------------------------------------- 嵌入调用参数
# 三项都可经配置层覆盖（环境变量 / 用户 config.json / 项目 .env）。
# 默认值一律取**保守**侧：慢一点没关系，撞限额/被限流才是真问题。

#: 每批最多提交的文本块数。
DEFAULT_EMBED_BATCH_SIZE = embed_batch.DEFAULT_BATCH_SIZE

#: 每分钟 token 预算（低于常见 L0 账户的 40000，为其他请求预留空间）。
DEFAULT_EMBED_TPM_BUDGET = embed_batch.DEFAULT_TPM_BUDGET

#: 单批最大重试次数（**本层**的受控重试；SDK 自己的重试已关闭）。
DEFAULT_EMBED_MAX_RETRIES = embed_batch.DEFAULT_MAX_RETRIES

#: 单次嵌入请求的超时（秒）。分批后每批都很小，不需要 SDK 默认的 600 秒。
DEFAULT_EMBED_TIMEOUT = 120.0

# 索引文件路径：落在**用户数据目录**而非项目目录。
# 这样分发给他人后不会因为程序目录只读/位置变动而写不进索引；
# 同时保留模块级变量形式——测试会直接覆盖这几个名字指向临时目录。
INDEX_DIR = config.index_dir()
VECTOR_FILE = INDEX_DIR / "vectors.npy"
META_FILE = INDEX_DIR / "meta.json"

# 关键词索引目录必须与向量索引保持一致：测试覆盖 INDEX_DIR 时两个索引
# 一起被隔离，生产环境下二者也永远同处一地（同一目录便于整体备份/迁移）。
kb_fts.set_dir(INDEX_DIR)


def rebind_paths() -> None:
    """按**当前数据作用域**重算 :data:`INDEX_DIR` / :data:`VECTOR_FILE` / :data:`META_FILE`。

    为什么需要这个函数（2026-12-02 公网部署）：
      本模块的三个路径是**模块级常量**，在 ``import`` 那一刻就定死了。而会话级
      数据隔离是"按线程/会话"切换目录的（见 ``config.set_data_scope``）——
      常量不会跟着变，于是第 2 个浏览器会话会读到第 1 个会话的索引，**串扰**。

    为什么是"重绑全局名"而不是"改成函数调用"：
      本模块内部有 47 处直接引用这三个名字，测试与脚本（``ui_kb`` / ``kb_fts`` /
      ``seed`` / ``deploy`` / 各测试套件）也有大量 ``kb.INDEX_DIR`` 形式的引用。
      改成函数会把上百处调用点一起翻新——那属于"借部署之名重写已验收架构"。
      重绑保留了原有的名字与语义，只在**作用域切换时**把它们指向新目录。

    ⚠️ 会顺带清掉 :data:`_META_CACHE`：它按文件"时间戳+大小"缓存，跨会话复用会
       把 A 会话的元数据当成 B 会话的（详见该缓存的注释）。
    """
    global INDEX_DIR, VECTOR_FILE, META_FILE
    new_dir = config.index_dir()
    # ⚠️ **幂等短路必须有**：本函数每次 rerun 都会被调用（``set_data_scope`` 一律发
    #    通知），而它下面的 ``invalidate_meta_cache()`` 会让下一次 ``load_meta()``
    #    重新 json 解析整份 meta.json（本地实测可达 65 MB）。没有这道短路，
    #    等于**每次页面重跑都丢掉一层缓存**，是纯粹的倒退。
    if new_dir == INDEX_DIR:
        return
    INDEX_DIR = new_dir
    VECTOR_FILE = INDEX_DIR / "vectors.npy"
    META_FILE = INDEX_DIR / "meta.json"
    # 关键词索引必须与向量索引同处一地（与上面 import 时的口径完全一致）。
    kb_fts.set_dir(INDEX_DIR)
    # 解析缓存也要清（虽然指纹已带路径，但"换目录后重读"是更保守的纪律）。
    invalidate_meta_cache()


# 会话作用域一变就重绑（订阅式，避免 config ↔ app.kb 循环 import）。
config.on_scope_change(rebind_paths)

#: 最近一次关键词索引同步的结果（供界面与诊断读取）。
#: ``None`` 表示本次进程尚未发生入库；字段见 :func:`_sync_keyword_index`。
LAST_FTS_SYNC: dict | None = None

#: 最近一次 ``_commit_index`` **写前备份**的清单（供调用方报告"备份到哪了"）。
#:
#: 为什么要暴露它：备份的职责**统一由 :func:`_commit_index` 承担**（它是唯一的
#: 正式落盘入口，备份与写入必须紧挨着，中间不能隔着别的代码）。但调用方
#: （如 :mod:`app.embed_stage`）需要把备份名写进自己的报告和 ``commit.json``。
#: 若调用方自己再备份一次，就会**一次提交留两份备份**（``MAX_BACKUPS=5`` 下
#: 连做几次提交就会把更早的有用备份挤掉）。故改为"谁备份、谁记录"，
#: 调用方只读这个变量。
#: ``None`` 表示"尚未发生提交"或"首次入库（无既有索引可备份）"。
LAST_COMMIT_BACKUP: dict | None = None

#: 索引"三件套"的文件名（备份/校验都以此为唯一口径，避免各处硬编码字符串）。
INDEX_FILE_NAMES = ("vectors.npy", "meta.json", "kb_fts.db")

#: 备份目录名（位于 INDEX_DIR 之下，随索引整体迁移）。
BACKUP_DIR_NAME = ".backups"

#: 备份保留数量上限（超出后删除最旧的；防止无限增长）。
MAX_BACKUPS = 5

#: 索引结构版本：写入备份清单，日后格式若变更可据此判断备份兼容性。
INDEX_SCHEMA_VERSION = 1


# ---------------------------------------------------------------- meta 解析缓存
#
# 为什么需要（2026-11-27 · 切页与回复速度优化，全部为实测数据）
# ------------------------------------------------------------
# ``meta.json`` 实测 **65.1 MB / 80246 行**，单次 ``read_text + json.loads``
# 约 **0.9 s**（read 270 ms + loads 635 ms），解析后**常驻内存 ≈ 95 MB**。
# 而同一个进程内、同一份文件被反复全量解析：
#   · 单次 ``hybrid_search``：``chunk_count()`` 调 2 次 + ``search()`` 1 次 = **3 遍**；
#   · 冷启动知识库页一次渲染：**5 遍**（实测 2.5 s，占冷启 4.7 s 的一半以上）；
#   · 单次检索里 45 次 ``read_text`` 中 42 次是小配置文件，真正的 meta 解析是 3 遍。
# ⇒ 这是"重复劳动"，不是"机制必须"。
#
# 安全性依据（**为什么不会读到过期数据**）
# --------------------------------------
# ① 缓存键 = ``(mtime_ns, size)``。本文件**所有**写入路径最终都经
#    ``os.replace(tmp, META_FILE)`` 原子替换（``_write_index_files`` /
#    ``restore_index`` / ``repair_index``），``os.replace`` 必然刷新
#    ``st_mtime_ns`` ⇒ 任何一次落盘都会让指纹改变、缓存立刻失效。
#    不存在"改了文件但指纹没变"的窗口。
# ② 写入路径**不使用**本缓存：``prepare_append`` / ``remove_files``
#    仍各自直接读取（见这两个函数内的调用点），保持"写前必须看到真实现状"。
#    本缓存只服务于**只读**查询。
# ③ 返回的列表**按契约只读**：`search()` 经 ``_fuse_entry`` 新建 dict
#    逐个拷字段（不持有原 dict），``_kb_file_rows_cached`` 只统计不修改。
#    故共享同一份解析结果不会被任何调用方原地改写。
# ④ ``mtime_ns`` 而非 ``mtime``：秒级精度下同一秒内的两次写入会得到相同
#    指纹，缓存就**不会**失效（会读到旧数据）——与 :func:`ui_kb._file_stamp`
#    同一教训。
#
# ⚠️ 只缓存**主索引**（``META_FILE``）的解析结果；显式传入 ``meta_file``
#    的调用（如备份体检）一律走真实读取，不受本缓存影响。

#: 最近一次成功解析的指纹与结果。``None`` 表示本进程尚未解析过。
#:
#: ⚠️ 2026-12-02 公网部署：指纹**必须带文件路径**。会话级数据隔离下，不同会话的
#:    ``meta.json`` 是两个不同文件；只按 ``(mtime_ns, size)`` 判等，两份"同秒写入、
#:    字节数相同"的 meta 会被判成同一份 —— 那就是**跨会话串扰**（A 会话看到 B 会话
#:    的资料清单）。加路径后指纹天然各不相同。
_META_CACHE: tuple[tuple[str, int, int], list[dict]] | None = None


def _meta_stamp() -> tuple[str, int, int]:
    """``META_FILE`` 的指纹 ``(路径, st_mtime_ns, st_size)``；不存在时 ``(路径, 0, 0)``。"""
    stamp_path = str(META_FILE)
    try:
        st_ = META_FILE.stat()
        return (stamp_path, st_.st_mtime_ns, st_.st_size)
    except OSError:
        return (stamp_path, 0, 0)


def load_meta() -> list[dict]:
    """解析并返回 ``meta.json`` 的内容（**带指纹缓存**）。

    语义与 ``json.loads(META_FILE.read_text())`` 完全一致（同为 ``list[dict]``），
    只是同一份未改动的文件**只解析一次**。文件不存在时返回空列表
    （与既有调用点的 "``not exists`` → 空/0" 分支等价）。

    ⚠️ **写入路径请勿使用**：``prepare_append`` / ``remove_files`` 必须读真实
       现状（虽然指纹已保证不失真，但"写前重新读一次"是更保守的纪律）。
    """
    global _META_CACHE
    stamp = _meta_stamp()
    if stamp[1] == 0:          # 文件不存在（stamp[1] 是 mtime_ns）
        return []
    if _META_CACHE is not None and _META_CACHE[0] == stamp:
        return _META_CACHE[1]
    metas = json.loads(META_FILE.read_text(encoding="utf-8"))
    _META_CACHE = (stamp, metas)
    return metas


def invalidate_meta_cache() -> None:
    """主动清空 meta 解析缓存（入库 / 恢复 / 删除后的双保险）。

    ⚠️ 正常情况下**不需要**调用——指纹（``mtime_ns``）会自己失效。
    此函数与 ``ui_kb.invalidate_index_cache()`` 同一设计意图：提供给
    "写后立刻读同一进程"的场景做双保险，以及给测试提供强制回源的手段。
    """
    global _META_CACHE
    _META_CACHE = None


class IndexInconsistentError(RuntimeError):
    """索引不一致且**不允许**继续写入时抛出。

    刻意做成独立异常类型（而非泛用 ``ValueError``）：调用方据此区分
    「数据本身有问题（可重试/需恢复）」与「参数传错了（改代码即可）」，
    界面也能给出"去恢复备份"而不是"检查输入"的提示。
    """


class IndexWriteError(RuntimeError):
    """索引写入过程中失败（备份不可用、落盘失败等），原文件已保留。"""


#: 嵌入返回行数与提交块数不符时的报错文案（格式串：``got`` / ``want``）。
#:
#: 单独提出来有两个原因：① 便于测试**直接断言这个常量**而不是去比对
#: 半截文案；② 让"这道保险为什么存在"有地方写清楚——向量与 meta 错位
#: 是检索里最难发现的静默错误（返回的来源张冠李戴却看起来正常）。
EMBED_ROW_GUARD = (
    "嵌入返回的向量行数（{got}）与提交的文本块数（{want}）不一致，"
    "已放弃写入以免索引错位。请重跑一次；若持续失败，请检查嵌入服务是否异常。"
)


@dataclass
class Chunk:
    doc_id: str          # 文件唯一标识
    filename: str        # 来源文件名
    page: int | None     # 页码（PDF 有，纯文本 None）
    chunk_index: int     # 该文件内第几块
    text: str            # 正文


def embed_settings() -> dict:
    """当前嵌入调用的参数（分批 / 限速 / 超时 / 重试 / 等待上限），供界面与诊断显示。

    全部经 :mod:`config` 读取，因此可用环境变量、用户 ``config.json``
    或项目 ``.env`` 覆盖，不写死在代码里。

    ⚠️ ``total_wait``（整次调用累计等待上限）经此暴露而**不作为
    :func:`embed_texts` 的形参**：全部既有测试与调用方都用**单参数**
    假实现替换 ``kb.embed_texts``（如 ``def fake_embed(texts)``），
    给该函数加关键字参数会一次性打坏 20+ 处隔离手段。故"等待上限"
    只能走**配置**，而非函数签名。
    """
    return {
        "batch_size": max(1, config.get_int("EMBED_BATCH_SIZE",
                                            DEFAULT_EMBED_BATCH_SIZE)),
        "tpm_budget": max(1, config.get_int("EMBED_TPM_BUDGET",
                                            DEFAULT_EMBED_TPM_BUDGET)),
        "max_retries": max(0, config.get_int("EMBED_MAX_RETRIES",
                                             DEFAULT_EMBED_MAX_RETRIES)),
        "timeout": max(1.0, config.get_float("EMBED_TIMEOUT",
                                             DEFAULT_EMBED_TIMEOUT)),
        # 整次调用累计等待上限（秒）。默认 900（免费期放宽）；「快速档」见
        # embed_texts_quick()，它显式传一个更小的值以"快速失败、不卡对话"。
        "total_wait": max(1.0, config.get_float(
            "EMBED_TOTAL_WAIT", embed_batch.DEFAULT_TOTAL_WAIT)),
    }


def _embedding_client() -> "OpenAI":
    """构造嵌入客户端。**显式关闭 SDK 的隐式重试**，并把超时收紧。

    ``max_retries=0`` 是关键：SDK 默认会自己重试 2 次，而重试是**看不见**的
    —— 在"已经 429 了"的时刻继续发请求，只会让限流更严，且调用方无法得知
    到底发了几次、占了多少额度。这里把重试统一交给
    :func:`app.embed_batch.embed_texts_batched` 的受控重试：有限次数、
    尊重 ``Retry-After``、逐批记录、超限即停。

    ⚠️ 2026-11-29 首屏提速：``from openai import OpenAI`` 原在本模块**顶层**
    ——``import openai`` 冷启动 ≈ 2.4 s（``openai.types`` 2.2 s），而首页/切页
    根本不调嵌入接口。改为**函数内延迟导入**（首次真正入库时才付这笔钱）。
    返回类型注解用字符串前向引用，``from __future__ import annotations`` 生效，
    无需为此在顶层导入 SDK。
    """
    from openai import OpenAI  # noqa: PLC0415 - 刻意延迟，勿上提

    base = config.get("EMBEDDING_BASE_URL")
    key = config.get("EMBEDDING_API_KEY")
    model = config.get("EMBEDDING_MODEL")
    if not (base and key and model) or config.is_placeholder(key):
        raise RuntimeError(
            "嵌入通道尚未配置（知识库功能需要）。请在界面侧栏「配置」中填写："
            "嵌入接口地址、API Key、模型名。若暂不使用知识库，可忽略此项。"
        )
    cfg = embed_settings()
    return OpenAI(base_url=base, api_key=key, max_retries=0,
                  timeout=cfg["timeout"]), model


# ---- 进程内共享的限速窗口 ----
# 为什么要共享：同一账户的 TPM 是**账户级**的，不是"每次调用各算一份"。
# 若每次 embed_texts 都新建窗口，那么连续导入两份资料时两份预算会叠加，
# 加总仍然超出账户限额 —— 那等于限速形同虚设。
_WINDOW_LOCK = threading.Lock()
_WINDOW: TokenWindow | None = None
_WINDOW_BUDGET: int = 0


def _shared_window(budget: int) -> TokenWindow:
    """取（或按预算新建）进程内共享的限速窗口。"""
    global _WINDOW, _WINDOW_BUDGET
    with _WINDOW_LOCK:
        if _WINDOW is None or _WINDOW_BUDGET != int(budget):
            _WINDOW = TokenWindow(int(budget))
            _WINDOW_BUDGET = int(budget)
        return _WINDOW


def reset_embed_window() -> None:
    """清空共享限速窗口（测试用；生产一般不需要调用）。"""
    global _WINDOW, _WINDOW_BUDGET
    with _WINDOW_LOCK:
        _WINDOW = None
        _WINDOW_BUDGET = 0


# ---- 嵌入档位：「临时处理（快）」 vs 「知识库入库（可慢）」 ----
# 为什么用 thread-local 而不是给 embed_texts 加参数：
# 全部既有测试与调用方都用**单参数**假实现替换 ``kb.embed_texts``
# （如 ``def fake_embed(texts)``），加关键字参数会一次性打坏 20+ 处隔离手段。
# 线程本地变量让"当前处于哪个档位"对 :func:`embed_texts` 可见，
# 而**沿用一个字的签名不变**。
#
# 两条路径的语义（用户 2026-11-21 明确）：
#   · 知识库入库 —— 大量文件、长期存储，**可慢**（默认 :data:`embed_batch.DEFAULT_TOTAL_WAIT`）
#   · 对话框粘贴临时处理 —— 必须**快**，超时宁可如实失败也不卡住对话
#                              （:data:`embed_batch.QUICK_TOTAL_WAIT`）
_EMBED_PROFILE = threading.local()


def _quick_profile_active() -> bool:
    return bool(getattr(_EMBED_PROFILE, "quick", False))


@contextmanager
def quick_embed_profile():
    """「临时处理」档：本次调用链内的嵌入用**短等待 + 快速失败**。

    只影响当前线程（Streamlit 每次 rerun 在各自线程/上下文里执行），
    退出时**必定还原**（即使中途抛异常）。
    """
    previous = getattr(_EMBED_PROFILE, "quick", False)
    _EMBED_PROFILE.quick = True
    try:
        yield
    finally:
        _EMBED_PROFILE.quick = previous


@contextmanager
def embed_progress(on_batch):
    """「知识库入库」档：把逐批进度回调透传给嵌入层（供界面显示"第 N/M 批"）。

    同样走线程本地（不改 :func:`embed_texts` 签名）。``on_batch`` 收到的是
    :mod:`app.embed_batch` 的批次信息字典，含 ``batch`` / ``total_batches`` /
    ``done_chunks`` / ``total_chunks`` / ``status``。
    """
    previous = getattr(_EMBED_PROFILE, "on_batch", None)
    _EMBED_PROFILE.on_batch = on_batch
    try:
        yield
    finally:
        _EMBED_PROFILE.on_batch = previous


#: 最近一次嵌入运行中，服务端**实际**报告的 token 用量（诊断用）。
#: 与 ``embed_batch.estimate_tokens`` 的估算值刻意分开记录 ——
#: 实测下来估算偏高 29%~75%（保守是有意的），但"估算"与"实际"必须都能拿到，
#: 否则无法回答"这一批到底花了多少额度"。
#: 结构：``{"prompt_tokens": int, "total_tokens": int, "reported_batches": int}``，
#: 服务端未返回 usage 时 ``prompt_tokens`` 为 0（如实，不编造）。
LAST_EMBED_USAGE: dict | None = None


def embed_texts(texts: list[str], *, batch_size: int | None = None,
                token_budget: int | None = None,
                on_batch=None) -> np.ndarray:
    """批量转向量，返回 shape=(n, dim) 的 float32 数组。

    **分批 + 限速 + 受控重试**，实现在 :mod:`app.embed_batch`：

    1. 按 ``EMBED_BATCH_SIZE``（默认 40 块）分批，必要时再按 token 预算切细；
    2. 每批发送前先向**进程内共享**的滑动窗口申请 token 额度，不够就等
       下一个窗口（单批与整次调用都有等待上限，不做无限等待）；
    3. 429 / 超时 / 5xx 做有限重试（429 优先尊重 ``Retry-After``），
       400 / 401 / 403 等参数与凭据类错误**不盲目重试**；
    4. 按批序合并，并校验总行数与每批数量、维度 —— 任一步不符即拒绝返回。

    **任一最终失败都抛异常且不返回数组**，因此调用方（:func:`build_index`）
    不会拿到半截结果，也就不可能写出"只含部分文本块"的索引。

    逐批状态记在 :data:`app.embed_batch.LAST_EMBED_RUN`（有问题时可查
    "第几批失败、重试几次、等了多久"），其中**不含密钥、不存正文**。
    """
    texts = list(texts or [])
    if not texts:
        # 空输入不发请求（历史行为：返回形状 (0,) 的空数组，调用方自行判断）
        return np.zeros((0,), dtype=np.float32)

    cfg = embed_settings()
    bs = int(batch_size if batch_size is not None else cfg["batch_size"])
    budget = int(token_budget if token_budget is not None else cfg["tpm_budget"])
    client, model = _embedding_client()

    global LAST_EMBED_USAGE
    usage_seen = {"prompt_tokens": 0, "total_tokens": 0, "reported_batches": 0}

    def call_one(batch: list[str]):
        resp = client.embeddings.create(model=model, input=batch)
        # 顺带记账服务端**实际**报告的 token 用量（只读 resp.usage，
        # 缺失即跳过，绝不影响向量返回路径）。
        usage = getattr(resp, "usage", None)
        if usage is not None:
            pt = getattr(usage, "prompt_tokens", None)
            tt = getattr(usage, "total_tokens", None)
            if isinstance(pt, int):
                usage_seen["prompt_tokens"] += pt
                usage_seen["reported_batches"] += 1
            if isinstance(tt, int):
                usage_seen["total_tokens"] += tt
        return [d.embedding for d in resp.data]

    try:
        # 按档位选等待上限：「临时处理」用短限快速失败，「入库」用配置的耐心值。
        total_wait = (embed_batch.QUICK_TOTAL_WAIT if _quick_profile_active()
                      else cfg["total_wait"])
        # 进度回调：调用方显式传入的优先；否则用 embed_progress() 装的线程本地回调。
        # 二者若都要（显式 + 上下文），显式那个负责转发，此处只取其一即可 ——
        # 生产中入库路径走 embed_progress，测试/其它调用方按需显式传。
        effective_on_batch = on_batch or getattr(_EMBED_PROFILE, "on_batch", None)
        return embed_batch.embed_texts_batched(
            texts, call_one=call_one, batch_size=bs, token_budget=budget,
            max_retries=cfg["max_retries"], window=_shared_window(budget),
            total_wait=total_wait, on_batch=effective_on_batch,
        )
    finally:
        LAST_EMBED_USAGE = dict(usage_seen)


def chunk_pdf(path: str | Path, chunk_size: int = DEFAULT_CHUNK_SIZE,
              overlap: int = DEFAULT_CHUNK_OVERLAP) -> list[Chunk]:
    """按页提取 PDF 文本并切块，每块带页码。"""
    import pymupdf

    path = Path(path)
    doc = pymupdf.open(stream=path.read_bytes(), filetype="pdf")
    chunks: list[Chunk] = []
    try:
        for pno in range(doc.page_count):
            text = (doc[pno].get_text("text") or "").strip()
            if not text:
                continue
            for i, piece in enumerate(_split_text(text, chunk_size, overlap)):
                chunks.append(Chunk(
                    doc_id=path.name, filename=path.name, page=pno + 1,
                    chunk_index=i, text=piece,
                ))
    finally:
        doc.close()
    return chunks


def chunk_text_file(path: str | Path, chunk_size: int = DEFAULT_CHUNK_SIZE,
                    overlap: int = DEFAULT_CHUNK_OVERLAP) -> list[Chunk]:
    """纯文本/Markdown 切块，无页码。"""
    path = Path(path)
    raw = path.read_text(encoding="utf-8", errors="ignore")
    return [
        Chunk(doc_id=path.name, filename=path.name, page=None, chunk_index=i, text=piece)
        for i, piece in enumerate(_split_text(raw.strip(), chunk_size, overlap))
    ]


def chunk_upload(name: str, data: bytes, chunk_size: int = DEFAULT_CHUNK_SIZE,
                 overlap: int = DEFAULT_CHUNK_OVERLAP) -> list[Chunk]:
    """从上传文件的 bytes 直接切块（不落盘），供界面投喂使用。

    支持格式与解析通道
    ------------------
    ============  ==========================================================
    .pdf           pymupdf，逐页提取，**块带页码**
    .docx          ``app.utils.docx_text``（OOXML 段落）
    .xlsx          OOXML：sharedStrings + 各 sheet 单元格（行转文本）
    .pptx          OOXML：各 slide 的 ``<a:t>`` 文本（不含母版占位语）
    .doc           CFB → FIB → piece table；内容实为 RTF 时走 RTF 抽取
    .xls           CFB → BIFF8（SST 共享字符串 + 单元格记录）
    .ppt           CFB → PowerPoint Document 流内 Slide 容器的 TextAtom
    .csv           标准库 csv（先做编码探测）
    .rtf           简化 RTF 纯文本抽取
    .txt / .md     按 UTF-8 解码（其它编码交由上层预处理）
    ============  ==========================================================

    提取失败一律抛 :class:`app.utils.docx_text.DocxError` 或
    :class:`app.utils.office_text.OfficeError`（两者都带稳定 ``code``），
    由上层转成安全文案；**绝不**返回半截乱码充当成功结果。

    ⚠️ 2026-11-22 扩展：原先只支持 .pdf/.docx/.txt/.md，站点采集到的 Office
    资料只能标「不支持」。现新增 6 类格式，**既有 4 类行为逐字未变**。
    """
    lower = name.lower()
    if lower.endswith(".pdf"):
        import pymupdf
        doc = pymupdf.open(stream=data, filetype="pdf")
        out: list[Chunk] = []
        try:
            for pno in range(doc.page_count):
                text = (doc[pno].get_text("text") or "").strip()
                if not text:
                    continue
                for i, piece in enumerate(_split_text(text, chunk_size, overlap)):
                    out.append(Chunk(name, name, pno + 1, i, piece))
        finally:
            doc.close()
        return out
    if lower.endswith(".docx"):
        from app.utils.docx_text import extract_docx_text
        raw = extract_docx_text(data).strip()
    elif lower.endswith(_OFFICE_CHUNK_EXTS):
        # Office / 表格 / RTF：交给共享提取模块（含体积与解压上限、格式按内容判定）
        from app.utils.office_text import extract_office_text
        raw = extract_office_text(name, data).strip()
    else:
        # md / txt
        raw = data.decode("utf-8", errors="ignore").strip()
    return [Chunk(name, name, None, i, piece)
            for i, piece in enumerate(_split_text(raw, chunk_size, overlap))]


#: 走 :func:`app.utils.office_text` 提取的扩展名（.docx 单独走 docx_text，
#: 以**保持既有行为逐字不变**）。单一来源：从 office_text 的能力表派生，
#: 避免"这里列了、那边没实现"的口径漂移。
def _office_chunk_exts() -> tuple[str, ...]:
    from app.utils.office_text import SUPPORTED_EXTS
    return tuple(sorted(SUPPORTED_EXTS - {".docx"}))


_OFFICE_CHUNK_EXTS = _office_chunk_exts()


def _normalize(vectors: np.ndarray) -> np.ndarray:
    """按行做 L2 归一化，零范数行保持原样（全 0 向量不会污染检索）。"""
    norms = np.linalg.norm(vectors, axis=1, keepdims=True)
    return vectors / np.where(norms == 0, 1, norms)


def _is_normalized(vectors: np.ndarray, tol: float = 1e-3) -> bool:
    """判断索引是否已归一化（旧索引为未归一化，需兼容）。"""
    if vectors.size == 0:
        return True
    norms = np.linalg.norm(vectors, axis=1)
    return bool(np.all(np.abs(norms - 1.0) < tol))


def _split_text(text: str, size: int, overlap: int) -> list[str]:
    """按长度切块，优先在标点/换行处断开，块间保留 overlap 字重叠。

    空白输入返回空列表 —— 否则空文件会切出一个空块进入索引，
    既占位置又可能被检索命中，属污染。
    """
    text = (text or "").strip()
    if not text:
        return []
    if len(text) <= size:
        return [text]
    out: list[str] = []
    start = 0
    while start < len(text):
        end = min(start + size, len(text))
        if end < len(text):
            window = text[start:end]
            # 优先找靠后的自然断点
            cut = max(window.rfind("。"), window.rfind("\n"), window.rfind("；"))
            if cut > size // 2:
                end = start + cut + 1
        out.append(text[start:end].strip())
        if end >= len(text):
            break
        start = max(end - overlap, start + 1)
    return [c for c in out if c]


@dataclass
class AppendState:
    """``append=True`` 时"写前体检 + 同名去重"的结果（阶段五A·可恢复嵌入新增）。

    单独成型的理由：体检**必须发生在嵌入之前**（E1 —— 索引不自洽时一次
    请求都不发，额度零消耗）。而可恢复的分批嵌入要在体检之后、嵌入之后
    才落盘，中间隔着可能长达数十分钟的循环。于是把"体检结论"物化成一个
    显式对象传递，避免"体检过了"这件事只能靠时序隐式保证。
    """

    metas: list[dict] = field(default_factory=list)
    vectors: "np.ndarray | None" = None
    vector_rows: int = 0
    meta_rows: int = 0
    dim: int = 0
    existed: bool = False

    def baseline(self) -> dict:
        """用于"提交前比对基线"的只读摘要（不含任何向量数据）。"""
        return {"existed": bool(self.existed), "vector_rows": int(self.vector_rows),
                "meta_rows": int(self.meta_rows), "dim": int(self.dim)}


def prepare_append(chunks: list[Chunk]) -> AppendState:
    """写前体检 + 同名去重，返回 :class:`AppendState`（**只读体检，不写任何文件**）。

    append 时只要**任一**索引文件已在盘上，就必须先体检：
    半缺失（只有 vectors 或只有 meta）同样属于"不可在其上追加"的状态，
    不能因为"另一个文件不存在"就跳过检查直接走重建路径 —— 那等于
    悄悄把已有资料换成新块（静默丢弃）。

    **不一致时报错并停止**（:class:`IndexInconsistentError`），绝不用
    ``min()`` 截断后继续写。调用方据此在**嵌入之前**就放弃，额度零消耗。
    """
    state = AppendState()
    if not (VECTOR_FILE.exists() or META_FILE.exists()):
        return state

    diag = inspect_index()
    if not diag["consistent"]:
        raise IndexInconsistentError(
            "既有索引不自洽，已停止写入以保护数据：" + diag["message"]
            + "｜可用 restore_index() 从最近备份恢复，或删除索引目录后重建。"
        )
    if not diag["readable"]:
        raise IndexInconsistentError(
            "既有索引无法读取，已停止写入以保护数据：" + diag["message"]
            + "｜请先用 restore_index() 恢复备份。"
        )

    existing = json.loads(META_FILE.read_text(encoding="utf-8"))
    old_vectors = np.load(VECTOR_FILE)
    # 同名文件去重：移除将要重新入库的文件的旧块
    incoming_names = {c.filename for c in chunks}
    keep = [i for i, m in enumerate(existing) if m.get("filename") not in incoming_names]
    existing = [existing[i] for i in keep]
    old_vectors = old_vectors[keep]

    state.metas = existing
    state.vectors = old_vectors
    state.vector_rows = int(diag["vector_rows"])
    state.meta_rows = int(diag["meta_rows"])
    state.dim = int(diag["dim"])
    state.existed = True
    return state


def build_index(chunks: list[Chunk], *, append: bool = False) -> int:
    """生成向量并写入本地索引文件，返回【当前索引总块数】。

    append=True 时追加入库：同名文件先移除旧块（避免重复投喂导致重复引用），
    再追加新块；append=False 时整体重建。

    本函数只做两件事：**调生产嵌入接口**、把结果交给 :func:`_commit_index`。
    落盘段被抽走（阶段五A·可恢复嵌入）是为了让"可恢复的分批嵌入"
    （:mod:`app.embed_stage`）能**拿已有的向量**走同一条落盘路径 ——
    否则它只能自己复制一份备份/落盘/FTS 同步逻辑，两处必然分叉。

    写入安全性（阶段五A 修复 E1/E5）
    --------------------------------
    1. **写前体检**：先检查既有索引是否自洽（行数、维度、可读性）。
       不一致时 **明确报错并停止写入**（:class:`IndexInconsistentError`），
       **绝不用 ``min()`` 截断后继续写** —— 那等于静默丢弃已有资料。
    2. **写前备份**：把三件套备份到 ``index/.backups/<时间戳>/``，
       并记录 SHA256 清单。备份不完整时**不继续写入**。
    3. **原子替换**：向量与 meta 都先写 ``.tmp`` 再 ``os.replace``，
       避免"写一半"的文件留在盘上。

    注意：``vectors.npy`` 与 ``meta.json`` 是**两个独立文件**，
    分别原子替换 **不等于** 整体事务 —— 两步之间仍可能中断。
    因此备份 + 写前体检是必需的补偿手段，而不是可选项。

    嵌入侧的全有或全无（阶段五A 分批改造新增）
    -------------------------------------------
    向量化走 :func:`embed_texts`（分批 + 限速 + 受控重试），它有两条保证：

    - **任一最终失败即抛异常、不返回数组**；
    - 成功时返回的行数与传入块数**逐行对应**。

    :func:`_commit_index` 在拿到数组后**再核对一次** :data:`EMBED_ROW_GUARD`
    所述的行数（防御式，即使将来嵌入层被替换也能拦住），核对通过才进入
    备份与落盘。写盘这一段在整份资料的最后，前面没有任何"部分落盘"的路径
    —— 因此**不存在"只写入部分文本块"的索引**。

    向量写入成功后会**顺带同步关键词索引**。同步失败不影响本次入库结果
    （向量是主索引），失败详情记入 :data:`LAST_FTS_SYNC`，可用
    :func:`rebuild_fts` 事后修复。
    """
    if not chunks:
        raise ValueError("没有可索引的文本块")

    # ---- 体检在嵌入之前：不自洽就一次请求都不发（额度零消耗）----
    state = prepare_append(chunks) if append else AppendState()
    raw_vectors = embed_texts([c.text for c in chunks])
    return _commit_index(chunks, raw_vectors, append=append,
                         append_state=state,
                         reason=f"build_index(append={append}) 前：{len(chunks)} 新块")


def _commit_index(chunks: list[Chunk], raw_vectors, *, append: bool = False,
                  reason: str = "", append_state: AppendState | None = None) -> int:
    """把**已有**的向量与元数据落盘，返回【当前索引总块数】。

    与 :func:`build_index` 的分工：本函数**不做任何嵌入调用**，
    只负责"把给定的向量安全地写进索引"这一段。因此它同时服务两条路径：

    - ``build_index``：向量刚刚由 :func:`embed_texts` 算出；
    - ``app.embed_stage``：向量来自暂存目录（此前已逐批嵌入完成）。

    安全机制一条不动（这是 E1/E5 的落点）：

    1. 行数核对（:data:`EMBED_ROW_GUARD`）—— 行错位是最难发现的静默错误；
    2. 维度一致性 —— 混维拼接出来的是废数据；
    3. **写前备份，备份失败即拒写**；
    4. ``.tmp`` + ``os.replace`` 原子替换；
    5. 关键词索引**全量**同步（失败如实记录，不阻断）。

    ``append_state``：:func:`prepare_append` 的体检结论。传 ``None`` 且
    ``append=True`` 时会在**此处**补做体检 —— 这条兜底路径的体检发生在
    嵌入之后（对本函数而言无所谓，向量是调用方给的），故新代码应显式传。
    """
    if not chunks:
        raise ValueError("没有可索引的文本块")

    if append_state is None:
        append_state = prepare_append(chunks) if append else AppendState()

    # ---- 防御式核对（EMBED_ROW_GUARD）----
    # 嵌入层已保证"失败不返回、返回即逐行对应"，这里再确认一次行数：
    # 向量与 meta 一旦错位，检索会返回**看似正常但张冠李戴**的出处，
    # 属于最难被发现的静默错误。宁可在这里报错重跑，也不写进索引。
    if int(np.asarray(raw_vectors).shape[0]) != len(chunks):
        raise IndexWriteError(
            EMBED_ROW_GUARD.format(got=int(np.asarray(raw_vectors).shape[0]),
                                   want=len(chunks))
        )

    new_vectors = _normalize(raw_vectors)
    old_vectors = append_state.vectors
    existing = append_state.metas

    if old_vectors is not None and len(old_vectors):
        # ---- 维度一致性：旧库与新块必须同维，否则拼接出来的是废数据 ----
        if int(old_vectors.shape[1]) != int(new_vectors.shape[1]):
            raise IndexInconsistentError(
                f"向量维度不一致：旧索引 {old_vectors.shape[1]} 维 / "
                f"本次 {new_vectors.shape[1]} 维。通常是更换了嵌入模型所致，"
                "拼在一起会让检索结果不可信。请删除索引目录后重建，"
                "或换回原嵌入模型。"
            )
        # 旧索引若为未归一化版本，先归一化再拼接，保证全库量纲一致
        old_vectors = _normalize(old_vectors)
        vectors = np.vstack([old_vectors, new_vectors])
        metas = existing + [asdict(c) for c in chunks]
    else:
        vectors = new_vectors
        metas = [asdict(c) for c in chunks]

    INDEX_DIR.mkdir(parents=True, exist_ok=True)

    # ---- 写前备份：备份不可用就不写（宁可不动，也不能把好数据写坏） ----
    # 只要盘上已有索引就备份——整库重建（append=False）同样是"修改正式索引"，
    # 重建前那份同样值得留档（重建脚本写错时能退回来）。
    # 首次入库（索引不存在）无物可保护，故跳过。
    #
    # 这里是**正式提交前备份的唯一发生地**（2026-11-20 收敛）：本函数是唯一
    # 的正式落盘入口，备份必须与写入紧挨着，中间不能隔着别的代码——否则
    # "备份成功后、写入前"的窗口里数据可能已被改动，备份就不再是那份数据。
    # 调用方（embed_stage）通过 :data:`LAST_COMMIT_BACKUP` 读结果，不自行备份，
    # 避免一次提交留下两份备份。
    global LAST_COMMIT_BACKUP
    LAST_COMMIT_BACKUP = None
    had_index = VECTOR_FILE.exists() or META_FILE.exists()
    if had_index:
        note = reason or f"build_index(append={append}) 前：{len(chunks)} 新块"
        try:
            LAST_COMMIT_BACKUP = create_backup(reason=note)
        except Exception as exc:  # noqa: BLE001 - 备份失败一律视为不可写
            raise IndexWriteError(
                f"索引备份失败，已放弃写入以免破坏原索引："
                f"{type(exc).__name__}: {str(exc)[:120]}"
            ) from exc

    _write_index_files(vectors, metas)

    # ---- 关键词索引同步（失败不阻断向量入库，但如实记录）----
    global LAST_FTS_SYNC
    LAST_FTS_SYNC = _sync_keyword_index(metas)
    return len(metas)


def _write_index_files(vectors: np.ndarray, metas: list[dict]) -> None:
    """把向量与元数据**各写 .tmp 再原子替换**（两步之间仍可能中断，故需备份兜底）。

    先写向量、后写 meta 的顺序保持不变 —— 因为 :func:`search` 已有
    "向量行数 > meta 行数"的读侧护栏，该方向的中间态是**可读**的；
    反过来则会让检索读到不存在的向量。
    """
    v_tmp = VECTOR_FILE.with_name(VECTOR_FILE.name + ".tmp")
    m_tmp = META_FILE.with_name(META_FILE.name + ".tmp")
    try:
        # 用文件对象而非路径：np.save 见路径不以 .npy 结尾会**自动追加** .npy，
        # 那样临时文件名就不是我们要 replace 的那个了。
        with open(v_tmp, "wb") as fh:
            np.save(fh, vectors)
        m_tmp.write_text(json.dumps(metas, ensure_ascii=False, indent=2),
                         encoding="utf-8")
        os.replace(v_tmp, VECTOR_FILE)
        os.replace(m_tmp, META_FILE)
    finally:
        for t in (v_tmp, m_tmp):
            try:
                if t.exists():
                    t.unlink()
            except OSError:
                pass
    # ---- 写后立刻失效 meta 解析缓存（2026-11-27）----
    # ⚠️ 这是**双保险**，不是唯一防线：正常情况下 ``os.replace`` 已刷新
    #    ``st_mtime_ns``，指纹自然变化、缓存自动失效。但有一条真实边界：
    #    ``restore_index`` 用 ``shutil.copy2`` 恢复备份会**保留原 mtime**，
    #    若备份与当前文件的 (mtime_ns, size) 恰好相同，指纹就**看不出来**。
    #    显式清空把这种理论窗口也一并关掉 —— 写路径绝不能读到旧 meta。
    invalidate_meta_cache()


# ---------------------------------------------------------------- 索引体检


def inspect_index(meta_file: Path | None = None,
                  vector_file: Path | None = None) -> dict:
    """只读体检：判定既有索引是否自洽、可读。

    只读，**不修改任何文件**。返回结构：

    - ``exists``：索引文件是否存在
    - ``readable``：两个文件是否都能读出来（npy 可 load / json 可 parse）
    - ``consistent``：行数是否一致
    - ``vector_rows`` / ``meta_rows`` / ``dim``：实际数值
    - ``problem``：机器可读的问题标签（``""`` 表示无问题）
    - ``message``：中文说明（供界面直接展示）
    """
    mf = Path(meta_file) if meta_file else META_FILE
    vf = Path(vector_file) if vector_file else VECTOR_FILE

    out = {
        "exists": mf.exists() or vf.exists(),
        "readable": True,
        "consistent": True,
        "vector_rows": 0,
        "meta_rows": 0,
        "dim": 0,
        "problem": "",
        "message": "",
    }

    # ---- 文件缺失：只有一半索引也算"存在但不完整" ----
    only_v = vf.exists() and not mf.exists()
    only_m = mf.exists() and not vf.exists()
    if only_v or only_m:
        missing = "meta.json" if only_v else "vectors.npy"
        present = "vectors.npy" if only_v else "meta.json"
        out.update(readable=False, consistent=False, problem="half_missing",
                   message=f"索引不完整：只有 {present}，缺少 {missing}。"
                           "（可能是首次写入中途中断）")
        return out

    if not vf.exists() and not mf.exists():
        out.update(problem="", message="索引尚未建立（空库）")
        return out

    # ---- 可读性 ----
    vectors = None
    meta = None
    try:
        vectors = np.load(vf)
    except Exception as exc:  # noqa: BLE001 - 损坏的 npy 报错类型多样
        out.update(readable=False, consistent=False, problem="vector_corrupt",
                   message=f"vectors.npy 无法读取（{type(exc).__name__}: {str(exc)[:80]}）")
        return out
    try:
        # ⚠️ 只有"主索引 + 默认路径"才走指纹缓存（2026-11-27）：显式传入
        #    ``meta_file``（备份体检、临时目录）时**必须**读真实文件，
        #    否则会拿主索引的结果去校验另一个文件——那是静默串号。
        if meta_file is None and mf == META_FILE:
            meta = load_meta()
            if not isinstance(meta, list):
                raise ValueError("meta.json 顶层不是列表")
        else:
            meta = json.loads(mf.read_text(encoding="utf-8"))
            if not isinstance(meta, list):
                raise ValueError("meta.json 顶层不是列表")
    except Exception as exc:  # noqa: BLE001 - 损坏的 json 报错类型多样
        out.update(readable=False, consistent=False, problem="meta_corrupt",
                   message=f"meta.json 无法解析（{type(exc).__name__}: {str(exc)[:80]}）")
        return out

    v_rows = int(vectors.shape[0]) if vectors.ndim == 2 else int(vectors.size)
    v_dim = int(vectors.shape[1]) if vectors.ndim == 2 else 0
    m_rows = len(meta)
    out.update(vector_rows=v_rows, meta_rows=m_rows, dim=v_dim)

    if v_rows != m_rows:
        direction = "向量多于 meta" if v_rows > m_rows else "meta 多于向量"
        out.update(consistent=False, problem="row_mismatch",
                   message=f"行数不一致：向量 {v_rows} 行 / meta {m_rows} 条（{direction}）")
        return out

    out["message"] = f"索引自洽：{v_rows} 块 / {v_dim} 维"
    return out


# ---------------------------------------------------------------- 备份与恢复


def backup_dir() -> Path:
    """备份根目录（``<索引目录>/.backups``）。"""
    return INDEX_DIR / BACKUP_DIR_NAME


#: 暂存目录名（可恢复分批嵌入的任务暂存区，位于 ``INDEX_DIR`` 之下）。
#: 与正式三件套同处一地但**互不干扰**：``create_backup`` 只复制
#: :data:`INDEX_FILE_NAMES` 里的三个名字，暂存区不会被当成索引备份。
STAGING_DIR_NAME = ".staging"


def staging_root() -> Path:
    """可恢复嵌入的暂存根目录（``<索引目录>/.staging``）。

    **必须是函数而不是模块常量**：``INDEX_DIR`` 会在测试里被整体覆盖成临时
    目录（现有 5 套阶段五测试都靠这个机制做隔离）。若把暂存根写成模块级
    常量，测试覆盖 ``INDEX_DIR`` 时暂存目录仍会指向正式库 —— 那就等于
    在隔离测试里偷偷动了正式数据。照 :func:`backup_dir` 的写法照抄即可。
    """
    return INDEX_DIR / STAGING_DIR_NAME


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    try:
        with open(path, "rb") as fh:
            for blk in iter(lambda: fh.read(1 << 20), b""):
                h.update(blk)
    except OSError:
        return ""
    return h.hexdigest()


def create_backup(reason: str = "", *, keep: int = MAX_BACKUPS) -> dict:
    """把索引三件套备份到带时间戳的目录，并写入 SHA256 清单。

    返回清单字典；**任何一步失败都抛异常** —— 调用方据此放弃写入。
    这样"备份失败"与"备份成功"是两个可判定的状态，不存在"大概备份了"的中间态。

    只备份 :data:`INDEX_FILE_NAMES` 里的文件：
    **绝不纳入 history.db**（那是对话历史，与知识库索引无关，
    混进索引恢复操作会把用户的聊天记录一起回滚）。
    """
    root = backup_dir()
    root.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    dest = root / stamp
    dest.mkdir(parents=True, exist_ok=True)

    files: list[dict] = []
    for name in INDEX_FILE_NAMES:
        src = INDEX_DIR / name
        if not src.exists():
            continue
        dst = dest / name
        shutil.copy2(src, dst)
        # 复制后立即校验：解决"copy 成功但内容不符"的不确定
        src_sha, dst_sha = _sha256_file(src), _sha256_file(dst)
        if not src_sha or src_sha != dst_sha:
            raise OSError(f"备份校验失败：{name}（源 {src_sha[:12]} / 备份 {dst_sha[:12]}）")
        files.append({"name": name, "size": dst.stat().st_size, "sha256": dst_sha})

    if not files:
        raise OSError("没有可备份的索引文件（三件套均不存在）")

    diag = inspect_index()
    manifest = {
        # 备份**目录名**（= 时间戳）。调用方（embed_stage 的 restore_hint、
        # 界面的恢复入口）需要它才能拼出可执行的 restore_index 路径；
        # 只给 created_at 不够 —— 它按秒截断，无法唯一反推目录名。
        "name": stamp,
        "created_at": datetime.now().astimezone().replace(microsecond=0).isoformat(),
        "reason": reason,
        "schema_version": INDEX_SCHEMA_VERSION,
        "index_consistent": bool(diag["consistent"]),
        "vector_rows": diag["vector_rows"],
        "meta_rows": diag["meta_rows"],
        "dim": diag["dim"],
        "files": files,
    }
    (dest / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    _prune_backups(keep)
    return manifest


def _prune_backups(keep: int = MAX_BACKUPS) -> int:
    """只保留最近 ``keep`` 份备份（防止无限增长）。返回删除的份数。"""
    root = backup_dir()
    if not root.exists():
        return 0
    dirs = sorted([d for d in root.iterdir() if d.is_dir()], key=lambda p: p.name)
    removed = 0
    for d in dirs[:-keep] if keep > 0 else dirs:
        try:
            shutil.rmtree(d)
            removed += 1
        except OSError:
            pass
    return removed


def list_backups() -> list[dict]:
    """列出全部备份（新的在前），供界面选择恢复点。"""
    root = backup_dir()
    if not root.exists():
        return []
    out: list[dict] = []
    for d in sorted([p for p in root.iterdir() if p.is_dir()],
                    key=lambda p: p.name, reverse=True):
        mf = d / "manifest.json"
        info = {"name": d.name, "path": str(d), "valid": False}
        try:
            m = json.loads(mf.read_text(encoding="utf-8"))
            info.update({"created_at": m.get("created_at", ""),
                         "reason": m.get("reason", ""),
                         "vector_rows": m.get("vector_rows", 0),
                         "meta_rows": m.get("meta_rows", 0),
                         "files": [f["name"] for f in m.get("files", [])]})
            info["valid"] = True
        except Exception:  # noqa: BLE001 - 损坏的备份如实标 invalid
            pass
        out.append(info)
    return out


def verify_backup(path: str | Path) -> tuple[bool, str]:
    """校验一份备份是否完整（逐文件比对 SHA256）。返回 ``(是否可用, 说明)``。"""
    d = Path(path)
    mf = d / "manifest.json"
    if not mf.exists():
        return False, "备份缺少 manifest.json"
    try:
        m = json.loads(mf.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        return False, f"备份清单无法解析：{type(exc).__name__}"
    files = m.get("files") or []
    if not files:
        return False, "备份清单里没有文件"
    for f in files:
        p = d / f["name"]
        if not p.exists():
            return False, f"备份缺少文件 {f['name']}"
        if _sha256_file(p) != f.get("sha256"):
            return False, f"备份文件 {f['name']} 校验不符（已损坏）"
    return True, f"备份完整（{len(files)} 个文件）"


def restore_index(path: str | Path) -> tuple[bool, str]:
    """从指定备份恢复索引。

    安全约定（失败一律保留原状）：

    1. **先校验备份**，不合格直接拒绝（不改动任何文件）；
    2. 恢复前把**当前**索引另存一份（``pre-restore``），
       万一备份是错的还能退回来；
    3. 逐文件"临时文件 + ``os.replace``"写回，中断不会留下半截文件；
    4. 恢复完成后立刻体检，不自洽则报告（但**不回滚**——两份都在，由用户决定）。
    """
    d = Path(path)
    ok, msg = verify_backup(d)
    if not ok:
        return False, f"拒绝恢复：{msg}（原索引未做任何改动）"

    manifest = json.loads((d / "manifest.json").read_text(encoding="utf-8"))
    # ---- 恢复前先自保：把当前索引存一份 ----
    if VECTOR_FILE.exists() or META_FILE.exists():
        try:
            create_backup(reason="restore_index 前的当前索引快照")
        except Exception as exc:  # noqa: BLE001
            return False, f"拒绝恢复：无法为当前索引创建快照（{exc}），不会冒险覆盖"

    restored: list[str] = []
    for f in manifest.get("files", []):
        src = d / f["name"]
        dst = INDEX_DIR / f["name"]
        tmp = dst.with_name(dst.name + ".restore.tmp")
        try:
            shutil.copy2(src, tmp)
            if _sha256_file(tmp) != f.get("sha256"):
                raise OSError(f"{f['name']} 写回后校验不符")
            os.replace(tmp, dst)
            restored.append(f["name"])
        except Exception as exc:  # noqa: BLE001
            for t in INDEX_DIR.glob("*.restore.tmp"):
                try:
                    t.unlink()
                except OSError:
                    pass
            return False, (f"恢复中断于 {f['name']}：{type(exc).__name__}: "
                           f"{str(exc)[:80]}｜原始文件与备份均保留，可重试")

    # ⚠️ 恢复走的是 ``shutil.copy2``（**保留原 mtime**），若备份与当前文件
    #    尺寸也相同，指纹就可能看不出变化。故此处**显式**清空 meta 解析缓存，
    #    保证紧接着的 ``inspect_index()`` 读的是刚写回的**真实**内容。
    invalidate_meta_cache()
    diag = inspect_index()
    kb_fts.set_dir(INDEX_DIR)
    note = "索引自洽" if diag["consistent"] else f"恢复后仍不一致：{diag['message']}"
    return True, f"已从备份恢复 {len(restored)} 个文件（{'/'.join(restored)}），{note}"


def repair_index() -> tuple[bool, str]:
    """自愈入口：**优先用最近可用备份恢复**；无备份则明确拒绝，不清空索引。

    刻意**不做**"删掉索引重建"这种暴力恢复 —— 重建需要重新嵌入
    （消耗额度），且会丢掉现有内容。清空索引必须是用户的显式决定，
    不能由程序代劳。

    只选用**备份时索引本身自洽**的快照（``index_consistent``）：
    恢复一份"坏掉之前就坏"的备份没有意义，还会把当前更好的状态覆盖掉。
    """
    tried: list[str] = []
    for info in list_backups():
        if not info["valid"]:
            continue
        manifest = json.loads(
            (Path(info["path"]) / "manifest.json").read_text(encoding="utf-8"))
        if not manifest.get("index_consistent", False):
            tried.append(f"{info['name']}（快照本身不自洽，跳过）")
            continue
        ok, msg = restore_index(info["path"])
        if ok:
            return True, f"已用备份 {info['name']} 恢复：{msg}"
        tried.append(f"{info['name']}（恢复失败：{msg}）")
    detail = ("已尝试：" + "；".join(tried)) if tried else "无可用备份"
    return False, (f"无法自动恢复（{detail}）。原索引已原样保留。"
                   "如需重建，请手动备份并删除索引目录后重新入库（会重新消耗嵌入额度）。")


def _sync_keyword_index(metas: list[dict]) -> dict:
    """把**全量**元数据同步进关键词索引，返回结构化结果。

    刻意传全量 ``metas`` 而不是本次新增的 ``chunks``：关键词索引要与向量
    索引的元数据**逐块对齐**，传全量才能天然免除"增量漏同步"这一整类问题。

    ⚠️ 修 L（2026-11-22）：此处原用 ``kb_fts.index_chunks(metas, replace=True)``，
    而它 ``replace`` 的语义是**只删"本次传入的 doc_id"**—— 因此**只能感知
    "同名文件被更新"，无法感知"某个文件已从 meta 中消失"**。入库路径只增不减，
    这个盲区一直没暴露；一旦按文件名删除资料（:func:`remove_files`），
    被删文件的块会**残留在关键词索引里**，出现"向量 0 块、关键词仍有 14 块"
    的三方不一致。

    改用 :func:`app.kb_fts.rebuild`（``DROP TABLE`` 后重建）做**真正的全量替换**：
    - **正确性**：索引里剩下的严格等于传入的 ``metas``，增/删/改三种情况都覆盖；
    - **性能**：实测 8846 块下 rebuild **0.25s** vs index_chunks(replace) **6.7s**
      （逐条 ``DELETE`` 远慢于 ``DROP TABLE``），**快约 27 倍**。

    空输入需分流到 :func:`app.kb_fts.clear` —— ``rebuild([])`` 会抛
    ``ValueError`` 以拒绝"写入空块集"，而"删库删空"是合法终态。

    返回 ``{"ok": bool, "chunks": int, "message": str, "backend": str}``，
    **不抛异常**——它由 :func:`build_index` 在向量已落盘之后调用，
    一旦抛出会让调用方以为入库整体失败。
    """
    # 目录可能在测试中被整体覆盖，调用前重新对齐，确保两个索引同处一地。
    kb_fts.set_dir(INDEX_DIR)
    try:
        if metas:
            n = kb_fts.rebuild(metas)
        else:
            kb_fts.clear()
            n = 0
    except Exception as exc:  # noqa: BLE001 - 同步失败只记录，不让入库失败
        return {
            "ok": False,
            "chunks": 0,
            "message": f"关键词索引同步失败：{str(exc)[:120]}",
            "backend": kb_fts.backend(),
        }
    return {
        "ok": True,
        "chunks": n,
        "message": f"关键词索引已同步 {n} 块",
        "backend": kb_fts.backend(),
    }


def fts_status() -> dict:
    """返回关键词索引与向量索引的一致状态（供界面与诊断使用）。

    在 :func:`kb_fts.sync_status` 的基础上补上"最近一次同步结果"，
    让调用方能同时看到"当前是否一致"与"上次同步有无报错"。
    """
    status = kb_fts.sync_status(vector_chunks=chunk_count())
    status["last_sync"] = LAST_FTS_SYNC
    return status


def verify_triplet() -> dict:
    """**三方数量一致性核验**：向量 / meta / 关键词索引三处块数是否相等。

    这是"提交完成"的判定口径：三处都相等才算真正写完。
    单独成函数的理由：两处调用方（:func:`build_index` 的调用侧、以及
    :mod:`app.embed_stage` 的提交收尾）必须用**同一口径**判断，否则会
    出现"一方说成功、另一方说不一致"的分歧。

    返回 ``{"ok", "vector_rows", "meta_rows", "fts_chunks", "dim",
    "consistent", "message"}``；**不抛异常**（读不到 FTS 时 ``fts_chunks``
    为 ``-1`` 且 ``ok=False``，问题如实暴露而不是被吞掉）。

    字段名注意：``kb_fts.sync_status()`` 返回的键是 **``fts_chunks``**
    （不是 ``keyword_chunks``）—— 后者是 ``seed_state`` 里的字段名，
    两者不可混用（混用会让检查恒为 False，等于没检查）。
    """
    diag = inspect_index()
    try:
        status = fts_status()
        fts_chunks = int(status.get("fts_chunks", -1))
    except Exception:  # noqa: BLE001 - 读不到关键词索引如实报 -1
        fts_chunks = -1

    consistent = bool(diag.get("consistent"))
    rows = int(diag.get("vector_rows") or 0)
    meta_rows = int(diag.get("meta_rows") or 0)
    ok = bool(consistent and fts_chunks >= 0
              and fts_chunks == rows == meta_rows)
    if ok:
        message = f"三方一致：向量 {rows} · meta {meta_rows} · 关键词 {fts_chunks}"
    elif not consistent:
        message = f"索引不自洽：{diag.get('message')}"
    elif fts_chunks < 0:
        message = "关键词索引不可读，无法核验三方一致性"
    else:
        message = (f"三方不一致：向量 {rows} · meta {meta_rows} · "
                   f"关键词 {fts_chunks}（可用 rebuild_fts() 从 meta 重建）")
    return {
        "ok": ok,
        "vector_rows": rows,
        "meta_rows": meta_rows,
        "fts_chunks": fts_chunks,
        "dim": int(diag.get("dim") or 0),
        "consistent": consistent,
        "message": message,
    }


def rebuild_fts() -> tuple[bool, str, int]:
    """由向量索引的 ``meta.json`` 重建关键词索引。

    这是关键词索引的恢复入口：不需要嵌入接口、不需要原始文件，
    因为 ``meta.json`` 已含 ``doc_id/filename/page/chunk_index/text``。
    返回 ``(是否成功, 说明, 块数)``，失败不抛异常。
    """
    global LAST_FTS_SYNC
    kb_fts.set_dir(INDEX_DIR)
    ok, message, n = kb_fts.rebuild_from_meta(META_FILE)
    LAST_FTS_SYNC = {
        "ok": ok,
        "chunks": n,
        "message": message,
        "backend": kb_fts.backend(),
        "rebuilt": True,
    }
    return ok, message, n


def search_keyword(query: str, *, limit: int = kb_fts.DEFAULT_LIMIT) -> list[dict]:
    """关键词检索入口（薄封装，便于界面与 Agent 统一从本模块调用）。

    结果字段见 :func:`app.kb_fts.search`。注意其 ``score`` 是**关键词
    覆盖率**，与 :func:`search` 的余弦相似度不同源，不可跨通道直接比较。
    """
    return kb_fts.search(query, limit=limit)


#: RRF（倒数排名融合）的平滑常数。取 10 而非常见的 60：
#: RRF 的 60 是为"上百条候选的大集合"设计的，本项目 Top-K 只有个位数，
#: 用 60 会把所有排名的贡献压成几乎相同的值，失去排序区分度。
RRF_K = 10

#: 融合候选池的放大倍数与下限。单通道各取 ``max(top_k*3, top_k+10)`` 条
#: 进池再融合——只取 top_k 会让"向量第 9 名、关键词第 1 名"这类块被
#: 过早丢弃，RRF 的互补价值就发挥不出来。
POOL_FACTOR = 3
POOL_MIN_EXTRA = 10

#: 向量通道的**相关性下限**（余弦相似度）。低于此值视为"该路无命中"。
#:
#: 为什么必须有它
#: ------------
#: 余弦检索**没有天然下限**：只要索引非空、``top_k`` 大于 0，它一定
#: 凑得出若干条"最不相关里的最相关"。后果是「两路均无命中」这一态在
#: 真实环境里**永远不可达**——问"量子色动力学"也会拿到一批秸秆降解的
#: 段落，而系统无从区分"勉强相关"与"毫不相关"。
#:
#: 取值说明（如实交代）
#: ----------------
#: 0.25 是一个**偏保守**的经验值，不是为了精确切分相关性而校准出来的：
#: 已知 BGE-M3 在中文上的无关句子余弦多在 0.3–0.45、相关多在 0.55 以上，
#: 取 0.25 低到几乎不会误杀真正相关的段落，只用来拦住"完全跑题"。
#: 我们刻意不取 0.5 这类看起来更"精准"的值——没有用真实语料校准过就
#: 设高阈值，等于用一个没验证过的数字悄悄丢结果，风险远大于收益。
#: 可用配置项 ``KB_MIN_VECTOR_SCORE`` 调整；设为 0 表示关闭该下限
#: （回到"永远返回 top_k 条"的旧行为）。
MIN_VECTOR_SCORE = 0.25

#: 关键词通道的**覆盖率下限**（R7 修复，2026-11-21 第 19 轮）。
#:
#: 为什么另一个下限是必须的
#: ----------------------
#: 向量下限（上）拦不住的是**关键词通道**的伪命中：只要查询里有一个**通用词**
#: 在库中出现（``procedure`` / ``experiment`` / ``for`` / ``reaction``），
#: 关键词路就会返回一批"命中了一个无关通用词"的段落，而主题词整库 0 次也
#: 不影响返回。实测 4 条"期望什么都找不到"的查询在关键词路**全部有命中**，
#: 且在混合通道下把向量侧的"无命中"整个盖住——floor 再高也没用，因为
#: 非空来自关键词路。
#:
#: 判据为什么是**覆盖率**而不是分数/IDF
#: --------------------------------
#: 实测（正式库 3606 块 × 29 条查询，K=4 与生产池 K=14 两种口径）：
#:   · **关键词覆盖率可分**："期望空"组最大 **0.400** ＜ "期望有答案"组最小 **0.5714**；
#:   · 向量余弦**不可分**（空组最高 0.5270 ＞ 有答案最低 0.4922，区间为空）；
#:   · 命中词的 maxDF / minIDF 也**不可分**（靠停用词表/IDF 过滤这条路走不通）。
#: 故唯一可用信号是覆盖率，区间中点取 **0.45**：距空组上限留 0.05 余量，
#: 距有答案组下限留 0.12 余量。
#:
#: 门控的适用范围（**不可省**）
#: -------------------------
#: 只对**含英文实词**的查询生效。原因是中文查询在英文库里的覆盖率**恒为 0**
#: （R3：中文词在英文正文里零字面重叠）——那是**语言不匹配**，不是"库里没有
#: 这个话题"，若一并门控会让跨语言检索彻底失效（Q29 即此类）。因此只要查询
#: 里**一个**能被词界口径判定的英文实词都没有（全中文 / 纯符号），本门控**不生效**。
#:
#: 可用配置项 ``KB_MIN_KEYWORD_COVERAGE`` 调整；设为 0 表示关闭该下限。
MIN_KEYWORD_COVERAGE = 0.45

#: 跨语言扩展查询的**向量强命中下限**（第 22 轮新增）。
#:
#: 为什么需要独立于 :data:`MIN_VECTOR_SCORE`
#: ----------------------------------------
#: R7 覆盖率门控的触发条件是"查询含英文实词且关键词覆盖率 < 0.45"。
#: 在**跨语言**场景（中文问题扩展出英文专业表达后检索中文库，或反之），
#: 覆盖率低只是"查询语言与库语言不同"，**并不代表库里没有这个话题**。
#: 原门控会据此把向量侧的真实语义命中一并清空 —— 这是"单语言信号否决
#: 跨语言语义"的误杀（见 docs/中英跨语言检索评估报告.md §四）。
#:
#: 豁免不能无条件：必须要求向量通道有**强**语义命中，才认为"话题确实存在"，
#: 否则通用英文词（method / procedure / analysis）会把无关段落带进 Top-5。
#: 取值依据（真库 5240 块实测 top1 余弦）：
#:   跨语言真命中：soil pH measurement 0.731 · plant disease diagnosis 0.608；
#:   无关/通用词：spectrometer… 0.576 · 量子色动力学zzz 0.495 · xyzzy 0.491。
#: 取 0.55 留足召回余量（真命中最低 0.608 仍高出 0.058），并用配置项
#: ``KB_CROSS_LANG_VECTOR_FLOOR`` 可调；设为 1.0 等于关闭跨语言豁免。
#: ⚠️ 此下限**只在 cross_lang=True 的调用路径**生效，默认路径行为完全不变。
CROSS_LANG_VECTOR_FLOOR = 0.55

#: 是否启用**文档级多样性重排**（第 32 轮新增，默认 True）。
#:
#: 开启后，:func:`hybrid_search` 在融合排序之后、截断之前，让**每份资料最多
#: 先占一个 Top-K 名额**，名额有余再按融合序回填同资料的次级块（见
#: :func:`_diversify`）。依据：中文提问评测集实测 B 组 hit@4 **79.2% → 91.7%
#: （+12.5pt）**，A/C/E 组**零损害**，返回条数不缩水。
#:
#: **为什么做成可关闭**：这是"检索结果选择策略"的变更，虽然只改选择范围、
#: 不改任何一条的融合分，但会让 Top-K 的**成员**变化。保留开关是为了
#: 让"开启 / 关闭"能在**同一评测集**上直接对照，而不是只能与历史数字比。
#: 配置项 ``KB_DOC_DIVERSITY``（``0``/``false``/``off``/``no`` 关闭）。
DOC_DIVERSITY = True

# ---------------------------------------------------------------- 检索模式
# 七态：前三种是"正常/降级"，后四种是"没有结果/不足为据"的不同原因。
# **必须逐态区分**：把降级当成完整混合、或把空库当成检索失败、或把
# "命中无关通用词"当成"已检索到依据"，都会让上层给出错误的说法
# （分别对应：高估依据强度 / 谎称功能损坏 / 把无关段落当证据）。

#: 两路都可用，正常融合。
MODE_HYBRID = "hybrid"
#: 嵌入通道不可用，退化为纯关键词检索。
MODE_KEYWORD_ONLY = "keyword_only"
#: 关键词索引不可用，退化为纯向量检索。
MODE_VECTOR_ONLY = "vector_only"
#: 知识库为空（两路都没有任何块）。
MODE_EMPTY = "empty"
#: 两路都可用、但都无命中。
MODE_NO_HIT = "no_hit"
#: 两路都不可用（技术性故障）。
MODE_FAILED = "failed"
#: 两路都可用、但命中**全部来自通用词**，不足以作为依据（R7 修复新增的第 7 态）。
#:
#: 为什么必须与 :data:`MODE_NO_HIT` 分开
#: -----------------------------------
#: ``no_hit`` 说的是"这条通道**一条都没返回**"；本态说的是"返回了，但命中的
#: 全是无关通用词，**不应作为依据**"。两者的用户含义不同：前者是"库里没有
#: 重叠"，后者是"有字面重叠但**话题不存在**"。把后者说成前者，等于把
#: "检索器判不出相关性"伪装成"库里没这个话题"；说成"已检索到依据"则会把
#: 无关段落当证据。故独立成态，措辞也必须不同。
MODE_LOW_RELEVANCE = "low_relevance"

#: 每个模式对应的一句人话，供界面与观察注入直接使用。
MODE_MESSAGE = {
    MODE_HYBRID: "混合检索（向量 + 关键词，RRF 融合）",
    MODE_KEYWORD_ONLY: "降级检索：仅关键词（嵌入通道不可用）",
    MODE_VECTOR_ONLY: "降级检索：仅向量（关键词索引不可用）",
    MODE_EMPTY: "知识库为空，尚未投喂资料",
    MODE_NO_HIT: "检索已执行，但两路均无命中",
    MODE_LOW_RELEVANCE: "检索到字面重合的段落，但均不足以作为依据（疑似库内无此话题）",
    MODE_FAILED: "检索失败：两条通道均不可用",
}

#: 通道"因缺件而不可用"的标准原因串（供诊断信息与界面显示）。
REASON_NO_VECTOR_INDEX = "向量索引尚未建立"
REASON_VECTOR_EMPTY = "向量索引为空"
REASON_NO_KEYWORD_INDEX = "关键词索引尚未建立"


class RetrievalUnavailable(RuntimeError):
    """两条检索通道都不可用（技术性故障，非"无命中"）。"""


class HybridResult(list):
    """混合检索结果：**是一个列表**，同时携带本次检索的模式与状态。

    为什么继承 ``list`` 而不返回字典
    -------------------------------
    "返回 Top-K 结果"与"说明这次检索处于哪个状态"是两件事。若为了带状态
    而返回 ``{"hits": [...], "mode": ...}``，所有既有调用方（``for h in hits``
    / ``len(hits)`` / ``hits[0]``）都要改一遍，而任务书要求尽量保持兼容。
    继承 ``list`` 后，结果本身仍是可迭代、可索引、可比较长度的列表，
    旧写法一行不改；需要状态的一方读 ``result.mode`` 即可。两边都不将就。

    关键属性
    --------
    - ``mode``：七态之一，见 :data:`MODE_MESSAGE`
    - ``ok``：模式是否属于"检索链路正常"（含降级；不含失败/空库/无命中/低相关）
    - ``degraded``：是否发生降级（``mode`` 为单通道模式时为真）
    - ``message``：``mode`` 对应的人话说明
    - ``vector_ok`` / ``keyword_ok``：两条通道各自是否可用
    - ``vector_error`` / ``keyword_error``：不可用时的原因（截断后的字符串）
    - ``rrf_k`` / ``top_k``：本次实际使用的参数（便于复现）
    """

    def __init__(self, items=(), *, mode: str, vector_ok: bool, keyword_ok: bool,
                 vector_error: str = "", keyword_error: str = "",
                 rrf_k: int = RRF_K, top_k: int = DEFAULT_TOP_K):
        super().__init__(items)
        self.mode = mode
        self.message = MODE_MESSAGE.get(mode, mode)
        self.vector_ok = vector_ok
        self.keyword_ok = keyword_ok
        self.vector_error = vector_error
        self.keyword_error = keyword_error
        self.rrf_k = rrf_k
        self.top_k = top_k

    @property
    def ok(self) -> bool:
        """检索链路是否正常（降级算正常，失败/空库/无命中/低相关不算"有结果"）。

        ``low_relevance`` 的列表同样是空的（它只是说"字面命中的都不足为据"），
        因此与 ``no_hit`` 一样**不算"有结果"**——否则调用方看到 ``ok=True``
        会以为手里有一批可用依据。
        """
        return self.mode not in (MODE_FAILED, MODE_EMPTY, MODE_NO_HIT,
                                 MODE_LOW_RELEVANCE)

    @property
    def degraded(self) -> bool:
        """是否发生降级——**降级结果不得当作完整混合检索呈现**。"""
        return self.mode in (MODE_KEYWORD_ONLY, MODE_VECTOR_ONLY)

    def summary(self) -> str:
        """一句话摘要（模式 + 条数），供日志与界面直接显示。"""
        return f"{self.message}：{len(self)} 条"


def _channel_available(name: str, *,
                       vector_chunks: int | None = None) -> tuple[bool, str]:
    """探测单条通道**是否具备可运行条件**，返回 ``(是否可用, 原因)``。

    这里只判断"条件是否齐备"（索引文件在不在、嵌入参数配没配），
    不实际发起检索——真正的执行与运行期降级在 :func:`hybrid_search` 里，
    因为"配置齐全"与"本次跑得通"是两件事（服务可能网络不通）。

    原因串统一由模块常量产出，调用方按常量比对而不是按字面量比对，
    避免改了文案就悄悄改变了"空库/故障"的判定分支。

    ``vector_chunks``：调用方**已经数过**的向量块数（2026-11-27 新增）。
        传入时直接复用，不再调 :func:`chunk_count`。``hybrid_search``
        开头已经数过一次，若这里再数一次，就是**同一份 65 MB meta.json
        白解析两遍**（实测各 ≈ 0.44 s）。传 ``None`` 时保持原行为。
    """
    if name == "keyword":
        if not kb_fts.exists() or kb_fts.count() == 0:
            return False, REASON_NO_KEYWORD_INDEX
        return True, ""
    if not (VECTOR_FILE.exists() and META_FILE.exists()):
        return False, REASON_NO_VECTOR_INDEX
    n = chunk_count() if vector_chunks is None else int(vector_chunks)
    if n == 0:
        return False, REASON_VECTOR_EMPTY
    try:
        _embedding_client()
    except Exception as exc:  # noqa: BLE001 - 未配置嵌入通道
        return False, str(exc)[:120]
    return True, ""


def hybrid_search(
    query: str,
    top_k: int = DEFAULT_TOP_K,
    *,
    rrf_k: int = RRF_K,
    keyword_limit: int | None = None,
    min_score: float | None = None,
    min_keyword_coverage: float | None = None,
    cross_lang: bool = False,
    doc_diversity: bool | None = None,
) -> HybridResult:
    """**统一检索入口**：向量 + 关键词 → 按 chunk_id 去重 → RRF 重排 → Top-K。

    检索流程（与任务书第二节逐步对应）
    ---------------------------------
    1. 取原始查询 ``query``；
    2. 生成检索关键词：由 :func:`app.kb_fts.tokenize_query` 切分（去重、限个数）；
    3. 向量检索：:func:`search`，取候选池；
    4. 关键词检索：:func:`search_keyword`，取候选池；
    5. 合并两路候选；
    6. 按 **chunk_id** 去重（见下方"身份"）；
    7. RRF 重排：``fused = Σ 1 / (rrf_k + rank)``；
    8. 返回 Top-K，每条同时带两路原始排名与融合分。

    为什么按 chunk_id 而不是"看起来一样就算同一个"
    ---------------------------------------------
    两路的身份来源不同：向量侧来自 ``meta.json``，关键词侧来自 FTS 表的一行。
    任务书要求"不得直接假设 ID 相同就代表同一个 chunk"，所以这里先做了
    可证明的关联：两侧都由 :func:`app.kb_fts.chunk_id_of` 生成
    ``doc_id#p{page}#{chunk_index}``（无页码则 ``doc_id#{chunk_index}``）。
    该规则已修掉"多页 PDF 的 chunk_index 每页从 0 重数导致 id 碰撞"的缺陷，
    因此 chunk_id 在库内唯一且可跨两路对齐（见 ``chunk_id_of`` 的说明）。

    RRF 为什么只算排名、不加原始分
    ----------------------------
    向量侧是余弦相似度（几何量），关键词侧是命中词覆盖率（占比），
    两者**量纲不同**。把 0.83 和 0.75 相加，等于给它们编造了一个并不存在
    的换算关系，得出的数看着精致却无从解释。RRF 只用各路的**名次**，
    与分数的量纲无关，因此天然规避这个问题，也是检索领域的标准做法。
    两路的原始分仍逐条保留在结果里（``vector_score`` / ``keyword_score``），
    便于人工复核，只是**不参与**加总。

    参数
    ----
    - ``top_k``：最终返回条数（可配置）；
    - ``rrf_k``：RRF 平滑常数（可配置）。调大→削弱头部名次优势、更平均；
      调小→更强调各路的第 1 名。
    - ``keyword_limit``：关键词通道候选池大小，默认由 ``top_k`` 放大得出。
    - ``min_score``：向量通道相关性下限，默认读配置 ``KB_MIN_VECTOR_SCORE``
      （见 :data:`MIN_VECTOR_SCORE` 的取值说明）。传 0 关闭该下限。
    - ``min_keyword_coverage``：关键词通道**覆盖率下限**（R7 修复），默认读配置
      ``KB_MIN_KEYWORD_COVERAGE``（见 :data:`MIN_KEYWORD_COVERAGE`）。
      低于它且查询含英文实词时，整体判为 ``low_relevance`` 并返回空。传 0 关闭。
    - ``cross_lang``：**跨语言扩展查询标记**（第 22 轮新增，默认 False = 行为不变）。
      设为 True 时，若 R7 覆盖率门控本欲清空结果，会先看向量通道是否有强语义命中
      （≥ ``CROSS_LANG_VECTOR_FLOOR``）；有则**保留向量结果、只丢弃关键词的通用词
      伪命中**，不再整条清空，模式仍如实标为 ``vector_only``（关键词因语言不匹配
      未提供有效证据）。这是"单语言覆盖率不得否决跨语言语义命中"的落点。
      **普通调用不要开这个开关**——它只给查询扩展层在"跨语言路"上显式使用。
    - ``doc_diversity``：**文档级多样性重排开关**（第 32 轮新增）。
      默认读配置 ``KB_DOC_DIVERSITY``（模块常量 :data:`DOC_DIVERSITY`，出厂 True）。
      开启时，融合排序后先让每份资料各占一个 Top-K 名额，名额有余再按融合序
      回填同资料的次级块；关闭时逐字保持"按融合序直接截断"的旧行为。
      **不改变任何一条的 fused_score / 两路名次 / 原始分**——只改选择范围与次序。

    返回
    ----
    :class:`HybridResult`（``list`` 子类）。列表项字段：

    ``filename`` / ``page`` / ``doc_id`` / ``chunk_id`` / ``chunk_index`` /
    ``text`` / ``vector_rank`` / ``keyword_rank`` / ``fused_score`` /
    ``retrieval_mode`` / ``channels`` / ``vector_score`` / ``keyword_score`` /
    ``matched_terms`` / ``match_type`` / ``citation``。

    其中 ``vector_rank`` / ``keyword_rank`` 未被该路命中时为 ``None``；
    ``citation`` 与 :func:`search` 的引用串**逐字一致**，界面上两种结果
    混排时格式不会打架。

    降级（**绝不把降级伪装成完整混合**）
    -----------------------------------
    ===================================== ================== ==========================
    情况                                  结果模式            返回内容
    ===================================== ================== ==========================
    嵌入通道不可用                         ``keyword_only``    纯关键词结果
    关键词索引不可用                       ``vector_only``     纯向量结果
    两路都不可用                           ``failed``          空列表 + 失败模式与原因
    知识库为空（一个块都没有）             ``empty``           空列表 + 空库模式
    两路都可用但都没命中                   ``no_hit``          空列表 + 无命中模式
    有返回但**只命中通用词**（话题不存在） ``low_relevance``   空列表 + 低相关模式
    正常                                   ``hybrid``          融合结果
    ===================================== ================== ==========================

    失败、空库、无命中、低相关四者的**列表都是空的**，只能靠 ``mode`` 区分——
    这正是要求把状态显式化的原因：它们的用户可见含义完全不同。
    """
    limit = max(1, int(top_k or DEFAULT_TOP_K))
    pool = max(limit * POOL_FACTOR, limit + POOL_MIN_EXTRA)
    kw_limit = int(keyword_limit) if keyword_limit else pool
    floor = min_score if min_score is not None else float(
        config.get_float("KB_MIN_VECTOR_SCORE", MIN_VECTOR_SCORE)
    )
    # 文档级多样性重排开关：显式传参优先，否则读配置（出厂 True，见 DOC_DIVERSITY）。
    # 关闭时 `_diversify` 不参与，行为与本轮改动前**逐字一致**。
    if doc_diversity is None:
        raw_div = config.get("KB_DOC_DIVERSITY", "").strip().lower()
        diverge = (DOC_DIVERSITY if not raw_div
                   else raw_div not in ("0", "false", "off", "no"))
    else:
        diverge = bool(doc_diversity)

    # ---- 先判定知识库是否为空（权威判据：两侧有没有块） ----
    # 刻意不靠"原因串里有没有'尚未建立'"来推断空库：那种间接判据一旦
    # 文案改动就会悄悄走错分支。直接数块最可靠——两个索引都没有任何块，
    # 就是没投喂过资料；只要有一侧有块，库就不算空。
    vector_chunks = chunk_count()
    keyword_chunks = kb_fts.count()
    if vector_chunks == 0 and keyword_chunks == 0:
        return HybridResult(
            (), mode=MODE_EMPTY, vector_ok=False, keyword_ok=False,
            vector_error=REASON_NO_VECTOR_INDEX if vector_chunks == 0 else "",
            keyword_error=REASON_NO_KEYWORD_INDEX if keyword_chunks == 0 else "",
            rrf_k=rrf_k, top_k=limit,
        )

    # ---- 探测两条通道是否具备可运行条件 ----
    # ⚠️ 把上面已数出的 ``vector_chunks`` 传进去（2026-11-27）：否则
    #    ``_channel_available("vector")`` 内部会**再**全量解析一次 65 MB
    #    ``meta.json``，与上面那行重复（实测白付 ≈ 0.44 s）。
    vector_ok, vector_reason = _channel_available("vector",
                                                  vector_chunks=vector_chunks)
    keyword_ok, keyword_reason = _channel_available("keyword")

    # 库里有资料，却两条通道都用不了 → 技术性故障，必须报失败而非空库。
    if not vector_ok and not keyword_ok:
        return HybridResult(
            (), mode=MODE_FAILED, vector_ok=False, keyword_ok=False,
            vector_error=vector_reason, keyword_error=keyword_reason,
            rrf_k=rrf_k, top_k=limit,
        )

    # ---- 执行两路检索 ----
    # 配置齐全 ≠ 本次一定能跑通：嵌入服务可能网络不通、索引文件可能损坏。
    # 这类**运行期失败同样要降级**（任务书第四节的场景 1、2 正是指它），
    # 但必须把原因记下来——"嵌入服务超时"与"压根没配嵌入服务"对用户的
    # 处置动作完全不同，不能都笼统说成"用了单一通道"。
    vector_hits: list[dict] = []
    keyword_hits: list[dict] = []
    vector_ran, keyword_ran = False, False
    if vector_ok:
        try:
            vector_hits = search(query, top_k=pool)
            vector_ran = True
        except Exception as exc:  # noqa: BLE001 - 运行期失败 → 降级到关键词
            vector_reason = f"向量检索执行失败：{str(exc)[:110]}"
            vector_ok = False
    if keyword_ok:
        try:
            keyword_hits = search_keyword(query, limit=kw_limit)
            keyword_ran = True
        except Exception as exc:  # noqa: BLE001 - 运行期失败 → 降级到向量
            keyword_reason = f"关键词检索执行失败：{str(exc)[:110]}"
            keyword_ok = False

    # 相关性下限过滤：低于阈值的视为"该路无命中"。
    # 这一步让「两路均无命中」成为真实可达的状态——否则余弦检索
    # 无论问什么都至少凑出几条，该状态在实际上永远走不到。
    if vector_ran and floor > 0:
        vector_hits = [h for h in vector_hits if float(h.get("score") or 0) >= floor]

    if not vector_ran and not keyword_ran:
        return HybridResult(
            (), mode=MODE_FAILED, vector_ok=False, keyword_ok=False,
            vector_error=vector_reason, keyword_error=keyword_reason,
            rrf_k=rrf_k, top_k=limit,
        )
    if not vector_hits and not keyword_hits:
        return HybridResult(
            (), mode=MODE_NO_HIT, vector_ok=vector_ran, keyword_ok=keyword_ran,
            vector_error=vector_reason, keyword_error=keyword_reason,
            rrf_k=rrf_k, top_k=limit,
        )

    # ---- R7 门控：关键词覆盖率下限（**话题存在性**判断）----
    #
    # 放在"两路都空"之后、融合之前，理由见下：
    #   · 若两路**一条都没返回**，那是货真价实的 ``no_hit``（库里没有任何字面
    #     重叠），不应说成"命中太弱"——故本门控必须**在 no_hit 判定之后**。
    #   · 走到这里说明**至少一路返回了东西**。此时若关键词侧的最强覆盖率
    #     仍低于下限，说明返回的只是"命中了一个无关通用词"（``procedure`` /
    #     ``experiment`` / ``for`` / ``reaction``），主题词整库 0 次——
    #     而**向量侧必然也凑得出几条**（余弦没有天然下限），于是"本应返回空"
    #     的查询被伪装成"有依据"。故此处**整体判为低相关并清空**，
    #     不让向量的"最不相关里的最相关"冒充证据。
    kw_floor = (float(min_keyword_coverage)
                if min_keyword_coverage is not None
                else float(config.get_float("KB_MIN_KEYWORD_COVERAGE",
                                            MIN_KEYWORD_COVERAGE)))
    if keyword_ran and kw_floor > 0:
        kw_best = max((float(h.get("score") or 0) for h in keyword_hits), default=0.0)
        # **只对含英文实词的查询生效**：中文查询在本库覆盖率恒为 0（语言不匹配，
        # 见 :data:`MIN_KEYWORD_COVERAGE` 的"门控适用范围"），一并门控会掐死
        # 跨语言检索。全中文 / 纯符号查询在此自动放行。
        if kb_fts.has_ascii_word_terms(query) and kw_best < kw_floor:
            # 【第 22 轮】跨语言豁免：仅当调用方显式声明这是"跨语言扩展查询"时才考虑。
            # 默认路径（cross_lang=False）逐字保持原行为——因此 R7 原测试不受影响。
            #
            # 为什么必须要求"向量强命中"才豁免：
            #   覆盖率低有两种可能——① 语言不匹配（英文词查中文库），话题其实存在，
            #   向量能给出高余弦；② 话题真的不存在，只是命中了通用词，向量只凑出
            #   "最不相关里的最相关"（余弦偏低）。用 CROSS_LANG_VECTOR_FLOOR 区分二者，
            #   避免为了跨语言而放宽门控后让通用英文词把无关段落灌进 Top-5。
            if cross_lang and vector_ran and vector_hits:
                cl_floor = float(config.get_float(
                    "KB_CROSS_LANG_VECTOR_FLOOR", CROSS_LANG_VECTOR_FLOOR))
                vec_best = max(float(h.get("score") or 0) for h in vector_hits)
                if vec_best >= cl_floor:
                    # 话题存在（向量强命中），只是关键词路因语言不匹配而伪命中。
                    # 丢弃关键词的通用词结果，只保留向量路；模式如实标 vector_only，
                    # 不伪装成完整 hybrid，也不返回 low_relevance（结果未被清空）。
                    keyword_hits = []
                    keyword_ran = False
                    keyword_error = "跨语言查询：关键词路因语言不匹配未采用（覆盖率不足）"
                    mode_cross_lang = True
                else:
                    mode_cross_lang = False
            else:
                mode_cross_lang = False
            if not mode_cross_lang:
                return HybridResult(
                    (), mode=MODE_LOW_RELEVANCE, vector_ok=vector_ran,
                    keyword_ok=keyword_ran,
                    vector_error=vector_reason, keyword_error=keyword_reason,
                    rrf_k=rrf_k, top_k=limit,
                )

    mode = (MODE_HYBRID if vector_ran and keyword_ran
            else MODE_KEYWORD_ONLY if keyword_ran else MODE_VECTOR_ONLY)

    # ---- 合并 + 按 chunk_id 去重 + RRF 累加 ----
    fused: dict[str, dict] = {}
    for rank, hit in enumerate(vector_hits, 1):
        item = _fuse_entry(fused, hit, mode)
        item["channels"].append("vector")
        item["vector_rank"] = rank
        item["vector_score"] = hit.get("score")
        item["_rrf"] += 1.0 / (rrf_k + rank)
        if not item.get("text"):
            item["text"] = hit.get("text", "")
        if item.get("page") is None:
            item["page"] = hit.get("page")

    for rank, hit in enumerate(keyword_hits, 1):
        item = _fuse_entry(fused, hit, mode)
        if "keyword" not in item["channels"]:
            item["channels"].append("keyword")
        item["keyword_rank"] = rank
        item["keyword_score"] = hit.get("score")
        item["matched_terms"] = hit.get("matched_terms") or []
        item["_rrf"] += 1.0 / (rrf_k + rank)
        if not item.get("text"):
            item["text"] = hit.get("text", "")
        if item.get("page") is None:
            item["page"] = hit.get("page")

    results: list[dict] = []
    for item in fused.values():
        item["fused_score"] = round(item.pop("_rrf"), 6)
        item["score"] = item["fused_score"]       # 兼容旧调用方对 score 的读取
        item["retrieval_mode"] = mode
        item["match_type"] = "hybrid"
        item["citation"] = _citation(item)
        results.append(item)

    # 稳定排序：融合分 → 双通道优先（证据更强）→ 两路名次 → chunk_id。
    # 末位用 chunk_id 兜底，保证"完全同分"时也有确定次序，结果可复现。
    results.sort(key=lambda r: (
        -r["fused_score"],
        -len(r["channels"]),
        r["vector_rank"] if r["vector_rank"] is not None else 10**6,
        r["keyword_rank"] if r["keyword_rank"] is not None else 10**6,
        str(r.get("chunk_id") or ""),
    ))
    # 截断前的最后一步：文档级多样性重排（见 `_diversify`）。
    # 关掉开关时等于 `results[:limit]`，与本轮改动前逐字一致。
    selected = _diversify(results, limit) if diverge else results[:limit]
    return HybridResult(
        selected, mode=mode, vector_ok=vector_ran, keyword_ok=keyword_ran,
        vector_error=vector_reason, keyword_error=keyword_reason,
        rrf_k=rrf_k, top_k=limit,
    )


def search_hybrid(
    query: str,
    top_k: int = DEFAULT_TOP_K,
    *,
    keyword_limit: int | None = None,
    rrf_k: int = RRF_K,
) -> list[dict]:
    """:func:`hybrid_search` 的**列表语义**包装（阶段 1 既有接口，保持不变）。

    差别只在"没有结果时怎么办"：本函数在**空库或两路都不可用**时
    **抛异常**，沿用阶段 1 的语义——当时向量索引不存在，
    ``search()`` 会抛 ``RuntimeError("索引尚未建立")``，本函数照此上抛，
    因此既有调用方（若有捕获该异常的代码）无需改动。

    需要区分"空库 / 无命中 / 降级 / 失败"的新代码，请直接用
    :func:`hybrid_search`：它把这四种情况分别放在 ``mode`` 里返回，
    不抛异常，调用方才有可能给出正确的用户提示。
    """
    result = hybrid_search(query, top_k=top_k, rrf_k=rrf_k,
                           keyword_limit=keyword_limit)
    if result.mode == MODE_FAILED:
        raise RetrievalUnavailable(
            result.vector_error or result.keyword_error or "两条检索通道均不可用"
        )
    if result.mode == MODE_EMPTY:
        raise RuntimeError("索引尚未建立，请先调用 build_index")
    return list(result)


def _fusion_key(hit: dict) -> str:
    """融合身份键：优先 chunk_id，缺失时按同一规则现算，最后才退回文件名。

    三级兜底而不直接取 ``hit["chunk_id"]``，是为了兼容两类历史数据：
    改造前写入的向量结果没有 ``chunk_id`` 字段；早期关键词索引里的
    ``chunk_id`` 是旧格式（不含页码）。两者都能在这里按当前规则重算到
    同一个值，从而与另一路正确对齐——这正是"先建立稳定关联、
    不假设 ID 天然相同"的落地。
    """
    cid = hit.get("chunk_id")
    if cid:
        return str(cid)
    doc_id = hit.get("doc_id") or hit.get("filename") or ""
    return kb_fts.chunk_id_of(doc_id, hit.get("page"), hit.get("chunk_index"))


def _diversify(results: list[dict], limit: int) -> list[dict]:
    """**文档级多样性重排**：同一份资料只占一个 Top-K 名额，不足时回填。

    为什么需要它（第 32 轮实测结论）
    ---------------------------------
    :func:`hybrid_search` 返回的是 **chunk 级 Top-K**。同一份资料被切成几百个
    块后，只要它的若干块在融合序里靠前，就能**占满整个 Top-K**——用户拿到的
    "4 条依据"可能**全部出自同一本书**。中文提问评测集（49 查询 / 375 标注）
    实测：44 条普通查询中 **17 条（38.6%）出现单文档垄断**，35 条（79.5%）
    存在 chunk 挤占。失败归因显示**内容确已检索到，只是被同文档块挤出了 Top-K**
    （Z 类排序失败 19/19，X 覆盖缺失 0，Y 跨语言失败 0）。

    算法（**保序遍历，确定性，不碰 fused_score**）
    ----------------------------------------------
    1. 按现有融合序（已由调用方排好）遍历，**首次出现的资料**进 ``head``；
    2. 同资料的后续块进 ``tail``（保留融合序，作为回填来源）；
    3. 取 ``head[:limit]`` 先用"每资料一个名额"填满；
    4. 若仍不足 ``limit``（池内不同资料数不够），**按融合序回填** ``tail``。

    **第 4 步为什么必须有**：纯去重会让不少查询返回条数缩水——实测 44 条中
    有 16 条在池=14 下去重后凑不满 4 条。若不回填，用户会看到"只给出 1 条依据"，
    这是**凭参数制造的信息损失**，而非真实缺料。回填保证"条数不缩水、多样性优先"。

    **为什么首位不变**：``head[0]`` 恒为融合序第 1 名，因此
    ``hybrid_search(q, top_k=1)`` 仍是 ``hybrid_search(q, top_k=N)`` 的前缀——
    这条既有契约（截断而非重排）必须保住。

    **为什么不动 fused_score**：重排只改**呈现次序与选择范围**，不改任何一条的
    融合分、两路名次与原始分；"RRF 只算排名、不碰原始分"的纪律不受影响。
    """
    if limit <= 0:
        return []
    if len(results) <= limit:
        return list(results)

    head: list[dict] = []
    tail: list[dict] = []
    seen_docs: set[str] = set()
    for item in results:
        doc = str(item.get("doc_id") or item.get("filename") or "")
        if doc and doc not in seen_docs:
            seen_docs.add(doc)
            head.append(item)
        elif not doc:
            # 无 doc_id 也无 filename 的条目无法判定归属，按"独立条目"处理，
            # 否则它们会被全部塞进 tail 而系统性沉底（等于惩罚数据不全的块）。
            head.append(item)
        else:
            tail.append(item)

    out = head[:limit]
    if len(out) < limit:
        out += tail[:limit - len(out)]
    return out


def _fuse_entry(fused: dict, hit: dict, mode: str) -> dict:
    """取出或新建融合条目（身份键 = **chunk_id**，跨两路唯一）。"""
    key = _fusion_key(hit)
    if key not in fused:
        fused[key] = {
            "doc_id": hit.get("doc_id"),
            "filename": hit.get("filename"),
            "page": hit.get("page"),
            "chunk_index": hit.get("chunk_index"),
            "chunk_id": key,
            "text": hit.get("text", ""),
            "channels": [],
            "vector_rank": None,
            "keyword_rank": None,
            "vector_score": None,
            "keyword_score": None,
            "matched_terms": [],
            "retrieval_mode": mode,
            "_rrf": 0.0,
        }
    return fused[key]


def indexed_files() -> list[str]:
    """返回当前索引里已有的文件名列表（供界面显示）。

    ⚠️ 走 :func:`load_meta` 的**指纹缓存**（2026-11-27）。语义不变。
    """
    try:
        return sorted(set(m.get("filename", "") for m in load_meta()))
    except (OSError, json.JSONDecodeError):
        return []


def is_empty() -> bool:
    """知识库是否尚未投喂任何资料。

    必须在调 search() 之前判断——空库时 search() 会抛「索引尚未建立」，
    若不对它加以区分，界面与模型都会把它当成"检索失败"（功能坏了），
    而真实情况只是"还没放资料"。这两件事的应对方式完全不同。
    """
    try:
        if not (VECTOR_FILE.exists() and META_FILE.exists()):
            return True
        return not load_meta()
    except (OSError, json.JSONDecodeError):
        return True


def chunk_count() -> int:
    """当前索引的总块数（空库返回 0）。

    ⚠️ 走 :func:`load_meta` 的**指纹缓存**（2026-11-27）。原实现每次
    ``json.loads`` 全量 65 MB ``meta.json``（实测 ≈ 0.9 s），而
    ``hybrid_search`` 一次调用就要它 2 遍（自身 + ``_channel_available``），
    冷启动知识库页要它多遍。语义不变：仍是 ``len(meta.json)``。
    """
    try:
        return len(load_meta())
    except (OSError, json.JSONDecodeError):
        return 0


def search(query: str, top_k: int = DEFAULT_TOP_K) -> list[dict]:
    """余弦检索，返回带文件名与页码的 Top-K 段落。

    入库时向量已做 L2 归一化，故检索等价于点积，无需每次重算全库范数；
    遇到未归一化的旧索引则退回通用余弦公式，结果不变。

    每条结果在原有字段（``doc_id``/``filename``/``page``/``chunk_index``/
    ``text``/``score``/``citation``）之外，**新增** ``chunk_id``——
    与关键词索引使用同一套构造规则（:func:`app.kb_fts.chunk_id_of`），
    供混合检索按块对齐两路结果。纯增量，不改变任何原有字段。
    """
    if not VECTOR_FILE.exists() or not META_FILE.exists():
        raise RuntimeError("索引尚未建立，请先调用 build_index")
    vectors = np.load(VECTOR_FILE)
    # ⚠️ 走 :func:`load_meta` 的指纹缓存（2026-11-27）。每次提问都要付这份
    #    65 MB 解析；同一进程内索引未变时没有必要重复付。语义逐字不变。
    metas = load_meta()

    # 行数一致性护栏：正常情况下二者一一对应，但 build_index 是**分两步落盘**的
    # （先 np.save 向量、后写 meta.json），进程若在两步之间中断，就会留下
    # 「向量多、meta 少」的中间态。此时若仍按下标取 meta，会抛
    # IndexError 让**整条检索链不可用**——一个可自愈的数据残缺，
    # 被放大成了功能故障。这里截断到较短的长度：能用的部分照常返回，
    # 残缺部分不参与，调用方从结果条数即可察觉异常（不做静默补位，
    # 补位等于编造 meta）。
    n_rows = int(vectors.shape[0])
    if n_rows != len(metas):
        keep = min(n_rows, len(metas))
        vectors = vectors[:keep]
        metas = metas[:keep]

    qv = embed_texts([query])[0]
    qv = qv / (np.linalg.norm(qv) or 1)  # 查询向量归一化

    if _is_normalized(vectors):
        scores = vectors @ qv                      # 已归一化：点积即余弦
    else:
        norms = np.linalg.norm(vectors, axis=1)    # 旧索引：通用余弦
        scores = vectors @ qv / np.where(norms == 0, 1, norms)

    idx = np.argsort(-scores)[:top_k]
    results = []
    for i in idx:
        meta = metas[i]
        item = dict(meta)
        item["score"] = round(float(scores[i]), 4)
        item["citation"] = _citation(meta)
        item["chunk_id"] = kb_fts.chunk_id_of(
            meta.get("doc_id") or meta.get("filename") or "",
            meta.get("page"), meta.get("chunk_index"),
        )
        results.append(item)
    return results


def ingest_bytes(name: str, data: bytes) -> tuple[bool, str, int]:
    """把一段上传文件的字节切块并追加进索引，返回 (是否成功, 说明, 块数)。

    供"解析即入库"使用：用户上传给 Agent 解析的文件，解析成功后顺手沉淀，
    下次同类问题即可自动带出处，库随使用越攒越全。

    失败不抛异常——入库是**附带收益**，绝不能影响本次解析与回答。
    调用方据返回值决定是否提示用户。

    说明里会**如实区分**两种状态：向量索引与关键词索引都成功时只报块数；
    关键词索引同步失败时附一句提示（向量入库本身仍然成功），
    避免把"一半成功"笼统说成全部成功。

    ⚠️ **这是「临时处理」路径的沉淀**（解析完顺手入库），因此默认语义偏向
    "别拖慢回答"：调用方通常应套 :func:`quick_embed_profile`，让嵌入用短等待
    快速失败 —— 沉淀失败无妨（下次提问再沉淀即可），但对话不能被它卡住。
    真正的"知识库批量导入"走侧栏「知识库投喂」，那条路径可慢但可靠。
    """
    try:
        chunks = chunk_upload(name, data)
    except Exception as exc:  # noqa: BLE001 - 切块失败（格式不支持/文件损坏）
        return False, f"切块失败：{str(exc)[:80]}", 0
    # 过掉空白块：空内容或全空白的文件不应产生索引项
    chunks = [c for c in chunks if (c.text or "").strip()]
    if not chunks:
        return False, "未提取到可入库的文本", 0
    try:
        # append=True：同名文件先移除旧块，避免重复投喂产生重复引用
        build_index(chunks, append=True)
    except Exception as exc:  # noqa: BLE001 - 嵌入通道不可用等
        return False, f"入库失败：{str(exc)[:120]}", 0
    message = f"已沉淀 {len(chunks)} 块"
    if LAST_FTS_SYNC and not LAST_FTS_SYNC.get("ok"):
        message += "（关键词索引未同步，可在侧栏点「重建关键词索引」修复）"
    return True, message, len(chunks)


def ingest_files(items, *, group_token_cap: int | None = None,
                 on_progress=None) -> dict:
    """把多份 ``(文件名, 字节)`` **分组批量**入库（面向「大量文件、可慢但可靠」）。

    为什么需要它（与 :func:`ingest_bytes` 的分工）
    ----------------------------------------------
    - :func:`ingest_bytes` 面向**单份**文件（对话框解析后顺手沉淀）；
    - 本函数面向**批量批量导入**：用户一次选几十上百份资料入库。

    为什么要**分组**而不是一次全塞进去：单次 :func:`build_index` 有
    "整次调用累计等待上限"（默认 :data:`app.embed_batch.DEFAULT_TOTAL_WAIT`）。
    把几百份塞进一次调用会触顶 → **整批作废、重跑要再等一遍**（实测导入
    61 份时就踩过这个坑）。按 token 分组后，每组各自在限内完成，且
    **天然可续**：中断重跑时，已入库的组会被 :func:`prepare_append` 的
    **按文件名去重**跳过，不会重复消费额度 —— 这就是"可恢复"。

    单份文件若自身就超过 ``group_token_cap``，自成一组（不切分块：
    同一文件拆成多次 :func:`build_index` 会被去重逻辑**删掉前一次**的结果）。

    返回 ``{"ok_files", "failed", "chunks", "total", "groups"}``；
    其中 ``failed`` 为 ``[{"name", "reason"}]``（切块或入库失败的份）。
    ``on_progress(info)`` 每组结束后调用一次，``info`` 含
    ``{"group", "groups", "files_done", "files_total", "chunks_done", "total_chunks"}``。
    """
    items = list(items or [])
    if not items:
        return {"ok_files": 0, "failed": [], "chunks": 0,
                "total": chunk_count(), "groups": 0}

    cfg = embed_settings()
    # 默认 cap 取"2 个限速窗口"的 token 量：既能一批装下不少文件，
    # 又能保证单次 build_index 在等待上限内跑完（留足重试余量）。
    cap = int(group_token_cap if group_token_cap is not None
              else max(1, int(cfg["tpm_budget"])) * 2)

    # ---- 1) 逐份切块（本地操作、零 API）；单份失败不中断整批 ----
    prepared: list[tuple[str, list, int]] = []   # (name, chunks, tokens)
    failed: list[dict] = []
    for name, data in items:
        try:
            chunks = [c for c in chunk_upload(name, data) if (c.text or "").strip()]
        except Exception as exc:  # noqa: BLE001 - 格式不支持/文件损坏
            failed.append({"name": name, "reason": f"切块失败：{str(exc)[:80]}"})
            continue
        if not chunks:
            failed.append({"name": name, "reason": "未提取到可入库的文本"})
            continue
        tokens = sum(embed_batch.estimate_tokens(c.text) for c in chunks)
        prepared.append((name, chunks, tokens))

    # ---- 2) 贪心分组：每组累计 token ≤ cap（单份超标者自成一组）----
    groups: list[list] = []
    cur: list = []
    cur_tok = 0
    for row in prepared:
        if cur and cur_tok + row[2] > cap:
            groups.append(cur)
            cur, cur_tok = [], 0
        cur.append(row)
        cur_tok += row[2]
    if cur:
        groups.append(cur)

    # ---- 3) 逐组落盘（每组一次 build_index；组间独立、可续）----
    total_chunks_all = sum(len(ch) for _, ch, _ in prepared)
    ok_files = 0
    ok_chunks = 0
    files_done = 0
    total = chunk_count()
    for gi, group in enumerate(groups, 1):
        merged = [c for _, ch, _ in group for c in ch]
        if merged:
            try:
                total = build_index(merged, append=True)
                ok_files += len(group)
                ok_chunks += len(merged)
            except Exception as exc:  # noqa: BLE001 - 嵌入通道不可用等
                for name, _, _ in group:
                    failed.append({"name": name,
                                   "reason": f"入库失败：{str(exc)[:80]}"})
        files_done += len(group)
        if on_progress is not None:
            try:
                on_progress({
                    "group": gi, "groups": len(groups),
                    "files_done": files_done, "files_total": len(prepared),
                    "chunks_done": ok_chunks, "total_chunks": total_chunks_all,
                })
            except Exception:  # noqa: BLE001 - 回调失败不影响入库
                pass

    return {"ok_files": ok_files, "failed": failed, "chunks": ok_chunks,
            "total": total, "groups": len(groups)}


def remove_files(names, *, dry_run: bool = True) -> dict:
    """按**文件名**从正式索引中移除若干份资料（面向「清理不对口资料」）。

    为什么需要它
    ------------
    在此之前 :mod:`app.kb` 只有 ``rebuild_fts`` / ``restore_index`` /
    ``repair_index`` 三种"整体级"手段，**没有任何按文件名删除单份资料的能力**
    （已知缺陷 L：改动只能整库推倒重来，而整库重建会重新嵌入 → 白烧额度）。
    本函数补齐这一能力，且**零 Embedding 调用** —— 直接把要保留的向量按行
    切片后重写，不碰嵌入服务。

    安全约定（与 :func:`_commit_index` 同一套，一条不减）
    -------------------------------------------------
    1. **默认 ``dry_run=True``**：默认只报告"会删什么、删多少块"，
       **不写任何文件**。必须显式 ``dry_run=False`` 才真正执行 ——
       删除是不可逆操作，不能因为"少传一个参数"就发生。
    2. **写前体检**：既有索引不自洽/不可读时**直接拒绝**（先修好再删），
       避免在坏数据上做减法导致错位。
    3. **写前备份**：备份失败即拒删（宁可不动，也不能把好数据改坏）。
    4. **原子替换**：向量与 meta 各写 ``.tmp`` 再 ``os.replace``。
    5. **FTS 全量同步**：关键词索引走 :func:`_sync_keyword_index`（内部为
       ``kb_fts.rebuild`` 的**真·全量替换**），索引里剩下的严格等于新的 meta，
       因此被删文件的块会**一并从关键词索引消失**（这是修 L 的落点）。

    参数
    ----
    - ``names``：文件名（字符串或字符串序列）。**精确匹配** ``meta["filename"]``，
      不做模糊/前缀匹配（模糊删除的风险远大于便利）。
    - ``dry_run``：``True``（默认）只报告；``False`` 才落盘。

    返回
    ----
    ``{"dry_run", "requested", "matched", "missing", "removed_blocks",
    "kept_blocks", "total_before", "total_after", "dim", "per_file"}``。
    ``missing`` 为**请求了但索引里不存在**的文件名（拼写错时能立刻发现，
    而不是"删了 0 块也报成功"）。
    """
    req = [names] if isinstance(names, str) else list(names or [])
    req = [str(n) for n in req if str(n).strip()]

    result = {
        "dry_run": bool(dry_run), "requested": req,
        "matched": [], "missing": [], "removed_blocks": 0,
        "kept_blocks": 0, "total_before": 0, "total_after": 0,
        "dim": 0, "per_file": {},
    }
    if not req:
        return result

    if not META_FILE.exists():
        result["missing"] = list(req)
        return result

    # ---- 写前体检：不自洽/不可读就不做减法 ----
    diag = inspect_index()
    if not diag.get("readable") or not diag.get("consistent"):
        raise IndexInconsistentError(
            "既有索引不自洽，已停止删除以保护数据：" + str(diag.get("message"))
            + "｜请先用 restore_index() 恢复备份或 repair_index() 修复。"
        )

    metas = json.loads(META_FILE.read_text(encoding="utf-8"))
    vectors = np.load(VECTOR_FILE)
    if int(vectors.shape[0]) != len(metas):
        raise IndexInconsistentError(
            f"向量行数({vectors.shape[0]})与元数据行数({len(metas)})不一致，"
            "拒绝删除以免错位。"
        )

    result["total_before"] = len(metas)
    result["dim"] = int(vectors.shape[1]) if vectors.ndim == 2 else 0

    want = set(req)
    present = {m.get("filename", "") for m in metas}
    result["missing"] = sorted(want - present)

    keep_idx = [i for i, m in enumerate(metas) if m.get("filename", "") not in want]
    result["matched"] = sorted(present & want)

    per = {}
    for m in metas:
        f = m.get("filename", "")
        if f in want:
            per[f] = per.get(f, 0) + 1
    result["per_file"] = per
    result["removed_blocks"] = len(metas) - len(keep_idx)
    result["kept_blocks"] = len(keep_idx)
    result["total_after"] = len(keep_idx)

    if dry_run or not result["removed_blocks"]:
        return result

    # ---- 真正执行：备份 → 原子替换 → FTS 全量同步 ----
    new_vectors = vectors[keep_idx]
    new_metas = [metas[i] for i in keep_idx]

    global LAST_COMMIT_BACKUP
    LAST_COMMIT_BACKUP = None
    try:
        LAST_COMMIT_BACKUP = create_backup(
            reason=f"remove_files 前：移除 {len(result['matched'])} 份 / "
                   f"{result['removed_blocks']} 块"
        )
    except Exception as exc:  # noqa: BLE001 - 备份失败一律视为不可写
        raise IndexWriteError(
            f"索引备份失败，已放弃删除以免破坏原索引："
            f"{type(exc).__name__}: {str(exc)[:120]}"
        ) from exc

    _write_index_files(new_vectors, new_metas)

    global LAST_FTS_SYNC
    LAST_FTS_SYNC = _sync_keyword_index(new_metas)
    return result


def _citation(meta: dict) -> str:
    page = meta.get("page")
    return f"{meta['filename']} 第{page}页" if page else meta["filename"]
