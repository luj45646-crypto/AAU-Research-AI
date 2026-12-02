"""科研数据统计审查：描述统计、分组比较、数据质量提示。

设计原则（与文档第六节一致）：
- **统计量由 Python/scipy 真实计算，不由语言模型口算**。模型只负责解释结果。
- 异常值、重复、缺失一律定性为「核查提示」，**不等同于数据错误或造假**。
  这一点必须保留在输出文案里，避免把统计提示误读成结论。
- 分组比较只在样本量够用时执行；样本不足时明确说明「无法检验」，不硬算。
- 所有返回值 JSON 可序列化。

对外接口：
    describe(frame)              -> 数值列描述统计
    compare_groups(frame)        -> 分组比较（t 检验 / 单因素方差分析）
    quality_checks(frame)        -> 缺失 / 重复 / 异常值提示
    analyze(frame)               -> 汇总以上三项
"""
from __future__ import annotations

import math
from typing import Any

import numpy as np
import pandas as pd

# 分组检验的限制，避免组合爆炸与无效检验
MAX_GROUP_COLUMNS = 3
MAX_NUMERIC_COLUMNS = 5
MAX_GROUP_LEVELS = 10
MIN_SAMPLES_PER_GROUP = 2
ALPHA = 0.05
IQR_FACTOR = 1.5


def _num(value: Any) -> float | None:
    """转成 JSON 安全的 float；NaN / inf / 非数值一律返回 None。"""
    if value is None:
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(f) or math.isinf(f):
        return None
    return round(f, 6)


def numeric_columns(frame: pd.DataFrame) -> list[str]:
    """返回可参与统计的数值列名（排除全空列）。"""
    out: list[str] = []
    for col in frame.columns:
        series = pd.to_numeric(frame[col], errors="coerce")
        if series.notna().sum() > 0:
            out.append(str(col))
    return out


def describe(frame: pd.DataFrame) -> list[dict]:
    """每个数值列的描述统计。"""
    results: list[dict] = []
    for col in numeric_columns(frame):
        series = pd.to_numeric(frame[col], errors="coerce").dropna()
        if series.empty:
            continue
        results.append({
            "column": col,
            "count": int(series.count()),
            "mean": _num(series.mean()),
            "std": _num(series.std(ddof=1)) if len(series) > 1 else None,
            "min": _num(series.min()),
            "q25": _num(series.quantile(0.25)),
            "median": _num(series.median()),
            "q75": _num(series.quantile(0.75)),
            "max": _num(series.max()),
        })
    return results


def group_columns(frame: pd.DataFrame) -> list[str]:
    """识别疑似分组列：取值少、重复度高的非数值列。"""
    out: list[str] = []
    rows = max(len(frame), 1)
    for col in frame.columns:
        if pd.api.types.is_numeric_dtype(frame[col]):
            continue
        levels = frame[col].dropna().unique()
        n = len(levels)
        if MIN_SAMPLES_PER_GROUP <= n <= MAX_GROUP_LEVELS and n < rows * 0.6:
            out.append(str(col))
    return out[:MAX_GROUP_COLUMNS]


def compare_groups(frame: pd.DataFrame) -> list[dict]:
    """分组比较：2 组用 Welch t 检验，3+ 组用单因素方差分析。

    样本不足时返回 note 说明原因，不强行给出 p 值。
    """
    from scipy import stats as sps

    results: list[dict] = []
    groups = group_columns(frame)
    if not groups:
        return results

    for gcol in groups:
        for ncol in numeric_columns(frame)[:MAX_NUMERIC_COLUMNS]:
            wide = pd.DataFrame({
                "g": frame[gcol].astype(str),
                "v": pd.to_numeric(frame[ncol], errors="coerce"),
            }).dropna()
            if wide["g"].nunique() < 2:
                continue
            # 先算每个水平的样本量，**在**挑 buckets 之前。
            # 原因：样本量不足的水平会被剔除，若只剔除不说，读者会以为检验覆盖了全部水平。
            # 农业试验里"某个处理只剩 1 个重复"是常事，被悄悄换成一个只有两个处理的
            # t 检验，会让结论从"三个处理间差异"变成"两个处理间差异"而无人察觉。
            level_sizes = {str(k): int(v) for k, v in wide.groupby("g").size().items()}
            usable = [k for k, v in level_sizes.items() if v >= MIN_SAMPLES_PER_GROUP]
            excluded = sorted(k for k in level_sizes if k not in usable)
            buckets = [g["v"].to_numpy() for k, g in wide.groupby("g") if k in usable]

            if len(buckets) < 2:
                reason = f"每组有效样本不足 {MIN_SAMPLES_PER_GROUP} 个，无法检验"
                if excluded:
                    reason += (f"（水平 {'、'.join(excluded)} 因有效样本不足被剔除，"
                               f"剩余可检验水平 {len(usable)} 个）")
                results.append({
                    "group_column": gcol, "value_column": ncol, "test": "none",
                    "levels_total": len(level_sizes),
                    "groups_analyzed": usable,
                    "groups_excluded": excluded,
                    "group_sizes": level_sizes,
                    "note": reason,
                })
                continue

            entry: dict = {
                "group_column": gcol,
                "value_column": ncol,
                "group_sizes": level_sizes,
                # 水平总数 / 实际参与检验的水平 / 被剔除的水平——三者都要留痕，
                # 否则"三个处理的试验"会被读成"两个处理的试验"。
                "levels_total": len(level_sizes),
                "groups_analyzed": usable,
                "groups_excluded": excluded,
                "group_means": {
                    str(k): _num(v) for k, v in wide.groupby("g")["v"].mean().items()
                },
            }
            try:
                if len(buckets) == 2:
                    stat, p = sps.ttest_ind(buckets[0], buckets[1], equal_var=False)
                    entry.update({"test": "Welch t 检验", "statistic": _num(stat), "p_value": _num(p)})
                else:
                    stat, p = sps.f_oneway(*buckets)
                    entry.update({"test": "单因素方差分析(One-way ANOVA)",
                                  "statistic": _num(stat), "p_value": _num(p)})
                entry["significant_at_0.05"] = bool(p is not None and p < ALPHA)
                note = (
                    "组间差异在 0.05 水平上具有统计学意义（仅为计算结果，不等同于因果关系）。"
                    if entry["significant_at_0.05"]
                    else "未检出 0.05 水平上的组间差异（可能样本量不足或确实无差异）。"
                )
                if excluded:
                    note += (f"注意：该分组列共 {len(level_sizes)} 个水平，"
                             f"其中 {'、'.join(excluded)} 因有效样本不足 "
                             f"{MIN_SAMPLES_PER_GROUP} 个未参与检验，"
                             f"本结果只覆盖 {'、'.join(usable)}，"
                             "**不能**当作全部处理间的比较。")
                entry["note"] = note
            except Exception as exc:  # noqa: BLE001 - 检验失败不应中断整体审查
                entry.update({"test": "failed", "note": f"检验未能完成：{str(exc)[:60]}"})
            results.append(entry)
    return results


def quality_checks(frame: pd.DataFrame) -> dict:
    """缺失 / 重复 / 异常值提示。异常值只是提示，不代表数据错误。"""
    missing_by_column = {
        str(col): int(frame[col].isna().sum()) for col in frame.columns
    }
    duplicate_rows = int(frame.duplicated().sum())

    outliers: list[dict] = []
    for col in numeric_columns(frame):
        series = pd.to_numeric(frame[col], errors="coerce").dropna()
        if len(series) < 4:
            continue
        q25, q75 = series.quantile(0.25), series.quantile(0.75)
        iqr = q75 - q25
        if iqr == 0:
            continue
        low, high = q25 - IQR_FACTOR * iqr, q75 + IQR_FACTOR * iqr
        count = int(((series < low) | (series > high)).sum())
        if count:
            outliers.append({
                "column": col, "method": "IQR(1.5倍四分位距)",
                "count": count, "lower_bound": _num(low), "upper_bound": _num(high),
            })

    return {
        "row_count": int(len(frame)),
        "column_count": int(len(frame.columns)),
        "missing_by_column": missing_by_column,
        "total_missing_values": int(sum(missing_by_column.values())),
        "duplicate_rows": duplicate_rows,
        "outliers": outliers,
        "outlier_note": "异常值仅为统计核查提示，不等于数据错误或造假，需结合实验背景判断。",
    }


def analyze(frame: pd.DataFrame) -> dict:
    """汇总统计审查结果。"""
    return {
        "descriptive": describe(frame),
        "group_comparisons": compare_groups(frame),
        "quality": quality_checks(frame),
    }
