"""地块编码的规范化、校验和字段识别。

地块编码是 13 位数字（前 4 位是城市行政代码），字段名一般是 DKBM 或 DKDM。
矢量和 Excel 里存法五花八门：数字、浮点、科学计数法、带空格、全角，统一在这里规范。
"""

from __future__ import annotations

import math
import re
import unicodedata
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable

import numpy as np

CODE_LEN = 13
CODE_RE = re.compile(r"^\d{13}$")
# 文件名、图层名里"独立出现"的 13 位数字（前后都不能紧挨着其他数字）
EMBEDDED_CODE_RE = re.compile(r"(?<!\d)(\d{13})(?!\d)")
THOUSANDS_RE = re.compile(r"\d{1,3}(?:,\d{3})+")

# 字段名精确匹配（统一转大写、去掉空白后比较）
EXACT_FIELD_NAMES = frozenset({"DKBM", "DKDM", "地块编码"})
# 字段名里包含就算。注意 DKMC 是地块名称，不能列进来
CONTAINS_FIELD_NAMES = ("地块编码", "地块代码", "地块编号", "DKBM", "DKDM")
# 内容校验：一列里 13 位数字的占比至少要达到这个值，才当作编码列
MIN_CODE_RATIO = 0.5

_EMPTY_TEXTS = frozenset({"", "nan", "none", "null", "<na>", "nat"})


def normalize_code(value: Any) -> str | None:
    """把任意类型的值规范成 13 位数字的文本，无法规范时返回 None。

    能处理整数、浮点（1410213920007.0）、科学计数法文本、千分位、前后空白、全角数字。
    """
    if value is None:
        return None
    if isinstance(value, (bool, np.bool_)):
        return None
    if isinstance(value, (int, np.integer)):
        text = str(int(value))
    elif isinstance(value, (float, np.floating)):
        value = float(value)
        if math.isnan(value) or math.isinf(value):
            return None
        text = repr(value)
    else:
        if isinstance(value, (bytes, bytearray)):
            try:
                value = value.decode("utf-8")
            except UnicodeDecodeError:
                return None
        text = str(value)
    return _normalize_text(text)


def _normalize_text(text: str) -> str | None:
    text = unicodedata.normalize("NFKC", text).strip()
    if text.lower() in _EMPTY_TEXTS:
        return None
    text = re.sub(r"\s+", "", text)
    if CODE_RE.fullmatch(text):
        return text
    if THOUSANDS_RE.fullmatch(text):
        candidate = text.replace(",", "")
        if CODE_RE.fullmatch(candidate):
            return candidate
    try:
        number = Decimal(text)
    except InvalidOperation:
        return None
    if not number.is_finite() or number != number.to_integral_value():
        return None
    candidate = format(number.to_integral_value(), "f")
    return candidate if CODE_RE.fullmatch(candidate) else None


def is_valid_code(text: Any) -> bool:
    return isinstance(text, str) and CODE_RE.fullmatch(text) is not None


def raw_code_text(value: Any) -> str:
    """给人看的原始值：编码规范不出来时，用它原样显示在"编码异常"里。"""
    if value is None:
        return ""
    if isinstance(value, float) and math.isnan(value):
        return ""
    if isinstance(value, (bytes, bytearray)):
        try:
            return value.decode("utf-8")
        except UnicodeDecodeError:
            return repr(value)
    return str(value).strip()


def code_from_name(text: str | None) -> str | None:
    """从文件名或图层名里取 13 位编码；取不到或取到多个不同编码时返回 None。"""
    found = set(EMBEDDED_CODE_RE.findall(text or ""))
    return found.pop() if len(found) == 1 else None


def prefix4(code: str) -> str:
    """前 4 位：城市行政代码。"""
    return code[:4]


def valid_ratio(values: Iterable[Any]) -> tuple[float, int, int]:
    """返回 (13 位数字的占比, 合法个数, 非空个数)。"""
    n_valid = n_nonempty = 0
    for value in values:
        if normalize_code(value) is not None:
            n_valid += 1
            n_nonempty += 1
        elif raw_code_text(value):
            n_nonempty += 1
    ratio = n_valid / n_nonempty if n_nonempty else 0.0
    return ratio, n_valid, n_nonempty


@dataclass
class CodeCandidate:
    """一个像地块编码的字段。score 越高越可信（0–100）。"""

    field: str
    score: float
    ratio: float
    sample: str | None


def rank_code_fields(columns: dict[str, list[Any]]) -> list[CodeCandidate]:
    """按字段名和内容给候选编码字段打分，分数高的排前面；不像编码的字段不返回。"""
    candidates: list[CodeCandidate] = []
    for name, values in columns.items():
        ratio, _, n_nonempty = valid_ratio(values)
        if n_nonempty == 0 or ratio < MIN_CODE_RATIO:
            continue
        key = unicodedata.normalize("NFKC", str(name)).upper()
        key = re.sub(r"[\s_]+", "", key)
        if key in EXACT_FIELD_NAMES:
            base = 100.0
        elif any(part in key for part in CONTAINS_FIELD_NAMES):
            base = 70.0
        else:
            base = 30.0
        sample = next((c for c in map(normalize_code, values) if c is not None), None)
        candidates.append(CodeCandidate(str(name), round(base + 20 * ratio, 2), ratio, sample))
    candidates.sort(key=lambda c: (-c.score, c.field))
    return candidates
