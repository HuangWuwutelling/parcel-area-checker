"""把核对结果导出成一个 Excel 工作簿。

共 9 个 sheet：汇总、面积比对、面积差异明细、经纬度核验、经纬度异常明细、未匹配清单、分块明细、几何异常清单、重复明细。
异常行标浅红；地块编码一律存成文本，防止 Excel 显示成科学计数法。
"""

from __future__ import annotations

import datetime as dt
from io import BytesIO
from typing import Any, Callable, Iterable

from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from app.check import ST_OVER, UNMATCHED_STATUSES

HEADER_FILL = PatternFill("solid", fgColor="DDEBF7")
ABNORMAL_FILL = PatternFill("solid", fgColor="FFC7CE")
SECTION_FILL = PatternFill("solid", fgColor="EDEDED")
_THIN = Side(style="thin", color="BFBFBF")
BORDER = Border(left=_THIN, right=_THIN, top=_THIN, bottom=_THIN)
CENTER = Alignment(horizontal="center", vertical="center")

SHEET_SUMMARY = "汇总"
SHEET_AREA = "面积比对"
SHEET_AREA_DETAIL = "面积差异明细"
SHEET_POINT = "经纬度核验"
SHEET_POINT_DETAIL = "经纬度异常明细"
SHEET_UNMATCHED = "未匹配清单"
SHEET_PARTS = "分块明细"
SHEET_PROBLEMS = "几何异常清单"
SHEET_DUPLICATES = "重复明细"
SHEET_NAMES = (SHEET_SUMMARY, SHEET_AREA, SHEET_AREA_DETAIL, SHEET_POINT, SHEET_POINT_DETAIL, SHEET_UNMATCHED,
                SHEET_PARTS, SHEET_PROBLEMS, SHEET_DUPLICATES)

# (行里的键, 表头文字)
AREA_COLUMNS = [
    ("code", "地块编码"), ("name", "地块名称"), ("excel_row", "Excel行号"),
    ("excel_area", "Excel面积(㎡)"), ("vector_area", "矢量面积(㎡)"), ("part_count", "分块数"),
    ("diff_area", "差异面积(㎡)"), ("diff_ratio", "差异比"), ("status", "状态"),
    ("duplicate", "重复"), ("notes", "备注"),
]
POINT_COLUMNS = [
    ("code", "地块编码"), ("name", "地块名称"), ("excel_row", "Excel行号"), ("lon", "经度"), ("lat", "纬度"),
    ("status", "落区结果"), ("distance_m", "到本地块边界距离(m)"), ("other_codes", "落入的地块编码"), ("notes", "备注"),
]
UNMATCHED_COLUMNS = [
    ("code", "地块编码"), ("name", "地块名称"), ("status", "类型"), ("excel_row", "Excel行号"),
    ("excel_area", "Excel面积(㎡)"), ("vector_area", "矢量面积(㎡)"), ("part_count", "分块数"), ("notes", "备注"),
]
PART_COLUMNS = [
    ("code", "地块编码"), ("name", "地块名称"), ("part_index", "分块序号"), ("area", "单块面积(㎡)"),
    ("layer", "图层"), ("fid", "要素号"), ("proj", "投影坐标系"), ("notes", "备注"),
]
PROBLEM_COLUMNS = [
    ("layer", "图层"), ("fid", "要素号"), ("code", "地块编码"), ("name", "地块名称"),
    ("reason", "问题"), ("part_count", "分块数"),
]
DUPLICATE_COLUMNS = [
    ("source", "来源"), ("kind", "类型"), ("code", "地块编码"), ("name", "地块名称"),
    ("location", "位置"), ("area", "面积(㎡)"), ("overlap", "重合比例"), ("note", "说明"),
]

NUMBER_FORMATS = {
    "excel_area": "#,##0.00", "vector_area": "#,##0.00", "diff_area": "#,##0.00", "area": "#,##0.00",
    "diff_ratio": "0.00%", "distance_m": "#,##0.00", "lon": "0.000000", "lat": "0.000000",
    "excel_row": "0", "part_count": "0", "part_index": "0", "fid": "0", "overlap": "0.00%",
}
AREA_STATUS_LABELS = (
    ("正常", "正常"), ("超阈值", "超阈值"), ("仅矢量有", "仅矢量有"), ("仅Excel有", "仅Excel有"),
    ("无法比较", "无法比较"), ("编码异常", "编码异常"), ("几何异常", "几何异常"),
)
POINT_STATUS_LABELS = (
    ("区内", "区内"), ("区外", "区外"), ("落入其他地块", "落入其他地块"), ("无坐标", "无坐标"),
    ("坐标异常", "坐标异常"), ("无矢量边界", "无矢量边界"), ("编码异常", "编码异常"),
)


def export_filename(now: dt.datetime | None = None) -> str:
    now = now or dt.datetime.now()
    return f"地块面积核对结果_{now:%Y%m%d_%H%M%S}.xlsx"


def _cell_value(row: dict, column: str) -> Any:
    value = row.get(column)
    if column == "code" and value is None:
        value = row.get("raw_code")
    if column == "notes" and isinstance(value, (list, tuple)):
        value = "；".join(value)
    return value


def _display_width(value: Any) -> int:
    text = "" if value is None else str(value)
    return sum(2 if ord(ch) > 0x2E7F else 1 for ch in text)


def _write_table(ws, columns: list[tuple[str, str]], rows: Iterable[dict], highlight: Callable[[dict], bool] | None) -> None:
    ws.append([label for _, label in columns])
    for cell in ws[1]:
        cell.font = Font(bold=True)
        cell.fill = HEADER_FILL
        cell.border = BORDER
        cell.alignment = CENTER
    widths = [_display_width(label) + 2 for _, label in columns]
    excel_row = 1
    for row in rows:
        values = [_cell_value(row, column) for column, _ in columns]
        if not any(value not in (None, "") for value in values):
            continue
        values = [ILLEGAL_CHARACTERS_RE.sub("", value) if isinstance(value, str) else value for value in values]
        excel_row += 1
        # 行号自己记：ws.max_row 每取一次都要把整张表数一遍，几万行时会让导出慢上几十秒
        ws.append(values)
        marked = bool(highlight and highlight(row))
        for index, (column, _) in enumerate(columns, start=1):
            value = values[index - 1]
            if isinstance(value, str):
                widths[index - 1] = max(widths[index - 1], _display_width(value) + 2)
            if not marked and column not in NUMBER_FORMATS and not (isinstance(value, str) and value.startswith("=")):
                continue
            cell = ws.cell(row=excel_row, column=index)
            if column in NUMBER_FORMATS:
                cell.number_format = NUMBER_FORMATS[column]
            if isinstance(value, str) and value.startswith("="):   # 防止被当成公式
                cell.data_type = "s"
            if marked:
                cell.fill = ABNORMAL_FILL
    for index, width in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(index)].width = min(max(width, 9), 60)
    ws.freeze_panes = "A2"


def _write_summary(ws, meta: list[tuple[str, Any]], stats: dict, threshold: float) -> None:
    ws.append(["项目", "内容"])
    for cell in ws[1]:
        cell.font = Font(bold=True)
        cell.fill = HEADER_FILL
        cell.border = BORDER
        cell.alignment = CENTER
    ws.append(["导出时间", dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")])
    ws.append(["面积差异阈值", threshold])
    ws.cell(row=ws.max_row, column=2).number_format = "0.00%"
    for label, value in meta:
        text = "" if value is None else ("；".join(map(str, value)) if isinstance(value, (list, tuple)) else str(value))
        ws.append([label, ILLEGAL_CHARACTERS_RE.sub("", text)])
    area_status = stats.get("area_status", {})
    point_status = stats.get("point_status", {})

    def section(title: str) -> None:
        ws.append([])
        ws.append([title, ""])
        for cell in ws[ws.max_row]:
            cell.font = Font(bold=True)
            cell.fill = SECTION_FILL

    section("面积比对")
    ws.append(["Excel 数据行数", stats.get("n_ledger_rows", 0)])
    ws.append(["矢量地块数（编码合法）", stats.get("n_parcels", 0)])
    ws.append(["其中分块地块数", stats.get("n_multi_part", 0)])
    ws.append(["分块之间有重叠的地块数", stats.get("n_overlap", 0)])
    ws.append(["台账里重复的编码数", stats.get("n_dup_ledger", 0)])
    ws.append(["　这些编码占了台账的行数", stats.get("n_dup_ledger_rows", 0)])
    ws.append(["矢量里同一个编码有多份边界的地块数", stats.get("n_dup_vector", stats.get("n_duplicate", 0))])
    ws.append(["　其中几份边界互相对不上、需要确认的", stats.get("n_dup_conflict", 0)])
    ws.append(["单个要素里两块重叠的地块数", stats.get("n_dup_self", 0)])
    ws.append(["不同编码但边界重合的地块对数", stats.get("n_dup_cross", 0)])
    ws.append(["带重复标记的比对行数", stats.get("n_dup_rows", 0)])
    ws.append(["几何无效的要素数（未计算面积）", stats.get("n_invalid_features", 0)])
    ws.append(["没有几何的要素数", stats.get("n_empty_features", 0)])
    ws.append(["几何异常的地块数（未计算面积）", stats.get("n_geometry_invalid", 0)])
    ws.append(["地块编码前 4 位（城市行政代码）", "、".join(stats.get("prefixes", []))])
    for key, label in AREA_STATUS_LABELS:
        ws.append([f"　{label}", area_status.get(key, 0)])
    section("经纬度落区")
    for key, label in POINT_STATUS_LABELS:
        ws.append([f"　{label}", point_status.get(key, 0)])
    ws.column_dimensions["A"].width = 34
    ws.column_dimensions["B"].width = 60


def export_workbook(
    meta: list[tuple[str, Any]],
    stats: dict,
    threshold: float,
    area_rows: list[dict],
    point_rows: list[dict],
    part_rows: list[dict],
    problem_rows: list[dict] | None = None,
    dup_rows: list[dict] | None = None,
) -> bytes:
    """生成 xlsx 文件内容。meta 是汇总页上方的项目信息（标签, 值）。"""
    workbook = Workbook()
    _write_summary(workbook.active, meta, stats, threshold)
    workbook.active.title = SHEET_SUMMARY

    def add(name: str, columns: list[tuple[str, str]], rows: list[dict], highlight=None) -> None:
        _write_table(workbook.create_sheet(name), columns, rows, highlight)

    add(SHEET_AREA, AREA_COLUMNS, area_rows, highlight=lambda row: row["abnormal"])
    over = [row for row in area_rows if row["status"] == ST_OVER]
    over.sort(key=lambda row: -abs(row["diff_ratio"] or 0))
    add(SHEET_AREA_DETAIL, AREA_COLUMNS, over)
    add(SHEET_POINT, POINT_COLUMNS, point_rows, highlight=lambda row: row["abnormal"])
    add(SHEET_POINT_DETAIL, POINT_COLUMNS, [row for row in point_rows if row["abnormal"]])
    add(SHEET_UNMATCHED, UNMATCHED_COLUMNS, [row for row in area_rows if row["status"] in UNMATCHED_STATUSES])
    add(SHEET_PARTS, PART_COLUMNS, part_rows)
    add(SHEET_PROBLEMS, PROBLEM_COLUMNS, list(problem_rows or []), highlight=lambda row: True)
    add(SHEET_DUPLICATES, DUPLICATE_COLUMNS, list(dup_rows or []), highlight=lambda row: True)

    buffer = BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()
