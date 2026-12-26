"""矢量数据的发现与读取：shapefile 和 File GDB。

- 在上传后的目录里找 .shp 和 .gdb，逐个图层读出结构信息（LayerSpec），供界面确认；
- 属性表编码：有 .cpg 按它；没有就抽样试 UTF-8，失败用 GB18030；
- 地块编码可以从属性字段取，也可以从文件名里取。
"""

from __future__ import annotations

import re
import unicodedata
import warnings
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pandas as pd
import pyogrio

from app.coding import code_from_name, normalize_code, rank_code_fields, raw_code_text
from app.check import VectorRecord
from app.crs import CrsInfo, CrsKind, classify_user_input
from app.util import jsonable

SAMPLE_ROWS = 5            # 给界面看的前几行
CODE_SCAN_ROWS = 500       # 判断哪一列像地块编码时最多看多少行
COMPANIONS = (".dbf", ".shx", ".prj", ".cpg")
# 几何类型名里带这些词的当反面图层
POLYGON_HINTS = ("polygon", "surface", "curve")
# .cpg 里常见的写法 → 传给驱动的编码；None 表示驱动默认就能处理
CPG_ALIASES = {
    "UTF8": None, "65001": None,
    "936": "GB18030", "GBK": "GB18030", "GB2312": "GB18030", "GB18030": "GB18030", "CP936": "GB18030",
    "1252": "CP1252", "CP1252": "CP1252", "LATIN1": "CP1252", "ISO88591": "CP1252", "ANSI": None,
}
NAME_FIELD_KEYS = ("地块名称", "DKMC", "名称")


@dataclass
class LayerSpec:
    """上传内容里的一个图层。path 是相对工作目录的路径。"""

    path: str
    layer: str | None
    fmt: str
    name: str
    file_stem: str
    abs_path: Path = field(repr=False, default=None)  # type: ignore[assignment]
    geometry_type: str = "Unknown"
    features: int = 0
    crs: CrsInfo = field(default_factory=lambda: CrsInfo(CrsKind.UNKNOWN))
    fields: list[dict] = field(default_factory=list)
    bounds: list[float] | None = None
    sample: list[dict] = field(default_factory=list)
    code_candidates: list[dict] = field(default_factory=list)
    code_field: str | None = None
    file_code: str | None = None
    name_field: str | None = None
    is_polygon: bool = False
    readable: bool = True
    encoding: str | None = None
    warnings: list[str] = field(default_factory=list)

    @property
    def id(self) -> str:
        return f"{self.fmt}:{self.path}" + (f"/{self.layer}" if self.layer else "")

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "path": self.path,
            "layer": self.layer,
            "format": self.fmt,
            "name": self.name,
            "file_stem": self.file_stem,
            "geometry_type": self.geometry_type,
            "features": self.features,
            "crs": {
                "kind": self.crs.kind.value,
                "label": self.crs.label,
                "epsg": self.crs.epsg,
                "detail": self.crs.detail,
                "notes": self.crs.notes(),
                "unknown": self.crs.is_unknown,
            },
            "fields": self.fields,
            "bounds": self.bounds,
            "sample": self.sample,
            "code_candidates": self.code_candidates,
            "code_field": self.code_field,
            "file_code": self.file_code,
            "name_field": self.name_field,
            "is_polygon": self.is_polygon,
            "readable": self.readable,
            "encoding": self.encoding,
            "warnings": self.warnings,
        }


def find_shapefiles(root: Path) -> list[Path]:
    """递归找 .shp，GDB 文件夹里的不算。"""
    found = []
    for path in sorted(root.rglob("*")):
        if path.is_file() and path.suffix.lower() == ".shp" and not _inside_gdb(path, root):
            found.append(path)
    return found


def find_gdbs(root: Path) -> list[Path]:
    """递归找 .gdb 文件夹；嵌套在别的 .gdb 里的不算。"""
    found = []
    for path in sorted(root.rglob("*")):
        if path.is_dir() and path.suffix.lower() == ".gdb" and not _inside_gdb(path.parent, root):
            found.append(path)
    return found


def _inside_gdb(path: Path, root: Path) -> bool:
    return any(parent.suffix.lower() == ".gdb" for parent in path.parents if root in parent.parents or parent == root)


def _sibling(path: Path, suffix: str) -> Path | None:
    target = (path.stem + suffix).lower()
    for candidate in path.parent.iterdir():
        if candidate.is_file() and candidate.name.lower() == target:
            return candidate
    return None


def missing_companions(shp: Path) -> list[str]:
    """shp 缺少的配套文件。没有 .dbf 或 .shx 读不了；没有 .prj 不知道坐标系。"""
    return [suffix for suffix in COMPANIONS if _sibling(shp, suffix) is None]


def sniff_dbf(dbf: Path | None) -> str | None:
    """抽样读 DBF 的文本字段：能按 UTF-8 解码就返回 None，否则返回 GB18030。"""
    if dbf is None:
        return None
    try:
        data = dbf.read_bytes()
    except OSError:
        return None
    if len(data) < 33:
        return None
    n_records = int.from_bytes(data[4:8], "little")
    header_len = int.from_bytes(data[8:10], "little")
    record_len = int.from_bytes(data[10:12], "little")
    if header_len < 33 or record_len == 0 or header_len > len(data):
        return None
    spans: list[tuple[int, int]] = []          # (记录内的起始偏移, 长度)
    offset, position = 32, 1                   # 每条记录第一个字节是删除标记
    while offset + 32 <= header_len and data[offset] != 0x0D:
        length = data[offset + 16]
        if data[offset + 11:offset + 12] == b"C":
            spans.append((position, length))
        position += length
        offset += 32
    chunks: list[bytes] = []
    for index in range(min(n_records, 2000)):
        start = header_len + index * record_len
        if start + record_len > len(data):
            break
        record = data[start:start + record_len]
        chunks.extend(record[begin:begin + length] for begin, length in spans)
    if not chunks:
        return None
    blob = b"".join(chunks)
    if all(byte < 0x80 for byte in blob):
        return None
    try:
        blob.decode("utf-8")
        return None
    except UnicodeDecodeError:
        return "GB18030"


def shapefile_encoding(shp: Path) -> str | None:
    """决定读这个 shp 的属性表时要不要指定编码。返回 None 表示按驱动默认。"""
    cpg = _sibling(shp, ".cpg")
    dbf = _sibling(shp, ".dbf")
    if cpg is not None:
        try:
            key = re.sub(r"[\s\-_]", "", cpg.read_bytes().decode("ascii", errors="ignore")).upper()
        except OSError:
            key = ""
        if key == "ANSI":                      # "ANSI" 没说明是哪种代码页，靠内容判断
            return sniff_dbf(dbf)
        if key in CPG_ALIASES:
            return CPG_ALIASES[key]
    return sniff_dbf(dbf)


def list_gdb_layers(gdb: Path) -> list[tuple[str, str]]:
    """GDB 里的图层 (名称, 几何类型)。"""
    layers = pyogrio.list_layers(str(gdb))
    return [(str(row[0]), str(row[1])) for row in layers]


def _key(name: Any) -> str:
    return re.sub(r"[\s_]+", "", unicodedata.normalize("NFKC", str(name))).upper()


def _looks_like_polygon(geometry_type: str, sample_df: pd.DataFrame) -> bool:
    lowered = (geometry_type or "").lower()
    if any(hint in lowered for hint in POLYGON_HINTS):
        return True
    if sample_df is None or len(sample_df) == 0 or "geometry" not in sample_df.columns:
        return False
    return any(str(g).lower() in ("polygon", "multipolygon") for g in sample_df.geom_type)


def _read_head(path: Path, layer: str | None, encoding: str | None, rows: int) -> pd.DataFrame:
    """读图层的前几行。有的驱动不支持只读前几行（会读全表再截取），它发出的警告不用写进日志。"""
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message=".*does not support open option ROWS.*")
        return pyogrio.read_dataframe(str(path), layer=layer, encoding=encoding, rows=rows, force_2d=True)


def describe_layer(abs_path: Path, rel_path: str, layer: str | None = None) -> LayerSpec:
    """读一个图层的结构信息。读不了时 readable 为 False，原因写在 warnings 里。"""
    is_shp = abs_path.suffix.lower() == ".shp"
    spec = LayerSpec(
        path=rel_path, layer=layer, fmt="Shapefile" if is_shp else "File GDB",
        name=abs_path.stem if is_shp else f"{abs_path.stem}/{layer}",
        file_stem=abs_path.stem,
        abs_path=abs_path,
    )
    # 文件名（GDB 是"文件夹名/图层名"）里可能带 13 位编码
    spec.file_code = code_from_name(spec.name)
    try:
        if is_shp:
            missing = missing_companions(abs_path)
            if missing:
                spec.warnings.append("缺少配套文件：" + "、".join(missing))
            spec.encoding = shapefile_encoding(abs_path)
        info = pyogrio.read_info(str(abs_path), layer=layer, encoding=spec.encoding)
        spec.geometry_type = str(info.get("geometry_type") or "Unknown")
        spec.features = int(info.get("features") or 0)
        spec.crs = classify_user_input(info.get("crs"), source="prj" if is_shp else "gdb")
        fields = info.get("fields")
        dtypes = info.get("dtypes")
        spec.fields = [
            {"name": str(name), "dtype": str(dtype)}
            for name, dtype in zip([] if fields is None else fields, [] if dtypes is None else dtypes)
        ]
        bounds = info.get("total_bounds")
        if bounds is not None and all(pd.notna(v) for v in bounds):
            spec.bounds = [float(v) for v in bounds]

        sample = _read_head(abs_path, layer, spec.encoding, CODE_SCAN_ROWS)
        spec.is_polygon = _looks_like_polygon(spec.geometry_type, sample)
        if "geometry" in sample.columns:
            sample = sample.drop(columns="geometry")
        spec.sample = [{str(k): jsonable(v) for k, v in row.items()} for row in sample.iloc[:SAMPLE_ROWS].to_dict("records")]

        ranked = rank_code_fields({str(col): sample[col].tolist() for col in sample.columns})
        spec.code_candidates = [
            {"field": c.field, "score": c.score, "ratio": round(c.ratio, 4), "sample": c.sample} for c in ranked
        ]
        spec.code_field = ranked[0].field if ranked else None
        for col in sample.columns:
            if _key(col) in NAME_FIELD_KEYS:
                spec.name_field = str(col)
                break
    except Exception as exc:  # noqa: BLE001 —— 任何读取错误都转成给用户看的提示
        spec.readable = False
        spec.warnings.append(f"图层读取失败：{exc}")
    if spec.readable and not spec.is_polygon:
        spec.warnings.append(f"几何类型是 {spec.geometry_type}，不是面图层，默认不参与核对。")
    return spec


def scan_tree(root: Path, rel_root: str = "") -> list[LayerSpec]:
    """扫描一个目录，返回里面全部图层的结构信息。"""
    specs: list[LayerSpec] = []
    for shp in find_shapefiles(root):
        specs.append(describe_layer(shp, _rel(shp, root, rel_root)))
    for gdb in find_gdbs(root):
        try:
            layers = list_gdb_layers(gdb)
        except Exception as exc:  # noqa: BLE001
            specs.append(LayerSpec(path=_rel(gdb, root, rel_root), layer=None, fmt="File GDB", name=gdb.name,
                                   file_stem=gdb.stem, abs_path=gdb, readable=False, warnings=[f"GDB 打开失败：{exc}"]))
            continue
        for name, _ in layers:
            specs.append(describe_layer(gdb, _rel(gdb, root, rel_root), layer=name))
    return specs


def _rel(path: Path, root: Path, rel_root: str) -> str:
    rel = path.relative_to(root).as_posix() if root in path.parents or path == root else path.name
    return f"{rel_root}/{rel}" if rel_root else rel


def read_layer(
    spec: LayerSpec,
    code_source: str = "field",
    code_field: str | None = None,
    crs: CrsInfo | None = None,
) -> tuple[list[VectorRecord], CrsInfo, dict]:
    """按确认好的设置读出图层里的要素。

    code_source 是 "field"（属性字段）或 "filename"（文件名里的 13 位编码）。
    crs 是最终采用的坐标系（自动识别的或用户手动指定的）。
    """
    crs_info = crs or spec.crs
    df = pyogrio.read_dataframe(str(spec.abs_path), layer=spec.layer, encoding=spec.encoding, force_2d=True)
    columns = [str(col) for col in df.columns if col != "geometry"]
    df = df.rename(columns={c: str(c) for c in df.columns})

    if code_source == "filename":
        if not spec.file_code:
            raise ValueError(f"文件名“{spec.file_stem}”里找不到 13 位地块编码")
        codes = [spec.file_code] * len(df)
        raw_codes = [spec.file_code] * len(df)
    else:
        field = code_field or spec.code_field
        if not field:
            raise ValueError("没有指定地块编码字段")
        if field not in columns:
            raise ValueError(f"字段“{field}”在图层里不存在")
        codes = [normalize_code(v) for v in df[field].tolist()]
        raw_codes = [raw_code_text(v) for v in df[field].tolist()]

    names: list[str | None] = [None] * len(df)
    name_field = spec.name_field if spec.name_field in columns else None
    if name_field:
        names = [text.strip() if isinstance(text, str) and text.strip() else None for text in df[name_field].tolist()]

    records: list[VectorRecord] = []
    if len(df):
        geometries = df.geometry.tolist()
        values = {col: df[col].tolist() for col in columns}
        for index in range(len(df)):
            records.append(VectorRecord(
                code=codes[index], raw_code=raw_codes[index], name=names[index], geometry=geometries[index],
                attrs={col: jsonable(values[col][index]) for col in columns},
                fid=index, layer=spec.name,
            ))
    stats = {
        "features": len(df),
        "bad_codes": sum(1 for code in codes if code is None),
    }
    return records, crs_info, stats
