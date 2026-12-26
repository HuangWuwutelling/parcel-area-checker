"""端到端联调：通过 HTTP 接口，用样例数据把完整流程走一遍，并抽样独立复算。

用法:
    python -I scripts/e2e_samples.py <带令牌的界面地址> <样例目录> <导出文件的存放目录>

这个脚本不导入 app 包，只当自己是使用者：上传文件、调接口、看结果。
抽样复算用的是另一套算法（pyproj 的椭球面积、直接读 GDB 判断点是否在面内），
所以能验证工具算得对不对，而不是自己验证自己。
"""

from __future__ import annotations

import io
import json
import random
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

sys.stdout.reconfigure(errors="replace")

VECTOR_SUFFIXES = {".zip", ".shp", ".dbf", ".shx", ".prj", ".cpg"}
GDB_LAYER = "DKXZ"
SINGLE_CODES = ("1410213920007", "1410213920009", "1410223590023", "1410223990021", "1410252260003", "1410253990051")


def upload(base: str, token: str, path: str, entries: list[tuple[str, Path | bytes]], field: str) -> dict:
    """手拼 multipart/form-data。entries 是 [(相对路径, 文件路径或字节内容)]。"""
    boundary = f"----dkcheck{uuid.uuid4().hex}"
    body = io.BytesIO()
    for index, (relative, source) in enumerate(entries):
        content = source.read_bytes() if isinstance(source, Path) else source
        name = relative.rsplit("/", 1)[-1]
        body.write(f"--{boundary}\r\n".encode())
        body.write(f'Content-Disposition: form-data; name="paths"\r\n\r\n'.encode())
        body.write(relative.encode("utf-8") + b"\r\n")
        body.write(f"--{boundary}\r\n".encode())
        body.write(f'Content-Disposition: form-data; name="{field}"; filename="{name}"\r\n'.encode("utf-8"))
        body.write(b"Content-Type: application/octet-stream\r\n\r\n")
        body.write(content + b"\r\n")
    body.write(f"--{boundary}--\r\n".encode())
    request = urllib.request.Request(
        base + path, data=body.getvalue(), method="POST",
        headers={"X-App-Token": token, "Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    return _send(request)


def _send(request: urllib.request.Request):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=600) as response:
            payload = response.read()
            if "json" in (response.headers.get("content-type") or ""):
                return json.loads(payload)
            return payload
    except urllib.error.HTTPError as exc:
        raise SystemExit(f"接口返回 {exc.code}：{exc.read().decode('utf-8', errors='replace')}") from None


def call(base: str, token: str, path: str, payload=None, method: str = "GET"):
    headers = {"X-App-Token": token}
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(base + path, data=data, method=method, headers=headers)
    return _send(request)


def tree_files(folder: Path, prefix: str = "") -> list[tuple[str, Path]]:
    out = []
    for item in sorted(folder.iterdir()):
        if item.is_file():
            out.append((f"{prefix}{item.name}", item))
        else:
            out += tree_files(item, f"{prefix}{item.name}/")
    return out


class Clock:
    """给每一步计时。"""

    def __init__(self):
        self.last = time.perf_counter()

    def lap(self) -> float:
        now = time.perf_counter()
        seconds = now - self.last
        self.last = now
        return seconds


def show_layers(body: dict) -> None:
    print(f"  服务端找到 {len(body['specs'])} 个图层，解压警告：{body['warnings'] or '无'}")
    for spec in body["specs"]:
        print(f"   - {spec['format']:<10} {spec['name']:<30} 要素 {spec['features']:>6}  面 {str(spec['is_polygon']):<5}"
              f" 编码字段 {spec['code_field']}  坐标系 {spec['crs']['label']}")
        if spec["warnings"]:
            print(f"       提示：{spec['warnings']}")


def main() -> int:
    page_url, samples, out_dir = sys.argv[1].strip(), Path(sys.argv[2]), Path(sys.argv[3])
    base = "http://" + page_url.split("//", 1)[1].split("/", 1)[0]
    token = page_url.split("t=", 1)[1].split("&", 1)[0]
    out_dir.mkdir(parents=True, exist_ok=True)
    clock = Clock()
    failures = 0

    print("== 0. 访问控制 ==")
    try:
        call(base, "wrong-token", "/api/state")
        print("  ! 错误令牌居然通过了")
    except SystemExit as exc:
        print("  错误令牌被拒绝：", str(exc)[:40])

    print("== 1. 上传矢量（6 个 zip + 1 个 shp 文件夹 + 1 个 GDB 文件夹）==")
    call(base, token, "/api/reset", {}, "POST")
    entries = [(z.name, z) for z in sorted(samples.glob("*.zip"))]
    shp_folder = next(p for p in samples.iterdir() if p.is_dir() and not p.suffix)
    entries += [(f"shp/{rel}", path) for rel, path in tree_files(shp_folder) if path.suffix.lower() in VECTOR_SUFFIXES]
    gdb = next(p for p in samples.iterdir() if p.suffix.lower() == ".gdb")
    gdb_files = tree_files(gdb)                       # 相对 GDB 文件夹的路径
    entries += [(f"gdb/{gdb.name}/{rel}", path) for rel, path in gdb_files]
    print(f"  上传 {len(entries)} 个文件")
    body = upload(base, token, "/api/vector/upload", entries, "files")
    show_layers(body)
    print(f"  （扫描图层用了 {clock.lap():.1f} 秒）")
    gdb_specs = [spec for spec in body["specs"] if spec["format"] == "File GDB"]
    if len(gdb_specs) != 1 or gdb_specs[0]["layer"] != GDB_LAYER:
        print("  ! 没有找到 GDB 图层")
        failures += 1

    print("== 2. 载入矢量 ==")
    layers = [{"id": spec["id"], "code_source": "field" if spec["code_field"] else "filename",
               "code_field": spec["code_field"]} for spec in body["specs"] if spec["is_polygon"]]
    vector = call(base, token, "/api/vector/load", {"layers": layers}, "POST")
    print(f"  {vector['n_parcels']} 个地块，{vector['n_multi_part']} 个有分块，{vector['n_duplicate']} 个地块的编码有重复、只计算一次"
          f"（其中 {vector['n_dup_conflict']} 个的几份边界对不上），{vector['n_bad']} 组编码异常"
          f"（载入用了 {clock.lap():.1f} 秒）")
    print(f"  要素 {vector['stats']['features']}，几何无效 {vector['stats']['invalid']}（未计算面积），"
          f"没有几何 {vector['stats']['empty']}，编码前 4 位：{vector['prefixes']}")
    geojson = call(base, token, "/api/vector/geojson")
    if isinstance(geojson, bytes):
        geojson = json.loads(geojson)
    print(f"  地图数据 {len(geojson['features'])} 个要素")

    print("== 3. 上传 Excel ==")
    excel = next(samples.glob("*.xlsx"))
    book = upload(base, token, "/api/excel/upload", [(excel.name, excel)], "file")
    print(f"  工作表：{[(s['name'], s['rows'], s['empty']) for s in book['sheets']]}")
    first = next(s["name"] for s in book["sheets"] if not s["empty"])
    look = call(base, token, "/api/excel/inspect", {"sheet": first}, "POST")
    print(f"  自动识别的列：{ {k: look['guess'][k] for k in ('code', 'area', 'lon', 'lat', 'name')} }")
    print(f"  提示：{look['guess']['notes'] or '无'}")
    ledger = call(base, token, "/api/excel/load", {"sheet": first}, "POST")
    print(f"  {ledger['n_rows']} 行，编码合法 {ledger['n_valid_codes']}，重复编码 {ledger['n_dup_codes']}，"
          f"有坐标 {ledger['n_with_coords']}，有面积 {ledger['n_with_area']}")

    print("== 4. 核对（阈值 10%）==")
    result = call(base, token, "/api/check", {"threshold": 10}, "POST")
    print(f"  面积比对：{result['stats']['area_status']}")
    print(f"  经纬度落区：{result['stats']['point_status']}")
    print(f"  分块明细 {result['n_parts']} 行；重复只算一次的地块 {result['stats']['n_duplicate']}（对不上 {result['stats']['n_dup_conflict']}）"
          f"（核对用了 {clock.lap():.1f} 秒）")
    for note in result["notes"]:
        print(f"  提示：{note}")
    by_code = {row["code"]: row for row in result["area_rows"] if row["code"]}
    points = {row["code"]: row for row in result["point_rows"] if row["code"]}
    print("  6 个单地块 shp 的比对结果（它们在 GDB 里也各有一份，3 份是不同的版本）：")
    for code in SINGLE_CODES:
        row, point = by_code.get(code), points.get(code)
        ratio = f"{row['diff_ratio']:+.4%}" if row and row["diff_ratio"] is not None else "—"
        ok = bool(row) and row["status"] == "正常" and bool(point) and point["status"] == "区内"
        failures += not ok
        parts = f"{row['part_count']} 块" if row else "—"
        print(f"   - {code}  Excel {row['excel_area'] if row else '—':>10}  矢量 {row['vector_area'] if row else '—':>10}（{parts}）"
              f"  {ratio:>9}  {row['status'] if row else '无'}  | 点：{point['status'] if point else '—'}  {'√' if ok else '×'}")
        if row:
            for note in row["notes"]:
                print(f"       备注：{note}")
    print("  面积超阈值的行：")
    for row in (r for r in result["area_rows"] if r["status"] == "超阈值"):
        print(f"   - 第 {row['excel_row']} 行  {row['code']}  {row['name'] or ''}  Excel {row['excel_area']}  矢量 {row['vector_area']}"
              f"  {row['diff_ratio']:+.2%}  {row['part_count']} 块" + (f"  备注：{'；'.join(row['notes'])}" if row["notes"] else ""))
    broken = [r for r in result["area_rows"] if r["status"] == "几何异常"]
    print(f"  几何异常（没算面积）的地块 {len(broken)} 个，前 3 个：")
    for row in broken[:3]:
        print(f"   - {row['code']}  矢量面积 {row['vector_area']}  差异比 {row['diff_ratio']}  备注：{'；'.join(row['notes'])}")
    ok = all(r["vector_area"] is None and r["diff_ratio"] is None for r in broken)
    ok = ok and len(broken) == result["stats"]["n_geometry_invalid"]
    failures += not ok
    print(f"   {'√' if ok else '×'} 这些地块都没有面积")
    print("  落区不在本地块内的行：")
    for row in (r for r in result["point_rows"] if r["status"] in ("区外", "落入其他地块", "坐标异常")):
        print(f"   - 第 {row['excel_row']} 行  {row['code']}  {row['name'] or ''}  {row['status']}  距边界 {row['distance_m']} 米"
              + (f"  其他地块 {row['other_codes']}" if row["other_codes"] else "")
              + (f"  备注：{'；'.join(row['notes'])}" if row["notes"] else ""))

    print("== 5. 导出 ==")
    data = call(base, token, "/api/export?t=" + token)
    target = out_dir / "导出结果.xlsx"
    target.write_bytes(data)
    import openpyxl

    workbook = openpyxl.load_workbook(io.BytesIO(data))
    print(f"  {target.name}（{len(data) / 1024:.0f} KB）")
    for name in workbook.sheetnames:
        print(f"   - {name}：{workbook[name].max_row - 1} 行")
    problems = workbook["几何异常清单"]
    print(f"  几何异常清单 {problems.max_row - 1} 行，前 3 行：")
    for row in problems.iter_rows(min_row=2, max_row=min(4, problems.max_row), values_only=True):
        print(f"   - {row[0]}  要素号 {row[1]}  编码 {row[2]}  {row[4]}  {row[5]} 块")
    ok = problems.max_row - 1 == result["stats"]["n_invalid_features"] + result["stats"]["n_empty_features"]
    failures += not ok
    print(f"   {'√' if ok else '×'} 清单里的行数和统计对得上")

    print("== 6. 抽样独立复算（5 个 GDB 里面积的台账行）==")
    import geopandas as gpd
    import shapely
    from pyproj import Geod

    frame = gpd.read_file(gdb, layer=GDB_LAYER)
    frame["geometry"] = shapely.make_valid(shapely.force_2d(frame.geometry))
    in_gdb = set(frame["DKDM"].astype(str))
    eligible = [code for code in by_code
                if code in in_gdb and by_code[code]["excel_row"] is not None and by_code[code]["vector_area"] is not None]
    random.seed(20261213)
    geod = Geod(ellps="GRS80")
    for code in random.sample(eligible, 5):
        geometry = shapely.union_all(frame.loc[frame["DKDM"].astype(str) == code, "geometry"])
        ellipsoid_area = abs(geod.geometry_area_perimeter(geometry)[0])
        tool_area = by_code[code]["vector_area"]
        relative = (tool_area - ellipsoid_area) / ellipsoid_area
        point = points.get(code)
        mine = "—"
        if point and point["lon"] is not None:
            location = shapely.Point(point["lon"], point["lat"])
            in_own = geometry.buffer(1e-7).covers(location)
            others = frame.loc[frame.geometry.buffer(1e-7).covers(location), "DKDM"].tolist()
            mine = "区内" if in_own else ("落入其他地块" if others else "区外")
        ok_area = abs(relative) < 0.005
        ok_point = bool(point) and mine == point["status"]
        failures += (not ok_area) + (not ok_point)
        print(f"   - {code}  工具 {tool_area:>12.2f} ㎡  椭球面积 {ellipsoid_area:>12.2f} ㎡  相差 {relative:+.4%}  {'√' if ok_area else '×'}"
              f"   | 落区 工具={point['status'] if point else '—'} 复算={mine} {'√' if ok_point else '×'}")

    print("== 7. 散件 GDB（进入 GDB 文件夹全选文件拖进来，外面没有 .gdb 文件夹）==")
    call(base, token, "/api/reset", {}, "POST")
    body = upload(base, token, "/api/vector/upload", gdb_files, "files")
    show_layers(body)
    found = [spec for spec in body["specs"] if spec["format"] == "File GDB" and spec["layer"] == GDB_LAYER and spec["features"] > 0]
    print(f"  {'√ 散件已自动归拢成 GDB 文件夹' if found else '× 没有识别出 GDB'}")
    failures += not found

    print(f"\n结论：{'全部通过' if failures == 0 else f'有 {failures} 处不符合预期'}。导出文件：{target}")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
