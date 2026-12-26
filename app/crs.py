"""坐标系的识别、分类和投影带选择。

样例里实际出现过三种情况，这里都要处理：
- ESRI WKT 的投影坐标系（CGCS2000 3 度带，带带号）；
- 复合坐标系（CGCS2000 经纬度 + 1985 国家高程），整体取 EPSG 是空值，要取平面部分；
- 没有坐标系信息（缺 .prj）。

面积和距离都在"投影坐标系（单位米）"里算：
- 图层本身是米制投影：直接用；
- 图层是经纬度：每个地块按自身中心经度选一个 3 度带（全省数据会跨带）。
"""

from __future__ import annotations

import math
import warnings
from dataclasses import dataclass
from enum import Enum
from functools import lru_cache

from pyproj import CRS, Transformer
from pyproj.exceptions import CRSError

EPSG_CGCS2000_GEO = 4490
# 地图显示和经纬度判断统一用的经纬度坐标系（CGCS2000，与 WGS84 在本工具的精度下等同）
EPSG_DISPLAY = EPSG_CGCS2000_GEO
# CGCS2000 3 度带：带号 25–45 对应中央经线 75°–135°
ZONE3_MIN, ZONE3_MAX = 25, 45
ZONE3_CM_EPSG_BASE = 4509     # EPSG = 4509 + 带号（中央经线 3°×带号，横坐标不带带号）
ZONE3_PREFIX_EPSG_BASE = 4488  # EPSG = 4488 + 带号（横坐标带带号）
# CGCS2000 6 度带：带号 13–23 对应中央经线 75°–135°
ZONE6_MIN, ZONE6_MAX = 13, 23
ZONE6_CM_EPSG_BASE = 4489      # EPSG = 4489 + 带号
ZONE6_PREFIX_EPSG_BASE = 4478  # EPSG = 4478 + 带号


class CrsKind(str, Enum):
    CGCS2000_GEO = "cgcs2000_geo"    # CGCS2000 经纬度
    CGCS2000_PROJ = "cgcs2000_proj"  # CGCS2000 投影（高斯克吕格等）
    WGS84_GEO = "wgs84_geo"          # WGS84 经纬度，与 CGCS2000 基本一致
    GEOGRAPHIC = "geographic"        # 其他地理坐标系
    PROJECTED = "projected"          # 其他投影坐标系
    UNKNOWN = "unknown"              # 无法识别


KIND_LABELS = {
    CrsKind.CGCS2000_GEO: "CGCS2000 经纬度",
    CrsKind.CGCS2000_PROJ: "CGCS2000 投影",
    CrsKind.WGS84_GEO: "WGS84 经纬度",
    CrsKind.GEOGRAPHIC: "其他地理坐标系",
    CrsKind.PROJECTED: "其他投影坐标系",
    CrsKind.UNKNOWN: "无法识别坐标系",
}

GEOGRAPHIC_KINDS = (CrsKind.CGCS2000_GEO, CrsKind.WGS84_GEO, CrsKind.GEOGRAPHIC)
PROJECTED_KINDS = (CrsKind.CGCS2000_PROJ, CrsKind.PROJECTED)


@dataclass
class CrsInfo:
    """一个图层的坐标系识别结果。"""

    kind: CrsKind
    crs: CRS | None = None     # 水平坐标系（复合坐标系已取平面部分）
    source: str = "none"       # prj / gdb / manual / none
    epsg: int | None = None

    @property
    def is_geographic(self) -> bool:
        return self.kind in GEOGRAPHIC_KINDS

    @property
    def is_unknown(self) -> bool:
        return self.kind == CrsKind.UNKNOWN

    @property
    def unit_is_metre(self) -> bool:
        """投影坐标系的平面单位是不是米。"""
        if self.crs is None or not self.is_projected:
            return False
        axes = self.crs.axis_info[:2]
        return len(axes) == 2 and all(
            abs(ax.unit_conversion_factor - 1.0) < 1e-12 for ax in axes
        ) and all("metre" in ax.unit_name.lower() or "meter" in ax.unit_name.lower() for ax in axes)

    @property
    def is_projected(self) -> bool:
        return self.kind in PROJECTED_KINDS

    @property
    def key(self) -> str:
        """给缓存和接口用的标识：有 EPSG 码用 EPSG:xxxx，否则用 WKT。"""
        if self.crs is None:
            return ""
        return f"EPSG:{self.epsg}" if self.epsg else self.crs.to_wkt()

    @property
    def label(self) -> str:
        """给用户看的名称。CGCS2000 投影会写明是几度带、第几带。"""
        if self.crs is None:
            return KIND_LABELS[self.kind]
        epsg = f"（EPSG:{self.epsg}）" if self.epsg else ""
        if self.kind == CrsKind.CGCS2000_PROJ:
            return f"CGCS2000 {describe_projection(self.crs)}{epsg}"
        return f"{KIND_LABELS[self.kind]}{epsg}"

    @property
    def detail(self) -> str:
        """坐标系自己的名字，给用户核对用。"""
        return self.crs.name if self.crs is not None else ""

    def notes(self) -> list[str]:
        """需要提示用户的情况。"""
        notes: list[str] = []
        if self.kind == CrsKind.UNKNOWN:
            notes.append("没有识别到坐标系，请手动选择，否则无法算面积和在地图上定位。")
        elif self.kind == CrsKind.WGS84_GEO:
            notes.append("坐标系是 WGS84 经纬度，与 CGCS2000 差异在厘米级，按 CGCS2000 处理。")
        elif self.kind == CrsKind.GEOGRAPHIC:
            notes.append(f"坐标系不是 CGCS2000（{self.detail}），地块在影像上的位置可能有几十米偏差。")
        elif self.kind == CrsKind.PROJECTED and not self.unit_is_metre:
            notes.append("投影坐标系的单位不是米，面积会换算成平方米。")
        elif self.kind == CrsKind.PROJECTED:
            notes.append(f"坐标系不是 CGCS2000（{self.detail}），地块在影像上的位置可能有偏差。")
        if self.source == "manual":
            notes.append("坐标系是手动指定的。")
        return notes


def describe_projection(crs: CRS) -> str:
    """高斯投影的带号说明，例如"3 度带 第 37 带（中央经线 111°，横坐标带带号）"。

    带号从横坐标的带号前缀反推（x_0 = 带号 × 1000000 + 500000），
    不用 x_0 ÷ 1000000 再四舍五入：那样奇数带会进位到下一个带（39 带会被说成 40 带）。
    """
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        params = crs.to_dict()
    lon0, x0 = params.get("lon_0"), params.get("x_0")
    if params.get("proj") != "tmerc" or lon0 is None:
        return f"投影（{crs.name}）"
    lon0 = float(lon0)
    # EPSG 命名里 3 度带写着 "3-degree"，6 度带不写（只有 "Gauss-Kruger"）
    span = 3 if "3-degree" in (crs.name or "").lower() else 6
    kind = "3 度带" if span == 3 else "6 度带"
    if x0 and float(x0) >= 1_000_000:
        zone = int((float(x0) - 500_000) // 1_000_000)
        return f"{kind} 第 {zone} 带（中央经线 {lon0:g}°，横坐标带带号）"
    zone = int(lon0 // 3) if span == 3 else int((lon0 + 3) // 6)
    return f"{kind} 第 {zone} 带（中央经线 {lon0:g}°）"


def horizontal_crs(crs: CRS) -> CRS:
    """复合坐标系取平面部分，其他原样返回。"""
    if crs.is_compound:
        for sub in crs.sub_crs_list:
            if not sub.is_vertical:
                return sub
    return crs


def _is_cgcs2000(crs: CRS) -> bool:
    text = " ".join(filter(None, [crs.name, crs.datum.name if crs.datum else ""])).lower()
    return "cgcs" in text or ("2000" in text and "china" in text)


def _is_wgs84(crs: CRS) -> bool:
    text = " ".join(filter(None, [crs.name, crs.datum.name if crs.datum else ""])).lower()
    return "wgs" in text and "84" in text or "world geodetic system 1984" in text


def classify(crs: CRS | None, source: str = "auto") -> CrsInfo:
    """把任意坐标系归类，返回 CrsInfo。"""
    if crs is None:
        return CrsInfo(CrsKind.UNKNOWN, source=source)
    crs = horizontal_crs(crs)
    try:
        epsg = crs.to_epsg()
    except (CRSError, ValueError):
        epsg = None
    if crs.is_geographic:
        if _is_cgcs2000(crs):
            kind = CrsKind.CGCS2000_GEO
        elif _is_wgs84(crs):
            kind = CrsKind.WGS84_GEO
        else:
            kind = CrsKind.GEOGRAPHIC
    else:
        kind = CrsKind.CGCS2000_PROJ if _is_cgcs2000(crs) else CrsKind.PROJECTED
    return CrsInfo(kind, crs=crs, source=source, epsg=epsg)


def classify_user_input(raw: str | None, source: str = "auto") -> CrsInfo:
    """从 pyogrio 给的坐标系字符串（EPSG:xxxx 或 WKT）识别；解析失败按无法识别处理。"""
    if not raw:
        return CrsInfo(CrsKind.UNKNOWN, source=source)
    try:
        return classify(CRS.from_user_input(raw), source=source)
    except (CRSError, ValueError):
        return CrsInfo(CrsKind.UNKNOWN, source=source)


def zone3_number(lon: float) -> int:
    """3 度带带号：中央经线 = 3 × 带号。"""
    return int(math.floor(lon / 3.0 + 0.5))


@lru_cache(maxsize=256)
def _zone3_crs(source_key: str, zone: int) -> CRS:
    """经纬度数据算面积用的 3 度带高斯投影（单位米）。

    CGCS2000 用标准 EPSG 码；其他基准沿用源坐标系的椭球，只换成高斯投影。
    """
    source = CRS.from_user_input(source_key)
    if _is_cgcs2000(source) and ZONE3_MIN <= zone <= ZONE3_MAX:
        return CRS.from_epsg(ZONE3_CM_EPSG_BASE + zone)
    params: dict = {"proj": "tmerc", "lat_0": 0, "lon_0": 3 * zone, "k_0": 1,
                    "x_0": 500000, "y_0": 0, "units": "m"}
    if source.ellipsoid is not None:
        params["a"] = source.ellipsoid.semi_major_metre
        params["rf"] = source.ellipsoid.inverse_flattening
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        towgs84 = source.to_dict().get("towgs84")
    if towgs84:
        params["towgs84"] = towgs84
    return CRS.from_dict(params)


@lru_cache(maxsize=512)
def _transformer(source_key: str, target_key: str) -> Transformer:
    return Transformer.from_crs(CRS.from_user_input(source_key), CRS.from_user_input(target_key), always_xy=True)


def transformer(source_key: str, target_key: str) -> Transformer:
    """坐标转换器（x, y 顺序），带缓存。key 用 CrsInfo.key 或 EPSG:xxxx。"""
    return _transformer(source_key, target_key)


@lru_cache(maxsize=64)
def crs_key(crs: CRS) -> str:
    """把 CRS 对象变成稳定的标识键。"""
    epsg = crs.to_epsg()
    return f"EPSG:{epsg}" if epsg else crs.to_wkt()


def projected_key(info: CrsInfo, lon: float | None) -> tuple[str, str]:
    """算面积和量距离用的投影坐标系。返回 (标识键, 说明)。

    图层本身是投影：用图层自己的坐标系（单位不是米时由调用方按轴单位换算面积）。
    经纬度图层：按中心经度选 3 度带。
    """
    if info.is_projected:
        return info.key, info.detail
    if lon is None:
        raise ValueError("经纬度图层需要提供中心经度才能选投影带")
    zone = zone3_number(lon)
    return crs_key(_zone3_crs(info.key, zone)), f"CGCS2000 3 度带 第 {zone} 带（按地块位置自动选择）"


def unit_area_factor(info: CrsInfo) -> float:
    """图层投影单位的平方换算到平方米的系数（米制或经纬度图层为 1）。"""
    if info.crs is None or not info.is_projected or info.unit_is_metre:
        return 1.0
    axes = info.crs.axis_info[:2]
    if len(axes) == 2:
        return axes[0].unit_conversion_factor * axes[1].unit_conversion_factor
    return 1.0


def resolve_manual(choice: dict) -> CRS:
    """把手选的坐标系（接口传来的字典）变成 CRS。"""
    kind = choice.get("type")
    try:
        if kind == "epsg":
            return CRS.from_epsg(int(choice["code"]))
        if kind == "cgcs2000_geo":
            return CRS.from_epsg(EPSG_CGCS2000_GEO)
        if kind == "zone3":
            zone = int(choice["zone"])
            if not ZONE3_MIN <= zone <= ZONE3_MAX:
                raise ValueError(f"3 度带带号应在 {ZONE3_MIN}–{ZONE3_MAX} 之间")
            base = ZONE3_PREFIX_EPSG_BASE if choice.get("prefixed", True) else ZONE3_CM_EPSG_BASE
            return CRS.from_epsg(base + zone)
        if kind == "zone6":
            zone = int(choice["zone"])
            if not ZONE6_MIN <= zone <= ZONE6_MAX:
                raise ValueError(f"6 度带带号应在 {ZONE6_MIN}–{ZONE6_MAX} 之间")
            base = ZONE6_PREFIX_EPSG_BASE if choice.get("prefixed", True) else ZONE6_CM_EPSG_BASE
            return CRS.from_epsg(base + zone)
        if kind == "text":
            return CRS.from_user_input(str(choice["text"]).strip())
    except (KeyError, TypeError, ValueError, CRSError) as exc:
        # CRSError 不是 ValueError 的子类，不接住的话会变成"程序内部错误"，用户看不懂
        raise ValueError(f"无法识别的坐标系选择：{choice!r}（{exc}）") from exc
    raise ValueError(f"无法识别的坐标系选择：{choice!r}")


def manual_presets() -> list[dict]:
    """界面上"手动选择坐标系"的选项。need_zone 为真时要再填带号。"""
    return [
        {"type": "cgcs2000_geo", "label": "CGCS2000 经纬度", "need_zone": False},
        {"type": "zone3", "prefixed": True, "label": "CGCS2000 3 度带（横坐标带带号）", "need_zone": True,
         "zone_min": ZONE3_MIN, "zone_max": ZONE3_MAX},
        {"type": "zone3", "prefixed": False, "label": "CGCS2000 3 度带（横坐标从 500000 起）", "need_zone": True,
         "zone_min": ZONE3_MIN, "zone_max": ZONE3_MAX},
        {"type": "zone6", "prefixed": True, "label": "CGCS2000 6 度带（横坐标带带号）", "need_zone": True,
         "zone_min": ZONE6_MIN, "zone_max": ZONE6_MAX},
        {"type": "epsg", "label": "其他坐标系（填 EPSG 码）", "need_zone": False},
    ]


def suggest_manual_choices(minx: float, miny: float, maxx: float, maxy: float) -> list[dict]:
    """缺坐标系时按坐标数值范围给出建议，每项都是可以直接交给 resolve_manual 的选择。"""
    values = (minx, miny, maxx, maxy)
    if not all(math.isfinite(v) for v in values) or maxx < minx or maxy < miny:
        return []
    suggestions: list[dict] = []
    if -180 <= minx and maxx <= 180 and -90 <= miny and maxy <= 90:
        suggestions.append({"type": "cgcs2000_geo", "label": "CGCS2000 经纬度",
                            "reason": "坐标数值范围像经纬度（单位：度）"})
        return suggestions
    if 13_000_000 < minx and maxx < 60_000_000:
        zone_lo, zone_hi = int(minx // 1_000_000), int(maxx // 1_000_000)
        if zone_lo == zone_hi:
            zone = zone_lo
            reason = f"横坐标数值像带带号的高斯投影（带号 {zone}）"
            if ZONE3_MIN <= zone <= ZONE3_MAX:
                suggestions.append({"type": "zone3", "zone": zone, "prefixed": True,
                                    "label": f"CGCS2000 3 度带 第 {zone} 带", "reason": reason})
            if ZONE6_MIN <= zone <= ZONE6_MAX:
                suggestions.append({"type": "zone6", "zone": zone, "prefixed": True,
                                    "label": f"CGCS2000 6 度带 第 {zone} 带", "reason": reason})
            return suggestions
        return [{"type": None, "label": "跨了多个投影带，请手动选择",
                 "reason": "横坐标跨越多个带号，无法给出唯一建议"}]
    if 100_000 < minx and maxx < 900_000:
        suggestions.append({"type": None, "label": "请选择带号",
                            "reason": "横坐标数值像不带带号的高斯投影（从 500000 左右起），带号需要手动选择"})
    return suggestions
