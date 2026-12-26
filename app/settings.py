"""用户设置：影像地址、密钥、默认阈值。存在 %LOCALAPPDATA%\\地块面积核对工具\\settings.json。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

SETTINGS_FILE = "settings.json"

DEFAULT_SETTINGS: dict[str, Any] = {
    # Esri World Imagery 切片服务（2026-12-12 实测可用，无需密钥）
    "imagery_url": "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
    "imagery_token": "",
    # 版权标注取自该服务自带的 copyrightText
    "imagery_attribution": "Source: Esri, Vantor, Earthstar Geographics, and the GIS User Community",
    "imagery_max_native_zoom": 19,
    "threshold": 0.10,
}


def validate_settings(raw: dict) -> dict:
    """补上缺省项并校验类型；有问题时抛 ValueError（中文说明）。"""
    settings = dict(DEFAULT_SETTINGS)
    if isinstance(raw, dict):
        settings.update({key: raw[key] for key in DEFAULT_SETTINGS if key in raw})

    url = str(settings["imagery_url"]).strip()
    if not url.startswith(("http://", "https://")) or not all(part in url for part in ("{z}", "{x}", "{y}")):
        raise ValueError("影像地址需要以 http:// 或 https:// 开头，并且包含 {z}、{x}、{y} 占位符")
    settings["imagery_url"] = url
    settings["imagery_token"] = str(settings["imagery_token"] or "").strip()
    settings["imagery_attribution"] = str(settings["imagery_attribution"] or "").strip()

    try:
        zoom = int(settings["imagery_max_native_zoom"])
    except (TypeError, ValueError):
        raise ValueError("影像最大级别需要是 0–23 的整数") from None
    if not 0 <= zoom <= 23:
        raise ValueError("影像最大级别需要是 0–23 的整数")
    settings["imagery_max_native_zoom"] = zoom

    try:
        threshold = float(settings["threshold"])
    except (TypeError, ValueError):
        raise ValueError("阈值需要是 0 到 1 之间的小数（0.1 表示 10%）") from None
    if not 0 <= threshold < 1:
        raise ValueError("阈值需要在 0% 到 100% 之间")
    settings["threshold"] = threshold
    return settings


def load_settings(data_dir: Path) -> dict:
    """读设置；文件不存在或损坏时用默认值。"""
    try:
        raw = json.loads((data_dir / SETTINGS_FILE).read_text("utf-8"))
    except (OSError, ValueError):
        return dict(DEFAULT_SETTINGS)
    try:
        return validate_settings(raw)
    except ValueError:
        return dict(DEFAULT_SETTINGS)


def save_settings(data_dir: Path, changes: dict) -> dict:
    """合并保存设置，返回保存后的完整设置。"""
    current = load_settings(data_dir)
    current.update(changes or {})
    settings = validate_settings(current)
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / SETTINGS_FILE).write_text(json.dumps(settings, ensure_ascii=False, indent=2), encoding="utf-8")
    return settings
