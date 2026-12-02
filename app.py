"""AAU Research AI · 应用入口（多页面路由）。

启动：``streamlit run app.py``

本文件只做**入口与路由**：注入视觉层 → 首次配置守卫 → 注册四个一级页面 →
渲染当前页。页面实现在 ``views/``，公共能力在 ``ui_*.py``：

    views/assistant.py   科研助手（简洁首页 + 聊天工作区）
    views/knowledge.py   知识库（资料集中管理）
    views/history.py     历史记录（任务详情 + Word/PDF 导出）
    views/settings.py    系统设置（模型通道 / 审查口径 / 维护）
    ui_theme.py          视觉层：设计 token、CSS、产品头部
    ui_render.py         结果渲染：正文 / 依据 / 轨迹 / 审查 / 右栏面板
    ui_kb.py             知识库界面能力：状态探测、种子初始化、索引体检
    ui_export.py         导出：Word（零依赖 zipfile）/ PDF（pymupdf 中文字体）
    ui_nav.py            导航与会话状态（多页面公共外壳）

流程：模型规划【工具计划】→ 主控按计划调工具 → 观察回灌 → 综合输出六段 →
ResearchGuard 三类确定性核查 → 结论可信度分级 → 落库（可在「历史记录」页导出）。

⚠️ 兼容性：既有测试（``tests/app_test.py``、``tests/dispatch_test.py``）按**路径**
执行本文件并直接访问若干符号（``render_protocol`` / ``collect_evidence`` /
``_score_label`` / ``SECTIONS`` 等）。拆分后这些符号的定义已移入 ``ui_render`` /
``ui_export``，故在此**原样重新导出**，保证外部契约不变。

功能口径与改造前一致（工具调度、预审、统计、Guard、可信度、落库、历史回看）。
"""
from __future__ import annotations

import streamlit as st

import deploy

# 阶段 5（5-1）：先把标准输出/错误切到 UTF-8 再谈别的。
# 界面与日志里有 `⇒`、`｜` 这类字符，裸容器（LANG=C）下 print 会直接抛
# UnicodeEncodeError —— 一个"日志里有箭头"的小事能带崩整条任务，故放在最前。
deploy.ensure_utf8_stdio()

# ---------------------------------------------------------------------------
# 符号再导出：维持既有测试与外部调用方的导入口径不变。
# 拆分只是"换了实现位置"，不是"改了对外能力"。
# ---------------------------------------------------------------------------
from prompts import SECTIONS                                              # noqa: F401
from agent_core import (                                                  # noqa: F401
    PHASE_ANALYZE,
    PHASE_DONE,
    PHASE_KB,
    PHASE_LABEL,
    PHASE_PLAN,
    PHASE_REVIEW,
    PHASE_SYNTH,
    PHASE_TOOL,
    PHASE_TOOLS,
    PHASE_UNDERSTAND,
    run_agent,
)
from ui_render import (                                                   # noqa: F401
    NOT_CALLED_TEXT,
    SEVERITY_HELP,
    STATUS_TEXT,
    _MODE_TEXT,
    _PHASE_EXPECT,
    _cite_of,
    _evidence_key,
    _hit_sources,
    _score_label,
    collect_evidence,
    format_trace,
    phase_html,
    phase_row_html,
    render_answer,
    render_charts,
    render_credibility,
    render_evidence,
    render_guard_report,
    render_protocol,
    render_reports,
    render_retrieval,
    render_secondary,
    render_trace,
    render_trace_steps,
    retrieval_summary,
    status_panel_html,
)
from ui_kb import kb_available, kb_fts_status                              # noqa: F401
from ui_theme import inject_css, render_semantic_title                     # noqa: F401
from ui_export import (                                                    # noqa: F401
    record_to_blocks,
    record_to_docx,
    record_to_pdf,
    safe_filename,
)
from ui_nav import NAV_ITEMS, bootstrap_session, build_pages, run as nav_run  # noqa: F401


# ---------------------------------------------------------------------------
# 主流程：交给 ui_nav.run()（内部完成 set_page_config / CSS / 守卫 / 导航 / 渲染）。
# ---------------------------------------------------------------------------
nav_run()
