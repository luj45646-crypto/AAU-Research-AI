# -*- coding: utf-8 -*-
"""演示案例：材料盘点、一键载入知识库、载入后的检索自证（P2-1）。

设计要点
--------
1. **单一事实来源**：`demo/` 里"应该有哪些文件"只在本模块写一次，
   `scripts/demo_check.py`（预检）与测试都从这里取，避免出现"预检清单和
   实际材料各说各话"。
2. **不偷偷写库**：本模块只提供能力，`load()` 必须由调用方（界面按钮 / 命令行
   ``--yes``）显式触发。载入会**真实改动正式知识库索引**，属数据操作。
3. **幂等**：入库走 :func:`app.kb.ingest_files`，其内部分组前按**文件名去重**，
   所以重复载入不会重复占块，已入库的会被报为 ``skipped``。
4. **轻量导入**：本模块**不在顶层**导入 ``app.kb``（它会拉起 numpy / 文档解析等）。
   ``demo_check.py`` 只需要这里的文件清单，不该为此付出启动知识库栈的代价。
5. **载入后要能自证**：``verify()`` 用预设问题回查检索命中，
   否则"载入了但检索不到"只能靠人肉眼发现。
"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEMO_DIR = ROOT / "demo"

#: 演示材料清单（相对仓库根的路径 → 用途）。**这是唯一事实来源**，
#: ``scripts/demo_check.py`` 的 DM-DEMO 检查与测试都从这里读。
DEMO_FILES: dict[str, str] = {
    "demo/README.md": "演示入口说明、来源与许可、已知局限",
    "demo/方案-示例.docx": "存在缺项的实验方案（用于方案预审）",
    "demo/数据-示例.xlsx": "含显著组 / 不显著组 / 缺失值 / 异常值的数据",
    "demo/资料-示例.txt": "可被知识库检索命中的资料",
    "demo/问题清单.md": "预设问题（含期望观察点与「不能说的话」）",
}

#: 需要**写入知识库**的三份（其余两份是给人看的，不入库）。
INGEST_NAMES: tuple[str, ...] = (
    "资料-示例.txt",
    "方案-示例.docx",
    "数据-示例.xlsx",
)

#: 载入后用于自证的预设问题。**必须与 ``demo/问题清单.md`` 的 A1/A2/A3 保持一致**
#: ——`tests/demo_kit_test.py` 会检查这几句话确实出现在问题清单里。
#: 代码与散文两处各写一遍是刻意的：只放在代码里，演示者看不到；
#: 只放在散文里，程序没法自证。用测试把两者钉在一起。
VERIFY_QUESTIONS: tuple[str, ...] = (
    "演示数据里，施氮量和产量是什么关系？",
    "减氮 20% 处理的小区产量是多少？",
    "小区产量的测定口径是什么？",
)

#: 「知识库里没有」的对照问题：正确答案是"没有相关资料"，不是给数值。
#: 演示时可以用它证明系统不会拿别处的知识硬凑答案。
ABSENT_QUESTION = "演示地块的田间持水量是多少？"


class DemoMaterialsMissing(RuntimeError):
    """演示材料不齐全。**不自动生成**：缺材料时应当报错，而不是悄悄补一份。"""

    def __init__(self, missing: list[str]) -> None:
        self.missing = missing
        super().__init__(
            "演示材料缺失：" + "、".join(missing)
            + "；请先运行 python scripts/make_demo_materials.py 生成二进制材料，"
              "并确认 demo/ 下的文本材料未被移动。"
        )


def relative_paths() -> list[str]:
    """返回清单里的相对路径（供预检/测试逐项核对）。"""
    return list(DEMO_FILES)


def missing_files() -> list[str]:
    """磁盘上缺失的材料（相对路径）。"""
    return [rel for rel in DEMO_FILES if not (ROOT / rel).exists()]


def existing_files() -> list[str]:
    return [rel for rel in DEMO_FILES if (ROOT / rel).exists()]


def ingest_items() -> list[tuple[str, bytes]]:
    """返回 ``[(文件名, 字节)]``，只含需要入库的三份。

    文件名用**去扩展名之外的原名**（`资料-示例.txt`）而不是路径：知识库按文件名
    去重与展示，带路径会让引用里出现 ``demo/资料-示例.txt`` 这种仓库内部结构。
    """
    missing = [n for n in INGEST_NAMES if not (DEMO_DIR / n).exists()]
    if missing:
        raise DemoMaterialsMissing([f"demo/{n}" for n in missing])
    return [(n, (DEMO_DIR / n).read_bytes()) for n in INGEST_NAMES]


def indexed_names() -> set[str]:
    """知识库里已入库的演示文件名集合（不触发嵌入调用）。"""
    from app import kb
    return set(kb.indexed_files())


def status() -> dict:
    """盘点：磁盘上有什么、库里已有什么、还差什么。**只读，不写库、不调模型**。"""
    from app import kb
    on_disk = existing_files()
    want = {n for n in INGEST_NAMES}
    try:
        have = indexed_names() & want
    except Exception as exc:                          # noqa: BLE001
        # 索引读取失败（权限/损坏）不该让整个盘点炸掉，但要如实说明"读不到"，
        # 不能报成"没入库"——那会把已入库误判成待入库。
        return {"ok": False, "on_disk": on_disk, "missing_files": missing_files(),
                "indexed": None, "pending": None,
                "error": f"{type(exc).__name__}: {exc}"[:160],
                "chunk_count": None}
    return {
        "ok": not missing_files(),
        "on_disk": on_disk,
        "missing_files": missing_files(),
        "indexed": sorted(have),
        "pending": sorted(want - have),
        "chunk_count": kb.chunk_count(),
        "error": "",
    }


def load(*, on_progress=None, dry_run: bool = False) -> dict:
    """把需要入库的演示材料写入知识库。

    ``dry_run=True`` 只报"将要做什么"，**绝不写库**——界面的二次确认与命令行的
    默认行为都走它，避免"看一眼就把库改了"。

    返回 ``{"dry_run", "planned", "skipped", "ok_files", "failed", "chunks",
    "total", "chunk_count"}``；``skipped`` 是已入库因而被跳过的文件名。
    """
    items = ingest_items()
    try:
        have = indexed_names()
    except Exception:                                 # noqa: BLE001
        have = set()
    planned = [(n, d) for n, d in items if n not in have]
    skipped = [n for n, _ in items if n in have]

    if dry_run or not planned:
        from app import kb
        return {"dry_run": True, "planned": [n for n, _ in planned],
                "skipped": skipped, "ok_files": 0, "failed": [], "chunks": 0,
                "total": 0, "chunk_count": kb.chunk_count()}

    from app import kb
    report = kb.ingest_files(planned, on_progress=on_progress)
    return {"dry_run": False, "planned": [n for n, _ in planned], "skipped": skipped,
            "ok_files": int(report.get("ok_files", 0)),
            "failed": list(report.get("failed", [])),
            "chunks": int(report.get("chunks", 0)),
            "total": int(report.get("total", 0)),
            "chunk_count": kb.chunk_count()}


def verify(questions: tuple[str, ...] | None = None, top_k: int = 4) -> list[dict]:
    """载入自证：对预设问题做检索，看**演示材料本身**是否被命中。

    判据刻意严格到"文件名必须来自 demo/"：这样"命中"证明的是"演示材料真的进库了"，
    而不是"检索碰巧返回了别的东西"。空库时直接返回 ``index_empty=True``，
    不抛异常——"还没入库"是预期状态，不是错误。
    """
    from app import kb
    out: list[dict] = []
    if kb.is_empty():
        return [{"question": q, "hit": False, "filenames": [],
                 "index_empty": True, "error": "知识库为空"} for q in (questions or VERIFY_QUESTIONS)]
    want = set(INGEST_NAMES)
    for q in (questions or VERIFY_QUESTIONS):
        try:
            hits = kb.search(q, top_k=top_k)
        except Exception as exc:                      # noqa: BLE001
            out.append({"question": q, "hit": False, "filenames": [],
                        "index_empty": False, "error": f"{type(exc).__name__}: {exc}"[:120]})
            continue
        names = [str(h.get("filename", "")) for h in hits]
        out.append({"question": q, "hit": any(n in want for n in names),
                    "filenames": names, "index_empty": False, "error": ""})
    return out


__all__ = [
    "DEMO_DIR", "DEMO_FILES", "INGEST_NAMES", "VERIFY_QUESTIONS", "ABSENT_QUESTION",
    "DemoMaterialsMissing", "relative_paths", "missing_files", "existing_files",
    "ingest_items", "indexed_names", "status", "load", "verify",
]
