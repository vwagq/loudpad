# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller-спецификация LoudPad (onedir + встроенный ffmpeg)."""

import os

ROOT = os.path.abspath(os.path.join(SPECPATH, ".."))
ASSETS = os.path.join(SPECPATH, "assets")
FFMPEG_DIR = os.path.join(SPECPATH, "ffmpeg")

# Для обычной сборки exe требует права администратора (как start.bat):
# так глобальные горячие клавиши работают и в играх, запущенных от админа,
# а смена микрофона Windows по умолчанию не упирается в ограничения.
# LOUDPAD_UAC_ADMIN=0 — только для автотестов без UAC.
uac_admin = os.environ.get("LOUDPAD_UAC_ADMIN", "1").strip() != "0"

datas = []
for name in ("ffmpeg.exe", "LICENSE.txt", "README.txt"):
    path = os.path.join(FFMPEG_DIR, name)
    if not os.path.isfile(path):
        raise SystemExit(f"Не найден обязательный файл: {path}")
    datas.append((path, "ffmpeg"))

a = Analysis(
    [os.path.join(ROOT, "loudpad.py")],
    pathex=[ROOT],
    binaries=[],
    datas=datas,
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="LoudPad",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=os.path.join(ASSETS, "loudpad.ico"),
    version=os.path.join(SPECPATH, "version_info.txt"),
    uac_admin=uac_admin,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="LoudPad",
)
