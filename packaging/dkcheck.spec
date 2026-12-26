# -*- coding: utf-8 -*-
# PyInstaller 配置。在项目根目录运行 .\build.ps1（里面就是 python -m PyInstaller packaging\dkcheck.spec）。
# 产物：dist\地块面积核对工具\地块面积核对工具.exe，旁边 _internal\ 是运行需要的全部文件。
import os
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs, get_package_paths

ROOT = os.path.abspath(os.path.join(SPECPATH, ".."))

# 界面文件原样放进去；运行时 app.main.resource_path("web") 找的就是这里的 web\
datas = [(os.path.join(ROOT, "web"), "web")]
# GDAL 和 PROJ 的数据文件要待在 pyogrio 包里（pyogrio 导入时到自己旁边找）；测试数据不带
datas += collect_data_files("pyogrio", excludes=["tests/*"])
# numpy 和 pandas 各带了一份内容相同的 VC 运行库（文件名也一样）。按依赖收集时 PyInstaller 只保留一份，
# numpy 就找不到自己那份，一启动就报 DLL 加载失败。所以把 numpy.libs 原样再放一份。
datas += [(str(path), "numpy.libs") for path in Path(get_package_paths("numpy")[0], "numpy.libs").glob("*.dll")]
# GDAL 及其依赖的 20 个 DLL。PyInstaller 自带的钩子里没有 pyogrio，要自己收集；
# 收集后的位置是 pyogrio.libs\，正好是 pyogrio 导入时登记的加载目录
binaries = collect_dynamic_libs("pyogrio")

a = Analysis(
    [os.path.join(SPECPATH, "entry.py")],
    pathex=[ROOT],
    binaries=binaries,
    datas=datas,
    # pyogrio._io 在 C 层面引用 pyogrio._geometry，Python 代码里看不到这句导入，PyInstaller 分析不出来，要手动列上
    hiddenimports=["pyogrio._geometry"],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["pytest", "matplotlib", "IPython", "tkinter"],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="地块面积核对工具",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,                      # 不弹黑色命令行窗口
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=os.path.join(SPECPATH, "app.ico"),
    version=os.path.join(SPECPATH, "version_info.txt"),
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="地块面积核对工具",
)
