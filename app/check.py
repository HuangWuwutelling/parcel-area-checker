"""面积计算、分块合并、面积比对和经纬度落区。

约定：
- 面积是平面面积（平方米）。投影图层直接算；经纬度图层每个地块按自身中心经度选 3 度带后算。
- 同一编码的多个分块合并成一个地块，面积取各块之和。
- 同一个地块可能在图层里有重复记录，或者在几个图层里各有一份边界：只算一次，取更完整的那份（见 Parcel.add_part）。
- 差异比 = (矢量面积 − Excel 面积) ÷ Excel 面积，绝对值大于阈值为异常。
- 经纬度先换到 EPSG:4490 下判断是否落在地块内，再换到地块的投影坐标系里量到边界的距离。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from itertools import count
from typing import Any, Iterable

import shapely
from shapely.geometry import Point
from shapely.geometry.base import BaseGeometry

from app.coding import prefix4
from app.crs import EPSG_DISPLAY, CrsInfo, projected_key, transformer, unit_area_factor
from app.excel_io import LedgerRow

DEFAULT_THRESHOLD = 0.10
OVERLAP_TOLERANCE_M2 = 1.0      # 分块之间重叠面积超过 1 平方米才提示
MAX_OTHER_CODES = 5             # "落入其他地块"最多列出几个编码
BOUNDARY_TOLERANCE_DEG = 1e-7   # 约 1 厘米：到边界的距离小于它就算区内
MAX_PRECISION_TOLERANCE_DEG = 0.001   # 坐标的取舍误差最多认到约 100 米，再粗的坐标没法判断点在不在地块里
METRES_PER_DEGREE = 111_320.0
SAME_OVERLAP = 0.99             # 两份边界互相覆盖到 99% 就算"边界相同"
VERSION_OVERLAP = 0.5           # 两块地互相都覆盖对方一半以上，才算同一块地的另一份边界
CROSS_OVERLAP = 0.5             # 不同编码的边界互相覆盖到较小那份的一半以上，就算边界重合
CROSS_IDENTICAL = 0.99          # 覆盖到这个程度就是"完全重合"：同一块地编了两个号
MAX_CROSS_CODES = 5             # 一个地块最多列出几个跟它边界重合的其他编码

DISPLAY_KEY = f"EPSG:{EPSG_DISPLAY}"

# 面积比对的状态
ST_OK = "正常"
ST_OVER = "超阈值"
ST_ONLY_VECTOR = "仅矢量有"
ST_ONLY_EXCEL = "仅Excel有"
ST_NO_COMPARE = "无法比较"
ST_BAD_CODE = "编码异常"
ST_BAD_GEOM = "几何异常"        # 矢量里的几何无效或没有几何，没有计算面积
ABNORMAL_STATUSES = (ST_OVER, ST_ONLY_VECTOR, ST_ONLY_EXCEL, ST_NO_COMPARE, ST_BAD_CODE, ST_BAD_GEOM)
UNMATCHED_STATUSES = (ST_ONLY_VECTOR, ST_ONLY_EXCEL)

# 经纬度落区的结果
PT_INSIDE = "区内"
PT_OUTSIDE = "区外"
PT_OTHER = "落入其他地块"
PT_NO_COORD = "无坐标"
PT_BAD_COORD = "坐标异常"
PT_NO_VECTOR = "无矢量边界"
PT_BAD_CODE = "编码异常"
PT_ABNORMAL = (PT_OUTSIDE, PT_OTHER, PT_BAD_COORD)

LON_RANGE = (73.0, 136.0)
LAT_RANGE = (3.0, 54.0)

# 源要素的唯一编号：全局递增，保证"同一个要素里的两块"认得出来
_RECORD_SEQ = count(1)


@dataclass
class VectorRecord:
    """矢量图层里的一个要素。geometry 在图层原始坐标系下。"""

    code: str | None
    raw_code: str
    name: str | None
    geometry: BaseGeometry | None
    attrs: dict = field(default_factory=dict)
    fid: int = -1
    layer: str = ""


@dataclass
class Part:
    """地块的一个分块。"""

    layer: str
    fid: int
    proj_key: str = ""                       # 算面积用的投影坐标系
    area_m2: float | None = None             # None 表示没有几何，或者几何无效没算面积
    was_invalid: bool = False                # 原始几何无效（自相交等），未计算面积
    invalid_reason: str = ""                 # 无效的具体原因，如 Ring Self-intersection[109.27 31.33]
    geom_proj: BaseGeometry | None = None    # 投影坐标系的几何（米）
    geom_display: BaseGeometry | None = None  # EPSG:4490 下的几何
    attrs: dict = field(default_factory=dict)
    source: int = -1                         # 来自图层里的第几个要素（全局唯一），用来认"同一个要素"


@dataclass
class Duplicate:
    """同一编码的另一份边界，没有重复计入（或者反过来，它替换了原来的那份）。"""

    kept: str                # 最终采用的那份所在的图层
    dropped: str             # 没采用的那份所在的图层
    kind: str                # same：边界相同；fuller：采用的是更完整的一份；conflict：位置相同但边界对不上
    overlap: float = 1.0     # 没采用的那份与采用的边界的重合比例（相对采用的那份）
    kept_fid: int = -1       # 采用的那份的要素号
    dropped_fid: int = -1    # 没采用的那份的要素号
    kept_area: float | None = None     # 采用的那份的面积
    dropped_area: float | None = None  # 没采用的那份的面积
    # 两份来自同一个要素（一个多面要素里自己跟自己重叠），不是两条重复记录
    same_feature: bool = False

    @property
    def kind_label(self) -> str:
        return {"same": "边界相同", "fuller": "边界不一致，取更完整的一份", "conflict": "边界不一致"}.get(
            self.kind, self.kind
        )


@dataclass
class Parcel:
    """一个地块：同一编码的全部分块。"""

    code: str | None
    raw_code: str
    name: str | None = None
    parts: list[Part] = field(default_factory=list)
    duplicates: list[Duplicate] = field(default_factory=list)
    cross_duplicates: list[dict] = field(default_factory=list)   # 跟别的编码边界重合的记录
    empty_features: list[tuple[str, int]] = field(default_factory=list)   # 没有几何的要素 (图层, 要素号)
    _union: BaseGeometry | None = None
    _overlap: float | None = None

    @property
    def part_count(self) -> int:
        return len(self.parts)

    @property
    def geometry_invalid(self) -> bool:
        """几何有问题：无效（自相交等），或者根本没有几何。"""
        if not self.parts:
            return True
        return any(p.was_invalid for p in self.parts)

    @property
    def invalid_reason(self) -> str:
        """几何有什么问题，写给用户看。"""
        for part in self.parts:
            if part.was_invalid:
                return part.invalid_reason or "几何无效"
        return "要素没有几何" if not self.parts else ""

    @property
    def area_m2(self) -> float | None:
        # 几何有问题就不给面积：修好的形状算出来的数不是真值，交给用户去改源数据
        if self.geometry_invalid:
            return None
        areas = [p.area_m2 for p in self.parts if p.area_m2 is not None]
        return math.fsum(areas) if areas else None

    @property
    def overlap_m2(self) -> float | None:
        """分块之间重叠的面积；无法判断（分块在不同投影带）或只有一个分块时为 None。"""
        return self._overlap

    @property
    def union_display(self) -> BaseGeometry | None:
        return self._union

    def finalize(self) -> None:
        """合并分块，算显示用的整体几何和重叠面积。"""
        display = [p.geom_display for p in self.parts if p.geom_display is not None and math.isfinite(p.geom_display.area)]
        self._union = shapely.union_all(display) if len(display) > 1 else (display[0] if display else None)
        proj = [p.geom_proj for p in self.parts if p.geom_proj is not None and math.isfinite(p.geom_proj.area)]
        # 先清掉上一次的结论：分块被替换掉之后，块数不够算重叠了，不能留着一个旧值
        self._overlap = None
        if len(proj) > 1 and len({p.proj_key for p in self.parts if p.geom_proj is not None}) == 1:
            self._overlap = math.fsum(p.area for p in proj) - shapely.union_all(proj).area

    @property
    def notes(self) -> list[str]:
        out: list[str] = []
        if self.part_count > 1:
            out.append(f"矢量中该编码有 {self.part_count} 个分块，面积已合并")
        if self._overlap is not None and self._overlap > OVERLAP_TOLERANCE_M2:
            out.append(f"分块之间重叠约 {self._overlap:.2f} 平方米，合并面积可能偏大")
        n_invalid = sum(p.was_invalid for p in self.parts)
        if n_invalid:
            out.append(
                f"矢量里这个地块有 {n_invalid} 个分块的原始几何无效（{self.invalid_reason}），"
                f"未计算面积，请修正源数据后重新核对"
            )
        elif not self.parts:
            out.append("矢量里这个地块没有几何，未计算面积，请修正源数据后重新核对")
        for dup in self.duplicates:
            if dup.same_feature:
                # 同一个要素里的两块互相重叠：不是重复记录，是要素本身画重了
                out.append(
                    f"图层“{dup.kept}”要素 {dup.kept_fid} 里有两块重叠"
                    f"（重合 {dup.overlap:.0%}），已按较大的一块计算，请修正源数据"
                )
            elif dup.kind == "same":
                out.append(
                    f"图层“{dup.kept}”里这个地块有一模一样的重复记录，只计算一次" if dup.kept == dup.dropped
                    else f"地块在图层“{dup.kept}”和“{dup.dropped}”中重复出现（边界相同），只计算一次"
                )
            elif dup.kept == dup.dropped:
                if dup.kind == "fuller":
                    out.append(f"图层“{dup.kept}”里这个地块有两条记录是同一块地的不同版本，已按更完整的那条计算")
                else:
                    out.append(
                        f"图层“{dup.kept}”里这个地块的两条记录位置相同但边界对不上（重合约 {dup.overlap:.0%}），"
                        f"已按靠前的一条计算，请核对"
                    )
            elif dup.kind == "fuller":
                out.append(f"地块在图层“{dup.kept}”和“{dup.dropped}”中都有，“{dup.kept}”的边界更完整，已按它计算")
            else:
                out.append(
                    f"地块在图层“{dup.kept}”和“{dup.dropped}”中都有，但边界不同（重合约 {dup.overlap:.0%}），"
                    f"已按“{dup.kept}”计算，请确认应以哪个图层为准"
                )
        for cross in self.cross_duplicates:
            out.append(
                f"这个地块的边界与地块 {cross['other_code']} 重合 {cross['overlap']:.0%}，"
                f"请确认是不是同一块地编了两个号"
            )
        return out

    def add_part(self, part: Part) -> bool:
        """加入一个分块（同一图层里的另一条记录，或另一个图层里的同一编码），返回是否计入。

        新分块和已有分块基本不相干时，它是这个地块的另一块，累加。
        和已有分块是同一块地的两份边界时只算一次：
        - 边界相同：新分块不计入；
        - 新的把旧的完全包住而且更大：是更完整的版本，换上新的；
        - 其余（旧的更完整，或者两份位置错开对不上）：保留已有的，新分块不计入并记下来。
        """
        shape = part.geom_display
        if shape is None or not math.isfinite(shape.area) or shape.area <= 0:
            self.parts.append(part)
            return True
        related = []
        for existing in self.parts:
            other = existing.geom_display
            if other is None or not math.isfinite(other.area) or other.area <= 0:
                continue
            shared = other.intersection(shape).area
            # 互相覆盖到较大者的一半 → 同一块地的两份边界；
            # 一份几乎完全包住另一份 → 新旧版本。两条都要看：只看前一条的话，
            # "新版边界比旧版大很多"的情况会被当成两块地，面积重复累加。
            if (shared / max(other.area, shape.area) >= VERSION_OVERLAP
                    or shared / other.area >= SAME_OVERLAP
                    or shared / shape.area >= SAME_OVERLAP):
                related.append(existing)
        if not related:
            self.parts.append(part)
            return True
        old = shapely.union_all([p.geom_display for p in related])
        shared = old.intersection(shape).area
        covers_old = shared / old.area
        covers_new = shared / shape.area
        old_area = math.fsum(p.area_m2 or 0.0 for p in related)
        new_area = part.area_m2 or 0.0
        kept_layer, new_layer = related[0].layer, part.layer
        kept_fid, new_fid = related[0].fid, part.fid
        # 同一个要素里的两块（多面要素自己跟自己重叠）不是"重复记录"，是要素本身有问题。
        # 认的是"同一个源要素"，不是要素号：同一个图层被载入两次时要素号会重复
        same_feature = related[0].source == part.source and related[0].source >= 0
        if covers_old >= SAME_OVERLAP and covers_new >= SAME_OVERLAP:
            kind = "same"
        elif covers_new >= SAME_OVERLAP and old_area > new_area + OVERLAP_TOLERANCE_M2:
            kind = "fuller"                                  # 新的只是旧的一部分
        elif covers_old >= SAME_OVERLAP and new_area > old_area + OVERLAP_TOLERANCE_M2:
            replaced = {id(p) for p in related}
            self.parts = [p for p in self.parts if id(p) not in replaced] + [part]
            self.duplicates.append(Duplicate(
                kept=new_layer, dropped=kept_layer, kind="fuller", overlap=covers_old,
                kept_fid=new_fid, dropped_fid=kept_fid,
                kept_area=part.area_m2, dropped_area=old_area, same_feature=same_feature,
            ))
            return True
        else:
            kind = "conflict"
        self.duplicates.append(Duplicate(
            kept=kept_layer, dropped=new_layer, kind=kind, overlap=covers_old,
            kept_fid=kept_fid, dropped_fid=new_fid,
            kept_area=old_area, dropped_area=new_area, same_feature=same_feature,
        ))
        return False

    def append(self, other: "Parcel") -> None:
        """把另一个图层里同一编码的地块并进来（逐块判断是不是同一块地的另一份边界）。"""
        self.name = self.name or other.name
        for part in list(other.parts):          # 先拷一份：同一个地块并入自己时，add_part 会改动 parts
            self.add_part(part)
        self.duplicates.extend(other.duplicates)
        self.empty_features.extend(other.empty_features)
        self.finalize()


def polygons_of(geom: BaseGeometry | None) -> list[BaseGeometry]:
    """递归取出几何里的全部 Polygon。"""
    if geom is None or geom.is_empty:
        return []
    if geom.geom_type == "Polygon":
        return [geom]
    found: list[BaseGeometry] = []
    for part in getattr(geom, "geoms", ()):
        found.extend(polygons_of(part))
    return found


def prepare_geometry(geom: BaseGeometry | None) -> tuple[list[BaseGeometry], bool, str]:
    """去掉 Z、修正无效几何、拆成一个个独立的面。

    一个要素里的多面会拆成多块，这样"分行存放"和"合并成一行"的分块数一致。
    返回 (面的列表, 原几何是否无效, 无效的原因)。

    几何无效时仍然做一次修正，但只是为了后面合并、判重叠、量距离这些运算不崩
    （GEOS 遇到无效几何会抛 TopologyException）。修好的面积不当作结果报出去——
    调用方看到 was_invalid 就把面积留空，交给用户去修源数据。

    坐标里有 NaN/Inf 这种坏值时 GEOS 修不了，会直接抛异常。这种块丢掉就行，
    不能让一个坏要素把整个图层带崩。
    """
    if geom is None or geom.is_empty:
        return [], False, ""
    geom = shapely.force_2d(geom)
    pieces = [geom] if geom.geom_type == "Polygon" else polygons_of(geom)
    output: list[BaseGeometry] = []
    was_invalid = False
    reason = ""
    for piece in pieces:
        if not piece.is_valid:
            was_invalid = True
            if not reason:
                try:
                    reason = str(shapely.is_valid_reason(piece))
                except Exception:  # noqa: BLE001 —— 拿不到原因也不影响后面的判断
                    reason = "几何无效"
            try:
                piece = shapely.make_valid(piece)
            except Exception:  # noqa: BLE001 —— GEOS 修不了的坏几何（NaN/Inf 坐标）就丢掉这一块
                continue
        output.extend(polygons_of(piece))
    return output, was_invalid, reason


def _reproject(geom: BaseGeometry, source_key: str, target_key: str) -> BaseGeometry:
    trans = transformer(source_key, target_key)
    return shapely.transform(geom, lambda x, y: trans.transform(x, y), include_z=False, interleaved=False)


def build_parcels(
    records: Iterable[VectorRecord], info: CrsInfo
) -> tuple[dict[str, Parcel], dict[str, Parcel], dict[str, int]]:
    """把一个图层的要素按地块编码合并。

    返回 (编码合法的地块 {编码: Parcel}, 编码不合法的记录 {原值: Parcel}, 统计)。
    """
    if info.is_unknown or info.crs is None:
        raise ValueError("坐标系没有识别，不能计算面积")
    factor = unit_area_factor(info)
    stats = {"invalid": 0, "empty": 0}
    parcels: dict[str, Parcel] = {}
    bad: dict[str, Parcel] = {}
    for rec in records:
        source = next(_RECORD_SEQ)      # 源要素的唯一编号，用来认"同一个要素里的两块"
        pieces, was_invalid, reason = prepare_geometry(rec.geometry)
        proj_key = info.key
        if pieces and info.is_geographic:
            centre_x = shapely.union_all(pieces).centroid.x
            if not math.isfinite(centre_x):
                pieces = []               # 中心都算不出来（坐标有坏值），当没有几何处理
            else:
                proj_key, _ = projected_key(info, centre_x)
        stats["empty"] += int(not pieces)
        stats["invalid"] += int(was_invalid)
        target = parcels if rec.code else bad
        key = rec.code or rec.raw_code
        parcel = target.get(key)
        if parcel is None:
            parcel = Parcel(code=rec.code, raw_code=rec.raw_code, name=rec.name)
            target[key] = parcel
        elif not parcel.name and rec.name:
            parcel.name = rec.name
        if not pieces:
            # 没有几何的要素：连一个分块都没有，记下来才找得到是哪个要素
            parcel.empty_features.append((rec.layer, rec.fid))
        for geom in pieces:
            part = Part(layer=rec.layer, fid=rec.fid, was_invalid=was_invalid, invalid_reason=reason,
                        attrs=rec.attrs, proj_key=proj_key, source=source)
            part.geom_proj = geom if not info.is_geographic else _reproject(geom, DISPLAY_KEY, proj_key)
            part.geom_display = geom if info.key == DISPLAY_KEY else _reproject(geom, info.key, DISPLAY_KEY)
            part.area_m2 = part.geom_proj.area * factor
            if not math.isfinite(part.area_m2):
                part.area_m2 = None       # 面积算出来是 NaN/Inf，当成没有可用几何
            if was_invalid:
                part.area_m2 = None       # 几何无效：修好的面积不是真值，不报出去
            parcel.add_part(part)
    for parcel in list(parcels.values()) + list(bad.values()):
        parcel.finalize()
    return parcels, bad, stats


def merge_parcels(groups: Iterable[dict[str, Parcel]]) -> dict[str, Parcel]:
    """把多个图层里编码相同的地块并在一起。合法和非法两组分别调用。"""
    merged: dict[str, Parcel] = {}
    for group in groups:
        for code, parcel in group.items():
            if code in merged:
                merged[code].append(parcel)
            else:
                merged[code] = parcel
    return merged


def detect_cross_code_duplicates(parcels: dict[str, Parcel]) -> list[dict]:
    """不同编码、边界却重合的地块：同一块地编了两个号，或者两个地块的边界画串了。

    先用空间索引筛出边界相交的候选对，再算重合比例，不做两两比对。
    重合比例按较小的那份算：重合到一半以上就是有问题。
    """
    items = [(code, parcel) for code, parcel in parcels.items()
             if parcel.union_display is not None and parcel.union_display.area > 0]
    if len(items) < 2:
        return []
    geoms = [parcel.union_display for _, parcel in items]
    tree = shapely.STRtree(geoms)
    found: list[dict] = []
    for index, (code, parcel) in enumerate(items):
        shape = geoms[index]
        for hit in tree.query(shape, predicate="intersects"):
            if hit <= index:                 # 一对只看一次
                continue
            other_code, other = items[hit]
            smaller = min(shape.area, geoms[hit].area)
            if smaller <= 0:
                continue
            shared = shape.intersection(geoms[hit]).area
            ratio = shared / smaller
            if ratio < CROSS_OVERLAP:
                continue
            record = {
                "code": code, "other_code": other_code, "overlap": ratio,
                "identical": ratio >= CROSS_IDENTICAL,
                "area": parcel.area_m2, "other_area": other.area_m2,
                "name": parcel.name, "other_name": other.name,
                "layer": parcel.parts[0].layer if parcel.parts else "",
                "fid": parcel.parts[0].fid if parcel.parts else -1,
                "other_layer": other.parts[0].layer if other.parts else "",
                "other_fid": other.parts[0].fid if other.parts else -1,
            }
            found.append(record)
            for this, that in ((parcel, other_code), (other, code)):
                this.cross_duplicates.append({
                    "other_code": that, "overlap": ratio,
                    "identical": ratio >= CROSS_IDENTICAL,
                })
    return found


def _ratio(vector_area: float, excel_area: float) -> tuple[float, float]:
    diff = vector_area - excel_area
    return diff, diff / excel_area


def compare_areas(
    parcels: dict[str, Parcel],
    bad_parcels: dict[str, Parcel],
    ledger_rows: list[LedgerRow],
    threshold: float = DEFAULT_THRESHOLD,
) -> list[dict]:
    """面积比对：两边编码取并集，Excel 有几行就出几行。阈值是小数（0.10 表示 10%）。"""
    if not 0 <= threshold < 1:
        raise ValueError("阈值应在 0–100% 之间")
    by_code: dict[str, list[LedgerRow]] = {}
    for row in ledger_rows:
        if row.code:
            by_code.setdefault(row.code, []).append(row)
    results: list[dict] = []
    for code in sorted(set(parcels) | set(by_code)):
        parcel = parcels.get(code)
        excel_rows = by_code.get(code, [])
        if parcel is None:
            for row in excel_rows:
                results.append(_area_row(code, code, row.name, row, None, threshold, row.notes))
            continue
        if not excel_rows:
            results.append(_area_row(code, code, parcel.name, None, parcel, threshold, []))
            continue
        for row in excel_rows:
            # 行上的备注全部带上：面积是 0、带了"亩"这种，得让人看见为什么这行没法比
            notes = list(row.notes)
            results.append(_area_row(code, code, row.name or parcel.name, row, parcel, threshold, notes))
    for raw_code, parcel in sorted(bad_parcels.items()):
        notes = ["矢量中地块编码" + ("为空" if not raw_code else "不是 13 位数字")] + parcel.notes
        results.append(_area_row(None, raw_code, parcel.name, None, parcel, threshold, notes))
    # Excel 里编码不合法的行：每行一条，不丢
    for row in ledger_rows:
        if row.code is None:
            results.append(_area_row(None, row.raw_code, row.name, row, None, threshold, list(row.notes)))
    return results


def _duplicate_summary(row: LedgerRow | None, parcel: Parcel | None) -> str:
    """这一行涉及哪些重复：台账里同一个编码有多行、矢量里同一个编码有多份边界、
    要素自己跟自己重叠、或者跟别的编码边界重合。空串表示没有重复。"""
    parts: list[str] = []
    if row is not None and row.dup_count > 1:
        parts.append(f"台账 {row.dup_count} 行")
    if parcel is not None:
        records = sum(1 for d in parcel.duplicates if not d.same_feature)
        self_overlap = sum(1 for d in parcel.duplicates if d.same_feature)
        if records:
            parts.append(f"矢量 {records} 份")
        if self_overlap:
            parts.append(f"要素内重叠 {self_overlap} 处")
        if parcel.cross_duplicates:
            parts.append(f"异码 {len(parcel.cross_duplicates)} 处")
    return "；".join(parts)


def _area_row(
    code: str | None,
    raw_code: str,
    name: str | None,
    row: LedgerRow | None,
    parcel: Parcel | None,
    threshold: float,
    notes: list[str],
) -> dict:
    excel_area = row.area if row else None
    vector_area = parcel.area_m2 if parcel else None
    diff = ratio = None
    if code is None:
        status = ST_BAD_CODE
    elif parcel is not None and parcel.geometry_invalid:
        # 几何有问题，没算面积：这是用户要去改源数据的事，比"仅矢量有"更该先说
        status = ST_BAD_GEOM
        if row is None:
            notes = notes + ["Excel 里没有这个地块的记录"]
    elif row is None:
        status = ST_ONLY_VECTOR
    elif parcel is None:
        status = ST_ONLY_EXCEL
    elif excel_area is None or excel_area <= 0 or vector_area is None:
        status = ST_NO_COMPARE
        if vector_area is None:
            notes = notes + ["矢量面积无法计算（没有有效几何）"]
        if excel_area is None or excel_area <= 0:
            notes = notes + ["台账里这行的面积不是正数，没法参与比较"]
    else:
        diff, ratio = _ratio(vector_area, excel_area)
        status = ST_OVER if abs(ratio) > threshold else ST_OK
    if parcel is not None and code is not None:
        notes = notes + [n for n in parcel.notes if n not in notes]
    duplicate = _duplicate_summary(row, parcel)
    return {
        "code": code,
        "raw_code": raw_code,
        "name": name,
        "excel_row": row.row_no if row else None,
        "excel_area": _round(excel_area),
        "vector_area": _round(vector_area),
        "part_count": parcel.part_count if parcel else 0,
        "diff_area": _round(diff),
        "diff_ratio": ratio,
        "status": status,
        "abnormal": status in ABNORMAL_STATUSES or bool(duplicate),
        "duplicate": duplicate,
        "notes": list(dict.fromkeys(notes)),
    }


def duplicate_report(
    parcels: dict[str, Parcel],
    bad_parcels: dict[str, Parcel],
    ledger_rows: list[LedgerRow],
) -> list[dict]:
    """重复明细：台账里重复的编码、矢量里重复的边界、不同编码却重合的边界。

    一行一条重复。台账侧按编码出一行（列出它出现在哪几行），
    矢量侧按"哪一份边界"出一行，异码侧按"哪一对编码"出一行。
    """
    rows: list[dict] = []
    # --- 台账：同一个编码出现在多行 ---
    by_code: dict[str, list[LedgerRow]] = {}
    for row in ledger_rows:
        if row.code:
            by_code.setdefault(row.code, []).append(row)
    for code, group in sorted(by_code.items()):
        if len(group) < 2:
            continue
        group = sorted(group, key=lambda r: r.row_no)
        areas = " / ".join(f"{r.area:.2f}" for r in group if r.area is not None)
        rows.append({
            "source": "台账",
            "kind": "台账重复",
            "code": code,
            "name": next((r.name for r in group if r.name), None),
            "location": "Excel 第 " + "、".join(str(r.row_no) for r in group) + " 行",
            "area": None,
            "overlap": None,
            "note": f"同一个编码在台账里出现 {len(group)} 行（面积 {areas} ㎡），"
                    f"每行都单独与矢量比对，这块地的比对结论不唯一，请先确认台账哪一行是对的",
        })
    # --- 矢量：同一个编码有多份边界 ---
    for code, parcel in sorted({**parcels, **bad_parcels}.items()):
        for dup in parcel.duplicates:
            if dup.same_feature:
                rows.append({
                    "source": "矢量",
                    "kind": "要素内重叠",
                    "code": code,
                    "name": parcel.name,
                    "location": f"{dup.kept} 要素{dup.kept_fid}",
                    "area": _round(dup.kept_area),
                    "overlap": dup.overlap,
                    "note": f"这个要素里有两块重叠（重合 {dup.overlap:.0%}），"
                            f"已按较大的一块计算（{dup.kept_area or 0:.2f} ㎡），请修正源数据",
                })
                continue
            rows.append({
                "source": "矢量",
                "kind": "同码重复",
                "code": code,
                "name": parcel.name,
                "location": f"{dup.kept} 要素{dup.kept_fid}（采用）／{dup.dropped} 要素{dup.dropped_fid}（未采用）",
                "area": _round(dup.kept_area),
                "overlap": dup.overlap,
                "note": f"同一个编码在矢量里有 {len(parcel.duplicates)} 份边界，{dup.kind_label}"
                        f"（重合 {dup.overlap:.0%}），只计算了一次",
            })
    # --- 异码：不同编码，边界重合 ---
    seen: set[tuple[str, str]] = set()
    for code, parcel in sorted({**parcels, **bad_parcels}.items()):
        for cross in parcel.cross_duplicates:
            key = tuple(sorted((code, cross["other_code"])))
            if key in seen:
                continue
            seen.add(key)
            if cross["identical"]:
                note = (f"地块 {key[0]} 与地块 {key[1]} 的边界几乎完全重合（{cross['overlap']:.0%}），"
                        f"基本可以确定是同一块地编了两个号")
            else:
                note = (f"地块 {key[0]} 与地块 {key[1]} 的边界重合 {cross['overlap']:.0%}，"
                        f"请确认是不是同一块地编了两个号")
            rows.append({
                "source": "矢量",
                "kind": "异码重复",
                "code": key[0],
                "name": parcel.name,
                "location": f"{code} 与 {cross['other_code']}",
                "area": _round(parcel.area_m2),
                "overlap": cross["overlap"],
                "note": note,
            })
    return rows


def part_details(parcels: dict[str, Parcel], bad_parcels: dict[str, Parcel]) -> list[dict]:
    """分块明细：只列有多个分块的地块。"""
    rows: list[dict] = []
    for code, parcel in sorted({**parcels, **bad_parcels}.items()):
        if parcel.part_count < 2:
            continue
        for index, part in enumerate(parcel.parts, start=1):
            notes = ["原始几何无效，未计算面积，请修正源数据"] if part.was_invalid else []
            if part.area_m2 is None and not part.was_invalid:
                notes.append("没有几何")
            rows.append({
                "code": parcel.code,
                "raw_code": parcel.raw_code,
                "name": parcel.name,
                "part_index": index,
                "area": _round(part.area_m2),
                "layer": part.layer,
                "fid": part.fid,
                "proj": part.proj_key,
                "notes": notes,
            })
    return rows


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _distance_m(point: Point, parcel: Parcel, inside: bool) -> float | None:
    """点到地块边界的最近距离（米）。各分块可能在不同投影带，逐块算取最小。"""
    best: float | None = None
    for part in parcel.parts:
        if part.geom_proj is None or not part.proj_key:
            continue
        trans = transformer(DISPLAY_KEY, part.proj_key)
        proj_point = Point(trans.transform(point.x, point.y))
        shape = shapely.boundary(part.geom_proj) if inside else part.geom_proj
        distance = shape.distance(proj_point)
        best = distance if best is None else min(best, distance)
    return best


def _precision_window(row: LedgerRow, point: Point) -> BaseGeometry | None:
    """Excel 里的坐标取舍掉的那个范围（一个以点为中心的小方框，单位度）。坐标写得很精确时返回 None。"""
    lon_tol = min(row.lon_tol, MAX_PRECISION_TOLERANCE_DEG)
    lat_tol = min(row.lat_tol, MAX_PRECISION_TOLERANCE_DEG)
    if lon_tol <= 0 and lat_tol <= 0:
        return None
    return shapely.box(point.x - lon_tol, point.y - lat_tol, point.x + lon_tol, point.y + lat_tol)


def _precision_m(row: LedgerRow) -> float:
    """坐标取舍误差换算成米（取经纬度里较粗的那个）。"""
    return max(
        min(row.lon_tol, MAX_PRECISION_TOLERANCE_DEG) * METRES_PER_DEGREE * math.cos(math.radians(row.lat)),
        min(row.lat_tol, MAX_PRECISION_TOLERANCE_DEG) * METRES_PER_DEGREE,
    )


def check_points(parcels: dict[str, Parcel], ledger_rows: list[LedgerRow]) -> list[dict]:
    """经纬度落区：对 Excel 的每一行判断点是否在本编码的地块内。"""
    codes = list(parcels)
    geometries = [parcel.union_display for parcel in parcels.values()]
    usable = [i for i, geom in enumerate(geometries) if geom is not None]
    tree = shapely.STRtree([geometries[i] for i in usable]) if usable else None
    results: list[dict] = []
    for row in ledger_rows:
        base = {
            "code": row.code, "raw_code": row.raw_code, "name": row.name, "excel_row": row.row_no,
            "lon": row.lon, "lat": row.lat, "distance_m": None, "other_codes": "", "notes": [],
        }
        if row.code is None:
            base.update(status=PT_BAD_CODE, abnormal=True, notes=row.notes)
        elif not _is_number(row.lon) or not _is_number(row.lat):
            base.update(status=PT_NO_COORD, abnormal=False, notes=[n for n in row.notes if "无法识别" in n])
        elif not (LON_RANGE[0] <= row.lon <= LON_RANGE[1] and LAT_RANGE[0] <= row.lat <= LAT_RANGE[1]):
            base.update(status=PT_BAD_COORD, abnormal=True, notes=[n for n in row.notes if "超出正常范围" in n])
        else:
            parcel = parcels.get(row.code)
            point = Point(row.lon, row.lat)
            # 坐标来回转换会有最后一两位的浮点误差，压在边界上的点给 1 厘米级容差，算区内
            near = shapely.buffer(point, BOUNDARY_TOLERANCE_DEG)
            if parcel is None or parcel.union_display is None:
                base.update(status=PT_NO_VECTOR, abnormal=True)
            else:
                inside = parcel.union_display.intersects(near)
                by_precision = False
                if not inside:
                    # Excel 里的坐标只写了几位小数时，点可能只是被取舍到了边界外：在取舍误差以内算区内
                    window = _precision_window(row, point)
                    by_precision = window is not None and parcel.union_display.intersects(window)
                    inside = by_precision
                others: list[str] = []
                if tree is not None:
                    others = [codes[usable[i]] for i in tree.query(near, predicate="intersects") if codes[usable[i]] != row.code]
                distance = _distance_m(point, parcel, inside=inside and not by_precision)
                notes = []
                if parcel.geometry_invalid:
                    # 边界是修好的，落区结果只能当参考
                    notes.append(f"该地块边界无效（{parcel.invalid_reason}），落区结果仅供参考")
                if inside:
                    status = PT_INSIDE
                    if by_precision:
                        notes.append(
                            f"点在边界外约 {distance:.2f} 米，但 Excel 里的经纬度只精确到约 {_precision_m(row):.0f} 米，按坐标精度算区内"
                        )
                    if others:
                        notes.append(f"同时落在地块 {('、'.join(others[:MAX_OTHER_CODES]))} 内")
                elif others:
                    status = PT_OTHER
                    notes.append(f"落入了地块 {('、'.join(others[:MAX_OTHER_CODES]))} 内")
                    if len(others) > MAX_OTHER_CODES:
                        notes.append(f"共落入 {len(others)} 个其他地块")
                else:
                    status = PT_OUTSIDE
                base.update(
                    status=status,
                    abnormal=status in PT_ABNORMAL,
                    distance_m=_round(distance),
                    other_codes="、".join(others[:MAX_OTHER_CODES]),
                    notes=notes,
                )
        results.append(base)
    return results


def summarize(
    area_rows: list[dict], point_rows: list[dict], ledger_rows: list[LedgerRow],
    parcels: dict[str, Parcel], bad_parcels: dict[str, Parcel] | None = None,
) -> dict:
    """给界面和导出用的汇总数字。"""
    bad_parcels = bad_parcels or {}
    area_status = {status: 0 for status in (ST_OK, ST_OVER, ST_ONLY_VECTOR, ST_ONLY_EXCEL, ST_NO_COMPARE,
                                            ST_BAD_CODE, ST_BAD_GEOM)}
    for row in area_rows:
        area_status[row["status"]] += 1
    point_status = {status: 0 for status in (PT_INSIDE, PT_OUTSIDE, PT_OTHER, PT_NO_COORD, PT_BAD_COORD, PT_NO_VECTOR)}
    point_status[PT_BAD_CODE] = 0
    for row in point_rows:
        point_status[row["status"]] += 1
    prefixes = sorted({prefix4(code) for code in parcels if code})
    every = list(parcels.values()) + list(bad_parcels.values())
    dup_codes = {row.code for row in ledger_rows if row.code and row.dup_count > 1}
    dup_rows = {row.row_no for row in ledger_rows if row.code and row.dup_count > 1}
    return {
        "n_ledger_rows": len(ledger_rows),
        "n_parcels": len(parcels),
        "n_matched": sum(1 for row in area_rows if row["excel_row"] is not None and row["code"] in parcels),
        "n_multi_part": sum(1 for parcel in parcels.values() if parcel.part_count > 1),
        "n_overlap": sum(1 for parcel in parcels.values() if (parcel.overlap_m2 or 0) > OVERLAP_TOLERANCE_M2),
        "n_duplicate": sum(1 for parcel in parcels.values() if parcel.duplicates),
        "n_dup_conflict": sum(1 for parcel in parcels.values() if any(d.kind == "conflict" for d in parcel.duplicates)),
        # 重复分三处统计：台账里同一个编码有多行、矢量里同一个编码有多份边界、不同编码却重合
        "n_dup_ledger": len(dup_codes),
        "n_dup_ledger_rows": len(dup_rows),
        "n_dup_vector": sum(1 for parcel in every if any(not d.same_feature for d in parcel.duplicates)),
        "n_dup_self": sum(1 for parcel in every if any(d.same_feature for d in parcel.duplicates)),
        "n_dup_cross": sum(len(parcel.cross_duplicates) for parcel in parcels.values()) // 2,
        "n_dup_rows": sum(1 for row in area_rows if row.get("duplicate")),
        # 几何有问题的要素：编码不合法的那部分也要算进来，那同样是用户要去改的数据
        "n_invalid_features": len({(p.layer, p.fid) for parcel in every for p in parcel.parts if p.was_invalid}),
        "n_empty_features": len({(layer, fid) for parcel in every for layer, fid in parcel.empty_features}),
        "n_geometry_invalid": sum(1 for parcel in parcels.values() if parcel.geometry_invalid),
        "area_status": area_status,
        "point_status": point_status,
        "prefixes": prefixes,
    }


def geometry_problems(
    parcels: dict[str, Parcel], bad_parcels: dict[str, Parcel] | None = None
) -> list[dict]:
    """几何有问题的要素清单：一行一个要素，让用户能回去改源数据。

    编码不合法的那部分也列出来——都是要用户去改的数据。
    """
    rows: list[dict] = []
    for parcel in list(parcels.values()) + list((bad_parcels or {}).values()):
        # 一个要素拆成多个分块时，清单里只出现一行
        grouped: dict[tuple[str, int], list[Part]] = {}
        for part in parcel.parts:
            if part.was_invalid:
                grouped.setdefault((part.layer, part.fid), []).append(part)
        for (layer, fid), parts in grouped.items():
            rows.append({
                "layer": layer,
                "fid": fid,
                "code": parcel.code,
                "raw_code": parcel.raw_code,
                "name": parcel.name,
                "reason": parts[0].invalid_reason or "几何无效",
                "part_count": len(parts),
            })
        for layer, fid in parcel.empty_features:
            rows.append({
                "layer": layer,
                "fid": fid,
                "code": parcel.code,
                "raw_code": parcel.raw_code,
                "name": parcel.name,
                "reason": "要素没有几何",
                "part_count": 0,
            })
    rows.sort(key=lambda row: (row["layer"], row["fid"]))
    return rows


def _round(value: float | None) -> float | None:
    return None if value is None else round(value, 2)
