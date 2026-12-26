"""运行时的工作目录：上传文件的落盘、zip 安全解压、清理。

上传的文件只放在本机的工作目录里，启动和退出时清空。
"""

from __future__ import annotations

import logging
import re
import shutil
import zipfile
from pathlib import Path
from typing import BinaryIO, Iterable

log = logging.getLogger(__name__)

MAX_UPLOAD_BYTES = 4 * 1024 ** 3     # 单次上传总量上限
MAX_UNPACKED_BYTES = 8 * 1024 ** 3   # zip 解压后的总量上限（防解压炸弹）
VECTOR, EXCEL = "vector", "excel"
GDB_SUFFIXES = (".gdbtable", ".gdbtablx", ".gdbindexes", ".spx")
GDB_SYSTEM_FILES = ("gdb", "timestamps")
_INVALID_CHARS = re.compile(r'[<>:"|?*\x00-\x1f]')


def fix_zip_name(info: zipfile.ZipInfo) -> str:
    """zip 里没标 UTF-8 的文件名，Windows 下通常是 GBK，还原成中文。"""
    name = info.filename
    if info.flag_bits & 0x800:
        return name
    try:
        return name.encode("cp437").decode("gb18030")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return name


def safe_relative_path(name: str) -> str | None:
    """把相对路径规整成安全的相对路径（统一用 / 分隔，去掉盘符、.. 等）；什么都不剩时返回 None。"""
    parts: list[str] = []
    for part in name.replace("\\", "/").split("/"):
        part = part.strip()
        if part in ("", ".", "..") or re.fullmatch(r"[A-Za-z]:", part):
            continue
        part = _INVALID_CHARS.sub("_", part).rstrip(" .")
        if part:
            parts.append(part)
    return "/".join(parts) or None


def extract_zip(zip_path: Path, dest: Path) -> list[str]:
    """把 zip 解压到 dest。拦截越界路径，限制解压后的总量。返回解压出的文件相对路径。"""
    dest = dest.resolve()
    unpacked: list[str] = []
    total = 0
    with zipfile.ZipFile(zip_path) as archive:
        for info in archive.infolist():
            if info.is_dir():
                continue
            relative = safe_relative_path(fix_zip_name(info))
            if relative is None:
                log.warning("zip 里有不安全的路径，已跳过：%r", info.filename)
                continue
            target = dest.joinpath(*relative.split("/"))
            # 双保险：解析后的真实路径必须还在 dest 里面
            if dest not in target.resolve().parents:
                log.warning("zip 里有越界的路径，已跳过：%r", info.filename)
                continue
            total += info.file_size
            if total > MAX_UNPACKED_BYTES:
                raise ValueError("zip 解压后超过 8 GB，已停止")
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(info) as source, open(target, "wb") as sink:
                shutil.copyfileobj(source, sink)
            unpacked.append(relative)
    return unpacked


def regroup_gdb_files(folder: Path) -> list[str]:
    """GDB 的文件没放进 .gdb 文件夹时，帮用户归拢。返回归拢出来的文件夹名。

    两种常见情况：进了 GDB 文件夹全选文件再拖进来（浏览器只给文件名）；
    zip 里直接压的是 GDB 里的文件。GDAL 要求 GDB 是一个带 .gdb 后缀的文件夹，散着放认不出来。
    """
    loose: dict[Path, list[Path]] = {}
    for path in sorted(folder.rglob("*")):
        if not path.is_file():
            continue
        if path.suffix.lower() not in GDB_SUFFIXES and path.name.lower() not in GDB_SYSTEM_FILES:
            continue
        if any(parent.suffix.lower() == ".gdb" for parent in path.parents):
            continue
        loose.setdefault(path.parent, []).append(path)
    made: list[str] = []
    for parent, files in loose.items():
        if not any(path.suffix.lower() == ".gdbtable" for path in files):
            continue
        renamed = parent.with_name(parent.name + ".gdb")
        # 文件夹里只有这些 GDB 文件：直接给文件夹补上后缀，名字沿用原来的
        if parent != folder and all(child in files for child in parent.iterdir()) and not renamed.exists():
            parent.rename(renamed)
            made.append(renamed.name)
            continue
        # 散件混在别的文件旁边：只把 GDB 文件挪进新建的文件夹
        target = _unused_name(parent / "GDB.gdb")
        target.mkdir()
        for path in files:
            path.rename(target / path.name)
        made.append(target.name)
    return made


def _unused_name(path: Path) -> Path:
    if not path.exists():
        return path
    for number in range(2, 1000):
        candidate = path.with_name(f"{path.stem}_{number}{path.suffix}")
        if not candidate.exists():
            return candidate
    return path


class Workspace:
    """工作目录，下面按用途分子目录。"""

    def __init__(self, base: Path):
        self.base = base
        self.base.mkdir(parents=True, exist_ok=True)

    def dir_for(self, kind: str) -> Path:
        if kind not in (VECTOR, EXCEL):
            raise ValueError(f"未知的工作目录类型：{kind}")
        return self.base / kind

    def save_uploads(self, kind: str, files: Iterable[tuple[str, BinaryIO]]) -> list[str]:
        """把一批上传文件按相对路径落到工作目录。files 是 (相对路径, 文件流)。"""
        folder = self.dir_for(kind)
        folder.mkdir(parents=True, exist_ok=True)
        saved: list[str] = []
        total = 0
        for raw_name, stream in files:
            relative = safe_relative_path(raw_name or "")
            if relative is None:
                continue
            target = folder.joinpath(*relative.split("/"))
            if folder.resolve() not in target.resolve().parents:
                continue
            total += _copy_with_limit(stream, target, MAX_UPLOAD_BYTES - total)
            saved.append(relative)
        if kind == VECTOR:
            regroup_gdb_files(folder)
        return saved

    def extract_zips(self, kind: str) -> list[str]:
        """把工作目录里的每个 zip 解压到同级同名文件夹，成功后删掉 zip。

        返回解压成功的 zip 名称；有失败的（不是 zip、已损坏）在最后一起报错，坏文件留在原地。
        """
        folder = self.dir_for(kind)
        done: list[str] = []
        errors: list[str] = []
        for zip_path in sorted(p for p in folder.rglob("*.zip") if p.is_file()):
            try:
                extract_zip(zip_path, zip_path.with_suffix(""))
            except (zipfile.BadZipFile, ValueError, OSError) as exc:
                log.warning("zip 解压失败：%s（%s）", zip_path.name, exc)
                errors.append(f"{zip_path.name}：{exc}")
                continue
            zip_path.unlink()
            done.append(zip_path.relative_to(folder).as_posix())
        regroup_gdb_files(folder)
        if errors:
            raise ValueError("以下 zip 解压失败：" + "；".join(errors))
        return done

    def clear(self, kind: str | None = None) -> None:
        for target in (kind,) if kind else (VECTOR, EXCEL):
            shutil.rmtree(self.dir_for(target), ignore_errors=True)


def _copy_with_limit(stream: BinaryIO, target: Path, remaining: int) -> int:
    if remaining <= 0:
        raise ValueError("上传的数据量过大（超过 4 GB）")
    target.parent.mkdir(parents=True, exist_ok=True)
    written = 0
    with open(target, "wb") as sink:
        while True:
            chunk = stream.read(1024 * 1024)
            if not chunk:
                break
            written += len(chunk)
            if written > remaining:
                raise ValueError("上传的数据量过大（超过 4 GB）")
            sink.write(chunk)
    return written
