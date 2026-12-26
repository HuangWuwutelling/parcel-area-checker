"""app.vector_io 的单元测试：shp/GDB 的发现、配套文件、属性表编码识别、图层结构、读取。"""

import json
import os

import geopandas as gpd
import pytest
from pyproj import CRS
from shapely.geometry import Point, box

from app.coding import normalize_code
from app.crs import CrsKind, classify
from app.vector_io import (
    describe_layer,
    find_gdbs,
    find_shapefiles,
    list_gdb_layers,
    missing_companions,
    read_layer,
    scan_tree,
    shapefile_encoding,
    sniff_dbf,
)

A, B, C = "1410213920007", "1410213920009", "1410253990051"
X0, Y0 = 500_000, 3_500_000


def parcels_frame(codes=(A, B, "bad"), names=("甲地块", "乙地块", "丙地块"), crs="EPSG:4546"):
    return gpd.GeoDataFrame(
        {"DKMC": list(names)[:len(codes)], "DKDM": list(codes), "XZQDM": ["141021"] * len(codes),
         "YDMJ": [15078.34, 19993.47, 7669.23][:len(codes)]},
        geometry=[box(X0 + 1000 * i, Y0, X0 + 1000 * i + 500, Y0 + 400) for i in range(len(codes))],
        crs=crs,
    )


def write_shp(path, frame=None, encoding="UTF-8"):
    frame = parcels_frame() if frame is None else frame
    path.parent.mkdir(parents=True, exist_ok=True)
    frame.to_file(path, encoding=encoding)
    return path


@pytest.fixture
def shp(tmp_path):
    return write_shp(tmp_path / "初步调查_1410213920007.shp")


def test_find_shapefiles_skips_gdb_contents(tmp_path):
    write_shp(tmp_path / "a" / "dk.shp")
    write_shp(tmp_path / "b" / "地块.SHP")            # GDAL 写出时扩展名统一成小写
    write_shp(tmp_path / "inside.gdb" / "x.shp")        # GDB 文件夹里的 .shp 不算
    gdb = tmp_path / "data" / "xx.gdb"
    gdb.parent.mkdir(parents=True)
    parcels_frame().to_file(gdb, layer="DK", driver="OpenFileGDB")
    write_shp(gdb / "y.shp")
    assert [p.relative_to(tmp_path).as_posix() for p in find_shapefiles(tmp_path)] == ["a/dk.shp", "b/地块.shp"]
    # 名字像 GDB 的文件夹都会被找出来；不是真 GDB 的在后续读取时会报"打开失败"
    assert [p.relative_to(tmp_path).as_posix() for p in find_gdbs(tmp_path)] == ["data/xx.gdb", "inside.gdb"]


def test_missing_companions(shp, tmp_path):
    assert missing_companions(shp) == []
    os.remove(shp.with_suffix(".prj"))
    os.remove(shp.with_suffix(".cpg"))
    assert set(missing_companions(shp)) == {".prj", ".cpg"}


def test_encoding_utf8_with_cpg(shp):
    assert shapefile_encoding(shp) is None


def test_encoding_gbk_without_cpg(tmp_path):
    path = write_shp(tmp_path / "gbk.shp", encoding="GBK")
    os.remove(path.with_suffix(".cpg"))
    assert shapefile_encoding(path) == "GB18030"
    spec = describe_layer(path, "gbk.shp")
    assert [row["DKMC"] for row in spec.sample] == ["甲地块", "乙地块", "丙地块"]
    assert spec.encoding == "GB18030"


def test_encoding_cpg_936(tmp_path):
    path = write_shp(tmp_path / "gbk.shp", encoding="GBK")
    path.with_suffix(".cpg").write_text("936")
    assert shapefile_encoding(path) == "GB18030"


def test_sniff_dbf_ascii_only(tmp_path):
    frame = parcels_frame(codes=(A, B), names=("a", "b"))
    path = write_shp(tmp_path / "ascii.shp", frame)
    os.remove(path.with_suffix(".cpg"))
    assert sniff_dbf(path.with_suffix(".dbf")) is None
    assert sniff_dbf(None) is None
    assert sniff_dbf(tmp_path / "不存在.dbf") is None


def test_describe_layer(shp):
    spec = describe_layer(shp, "初步调查_1410213920007.shp")
    assert spec.readable and spec.is_polygon
    assert spec.geometry_type == "Polygon" and spec.features == 3
    assert [f["name"] for f in spec.fields] == ["DKMC", "DKDM", "XZQDM", "YDMJ"]
    assert spec.crs.kind == CrsKind.CGCS2000_PROJ and spec.crs.epsg == 4546
    assert spec.bounds[0] == pytest.approx(X0) and spec.bounds[2] == pytest.approx(X0 + 2500)
    assert spec.file_code == A
    assert spec.name_field == "DKMC"
    assert spec.warnings == []


def test_describe_layer_code_candidates(shp):
    spec = describe_layer(shp, "x.shp")
    assert spec.code_field == "DKDM"
    assert [c["field"] for c in spec.code_candidates] == ["DKDM"]      # DKMC 是名称，XZQDM 是 6 位，都不算


def test_missing_prj_is_unknown(tmp_path):
    path = write_shp(tmp_path / "dk.shp")
    os.remove(path.with_suffix(".prj"))
    spec = describe_layer(path, "dk.shp")
    assert spec.crs.is_unknown
    assert any("prj" in w for w in spec.warnings)


def test_spec_to_dict_is_json_serializable(shp):
    spec = describe_layer(shp, "初步调查_1410213920007.shp")
    data = spec.to_dict()
    json.dumps(data, ensure_ascii=False)
    assert data["id"] == "Shapefile:初步调查_1410213920007.shp"
    assert data["sample"][0]["DKDM"] == A


def test_read_layer_field_mode(shp):
    spec = describe_layer(shp, "x.shp")
    records, crs_info, stats = read_layer(spec, code_source="field", code_field="DKDM")
    assert [r.code for r in records] == [A, B, None]
    assert records[2].raw_code == "bad"
    assert records[0].name == "甲地块"
    assert records[0].attrs["YDMJ"] == 15078.34
    assert crs_info.epsg == 4546
    assert stats == {"features": 3, "bad_codes": 1}


def test_read_layer_defaults_to_detected_field(shp):
    spec = describe_layer(shp, "x.shp")
    records, _, _ = read_layer(spec)
    assert [r.code for r in records] == [A, B, None]


def test_read_layer_filename_mode(tmp_path):
    path = write_shp(tmp_path / "初步调查_1410213920007.shp", parcels_frame(codes=(None,), names=("甲",)))
    spec = describe_layer(path, "初步调查_1410213920007.shp")
    records, _, stats = read_layer(spec, code_source="filename")
    assert [r.code for r in records] == [A] and stats["bad_codes"] == 0


def test_read_layer_filename_mode_needs_code_in_name(tmp_path):
    path = write_shp(tmp_path / "dk.shp", parcels_frame(codes=(None,), names=("甲",)))
    spec = describe_layer(path, "dk.shp")
    with pytest.raises(ValueError, match="13 位"):
        read_layer(spec, code_source="filename")


def test_read_layer_with_manual_crs(tmp_path):
    path = write_shp(tmp_path / "dk.shp", parcels_frame(codes=(A,)))
    os.remove(path.with_suffix(".prj"))
    spec = describe_layer(path, "dk.shp")
    manual = classify(CRS.from_epsg(4525), source="manual")
    records, crs_info, _ = read_layer(spec, crs=manual)
    assert crs_info.epsg == 4525 and len(records) == 1


def test_read_layer_unknown_field(shp):
    spec = describe_layer(shp, "x.shp")
    with pytest.raises(ValueError, match="不存在"):
        read_layer(spec, code_source="field", code_field="没有这个字段")


def test_gdb_layers(tmp_path):
    gdb = tmp_path / "数据.gdb"
    parcels_frame().to_file(gdb, layer="地块", driver="OpenFileGDB")
    gpd.GeoDataFrame({"id": [1]}, geometry=[Point(X0, Y0)], crs="EPSG:4490").to_file(gdb, layer="点位", driver="OpenFileGDB")
    # GDB 里的面图层统一按 MultiPolygon 存；排序按图层名的字符编码
    assert sorted(list_gdb_layers(gdb)) == [("地块", "MultiPolygon"), ("点位", "Point")]


def test_gdb_polygon_layer(tmp_path):
    gdb = tmp_path / "141000.gdb"
    parcels_frame(crs="EPSG:4490").to_file(gdb, layer="初步调查_1410213920007", driver="OpenFileGDB")
    spec = describe_layer(gdb, "141000.gdb", layer="初步调查_1410213920007")
    assert spec.readable and spec.is_polygon and spec.fmt == "File GDB"
    assert spec.crs.kind == CrsKind.CGCS2000_GEO
    assert spec.file_code == A                                 # 图层名里带编码
    records, crs_info, _ = read_layer(spec)
    assert [r.code for r in records] == [A, B, None] and crs_info.epsg == 4490


def test_point_layer_is_not_polygon(tmp_path):
    path = tmp_path / "points.shp"
    gpd.GeoDataFrame({"DKDM": [A], "name": ["p"]}, geometry=[Point(X0, Y0)], crs="EPSG:4546").to_file(path)
    spec = describe_layer(path, "points.shp")
    assert spec.readable and not spec.is_polygon
    assert any("不是面图层" in w for w in spec.warnings)


def test_scan_tree(tmp_path):
    write_shp(tmp_path / "one" / "初步调查_1410213920007.shp", parcels_frame(codes=(A,)))
    write_shp(tmp_path / "two" / "dk.shp", parcels_frame(codes=(B,)))
    specs = scan_tree(tmp_path)
    assert sorted(str(s.file_code) for s in specs) == ["1410213920007", "None"]
    assert all(s.readable for s in specs)
    assert sorted(s.path for s in specs) == ["one/初步调查_1410213920007.shp", "two/dk.shp"]


def test_code_survives_read(tmp_path):
    path = write_shp(tmp_path / "dk.shp", parcels_frame(codes=(A, B)))
    spec = describe_layer(path, "dk.shp")
    records, _, _ = read_layer(spec)
    assert all(normalize_code(r.code) == r.code for r in records)
