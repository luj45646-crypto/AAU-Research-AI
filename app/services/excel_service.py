"""Excel / CSV 检查服务（pandas + openpyxl）。

关键行为：
- 全程 BytesIO / StringIO 内存解析，不落盘；
- 只读取单元格值与公式缓存值，openpyxl 默认 keep_vba=False，绝不执行宏或公式；
- 所有返回值经 JSON 安全转换（NaN→null、Timestamp→ISO 字符串、numpy 标量→原生类型）。
"""

from __future__ import annotations

import io
import logging
from datetime import date, datetime

import pandas as pd

from app.utils.errors import CORRUPT_FILE, EXCEL_PARSE_FAILED, ToolError

logger = logging.getLogger(__name__)

PREVIEW_ROWS = 5


def _jsonable(value):
    """把 pandas / numpy 值转成 JSON 可序列化且语义正确的类型。"""
    if value is None:
        return None
    try:
        # pd.isna 对 numpy 标量返回 np.bool_，对数组返回 ndarray；统一用 bool() 收敛
        if bool(pd.isna(value)):
            return None
    except (TypeError, ValueError):
        pass
    if isinstance(value, (pd.Timestamp, datetime, date)):
        return value.isoformat()
    if hasattr(value, "item"):
        try:
            value = value.item()
        except (ValueError, AttributeError):
            pass
    if isinstance(value, (bool, int, float, str)):
        return value
    return str(value)


def _decode_csv(data: bytes) -> str:
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise ToolError(CORRUPT_FILE, "CSV 编码无法识别，请另存为 UTF-8 或 GBK 编码。")


def _read_sheets(data: bytes, extension: str) -> list[tuple[str, pd.DataFrame]]:
    if extension == ".csv":
        try:
            frame = pd.read_csv(io.StringIO(_decode_csv(data)))
        except ToolError:
            raise
        except pd.errors.EmptyDataError:
            raise ToolError(CORRUPT_FILE, "CSV 文件没有可解析的数据行或表头。")
        except pd.errors.ParserError:
            raise ToolError(CORRUPT_FILE, "CSV 列格式不一致，无法解析，请检查分隔符与引号。")
        except Exception as exc:
            logger.warning("CSV parse failed: %s", exc)
            raise ToolError(CORRUPT_FILE, "CSV 解析失败，请检查文件格式。")
        return [("CSV", frame)]

    try:
        # engine=openpyxl：只读 xlsx 的 OOXML 数据，不加载 VBA、不执行任何代码
        book = pd.ExcelFile(io.BytesIO(data), engine="openpyxl")
        return [(name, book.parse(sheet_name=name)) for name in book.sheet_names]
    except ToolError:
        raise
    except Exception as exc:
        logger.warning("XLSX parse failed: %s", exc)
        raise ToolError(EXCEL_PARSE_FAILED, "Excel 工作簿解析失败，文件可能已损坏或包含不支持的内容。")


def _describe_sheet(name: str, frame: pd.DataFrame) -> dict:
    columns = [str(col) for col in frame.columns]
    missing_by_column: dict[str, int] = {}
    for col in frame.columns:
        try:
            missing_by_column[str(col)] = int(frame[col].isna().sum())
        except Exception:
            missing_by_column[str(col)] = 0

    preview = []
    for _, row in frame.head(PREVIEW_ROWS).iterrows():
        preview.append({str(col): _jsonable(value) for col, value in row.items()})

    return {
        "name": name,
        "columns": columns,
        "column_count": len(columns),
        "row_count": int(len(frame)),
        "missing_values": missing_by_column,
        "total_missing_values": sum(missing_by_column.values()),
        "preview_rows": len(preview),
        "preview": preview,
    }


def inspect_excel(data: bytes, filename: str, size_bytes: int, extension: str) -> dict:
    """检查 Excel/CSV，返回结构化 JSON 可序列化字典。"""
    sheets = _read_sheets(data, extension)
    if not sheets:
        raise ToolError(CORRUPT_FILE, "工作簿中未找到任何工作表。")

    try:
        described = [_describe_sheet(name, frame) for name, frame in sheets]
    except Exception as exc:
        logger.warning("Sheet describe failed: %s", exc)
        raise ToolError(EXCEL_PARSE_FAILED, "工作表统计失败，请检查单元格内容。")

    result = {
        "filename": filename,
        "size_bytes": size_bytes,
        "sheet_count": len(described),
        "sheet_names": [item["name"] for item in described],
        "preview_row_limit": PREVIEW_ROWS,
        "sheets": described,
    }
    logger.info(
        "Excel inspected: file=%s sheets=%s rows=%s",
        filename, len(described), [item["row_count"] for item in described],
    )
    return result
