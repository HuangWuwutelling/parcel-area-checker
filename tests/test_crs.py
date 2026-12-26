"""app.crs 的单元测试：坐标系分类、复合坐标系、投影带选择、手动选择、缺坐标系建议。"""

import pytest
from pyproj import CRS

from app.crs import (
    EPSG_CGCS2000_GEO,
    CrsKind,
    describe_projection,
    classify,
    classify_user_input,
    manual_presets,
    projected_key,
    resolve_manual,
    suggest_manual_choices,
    transformer,
    unit_area_factor,
    zone3_number,
)

# 样例 shp 的 .prj（ESRI WKT）
ESRI_PRJ = (
    'PROJCS["CGCS2000_3_Degree_GK_Zone_37",GEOGCS["GCS_China_Geodetic_Coordinate_System_2000",'
    'DATUM["D_China_2000",SPHEROID["CGCS2000",6378137.0,298.257222101]],PRIMEM["Greenwich",0.0],'
    'UNIT["Degree",0.0174532925199433]],PROJECTION["Gauss_Kruger"],'
    'PARAMETER["False_Easting",37500000.0],PARAMETER["False_Northing",0.0],'
    'PARAMETER["Central_Meridian",111.0],PARAMETER["Scale_Factor",1.0],'
    'PARAMETER["Latitude_Of_Origin",0.0],UNIT["Meter",1.0]]'
)
# 样例 GDB 的坐标系：CGCS2000 经纬度 + 1985 国家高程
COMPOUND_WKT = (
    'COMPD_CS["China Geodetic Coordinate System 2000 + Yellow Sea 1985 height",'
    'GEOGCS["China Geodetic Coordinate System 2000",DATUM["China_2000",'
    'SPHEROID["CGCS2000",6378137,298.257222101,AUTHORITY["EPSG","1024"]],AUTHORITY["EPSG","1043"]],'
    'PRIMEM["Greenwich",0,AUTHORITY["EPSG","8901"]],UNIT["degree",0.0174532925199433,'
    'AUTHORITY["EPSG","9122"]],AXIS["Latitude",NORTH],AXIS["Longitude",EAST],AUTHORITY["EPSG","4490"]],'
    'VERT_CS["Yellow Sea 1985 height",VERT_DATUM["Yellow Sea 1985",2005,AUTHORITY["EPSG","5137"]],'
    'UNIT["metre",1,AUTHORITY["EPSG","9001"]],AXIS["Gravity-related height",UP],AUTHORITY["EPSG","5737"]]]'
)


def test_esri_prj_is_cgcs2000_projected_zone37():
    info = classify_user_input(ESRI_PRJ, source="prj")
    assert info.kind == CrsKind.CGCS2000_PROJ
    assert info.epsg == 4525
    assert not info.is_geographic
    assert info.unit_is_metre
    assert info.key == "EPSG:4525"
    assert info.notes() == []
    assert "37" in info.label


def test_epsg_shorthand_from_pyogrio():
    info = classify_user_input("EPSG:4525")
    assert info.kind == CrsKind.CGCS2000_PROJ
    assert info.epsg == 4525


def test_compound_crs_takes_horizontal_part():
    # 整体取 EPSG 是空值，必须取平面部分
    assert CRS.from_wkt(COMPOUND_WKT).to_epsg() is None
    info = classify_user_input(COMPOUND_WKT, source="gdb")
    assert info.kind == CrsKind.CGCS2000_GEO
    assert info.epsg == 4490
    assert info.is_geographic
    assert info.key == f"EPSG:{EPSG_CGCS2000_GEO}"


@pytest.mark.parametrize(
    "epsg, kind",
    [
        (4490, CrsKind.CGCS2000_GEO),
        (4326, CrsKind.WGS84_GEO),
        (4610, CrsKind.GEOGRAPHIC),      # 西安 1980 经纬度
        (4546, CrsKind.CGCS2000_PROJ),   # CGCS2000 3 度带 CM 111E
        (2370, CrsKind.PROJECTED),       # 西安 1980 高斯投影
    ],
)
def test_classify_by_epsg(epsg, kind):
    info = classify(CRS.from_epsg(epsg))
    assert info.kind == kind
    assert info.epsg == epsg


def test_unknown():
    info = classify_user_input(None)
    assert info.kind == CrsKind.UNKNOWN
    assert info.is_unknown
    assert info.key == ""
    assert any("手动选择" in note for note in info.notes())
    assert classify_user_input("这不是坐标系").kind == CrsKind.UNKNOWN


def test_other_crs_gets_a_note():
    assert any("不是 CGCS2000" in note for note in classify(CRS.from_epsg(4610)).notes())
    assert any("WGS84" in note for note in classify(CRS.from_epsg(4326)).notes())
    assert classify(CRS.from_epsg(4490), source="manual").notes() == ["坐标系是手动指定的。"]


def test_non_metre_projected_unit():
    info = classify(CRS.from_epsg(2227))   # NAD83 / California zone 3（美国测量英尺）
    assert info.kind == CrsKind.PROJECTED
    assert not info.unit_is_metre
    assert unit_area_factor(info) == pytest.approx(0.3048006096012 ** 2, rel=1e-6)
    assert unit_area_factor(classify(CRS.from_epsg(4525))) == 1.0


@pytest.mark.parametrize(
    "epsg, fragment",
    [
        (4525, "3 度带 第 37 带（中央经线 111°，横坐标带带号）"),
        (4546, "3 度带 第 37 带（中央经线 111°）"),
        (4498, "6 度带 第 20 带（中央经线 117°，横坐标带带号）"),
    ],
)
def test_projected_label_names_the_zone(epsg, fragment):
    assert fragment in classify(CRS.from_epsg(epsg)).label


@pytest.mark.parametrize(
    "lon, zone",
    [(111.0, 37), (112.4, 37), (109.5, 37), (117.6, 39), (119.9, 40), (75.0, 25), (134.9, 45), (109.8, 37)],
)
def test_zone3_number(lon, zone):
    assert zone3_number(lon) == zone


def test_projected_key_for_projected_layer_is_itself():
    info = classify_user_input(ESRI_PRJ)
    assert projected_key(info, lon=None) == ("EPSG:4525", info.detail)


def test_projected_key_for_geographic_layer_depends_on_position():
    info = classify_user_input(COMPOUND_WKT)
    key_west, note_west = projected_key(info, lon=112.0)
    key_east, note_east = projected_key(info, lon=117.9)
    assert key_west == "EPSG:4546"    # 3 度带 CM 111E（4509 + 37）
    assert key_east == "EPSG:4548"    # 3 度带 CM 117E
    assert "37" in note_west and "39" in note_east
    assert CRS.from_user_input(key_west).name.endswith("CM 111E")


def test_projected_key_for_other_datum_keeps_ellipsoid():
    info = classify(CRS.from_epsg(4610))             # 西安 1980
    key, _ = projected_key(info, lon=111.0)
    crs = CRS.from_user_input(key)
    assert abs(crs.ellipsoid.semi_major_metre - 6378140) < 1e-6      # IAG 75 椭球
    assert crs.to_dict()["lon_0"] == 111


def test_projected_key_requires_lon_for_geographic():
    with pytest.raises(ValueError):
        projected_key(classify(CRS.from_epsg(4490)), lon=None)


def test_transformer_roundtrip():
    forward = transformer("EPSG:4490", "EPSG:4525")
    backward = transformer("EPSG:4525", "EPSG:4490")
    x, y = forward.transform(111.128221, 31.620685)
    assert 37_500_000 < x < 37_700_000
    assert 3_450_000 < y < 3_550_000
    lon, lat = backward.transform(x, y)
    assert (lon, lat) == pytest.approx((111.128221, 31.620685), abs=1e-9)


def test_resolve_manual():
    assert resolve_manual({"type": "cgcs2000_geo"}).to_epsg() == 4490
    assert resolve_manual({"type": "zone3", "zone": 37, "prefixed": True}).to_epsg() == 4525
    assert resolve_manual({"type": "zone3", "zone": 37}).to_epsg() == 4525
    assert resolve_manual({"type": "zone3", "zone": 37, "prefixed": False}).to_epsg() == 4546
    assert resolve_manual({"type": "zone6", "zone": 20, "prefixed": True}).to_epsg() == 4498
    assert resolve_manual({"type": "zone6", "zone": 20, "prefixed": False}).to_epsg() == 4509
    assert resolve_manual({"type": "epsg", "code": "4546"}).to_epsg() == 4546
    assert resolve_manual({"type": "text", "text": "EPSG:4525"}).to_epsg() == 4525


@pytest.mark.parametrize(
    "choice",
    [
        {"type": "zone3", "zone": 24},
        {"type": "zone3", "zone": 46},
        {"type": "zone6", "zone": 24},
        {"type": "epsg"},
        {"type": "epsg", "code": "abc"},
        {"type": "nope", "zone": 38},
        {},
    ],
)
def test_resolve_manual_rejects_bad_choice(choice):
    with pytest.raises(ValueError):
        resolve_manual(choice)


def test_manual_presets_are_resolvable():
    presets = manual_presets()
    assert presets[0]["type"] == "cgcs2000_geo"
    for preset in presets:
        if preset["need_zone"]:
            choice = dict(preset, zone=preset["zone_min"])
            resolve_manual(choice)


def test_suggest_geographic_from_degree_bounds():
    choices = suggest_manual_choices(110.32, 31.24, 111.87, 32.35)
    assert [c["type"] for c in choices] == ["cgcs2000_geo"]
    assert resolve_manual(choices[0]).to_epsg() == 4490


def test_suggest_zone_from_prefixed_bounds():
    # 横坐标 37615069 → 带号 37
    choices = suggest_manual_choices(37615069.62, 3499663.85, 37615211.11, 3499864.23)
    labels = [c["label"] for c in choices]
    assert any("3 度带 第 37 带" in label for label in labels)
    assert all(resolve_manual(c).to_epsg() in (4525, 4498) for c in choices)


def test_suggest_unprefixed_needs_zone():
    choices = suggest_manual_choices(500000, 3500000, 500500, 3500400)
    assert len(choices) == 1
    assert "带号" in choices[0]["reason"]


def test_suggest_handles_bad_bounds():
    assert suggest_manual_choices(float("nan"), 0, 1, 1) == []
    assert suggest_manual_choices(37_615_069, 3_499_663, 38_115_069, 3_499_664)[0]["type"] is None


@pytest.mark.parametrize("choice", [
    {"type": "epsg", "code": 999999},              # 不存在的 EPSG 码
    {"type": "text", "text": "不是坐标系"},          # 认不出来的 WKT
])
def test_resolve_manual_reports_bad_choice_as_value_error(choice):
    # CRSError 不是 ValueError 的子类，放出去会变成"程序内部错误"，用户看不懂
    with pytest.raises(ValueError):
        resolve_manual(choice)


@pytest.mark.parametrize("epsg, expected", [
    (4513, "3 度带 第 25 带"),      # 3 度带第 25 带（中央经线 75°，横坐标带带号）
    (4515, "3 度带 第 27 带"),
    (4525, "3 度带 第 37 带"),
    (4527, "3 度带 第 39 带"),      # 奇数带以前会被四舍五入成 40 带
    (4533, "3 度带 第 45 带"),
    (4546, "3 度带 第 37 带"),      # 横坐标不带带号
    (4548, "3 度带 第 39 带"),
    (4498, "6 度带 第 20 带"),      # 6 度带：EPSG 名字里不写 "3-degree"
    (4507, "6 度带 第 18 带"),
])
def test_projection_zone_number_is_not_rounded_up(epsg, expected):
    text = describe_projection(CRS.from_epsg(epsg))
    assert expected in text, (epsg, text)
