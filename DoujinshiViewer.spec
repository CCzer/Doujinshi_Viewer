# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 打包配置：桌面版（pywebview 原生窗口 + 内置 Poppler）。

用法：
    .venv\\Scripts\\pyinstaller --noconfirm --clean DoujinshiViewer.spec
"""

import os
from pathlib import Path

from PyInstaller.utils.hooks import collect_all

ROOT = Path(SPECPATH).resolve()
POPPLER = os.environ.get("POPPLER_BIN")

datas = [(str(ROOT / "static"), "static")]
binaries = []
hiddenimports = ["clr", "clr_loader", "webview.platforms.edgechromium"]

for package in ("webview", "pythonnet", "curl_cffi", "jmcomic", "common", "opencc"):
    package_datas, package_binaries, package_hidden = collect_all(package)
    datas += package_datas
    binaries += package_binaries
    hiddenimports += package_hidden

if POPPLER:
    poppler = Path(POPPLER)
    for tool in ("pdfinfo.exe", "pdftoppm.exe"):
        if not (poppler / tool).is_file():
            raise FileNotFoundError(poppler / tool)
    for item in sorted(poppler.iterdir()):
        name = item.name.lower()
        if not item.is_file():
            continue
        if name in ("pdfinfo.exe", "pdftoppm.exe") or (
                name.endswith(".dll") and not name.startswith("api-ms-win-")):
            binaries.append((str(item), "poppler"))
else:
    print("POPPLER_BIN not set, PDF reading will need an external Poppler install")

a = Analysis(
    [str(ROOT / "desktop.py")],
    pathex=[str(ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter", "PyQt5", "PyQt6", "PySide2", "PySide6", "IPython", "pytest"],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="DoujinshiViewer",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=str(ROOT / "assets" / "icon.ico"),
)
