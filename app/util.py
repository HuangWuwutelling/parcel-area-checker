"""零散的小工具函数。"""

from __future__ import annotations

import ctypes
import datetime as dt
import math
import sys
import time
from typing import Any

import numpy as np
import pandas as pd

if sys.platform == "win32":
    _unbiased_interrupt_time = ctypes.WinDLL("kernel32").QueryUnbiasedInterruptTime
    _unbiased_interrupt_time.argtypes = [ctypes.POINTER(ctypes.c_ulonglong)]
    _unbiased_interrupt_time.restype = ctypes.c_int

    def awake_time() -> float:
        """开机以来电脑“醒着”的时间（秒），不含睡眠和休眠。"""
        ticks = ctypes.c_ulonglong()
        _unbiased_interrupt_time(ctypes.byref(ticks))
        return ticks.value / 1e7
else:
    def awake_time() -> float:
        return time.monotonic()


def jsonable(value: Any) -> Any:
    """把 pandas、numpy、pyogrio 给出的值变成能直接放进 JSON 的形式。"""
    if value is None:
        return None
    if isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return None if (math.isnan(value) or math.isinf(value)) else value
    if isinstance(value, np.generic):
        return jsonable(value.item())
    if isinstance(value, (bytes, bytearray)):
        return value.decode("utf-8", errors="replace")
    if isinstance(value, (np.ndarray, list, tuple)):
        return [jsonable(item) for item in value]
    if isinstance(value, (dt.datetime, dt.date, dt.time)):
        return value.isoformat()
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    return str(value)
