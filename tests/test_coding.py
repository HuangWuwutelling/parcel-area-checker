"""app.coding 的单元测试：地块编码规范化、文件名取码、候选字段打分。"""

import numpy as np
import pytest

from app.coding import (
    code_from_name,
    normalize_code,
    prefix4,
    rank_code_fields,
    valid_ratio,
)

VALID = "1410213920007"


@pytest.mark.parametrize(
    "value",
    [
        VALID,
        int(VALID),
        float(VALID),                      # Excel 里存成数字
        np.int64(VALID),
        np.float64(float(VALID)),
        f"{VALID}.0",                      # pandas 把数字列读成浮点后再转文本
        "1.410213920007E+12",              # 科学计数法
        "1.410213920007e12",
        f"  {VALID} \t",
        "１４１０２１３９２０００７",        # 全角数字
        "1410 2139 20007",
        "1,410,213,920,007",               # 千分位
        f"{VALID}\u3000",                  # 全角空格
    ],
)
def test_normalize_code_valid(value):
    assert normalize_code(value) == VALID


@pytest.mark.parametrize(
    "value",
    [
        None,
        "",
        "   ",
        float("nan"),
        float("inf"),
        True,
        np.bool_(True),
        "141021392000",                    # 12 位
        "14102139200071",                  # 14 位
        f"{VALID}.5",                      # 带小数
        "ABC",
        "DK-1410213920007A",
        "1410213920007-1",
        b"\xff\xfe",
    ],
)
def test_normalize_code_invalid(value):
    assert normalize_code(value) is None


def test_normalize_code_scientific_round_number():
    assert normalize_code("4.30E+12") == "4300000000000"


def test_valid_ratio_counts_empty_as_invalid():
    values = [VALID, "1410213920009", None, "", "abc"]
    ratio, n_valid, n_nonempty = valid_ratio(values)
    assert (n_valid, n_nonempty) == (2, 3)
    assert ratio == pytest.approx(2 / 3)


def test_code_from_name():
    assert code_from_name("初步调查_1410213920007") == VALID
    assert code_from_name("初步调查_1410213920007.zip") == VALID
    assert code_from_name("1410213920007/1410213920007.shp") == VALID


def test_code_from_name_rejects_ambiguous_and_wrong_length():
    assert code_from_name("a_1410213920007_b_1410213920009") is None   # 两个不同编码
    assert code_from_name("440103000000000001") is None                 # 18 位标识码，里面不能截
    assert code_from_name("地块14102139200.shp") is None                # 11 位
    assert code_from_name("") is None
    assert code_from_name(None) is None


def test_prefix4():
    assert prefix4(VALID) == "1410"


def test_rank_prefers_exact_name_then_contains_then_content():
    columns = {
        "DKMC": ["甲地块", "乙地块"],
        "DKDM": [VALID, "1410213920009"],
        "XZQDM": ["141021", "141022"],
        "BSM": ["440103000000000001", "440103000000000002"],
        "备注": [VALID, None],
    }
    ranked = rank_code_fields(columns)
    fields = [c.field for c in ranked]
    assert fields == ["DKDM", "备注"]
    assert ranked[0].score > 100
    assert ranked[0].sample == VALID


def test_rank_rejects_column_named_dkdm_with_wrong_content():
    columns = {"DKDM": ["甲地块", "乙地块"], "其它": [VALID, VALID[:-1] + "9"]}
    ranked = rank_code_fields(columns)
    assert [c.field for c in ranked] == ["其它"]


def test_rank_breaks_tie_by_content_ratio():
    columns = {"地块编码": [VALID, "1410213920009", None], "编号2": [VALID, "1410213920009", "1410213920010"]}
    ranked = rank_code_fields(columns)
    assert [c.field for c in ranked] == ["地块编码", "编号2"]


def test_rank_handles_numeric_column():
    # NaN 算空值，不计入分母
    columns = {"地块编码": [int(VALID), float("nan")], "名称": ["a", "b"]}
    ranked = rank_code_fields(columns)
    assert [c.field for c in ranked] == ["地块编码"]
    assert ranked[0].ratio == pytest.approx(1.0)


def test_ratio_counts_invalid_text():
    columns = {"地块编码": [int(VALID), "abc"]}
    ranked = rank_code_fields(columns)
    assert ranked[0].ratio == pytest.approx(0.5)


def test_rank_empty_columns():
    assert rank_code_fields({"a": [None, ""], "b": []}) == []
