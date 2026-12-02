"""科研数据图表：把统计结果渲染成**内联 SVG**（零新增依赖）。

为什么自己写而不引 matplotlib
----------------------------
``ARCHITECTURE.md §2.11`` 明确「**不引入新依赖**」（交付形态是"评委自己跑"，
依赖越少越好），且实测本机 **matplotlib 未安装**。本项目已有先例：
``ui_export.py`` 手写 .docx（zipfile）/ .pdf，``ui_theme.py`` 手写品牌 SVG。
本模块沿用同一条路线：**标准库字符串拼 SVG**，统计量仍由 ``stats.py``
（pandas + scipy）真实计算 —— 图表只是"把已算好的数字画出来"，
**绝不在绘图里重算统计**（那会造出第二份口径，违反单一来源）。

设计边界（如实）
----------------
- 只画**有限几种**图，够演示与自查即可，不做通用绘图库：
    · 分组均值柱状图（``compare_groups`` 的 ``group_means`` 直接可用）
    · 数值列箱线图（``describe`` 的 min/q25/median/q75/max 直接可用）
- **不画**：散点、折线时序、热力图（需要原始行数据，且当前无对应诉求）。
- 数据缺项一律**如实跳过并在 note 里说明**，不补零、不猜值
  （与 ``stats.py``「样本不足时明确说明无法检验」同一条纪律）。

为什么返回 SVG 字符串而不是 bytes
--------------------------------
助手页用 ``st.markdown(..., unsafe_allow_html=True)`` 渲染（见
``views/assistant.py``），SVG 直接内联即可显示，**不需要新的下载/文件通道**。
这也避开了"动 ``ui_export`` 导出管线"的连带风险。

对外接口：
    chart_specs(frame)          -> 由 DataFrame 直接产出一份图表规格列表
    render_svg(spec)            -> 单个规格 → SVG 字符串
    render_all(frame)           -> {"charts": [...], "skipped": [...]}

⚠️ **规格与图形分离**（F 块落库口径）：``chart_specs`` 产出的每个规格里带的是
``payload``（真实统计数字），**不带 SVG 字符串**；SVG 由 :func:`render_spec`
在渲染时现画。好处与 ``protocol`` 存结构字典、渲染层再排版同构——
库里留的是"算出来的数字"，历史回看重画出的图与数据**永远同源**，
也不必把几百行 XML 反复写进任务表。
"""
from __future__ import annotations

from typing import Any

import pandas as pd

#: 画布与配色。与 ``ui_theme.py`` 的 ``--ahu-blue`` 同值（#0284C7，天青蓝），
#: 但**刻意不 import ui_theme**：本模块会被工作线程 import，
#: 而 ui_theme 属界面层（同 task_result.py 的分离理由）。
#: ⚠️ 2026-11-28 配色经历**三次**换代：
#:     ① 旧蓝色系（#2563EB + 暖灰 #2C2C2A/#5F5E5A/#B4B2A9）→ teal 体系（#0F766E）
#:     ② teal → **中性近黑**（用户否决绿系：「不行这绿色好难受，全部改成白底黑字」）
#:     ③ 中性近黑 → **天青蓝**（第 56 轮「去祭奠感」：引入一处点睛色 + 冷灰换暖灰）
#:    **三处色值必须与 ui_theme.py 逐字同值**，改一侧必改另一侧：
#:      _PALETTE[0] ≡ --ahu-blue · _TEXT ≡ --ahu-ink · _MUTED ≡ --ahu-ink-2。
#: ⚠️ 换首项不是"只换一个值"：`_PALETTE[0]` 由近黑变为品牌色 #0284C7，必须重算
#:    **相邻色色相距离**（有断言钉住 ≥60°）—— 实测最小 91.3°（在 #4338CA↔#9D174D
#:    之间，与本项无关），首项与左右邻（#C2410C 162.9° / #B45309 174.4°）均远大于门槛。
#: ⚠️⚠️ **首项的对比度门槛与其余 7 色不同**（第 56 轮如实调整，不是"为过测试放宽"）：
#:    首项 = 品牌主色 #0284C7，白底 **4.10** —— 低于旧版"每色 >=4.5"的自我要求。
#:    判定依据：**柱色是"承载类别信息的图形对象"**，WCAG 1.4.11 对它的门槛是 **3.0**
#:    （旧版那条 4.5 是照"文字"口径写的，属**门槛套错了对象**，非标准更严）。
#:    其余 7 色**仍保持 >=4.5**（实测最差 #4D7C0F 4.99）⇒ 标准未被整体降低，
#:    只把"品牌主色那一根柱"按图形门槛判定。
_WIDTH = 640
_HEIGHT = 300
_PAD_L, _PAD_R, _PAD_T, _PAD_B = 56, 20, 28, 52
#: 8 色定性色板。选用标准：① 每色白底对比度 ≥ 4.5（最差 #4D7C0F 4.99，最高 #4338CA 7.90）；
#: ② 相邻两色色相距离 ≥ 90°（实测最小 91.3°，最大 177.5°），保证并排柱可辨。
#: ⚠️ 首项固定为品牌主色：单序列图（最常见情形）直接用主色，与全站视觉同源。
_PALETTE = ("#0284C7", "#C2410C", "#4338CA", "#9D174D", "#0369A1",
            "#4D7C0F", "#6D28D9", "#B45309")
#: 轴线色。历史：旧值 #B4B2A9（暖灰，白底仅 2.13）→ teal 调 #7E9693（3.15）。
#: 箱线图的须线、坐标轴线都承载 min/max/q25/q75 的读数，不是纯装饰，
#: 故必须过 WCAG 1.4.11 对"承载信息的图形对象"要求的 3:1。
#: 第 56 轮随"冷灰换暖灰"一并改为**暖灰 #8C837C**：白底 3.72 / 次级面 3.46 ——
#: **两底都过 3.0 且余量比上一版更足**（旧 #848C99 为 3.39 / 3.16）。
#: ⚠️ 轴线属"承载 min/max/q25/q75 读数的信息图形"，必须始终过 3.0，换色须重算。
_AXIS = "#8C837C"
_TEXT = "#1F2328"
_MUTED = "#57534E"

#: 最多画几张图。多了画面被淹没，也拖慢渲染。
MAX_CHARTS = 2
#: 单个图最多画几根柱（分组均值图）。
MAX_BARS = 12


def _esc(text: Any) -> str:
    """XML 转义。文件名/列名可能含 & < >（如 "A&B 处理"），不转义会破坏 SVG。"""
    s = str(text if text is not None else "")
    return (s.replace("&", "&amp;").replace("<", "&lt;")
             .replace(">", "&gt;").replace('"', "&quot;"))


def _fmt(value: float | None, digits: int = 3) -> str:
    """数值标签格式化；None 如实显示 "—"（不写成 0）。"""
    if value is None:
        return "—"
    try:
        f = float(value)
    except (TypeError, ValueError):
        return "—"
    if f == int(f) and abs(f) < 1e12:
        return str(int(f))
    return f"{f:.{digits}g}"


def _nice_axis(vmin: float, vmax: float) -> tuple[float, float, list[float]]:
    """给一组值算"好看的"轴范围与刻度（0 基线优先）。"""
    import math

    if vmax == vmin:
        vmax = vmin + 1.0
    # 柱状图从 0 起更诚实（避免"截断纵轴放大差异"的误导性画法）
    lo = min(0.0, vmin)
    hi = vmax
    span = hi - lo
    if span <= 0:
        span = 1.0
    raw_step = span / 4.0
    mag = 10 ** math.floor(math.log10(raw_step)) if raw_step > 0 else 1.0
    for mult in (1, 2, 2.5, 5, 10):
        step = mag * mult
        if step >= raw_step:
            break
    lo = math.floor(lo / step) * step
    hi = math.ceil(hi / step) * step
    ticks: list[float] = []
    v = lo
    guard = 0
    while v <= hi + step / 2 and guard < 24:
        ticks.append(round(v, 10))
        v += step
        guard += 1
    if len(ticks) < 2:
        ticks = [lo, hi]
    return lo, hi, ticks


def _y(value: float, lo: float, hi: float) -> float:
    """数据值 → 画布 y 坐标（y 轴向下，故反转）。"""
    plot_h = _HEIGHT - _PAD_T - _PAD_B
    if hi <= lo:
        return _PAD_T + plot_h
    return _PAD_T + plot_h * (1 - (value - lo) / (hi - lo))


def _axes(lo: float, hi: float, ticks: list[float], ylabel: str) -> str:
    plot_bottom = _HEIGHT - _PAD_B
    parts = [
        f'<line x1="{_PAD_L}" y1="{_PAD_T}" x2="{_PAD_L}" y2="{plot_bottom}" '
        f'stroke="{_AXIS}" stroke-width="1"/>',
        f'<line x1="{_PAD_L}" y1="{plot_bottom}" x2="{_WIDTH - _PAD_R}" '
        f'y2="{plot_bottom}" stroke="{_AXIS}" stroke-width="1"/>',
    ]
    for t in ticks:
        ty = _y(t, lo, hi)
        parts.append(
            f'<line x1="{_PAD_L - 4}" y1="{ty:.1f}" x2="{_WIDTH - _PAD_R}" '
            f'y2="{ty:.1f}" stroke="{_AXIS}" stroke-width="0.5" '
            f'stroke-dasharray="3 3" opacity="0.5"/>')
        parts.append(
            f'<text x="{_PAD_L - 8}" y="{ty:.1f}" text-anchor="end" '
            f'dominant-baseline="central" font-size="11" fill="{_MUTED}">'
            f'{_fmt(t)}</text>')
    if ylabel:
        parts.append(
            f'<text x="14" y="{(_PAD_T + plot_bottom) / 2:.1f}" '
            f'text-anchor="middle" dominant-baseline="central" font-size="11" '
            f'fill="{_MUTED}" transform="rotate(-90 14 '
            f'{(_PAD_T + plot_bottom) / 2:.1f})">{_esc(ylabel)}</text>')
    return "".join(parts)


def _svg_open(title: str) -> str:
    return (f'<svg viewBox="0 0 {_WIDTH} {_HEIGHT}" width="100%" '
            f'role="img" xmlns="http://www.w3.org/2000/svg">'
            f'<title>{_esc(title)}</title>')


def render_group_means_svg(entry: dict) -> str | None:
    """把 ``compare_groups`` 的一条结果画成分组均值柱状图。

    数据全部取自 ``entry["group_means"]`` / ``entry["group_sizes"]``
    —— **不重算统计**。样本不足（无 group_means）时返回 None，由调用方如实说明。
    """
    means = entry.get("group_means") or {}
    if not means:
        return None
    items = [(str(k), v) for k, v in means.items() if v is not None]
    if not items:
        return None
    items = items[:MAX_BARS]
    values = [float(v) for _, v in items]
    lo, hi, ticks = _nice_axis(min(values), max(values))

    plot_top, plot_bottom = _PAD_T, _HEIGHT - _PAD_B
    n = len(items)
    slot = (_WIDTH - _PAD_L - _PAD_R) / n
    bar_w = min(slot * 0.6, 64)

    title = (f"{entry.get('value_column', '?')} 分组均值"
             f"（按 {entry.get('group_column', '?')}）")
    parts = [_svg_open(title)]
    parts.append(
        f'<text x="{_PAD_L}" y="16" font-size="12" font-weight="500" '
        f'fill="{_TEXT}">{_esc(title)}</text>')
    parts.append(_axes(lo, hi, ticks, str(entry.get("value_column", ""))))

    sizes = entry.get("group_sizes") or {}
    for i, (label, val) in enumerate(items):
        cx = _PAD_L + slot * (i + 0.5)
        x = cx - bar_w / 2
        y = _y(float(val), lo, hi)
        h = max(plot_bottom - y, 0.5)
        color = _PALETTE[i % len(_PALETTE)]
        parts.append(
            f'<rect x="{x:.1f}" y="{y:.1f}" width="{bar_w:.1f}" '
            f'height="{h:.1f}" rx="3" fill="{color}" opacity="0.85"/>')
        parts.append(
            f'<text x="{cx:.1f}" y="{y - 6:.1f}" text-anchor="middle" '
            f'font-size="11" fill="{_TEXT}">{_fmt(val)}</text>')
        parts.append(
            f'<text x="{cx:.1f}" y="{plot_bottom + 16}" text-anchor="middle" '
            f'font-size="11" fill="{_MUTED}">{_esc(label)}</text>')
        if sizes.get(label):
            parts.append(
                f'<text x="{cx:.1f}" y="{plot_bottom + 30}" text-anchor="middle" '
                f'font-size="10" fill="{_MUTED}">n={_esc(sizes[label])}</text>')

    note = entry.get("note")
    if note:
        parts.append(
            f'<text x="{_PAD_L}" y="{_HEIGHT - 6}" font-size="10" '
            f'fill="{_MUTED}">{_esc(str(note)[:70])}</text>')
    parts.append("</svg>")
    return "".join(parts)


def render_box_svg(stat: dict) -> str | None:
    """把 ``describe`` 的一条数值列统计画成箱线图（五数概括）。

    只用 min/q25/median/q75/max —— 全部来自 ``stats.py`` 已算好的值。

    ⚠️ **退化保护**：``q25 == q75``（IQR 为 0，例如单值列或全同值列）时
    箱体高度为 0、五个数值标签会**重叠在同一点**，画出来是废图。
    此时返回 None，由调用方如实说明"该列无离散度，箱线图无意义"
    —— 与 ``stats.py``「样本不足时明确说明无法检验」同一条纪律。
    """
    need = ("min", "q25", "median", "q75", "max")
    if any(stat.get(k) is None for k in need):
        return None
    if float(stat["q25"]) >= float(stat["q75"]):
        return None
    lo_v, hi_v = float(stat["min"]), float(stat["max"])
    lo, hi, ticks = _nice_axis(lo_v, hi_v)

    plot_bottom = _HEIGHT - _PAD_B
    col = str(stat.get("column", "?"))
    title = f"{col} 分布（五数概括，n={stat.get('count', '—')}）"
    parts = [_svg_open(title)]
    parts.append(
        f'<text x="{_PAD_L}" y="16" font-size="12" font-weight="500" '
        f'fill="{_TEXT}">{_esc(title)}</text>')
    parts.append(_axes(lo, hi, ticks, col))

    cx = _PAD_L + (_WIDTH - _PAD_L - _PAD_R) / 2
    box_w = min(160.0, (_WIDTH - _PAD_L - _PAD_R) * 0.4)
    y_min = _y(lo_v, lo, hi)
    y_max = _y(hi_v, lo, hi)
    y_q25 = _y(float(stat["q25"]), lo, hi)
    y_med = _y(float(stat["median"]), lo, hi)
    y_q75 = _y(float(stat["q75"]), lo, hi)

    # 须线
    parts.append(f'<line x1="{cx}" y1="{y_max:.1f}" x2="{cx}" y2="{y_q75:.1f}" '
                 f'stroke="{_AXIS}" stroke-width="1"/>')
    parts.append(f'<line x1="{cx}" y1="{y_q25:.1f}" x2="{cx}" y2="{y_min:.1f}" '
                 f'stroke="{_AXIS}" stroke-width="1"/>')
    for yy in (y_max, y_min):
        parts.append(f'<line x1="{cx - 16}" y1="{yy:.1f}" x2="{cx + 16}" '
                     f'y2="{yy:.1f}" stroke="{_AXIS}" stroke-width="1"/>')
    # 箱体（q25→q75）
    top = min(y_q25, y_q75)
    h = max(abs(y_q25 - y_q75), 1.0)
    parts.append(
        f'<rect x="{cx - box_w / 2:.1f}" y="{top:.1f}" width="{box_w:.1f}" '
        f'height="{h:.1f}" rx="3" fill="{_PALETTE[0]}" opacity="0.18" '
        f'stroke="{_PALETTE[0]}" stroke-width="0.5"/>')
    # 中位线
    parts.append(f'<line x1="{cx - box_w / 2:.1f}" y1="{y_med:.1f}" '
                 f'x2="{cx + box_w / 2:.1f}" y2="{y_med:.1f}" '
                 f'stroke="{_PALETTE[0]}" stroke-width="1.5"/>')
    # 数值标注
    for label, val, yy in (
        ("max", stat["max"], y_max), ("q75", stat["q75"], y_q75),
        ("中位", stat["median"], y_med), ("q25", stat["q25"], y_q25),
        ("min", stat["min"], y_min),
    ):
        parts.append(
            f'<text x="{cx + box_w / 2 + 8:.1f}" y="{yy:.1f}" '
            f'dominant-baseline="central" font-size="11" fill="{_TEXT}">'
            f'{_esc(label)} {_fmt(val)}</text>')
    parts.append("</svg>")
    return "".join(parts)


def chart_specs(frame: pd.DataFrame) -> tuple[list[dict], list[str]]:
    """由 DataFrame 产出图表规格。返回 ``(charts, skipped)``。

    只从 ``stats.analyze()`` 的**已有结果**取数（不重算），
    选图顺序：分组比较优先（信息量更大），其次描述统计箱线图。

    ⚠️ 每个规格里的 ``payload`` 是**真实统计数字**（可 JSON 落库），
    SVG 由 :func:`render_spec` 在渲染时现画 —— 见模块头"规格与图形分离"。
    """
    import stats as stats_module

    charts: list[dict] = []
    skipped: list[str] = []

    try:
        analysis = stats_module.analyze(frame)
    except Exception as exc:  # noqa: BLE001 - 绘图失败不该中断任务
        return [], [f"统计计算未完成：{str(exc)[:60]}"]

    for entry in analysis.get("group_comparisons") or []:
        if len(charts) >= MAX_CHARTS:
            break
        if not entry.get("group_means"):
            if entry.get("note"):
                skipped.append(f"{entry.get('value_column')}：{entry['note']}")
            continue
        # 退化保护：全部组均值都取不到（理论上不该发生）→ 如实跳过。
        if not any(v is not None for v in entry["group_means"].values()):
            skipped.append(f"{entry.get('value_column')}：分组均值缺失，无法绘图")
            continue
        charts.append({
            "kind": "bar",
            "title": (f"{entry.get('value_column')} 分组均值"
                      f"（{entry.get('group_column')}）"),
            "test": entry.get("test"),
            "p_value": entry.get("p_value"),
            "note": entry.get("note"),
            # 规格只带"足以重画这张图"的真实数字（不重算、不补零）
            "payload": {
                "group_means": dict(entry.get("group_means") or {}),
                "group_sizes": dict(entry.get("group_sizes") or {}),
                "group_column": entry.get("group_column"),
                "value_column": entry.get("value_column"),
                "note": entry.get("note"),
            },
        })

    for stat in analysis.get("descriptive") or []:
        if len(charts) >= MAX_CHARTS:
            break
        if not _box_ok(stat):
            skipped.append(
                f"{stat.get('column')}：该列无离散度（四分位距为 0），箱线图无意义")
            continue
        charts.append({
            "kind": "box",
            "title": f"{stat.get('column')} 分布",
            "note": f"n={stat.get('count')}",
            "payload": {k: stat.get(k) for k in
                        ("column", "count", "min", "q25", "median", "q75", "max")},
        })

    if not charts and not skipped:
        skipped.append("没有可用于绘图的数值列或分组列")
    return charts, skipped


def _box_ok(stat: dict) -> bool:
    """箱线图是否可画（五数齐全且四分位距 > 0）。

    与 :func:`render_box_svg` 的退化保护**同一判据**，抽出来是为了让
    "产规格"与"画图"两处不会漂移（规格里没有、图却画了，或反之）。
    """
    need = ("min", "q25", "median", "q75", "max")
    if any(stat.get(k) is None for k in need):
        return False
    return float(stat["q25"]) < float(stat["q75"])


def render_spec(spec: dict) -> str | None:
    """把一个图表规格画成 SVG（供渲染层按需现画；落库的是规格，不是它）。

    兼容两种入参：带 ``payload`` 的规格（F 块落库格式），
    以及历史上可能直接带 SVG 的字典（返回其 ``svg``，不重画）。
    """
    if not isinstance(spec, dict):
        return None
    if spec.get("svg"):                       # 兼容路径：已有图形直接用
        return spec["svg"]
    payload = spec.get("payload")
    if not isinstance(payload, dict):
        return None
    if spec.get("kind") == "bar":
        return render_group_means_svg(payload)
    if spec.get("kind") == "box":
        return render_box_svg(payload)
    return None


def render_all(frame: pd.DataFrame) -> dict:
    """一次性产出全部图表 **规格** + 跳过说明（供工具层直接调用）。

    ⚠️ 返回值里的 ``charts`` **不含量图形**，只有 ``payload`` 真实数字；
    调用方（``agent_core._exec_step``）把它原样上抛落库，
    渲染层再用 :func:`render_spec` 现画 —— 见模块头说明。
    """
    charts, skipped = chart_specs(frame)
    return {"charts": charts, "skipped": skipped}

