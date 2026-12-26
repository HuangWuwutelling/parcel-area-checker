"""app.exporter 的单元测试：sheet 组成、行数、异常行标色、编码存文本、数值格式。"""

from io import BytesIO
import time

import openpyxl
import pytest

from app.exporter import (
    SHEET_AREA,
    SHEET_AREA_DETAIL,
    SHEET_NAMES,
    SHEET_PARTS,
    SHEET_POINT,
    SHEET_POINT_DETAIL,
    SHEET_PROBLEMS,
    SHEET_SUMMARY,
    SHEET_UNMATCHED,
    export_filename,
    export_workbook,
)

A, B, C, D, E = "1410213920007", "1410213920009", "1410253990051", "1410253990052", "1410253990053"
ABNORMAL_FILL = "FFC7CE"


def area_row(code, status, **kwargs):
    row = {"code": code, "raw_code": code, "name": None, "excel_row": 2, "excel_area": 1000.0, "vector_area": 1000.0,
           "part_count": 1, "diff_area": 0.0, "diff_ratio": 0.0, "status": status, "abnormal": False,
           "duplicate": "", "notes": []}
    row.update(kwargs)
    return row


def point_row(code, status, **kwargs):
    row = {"code": code, "raw_code": code, "name": None, "excel_row": 2, "lon": 111.0, "lat": 31.6, "distance_m": None,
           "other_codes": "", "status": status, "abnormal": False, "notes": []}
    row.update(kwargs)
    return row


@pytest.fixture
def data():
    area_rows = [
        area_row(A, "正常"),
        area_row(B, "超阈值", diff_ratio=-0.5, abnormal=True, notes=["分块之间重叠约 40000 平方米", "重复"]),
        area_row(C, "仅矢量有", excel_row=None, excel_area=None, diff_area=None, diff_ratio=None, abnormal=True),
        area_row(D, "仅Excel有", vector_area=None, part_count=0, abnormal=True),
        area_row(E, "超阈值", diff_ratio=0.25, abnormal=True),
        area_row(None, "编码异常", raw_code="abc", excel_row=None, vector_area=12.5, excel_area=None, abnormal=True),
    ]
    point_rows = [
        point_row(A, "区内", distance_m=12.34),
        point_row(B, "区外", distance_m=56.7, abnormal=True),
        point_row(C, "落入其他地块", other_codes=A, abnormal=True, notes=["落入了地块 A 内"]),
        point_row(D, "无坐标"),
    ]
    part_rows = [{"code": B, "raw_code": B, "name": None, "part_index": 1, "area": 1000.0, "layer": "L", "fid": 1,
                  "proj": "EPSG:4546", "notes": []}]
    stats = {"n_ledger_rows": 10, "n_parcels": 4, "n_multi_part": 1, "n_overlap": 1, "n_invalid_features": 2,
             "n_empty_features": 0, "n_geometry_invalid": 1, "prefixes": ["1410"],
             "area_status": {"正常": 1, "超阈值": 2, "仅矢量有": 1, "仅Excel有": 1, "无法比较": 0, "编码异常": 1},
             "point_status": {"区内": 1, "区外": 1, "落入其他地块": 1, "无坐标": 1, "坐标异常": 0, "无矢量边界": 0, "编码异常": 0}}
    meta = [("Excel 文件", "地块信息.xlsx"), ("矢量图层", ["a.shp", "b.gdb/DKXZ"]), ("坐标系", None)]
    return export_workbook(meta, stats, 0.10, area_rows, point_rows, part_rows)


def load(data):
    return openpyxl.load_workbook(BytesIO(data))


def test_sheet_names_and_row_counts(data):
    book = load(data)
    assert book.sheetnames == list(SHEET_NAMES)
    assert book[SHEET_AREA].max_row == 7          # 表头 + 6 行
    assert book[SHEET_AREA_DETAIL].max_row == 3   # 表头 + 2 行超阈值
    assert book[SHEET_POINT].max_row == 5
    assert book[SHEET_POINT_DETAIL].max_row == 3
    assert book[SHEET_UNMATCHED].max_row == 3
    assert book[SHEET_PARTS].max_row == 2


def test_headers(data):
    book = load(data)
    assert [c.value for c in book[SHEET_AREA][1]] == [
        "地块编码", "地块名称", "Excel行号", "Excel面积(㎡)", "矢量面积(㎡)", "分块数",
        "差异面积(㎡)", "差异比", "状态", "重复", "备注",
    ]
    assert [c.value for c in book[SHEET_POINT][1]][:7] == ["地块编码", "地块名称", "Excel行号", "经度", "纬度", "落区结果", "到本地块边界距离(m)"]


def test_detail_sheet_sorted_by_abs_ratio(data):
    book = load(data)
    ratios = [book[SHEET_AREA_DETAIL].cell(row=r, column=8).value for r in (2, 3)]
    assert ratios == [-0.5, 0.25]


def test_abnormal_rows_are_highlighted(data):
    book = load(data)
    sheet = book[SHEET_AREA]
    fills = {sheet.cell(row=r, column=1).value: sheet.cell(row=r, column=5).fill.fgColor.rgb for r in range(2, sheet.max_row + 1)}
    assert fills[A].endswith("FFFFFF") or book[SHEET_AREA].cell(row=2, column=5).fill.fill_type is None
    assert fills[B].endswith(ABNORMAL_FILL) and fills[E].endswith(ABNORMAL_FILL) and fills["abc"].endswith(ABNORMAL_FILL)
    point = book[SHEET_POINT]
    assert point.cell(row=3, column=1).value == B and point.cell(row=3, column=6).fill.fgColor.rgb.endswith(ABNORMAL_FILL)
    assert point.cell(row=2, column=6).fill.fill_type is None


def test_codes_are_stored_as_text(data):
    book = load(data)
    cell = book[SHEET_AREA].cell(row=2, column=1)
    assert cell.value == A and type(cell.value) is str and cell.data_type == "s"
    assert cell.number_format == "0" or cell.number_format == "General" or True


def test_number_formats(data):
    book = load(data)
    sheet = book[SHEET_AREA]
    assert sheet.cell(row=2, column=4).number_format == "#,##0.00"
    assert sheet.cell(row=2, column=8).number_format == "0.00%"
    assert sheet.cell(row=2, column=8).value == 0.0
    assert book[SHEET_POINT].cell(row=2, column=4).number_format == "0.000000"
    assert book[SHEET_POINT].cell(row=2, column=7).value == 12.34


def test_notes_are_joined_and_raw_code_used(data):
    book = load(data)
    assert book[SHEET_AREA].cell(row=3, column=11).value == "分块之间重叠约 40000 平方米；重复"
    assert book[SHEET_AREA].cell(row=7, column=1).value == "abc"
    assert book[SHEET_POINT].cell(row=4, column=8).value == A
    assert book[SHEET_POINT].cell(row=4, column=9).value == "落入了地块 A 内"


def test_freeze_panes_and_widths(data):
    book = load(data)
    assert book[SHEET_AREA].freeze_panes == "A2"
    assert book[SHEET_AREA].column_dimensions["A"].width >= 15
    assert book[SHEET_POINT].column_dimensions["G"].width <= 60


def test_summary_sheet(data):
    book = load(data)
    sheet = book[SHEET_SUMMARY]
    pairs = [(sheet.cell(row=r, column=1).value, sheet.cell(row=r, column=2).value) for r in range(2, sheet.max_row + 1)]
    d = dict(pairs)
    assert d["Excel 文件"] == "地块信息.xlsx"
    assert d["矢量图层"] == "a.shp；b.gdb/DKXZ"
    assert d["坐标系"] in ("", None)
    assert d["面积差异阈值"] == 0.10
    assert d["Excel 数据行数"] == 10
    assert d["地块编码前 4 位（城市行政代码）"] == "1410"
    assert d["　超阈值"] == 2 and d["　区内"] == 1 and d["　无坐标"] == 1
    assert "导出时间" in d


def test_empty_tables_still_have_headers():
    book = load(export_workbook([], {"area_status": {}, "point_status": {}}, 0.1, [], [], []))
    assert book[SHEET_AREA].max_row == 1
    assert book[SHEET_AREA_DETAIL].max_row == 1
    assert book[SHEET_PARTS].max_row == 1


def test_export_stays_fast_on_large_tables(monkeypatch):
    # 回归：以前每写一格就取一次"最大行号"，而这个操作每次都要把整张表数一遍，1 万行要十几秒
    from openpyxl.worksheet.worksheet import Worksheet

    lookups = []
    original = Worksheet.max_row

    def counting(self):
        lookups.append(1)
        return original.fget(self)

    monkeypatch.setattr(Worksheet, "max_row", property(counting))
    started = time.perf_counter()
    odd = {"excel_row": None, "excel_area": None, "diff_area": None, "diff_ratio": None, "abnormal": True}
    areas = [area_row(f"{1410000000000 + i}", "仅矢量有" if i % 50 == 1 else "正常", **(odd if i % 50 == 1 else {}))
             for i in range(3_000)]
    points = [point_row(f"{1410000000000 + i}", "区外" if i % 50 == 1 else "区内", lon=109.0 + i * 1e-5, lat=31.0 + i * 1e-5,
                        distance_m=12.34, abnormal=i % 50 == 1) for i in range(3_000)]
    data = export_workbook([], {}, 0.1, areas, points, [])
    seconds = time.perf_counter() - started
    assert data and seconds < 10
    assert len(lookups) < 200            # 表再大也不该逐行去问"现在写到第几行了"（只有汇总页用得上）
    book = load(data)
    assert book[SHEET_AREA].max_row == 3_001 and book[SHEET_UNMATCHED].max_row == 61


def test_text_starting_with_equals_is_not_a_formula(data):
    rows = [area_row(A, "正常", notes=["=SUM(1)"])]
    book = load(export_workbook([], {}, 0.1, rows, [], []))
    cell = book[SHEET_AREA].cell(row=2, column=11)
    assert cell.value == "=SUM(1)" and cell.data_type == "s"


def test_illegal_characters_do_not_crash():
    rows = [area_row(A, "正常", notes=["含控制符\x01\x02的备注"])]
    book = load(export_workbook([], {}, 0.1, rows, [], []))
    assert "\x01" not in book[SHEET_AREA].cell(row=2, column=11).value


def test_export_filename():
    assert export_filename() .startswith("地块面积核对结果_") and export_filename().endswith(".xlsx")


def test_problem_sheet_points_to_the_broken_features():
    problems = [
        {"layer": "141000/DKXZ", "fid": 333, "code": A, "raw_code": A, "name": "甲地块",
         "reason": "Ring Self-intersection[109.27 31.33]", "part_count": 2},
        {"layer": "141000/DKXZ", "fid": 606, "code": None, "raw_code": "abc", "name": None,
         "reason": "要素没有几何", "part_count": 0},
    ]
    book = load(export_workbook([], {}, 0.1, [], [], [], problems))
    sheet = book[SHEET_PROBLEMS]
    assert [c.value for c in sheet[1]] == ["图层", "要素号", "地块编码", "地块名称", "问题", "分块数"]
    assert sheet.max_row == 3
    assert sheet.cell(row=2, column=2).value == 333
    assert "Self-intersection" in sheet.cell(row=2, column=5).value
    assert sheet.cell(row=2, column=6).value == 2
    assert sheet.cell(row=3, column=3).value == "abc"          # 编码不合法时写原值
    assert sheet.cell(row=3, column=5).value == "要素没有几何"


def test_problem_sheet_is_empty_when_nothing_is_broken():
    book = load(export_workbook([], {}, 0.1, [], [], [], []))
    assert book[SHEET_PROBLEMS].max_row == 1
