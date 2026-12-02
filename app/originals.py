"""用户上传**原件**的持久化（阶段 2C）。

为什么要有这一层，而不是在 `ingest_files` 里顺手存一份
----------------------------------------------------
《阶段0-D》把"用户上传的原始文件"定为 **P0**（丢了不可再生），把"分块文本 /
向量 / 关键词索引"定为 **P1**（丢了可由原件重建）。两者的落点因此必须分开：

  · **原件 → `BlobStore`**（权威副本，本模块负责）；
  · **索引 → `INDEX_DIR`**（工作副本，`app/kb.py` 的现有路径，本模块不碰）。

把"存原件"塞进 `app/kb.py:ingest_files` 会同时踩两条红线：

  1. **采集链路会跟着落盘**：`app/webcollect/pipeline.py:874` 也调 `ingest_files`，
     而采集件按裁决只作 P2 缓存（《阶段0-D》#8）——"缓存"写成"权威副本"是过度承诺；
  2. **原件与索引的成功与否被绑死**：索引失败（嵌入通道没配、网络不通）时原件
     也不存 —— 可原件才是用户不可再生的资产，索引重跑 embedding 就能回来。

因此写原件的动作**只放在用户上传路径**（`views/knowledge.py` 的"入库到知识库"），
本模块提供可离线测试的实现。对话附件（`agent_core.py:1548` 的 `ingest_bytes`）
与采集件**刻意不调用本模块**：前者"仅本次提问有效"，后者只是缓存。

一致性策略（对应约束 10：不留孤儿、不记假的成功）
------------------------------------------------
1. **先写内容、后写元数据**：内容经 `LocalBlobStore.put`（临时文件 + `os.replace`
   原子替换）落盘，失败就**不写元数据** ⇒ 不会出现"有记录、没文件"这种最坏状态。
2. **元数据失败要回收内容**：`kb_files` 行插入失败时，若该对象已无任何行引用，
   就把它删掉 ⇒ 不留孤儿。键形如 ``kb/{owner}/…``，**键内已含归属**，回收不可能
   误删他人的对象。
3. **重复上传按内容幂等**：同 owner 同 sha256 只保留一行、一个存储对象
   （`UNIQUE(owner_id, sha256)` + 内容哈希键）；**同名不同内容** sha256 不同 ⇒
   两份原件并存、互不覆盖（Q1 裁决）。
4. **不套用 Agent 单次结果的 token 上限**（约束 9）：那把尺子量的是"塞进提示词的
   工具结果"，原件根本不进提示词；用它来判"能不能存"会把大文件误判成不可保存。
   本模块也**不自造体积上限** —— 上传入口（Streamlit uploader）本身有上限。
5. **删除是显式的**：`delete_original()` 先删行、再无引用才删对象。

与**索引去重**的关系（约束 8）
----------------------------
索引侧仍按**文件名**去重（`app/kb.py` 的 `prepare_append`），本阶段刻意不动：
改去重键等于改检索结果。本模块只做"原件按内容去重"，两者互不干扰。
"""

from __future__ import annotations

import mimetypes
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from typing import Any

import identity
import persistence
import store

#: 元数据表（阶段 2A 随 `store.py` 建好，此处**只写不建**）。
TABLE = "kb_files"

#: 本 owner 的对象前缀。键规范是 ``kb/{owner_id}/{sha256[:32]}.{ext}``
#: （《阶段0-D》第四章），故孤儿巡检只在**自己这段前缀内**下结论。
_PREFIX = "kb"


def _now() -> str:
    """与 SQLite ``datetime('now')`` 同格式（可排序、可比较）。"""
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _digest(data: bytes) -> str:
    return sha256(data).hexdigest()


def _norm_name(name: str) -> str:
    """只取基础名。

    `name` 进的是**元数据列**，不是路径（磁盘键由内容哈希决定），所以这不是
    安全防线；去掉目录部分是为了界面展示与排障时不再出现 ``../`` 这类噪声。
    """
    text = (name or "").strip().replace("\\", "/")
    base = text.rsplit("/", 1)[-1].strip()
    return base or "未命名文件"


def _ext_of(name: str) -> str:
    suffix = Path(name).suffix
    return suffix[1:] if suffix.startswith(".") else suffix


def _mime_of(name: str, mime: str | None) -> str:
    if mime and str(mime).strip():
        return str(mime).strip()
    guessed, _ = mimetypes.guess_type(name)
    return guessed or "application/octet-stream"


def _owner_prefix(owner: str) -> str:
    return f"{_PREFIX}/{owner.strip()}"


def _scoped(owner: str):
    """当前归属的范围化状态库（本模块**每个对外函数**都经此取得）。

    与 `skill_manager._scoped` 同一口径：**先 `store.init_db()` 再取视图**。
    `kb_files` 是由 `store` 的 schema 建的，不初始化就会出现"库里没这张表"的
    假故障 —— 上传路径不该依赖"应用启动时恰好建过表"这种隐式前提。
    （跨进程端到端实测过：全新库直接存原件，正好炸在这一步。）
    """
    store.init_db()
    return persistence.get_state_store().scoped(owner)


def _refcount(owner: str, key: str) -> int:
    """该对象在**本归属内**被多少行引用（键已含归属，故不必跨归属统计）。"""
    row = _scoped(owner).one(
        "SELECT COUNT(*) FROM kb_files WHERE {owner} AND blob_key = :blob_key",
        {"blob_key": key},
    )
    return int(row[0]) if row else 0


# =====================================================================
# 写：上传路径唯一入口
# =====================================================================

def save_original(name: str, data: bytes, *, mime: str | None = None) -> dict[str, Any]:
    """把一份上传原件落成"内容 + 元数据"，返回结果字典（**不抛业务异常**）。

    返回 ``status``：
      · ``saved``   —— 新存了一份原件；
      · ``reused``  —— 同内容已存在，复用既有对象（幂等）；
      · ``skipped`` —— 空文件，不保留；
      · ``failed``  —— 写盘或元数据失败，``reason`` 说明原因（调用方必须如实展示）。

    为什么不抛异常：上传循环里"某一份失败"不应中断整批；调用方要的是**逐份结果**，
    好把失败原样告诉用户（约束 10：不许把失败记成成功）。
    """
    owner = identity.require_owner()
    clean_name = _norm_name(name)

    if not data:
        # 0 字节没有内容可重建，留下只会变成"索引永远消费不了"的噪音。
        return {"status": "skipped", "reason": "空文件（0 字节）不保留原件",
                "name": clean_name}

    digest = _digest(data)
    key = persistence.blob_key(owner, data, _ext_of(clean_name))
    blob = persistence.get_blob_store()
    scoped = _scoped(owner)

    existing = scoped.one(
        "SELECT id, blob_key FROM kb_files WHERE {owner} AND sha256 = :sha256",
        {"sha256": digest},
    )
    if existing is not None:
        file_id = str(existing[0])
        held = str(existing[1] or "") or key
        # 记录在、内容缺（曾换盘或被清理）时补写：元数据指向的原件必须真的在。
        if not blob.exists(held):
            try:
                blob.put(held, data)
            except OSError as exc:
                return {"status": "failed", "name": clean_name,
                        "reason": f"原件补写失败：{exc}"}
        return {"status": "reused", "file_id": file_id, "blob_key": held,
                "sha256": digest, "size": len(data), "name": clean_name}

    # ① 先落内容（原子替换）。失败即返回，绝不写元数据。
    try:
        blob.put(key, data)
    except OSError as exc:
        return {"status": "failed", "name": clean_name,
                "reason": f"原件写入失败：{exc}"}

    # ② 再落元数据。失败则回收刚写的对象（仅当无引用），不留孤儿。
    file_id = f"kf-{digest[:24]}"
    try:
        scoped.insert_owned(TABLE, {
            "id": file_id,
            "name": clean_name,
            "sha256": digest,
            "size": len(data),
            "mime": _mime_of(clean_name, mime),
            "blob_key": key,
            "created_at": _now(),
        })
    except Exception as exc:                      # noqa: BLE001 - 如实转成逐份结果
        # 并发下另一路可能刚插了同一内容：那不是失败，按"复用"如实回报。
        again = None
        try:
            again = scoped.one(
                "SELECT id, blob_key FROM kb_files WHERE {owner} AND sha256 = :sha256",
                {"sha256": digest},
            )
        except Exception:                          # noqa: BLE001
            again = None
        if again is not None:
            return {"status": "reused", "file_id": str(again[0]),
                    "blob_key": str(again[1] or "") or key, "sha256": digest,
                    "size": len(data), "name": clean_name}
        if _refcount(owner, key) == 0:
            try:
                blob.delete(key)
            except Exception:                      # noqa: BLE001 - 回收失败不掩盖主因
                pass
        return {"status": "failed", "name": clean_name,
                "reason": f"元数据写入失败：{exc}"}

    return {"status": "saved", "file_id": file_id, "blob_key": key,
            "sha256": digest, "size": len(data), "name": clean_name}


# =====================================================================
# 读
# =====================================================================

def _row(file_id: str) -> tuple | None:
    owner = identity.require_owner()
    return _scoped(owner).one(
        "SELECT id, name, sha256, size, mime, blob_key, indexed_at, created_at "
        "FROM kb_files WHERE {owner} AND id = :id",
        {"id": file_id},
    )


def get_original_meta(file_id: str) -> dict[str, Any] | None:
    """按 id 取元数据（限本归属；他人或不存在 → ``None``）。"""
    row = _row(file_id)
    if row is None:
        return None
    blob = persistence.get_blob_store()
    return {"id": str(row[0]), "name": row[1], "sha256": row[2], "size": row[3],
            "mime": row[4], "blob_key": str(row[5]), "indexed_at": row[6],
            "created_at": row[7], "present": blob.exists(str(row[5]))}


def read_original(file_id: str) -> bytes:
    """从持久化存储读回原件字节。

    两种失败**分开抛**，不混成一个 ``None``：
      · ``KeyError``        —— 没有这条元数据（越权或 id 不对）；
      · ``FileNotFoundError``—— 有元数据但**内容缺失**（真实的数据丢失，必须暴露）。
    """
    meta = get_original_meta(file_id)
    if meta is None:
        raise KeyError(f"没有这份原件的元数据：{file_id}")
    path = persistence.get_blob_store().path_for(meta["blob_key"])
    if not path.is_file():
        raise FileNotFoundError(
            f"元数据存在但原件缺失：{meta['blob_key']}（{meta['name']}）"
        )
    return path.read_bytes()


def list_originals() -> list[dict[str, Any]]:
    """本归属的全部原件元数据（含"内容是否还在"），按创建时间倒序。"""
    owner = identity.require_owner()
    rows = _scoped(owner).query(
        "SELECT id, name, sha256, size, mime, blob_key, indexed_at, created_at "
        "FROM kb_files WHERE {owner} ORDER BY created_at DESC, id DESC"
    )
    blob = persistence.get_blob_store()
    return [{"id": str(r[0]), "name": r[1], "sha256": r[2], "size": r[3],
             "mime": r[4], "blob_key": str(r[5]), "indexed_at": r[6],
             "created_at": r[7], "present": blob.exists(str(r[5]))} for r in rows]


# =====================================================================
# 删
# =====================================================================

def delete_original(file_id: str) -> dict[str, Any]:
    """删一行元数据；对象**仅在无引用时**才删（内容哈希键可能被多行共享）。"""
    owner = identity.require_owner()
    meta = get_original_meta(file_id)
    if meta is None:
        return {"status": "not_found", "file_id": file_id}
    _scoped(owner).execute(
        "DELETE FROM kb_files WHERE {owner} AND id = :id", {"id": file_id}
    )
    removed = False
    if _refcount(owner, meta["blob_key"]) == 0:
        persistence.get_blob_store().delete(meta["blob_key"])
        removed = True
    return {"status": "deleted", "file_id": file_id, "blob_removed": removed}


# =====================================================================
# 孤儿巡检（约束 10 的兜底）：只在自己归属的前缀内下结论
# =====================================================================

def _own_blob_files() -> list[str]:
    """本归属前缀下**当前存在**的对象键（跳过原子写的临时文件）。"""
    owner = identity.require_owner()
    root = persistence.get_blob_store().root
    base = root / _PREFIX / owner.strip()
    if not base.is_dir():
        return []
    keys = []
    for path in base.rglob("*"):
        if not path.is_file():
            continue
        if ".tmp" in path.name:
            continue
        keys.append(path.relative_to(root).as_posix())
    return sorted(keys)


def orphan_report() -> dict[str, Any]:
    """列出"有对象、无元数据行"的孤儿（只统计本归属）。"""
    owner = identity.require_owner()
    referenced = {str(r[0]) for r in _scoped(owner).query(
        "SELECT blob_key FROM kb_files WHERE {owner}"
    )}
    files = _own_blob_files()
    orphans = [k for k in files if k not in referenced]
    return {"referenced": len(referenced), "files": len(files), "orphans": orphans}


def delete_orphans() -> dict[str, Any]:
    """删掉孤儿对象（供维护入口调用）。**绝不**碰有引用的对象。"""
    report = orphan_report()
    blob = persistence.get_blob_store()
    removed = []
    for key in report["orphans"]:
        try:
            blob.delete(key)
            removed.append(key)
        except OSError:
            continue
    return {"removed": removed, "count": len(removed)}


# =====================================================================
# 后端能力（约束 4：不得声称云端持久）
# =====================================================================

def durability() -> dict[str, Any]:
    """如实描述**原件当前存在哪、能扛住什么**。

    本地目录后端能扛住"进程重启"甚至"整机重启"（它就是普通磁盘文件），
    但**不能**当作云端权威存储：容器/临时文件系统（如 Streamlit Cloud）
    重建实例时该目录会一起消失。云端权威存储属**阶段 4** 的既定交付物
    （《阶段0-D》#2、《阶段0-B》D3：阶段 1–3 零新增依赖），此处不声称已具备。
    """
    blob = persistence.get_blob_store()
    return {
        "backend": blob.backend,
        "authoritative": True,
        "cloud_durable": False,
        "note": "原件保存在本机数据目录（blobs/），进程与系统重启后仍在；"
                "若部署在容器/临时文件系统（如 Streamlit Cloud），实例重建会连同"
                "该目录一起丢失 —— 云端权威存储将在后续版本提供（对象存储）。",
    }
