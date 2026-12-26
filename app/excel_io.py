"""Excel / CSV 台账的读取、sheet 列举和列识别。

约定表头在第一行。列名不固定，所以四列（地块编码、面积、经度、纬度）先自动识别，
识别结果连同候选一起返回，界面上可以让用户改。
"""

from __future__ import annotations

import csv
import math
import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from app.coding import normalize_code, rank_code_fields, raw_code_text

EXCEL_SUFFIXES = (".xlsx", ".xls", ".csv")
LON_RANGE = (73.0, 136.0)
LAT_RANGE = (3.0, 54.0)

# 面积列名字里带这些词的不当作面积（平方米）
AREA_EXCLUDE_WORDS = ("亩", "周长", "系数", "比例")
# 面积列名字里带这些词的更可信
AREA_NAME_HINTS = ("占地", "地块", "用地", "图斑", "宗地", "平方米", "M2")
# 单元格里数字后面允许跟的单位写法（已做 NFKC 规范并转大写）
UNIT_TEXTS = ("M2", "平方米", "平米", "亩", "公顷", "HA", "HM2")
LON_NAMES = ("JD", "LON", "LONG", "LNG", "LONGITUDE", "东经")
LAT_NAMES = ("WD", "LAT", "LATITUDE", "北纬")

_EMPTY_TEXTS = ("", "NAN", "NONE", "NULL", "<NA>", "NAT")
_NUMBER_RE = re.compile(r"^([+-]?\d+(?:\.\d+)?)(.*)$")
_HEMISPHERES = (("东经", 1), ("西经", -1), ("北纬", 1), ("南纬", -1), ("E", 1), ("W", -1), ("N", 1), ("S", -1))


@dataclass
class SheetInfo:
    name: str
    rows: int
    columns: list[str]


@dataclass
class LedgerRow:
    """Excel 里的一行。row_no 是 Excel 行号（表头占第 1 行，数据从 2 行起）。"""

    row_no: int
    code: str | None
    raw_code: str
    name: str | None = None
    area: float | None = None
    lon: float | None = None
    lat: float | None = None
    lon_tol: float = 0.0             # 坐标写出来时取舍掉的范围（度），见 coord_tolerance
    lat_tol: float = 0.0
    dup_count: int = 0                # 台账里这个编码一共出现几行（1 表示不重复）
    notes: list[str] = field(default_factory=list)
    raw: dict | None = None

    @property
    def has_coords(self) -> bool:
        return self.lon is not None and self.lat is not None


@dataclass
class ColumnGuess:
    """自动识别出的列。ranked 是每个用途的全部候选（可信度从高到低），供界面下拉。"""

    code: str | None = None
    area: str | None = None
    lon: str | None = None
    lat: str | None = None
    name: str | None = None
    notes: list[str] = field(default_factory=list)
    ranked: dict[str, list[str]] = field(default_factory=dict)


def _key(name: Any) -> str:
    """列名规范化：全角转半角、大写、去掉空白和括号。"""
    text = unicodedata.normalize("NFKC", "" if _is_empty(name) else str(name))
    return re.sub(r"[\s_（）()\-·]+", "", text).upper()


def _is_empty(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, float) and math.isnan(value):
        return True
    if isinstance(value, (np.floating,)) and np.isnan(value):
        return True
    try:
        return pd.isna(value) is True  # type: ignore[comparison-overlap]
    except (TypeError, ValueError):
        return False


def _clean_text(value: Any) -> str:
    if _is_empty(value):
        return ""
    text = unicodedata.normalize("NFKC", str(value)).strip()
    return "" if text.upper() in _EMPTY_TEXTS else text


def parse_number(value: Any) -> tuple[float | None, str]:
    """解析面积这类数值。返回 (数值, 单位提示)；原文没带单位时单位提示为空串。"""
    number = _as_float(value)
    if number is not None or not isinstance(value, (str, np.str_)):
        return number, ""
    text = re.sub(r"\s+", "", _clean_text(value)).replace(",", "")
    match = _NUMBER_RE.match(text)
    if not match:
        return None, ""
    unit = match.group(2).upper()
    if unit and unit not in UNIT_TEXTS:
        return None, ""
    return float(match.group(1)), unit


def _as_float(value: Any) -> float | None:
    if value is None or isinstance(value, (bool, np.bool_, bytes, bytearray)):
        return None
    if isinstance(value, (int, float, np.integer, np.floating)):
        number = float(value)
        if math.isnan(number) or math.isinf(number):
            return None
        return number
    return None


def parse_degrees(value: Any) -> float | None:
    """解析经纬度：十进制度，或"115°07'41.6\""、"115度7分41.6秒"、"115:07:41.6"这类度分秒。"""
    number = _as_float(value)
    if number is not None:
        return number
    if not isinstance(value, (str, np.str_)):
        return None
    text = _clean_text(value).upper().replace(" ", "")
    if not text:
        return None
    sign = 1
    for token, factor in _HEMISPHERES:
        if text.startswith(token) and len(text) > len(token):
            sign, text = factor, text[len(token):]
            break
        if text.endswith(token) and len(text) > len(token):
            sign, text = factor, text[:-len(token)]
            break
    if not any(ch in text for ch in "°:'\"度分秒"):
        try:
            return sign * float(text)
        except ValueError:
            return None
    text = text.replace("度", "°").replace("分", "'").replace("秒", '"')
    parts = [part for part in re.split(r"[°:'\"]+", text) if part]
    try:
        numbers = [float(part) for part in parts]
    except ValueError:
        return None
    if not 1 <= len(numbers) <= 3 or any(n < 0 for n in numbers[1:]):
        return None
    degrees = numbers[0]
    for index, part in enumerate(numbers[1:], start=1):
        degrees += part / 60 ** index
    return sign * degrees


def _half_unit(number: float) -> float:
    """按数值写出来的小数位数取末位的一半：111.8753 → 0.00005。"""
    mantissa, _, exponent = f"{number:.15g}".lower().partition("e")
    decimals = len(mantissa.partition(".")[2]) - (int(exponent) if exponent else 0)
    return 0.5 * 10.0 ** -max(decimals, 0)


def coord_tolerance(value: Any) -> float:
    """坐标取舍掉的范围（度）。经度只写到 4 位小数时，点偏个几米说明不了问题。"""
    number = _as_float(value)
    if number is not None:
        return _half_unit(number)
    if not isinstance(value, (str, np.str_)):
        return 0.0
    text = _clean_text(value)
    if not text:
        return 0.0
    try:
        if any(ch in text for ch in "°:'\"度分秒"):
            parts = [part for part in re.split(r"[°:'\"度分秒]+", text.upper().replace(" ", "")) if part]
            return _half_unit(abs(float(parts[-1]))) / 60.0 ** (len(parts) - 1)
        return _half_unit(abs(float(text)))
    except (ValueError, IndexError):
        return 0.0


def _ratio(hit: float, total: int) -> float:
    return hit / total if total else 0.0


def _number_stats(values: list[Any]) -> tuple[float, float]:
    """返回 (是数字的占比, 数字里大于 0 的占比)。空值不计入分母。"""
    total = numeric = positive = 0
    for value in values:
        number, _ = parse_number(value)
        if number is None:
            if _clean_text(value) or _as_float(value) is not None:
                total += 1
            continue
        total += 1
        numeric += 1
        positive += number > 0
    return _ratio(numeric, total), _ratio(positive, numeric)


def _degree_stats(values: list[Any]) -> tuple[float, float, float]:
    """返回 (可解析的占比, 落在经度范围内的占比, 落在纬度范围内的占比)。"""
    total = parsed = in_lon = in_lat = 0
    for value in values:
        degrees = parse_degrees(value)
        if degrees is None:
            if _clean_text(value) or _as_float(value) is not None:
                total += 1
            continue
        total += 1
        parsed += 1
        in_lon += LON_RANGE[0] <= degrees <= LON_RANGE[1]
        in_lat += LAT_RANGE[0] <= degrees <= LAT_RANGE[1]
    return _ratio(parsed, total), _ratio(in_lon, parsed), _ratio(in_lat, parsed)


def _area_score(key: str, values: list[Any]) -> float | None:
    numeric_ratio, positive_ratio = _number_stats(values)
    if numeric_ratio < 0.5 or any(word in key for word in AREA_EXCLUDE_WORDS):
        return None
    if "面积" in key:
        base = 100.0
    elif re.fullmatch(r"[A-Z0-9]{2,8}", key) and key.endswith("MJ"):
        base = 90.0
    elif "AREA" in key:
        base = 80.0
    else:
        return None
    score = base + 20 * numeric_ratio + 10 * positive_ratio
    if any(hint in key for hint in AREA_NAME_HINTS):
        score += 5
    return round(score, 2)


def _coord_named_scores(key: str, values: list[Any]) -> tuple[float | None, float | None]:
    """按列名判断是不是经度/纬度列。名字没有线索时返回 (None, None)。"""
    parsed_ratio, in_lon, in_lat = _degree_stats(values)
    if parsed_ratio < 0.5:
        return None, None
    lon_name = 100.0 if "经度" in key else (70.0 if key in LON_NAMES else None)
    lat_name = 100.0 if "纬度" in key else (70.0 if key in LAT_NAMES else None)
    lon = round(lon_name + 20 * parsed_ratio + 15 * in_lon, 2) if lon_name else None
    lat = round(lat_name + 20 * parsed_ratio + 15 * in_lat, 2) if lat_name else None
    return lon, lat


def _coord_range_hits(values: list[Any]) -> tuple[bool, bool]:
    """列名没有线索的列：数值几乎都落在我国的经度/纬度范围内，且不是一列常数，才可能当作坐标。"""
    parsed_ratio, in_lon, in_lat = _degree_stats(values)
    if parsed_ratio < 0.9:
        return False, False
    non_empty = [str(v) for v in values if _clean_text(v) or _as_float(v) is not None]
    if len(non_empty) >= 2 and len(set(non_empty)) < 2:
        return False, False
    return in_lon >= 0.9, in_lat >= 0.9


def _name_score(key: str) -> float | None:
    if "地块名称" in key or key == "DKMC":
        return 100.0
    if key.endswith("名称") or key in ("MC", "NAME"):
        return 70.0
    return None


def _best(scores: dict[str, float], exclude: str | None = None) -> str | None:
    options = [(score, col) for col, score in scores.items() if col != exclude]
    if not options:
        return None
    return max(options)[1]


def _close(scores: dict[str, float], best: str) -> list[str]:
    """和最佳候选分数接近的其他候选（需要用户确认）。"""
    return sorted(col for col, score in scores.items() if col != best and score >= scores[best] - 10)


def detect_columns(df: pd.DataFrame) -> ColumnGuess:
    """自动识别地块编码、面积、经度、纬度、地块名称五列。"""
    columns = [str(col) for col in df.columns]
    values = {col: df[col].tolist() for col in columns}
    guess = ColumnGuess(ranked={})
    ranked_codes = rank_code_fields(values)
    guess.ranked["code"] = [c.field for c in ranked_codes]
    if ranked_codes:
        guess.code = ranked_codes[0].field
    else:
        guess.notes.append("没有找到像地块编码的列，请手动选择。")

    area_scores: dict[str, float] = {}
    lon_scores: dict[str, float] = {}
    lat_scores: dict[str, float] = {}
    name_scores: dict[str, float] = {}
    for col in columns:
        if col == guess.code:
            continue
        key = _key(col)
        if (score := _area_score(key, values[col])) is not None:
            area_scores[col] = score
        if (score := _name_score(key)) is not None:
            name_scores[col] = score
    area_like = set(area_scores)
    for col in columns:
        if col == guess.code or col in area_like:
            continue
        lon, lat = _coord_named_scores(_key(col), values[col])
        if lon is not None:
            lon_scores[col] = lon
        if lat is not None:
            lat_scores[col] = lat
    # 列名没有"经度/纬度"字样时，只有经度、纬度两列都能靠数值范围找出来才认，避免把面积之类的数字列当成坐标
    if not lon_scores or not lat_scores:
        extra_lon, extra_lat = dict(lon_scores), dict(lat_scores)
        for col in columns:
            if col == guess.code or col in area_like or col in lon_scores or col in lat_scores:
                continue
            ok_lon, ok_lat = _coord_range_hits(values[col])
            if ok_lon and not extra_lon:
                extra_lon[col] = 30.0
            if ok_lat and not extra_lat:
                extra_lat[col] = 30.0
        if extra_lon and extra_lat and set(extra_lon) != set(extra_lat):
            lon_scores, lat_scores = extra_lon, extra_lat

    guess.ranked["area"] = sorted(area_scores, key=lambda c: -area_scores[c])
    guess.ranked["lon"] = sorted(lon_scores, key=lambda c: -lon_scores[c])
    guess.ranked["lat"] = sorted(lat_scores, key=lambda c: -lat_scores[c])
    guess.ranked["name"] = sorted(name_scores, key=lambda c: -name_scores[c])

    guess.area = _best(area_scores)
    guess.lon = _best(lon_scores)
    guess.lat = _best(lat_scores, exclude=guess.lon)
    guess.name = _best(name_scores)

    if guess.area is None:
        guess.notes.append("没有找到面积列，请手动选择。")
    elif (close := _close(area_scores, guess.area)):
        guess.notes.append(f"面积列有多个候选（{guess.area}、{'、'.join(close)}），已默认选“{guess.area}”，请确认。")
    if guess.lon is None or guess.lat is None:
        missing = "、".join(label for label, found in (("经度", guess.lon), ("纬度", guess.lat)) if not found)
        guess.notes.append(f"没有识别到{missing}列；如果台账里本来就没有坐标，可以不管。")
    if any("经纬度" in _key(col) or "坐标" in _key(col) for col in columns):
        guess.notes.append("表里有“经纬度”或“坐标”字样的列：如果是把经度、纬度写在一个单元格里，请先拆成两列。")
    return guess


def _read_csv(path: Path) -> pd.DataFrame:
    raw = Path(path).read_bytes()
    last_error: Exception | None = None
    for encoding in ("utf-8-sig", "gb18030", "utf-16"):
        try:
            text = raw.decode(encoding)
        except UnicodeDecodeError as exc:
            last_error = exc
            continue
        sample = text[:65536]
        try:
            dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|")
            delimiter = dialect.delimiter
        except csv.Error:
            delimiter = ","
        return pd.read_csv(
            pd.io.common.StringIO(text), dtype=object, delimiter=delimiter, skip_blank_lines=False
        )
    raise ValueError(f"无法识别文件编码：{path.name}（{last_error}）")


def read_sheet(path: Path | str, sheet: str | None = None) -> pd.DataFrame:
    """读一个 sheet（或整个 CSV），一律返回 object 列，表头在第一行。

    空行会被去掉，但**索引保留原来的位置**：索引 + 2 就是这一行在 Excel 里的实际行号。
    中间有空行时行号才不会对不上。
    """
    path = Path(path)
    suffix = path.suffix.lower()
    if suffix not in EXCEL_SUFFIXES:
        raise ValueError(f"不支持的文件类型：{suffix}（支持 xlsx、xls、csv）")
    if suffix == ".csv":
        df = _read_csv(path)
    else:
        df = pd.read_excel(path, sheet_name=sheet if sheet is not None else 0, dtype=object)
    df = df.dropna(axis=0, how="all")
    columns: list[str] = []
    used: dict[str, int] = {}
    for col in df.columns:
        name = _clean_text(col) or f"列{len(columns) + 1}"
        if name in used:
            used[name] += 1
            name = f"{name}.{used[name]}"
        else:
            used[name] = 0
        columns.append(name)
    df.columns = columns
    return df


def list_sheets(path: Path | str) -> list[SheetInfo]:
    """列出所有 sheet 及行列数（CSV 当作只有一个 sheet）。"""
    path = Path(path)
    if path.suffix.lower() == ".csv":
        df = read_sheet(path)
        return [SheetInfo("CSV", len(df), [str(c) for c in df.columns])]
    with pd.ExcelFile(path) as book:          # 用完就关：不然文件一直被占着，退出后删不掉
        names = list(book.sheet_names)
    infos = []
    for name in names:
        df = read_sheet(path, sheet=name)
        infos.append(SheetInfo(str(name), len(df), [str(c) for c in df.columns]))
    return infos


def load_ledger(
    path: Path | str,
    sheet: str | None = None,
    mapping: dict | None = None,
) -> tuple[list[LedgerRow], ColumnGuess, pd.DataFrame]:
    """读台账并整理成逐行结构。mapping 可覆盖自动识别的列：{code, area, lon, lat, name}。"""
    df = read_sheet(path, sheet)
    guess = detect_columns(df)
    if mapping:
        for role in ("code", "area", "lon", "lat", "name"):
            value = mapping.get(role)
            if value:
                if str(value) not in df.columns:
                    raise ValueError(f"列“{value}”在表里不存在")
                setattr(guess, role, str(value))
            elif role in mapping:
                setattr(guess, role, None)
        guess.notes = [n for n in guess.notes if not n.startswith(("没有找到面积列", "面积列有多个候选", "没有识别到"))]

    positions = {str(col): index for index, col in enumerate(df.columns)}

    def cell(position: int, column: str | None) -> Any:
        # 位置取值：df 的索引已经不连续（空行被去掉但索引保留），不能用 df.at
        if not column:
            return None
        loc = positions.get(str(column))
        return df.iat[position, loc] if loc is not None else None

    rows: list[LedgerRow] = []
    for position in range(len(df)):
        raw_values = df.iloc[position].tolist()
        if all(_is_empty(v) for v in raw_values):
            continue
        notes: list[str] = []
        raw_code = raw_code_text(cell(position, guess.code))
        code = normalize_code(cell(position, guess.code))
        if code is None:
            notes.append("地块编码为空" if not raw_code else "地块编码不是 13 位数字")
        area, unit = parse_number(cell(position, guess.area))
        if area is None and _clean_text(cell(position, guess.area)):
            notes.append("面积不是数字")
        elif area is not None and area <= 0:
            notes.append("面积小于等于 0")
        if unit == "亩":
            notes.append("面积带的单位是“亩”，已按原数值参与比较，请确认单位是平方米")
        lon = parse_degrees(cell(position, guess.lon))
        lat = parse_degrees(cell(position, guess.lat))
        for label, column, value, low, high in (
            ("经度", guess.lon, lon, *LON_RANGE),
            ("纬度", guess.lat, lat, *LAT_RANGE),
        ):
            if value is None:
                if _clean_text(cell(position, column)):
                    notes.append(f"{label}格式无法识别")
            elif not low <= value <= high:
                notes.append(f"{label}{value:g} 超出正常范围（{low:g}–{high:g}）")
        rows.append(
            LedgerRow(
                row_no=int(df.index[position]) + 2,     # 索引 + 2 = 在 Excel 里的实际行号
                code=code,
                raw_code=raw_code,
                name=_clean_text(cell(position, guess.name)) or None,
                area=area,
                lon=lon,
                lat=lat,
                lon_tol=coord_tolerance(cell(position, guess.lon)) if lon is not None else 0.0,
                lat_tol=coord_tolerance(cell(position, guess.lat)) if lat is not None else 0.0,
                notes=notes,
                raw={str(col): _plain(v) for col, v in zip(df.columns, raw_values)},
            )
        )
    counts: dict[str, int] = {}
    for row in rows:
        if row.code:
            counts[row.code] = counts.get(row.code, 0) + 1
    for row in rows:
        if row.code and counts[row.code] > 1:
            row.dup_count = counts[row.code]
            row.notes.append(f"地块编码在 Excel 中重复（共 {counts[row.code]} 行）")
    return rows, guess, df


def _plain(value: Any) -> Any:
    """把单元格值变成能放进 JSON 的形式。"""
    if _is_empty(value):
        return None
    if isinstance(value, np.generic):
        return value.item()
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return value
