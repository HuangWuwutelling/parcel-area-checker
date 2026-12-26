"""app.workspace 和 app.pipeline 的单元测试。"""

import json
import zipfile
from io import BytesIO
from unittest import mock

import geopandas as gpd
import openpyxl
import pytest
import shapely
from pyproj import Transformer
from shapely.geometry import box

from app import pipeline
from app import workspace as ws
from app.exporter import SHEET_AREA, export_workbook
from app.vector_io import describe_layer
from app.workspace import (
    Workspace,
    extract_zip,
    fix_zip_name,
    safe_relative_path,
)

A, B, C = "1410213920007", "1410213920009", "1410253990051"
X0, Y0 = 500_000, 3_500_000


# ---------- workspace ----------

def test_safe_relative_path():
    assert safe_relative_path("a/b/c.shp") == "a/b/c.shp"
    assert safe_relative_path("a\\b\\c.shp") == "a/b/c.shp"
    assert safe_relative_path("../../evil.shp") == "evil.shp"
    assert safe_relative_path("C:/data/a.shp") == "data/a.shp"
    assert safe_relative_path("a/./b/../c.shp") == "a/b/c.shp"      # ".." 直接丢弃，不做路径折叠
    assert safe_relative_path("a:b.shp") == "a_b.shp"
    assert safe_relative_path("  x.shp  ") == "x.shp"
    assert safe_relative_path("名字.") == "名字"
    assert safe_relative_path("") is None
    assert safe_relative_path("..") is None
    assert safe_relative_path("C:") is None


def write_zip(path, entries):
    """entries: {文件名: 内容}。文件名按 GBK 写入且不打 UTF-8 标记，模拟 Windows 自带压缩打的 zip。

    补丁要一直生效到 zip 关闭（关闭时才写中央目录），所以放在外层。
    """
    with mock.patch.object(zipfile.ZipInfo, "_encodeFilenameFlags",
                           lambda self: (self.filename.encode("gbk"), self.flag_bits)):
        with zipfile.ZipFile(path, "w") as archive:
            for name, data in entries.items():
                archive.writestr(zipfile.ZipInfo(name), data)
    return path


def test_fix_zip_name_restores_gbk(tmp_path):
    path = write_zip(tmp_path / "z.zip", {"初步调查/a.shp": b"x", "plain.txt": b"y"})
    with zipfile.ZipFile(path) as archive:
        names = [fix_zip_name(info) for info in archive.infolist()]
    assert names == ["初步调查/a.shp", "plain.txt"]


def test_fix_zip_name_keeps_utf8_names(tmp_path):
    path = tmp_path / "u.zip"
    with zipfile.ZipFile(path, "w") as archive:          # Python 写中文文件名会打 UTF-8 标记
        archive.writestr("初步调查/a.shp", b"x")
    with zipfile.ZipFile(path) as archive:
        assert [fix_zip_name(info) for info in archive.infolist()] == ["初步调查/a.shp"]


def test_extract_zip_gbk_names(tmp_path):
    path = write_zip(tmp_path / "z.zip", {"初步调查/a.shp": b"abc", "初步调查/sub/b.dbf": b"def"})
    dest = tmp_path / "out"
    dest.mkdir()
    assert sorted(extract_zip(path, dest)) == ["初步调查/a.shp", "初步调查/sub/b.dbf"]
    assert (dest / "初步调查" / "a.shp").read_bytes() == b"abc"


def test_extract_zip_blocks_path_traversal(tmp_path):
    path = tmp_path / "evil.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("../evil.txt", "x")              # zipfile 允许写出这种名字
        archive.writestr("/abs.txt", "y")
        archive.writestr("ok.txt", "z")
    dest = tmp_path / "out"
    dest.mkdir()
    # 危险部分被去掉，文件落在解压目录里面，跑不出去
    assert sorted(extract_zip(path, dest)) == ["abs.txt", "evil.txt", "ok.txt"]
    assert not (tmp_path / "evil.txt").exists() and not (tmp_path / "abs.txt").exists()
    assert (dest / "ok.txt").read_text() == "z"


def test_extract_zip_size_limit(tmp_path, monkeypatch):
    path = tmp_path / "big.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("a.bin", b"0" * 5000)
    monkeypatch.setattr(ws, "MAX_UNPACKED_BYTES", 1000)
    with pytest.raises(ValueError, match="超过"):
        extract_zip(path, tmp_path)


def test_workspace_save_uploads(tmp_path):
    ws = Workspace(tmp_path / "work")
    files = [("data/a.dbf", BytesIO(b"x")), ("../bad", BytesIO(b"y")), ("data/sub/x", BytesIO(b"z"))]
    saved = ws.save_uploads("vector", files)
    assert saved == ["data/a.dbf", "bad", "data/sub/x"]      # "../bad" 去掉危险部分后存在工作目录里
    assert (tmp_path / "work" / "vector" / "data" / "sub" / "x").read_bytes() == b"z"
    assert not (tmp_path / "work" / "bad").exists()
    with pytest.raises(ValueError):
        ws.dir_for("other")


GDB_FILES = ("gdb", "timestamps", "a00000001.gdbtable", "a00000001.gdbtablx", "a00000009.gdbtable", "a00000009.spx")


def test_workspace_regroups_loose_gdb_files_in_a_folder(tmp_path):
    # 进入 GDB 文件夹全选文件拖进来：外面没有带 .gdb 的文件夹名。文件夹里只有 GDB 文件时，直接给它补上后缀
    ws = Workspace(tmp_path / "work")
    ws.save_uploads("vector", [(f"某目录/{name}", BytesIO(b"x")) for name in GDB_FILES])
    root = tmp_path / "work" / "vector"
    assert [p.name for p in root.iterdir()] == ["某目录.gdb"]
    assert sorted(p.name for p in (root / "某目录.gdb").iterdir()) == sorted(GDB_FILES)


def test_workspace_regroups_loose_gdb_files_next_to_other_data(tmp_path):
    # 散件混在别的文件旁边：只把 GDB 文件挪进新建的 .gdb 文件夹，别的不动
    ws = Workspace(tmp_path / "work")
    ws.save_uploads("vector", [("a.shp", BytesIO(b"s")), ("a.dbf", BytesIO(b"d"))]
                    + [(name, BytesIO(b"x")) for name in GDB_FILES])
    root = tmp_path / "work" / "vector"
    assert sorted(p.name for p in root.iterdir()) == ["GDB.gdb", "a.dbf", "a.shp"]
    assert (root / "GDB.gdb" / "a00000001.gdbtable").read_bytes() == b"x"
    assert (root / "a.shp").read_bytes() == b"s"


def test_workspace_leaves_real_gdb_folders_alone(tmp_path):
    ws = Workspace(tmp_path / "work")
    ws.save_uploads("vector", [(f"141000.gdb/{name}", BytesIO(b"x")) for name in GDB_FILES])
    root = tmp_path / "work" / "vector"
    assert [p.name for p in root.iterdir()] == ["141000.gdb"]
    assert sorted(p.name for p in (root / "141000.gdb").iterdir()) == sorted(GDB_FILES)


def test_workspace_ignores_files_without_gdb_tables(tmp_path):
    # 没有一个 .gdbtable 就不是 GDB，不动
    ws = Workspace(tmp_path / "work")
    ws.save_uploads("vector", [("data/a.spx", BytesIO(b"x")), ("data/gdb", BytesIO(b"x")), ("data/timestamps", BytesIO(b"x"))])
    assert sorted(p.name for p in (tmp_path / "work" / "vector" / "data").iterdir()) == ["a.spx", "gdb", "timestamps"]


def test_workspace_extract_zips(tmp_path):
    ws = Workspace(tmp_path / "work")
    folder = ws.dir_for("vector")
    folder.mkdir(parents=True)
    write_zip(folder / "初步调查_1410213920007.zip", {"初步调查_1410213920007/a.shp": b"s", "初步调查_1410213920007/a.dbf": b"d"})
    assert ws.extract_zips("vector") == ["初步调查_1410213920007.zip"]
    # 解压到与 zip 同名的文件夹里，保留 zip 内部的目录结构（和手工解压一样）
    assert (folder / "初步调查_1410213920007" / "初步调查_1410213920007" / "a.shp").read_bytes() == b"s"
    assert not (folder / "初步调查_1410213920007.zip").exists()         # 解压成功后删掉 zip，下次不会重复解压

    write_zip(folder / "好.zip", {"好/a.shp": b"s"})
    (folder / "not_a_zip.zip").write_bytes(b"PK\x03\x04garbage")
    with pytest.raises(ValueError, match="not_a_zip.zip"):
        ws.extract_zips("vector")                                        # 坏 zip 留在原地并报错
    assert (folder / "好" / "好" / "a.shp").exists() and not (folder / "好.zip").exists()   # 不影响其他 zip
    ws.clear("vector")
    assert not folder.exists()


def test_workspace_extract_zips_regroups_loose_gdb(tmp_path):
    # zip 里直接是 GDB 的文件（打包时进了文件夹全选）：解压后同样归拢，文件夹名沿用 zip 的名字
    ws = Workspace(tmp_path / "work")
    folder = ws.dir_for("vector")
    folder.mkdir(parents=True)
    write_zip(folder / "数据.zip", {name: b"x" for name in GDB_FILES})
    ws.extract_zips("vector")
    assert (folder / "数据.gdb" / "a00000001.gdbtable").exists() and not (folder / "数据").exists()


# ---------- pipeline ----------

@pytest.fixture
def project(tmp_path):
    frame = gpd.GeoDataFrame(
        {"DKMC": ["甲", "乙", "丙"], "DKDM": [A, B, C], "YDMJ": [200000.0, 250000.0, 200000.0]},
        geometry=[box(X0, Y0, X0 + 500, Y0 + 400),
                  shapely.MultiPolygon([box(X0 + 1000, Y0, X0 + 1500, Y0 + 200), box(X0 + 1000, Y0 + 200, X0 + 1500, Y0 + 400)]),
                  box(X0 + 2000, Y0, X0 + 2500, Y0 + 400)],
        crs="EPSG:4546",
    )
    folder = tmp_path / "vector"
    folder.mkdir()
    frame.to_file(folder / "dk.shp")

    book = openpyxl.Workbook()
    book.active.append(["地块名称", "地块编码", "经度", "纬度", "占地面积"])
    trans = Transformer.from_crs("EPSG:4546", "EPSG:4490", always_xy=True)
    for code, area, (x, y) in ((A, 200000.0, (X0 + 250, Y0 + 200)), (B, 100000.0, (X0 + 1200, Y0 + 100)),
                               (C, 250000.0, (X0 - 50, Y0 + 200)), ("1410253990099", 10.0, (None, None))):
        lon, lat = (trans.transform(x, y) if x is not None else (None, None))
        book.active.append(["地块", code, lon, lat, area])
    excel = tmp_path / "台账.xlsx"
    book.save(excel)
    return tmp_path, folder, excel


def test_end_to_end_pipeline(project):
    root, vector_dir, excel = project
    specs = pipeline.inventory(vector_dir)
    assert len(specs) == 1 and specs[0].code_field == "DKDM" and specs[0].file_code is None

    vector = pipeline.load_vectors(specs, [{"id": specs[0].id}])
    assert sorted(vector.parcels) == [A, B, C]
    assert vector.parcels[B].part_count == 2 and vector.parcels[B].area_m2 == pytest.approx(200_000)
    assert vector.stats == {"features": 3, "bad_codes": 0, "invalid": 0, "empty": 0}

    ledger = pipeline.load_ledger_data(excel, "台账.xlsx", "Sheet", None)
    assert ledger.mapping == {"code": "地块编码", "area": "占地面积", "lon": "经度", "lat": "纬度", "name": "地块名称"}
    assert len(ledger.rows) == 4

    result = pipeline.run_check(vector, ledger, 0.10)
    status = {row["code"]: row["status"] for row in result.area_rows}
    assert status[A] == "正常" and status[B] == "超阈值" and status[C] == "超阈值" and status["1410253990099"] == "仅Excel有"
    points = {row["code"]: row["status"] for row in result.point_rows}
    assert points[A] == "区内" and points[B] == "区内" and points[C] == "区外" and points["1410253990099"] == "无坐标"
    assert [row["part_index"] for row in result.part_rows] == [1, 2]
    assert result.stats["prefixes"] == ["1410"]

    data = export_workbook(pipeline.export_meta(vector, ledger, 0.1), result.stats, 0.1,
                           result.area_rows, result.point_rows, result.part_rows)
    book = openpyxl.load_workbook(BytesIO(data))
    assert book[SHEET_AREA].max_row == 5

    geo = json.loads(vector.geojson())
    assert sorted(f["properties"]["c"] for f in geo["features"]) == [A, B, C]
    assert geo["features"][1]["properties"]["p"] == 2                 # B 有两个分块
    assert geo["features"][1]["geometry"]["type"] == "Polygon"       # 两块共边，合并成一个面
    assert vector.geojson() is vector.geojson()                        # 有缓存


def test_same_layer_loaded_twice_is_counted_once(project):
    _, vector_dir, excel = project
    specs = pipeline.inventory(vector_dir)
    vector = pipeline.load_vectors(specs, [{"id": specs[0].id}, {"id": specs[0].id}])
    assert [vector.parcels[code].part_count for code in (A, B, C)] == [1, 2, 1]
    assert vector.parcels[B].area_m2 == pytest.approx(200_000)
    ledger = pipeline.load_ledger_data(excel, "台账.xlsx", "Sheet", None)
    result = pipeline.run_check(vector, ledger, 0.10)
    assert result.stats["n_duplicate"] == 3 and result.stats["n_dup_conflict"] == 0
    assert any("只计算了一次" in note for note in result.notes)


def test_load_vectors_rejects_empty_selection(project):
    _, vector_dir, _ = project
    with pytest.raises(ValueError, match="至少选择"):
        pipeline.load_vectors(pipeline.inventory(vector_dir), [])


def test_load_vectors_reports_all_errors(project):
    specs = pipeline.inventory(project[1])
    with pytest.raises(ValueError, match="不存在") as exc:
        pipeline.load_vectors(specs, [{"id": "nope", "name": "x"}, {"id": "nope2", "name": "y"}])
    assert "x" in str(exc.value) and "y" in str(exc.value)


def test_load_vectors_requires_crs(project, tmp_path):
    import os
    folder = tmp_path / "nocrs"
    folder.mkdir()
    # 横坐标 37500000 起：数值像 3 度带第 37 带（带带号）
    gpd.GeoDataFrame({"DKDM": [A]}, geometry=[box(37_500_000, Y0, 37_500_010, Y0 + 10)], crs="EPSG:4525").to_file(folder / "a.shp")
    gpd.GeoDataFrame({"DKDM": [B]}, geometry=[box(500_000, Y0, 500_010, Y0 + 10)], crs="EPSG:4546").to_file(folder / "b.shp")
    os.remove(folder / "a.prj")
    os.remove(folder / "b.prj")
    specs = pipeline.inventory(folder)
    by_name = {spec.file_stem: pipeline.layer_summary(spec) for spec in specs}
    assert by_name["a"]["crs"]["unknown"] and by_name["b"]["crs"]["unknown"]
    assert any("3 度带 第 37 带" in s["label"] for s in by_name["a"]["crs"]["suggestions"])
    assert any("带号" in s["reason"] for s in by_name["b"]["crs"]["suggestions"])      # 不带带号：只能提示要选带号
    with pytest.raises(ValueError, match="手动选择"):
        pipeline.load_vectors(specs, [{"id": specs[0].id}])
    zone37 = next(s for s in by_name["a"]["crs"]["suggestions"] if s["type"] == "zone3" and s.get("prefixed"))
    manual = {k: v for k, v in zone37.items() if k in ("type", "zone", "prefixed")}
    vector = pipeline.load_vectors(specs, [{"id": specs[0].id, "crs": manual}])
    assert vector.layers[0]["crs"].startswith("CGCS2000 3 度带 第 37 带")
    assert vector.layers[0]["crs"].endswith("坐标系是手动指定的。") is False
    bad_choice = {"type": "epsg", "code": "abc"}
    with pytest.raises(ValueError, match="无法识别的坐标系选择"):
        pipeline.load_vectors(specs, [{"id": specs[0].id, "crs": bad_choice}])


def test_filename_code_source(tmp_path):
    folder = tmp_path / "byname"
    folder.mkdir()
    gpd.GeoDataFrame({"DKMC": ["甲"]}, geometry=[box(X0, Y0, X0 + 500, Y0 + 400)], crs="EPSG:4546").to_file(folder / f"初步调查_{A}.shp")
    specs = pipeline.inventory(folder)
    assert specs[0].code_field is None and specs[0].file_code == A
    vector = pipeline.load_vectors(specs, [{"id": specs[0].id, "code_source": "filename"}])
    assert list(vector.parcels) == [A]
    assert vector.layers[0]["code_field"] is None


def test_ledger_mapping_override(project):
    _, _, excel = project
    ledger = pipeline.load_ledger_data(excel, "台账.xlsx", None, {"area": "占地面积", "lon": None, "lat": None})
    assert ledger.mapping["lon"] is None and ledger.mapping["area"] == "占地面积"
    assert all(not row.has_coords for row in ledger.rows)
    assert pipeline.ledger_mapping_text(ledger) == "地块编码列：地块编码，面积列：占地面积"
