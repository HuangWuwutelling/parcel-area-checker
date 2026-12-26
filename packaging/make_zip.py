"""打包完成后把 dist\\地块面积核对工具\\ 压成 dist\\parcel-area-checker-v<版本号>.zip。

build.ps1 里已经做了同样的事（用 .NET 的 ZipFile），这个脚本是给不方便跑 PowerShell 的场合用的，
两条路产出的压缩包内容一样。

压缩包名用 ASCII：中文文件名经浏览器拖拽上传到 GitHub 时会被截断（只剩后缀），
所以对外分发的那一份统一叫 parcel-area-checker。包内的文件夹名仍是中文。

用法：.venv\\Scripts\\python.exe packaging\\make_zip.py
"""

from __future__ import annotations

import re
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DIST = ROOT / "dist"
FOLDER = "地块面积核对工具"
ZIP_NAME = "parcel-area-checker"      # 对外分发的压缩包名（ASCII，见模块说明）


def version() -> str:
    text = (ROOT / "app" / "server.py").read_text("utf-8")
    match = re.search(r'APP_VERSION = "(.+)"', text)
    return match.group(1) if match else "0.0.0"


def main() -> int:
    source = DIST / FOLDER
    if not source.is_dir():
        print(f"找不到 {source}，请先打包。")
        return 2
    target = DIST / f"{ZIP_NAME}-v{version()}.zip"
    if target.exists():
        target.unlink()
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        for path in sorted(source.rglob("*")):
            if path.is_file():
                archive.write(path, Path(FOLDER) / path.relative_to(source))
    folder_mb = sum(p.stat().st_size for p in source.rglob("*") if p.is_file()) / 1024 / 1024
    print(f"文件夹：{source}（{folder_mb:.1f} MB）")
    print(f"压缩包：{target}（{target.stat().st_size / 1024 / 1024:.1f} MB）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
