# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller-спецификация LoudPad 1.2.1 (onedir + встроенный ffmpeg + RNNoise)."""

import os

ROOT = os.path.abspath(os.path.join(SPECPATH, ".."))
ASSETS = os.path.join(SPECPATH, "assets")
FFMPEG_DIR = os.path.join(SPECPATH, "ffmpeg")
RNNOISE_DIR = os.path.join(ROOT, "rnnoise")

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

# RNNoise (BSD-3-Clause): нативная библиотека и тексты лицензий кладутся в
# _internal\rnnoise\. Приложение ищет её через sys._MEIPASS/rnnoise/rnnoise.dll.
# Если файл отсутствует, LoudPad 1.2.1 автоматически использует встроенное
# спектральное шумоподавление (см. loudpad_audio/rnnoise.py).
if os.path.isfile(os.path.join(RNNOISE_DIR, "rnnoise.dll")):
    datas.append((RNNOISE_DIR, "rnnoise"))
else:
    print("WARNING: rnnoise/rnnoise.dll не найден — сборка пойдёт без RNNoise (только спектральное ШП)")

# Пакет микшера импортируется из loudpad.py; перечисляем явно, чтобы
# PyInstaller гарантированно включил все модули (в т. ч. загружаемые косвенно).
hiddenimports = [
    "loudpad_audio",
    "loudpad_audio.buffers",
    "loudpad_audio.capture",
    "loudpad_audio.config",
    "loudpad_audio.device_manager",
    "loudpad_audio.dsp",
    "loudpad_audio.mixer",
    "loudpad_audio.monitor",
    "loudpad_audio.rnnoise",
    "loudpad_audio.voice",
]

a = Analysis(
    [os.path.join(ROOT, "loudpad.py")],
    pathex=[ROOT],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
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
