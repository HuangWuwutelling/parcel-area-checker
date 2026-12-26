"""app.excel_io 的单元测试：列识别、编码规范化、度分秒解析、重复编码、空 sheet、CSV 编码。"""

import openpyxl
import pandas as pd
import pytest

from app.excel_io import (
    coord_tolerance,
    detect_columns,
    list_sheets,
    load_ledger,
    parse_degrees,
    parse_number,
    read_sheet,
)

A = "1410213920007"
B = "1410213920009"
C = "1410253990051"

SAMPLE_HEADER = ["地块名称", "地块编码", "经度", "纬度", "占地面积"]


def make_xlsx(path, rows, header=SAMPLE_HEADER, extra_sheets=("Sheet2", "Sheet3")):
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = "Sheet1"
    sheet.append(header)
    for row in rows:
        sheet.append(row)
    for name in extra_sheets:
        book.create_sheet(name)
    book.save(path)
    return path


@pytest.fixture
def sample_xlsx(tmp_path):
    rows = [
        ["甲地块", int(A), 111.128221, 31.620685, 14250.75],          # 编码存成数字
        ["乙地块", B, 111.127030, 31.620637, 19873.20],
        ["丙地块", f"{C}.0", '111°07\'41.6"', "31度37分14.5秒", None],  # 带小数的文本编码、度分秒、面积为空
        ["丁地块", None, None, None, 512.36],                        # 编码为空、坐标为空
        ["戊地块", "abc", 200.0, 31.6, "1,500.50㎡"],                # 编码不合法、经度超范围、带单位的面积
        ["己地块", A, None, None, 0],                                # 编码重复、面积为 0
        [None, None, None, None, None],                              # 整行为空
    ]
    return make_xlsx(tmp_path / "台账.xlsx", rows)


def test_list_sheets_marks_empty(sample_xlsx):
    infos = list_sheets(sample_xlsx)
    assert [(s.name, s.rows) for s in infos] == [("Sheet1", 6), ("Sheet2", 0), ("Sheet3", 0)]
    assert infos[0].columns == SAMPLE_HEADER


def test_list_sheets_releases_the_file(sample_xlsx):
    # 读的时候不把文件关掉的话，Windows 上这个文件就删不掉：退出程序后，上传的台账会留在临时目录里
    list_sheets(sample_xlsx)
    load_ledger(sample_xlsx)
    sample_xlsx.unlink()


def test_detect_columns_sample_header(sample_xlsx):
    guess = detect_columns(read_sheet(sample_xlsx))
    assert (guess.code, guess.area, guess.lon, guess.lat, guess.name) == (
        "地块编码", "占地面积", "经度", "纬度", "地块名称",
    )


def test_detect_columns_ignores_mu_and_build_area(tmp_path):
    header = ["DKBM", "建筑面积", "占地面积", "地块面积（亩）", "周长", "名称"]
    rows = [[A, 100.0, 33456.78, 50.2, 500.0, "甲"]]
    guess = detect_columns(read_sheet(make_xlsx(tmp_path / "x.xlsx", rows, header)))
    assert guess.code == "DKBM"
    assert guess.area == "占地面积"
    assert guess.name == "名称"
    assert guess.ranked["area"] == ["占地面积", "建筑面积"]
    assert guess.lon is None and guess.lat is None
    assert any("没有识别到" in note for note in guess.notes)


def test_detect_columns_pinyin_initials():
    df = pd.DataFrame(
        {"DKMC": ["甲", "乙"], "DKDM": [A, B], "JD": [110.1, 111.2], "WD": [31.1, 32.2], "ZDMJ": [10.0, 20.0]}
    )
    guess = detect_columns(df)
    assert (guess.code, guess.area, guess.lon, guess.lat, guess.name) == ("DKDM", "ZDMJ", "JD", "WD", "DKMC")


def test_detect_columns_no_code_column():
    df = pd.DataFrame({"名称": ["甲", "乙"], "面积": [1.0, 2.0]})
    guess = detect_columns(df)
    assert guess.code is None
    assert any("手动选择" in note for note in guess.notes)


def test_detect_columns_lon_and_lat_are_different_columns():
    df = pd.DataFrame({"地块编码": [A, B], "经度": [110.0, 111.0], "纬度": [31.0, 32.0]})
    guess = detect_columns(df)
    assert (guess.lon, guess.lat) == ("经度", "纬度")


def test_parse_number():
    assert parse_number(15078.34) == (15078.34, "")
    assert parse_number(574) == (574.0, "")
    assert parse_number("1,500.50㎡") == (1500.5, "M2")
    assert parse_number("12 平方米") == (12.0, "平方米")
    assert parse_number("3.5亩") == (3.5, "亩")
    assert parse_number("３００") == (300.0, "")           # 全角数字
    assert parse_number(None) == (None, "")
    assert parse_number(float("nan")) == (None, "")
    assert parse_number("abc") == (None, "")
    assert parse_number("12个") == (None, "")
    assert parse_number("-5") == (-5.0, "")


def test_parse_degrees_decimal_and_dms():
    assert parse_degrees(111.128221) == pytest.approx(111.128221)
    assert parse_degrees("111.128221") == pytest.approx(111.128221)
    assert parse_degrees('111°07\'41.6"') == pytest.approx(111 + 7 / 60 + 41.6 / 3600)
    assert parse_degrees("111度7分41.6秒") == pytest.approx(111 + 7 / 60 + 41.6 / 3600)
    assert parse_degrees("31:37:14.5") == pytest.approx(31 + 37 / 60 + 14.5 / 3600)
    assert parse_degrees("东经111度30分") == pytest.approx(111.5)
    assert parse_degrees("111.5E") == pytest.approx(111.5)
    assert parse_degrees("111°30'W") == pytest.approx(-111.5)
    assert parse_degrees("31.620685") == pytest.approx(31.620685)


def test_parse_degrees_degree_sign_only():
    assert parse_degrees("111°") == 111.0


@pytest.mark.parametrize("bad", [None, "", "abc", "111:ab", "1:2:3:4", "-111:30:-5", True, "111.5X"])
def test_parse_degrees_invalid(bad):
    assert parse_degrees(bad) is None


def test_coord_tolerance_follows_written_decimals():
    # 坐标写了几位小数，取舍误差就是末位的一半
    assert coord_tolerance(111.8753) == pytest.approx(0.00005)
    assert coord_tolerance(" 111.8753 ") == pytest.approx(0.00005)
    assert coord_tolerance(111.87530000000001) == pytest.approx(0.00005)     # Excel 只存 15 位有效数字
    assert coord_tolerance(31) == pytest.approx(0.5)
    assert coord_tolerance("115°07'41.6\"") == pytest.approx(0.05 / 3600)
    assert coord_tolerance("31度37分") == pytest.approx(0.5 / 60)
    assert coord_tolerance("") == 0 and coord_tolerance(None) == 0 and coord_tolerance("abc") == 0


def test_load_ledger_rows(sample_xlsx):
    rows, guess, _ = load_ledger(sample_xlsx)
    assert len(rows) == 6                                   # 空行已去掉
    assert [r.row_no for r in rows] == [2, 3, 4, 5, 6, 7]   # Excel 行号

    first = rows[0]
    assert first.code == A and first.area == 14250.75 and first.has_coords
    assert first.name == "甲地块"
    assert first.notes == ["地块编码在 Excel 中重复（共 2 行）"]

    third = rows[2]
    assert third.code == C                                   # "…051.0" 规范成 13 位
    assert third.lon == pytest.approx(111 + 7 / 60 + 41.6 / 3600)
    assert third.lat == pytest.approx(31 + 37 / 60 + 14.5 / 3600)
    assert third.area is None
    assert first.lon_tol == pytest.approx(0.0000005) and first.lat_tol == pytest.approx(0.0000005)   # 都写了 6 位小数
    assert third.lon_tol == pytest.approx(0.05 / 3600) and third.lat_tol == pytest.approx(0.05 / 3600)  # 秒写到 1 位小数

    assert rows[3].code is None and "地块编码为空" in rows[3].notes
    assert rows[4].code is None and "地块编码不是 13 位数字" in rows[4].notes
    assert any(note.startswith("经度200 超出正常范围") for note in rows[4].notes)
    assert rows[4].area == 1500.5 and not any("面积" in note for note in rows[4].notes)
    assert rows[5].notes.count("面积小于等于 0") == 1


def test_load_ledger_with_mapping(tmp_path):
    header = ["名称", "编码", "x", "y", "占地", "建筑面积"]
    data = [["甲", A, 111.5, 31.5, 100.0, 900.0]]
    path = make_xlsx(tmp_path / "m.xlsx", data, header)
    rows, guess, _ = load_ledger(path, mapping={"code": "编码", "area": "占地", "lon": "x", "lat": "y", "name": "名称"})
    assert (guess.code, guess.area, guess.lon, guess.lat, guess.name) == ("编码", "占地", "x", "y", "名称")
    assert rows[0].code == A and rows[0].area == 100.0 and (rows[0].lon, rows[0].lat) == (111.5, 31.5)


def test_load_ledger_mapping_can_clear_column(sample_xlsx):
    rows, guess, _ = load_ledger(sample_xlsx, mapping={"lon": None, "lat": None})
    assert guess.lon is None and guess.lat is None
    assert all(not r.has_coords for r in rows)


def test_load_ledger_mapping_unknown_column(sample_xlsx):
    with pytest.raises(ValueError):
        load_ledger(sample_xlsx, mapping={"area": "不存在的列"})


def test_csv_gbk(tmp_path):
    text = "DKMC,DKBM,JD,WD,ZDMJ\n甲地块,1410213920007,111.128221,31.620685,14250.75\n乙地块,1410213920009,,,\n"
    path = tmp_path / "台账.csv"
    path.write_bytes(text.encode("gbk"))
    infos = list_sheets(path)
    assert [(s.name, s.rows) for s in infos] == [("CSV", 2)]
    rows, guess, _ = load_ledger(path)
    assert rows[0].code == A and rows[0].name == "甲地块" and rows[0].area == 14250.75
    assert rows[1].code == B and not rows[1].has_coords


def test_csv_utf8_bom_tab_separated(tmp_path):
    path = tmp_path / "t.csv"
    path.write_bytes("地块编码\t占地面积\n1410213920007\t100.5\n".encode("utf-8-sig"))
    rows, guess, _ = load_ledger(path)
    assert guess.code == "地块编码" and guess.area == "占地面积"
    assert rows[0].area == 100.5


def test_unsupported_suffix(tmp_path):
    path = tmp_path / "a.txt"
    path.write_text("x")
    with pytest.raises(ValueError):
        read_sheet(path)


def test_duplicate_column_names_are_made_unique(tmp_path):
    path = make_xlsx(tmp_path / "d.xlsx", [[A, 1.0, 2.0, 3.0, 4.0, 5.0]], ["地块编码", "面积", "面积", "经度", "纬度", "占地"])
    df = read_sheet(path)
    assert list(df.columns) == ["地块编码", "面积", "面积.1", "经度", "纬度", "占地"]


def test_row_numbers_stay_right_when_there_are_blank_rows(tmp_path):
    # 空行被去掉后，后面的行号不能跟着往前挪：导出文件里"Excel行号"要能对得上原表
    path = make_xlsx(tmp_path / "blank.xlsx", [
        ["甲地块", A, 111.1, 31.6, 100.0],
        [None, None, None, None, None],            # 中间的空行
        ["乙地块", B, 111.2, 31.7, 200.0],
    ])
    rows, _, _ = load_ledger(path)
    assert [r.row_no for r in rows] == [2, 4]
    assert [r.code for r in rows] == [A, B]
