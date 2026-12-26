"""把各个模块串起来：从上传目录到核对结果。服务端接口和无界面的测试都调用这里。"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import shapely

from app import vector_io
from app.check import (
    Parcel,
    build_parcels,
    check_points,
    compare_areas,
    detect_cross_code_duplicates,
    duplicate_report,
    geometry_problems,
    merge_parcels,
    part_details,
    summarize,
)
from app.crs import CrsInfo, classify, resolve_manual, suggest_manual_choices
from app.excel_io import ColumnGuess, LedgerRow, load_ledger
from app.vector_io import LayerSpec

GEOJSON_TOLERANCE_DEG = 5e-6    # 地图显示用的几何做显示级简化（约 0.5 米）
GEOJSON_PRECISION = 6           # 经纬度保留 6 位小数（约 0.1 米）
LEDGER_ROLES = ("code", "area", "lon", "lat", "name")


@dataclass
class VectorData:
    """全部选中的矢量图层读进来、按编码合并之后的结果。"""

    parcels: dict[str, Parcel]
    bad_parcels: dict[str, Parcel]
    layers: list[dict] = field(default_factory=list)
    stats: dict = field(default_factory=dict)
    _geojson: str | None = field(default=None, repr=False)

    def geojson(self) -> str:
        """地图显示用的 GeoJSON（EPSG:4490），按需生成并缓存。"""
        if self._geojson is None:
            features = [_feature(code, parcel, code) for code, parcel in self.parcels.items()]
            features += [_feature(f"raw:{raw}", parcel, None) for raw, parcel in self.bad_parcels.items()]
            self._geojson = '{"type":"FeatureCollection","features":[' + ",".join(f for f in features if f) + "]}"
        return self._geojson


@dataclass
class LedgerData:
    filename: str
    sheet: str
    mapping: dict
    columns: list[str]
    rows: list[LedgerRow]


@dataclass
class CheckResult:
    threshold: float
    area_rows: list[dict]
    point_rows: list[dict]
    part_rows: list[dict]
    problem_rows: list[dict]
    dup_rows: list[dict]
    stats: dict
    notes: list[str]


def _feature(feature_id: str, parcel: Parcel, code: str | None) -> str:
    geometry = parcel.union_display
    if geometry is None or geometry.is_empty:
        return ""
    simplified = geometry.simplify(GEOJSON_TOLERANCE_DEG, preserve_topology=True)
    simplified = shapely.set_coordinates(simplified, np.round(shapely.get_coordinates(simplified), GEOJSON_PRECISION))
    properties = {
        "c": code, "r": parcel.raw_code, "n": parcel.name,
        "p": parcel.part_count, "a": None if parcel.area_m2 is None else round(parcel.area_m2, 2),
        "why": parcel.invalid_reason if parcel.geometry_invalid else "",
    }
    head = json.dumps({"type": "Feature", "id": feature_id, "properties": properties}, ensure_ascii=False)
    return head[:-1] + ',"geometry":' + shapely.to_geojson(simplified) + "}"


def inventory(root: Path) -> list[LayerSpec]:
    """扫描上传目录，列出全部图层。"""
    return vector_io.scan_tree(root)


def layer_summary(spec: LayerSpec) -> dict:
    data = spec.to_dict()
    bounds = spec.bounds
    data["crs"]["suggestions"] = suggest_manual_choices(*bounds) if spec.crs.is_unknown and bounds else []
    return data


def load_vectors(specs: list[LayerSpec], selections: list[dict]) -> VectorData:
    """按用户确认的设置读取选中的图层并合并。任何一个图层出错都整体报错。"""
    by_id = {spec.id: spec for spec in specs}
    groups: list[dict[str, Parcel]] = []
    bad_groups: list[dict[str, Parcel]] = []
    layers: list[dict] = []
    errors: list[str] = []
    total = {"features": 0, "bad_codes": 0, "invalid": 0, "empty": 0}
    if not selections:
        raise ValueError("请至少选择一个图层")
    for selection in selections:
        spec = by_id.get(selection.get("id"))
        if spec is None:
            errors.append(f"图层“{selection.get('name') or selection.get('id')}”已不存在，请重新上传")
            continue
        source = selection.get("code_source") or "field"
        code_field = selection.get("code_field") or spec.code_field
        crs_info = spec.crs
        if selection.get("crs"):
            try:
                crs_info = classify(resolve_manual(selection["crs"]), source="manual")
            except ValueError as exc:
                errors.append(f"{spec.name}：{exc}")
                continue
        if crs_info.is_unknown:
            errors.append(f"{spec.name}：没有识别到坐标系，请手动选择")
            continue
        try:
            records, crs_info, stats = vector_io.read_layer(spec, code_source=source, code_field=code_field, crs=crs_info)
            parcels, bad, layer_stats = build_parcels(records, crs_info)
        except Exception as exc:  # noqa: BLE001 —— 转成给用户看的一句话
            errors.append(f"{spec.name}：读取失败（{exc}）")
            continue
        groups.append(parcels)
        bad_groups.append(bad)
        layers.append({
            "id": spec.id, "name": spec.name, "path": spec.path, "format": spec.fmt, "features": stats["features"],
            "crs": crs_info.label, "code_source": source,
            "code_field": code_field if source == "field" else None, "bad_codes": stats["bad_codes"],
            "invalid": layer_stats["invalid"], "empty": layer_stats["empty"],
        })
        total["features"] += stats["features"]
        total["bad_codes"] += stats["bad_codes"]
        total["invalid"] += layer_stats["invalid"]
        total["empty"] += layer_stats["empty"]
    if errors:
        raise ValueError("；".join(errors))
    parcels = merge_parcels(groups)
    bad_parcels = merge_parcels(bad_groups)
    # 不同编码但边界重合的地块：同一块地编了两个号，或者两个地块画串了
    detect_cross_code_duplicates(parcels)
    return VectorData(parcels, bad_parcels, layers, total)


def load_ledger_data(path: Path, filename: str, sheet: str | None, mapping: dict | None = None) -> LedgerData:
    rows, guess, df = load_ledger(path, sheet=sheet, mapping=mapping)
    return LedgerData(
        filename=filename,
        sheet=sheet or "",
        mapping={role: getattr(guess, role) for role in LEDGER_ROLES},
        columns=[str(col) for col in df.columns],
        rows=rows,
    )


def ledger_mapping_text(ledger: LedgerData) -> str:
    labels = {"code": "地块编码", "area": "面积", "lon": "经度", "lat": "纬度", "name": "地块名称"}
    parts = [f"{labels[role]}列：{value}" for role, value in ledger.mapping.items() if value and role != "name"]
    return "，".join(parts) or "未指定"


def run_check(vector: VectorData, ledger: LedgerData, threshold: float) -> CheckResult:
    """面积比对 + 经纬度落区。"""
    area_rows = compare_areas(vector.parcels, vector.bad_parcels, ledger.rows, threshold)
    point_rows = check_points(vector.parcels, ledger.rows)
    stats = summarize(area_rows, point_rows, ledger.rows, vector.parcels, vector.bad_parcels)
    dup_rows = duplicate_report(vector.parcels, vector.bad_parcels, ledger.rows)
    notes: list[str] = []
    if len(stats["prefixes"]) > 1:
        notes.append(f"地块编码前 4 位（城市行政代码）有 {len(stats['prefixes'])} 种：{'、'.join(stats['prefixes'])}，请确认是否属于同一批次。")
    if total_bad := len(vector.bad_parcels):
        notes.append(f"矢量里有 {total_bad} 组要素的地块编码为空或不是 13 位数字，未参与比对，见“编码异常”。")
    if stats["n_invalid_features"]:
        notes.append(
            f"矢量里有 {stats['n_invalid_features']} 个要素的几何无效（如自相交），这些地块没有计算面积。"
            f"请先用 ArcGIS 的“修复几何”工具处理后重新核对，明细见“几何异常清单”。"
        )
    if stats["n_empty_features"]:
        notes.append(f"矢量里有 {stats['n_empty_features']} 个要素没有几何，无法计算面积，明细见“几何异常清单”。")
    if stats["n_dup_ledger"]:
        notes.append(
            f"台账里有 {stats['n_dup_ledger']} 个地块编码各出现了多行（共 {stats['n_dup_ledger_rows']} 行），"
            f"这些编码的比对结论不唯一，请先确认台账哪一行是对的，明细见“重复明细”。"
        )
    if stats["n_dup_vector"]:
        notes.append(f"有 {stats['n_dup_vector']} 个地块的编码在图层里有重复记录，或者在多个图层中都有，只计算了一次，明细见“重复明细”。")
        if stats["n_dup_conflict"]:
            notes.append(f"其中 {stats['n_dup_conflict']} 个地块的几份边界互相对不上，已按先载入的图层计算，请确认应以哪个为准。")
    if stats.get("n_dup_self"):
        notes.append(
            f"矢量里有 {stats['n_dup_self']} 个地块的单个要素里两块互相重叠，已按较大的一块计算，"
            f"请在 ArcGIS 里改好源数据，明细见“重复明细”。"
        )
    if stats["n_dup_cross"]:
        notes.append(
            f"有 {stats['n_dup_cross']} 对地块的边界互相重合（编码不同），可能是同一块地编了两个号，"
            f"请核对，明细见“重复明细”。"
        )
    return CheckResult(
        threshold, area_rows, point_rows,
        part_details(vector.parcels, vector.bad_parcels),
        geometry_problems(vector.parcels, vector.bad_parcels),
        dup_rows, stats, notes,
    )


def export_meta(vector: VectorData, ledger: LedgerData, threshold: float) -> list[tuple[str, object]]:
    """导出文件"汇总"页上方的项目信息。"""
    layer_lines = [
        "{name}（{features} 个要素；{crs}；编码取自{source}）".format(
            **layer, source=f"字段 {layer['code_field']}" if layer["code_field"] else "文件名"
        )
        for layer in vector.layers
    ]
    return [
        ("Excel 文件", ledger.filename),
        ("Excel 工作表", ledger.sheet),
        ("Excel 列对应", ledger_mapping_text(ledger)),
        ("矢量图层", layer_lines),
        ("面积口径", "平面面积，单位平方米。投影图层直接计算；经纬度图层按各地块所在 CGCS2000 3 度带投影后计算。分块合并为各地块编码的全部图斑，面积求和。"),
        ("差异比公式", "(矢量面积 − Excel 面积) ÷ Excel 面积；绝对值大于阈值为异常"),
        ("经纬度判断", "按 CGCS2000/WGS84 经纬度；落在地块边界上或 1 厘米以内算区内"),
    ]


def guess_summary(guess: ColumnGuess) -> dict:
    return {
        "code": guess.code, "area": guess.area, "lon": guess.lon, "lat": guess.lat, "name": guess.name,
        "notes": guess.notes, "ranked": guess.ranked,
    }
