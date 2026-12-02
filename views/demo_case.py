# -*- coding: utf-8 -*-
"""演示案例区块：材料盘点 + 一键载入 + 载入后检索自证（P2-1）。

落点为什么在**知识库页**而不是科研助手页
----------------------------------------
"载入演示案例"的实际动作是**写入知识库索引**（本机当前约 8 万块）。
把它放在助手页 = 让用户在"提问的地方"碰到一个会改库的按钮；
放在知识库页 = 与其它入库动作同处一页，"它是一次入库"这件事在界面上
不言自明。演示时先说"我们要往库里放三份材料"，比事后解释更省事。

界面纪律（沿用本页既有约定）
----------------------------------------
* **不自动执行**：进入页面只读盘点（``status()`` 不写库、不调模型）；
* **二次确认**：必须先勾选"我知道这会写入正式知识库"才可点载入；
* **不谎报**：读不到索引时显示"读不到"，**不**显示成"没入库"；
  材料缺失时显示缺哪份，**不**自动生成（避免"看起来齐了"）。
"""
from __future__ import annotations

from html import escape

import streamlit as st

from app import demo_kit


def _render_material_table(status: dict) -> None:
    rels = demo_kit.relative_paths()
    on_disk = set(status["on_disk"])
    rows = []
    for rel in rels:
        ok = rel in on_disk
        mark = "已就绪" if ok else "**缺失**"
        rows.append(f"| `{rel}` | {mark} | {demo_kit.DEMO_FILES[rel]} |")
    st.markdown("| 材料 | 状态 | 用途 |\n|---|---|---|\n" + "\n".join(rows))


def _render_load_result(result: dict) -> None:
    if result.get("dry_run"):
        st.info("本次只是计划，未写入。")
        return
    st.success(f"已入库 {result['ok_files']} 份，新增 {result['chunks']} 块；"
               f"当前知识库 {result['chunk_count']} 块。")
    if result["skipped"]:
        st.caption("跳过（已入库，重复执行不会重复占块）：" + "、".join(result["skipped"]))
    if result["failed"]:
        st.error(f"{len(result['failed'])} 份未入库：")
        for item in result["failed"]:
            st.caption(f"· {item.get('name')}：{item.get('reason')}")
        st.caption("多半是嵌入通道不可用：查 EMBEDDING_BASE_URL / EMBEDDING_API_KEY / EMBEDDING_MODEL。")


def _render_verify(rows: list[dict]) -> None:
    bad = [r for r in rows if not r["hit"]]
    for row in rows:
        mark = "命中" if row["hit"] else "**未命中**"
        names = "、".join(row["filenames"][:3]) or "（无结果）"
        st.markdown(f"- [{mark}] {escape(row['question'])}  \n"
                    f"  <span class='meta'>取回：{escape(names)}</span>",
                    unsafe_allow_html=True)
        if row["error"]:
            st.caption(f"  错误：{row['error']}")
    if bad:
        st.warning(f"{len(bad)} 个问题未命中演示材料——检索链路可能有问题，"
                   "**不要**据此开始演示。")
    else:
        st.caption("自证通过：预设问题均命中 demo/ 材料。")


def render_demo_case() -> None:
    """演示案例区块入口（由知识库页在折叠区内调用）。"""
    st.markdown('<div class="ahu-sec">演示案例</div>', unsafe_allow_html=True)
    st.caption("以下材料**全部是合成材料**（本项目自行编写，无第三方素材），"
               "用于演示系统能力与边界，**不得**当作科研结论或生产依据。"
               "材料内已逐段标注这一点。")

    try:
        status = demo_kit.status()
    except Exception as exc:  # noqa: BLE001 - 盘点异常不应拖垮整页
        st.warning(f"演示案例状态读取失败：{type(exc).__name__}: {str(exc)[:120]}")
        return

    _render_material_table(status)

    if status["missing_files"]:
        # ⚠️ 2026-12-02 云端适配（本文件唯一一处刻意偏离开发件）：
        #    部署件按 JUDGE_DEMO_FLOW.md 的裁剪策略**不含** demo/ 与 scripts/
        #    （演示案例是本地开发期能力；云端兜底走「种子资料初始化」）。
        #    原先这里无条件 ``st.error`` + "请先执行 python scripts/make_demo_materials.py"，
        #    于是评委在知识库页看到的是**一条红色报错 + 一个跑开发脚本的要求** ——
        #    那是开发期提示，不是产品缺陷，却会让人误判"系统不可用"。
        #    改为中性说明，并把入口直接指向云端兜底路径。
        st.info("本页演示案例的材料未随本次部署分发，因此不能一键载入。"
                "要演示检索与出处引用，请用上方「种子资料初始化」——"
                "随应用自带一份自撰示例资料，约 5 个文本块、一次嵌入调用。")
        st.caption("系统**不会**自动补齐材料——「看起来齐了」比「明确缺了」更危险。"
                   "（开发环境可执行 `python scripts/make_demo_materials.py` 生成并自检。）")
        return

    if status["indexed"] is None:
        # 读不到索引 ≠ 没入库：如实区分这两种情况，否则会误导用户重复载入。
        st.warning(f"知识库状态读取失败（{status['error']}），"
                   "此时**无法判断**材料是否已入库，请先修索引读取再操作。")
        return

    st.markdown(f"- 已入库：{'、'.join(status['indexed']) or '（无）'}\n"
                f"- 待入库：{'、'.join(status['pending']) or '（无，已是最新）'}\n"
                f"- 当前知识库规模：**{status['chunk_count']} 块**")

    recent = st.session_state.get("demo_load_result")
    if recent:
        _render_load_result(recent)

    if status["pending"]:
        confirmed = st.checkbox(
            "我知道这会**写入正式知识库索引**（当前 "
            f"{status['chunk_count']} 块），并已备份或知道如何回滚。",
            key="demo_load_confirm")
        if st.button("一键载入演示案例", type="primary", key="demo_load_btn",
                     disabled=not confirmed,
                     help="重复点击是安全的：已入库的文件会按文件名跳过。"):
            with st.spinner("正在入库（需要调用嵌入通道，请稍候）…"):
                try:
                    st.session_state["demo_load_result"] = demo_kit.load()
                except Exception as exc:  # noqa: BLE001
                    st.session_state["demo_load_result"] = None
                    st.error(f"载入失败：{type(exc).__name__}: {str(exc)[:160]}")
                else:
                    st.rerun()
    else:
        st.caption("演示材料已在库中，无需重复载入。")

    if st.button("验证检索命中（用预设问题自证）", key="demo_verify_btn"):
        with st.spinner("正在检索…"):
            try:
                st.session_state["demo_verify_result"] = demo_kit.verify()
            except Exception as exc:  # noqa: BLE001
                st.error(f"检索自证失败：{type(exc).__name__}: {str(exc)[:160]}")
    if st.session_state.get("demo_verify_result"):
        _render_verify(st.session_state["demo_verify_result"])

    st.caption("完整演示脚本（含「期望观察点」与「不能说的话」）见 `demo/问题清单.md`；"
               "示例问题：" + "；".join(demo_kit.VERIFY_QUESTIONS)
               + f"；以及边界对照问题：{demo_kit.ABSENT_QUESTION}"
               "（正确答案是「知识库中没有」，不是给数值）。")
