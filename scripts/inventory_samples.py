"""盘点样例数据：只读地列出矢量图层、字段、坐标系和 Excel 表头。

用法:
    python -I scripts/inventory_samples.py <样例目录>

zip 会解压到系统临时目录下新建的空目录里，不改动样例目录本身。
"""
import sys
import warnings
import tempfile
import zipfile
import shutil
from pathlib import Path

warnings.filterwarnings("ignore")
sys.stdout.reconfigure(errors="replace")

ONLY = set((sys.argv[2] if len(sys.argv) > 2 else "all").split(","))


def want(kind):
    return "all" in ONLY or kind in ONLY

import pandas as pd
import numpy as np
import pyogrio
import pyproj

pd.set_option("display.width", 250)
pd.set_option("display.max_columns", 60)
pd.set_option("display.max_colwidth", 40)


def line(title=""):
    print()
    print("=" * 100)
    if title:
        print(title)
        print("=" * 100)


def fix_zip_name(info):
    """zip 内未标记 UTF-8 的文件名按 cp437 解出，Windows 下实际多为 GBK。"""
    name = info.filename
    if info.flag_bits & 0x800:
        return name
    try:
        return name.encode("cp437").decode("gbk")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return name


def safe_extract(zip_path, dest):
    dest = dest.resolve()
    with zipfile.ZipFile(zip_path) as zf:
        for info in zf.infolist():
            name = fix_zip_name(info)
            target = (dest / name).resolve()
            if dest != target and dest not in target.parents:
                print(f"  [跳过越界路径] {name}")
                continue
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info) as src, open(target, "wb") as dst:
                shutil.copyfileobj(src, dst)


def crs_of(path, layer=None):
    """read_info 返回的 crs 可能是 "EPSG:xxxx" 简写或 WKT，统一交给 from_user_input。"""
    info = pyogrio.read_info(path, layer=layer)
    raw = info.get("crs")
    return info, (pyproj.CRS.from_user_input(raw) if raw else None)


def describe_crs(crs):
    if not crs:
        return "（无）"
    out = [f"name={crs.name!r}", f"epsg={crs.to_epsg()}", f"地理={'是' if crs.is_geographic else '否'}"]
    if not crs.is_geographic:
        for key in ("lat_0", "lon_0", "k_0", "x_0", "y_0"):
            out.append(f"{key}={crs.to_dict().get(key)}")
    datum = crs.datum
    out.append(f"datum={datum.name if datum else None}")
    ellps = crs.ellipsoid
    if ellps:
        out.append(f"semi_major={ellps.semi_major_metre:.3f} inv_flattening={ellps.inverse_flattening:.6f}")
    return "  ".join(out)


def show_dataframe(df, max_rows=4):
    print(f"  行数={len(df)}  列数={len(df.columns)}")
    if len(df.columns):
        print("  列与类型: " + ", ".join(f"{c}({df[c].dtype})" for c in df.columns))
    if "geometry" in df.columns and len(df):
        b = df.total_bounds
        print(f"  范围: xmin={b[0]:.6f} ymin={b[1]:.6f} xmax={b[2]:.6f} ymax={b[3]:.6f}")
    with pd.option_context("display.max_rows", max_rows):
        print(df.drop(columns="geometry", errors="ignore").head(max_rows).to_string())


def guess_code_values(series):
    """统计一列里像 13 位数字的值的占比。"""
    if len(series) == 0:
        return 0.0, 0
    import re

    hits = sum(bool(re.fullmatch(r"\d{13}", str(v).strip())) for v in series)
    return hits / len(series), hits


def inspect_shapefile(shp, rel):
    line(f"[shp] {rel}")
    stem = shp.with_suffix("")
    for ext in (".dbf", ".shx", ".prj", ".cpg"):
        p = stem.with_suffix(ext)
        print(f"  配套 {ext}: {'有' if p.exists() else '缺'}", end="")
        if ext in (".cpg", ".prj") and p.exists():
            print(f"  内容={p.read_bytes()[:600]!r}")
        else:
            print()
    try:
        info, crs = crs_of(shp)
    except Exception as e:  # noqa: BLE001
        print(f"  read_info 失败: {e!r}")
        return
    print(f"  图层名={info['layer_name']}  几何类型={info['geometry_type']}  要素数={info['features']}")
    print(f"  crs原始值={info.get('crs')!r}")
    print("  坐标系:", describe_crs(crs))
    for enc in (None, "GB18030"):
        try:
            df = pyogrio.read_dataframe(shp, encoding=enc) if enc else pyogrio.read_dataframe(shp)
        except Exception as e:  # noqa: BLE001
            print(f"  读取失败(encoding={enc}): {e!r}")
            continue
        print(f"  --- 按 encoding={enc or '驱动默认'} 读取 ---")
        show_dataframe(df)
        for col in df.columns:
            if col != "geometry":
                ratio, hits = guess_code_values(df[col])
                if hits:
                    print(f"    列 {col!r}: 13 位数字占比 {ratio:.0%}  唯一值数={df[col].nunique()}")


def inspect_gdb(gdb, rel):
    line(f"[gdb] {rel}")
    try:
        layers = pyogrio.list_layers(gdb)
    except Exception as e:  # noqa: BLE001
        print(f"  list_layers 失败: {e!r}")
        return
    for r in np.asarray(pyogrio.list_layers(gdb)).reshape(-1, 2):
        name, geom = str(r[0]), str(r[1])
        try:
            info, crs = crs_of(gdb, layer=name)
        except Exception as e:  # noqa: BLE001
            print(f"  图层 {name!r} read_info 失败: {e!r}")
            continue
        print(f"  图层={name!r} 几何类型={info['geometry_type']} 要素数={info['features']}")
        print(f"    crs原始值={info.get('crs')!r}")
        print("    坐标系:", describe_crs(crs))
        print("    字段:", ", ".join(info["fields"]))
        if not geom or str(geom).lower() == "none":
            continue
        try:
            df = pyogrio.read_dataframe(gdb, layer=name)
        except Exception as e:  # noqa: BLE001
            print(f"    read_dataframe 失败: {e!r}")
            continue
        show_dataframe(df, max_rows=3)
        for col in df.columns:
            ratio, hits = guess_code_values(df[col])
            if hits:
                print(f"    列 {col!r}: 13 位数字占比 {ratio:.0%}  唯一值数={df[col].nunique()}")
                codes = {str(v).strip() for v in df[col] if len(str(v).strip()) == 13 and str(v).strip().isdigit()}
                excel_codes = globals().get("EXCEL_CODES")
                if excel_codes is not None:
                    print(f"      与 Excel 地块编码的交集数={len(codes & excel_codes)}")
        gtypes = df.geometry.geom_type.value_counts().to_dict() if len(df) else {}
        print("    几何类型分布:", gtypes)
        if len(df):
            print(f"    无效几何数={int((~df.geometry.is_valid).sum())}  含Z={bool(df.geometry.has_z.any())}")


def inspect_excel(path, rel):
    line(f"[excel] {rel}")
    if path.suffix.lower() in (".xlsx", ".xls"):
        book = pd.ExcelFile(path)
        for sheet in book.sheet_names:
            df = pd.read_excel(path, sheet_name=sheet, dtype=object)
            print(f"  sheet={sheet!r}")
            show_dataframe(df, max_rows=6)
            for col in df.columns:
                ratio, hits = guess_code_values(df[col])
                if hits:
                    print(f"    列 {col!r}: 13 位数字占比 {ratio:.0%}  唯一值数={df[col].nunique()}")
                    if ratio >= 0.9:
                        globals()["EXCEL_CODES"] = {str(v).strip() for v in df[col]}
                        print(f"      前4位分布={df[col].map(lambda v: str(v).strip()[:4]).value_counts().to_dict()}")
            print("    空值数:", {c: int(df[c].isna().sum()) for c in df.columns})
            for col in df.columns:
                nums = pd.to_numeric(df[col], errors="coerce")
                if nums.notna().sum() >= len(df) * 0.9 and col != "地块编码":
                    print(f"    列 {col!r} 数值范围: min={nums.min()} max={nums.max()}")
            print("    面积列非正数个数:", {c: int((pd.to_numeric(df[c], errors="coerce") <= 0).sum()) for c in df.columns if "面积" in str(c)})
    else:
        for enc in ("utf-8-sig", "gb18030"):
            try:
                df = pd.read_csv(path, dtype=object, encoding=enc)
                break
            except UnicodeDecodeError:
                continue
        print(f"  csv encoding={enc}")
        show_dataframe(df, max_rows=6)


def scan_tree(root, base, kinds=("gdb", "shp")):
    for p in sorted(root.rglob("*")):
        if p.is_dir() and p.suffix.lower() == ".gdb" and "gdb" in kinds:
            inspect_gdb(p, p.relative_to(base))
        elif p.is_file() and p.suffix.lower() == ".shp" and "shp" in kinds:
            inspect_shapefile(p, p.relative_to(base))


def main():
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    base = Path(sys.argv[1]).resolve()
    line(f"样例目录: {base}")
    print("pyogrio", pyogrio.__version__, " GDAL", pyogrio.__gdal_version_string__, " pyproj", pyproj.__version__, " pandas", pd.__version__)
    drivers = pyogrio.list_drivers()
    print("OpenFileGDB 驱动:", drivers.get("OpenFileGDB"), "  ESRI Shapefile:", drivers.get("ESRI Shapefile"))

    files = sorted(p for p in base.rglob("*") if p.is_file())
    print(f"文件总数 {len(files)}")
    tmp = Path(tempfile.mkdtemp(prefix="dkcheck_inventory_"))
    print(f"zip 解压到临时目录: {tmp}")

    zips = [p for p in files if p.suffix.lower() == ".zip"]
    sheets = [p for p in files if p.suffix.lower() in (".xlsx", ".xls", ".csv")]

    for z in zips:
        if not want("zip"):
            break
        line(f"[zip] {z.relative_to(base)}")
        dest = tmp / z.stem
        dest.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(z) as zf:
            for info in zf.infolist():
                print(f"  原始名={info.filename!r}  还原名={fix_zip_name(info)!r}  大小={info.file_size}  utf8标志={bool(info.flag_bits & 0x800)}")
        safe_extract(z, dest)
        scan_tree(dest, dest)

    if want("excel"):
        for s in sheets:
            inspect_excel(s, s.relative_to(base))
    if want("shp") or want("gdb"):
        scan_tree(base, base, kinds=tuple(k for k in ("gdb", "shp") if want(k)))

    shutil.rmtree(tmp, ignore_errors=True)
    print("\n临时目录已清理:", not tmp.exists())


if __name__ == "__main__":
    main()
