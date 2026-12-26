"""app.check 的单元测试：面积、分块、无效几何、面积比对状态与阈值边界、经纬度落区。"""

import math

import pytest
import shapely
from pyproj import CRS
from shapely.geometry import GeometryCollection, Point, box

from app.check import (
    DEFAULT_THRESHOLD,
    Parcel,
    Part,
    VectorRecord,
    build_parcels,
    check_points,
    compare_areas,
    detect_cross_code_duplicates,
    duplicate_report,
    geometry_problems,
    merge_parcels,
    part_details,
    prepare_geometry,
    summarize,
)
from app.crs import classify, transformer
from app.excel_io import LedgerRow

A, B, C, D = "1410213920007", "1410213920009", "1410253990051", "1410253990052"
PROJ = classify(CRS.from_epsg(4546))     # CGCS2000 3 度带，中央经线 111°，横坐标不带带号
GEO = classify(CRS.from_epsg(4490))      # CGCS2000 经纬度
X0, Y0 = 500_000, 3_500_000              # 中央经线上的起点，投影变形最小
DUP_NOTE = "地块编码在 Excel 中重复（共 2 行）"


def square(x0=X0, y0=Y0, w=500, h=400):
    return shapely.box(x0, y0, x0 + w, y0 + h)


def to_geo(geom, epsg=4546):
    trans = transformer(f"EPSG:{epsg}", "EPSG:4490")
    return shapely.transform(geom, lambda x, y: trans.transform(x, y), include_z=False, interleaved=False)


def to_lonlat(x, y):
    return transformer("EPSG:4546", "EPSG:4490").transform(x, y)


def rec(code, geometry, name=None, raw=None, layer="图层A"):
    return VectorRecord(code=code, raw_code=raw if raw is not None else (code or ""), name=name, geometry=geometry, layer=layer)


def ledger(code, area=None, lon=None, lat=None, row_no=2, name=None, notes=None, dup_count=0):
    all_notes = list(notes or [])
    if dup_count > 1:                       # 跟 load_ledger 一样：重复的编码自带一条提示
        all_notes.append(f"地块编码在 Excel 中重复（共 {dup_count} 行）")
    return LedgerRow(row_no=row_no, code=code, raw_code=code or "", name=name, area=area, lon=lon, lat=lat,
                     dup_count=dup_count, notes=all_notes)


def one(geometry, info=PROJ, code=A):
    return build_parcels([rec(code, geometry)], info)


def parcel_with_area(area):
    """绕开几何，直接造一个指定面积的地块，用来测阈值的精确边界。"""
    return {A: Parcel(code=A, raw_code=A, parts=[Part(layer="L", fid=1, proj_key="EPSG:4546", area_m2=float(area))])}


# ---------- 面积 ----------

def test_area_500_by_400_metres_is_200000():
    parcels, _, _ = one(square(w=500, h=400))
    assert parcels[A].area_m2 == pytest.approx(200_000, abs=1e-6)
    assert parcels[A].part_count == 1


def test_geographic_input_matches_projected_area():
    parcels, _, _ = one(to_geo(square()), info=GEO)
    assert parcels[A].area_m2 == pytest.approx(200_000, rel=0.005)
    assert parcels[A].parts[0].proj_key == "EPSG:4546"


def test_geographic_input_picks_zone_per_parcel():
    west = to_geo(square(), epsg=4545)     # 中央经线 108°，第 36 带
    east = to_geo(square(), epsg=4548)     # 中央经线 117°，第 39 带
    parcels, _, _ = build_parcels([rec(A, west), rec(B, east)], GEO)
    assert parcels[A].parts[0].proj_key == "EPSG:4545"
    assert parcels[B].parts[0].proj_key == "EPSG:4548"
    assert parcels[A].area_m2 == pytest.approx(200_000, rel=0.005)
    assert parcels[B].area_m2 == pytest.approx(200_000, rel=0.005)


def test_multipart_areas_are_summed():
    parcels, _, _ = one(shapely.MultiPolygon([square(w=500, h=400), square(X0 + 1000, Y0, 250, 200)]))
    assert parcels[A].area_m2 == pytest.approx(250_000, abs=1e-6)
    assert parcels[A].part_count == 2
    assert any("2 个分块" in note for note in parcels[A].notes)
    assert not any("重叠" in note for note in parcels[A].notes)


def test_duplicate_code_rows_become_one_parcel():
    parcels, _, _ = build_parcels([rec(A, square()), rec(A, square(X0 + 1000, Y0, 250, 200), name="甲")], PROJ)
    assert list(parcels) == [A]
    assert parcels[A].part_count == 2
    assert parcels[A].area_m2 == pytest.approx(250_000, abs=1e-6)
    assert parcels[A].name == "甲"


def test_overlapping_parts_are_flagged():
    parcels, _, _ = one(shapely.MultiPolygon([square(), square(X0 + 400, Y0, 500, 400)]))
    assert parcels[A].area_m2 == pytest.approx(400_000, abs=1e-6)          # 按分块求和
    assert parcels[A].overlap_m2 == pytest.approx(40_000, abs=1e-6)
    assert any("重叠" in note for note in parcels[A].notes)


def test_invalid_geometry_is_not_counted_as_area():
    # 几何无效（自相交）时不算面积：修好的形状算出来的数不是真值，交给用户去改源数据
    bow_tie = shapely.Polygon([(X0, Y0), (X0 + 10, Y0 + 10), (X0 + 10, Y0), (X0, Y0 + 10)])
    assert not bow_tie.is_valid
    parcels, _, stats = one(bow_tie)
    assert stats["invalid"] == 1
    assert parcels[A].area_m2 is None            # 不给面积
    assert parcels[A].geometry_invalid
    assert parcels[A].parts[0].was_invalid
    assert parcels[A].parts[0].area_m2 is None
    assert "Self-intersection" in parcels[A].invalid_reason
    notes = parcels[A].notes
    assert any("无效" in note and "未计算面积" in note for note in notes)
    assert any("修正源数据" in note for note in notes)


def test_prepare_geometry_keeps_only_polygons():
    pieces, was_invalid, _ = prepare_geometry(GeometryCollection([Point(1, 1), square()]))
    assert [p.geom_type for p in pieces] == ["Polygon"] and pieces[0].area == pytest.approx(200_000)
    assert not was_invalid
    assert prepare_geometry(None) == ([], False, "")
    assert prepare_geometry(Point(1, 1)) == ([], False, "")


def test_multipart_feature_is_split_into_parts():
    # "合并成一行"的多面要素和"分行存放"一样，按块数算分块
    pieces, _, _ = prepare_geometry(shapely.MultiPolygon([square(), square(X0 + 1000, Y0, 250, 200)]))
    assert len(pieces) == 2 and all(p.geom_type == "Polygon" for p in pieces)


def test_z_is_dropped():
    with_z = shapely.force_3d(square(), z=50.0)
    assert with_z.has_z
    pieces, _, _ = prepare_geometry(with_z)
    assert len(pieces) == 1 and not pieces[0].has_z


def test_empty_geometry_has_no_area():
    parcels, _, stats = one(None)
    assert parcels[A].area_m2 is None
    assert stats["empty"] == 1


def test_unknown_crs_is_rejected():
    with pytest.raises(ValueError):
        one(square(), info=classify(None))


def test_bad_codes_are_grouped_by_raw_text():
    parcels, bad, _ = build_parcels(
        [rec(None, square(), raw="abc"), rec(None, square(X0 + 1000, Y0), raw="abc"), rec(None, square(X0 + 2000, Y0), raw="")],
        PROJ,
    )
    assert parcels == {}
    assert set(bad) == {"abc", ""}
    assert bad["abc"].area_m2 == pytest.approx(400_000, abs=1e-6)


def test_merge_parcels_across_layers():
    first, _, _ = one(square())
    second, _, _ = build_parcels([rec(A, square(X0 + 1000, Y0, 250, 200), layer="图层B")], PROJ)
    merged = merge_parcels([first, second])
    assert merged[A].part_count == 2
    assert merged[A].area_m2 == pytest.approx(250_000, abs=1e-6)
    assert {p.layer for p in merged[A].parts} == {"图层A", "图层B"}
    assert not merged[A].duplicates


# ---------- 同一编码在图层内或多个图层里重复 ----------

def layer(geometry, name, code=A):
    parcels, _, _ = build_parcels([rec(code, geometry, layer=name)], PROJ)
    return parcels


def test_identical_rows_in_one_layer_are_counted_once():
    # 图层里一行不差的重复记录（样例 GDB 里就有）
    parcels, _, _ = build_parcels([rec(A, square()), rec(A, square())], PROJ)
    assert parcels[A].part_count == 1
    assert parcels[A].area_m2 == pytest.approx(200_000, abs=1e-6)
    assert any("图层“图层A”里" in note and "重复记录" in note for note in parcels[A].notes)


def test_identical_parcel_in_two_layers_is_counted_once():
    for order in (("图层A", "图层B"), ("图层B", "图层A")):
        merged = merge_parcels([layer(square(), order[0]), layer(square(), order[1])])
        assert merged[A].part_count == 1
        assert merged[A].area_m2 == pytest.approx(200_000, abs=1e-6)
        assert [p.layer for p in merged[A].parts] == [order[0]]
        assert any(f"图层“{order[0]}”" in note and f"和“{order[1]}”" in note for note in merged[A].notes)


def test_fuller_version_wins_whichever_layer_comes_first():
    old = square(w=400, h=400)      # 160,000：旧的一版，完全落在新版里面
    new = square()                  # 200,000：更完整的一版
    for first, second in ((("图层A", old), ("图层B", new)), (("图层B", new), ("图层A", old))):
        merged = merge_parcels([layer(first[1], first[0]), layer(second[1], second[0])])
        assert merged[A].part_count == 1
        assert merged[A].area_m2 == pytest.approx(200_000, abs=1e-6), (first, second)
        assert [p.layer for p in merged[A].parts] == ["图层B"]
    notes = merge_parcels([layer(old, "图层A"), layer(new, "图层B")])[A].notes
    assert any("更完整" in note and "图层B" in note for note in notes)
    assert not any("请确认" in note for note in notes)


def test_updated_version_with_extra_part_keeps_both_parts():
    # 图层 B 是图层 A 那一块的更新版，另外还多出一块：最终两块都要
    new = shapely.MultiPolygon([square(), square(X0 + 1000, Y0, 250, 200)])
    for order in (("图层A", "图层B"), ("图层B", "图层A")):
        merged = merge_parcels([layer(square(), order[0]), layer(new, order[1])])
        assert merged[A].part_count == 2
        assert merged[A].area_m2 == pytest.approx(250_000, abs=1e-6), order


def test_shifted_versions_are_flagged_and_first_is_kept():
    merged = merge_parcels([layer(square(), "图层A"), layer(square(X0 + 50, Y0), "图层B")])   # 错开 50 米，谁也包不住谁
    assert merged[A].part_count == 1
    assert merged[A].area_m2 == pytest.approx(200_000, abs=1e-6)           # 没有重复相加
    assert any("重合约 90%" in note and "已按“图层A”计算" in note and "请确认" in note for note in merged[A].notes)


def test_small_overlapping_part_is_not_mistaken_for_a_version():
    # 已有的小块大部分落在新的大块里：大块不能被当成"同一块地的另一个版本"丢掉
    small = square(X0, Y0, 10, 100)          # 1,000，其中 600 落在大块里
    big = square(X0 + 4, Y0, 500, 400)       # 200,000
    merged = merge_parcels([layer(small, "图层A"), layer(big, "图层B")])
    assert merged[A].part_count == 2
    assert merged[A].area_m2 == pytest.approx(201_000, abs=1e-6)
    assert not merged[A].duplicates
    assert any("重叠约 600.00" in note for note in merged[A].notes)


def test_complete_new_boundary_replaces_the_old_even_when_much_bigger():
    # 图层 B 的边界是图层 A 的完整版（比 A 大很多）。两份必须当成同一块地，
    # 否则面积会重复累加，核对时会误报成超阈值
    old = square(X0, Y0, 100, 100)                    # 10,000
    new = square(X0 - 50, Y0 - 50, 200, 200)          # 40,000，把旧的整个包住了
    for order in (("图层A", "图层B"), ("图层B", "图层A")):
        merged = merge_parcels([layer(old, order[0]), layer(new, order[1])])
        assert merged[A].part_count == 1, order
        assert merged[A].area_m2 == pytest.approx(40_000, abs=1e-6), order
        assert any("更完整" in note for note in merged[A].notes), order


def test_complete_old_boundary_keeps_the_bigger_one():
    # 反过来：旧的那份是完整版，新的只是它的一小块，也要按完整版算
    old = square(X0, Y0, 200, 200)                    # 40,000
    new = square(X0 + 10, Y0 + 10, 20, 20)            # 400，完全落在旧的里面
    merged = merge_parcels([layer(old, "图层A"), layer(new, "图层B")])
    assert merged[A].part_count == 1
    assert merged[A].area_m2 == pytest.approx(40_000, abs=1e-6)


def test_summarize_counts_duplicates():
    first = {**layer(square(), "图层A"), **layer(square(), "图层A", code=B)}
    second = {**layer(square(), "图层B"), **layer(square(X0 + 50, Y0), "图层B", code=B)}
    summary = summarize([], [], [], merge_parcels([first, second]))
    assert summary["n_duplicate"] == 2 and summary["n_dup_conflict"] == 1


def test_duplicate_notes_reach_comparison_rows():
    merged = merge_parcels([layer(square(), "图层A"), layer(square(), "图层B")])
    row = compare_areas(merged, {}, [ledger(A, 200_000)])[0]
    assert row["status"] == "正常" and row["vector_area"] == 200_000
    assert any("只计算一次" in note for note in row["notes"])


# ---------- 面积比对 ----------

def make_parcels():
    records = [
        rec(A, square()),
        rec(B, shapely.MultiPolygon([square(X0, Y0, 500, 200), square(X0, Y0 + 200, 500, 200)])),   # 两个分块
        rec(C, square(X0 + 1000, Y0)),
        rec(D, square(X0 + 2000, Y0)),
    ]
    parcels, bad, _ = build_parcels(records, PROJ)
    return parcels, bad


def test_compare_statuses():
    parcels, bad = make_parcels()
    rows = [
        ledger(A, 200_000.0, row_no=2, name="甲"),      # 正常
        ledger(B, 100_000.0, row_no=3),                 # 差异 100% → 超阈值
        ledger(C, None, row_no=4),                      # 面积为空 → 无法比较
        ledger(D, 0, row_no=6),                         # 面积为 0 → 无法比较
        ledger("1410253990099", 100.0, row_no=7),       # Excel 有、矢量没有
    ]
    results = {row["code"]: row for row in compare_areas(parcels, bad, rows)}
    assert results[A]["status"] == "正常" and not results[A]["abnormal"]
    assert results[A]["excel_row"] == 2 and results[A]["name"] == "甲"
    assert results[B]["status"] == "超阈值" and results[B]["abnormal"]
    assert results[B]["diff_ratio"] == pytest.approx(1.0) and results[B]["part_count"] == 2
    assert results[C]["status"] == "无法比较" and results[C]["abnormal"]
    assert results[D]["status"] == "无法比较"
    assert results["1410253990099"]["status"] == "仅Excel有" and results["1410253990099"]["abnormal"]


def test_compare_keeps_every_duplicate_excel_row():
    parcels, _ = make_parcels()
    rows = [ledger(A, 200_000.0, row_no=2, notes=[DUP_NOTE]), ledger(A, 150_000.0, row_no=3, notes=[DUP_NOTE, "面积不是数字"])]
    results = [row for row in compare_areas(parcels, {}, rows) if row["code"] == A]
    assert [r["excel_row"] for r in results] == [2, 3]
    assert [r["status"] for r in results] == ["正常", "超阈值"]
    assert all(r["notes"][0] == DUP_NOTE for r in results)                 # "重复"这条提示在最前面
    # 行上的其他备注也要带出来：否则"面积不是数字"这类原因在结果里看不见
    assert all("面积不是数字" not in r["notes"] for r in results[:1])
    assert "面积不是数字" in results[1]["notes"]


@pytest.mark.parametrize(
    "excel_area, vector_area, over",
    [
        (160_000, 160_000, False),        # 差异 0
        (160_000, 176_000, False),        # 恰好 +10%，不算
        (160_000, 176_016, True),         # +10.01%，算
        (160_000, 144_000, False),        # 恰好 -10%，不算
        (160_000, 143_984, True),         # -10.01%，算
    ],
)
def test_threshold_boundary(excel_area, vector_area, over):
    results = compare_areas(parcel_with_area(vector_area), {}, [ledger(A, excel_area)])
    assert (results[0]["status"] == "超阈值") is over


def test_custom_threshold():
    parcels = parcel_with_area(200_000)
    assert compare_areas(parcels, {}, [ledger(A, 190_000)], threshold=0.05)[0]["status"] == "超阈值"   # 5.26% > 5%
    assert compare_areas(parcels, {}, [ledger(A, 190_000)], threshold=0.06)[0]["status"] == "正常"


def test_threshold_out_of_range():
    parcels = parcel_with_area(200_000)
    with pytest.raises(ValueError):
        compare_areas(parcels, {}, [ledger(A, 1.0)], threshold=1.5)
    with pytest.raises(ValueError):
        compare_areas(parcels, {}, [ledger(A, 1.0)], threshold=-0.1)


def test_diff_formula():
    row = compare_areas(parcel_with_area(200_000), {}, [ledger(A, 160_000)])[0]
    assert row["excel_area"] == 160_000 and row["vector_area"] == 200_000
    assert row["diff_area"] == pytest.approx(40_000)
    assert row["diff_ratio"] == pytest.approx(0.25)


def test_only_vector_rows():
    parcels = parcel_with_area(200_000)
    row = compare_areas(parcels, {}, [])[0]
    assert row["status"] == "仅矢量有" and row["abnormal"] and row["excel_row"] is None
    assert row["vector_area"] == 200_000


def test_bad_codes_on_both_sides():
    bad_parcels = {"abc": Parcel(code=None, raw_code="abc")}
    rows = compare_areas({}, bad_parcels, [ledger(None, 5.0, row_no=9, notes=["地块编码为空"])])
    assert len(rows) == 2
    excel_side = next(row for row in rows if row["excel_row"] is not None)
    vector_side = next(row for row in rows if row["excel_row"] is None)
    assert excel_side["status"] == "编码异常" and excel_side["excel_row"] == 9 and excel_side["excel_area"] == 5.0
    assert excel_side["notes"] == ["地块编码为空"]
    assert vector_side["status"] == "编码异常" and vector_side["excel_row"] is None and vector_side["raw_code"] == "abc"
    assert any("不是 13 位数字" in note for note in vector_side["notes"])


def test_no_geometry_is_reported_as_geometry_problem():
    # 没有几何的要素和几何无效归成一类：都是源数据有问题，要用户去改
    parcels, _, _ = one(None)
    row = compare_areas(parcels, {}, [ledger(A, 100.0)])[0]
    assert row["status"] == "几何异常"
    assert row["vector_area"] is None and row["diff_ratio"] is None
    assert any("没有几何" in note for note in row["notes"])


def test_no_compare_when_excel_area_is_missing():
    # 台账那边的问题仍然是"无法比较"
    parcels, _, _ = one(square())
    row = compare_areas(parcels, {}, [ledger(A, None)])[0]
    assert row["status"] == "无法比较"
    assert row["vector_area"] == pytest.approx(200_000, abs=1e-6)


# ---------- 几何异常 ----------

BOW_TIE = shapely.Polygon([(X0, Y0), (X0 + 500, Y0 + 400), (X0 + 500, Y0), (X0, Y0 + 400)])


def broken_record(code=A, geometry=None, fid=7, layer="图层A"):
    return VectorRecord(code=code, raw_code=code or "", name="坏地块", geometry=geometry, fid=fid, layer=layer)


def test_geometry_problem_list_points_to_the_broken_feature():
    parcels, _, _ = build_parcels([broken_record(geometry=BOW_TIE)], PROJ)
    rows = geometry_problems(parcels, {})
    assert len(rows) == 1
    assert rows[0]["layer"] == "图层A" and rows[0]["fid"] == 7
    assert rows[0]["code"] == A and rows[0]["name"] == "坏地块"
    assert "Self-intersection" in rows[0]["reason"]
    assert rows[0]["part_count"] == 2          # 修好后分成两个三角，一个要素还是只占一行


def test_geometry_problem_list_includes_features_without_geometry():
    # 没有几何的要素也要能定位到：它连一个分块都没有，不记下来就找不到
    parcels, bad, _ = build_parcels([broken_record(code=None, geometry=None)], PROJ)
    assert not parcels and bad
    rows = geometry_problems(parcels, bad)
    assert len(rows) == 1
    assert rows[0]["reason"] == "要素没有几何"
    assert rows[0]["fid"] == 7 and rows[0]["layer"] == "图层A"


def test_geometry_invalid_parcel_is_still_point_checked():
    # 落区照常判，但备注要说明这个结果仅供参考
    parcels, _, _ = build_parcels([broken_record(geometry=BOW_TIE)], PROJ)
    lon, lat = to_lonlat(X0 + 417, Y0 + 200)          # 落在修好后的一半里
    rows = check_points(parcels, [ledger(A, lon=lon, lat=lat)])
    assert rows[0]["status"] == "区内"
    assert any("仅供参考" in note for note in rows[0]["notes"])
    assert any("Self-intersection" in note for note in rows[0]["notes"])


def test_summary_separates_invalid_and_empty_features():
    parcels, _, _ = build_parcels([broken_record(geometry=BOW_TIE, fid=1)], PROJ)
    _, bad, _ = build_parcels([broken_record(code=None, geometry=None, fid=2)], PROJ)
    stats = summarize([], [], [], parcels, bad)
    assert stats["n_invalid_features"] == 1            # 几何无效的要素
    assert stats["n_empty_features"] == 1              # 没有几何的要素
    assert stats["n_geometry_invalid"] == 1


def test_valid_parcels_are_unaffected():
    parcels, _, _ = one(square())
    row = compare_areas(parcels, {}, [ledger(A, 200_000)])[0]
    assert row["status"] == "正常"
    assert row["vector_area"] == pytest.approx(200_000, abs=1e-6)
    assert row["diff_ratio"] == pytest.approx(0.0, abs=1e-9)


def test_parcel_notes_are_carried_into_rows():
    parcels, _, _ = one(shapely.MultiPolygon([square(), square(X0 + 400, Y0, 500, 400)]))
    row = compare_areas(parcels, {}, [ledger(A, 400_000)])[0]
    assert any("重叠" in note for note in row["notes"])


# ---------- 分块明细与汇总 ----------

def test_part_details_lists_only_multipart_parcels():
    parcels, _ = make_parcels()
    rows = part_details(parcels, {})
    assert [(r["code"], r["part_index"]) for r in rows] == [(B, 1), (B, 2)]
    assert rows[0]["area"] == pytest.approx(100_000, abs=1e-6)


def test_summarize_counts():
    parcels, bad = make_parcels()
    bad["abc"] = Parcel(code=None, raw_code="abc")
    area_rows = compare_areas(parcels, bad, [ledger(A, 1.0, row_no=2), ledger(None, 1.0, row_no=3)])
    point_rows = check_points(parcels, [ledger(A, 1.0, lon=111.0, lat=31.6, row_no=2), ledger(A, 1.0, row_no=3)])
    summary = summarize(area_rows, point_rows, [], parcels)
    assert summary["n_parcels"] == 4 and summary["n_multi_part"] == 1
    assert summary["prefixes"] == ["1410"]
    assert summary["area_status"]["超阈值"] == 1 and summary["area_status"]["仅矢量有"] == 3
    assert summary["area_status"]["编码异常"] == 2
    assert summary["point_status"]["区外"] == 1 and summary["point_status"]["无坐标"] == 1


# ---------- 经纬度落区 ----------

@pytest.fixture
def point_world():
    # A 是目标地块；B 在 A 的东侧紧挨着；C 与 A 的东南角重叠
    parcels, _, _ = build_parcels(
        [rec(A, square()), rec(B, square(X0 + 500, Y0, 300, 400)), rec(C, square(X0 + 250, Y0 + 200, 1000, 400))],
        PROJ,
    )
    return parcels


def ll(code, x, y):
    lon, lat = to_lonlat(x, y)
    return ledger(code, lon=lon, lat=lat)


def test_point_inside(point_world):
    rows = check_points(point_world, [ll(A, X0 + 250, Y0 + 200)])
    assert rows[0]["status"] == "区内" and not rows[0]["abnormal"]
    assert rows[0]["distance_m"] == pytest.approx(200.0, abs=0.05)       # 到最近边 200 m
    assert any("同时落在" in note and C in note for note in rows[0]["notes"])


def test_point_on_boundary_counts_as_inside(point_world):
    rows = check_points(point_world, [ll(A, X0, Y0 + 200)])
    assert rows[0]["status"] == "区内"
    assert rows[0]["distance_m"] == pytest.approx(0.0, abs=0.05)


def test_point_one_metre_outside(point_world):
    rows = check_points(point_world, [ll(A, X0 - 1, Y0 + 200)])
    assert rows[0]["status"] == "区外" and rows[0]["abnormal"]
    assert rows[0]["distance_m"] == pytest.approx(1.0, abs=0.02)
    assert rows[0]["other_codes"] == ""


def coarse_longitude(row, metres=5.0):
    """模拟 Excel 里经度只写了 4 位小数（取舍误差约 5 米）。"""
    row.lon_tol = metres / (111_320 * math.cos(math.radians(row.lat)))
    return row


def test_point_outside_within_coordinate_rounding_counts_as_inside(point_world):
    # 点在边界外不到 1 米，而坐标本身的取舍误差就有 5 米：算区内，并写明原因
    rows = check_points(point_world, [coarse_longitude(ll(A, X0 - 0.88, Y0 + 200))])
    assert rows[0]["status"] == "区内" and not rows[0]["abnormal"]
    assert rows[0]["distance_m"] == pytest.approx(0.88, abs=0.05)
    assert any("按坐标精度算区内" in note and "约 5 米" in note for note in rows[0]["notes"])


def test_point_beyond_coordinate_rounding_is_still_outside(point_world):
    rows = check_points(point_world, [coarse_longitude(ll(A, X0 - 30, Y0 + 200))])
    assert rows[0]["status"] == "区外" and rows[0]["abnormal"]
    assert not any("坐标精度" in note for note in rows[0]["notes"])


def test_coordinate_rounding_is_capped(point_world):
    # 坐标只写到整数度时取舍误差有几十公里，不能因此把哪儿都算成区内
    row = ll(A, X0 - 5000, Y0 + 200)
    row.lon_tol = row.lat_tol = 0.5
    assert check_points(point_world, [row])[0]["status"] == "区外"


def test_point_falls_in_other_parcel(point_world):
    rows = check_points(point_world, [ll(A, X0 + 600, Y0 + 100)])       # 在 B 里，离 A 东边 100 m
    assert rows[0]["status"] == "落入其他地块" and rows[0]["abnormal"]
    assert rows[0]["other_codes"] == B
    assert rows[0]["distance_m"] == pytest.approx(100.0, abs=0.5)
    assert any("落入" in note for note in rows[0]["notes"])


def test_point_without_coordinates(point_world):
    rows = check_points(point_world, [
        ledger(A, row_no=2),
        ledger(A, lon=111.0, row_no=3),
        ledger(A, lon="abc", lat=31.0, row_no=4, notes=["经度格式无法识别"]),
    ])
    assert [r["status"] for r in rows] == ["无坐标", "无坐标", "无坐标"]
    assert rows[0]["notes"] == [] and rows[2]["notes"] == ["经度格式无法识别"]


def test_point_with_bad_coordinates(point_world):
    rows = check_points(point_world, [ledger(A, lon=200.0, lat=31.6, notes=["经度200 超出正常范围（73–136）"])])
    assert rows[0]["status"] == "坐标异常" and rows[0]["abnormal"]


def test_point_for_code_without_vector(point_world):
    rows = check_points(point_world, [ledger(D, lon=111.0, lat=31.6)])
    assert rows[0]["status"] == "无矢量边界" and rows[0]["abnormal"]


def test_point_with_bad_code(point_world):
    rows = check_points(point_world, [ledger(None, lon=111.0, lat=31.6, notes=["地块编码为空"])])
    assert rows[0]["status"] == "编码异常" and rows[0]["notes"] == ["地块编码为空"]


def test_point_with_geographic_parcels_uses_zone_projection():
    parcels, _, _ = one(to_geo(square()), info=GEO)
    rows = check_points(parcels, [ll(A, X0 + 250, Y0 + 200), ll(A, X0 - 1, Y0 + 200)])
    assert rows[0]["status"] == "区内" and rows[0]["distance_m"] == pytest.approx(200.0, abs=0.1)
    assert rows[1]["status"] == "区外" and rows[1]["distance_m"] == pytest.approx(1.0, abs=0.05)


def test_default_threshold():
    assert DEFAULT_THRESHOLD == 0.10


# ---------- 坏坐标（NaN / Inf） ----------

def test_prepare_geometry_drops_unfixable_coordinates():
    # GEOS 修不了带 NaN/Inf 的面，不能让异常冒出去把整个图层带崩
    with_inf = shapely.from_wkt("POLYGON((0 0, 1 1, inf 1, 1 0, 0 0))")
    with_nan = shapely.from_wkt("POLYGON((0 0, 1 1, nan 1, 1 0, 0 0))")
    for geom in (with_inf, with_nan):
        pieces, invalid, _ = prepare_geometry(geom)
        assert pieces == [] and invalid


def test_build_parcels_keeps_good_features_when_one_is_broken():
    broken = shapely.from_wkt("POLYGON((0 0, 1 1, inf 1, 1 0, 0 0))")
    records = [rec(A, square()), rec(B, broken)]
    parcels, bad, stats = build_parcels(records, PROJ)
    assert A in parcels and parcels[A].area_m2 == pytest.approx(200_000.0)
    assert stats["empty"] == 1                      # 坏的那个要素当成没有几何
    assert bad == {}


def test_broken_geometry_does_not_produce_nan_area():
    broken = shapely.from_wkt("POLYGON((0 0, 1 1, inf 1, 1 0, 0 0))")
    parcels, _, _ = build_parcels([rec(A, broken)], PROJ)
    area = parcels[A].area_m2
    assert area is None or math.isfinite(area)    # 不能是 nan，否则差异比会静默算成"正常"


# ---------- 重复识别 ----------

def test_ledger_duplicate_marks_the_row_and_is_counted():
    parcels, _ = make_parcels()
    rows = [ledger(A, 200_000.0, row_no=2, dup_count=2), ledger(A, 150_000.0, row_no=3, dup_count=2)]
    results = [r for r in compare_areas(parcels, {}, rows) if r["code"] == A]
    assert [r["duplicate"] for r in results] == ["台账 2 行", "台账 2 行"]
    assert all(r["abnormal"] for r in results)          # 重复的行不能跟正常行长得一样
    summary = summarize(compare_areas(parcels, {}, rows), [], rows, parcels, {})
    assert summary["n_dup_ledger"] == 1 and summary["n_dup_ledger_rows"] == 2
    assert summary["n_dup_rows"] == 2


def test_ledger_duplicate_note_reaches_the_result():
    parcels, _ = make_parcels()
    rows = [ledger(A, 200_000.0, row_no=2, dup_count=2), ledger(A, 150_000.0, row_no=3, dup_count=2)]
    results = [r for r in compare_areas(parcels, {}, rows) if r["code"] == A]
    assert all(any("重复" in note for note in r["notes"]) for r in results)


def test_vector_duplicate_marks_the_row():
    merged = merge_parcels([layer(square(), "图层A"), layer(square(), "图层B")])
    results = compare_areas(merged, {}, [ledger(A, 200_000.0)])
    assert results[0]["duplicate"] == "矢量 1 份"
    assert results[0]["abnormal"]


def test_row_without_duplicate_has_empty_marker():
    parcels, _ = make_parcels()
    results = compare_areas(parcels, {}, [ledger(A, 200_000.0)])
    assert results[0]["duplicate"] == ""
    assert not results[0]["abnormal"]


def test_same_boundary_under_two_codes_is_flagged():
    # 同一块地编了两个号：编码不同，但边界重合
    parcels, _, _ = build_parcels([rec(A, square()), rec(B, square())], PROJ)
    found = detect_cross_code_duplicates(parcels)
    assert len(found) == 1
    assert {found[0]["code"], found[0]["other_code"]} == {A, B}
    assert found[0]["identical"] is True
    # 两边都要有提示，否则只在一行的备注里看得到
    assert any(B in note for note in parcels[A].notes)
    assert any(A in note for note in parcels[B].notes)


def test_neighbouring_parcels_are_not_flagged_as_duplicates():
    # 挨着的两块地只共用一条边，不算重复
    parcels, _, _ = build_parcels([rec(A, square()), rec(B, square(X0 + 500, Y0))], PROJ)
    assert detect_cross_code_duplicates(parcels) == []


def test_partially_overlapping_codes_are_flagged_with_the_ratio():
    parcels, _, _ = build_parcels(
        [rec(A, square()), rec(B, square(X0 + 150, Y0, 500, 400))], PROJ    # 重叠七成
    )
    found = detect_cross_code_duplicates(parcels)
    assert len(found) == 1
    assert found[0]["overlap"] == pytest.approx(0.7, abs=0.02)
    assert found[0]["identical"] is False


def test_cross_code_duplicate_is_reported_once():
    parcels, _, _ = build_parcels([rec(A, square()), rec(B, square())], PROJ)
    detect_cross_code_duplicates(parcels)
    rows = duplicate_report(parcels, {}, [])
    assert len(rows) == 1
    assert rows[0]["kind"] == "异码重复"
    assert rows[0]["overlap"] == pytest.approx(1.0)


def test_duplicate_report_lists_all_three_kinds():
    parcels, _, _ = build_parcels([rec(A, square()), rec(B, square()), rec(C, square(X0 + 1000, Y0))], PROJ)
    detect_cross_code_duplicates(parcels)
    merged = merge_parcels([parcels, layer(square(), "图层B")])      # 同一个编码在两个图层里
    ledger_rows = [ledger(A, 200_000.0, row_no=2, dup_count=2), ledger(A, 150_000.0, row_no=3, dup_count=2)]
    rows = duplicate_report(merged, {}, ledger_rows)
    kinds = {row["kind"] for row in rows}
    assert kinds == {"台账重复", "同码重复", "异码重复"}
    ledger_row = next(r for r in rows if r["kind"] == "台账重复")
    assert ledger_row["location"] == "Excel 第 2、3 行"
    assert "2 行" in ledger_row["note"]


def test_duplicate_report_names_the_feature_that_was_dropped():
    merged = merge_parcels([layer(square(), "图层A"), layer(square(), "图层B")])
    rows = duplicate_report(merged, {}, [])
    assert len(rows) == 1
    assert rows[0]["kind"] == "同码重复"
    assert "图层A" in rows[0]["location"] and "图层B" in rows[0]["location"]
    assert "要素" in rows[0]["location"]


def test_overlapping_parts_of_one_feature_are_not_called_duplicate_records():
    # 一个多面要素里，一小块完全落在大块里面：这是要素自己画重了，不是两条重复记录。
    # 面积要按大块算（不能两块相加），但不能报成"重复记录"
    inner = square(X0 + 100, Y0 + 100, 10, 10)
    outer = square()
    parcels, _, _ = build_parcels([rec(A, shapely.MultiPolygon([outer, inner]))], PROJ)
    parcel = parcels[A]
    assert parcel.part_count == 1
    assert parcel.area_m2 == pytest.approx(200_000, abs=1e-6)
    assert len(parcel.duplicates) == 1
    assert parcel.duplicates[0].same_feature is True
    assert any("要素" in note and "重叠" in note for note in parcel.notes)
    rows = duplicate_report(parcels, {}, [])
    assert [row["kind"] for row in rows] == ["要素内重叠"]
    assert "有两块重叠" in rows[0]["note"]


def test_same_feature_duplicate_is_counted_apart_from_real_duplicates():
    parcels, _, _ = build_parcels([rec(A, shapely.MultiPolygon([square(), square(X0 + 100, Y0 + 100, 10, 10)]))], PROJ)
    merged = merge_parcels([parcels, layer(square(), "图层B")])       # 另一个图层里还有一份完整的边界
    summary = summarize([], [], [], merged, {})
    assert summary["n_dup_vector"] == 1        # 跨图层的那份
    assert summary["n_dup_self"] == 1           # 要素自己跟自己重叠
