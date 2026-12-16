# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller build: one folder, with the VLC runtime bundled inside."""

from pathlib import Path

datas = []
vlc_dir = Path("vlc")
if vlc_dir.is_dir():
    datas.append((str(vlc_dir), "vlc"))

a = Analysis(
    ["vidlab_desktop.py"],
    pathex=[],
    binaries=[],
    datas=datas,
    hiddenimports=[],
    hookspath=[],
    runtime_hooks=[],
    excludes=["PySide6.QtQml", "PySide6.QtQuick", "PySide6.QtWebEngineCore", "tkinter"],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="VidLab",
    debug=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="VidLab",
)
