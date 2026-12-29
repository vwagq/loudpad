"""LoudPad — простая звуковая панель.

Звуки со слотов воспроизводятся в выбранное устройство вывода. Чтобы звук
попадал в микрофон (в игру, Discord и т. п.), в качестве вывода нужно выбрать
виртуальный аудиокабель (например, «CABLE Input» от VB-Audio Virtual Cable),
а в игре/чате — соответствующий виртуальный микрофон («CABLE Output»).
"""

from __future__ import annotations

import copy
import ctypes
import json
import math
import os
import random
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import uuid
from ctypes import wintypes
from string import Template

import numpy as np
import sounddevice as sd
import soundfile as sf
from PyQt6.QtCore import (
    QAbstractNativeEventFilter,
    QEvent,
    QObject,
    QPointF,
    QRectF,
    Qt,
    QTimer,
    QUrl,
    pyqtSignal,
)
from PyQt6.QtGui import (
    QBrush,
    QColor,
    QDesktopServices,
    QFont,
    QFontMetrics,
    QIcon,
    QKeySequence,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPalette,
    QPen,
    QPixmap,
    QRadialGradient,
)
from PyQt6.QtWidgets import (
    QAbstractButton,
    QApplication,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSlider,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from loudpad_audio.buffers import AdaptiveRing
from loudpad_audio.capture import MicCapture
from loudpad_audio.config import (
    EQ_BANDS,
    EQ_GAIN_MAX_DB,
    EQ_GAIN_MIN_DB,
    LIMITS,
    build_engine_params,
    default_mixer_config,
    normalize_mixer_config,
)
from loudpad_audio.device_manager import DeviceSessionManager
from loudpad_audio.mixer import MixerCore
from loudpad_audio.monitor import MonitorOutput
from loudpad_audio.rnnoise import find_rnnoise_dll
from loudpad_audio.voice import VoiceChain

# --------------------------------------------------------------------------
# Константы
# --------------------------------------------------------------------------

APP_NAME = "LoudPad"
APP_VERSION = "1.2.1"
CONFIG_VERSION = 4


def _resolve_app_dir() -> str:
    """Папка для настроек, звуков и журнала ошибок.

    В установленной (frozen) версии exe лежит в Program Files, куда обычный
    пользователь не может писать, поэтому данные храним в
    %LOCALAPPDATA%\\LoudPad. При запуске из исходников всё остаётся рядом
    со скриптом, как и раньше. Переменная LOUDPAD_DATA_DIR позволяет явно
    задать другую папку (удобно для тестов и переносимых сборок).
    """
    override = os.environ.get("LOUDPAD_DATA_DIR", "").strip().strip('"')
    if override:
        return os.path.abspath(os.path.expanduser(override))
    if getattr(sys, "frozen", False):
        base = (
            os.environ.get("LOCALAPPDATA")
            or os.environ.get("APPDATA")
            or os.path.expanduser("~")
        )
        return os.path.join(base, APP_NAME)
    return os.path.dirname(os.path.abspath(__file__))


def _resolve_resource_dir() -> str:
    """Папка с ресурсами, упакованными внутрь exe (ffmpeg и т. п.)."""
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        return os.path.abspath(meipass)
    return os.path.dirname(os.path.abspath(__file__))


APP_DIR = _resolve_app_dir()
RESOURCE_DIR = _resolve_resource_dir()
SOUNDS_DIR = os.path.join(APP_DIR, "sounds")
CONFIG_PATH = os.path.join(APP_DIR, "pads.json")
DEVICE_SESSION_PATH = os.path.join(APP_DIR, "device_session.json")
LOG_PATH = os.path.join(APP_DIR, "loudpad.log")

SLOTS = 12
ROWS = 3
COLS = 4

AUDIO_EXTS = {
    ".wav", ".mp3", ".ogg", ".flac", ".m4a", ".aac",
    ".wma", ".opus", ".aif", ".aiff", ".wv",
}

# Ключевые слова, по которым устройство считается виртуальным кабелем / микрофоном.
VIRTUAL_HINTS = (
    "cable input", "cable output", "vb-audio", "vb audio", "voicemeeter",
    "virtual cable", "virtual audio", "virtual mic", "blackhole", "soundflower",
    "wave link", "streaming",
)

HOTKEY_ID_BASE = 0x4C50          # произвольный базовый id для RegisterHotKey
WM_HOTKEY = 0x0312
MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
MOD_NOREPEAT = 0x4000

MODIFIER_VKS = {
    0x10, 0x11, 0x12, 0x5B, 0x5C, 0x5D,
    0xA0, 0xA1, 0xA2, 0xA3, 0xA4, 0xA5,
}

user32 = ctypes.windll.user32
user32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
user32.RegisterHotKey.restype = wintypes.BOOL
user32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
user32.UnregisterHotKey.restype = wintypes.BOOL

# Низкоуровневый хук клавиатуры: нужен, чтобы обычные буквы/цифры без
# модификаторов (их нельзя зарегистрировать через RegisterHotKey, не сломав
# ввод в других программах) тоже срабатывали, когда окно свёрнуто.
WH_KEYBOARD_LL = 13
HC_ACTION = 0
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_SYSKEYDOWN = 0x0104
WM_SYSKEYUP = 0x0105
LRESULT = ctypes.c_ssize_t

# Рейдж-режим: усиление сверх обычного максимума с жёстким клиппингом.
# Каждый звук сначала нормализуется по пику, затем умножается на это
# усиление и обрезается до ±1 — получается предельно громко и с искажением.
RAGE_BOOST = 7.0


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("vkCode", wintypes.DWORD),
        ("scanCode", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


LowLevelKeyboardProc = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)

user32.SetWindowsHookExW.argtypes = [
    ctypes.c_int, LowLevelKeyboardProc, wintypes.HINSTANCE, wintypes.DWORD,
]
user32.SetWindowsHookExW.restype = wintypes.HHOOK
user32.CallNextHookEx.argtypes = [
    wintypes.HHOOK, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM,
]
user32.CallNextHookEx.restype = LRESULT
user32.UnhookWindowsHookEx.argtypes = [wintypes.HHOOK]
user32.UnhookWindowsHookEx.restype = wintypes.BOOL
user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
user32.GetAsyncKeyState.restype = ctypes.c_short

kernel32 = ctypes.windll.kernel32
kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
kernel32.GetModuleHandleW.restype = wintypes.HMODULE


def _current_modifier_state() -> int:
    """Текущие зажатые модификаторы (битовая маска MOD_*)."""
    mods = 0
    if user32.GetAsyncKeyState(0x11) & 0x8000:      # VK_CONTROL
        mods |= MOD_CONTROL
    if user32.GetAsyncKeyState(0x12) & 0x8000:      # VK_MENU (Alt)
        mods |= MOD_ALT
    if user32.GetAsyncKeyState(0x10) & 0x8000:      # VK_SHIFT
        mods |= MOD_SHIFT
    if (user32.GetAsyncKeyState(0x5B) & 0x8000) or (user32.GetAsyncKeyState(0x5C) & 0x8000):
        mods |= MOD_WIN
    return mods


# --------------------------------------------------------------------------
# Windows Core Audio: смена микрофона (устройства записи) по умолчанию.
# Нужно для игр без собственных настроек ввода — они берут системный
# микрофон по умолчанию. Используется документированный MMDeviceEnumerator
# и COM-интерфейс IPolicyConfig (как в «Панель управления → Звук → Запись →
# Использовать по умолчанию»).
# --------------------------------------------------------------------------

class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


def _guid(text: str) -> _GUID:
    g = _GUID()
    ctypes.memmove(ctypes.byref(g), uuid.UUID(text).bytes_le, 16)
    return g


class _PROPERTYKEY(ctypes.Structure):
    _fields_ = [("fmtid", _GUID), ("pid", wintypes.DWORD)]


class _PROPVARIANT(ctypes.Structure):
    class _U(ctypes.Union):
        _fields_ = [("pwszVal", wintypes.LPWSTR), ("_pad", ctypes.c_byte * 16)]
    _fields_ = [
        ("vt", wintypes.WORD),
        ("wReserved1", wintypes.WORD),
        ("wReserved2", wintypes.WORD),
        ("wReserved3", wintypes.WORD),
        ("u", _U),
    ]


_CLSID_MM_DEVICE_ENUMERATOR = "BCDE0395-E52F-467C-8E3D-C4579291692E"
_IID_IMM_DEVICE_ENUMERATOR = "A95664D2-9614-4F35-A746-DE8DB63617E6"
_CLSID_POLICY_CONFIG = "870AF99C-171D-4F9E-AF0D-E63DF40C2BC9"
_IID_IPOLICY_CONFIG = "F8679F50-850A-41CF-9C72-430F290290C8"
_PKEY_FRIENDLY_NAME_FMTID = "A45C254E-DF1C-4EFD-8020-67D146A850E0"
_PKEY_FRIENDLY_NAME_PID = 14

_HRESULT = ctypes.c_long

ole32 = ctypes.windll.ole32
ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
ole32.CoInitializeEx.restype = _HRESULT
ole32.CoUninitialize.argtypes = []
ole32.CoUninitialize.restype = None
ole32.CoCreateInstance.argtypes = [
    ctypes.POINTER(_GUID), ctypes.c_void_p, wintypes.DWORD,
    ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p),
]
ole32.CoCreateInstance.restype = _HRESULT
ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
ole32.CoTaskMemFree.restype = None
ole32.PropVariantClear.argtypes = [ctypes.c_void_p]
ole32.PropVariantClear.restype = _HRESULT


def _vtbl_call(obj, index: int, restype, argtypes, *args):
    vtable = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    proto = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)
    return proto(vtable[index])(*args)


def _com_release(obj):
    try:
        if obj is not None and getattr(obj, "value", None):
            _vtbl_call(obj, 2, wintypes.ULONG, [], obj)
    except Exception:
        pass


def _com_enter() -> bool:
    """CoInitializeEx для текущего потока. True — нужен CoUninitialize."""
    try:
        hr = ole32.CoInitializeEx(None, 0x2)  # COINIT_APARTMENTTHREADED
    except Exception:
        return False
    return hr in (0, 1)


def _hr_text(hr: int) -> str:
    return f"0x{hr & 0xFFFFFFFF:08X}"


def _endpoint_id(device) -> str | None:
    sid = wintypes.LPWSTR()
    hr = _vtbl_call(
        device, 5, _HRESULT, [ctypes.POINTER(wintypes.LPWSTR)],
        device, ctypes.byref(sid),
    )
    if hr < 0 or not sid.value:
        return None
    value = sid.value
    try:
        ole32.CoTaskMemFree(ctypes.cast(sid, ctypes.c_void_p))
    except Exception:
        pass
    return value


def _endpoint_name(device) -> str:
    store = ctypes.c_void_p()
    hr = _vtbl_call(
        device, 4, _HRESULT, [wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)],
        device, 0, ctypes.byref(store),  # STGM_READ
    )
    if hr < 0:
        return ""
    try:
        key = _PROPERTYKEY(_guid(_PKEY_FRIENDLY_NAME_FMTID), _PKEY_FRIENDLY_NAME_PID)
        pv = _PROPVARIANT()
        hr = _vtbl_call(
            store, 5, _HRESULT,
            [ctypes.POINTER(_PROPERTYKEY), ctypes.POINTER(_PROPVARIANT)],
            store, ctypes.byref(key), ctypes.byref(pv),
        )
        name = ""
        if hr >= 0:
            try:
                if pv.vt == 31 and pv.u.pwszVal:  # VT_LPWSTR
                    name = str(pv.u.pwszVal)
            finally:
                ole32.PropVariantClear(ctypes.byref(pv))
        return name
    finally:
        _com_release(store)


def _create_mm_enumerator():
    enumerator = ctypes.c_void_p()
    clsid = _guid(_CLSID_MM_DEVICE_ENUMERATOR)
    iid = _guid(_IID_IMM_DEVICE_ENUMERATOR)
    hr = ole32.CoCreateInstance(
        ctypes.byref(clsid), None, 0x17,  # CLSCTX_ALL
        ctypes.byref(iid), ctypes.byref(enumerator),
    )
    if hr < 0 or not enumerator.value:
        raise OSError(f"не удалось получить MMDeviceEnumerator ({_hr_text(hr)})")
    return enumerator


def list_capture_endpoints() -> list[tuple[str, str]]:
    """Активные устройства записи: [(id_endpoint, понятное имя), ...]."""
    need_uninit = _com_enter()
    enumerator = None
    collection = None
    result: list[tuple[str, str]] = []
    try:
        enumerator = _create_mm_enumerator()
        collection = ctypes.c_void_p()
        hr = _vtbl_call(
            enumerator, 3, _HRESULT,
            [ctypes.c_int, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)],
            enumerator, 1, 1, ctypes.byref(collection),
        )
        if hr < 0:
            raise OSError(f"EnumAudioEndpoints ({_hr_text(hr)})")
        count = wintypes.UINT()
        hr = _vtbl_call(
            collection, 3, _HRESULT, [ctypes.POINTER(wintypes.UINT)],
            collection, ctypes.byref(count),
        )
        if hr < 0:
            raise OSError(f"GetCount ({_hr_text(hr)})")
        for i in range(int(count.value)):
            dev = ctypes.c_void_p()
            hr = _vtbl_call(
                collection, 4, _HRESULT,
                [wintypes.UINT, ctypes.POINTER(ctypes.c_void_p)],
                collection, i, ctypes.byref(dev),
            )
            if hr < 0 or not dev.value:
                continue
            try:
                eid = _endpoint_id(dev)
                name = _endpoint_name(dev)
                if eid:
                    result.append((eid, name))
            finally:
                _com_release(dev)
        return result
    finally:
        _com_release(collection)
        _com_release(enumerator)
        if need_uninit:
            ole32.CoUninitialize()


def get_default_capture_endpoint_id(role: int) -> str | None:
    """ID устройства записи по умолчанию для роли (0 — обычное, 2 — связь)."""
    need_uninit = _com_enter()
    enumerator = None
    device = None
    try:
        enumerator = _create_mm_enumerator()
        device = ctypes.c_void_p()
        hr = _vtbl_call(
            enumerator, 4, _HRESULT,
            [ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)],
            enumerator, 1, int(role), ctypes.byref(device),  # eCapture
        )
        if hr < 0 or not device.value:
            return None
        return _endpoint_id(device)
    except Exception:
        return None
    finally:
        _com_release(device)
        _com_release(enumerator)
        if need_uninit:
            ole32.CoUninitialize()


def set_default_capture_endpoint(endpoint_id: str, roles=(0, 1, 2)):
    """Делает устройство записи endpoint_id устройством по умолчанию для ролей."""
    if not endpoint_id:
        raise ValueError("не указан ID устройства записи")
    need_uninit = _com_enter()
    policy = None
    try:
        clsid = _guid(_CLSID_POLICY_CONFIG)
        iid = _guid(_IID_IPOLICY_CONFIG)
        policy = ctypes.c_void_p()
        hr = ole32.CoCreateInstance(
            ctypes.byref(clsid), None, 0x17,
            ctypes.byref(iid), ctypes.byref(policy),
        )
        if hr < 0 or not policy.value:
            raise OSError(f"IPolicyConfig недоступен ({_hr_text(hr)})")
        for role in roles:
            hr = _vtbl_call(
                policy, 13, _HRESULT, [wintypes.LPCWSTR, ctypes.c_int],
                policy, endpoint_id, int(role),
            )
            if hr < 0:
                raise OSError(f"SetDefaultEndpoint роль {role} ({_hr_text(hr)})")
    finally:
        _com_release(policy)
        if need_uninit:
            ole32.CoUninitialize()


def _find_virtual_capture_endpoint(output_name: str):
    """Ищет устройство записи, соответствующее виртуальному выводу output_name."""
    endpoints = list_capture_endpoints()
    expected = _expected_mic_name(output_name)
    if expected:
        exp = expected.lower()
        for eid, name in endpoints:
            low = name.lower()
            if low == exp or low.startswith(exp + " ("):
                return eid, name
        for eid, name in endpoints:
            if exp in name.lower():
                return eid, name
    for eid, name in endpoints:
        if _is_virtual_name(name):
            return eid, name
    return None, None

AUDIO_FILTER = (
    "Аудиофайлы (*.wav *.mp3 *.ogg *.flac *.m4a *.aac *.wma *.opus *.aif *.aiff);;"
    "Все файлы (*.*)"
)


# --------------------------------------------------------------------------
# Вспомогательные функции
# --------------------------------------------------------------------------

def _path_key(path: str) -> str:
    return os.path.normcase(os.path.abspath(path))


def _pretty_name(path: str) -> str:
    name = os.path.splitext(os.path.basename(path))[0].replace("_", " ")
    name = " ".join(name.split())
    if not name:
        return "Звук"
    return name[0].upper() + name[1:]


def _short_error(exc: BaseException, limit: int = 160) -> str:
    text = " ".join(str(exc).split()) or exc.__class__.__name__
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    return text


def _is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def _show_fatal_error(exc: BaseException, log_path: str | None = None) -> None:
    """Показывает окно с ошибкой запуска (у windowed-exe нет консоли)."""
    if os.name != "nt":
        return
    try:
        text = f"{APP_NAME} не смог запуститься.\n\n{_short_error(exc, 300)}"
        if log_path:
            text += f"\n\nПодробности записаны в файл:\n{log_path}"
        ctypes.windll.user32.MessageBoxW(None, text, f"{APP_NAME} — ошибка", 0x10)
    except Exception:
        pass


def _short_device_name(name: str) -> str:
    return name.split(" (")[0].strip() or name


def _expected_mic_name(name: str) -> str | None:
    """Какой микрофон выбрать в игре/чате для данного виртуального вывода."""
    low = name.lower()
    # VB-CABLE (устройство записи называется CABLE Output), проверяем раньше VAC:
    # в названии «CABLE Input (VB-Audio Virtual Cable)» тоже есть слово cable.
    if "cable input" in low or "vb-audio" in low or "vb audio" in low:
        return "CABLE Output (VB-Audio Virtual Cable)"
    if "voicemeeter aux" in low:
        return "VoiceMeeter Aux Output"
    if "voicemeeter vaio3" in low:
        return "VoiceMeeter VAIO3 Output"
    if "voicemeeter input" in low or "voicemeeter vaio" in low:
        return "VoiceMeeter Output"
    if "virtual audio cable" in low or "virtual cable" in low:
        # Virtual Audio Cable (VAC): устройство записи называется так же,
        # как и устройство воспроизведения (например, «Line 1 (Virtual Audio Cable)»).
        return name
    return None


def _virtual_rank(name: str) -> int:
    """Приоритет среди виртуальных устройств: VB-CABLE выше остальных."""
    low = name.lower()
    if "vb-audio" in low or "vb audio" in low or "cable input" in low:
        return 0
    return 1


def _is_virtual_name(name: str) -> bool:
    low = name.lower()
    if "dummy" in low:          # «Dummy Output» у Voicemod не является кабелем
        return False
    return any(h in low for h in VIRTUAL_HINTS)


def _default_output_index():
    """Индекс устройства вывода по умолчанию (сначала ищем в WASAPI)."""
    try:
        hostapis = sd.query_hostapis()
    except Exception:
        hostapis = []
    for api in hostapis:
        try:
            if str(api.get("name", "")).lower() == "windows wasapi":
                idx = api.get("default_output_device", -1)
                if idx is not None and int(idx) >= 0:
                    return int(idx)
        except Exception:
            continue
    try:
        return int(sd.default.device[1])
    except Exception:
        return None


def list_output_devices():
    """Список устройств вывода. Предпочитаем WASAPI (без дублей MME)."""
    try:
        devices = sd.query_devices()
        hostapis = sd.query_hostapis()
    except Exception:
        return []
    wasapi_ids = {
        i for i, api in enumerate(hostapis)
        if str(api.get("name", "")).lower() == "windows wasapi"
    }
    default_idx = _default_output_index()
    result = []
    seen = set()

    def add(idx, dev):
        name = str(dev.get("name", "")).strip() or f"Устройство {idx}"
        if name in seen:
            return
        seen.add(name)
        result.append({
            "index": int(idx),
            "name": name,
            "samplerate": float(dev.get("default_samplerate") or 48000),
            "virtual": _is_virtual_name(name),
            "default": int(idx) == default_idx,
        })

    # Проход 1: только WASAPI. Проход 2: все остальные, если WASAPI недоступен.
    passes = [True, False] if wasapi_ids else [False]
    for wasapi_only in passes:
        for idx, dev in enumerate(devices):
            if int(dev.get("max_output_channels", 0)) <= 0:
                continue
            is_wasapi = int(dev.get("hostapi", -1)) in wasapi_ids
            if wasapi_only and not is_wasapi:
                continue
            add(idx, dev)
        if result:
            break

    # Виртуальные устройства — наверх (VB-CABLE раньше остальных виртуальных),
    # затем устройство по умолчанию, затем остальные.
    result.sort(key=lambda d: (
        not d["virtual"],
        _virtual_rank(d["name"]) if d["virtual"] else 0,
        not d["default"],
    ))
    return result


def list_input_devices():
    """Список устройств записи (микрофонов). Предпочитаем WASAPI.

    Физические микрофоны идут первыми, затем устройства по умолчанию и
    виртуальные кабели (они для микрофона гарнитуры не подходят).
    """
    try:
        devices = sd.query_devices()
        hostapis = sd.query_hostapis()
    except Exception:
        return []
    wasapi_ids = {
        i for i, api in enumerate(hostapis)
        if str(api.get("name", "")).lower() == "windows wasapi"
    }
    default_idx = None
    for api in hostapis:
        try:
            if str(api.get("name", "")).lower() == "windows wasapi":
                idx = api.get("default_input_device", -1)
                if idx is not None and int(idx) >= 0:
                    default_idx = int(idx)
                    break
        except Exception:
            continue
    if default_idx is None:
        try:
            default_idx = int(sd.default.device[0])
        except Exception:
            default_idx = None
    result = []
    seen = set()

    def add(idx, dev):
        name = str(dev.get("name", "")).strip() or f"Устройство {idx}"
        if name in seen:
            return
        seen.add(name)
        result.append({
            "index": int(idx),
            "name": name,
            "samplerate": float(dev.get("default_samplerate") or 48000),
            "channels": int(dev.get("max_input_channels", 0) or 0),
            "virtual": _is_virtual_name(name),
            "default": int(idx) == default_idx,
        })

    passes = [True, False] if wasapi_ids else [False]
    for wasapi_only in passes:
        for idx, dev in enumerate(devices):
            if int(dev.get("max_input_channels", 0) or 0) <= 0:
                continue
            is_wasapi = int(dev.get("hostapi", -1)) in wasapi_ids
            if wasapi_only and not is_wasapi:
                continue
            add(idx, dev)
        if result:
            break

    # Физические микрофоны — наверх, среди них сначала устройство по умолчанию.
    result.sort(key=lambda d: (
        d["virtual"],
        _virtual_rank(d["name"]) if d["virtual"] else 0,
        not d["default"],
    ))
    return result


# --------------------------------------------------------------------------
# Декодирование и ресемплинг
# --------------------------------------------------------------------------

def _ffmpeg_executable() -> str | None:
    """Ищет ffmpeg: сначала встроенный в сборку, затем установленный в системе."""
    names = ("ffmpeg.exe",) if os.name == "nt" else ("ffmpeg",)
    bases = [RESOURCE_DIR]
    if getattr(sys, "frozen", False):
        bases.append(os.path.dirname(os.path.abspath(sys.executable)))
    candidates = []
    for base in bases:
        for sub in ("ffmpeg", "bin", ""):
            for name in names:
                candidates.append(os.path.join(base, sub, name) if sub else os.path.join(base, name))
    seen = set()
    for path in candidates:
        key = os.path.normcase(os.path.abspath(path))
        if key in seen:
            continue
        seen.add(key)
        if os.path.isfile(path):
            return path
    return shutil.which("ffmpeg")


def _decode_ffmpeg(path: str):
    """Запасной декодер через ffmpeg (m4a, aac, wma и прочее)."""
    exe = _ffmpeg_executable()
    if not exe:
        raise RuntimeError("ffmpeg не найден")
    cmd = [
        exe, "-hide_banner", "-loglevel", "error", "-nostdin", "-i", path,
        "-map", "0:a:0", "-vn", "-f", "f32le", "-ac", "2", "-ar", "48000", "-",
    ]
    kwargs = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "timeout": 60,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = subprocess.run(cmd, **kwargs)
    if proc.returncode != 0 or not proc.stdout:
        raise RuntimeError("ffmpeg не смог декодировать файл")
    raw = np.frombuffer(proc.stdout, dtype="<f4")
    frames = raw.size // 2
    if frames == 0:
        raise RuntimeError("файл не содержит звука")
    data = raw[: frames * 2].reshape(frames, 2).astype(np.float32, copy=True)
    return data, 48000


def _decode_audio(path: str):
    """Читает файл в стерео float32. Возвращает (data[N,2], samplerate)."""
    if not os.path.isfile(path):
        raise RuntimeError("файл не найден")
    data = None
    sr = 0
    try:
        data, sr = sf.read(path, dtype="float32", always_2d=True)
    except Exception:
        data = None
    if data is None or data.size == 0:
        try:
            data, sr = _decode_ffmpeg(path)
        except Exception as exc:
            raise RuntimeError("формат не поддерживается или файл повреждён") from exc
    if data.ndim == 1:
        data = data[:, None]
    if data.shape[1] == 1:
        data = np.repeat(data, 2, axis=1)
    elif data.shape[1] > 2:
        data = data[:, :2]
    if data.shape[0] == 0:
        raise RuntimeError("файл не содержит звука")
    sr = int(round(float(sr)))
    if sr <= 0:
        sr = 48000
    data = np.ascontiguousarray(data, dtype=np.float32)
    if not np.isfinite(data).all():
        data = np.nan_to_num(data, copy=False)
    return data, sr


def _resample(data: np.ndarray, src_rate: int, dst_rate: int) -> np.ndarray:
    """Линейный ресемплинг стерео-буфера."""
    if src_rate == dst_rate or data.shape[0] == 0:
        return data
    n_src = data.shape[0]
    n_dst = max(1, int(round(n_src * dst_rate / float(src_rate))))
    x = np.arange(n_dst, dtype=np.float64) * (src_rate / float(dst_rate))
    np.clip(x, 0.0, n_src - 1, out=x)
    i0 = x.astype(np.int64)
    i1 = np.minimum(i0 + 1, n_src - 1)
    frac = (x - i0).astype(np.float32)[:, None]
    out = data[i0] * (1.0 - frac) + data[i1] * frac
    return np.ascontiguousarray(out, dtype=np.float32)


class EngineBridge(QObject):
    """Мост из аудиопотоков в GUI-поток."""
    finished = pyqtSignal(int, int)
    micEvent = pyqtSignal(str, str)
    monitorEvent = pyqtSignal(str, str)


class AudioEngine:
    """Звуковая панель + микшер: звуки слотов и голос микрофона → один выход.

    Звуки воспроизводятся через PortAudio (sounddevice) в выбранное устройство
    вывода, как и раньше. Дополнительно ядро микшера подмешивает в этот же
    поток обработанный голос физического микрофона (через адаптивный кольцевой
    буфер), пропускает сумму через Master Limiter и при необходимости отдаёт
    её в поток мониторинга. Если микшер выключен, поведение колбэка полностью
    совпадает с LoudPad 1.1.0.
    """

    def __init__(self, rnnoise_dirs=None):
        self._lock = threading.Lock()
        self._stream = None
        self._device_index = None
        self._rate = 48000
        self._gain = 0.9
        self._rage = False
        self._voices = []
        self._token = 0
        self._cache = {}            # path_key -> (data, samplerate)
        self._prepared = {}         # path_key -> data, приведённые к self._rate
        self._prepared_rate = None
        self._peaks = {}            # path_key -> пик подготовленного звука (для рейдж-режима)
        self.on_finished = None     # callback(uid, token) из аудиопотока

        search_dirs = list(rnnoise_dirs or []) + [
            RESOURCE_DIR, APP_DIR, os.path.dirname(os.path.abspath(__file__)),
        ]
        self._voice_chain = VoiceChain(search_dirs)
        self._mic = MicCapture(self._voice_chain, on_event=self._forward_mic_event)
        self._mixer = MixerCore()
        self._monitor = None
        self._monitor_request = None
        self.on_mic_event = None
        self.on_monitor_event = None
        self._callback_load = 0.0
        self._callback_errors = 0
        self._output_xruns = 0
        self._output_latency_ms = 0.0

    # ---- события из аудиопотоков (пересылаются в GUI через сигналы) ----
    def _forward_mic_event(self, kind: str, message: str):
        cb = self.on_mic_event
        if cb is not None:
            try:
                cb(kind, message)
            except Exception:
                pass

    def _forward_monitor_event(self, kind: str, message: str):
        cb = self.on_monitor_event
        if cb is not None:
            try:
                cb(kind, message)
            except Exception:
                pass

    # ---- состояние ----
    @property
    def is_open(self) -> bool:
        stream = self._stream
        return stream is not None and bool(stream.active)

    def device_index(self):
        return self._device_index

    # ---- загрузка ----
    def load(self, path: str):
        key = _path_key(path)
        if key not in self._cache:
            self._cache[key] = _decode_audio(path)
        return self._cache[key]

    def _get_prepared(self, path: str) -> np.ndarray:
        key = _path_key(path)
        if self._prepared_rate != self._rate:
            self._prepared.clear()
            self._peaks.clear()
            self._prepared_rate = self._rate
        if key not in self._prepared:
            data, sr = self.load(path)
            self._prepared[key] = _resample(data, sr, self._rate)
            self._peaks.pop(key, None)
        return self._prepared[key]

    def _get_peak(self, key: str) -> float:
        peak = self._peaks.get(key)
        if peak is None:
            data = self._prepared.get(key)
            if data is None or len(data) == 0:
                peak = 1.0
            else:
                peak = float(np.max(np.abs(data)))
                if peak < 1e-6:
                    peak = 1.0
            self._peaks[key] = peak
        return peak

    # ---- устройство вывода ----
    def _close_stream(self):
        stream, self._stream = self._stream, None
        self._device_index = None
        if stream is not None:
            try:
                stream.stop()
            except Exception:
                pass
            try:
                stream.close()
            except Exception:
                pass

    def open_device(self, device_index: int):
        # Поток мониторинга привязан к частоте основного выхода — закрываем и
        # откроем заново после успешного запуска нового устройства.
        self.stop_monitor()
        self._close_stream()
        info = sd.query_devices(device_index)
        rate = int(round(float(info.get("default_samplerate") or 48000)))
        if not (8000 <= rate <= 192000):
            rate = 48000
        with self._lock:
            self._voices.clear()
        if rate != self._rate:
            self._rate = rate
            self._prepared.clear()
            self._peaks.clear()
        self._prepared_rate = None

        last_err = None
        for latency in ("low", None):
            kwargs = dict(
                samplerate=rate, channels=2, dtype="float32",
                device=device_index, callback=self._callback, blocksize=0,
            )
            if latency is not None:
                kwargs["latency"] = latency
            stream = None
            try:
                stream = sd.OutputStream(**kwargs)
                stream.start()
            except Exception as exc:
                last_err = exc
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        pass
                continue
            self._stream = stream
            self._device_index = device_index
            try:
                lat = getattr(stream, "latency", 0.0)
                if isinstance(lat, (tuple, list)):
                    lat = lat[-1]
                self._output_latency_ms = float(lat) * 1000.0
            except Exception:
                self._output_latency_ms = 0.0
            # Если мониторинг был включён — восстанавливаем его на новой частоте.
            req = self._monitor_request
            if req is not None:
                ok, msg = self.set_monitor(req.get("device_index"), req.get("volume", 0.8), req.get("mode", "voice"))
                if not ok:
                    self._forward_monitor_event("error", msg)
            return
        raise RuntimeError(f"не удалось открыть устройство ({_short_error(last_err, 120)})")

    def close(self):
        self._monitor_request = None
        self.stop_monitor()
        self.stop_microphone()
        self._close_stream()
        with self._lock:
            self._voices.clear()

    # ---- громкость и голоса ----
    def set_gain(self, gain: float):
        with self._lock:
            self._gain = float(gain)

    def set_rage(self, enabled: bool):
        with self._lock:
            self._rage = bool(enabled)

    def play(self, uid: int, path: str, loop: bool = False) -> int:
        key = _path_key(path)
        data = self._get_prepared(path)
        peak = self._get_peak(key)
        with self._lock:
            self._token += 1
            token = self._token
            self._voices = [v for v in self._voices if v["uid"] != uid]
            self._voices.append({
                "uid": uid, "token": token, "data": data, "length": len(data),
                "pos": 0, "loop": bool(loop), "peak": peak,
            })
        return token

    def play_test_tone(self) -> int:
        """Короткий тон в основной выход — проверить, что звук доходит до кабеля."""
        rate = int(self._rate) or 48000
        n = int(rate * 0.8)
        t = np.arange(n, dtype=np.float32) / float(rate)
        env = np.ones(n, dtype=np.float32)
        fade = max(1, int(rate * 0.025))
        env[:fade] = np.linspace(0.0, 1.0, fade, dtype=np.float32)
        env[-fade:] = np.linspace(1.0, 0.0, fade, dtype=np.float32)
        tone = (0.28 * np.sin(2.0 * np.pi * 660.0 * t) * env).astype(np.float32)
        data = np.repeat(tone[:, None], 2, axis=1)
        with self._lock:
            self._token += 1
            token = self._token
            self._voices = [v for v in self._voices if v["uid"] != -1]
            self._voices.append({
                "uid": -1, "token": token, "data": data, "length": len(data),
                "pos": 0, "loop": False, "peak": 1.0,
            })
        return token

    def stop(self, uid: int):
        with self._lock:
            self._voices = [v for v in self._voices if v["uid"] != uid]

    def stop_all(self):
        with self._lock:
            self._voices.clear()

    def set_loop(self, uid: int, loop: bool):
        with self._lock:
            for v in self._voices:
                if v["uid"] == uid:
                    v["loop"] = bool(loop)

    def is_playing(self, uid: int) -> bool:
        with self._lock:
            return any(v["uid"] == uid for v in self._voices)

    def get_progress(self, uid: int):
        with self._lock:
            for v in self._voices:
                if v["uid"] == uid:
                    length = float(v["length"]) or 1.0
                    return min(1.0, max(0.0, v["pos"] / length))
        return None

    # ---- микшер: настройки, микрофон, мониторинг ----
    def configure_mixer(self, params: dict):
        """Применяет параметры микшера (см. loudpad_audio.config.build_engine_params)."""
        self._mixer.update_settings(params)
        self._voice_chain.configure(params.get("processing"))

    def start_microphone(self, device_index: int):
        """Открывает физический микрофон. Возвращает (ok, сообщение)."""
        self.stop_microphone()
        ok = self._mic.start(
            device_index,
            make_ring=lambda rate: AdaptiveRing(rate, channels=1, target_ms=30.0),
        )
        if not ok:
            return False, self._mic.error or "не удалось открыть микрофон"
        self._mixer.set_mic_ring(self._mic.ring)
        return True, f"Микрофон «{self._mic.device_name}» подключён ({self._mic.rate} Гц, {self._mic.channels} канал(а))."

    def stop_microphone(self):
        self._mixer.set_mic_ring(None)
        self._mic.stop()

    def set_monitor(self, device_index, volume: float = 0.8, mode: str = "voice"):
        """Включает/переключает поток мониторинга. Возвращает (ok, сообщение)."""
        if device_index is None:
            self._monitor_request = None
            self.stop_monitor()
            return True, "Мониторинг выключен."
        try:
            device_index = int(device_index)
        except (TypeError, ValueError):
            return False, "некорректное устройство мониторинга"
        volume = float(volume)
        # Уже открыт на этот же выход? Меняем только громкость/режим (без перезапуска).
        if (self._monitor is not None and self._monitor.active
                and self._monitor_request is not None
                and self._monitor_request.get("device_index") == device_index):
            self._monitor_request = {"device_index": device_index, "volume": volume, "mode": mode}
            return True, f"Мониторинг включён: «{self._monitor.device_name}»."
        self._monitor_request = {"device_index": device_index, "volume": volume, "mode": mode}
        self.stop_monitor()
        if not self.is_open:
            return False, "основной выход ещё не открыт — мониторинг будет запущен после его открытия"
        if self._device_index is not None and device_index == int(self._device_index):
            self._monitor_request = None
            return False, "нельзя направить мониторинг на основной выход — это создаст петлю"
        # Кольцо живёт на частоте основного выхода, а поток мониторинга
        # открывается на частоте самого устройства мониторинга (AdaptiveRing
        # сам пересчитывает шаг чтения и компенсирует дрейф).
        engine_rate = int(self._rate)
        try:
            mon_info = sd.query_devices(device_index)
            mon_rate = int(round(float(mon_info.get("default_samplerate") or engine_rate)))
            if not (8000 <= mon_rate <= 192000):
                mon_rate = engine_rate
        except Exception:
            mon_rate = engine_rate
        ring = AdaptiveRing(engine_rate, channels=2, target_ms=40.0)
        monitor = MonitorOutput(ring, device_index, mon_rate, on_event=self._forward_monitor_event)
        self._mixer.set_monitor_ring(ring)
        if not monitor.start():
            self._mixer.set_monitor_ring(None)
            return False, monitor.error or "не удалось открыть устройство мониторинга"
        self._monitor = monitor
        return True, f"Мониторинг включён: «{monitor.device_name}»."

    def stop_monitor(self):
        self._mixer.set_monitor_ring(None)
        monitor, self._monitor = self._monitor, None
        if monitor is not None:
            try:
                monitor.stop()
            except Exception:
                pass

    def clear_monitor_request(self):
        self._monitor_request = None
        self.stop_monitor()

    # ---- телеметрия ----
    def get_meters(self) -> dict:
        snap = {
            "output_open": self.is_open,
            "output_latency_ms": self._output_latency_ms,
            "xruns_out": int(self._output_xruns),
            "callback_load": float(self._callback_load),
            "callback_errors": int(self._callback_errors),
            "rnnoise_available": bool(self._voice_chain.rnnoise_available),
            "rnnoise_error": self._voice_chain.rnnoise_error,
            "rnnoise_requested_active": self._voice_chain.ns_engine_active,
        }
        snap.update(self._mixer.snapshot())
        snap.update(self._mic.snapshot())
        ring = self._mic.ring
        if ring is not None:
            ring_stats = ring.stats()
        else:
            ring_stats = {"underruns": 0, "overflows": 0, "dropped_samples": 0,
                          "fill_ms": 0.0, "primed": False}
        snap["ring"] = ring_stats
        snap["underruns"] = int(ring_stats["underruns"])
        snap["overflows"] = int(ring_stats["overflows"])
        limiter_ms = self._mixer.latency_samples / float(self._rate) * 1000.0 if self._rate else 0.0
        if ring_stats.get("primed"):
            snap["latency_ms"] = (
                float(self._mic.latency_ms) + float(ring_stats["fill_ms"])
                + limiter_ms + float(self._output_latency_ms)
            )
        else:
            snap["latency_ms"] = 0.0
        monitor = self._monitor
        snap["monitor_active"] = bool(monitor is not None and monitor.active)
        snap["monitor_error"] = monitor.error if monitor is not None else ""
        snap["monitor_xruns"] = int(monitor.xruns) if monitor is not None else 0
        snap["monitor_latency_ms"] = float(monitor.latency_ms) if monitor is not None else 0.0
        snap["monitor_device"] = monitor.device_name if monitor is not None else ""
        return snap

    # ---- аудиопоток ----
    def _callback(self, outdata, frames, time_info, status):
        t_start = time.perf_counter()
        ended = []
        try:
            if status:
                self._output_xruns += 1
            out = np.zeros((frames, 2), dtype=np.float32)
            with self._lock:
                voices = self._voices
                gain = self._gain
                rage = self._rage
                if voices:
                    active = []
                    for v in voices:
                        data = v["data"]
                        length = v["length"]
                        pos = v["pos"]
                        offset = 0
                        remaining = frames
                        finished = False
                        scale = (1.0 / (v.get("peak") or 1.0)) if rage else 1.0
                        while remaining > 0:
                            if pos >= length:
                                if v["loop"]:
                                    pos = 0
                                else:
                                    finished = True
                                    break
                            n = min(length - pos, remaining)
                            if rage:
                                out[offset:offset + n] += data[pos:pos + n] * scale
                            else:
                                out[offset:offset + n] += data[pos:pos + n]
                            pos += n
                            offset += n
                            remaining -= n
                        if finished:
                            ended.append((v["uid"], v["token"]))
                        else:
                            v["pos"] = pos
                            active.append(v)
                    if ended:
                        self._voices = active
                else:
                    gain = self._gain
                    rage = self._rage
            if rage:
                # Рейдж-режим: предельно громко и «грязно» (как в 1.0/1.1).
                out *= gain * RAGE_BOOST
                np.clip(out, -1.0, 1.0, out=out)
            elif gain != 1.0:
                out *= gain

            mixer = self._mixer
            if mixer.is_active:
                # Ключевое отличие от 1.1.0: даже без активных слотов голос
                # микрофона продолжает идти в виртуальный выход.
                try:
                    out = mixer.process(out, frames, self._rate)
                except Exception:
                    self._callback_errors += 1
                    np.clip(out, -1.0, 1.0, out=out)
            else:
                np.clip(out, -1.0, 1.0, out=out)
            outdata[:] = out
        except Exception:
            self._callback_errors += 1
            try:
                outdata.fill(0)
            except Exception:
                pass
        finally:
            try:
                dt = time.perf_counter() - t_start
                block_dur = frames / float(self._rate or 48000)
                if block_dur > 0:
                    self._callback_load = self._callback_load * 0.95 + (dt / block_dur) * 0.05
            except Exception:
                pass
        if ended and self.on_finished is not None:
            for uid, token in ended:
                try:
                    self.on_finished(uid, token)
                except Exception:
                    pass


class HotkeyFilter(QAbstractNativeEventFilter):
    """Ловит WM_HOTKEY от глобальных горячих клавиш."""

    def __init__(self, on_hotkey):
        super().__init__()
        self._on_hotkey = on_hotkey

    def nativeEventFilter(self, eventType, message):
        try:
            et = bytes(eventType)
        except Exception:
            et = eventType
        if et in (b"windows_generic_MSG", b"windows_dispatcher_MSG"):
            try:
                msg = wintypes.MSG.from_address(int(message))
            except Exception:
                return False, 0
            if msg.message == WM_HOTKEY:
                try:
                    self._on_hotkey(int(msg.wParam))
                except Exception:
                    pass
                return True, 0
        return False, 0


# --------------------------------------------------------------------------
# Оформление: палитры, темы, QSS
# --------------------------------------------------------------------------

GITHUB_PROFILE_URL = "https://github.com/vwagq"
GITHUB_REPO_URL = "https://github.com/vwagq/loudpad"
AUTHOR_FOOTER_TEXT = "Автор: vwagq  ·  github.com/vwagq"

_THEME_ORDER = ("dark", "light", "system", "winter")
_THEME_LABELS = {
    "dark": "Тёмная",
    "light": "Светлая",
    "system": "Системная",
    "winter": "❄ Зимняя",
}


def _hex_rgb(color: str) -> tuple[int, int, int]:
    s = color.strip().lstrip("#")
    if len(s) == 3:
        s = "".join(ch * 2 for ch in s)
    return int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16)


def _blend(c1: str, c2: str, t: float) -> str:
    """Смешивает два цвета: t=0 → c1, t=1 → c2."""
    r1, g1, b1 = _hex_rgb(c1)
    r2, g2, b2 = _hex_rgb(c2)
    t = max(0.0, min(1.0, t))
    r = int(round(r1 + (r2 - r1) * t))
    g = int(round(g1 + (g2 - g1) * t))
    b = int(round(b1 + (b2 - b1) * t))
    return f"#{r:02x}{g:02x}{b:02x}"


# Палитра в духе vwagq clicker: глубокий графит, карточки и лаймовый акцент.
_DARK_RAW = {
    "key": "dark",
    "winter": False,
    "bg": "#0a0f15",
    "card": "#121a23",
    "card_border": "#223141",
    "inset": "#0b121a",
    "pill": "#0d151e",
    "pill_border": "#283849",
    "stroke": "#3a536b",
    "divider": "#1c2a38",
    "hover": "#182531",
    "pressed": "#0b131c",
    "text": "#f1f5f9",
    "text_dim": "#8fa0b3",
    "text_faint": "#647588",
    "on_accent": "#0a1016",
    "accent": "#c7f24e",
    "accent_top": "#dbff6e",
    "accent_hover": "#d5fa6c",
    "accent_pressed": "#b1e23e",
    "accent_text": "#c7f24e",
    "coral": "#ff6471",
    "coral_top": "#ff8a94",
    "coral_pressed": "#e84f5d",
    "amber": "#ffc457",
    "amber_top": "#ffd98a",
    "ok": "#c7f24e",
    "info": "#9fb2c8",
    "warn": "#ffc457",
    "error": "#ff7b87",
    "menu_bg": "#111922",
    "author": "#3c4b5e",
    "slider_track": "#243543",
    "slider_ring": "#0a0f15",
    "check_color": "#0a1016",
    "arrow_color": "#8fa0b3",
    "logo_top": "#dbff6e",
    "logo_bottom": "#c7f24e",
    "logo_icon": "#0a1016",
    "shadow_rgba": (0, 0, 0, 60),
    "pad_bg": "#121a23",
    "pad_bg_hover": "#18242f",
    "pad_bg_down": "#0d151e",
    "pad_border": "#243547",
    "pad_border_hover": "#c7f24e",
    "pad_text": "#f1f5f9",
    "pad_hotkey_bg": "#1b2a38",
    "pad_hotkey_text": "#a9bbcf",
    "pad_loop": "#7d93a8",
    "pad_play_bg": "#16281f",
    "pad_play_border": "#c7f24e",
    "pad_play_text": "#f4ffe0",
    "pad_play_bar": "#c7f24e",
    "pad_play_bar_alpha": 170,
    "pad_play_hotkey_bg": "#233c28",
    "pad_play_hotkey_text": "#dcff9c",
    "pad_play_loop": "#c7f24e",
    "pad_capture_bg": "#2c2717",
    "pad_capture_border": "#ffc457",
    "pad_capture_text": "#ffe6ad",
    "pad_missing_bg": "#2a161c",
    "pad_missing_bg_hover": "#351b23",
    "pad_missing_border": "#a85d68",
    "pad_missing_text": "#ffb3bd",
    "pad_missing_sub": "#d98b95",
    "empty_bg": "#0d141c",
    "empty_bg_hover": "#131e28",
    "empty_border": "#2b3d4f",
    "empty_border_hover": "#5d7a94",
    "empty_plus": "#5f7690",
    "empty_plus_hover": "#c7f24e",
    "empty_text": "#586c82",
    "empty_text_hover": "#9fb2c8",
}

_LIGHT_RAW = {
    "key": "light",
    "winter": False,
    "bg": "#eef2f6",
    "card": "#ffffff",
    "card_border": "#d6e0ea",
    "inset": "#f5f8fb",
    "pill": "#ffffff",
    "pill_border": "#cbd7e3",
    "stroke": "#a9bccf",
    "divider": "#e3eaf1",
    "hover": "#eaf0f6",
    "pressed": "#dde6ef",
    "text": "#0f1a26",
    "text_dim": "#4f6278",
    "text_faint": "#7d91a7",
    "on_accent": "#0a1016",
    "accent": "#c7f24e",
    "accent_top": "#dbff6e",
    "accent_hover": "#d5fa6c",
    "accent_pressed": "#b1e23e",
    "accent_text": "#3f6b00",
    "coral": "#e04a56",
    "coral_top": "#ef6b76",
    "coral_pressed": "#c93c48",
    "amber": "#b96a00",
    "amber_top": "#d98a12",
    "ok": "#2f7d32",
    "info": "#4f6278",
    "warn": "#a35f00",
    "error": "#c5303d",
    "menu_bg": "#ffffff",
    "author": "#a3b3c4",
    "slider_track": "#d9e3ec",
    "slider_ring": "#ffffff",
    "check_color": "#0a1016",
    "arrow_color": "#4f6278",
    "logo_top": "#dbff6e",
    "logo_bottom": "#c7f24e",
    "logo_icon": "#0a1016",
    "shadow_rgba": (20, 40, 70, 26),
    "pad_bg": "#ffffff",
    "pad_bg_hover": "#f7fafd",
    "pad_bg_down": "#edf3f8",
    "pad_border": "#d6e0ea",
    "pad_border_hover": "#7b9a1f",
    "pad_text": "#0f1a26",
    "pad_hotkey_bg": "#edf2f7",
    "pad_hotkey_text": "#4f6278",
    "pad_loop": "#6a8098",
    "pad_play_bg": "#f0fad8",
    "pad_play_border": "#7da81e",
    "pad_play_text": "#1d3a00",
    "pad_play_bar": "#8fbf22",
    "pad_play_bar_alpha": 200,
    "pad_play_hotkey_bg": "#dff2b8",
    "pad_play_hotkey_text": "#2f5200",
    "pad_play_loop": "#4d7c00",
    "pad_capture_bg": "#fff4d6",
    "pad_capture_border": "#d99a12",
    "pad_capture_text": "#6a4600",
    "pad_missing_bg": "#fdecee",
    "pad_missing_bg_hover": "#fbe0e3",
    "pad_missing_border": "#dd8a93",
    "pad_missing_text": "#9b2c37",
    "pad_missing_sub": "#b45862",
    "empty_bg": "#f5f8fb",
    "empty_bg_hover": "#ffffff",
    "empty_border": "#c6d3e0",
    "empty_border_hover": "#7b9a1f",
    "empty_plus": "#8299b0",
    "empty_plus_hover": "#4d7c00",
    "empty_text": "#8299b0",
    "empty_text_hover": "#4f6278",
}

_WINTER_RAW = {
    "key": "winter",
    "winter": True,
    "bg": "#07121f",
    "card": "#0e2134",
    "card_border": "#2b5273",
    "inset": "#0a1a2b",
    "pill": "#0c1e31",
    "pill_border": "#2a4f6f",
    "stroke": "#3f6f92",
    "divider": "#1b3b57",
    "hover": "#153450",
    "pressed": "#0a1b2e",
    "text": "#eef8ff",
    "text_dim": "#9abdd8",
    "text_faint": "#6b93b2",
    "on_accent": "#05131f",
    "accent": "#8fe6ff",
    "accent_top": "#c6f4ff",
    "accent_hover": "#a9edff",
    "accent_pressed": "#66cdee",
    "accent_text": "#9feaff",
    "coral": "#ff7b8a",
    "coral_top": "#ffa0ab",
    "coral_pressed": "#e55f70",
    "amber": "#ffd27a",
    "amber_top": "#ffe3a8",
    "ok": "#9feaff",
    "info": "#9abdd8",
    "warn": "#ffd27a",
    "error": "#ff8a98",
    "menu_bg": "#0d2033",
    "author": "#3b5f7d",
    "slider_track": "#1f4261",
    "slider_ring": "#07121f",
    "check_color": "#05131f",
    "arrow_color": "#9abdd8",
    "logo_top": "#c6f4ff",
    "logo_bottom": "#8fe6ff",
    "logo_icon": "#05131f",
    "shadow_rgba": (0, 8, 20, 90),
    "pad_bg": "#10273d",
    "pad_bg_hover": "#163553",
    "pad_bg_down": "#0b1e31",
    "pad_border": "#3a6b8f",
    "pad_border_hover": "#c6f4ff",
    "pad_text": "#f0fbff",
    "pad_hotkey_bg": "#1b3f5e",
    "pad_hotkey_text": "#bfe2f8",
    "pad_loop": "#8fb9d8",
    "pad_play_bg": "#123e52",
    "pad_play_border": "#8fe6ff",
    "pad_play_text": "#effdff",
    "pad_play_bar": "#8fe6ff",
    "pad_play_bar_alpha": 190,
    "pad_play_hotkey_bg": "#1b5570",
    "pad_play_hotkey_text": "#d6f7ff",
    "pad_play_loop": "#c6f4ff",
    "pad_capture_bg": "#3a3420",
    "pad_capture_border": "#ffd27a",
    "pad_capture_text": "#fff0c9",
    "pad_missing_bg": "#3a2230",
    "pad_missing_bg_hover": "#472a3a",
    "pad_missing_border": "#c8808f",
    "pad_missing_text": "#ffc5cf",
    "pad_missing_sub": "#e3a0ad",
    "empty_bg": "#0b1e32",
    "empty_bg_hover": "#12304b",
    "empty_border": "#35648a",
    "empty_border_hover": "#9feaff",
    "empty_plus": "#7fb2d4",
    "empty_plus_hover": "#c6f4ff",
    "empty_text": "#6f9cbd",
    "empty_text_hover": "#b4d8f0",
}


def _finalize_theme(raw: dict) -> dict:
    p = dict(raw)
    card = p["card"]
    p["amber_soft"] = _blend(card, p["amber"], 0.13)
    p["amber_soft_hover"] = _blend(card, p["amber"], 0.20)
    p["amber_border"] = _blend(card, p["amber"], 0.46)
    p["coral_soft"] = _blend(card, p["coral"], 0.15)
    p["accent_soft"] = _blend(card, p["accent"], 0.16)
    p["accent_border"] = _blend(card, p["accent"], 0.46)
    p["bind_bg"] = _blend(card, p["accent"], 0.20)
    p["bind_text"] = p["accent_text"]
    return p


THEMES = {
    "dark": _finalize_theme(_DARK_RAW),
    "light": _finalize_theme(_LIGHT_RAW),
    "winter": _finalize_theme(_WINTER_RAW),
}
_ACTIVE_PALETTE = THEMES["dark"]


def _resolve_theme(mode: str) -> str:
    """Какая палитра реально применяется для выбранного режима темы."""
    if mode == "system":
        return _system_color_scheme()
    if mode in ("dark", "light", "winter"):
        return mode
    return "dark"


def _system_color_scheme() -> str:
    """Светлая или тёмная тема Windows (для режима «Системная»)."""
    if os.name == "nt":
        try:
            import winreg
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
            ) as key:
                value, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")
            return "light" if int(value) else "dark"
        except Exception:
            pass
    app = QApplication.instance()
    if app is not None:
        try:
            scheme = app.styleHints().colorScheme()
            if scheme == Qt.ColorScheme.Light:
                return "light"
            if scheme == Qt.ColorScheme.Dark:
                return "dark"
        except Exception:
            pass
    return "dark"


def _theme_description(mode: str, resolved: str = "") -> str:
    if mode == "dark":
        return "Тёмная тема в стиле vwagq clicker: глубокий графитовый фон, карточки и лаймовый акцент."
    if mode == "light":
        return "Светлая тема: светлый фон, тёмный текст и тот же лаймовый акцент."
    if mode == "system":
        now = "светлая" if resolved == "light" else "тёмная"
        return f"Системная тема: следует за оформлением Windows и переключается автоматически (сейчас {now})."
    if mode == "winter":
        return "Зимняя тема: падающий снег, сугробы и сосульки на кнопках, иней по краям окна — интерфейс словно замёрз. ❄"
    return ""


def _status_color(kind: str) -> str:
    p = _ACTIVE_PALETTE
    return p.get(kind, p["info"])


QSS_TEMPLATE = """
QWidget#central { background-color: $bg; }
QDialog { background-color: $bg; }
QDialog#promoDialog { background-color: $bg; }
QLabel { color: $text_dim; font-size: 12px; }
QLabel#brand { color: $text; font-size: 22px; font-weight: 800; }
QLabel#brandSub { color: $text_faint; font-size: 10px; font-weight: 600; }
QLabel#title { color: $text; font-size: 20px; font-weight: 800; }
QLabel#muted { color: $text_dim; font-size: 12px; }
QLabel#hint { color: $text_faint; font-size: 11px; }
QLabel#warnHint { color: $warn; font-size: 11px; }
QLabel#status { font-size: 12px; color: $info; padding-top: 2px; }
QLabel#author { color: $author; font-size: 10px; font-weight: 600; padding-top: 0px; }
QLabel#value { color: $accent_text; font-size: 12px; font-weight: 700; }
QLabel#sectionTitle { color: $text; font-size: 13px; font-weight: 700; }
QLabel#colHeader { color: $text_faint; font-size: 11px; font-weight: 600; }
QLabel#rowNum {
    background-color: $pill; color: $text_dim; border-radius: 7px;
    font-weight: 700; font-size: 11px; padding: 3px 0px;
}
QLabel#promoWhere {
    background-color: $pill; border: 1px solid $pill_border; border-radius: 10px;
    padding: 9px 12px; color: $text; font-size: 12px;
}
QLabel#promoFlake {
    background-color: $accent_soft; border: 1px solid $accent_border; border-radius: 14px;
    color: $accent_text; font-size: 26px; font-weight: 700;
}
QLabel#promoText { color: $text_dim; font-size: 12px; }

QFrame#card, QFrame#promoCard {
    background-color: $card; border: 1px solid $card_border; border-radius: 16px;
}
QFrame#slotRow {
    background-color: $inset; border: 1px solid $divider; border-radius: 10px;
}
QFrame#slotRowCapture {
    background-color: $amber_soft; border: 1px solid $amber; border-radius: 10px;
}

QComboBox {
    background-color: $inset; border: 1px solid $pill_border; border-radius: 10px;
    padding: 6px 12px; color: $text; font-size: 12px; min-height: 20px;
}
QComboBox:hover { border-color: $stroke; background-color: $hover; }
QComboBox:focus { border-color: $accent; }
QComboBox::drop-down { border: none; width: 30px; }
$arrow_rule
QComboBox QAbstractItemView {
    background-color: $menu_bg; color: $text; border: 1px solid $pill_border;
    outline: 0; padding: 5px; selection-background-color: $accent;
    selection-color: $on_accent;
}

QPushButton {
    background-color: $pill; border: 1px solid $pill_border; border-radius: 9px;
    padding: 6px 14px; color: $text; font-size: 12px; font-weight: 600;
}
QPushButton:hover { background-color: $hover; border-color: $stroke; }
QPushButton:pressed { background-color: $pressed; }
QPushButton:disabled { color: $text_faint; border-color: $divider; background-color: $inset; }
QPushButton#iconBtn {
    padding: 0px; font-family: "Segoe UI Symbol"; font-size: 17px; font-weight: 400;
    min-width: 34px; max-width: 34px; min-height: 34px; max-height: 34px; border-radius: 10px;
}
QPushButton#iconBtn:hover { border-color: $accent; color: $accent_text; background-color: $hover; }
QPushButton#stopBtn:hover { background-color: $coral_soft; border-color: $coral; color: $coral; }
QPushButton#rageBtn { color: $amber; border-color: $amber_border; background-color: $amber_soft; }
QPushButton#rageBtn:hover { border-color: $amber; color: $amber_top; background-color: $amber_soft_hover; }
QPushButton#rageBtn:checked { background-color: $coral; border: 1px solid $coral_top; color: $on_accent; }
QPushButton#rageBtn:checked:hover { background-color: $coral_top; border-color: $coral_top; color: $on_accent; }
QPushButton#rowBtn { padding: 5px 10px; font-size: 11px; }
QPushButton#rowBtn:disabled { color: $text_faint; border-color: $divider; background-color: $inset; }
QPushButton#primaryBtn {
    background-color: $accent; border: 1px solid $accent_top; color: $on_accent;
    font-weight: 700; padding: 8px 16px; border-radius: 10px;
}
QPushButton#primaryBtn:hover { background-color: $accent_hover; border-color: $accent_top; color: $on_accent; }
QPushButton#primaryBtn:pressed { background-color: $accent_pressed; color: $on_accent; }
QPushButton#linkBtn { color: $accent_text; border-color: $accent_border; background-color: $accent_soft; }
QPushButton#linkBtn:hover { background-color: $accent_soft; border-color: $accent; color: $accent_text; }
QPushButton#segBtn {
    background-color: $pill; border: 1px solid $pill_border; border-radius: 9px;
    padding: 7px 10px; color: $text_dim; font-weight: 600;
}
QPushButton#segBtn:hover { background-color: $hover; color: $text; border-color: $stroke; }
QPushButton#segBtn:checked { background-color: $accent; border: 1px solid $accent_top; color: $on_accent; font-weight: 700; }
QPushButton#segBtn:checked:hover { background-color: $accent_hover; color: $on_accent; border-color: $accent_top; }

QScrollArea#settingsScroll {
    background-color: $inset; border: 1px solid $card_border; border-radius: 12px;
}
QScrollArea#settingsScroll > QWidget > QWidget { background-color: $inset; }
QWidget#settingsList { background-color: $inset; }
QScrollBar:vertical { background: transparent; width: 10px; margin: 4px 2px 4px 0px; }
QScrollBar::handle:vertical { background: $stroke; min-height: 30px; border-radius: 4px; }
QScrollBar::handle:vertical:hover { background: $accent; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0px; }
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: transparent; }

QCheckBox { color: $text; font-size: 12px; font-weight: 600; spacing: 8px; }
QCheckBox:disabled { color: $text_faint; }
QCheckBox::indicator {
    width: 16px; height: 16px; border: 1px solid $stroke; border-radius: 5px;
    background: $inset;
}
QCheckBox::indicator:hover { border-color: $accent; }
QCheckBox::indicator:checked { background: $accent; border-color: $accent; image: url($check); }
QCheckBox::indicator:disabled { background: $inset; border-color: $divider; }

QSlider::groove:horizontal { height: 5px; background: $slider_track; border-radius: 2px; }
QSlider::sub-page:horizontal { background: $accent; border-radius: 2px; }
QSlider::handle:horizontal {
    width: 14px; height: 14px; margin: -6px 0; border-radius: 8px;
    background: $accent; border: 2px solid $slider_ring;
}
QSlider::handle:horizontal:hover { background: $accent_hover; }

QMenu {
    background-color: $menu_bg; color: $text; border: 1px solid $pill_border;
    padding: 6px;
}
QMenu::item { padding: 7px 24px 7px 28px; border-radius: 6px; }
QMenu::item:selected { background-color: $accent; color: $on_accent; }
QMenu::item:disabled { color: $text_faint; }
QMenu::separator { height: 1px; background: $divider; margin: 5px 8px; }
QMenu::indicator {
    width: 13px; height: 13px; left: 8px;
    border: 1px solid $stroke; border-radius: 4px; background: $inset;
}
QMenu::indicator:checked { background: $accent; border-color: $accent; image: url($check); }

QTabWidget#mainTabs::pane { border: none; background: transparent; top: -1px; }
QTabWidget#mainTabs::tab-bar { alignment: left; }
QTabWidget#mainTabs QTabBar::tab {
    background-color: $pill; border: 1px solid $pill_border; border-radius: 9px;
    padding: 7px 18px; margin-right: 6px; color: $text_dim; font-size: 12px; font-weight: 600;
}
QTabWidget#mainTabs QTabBar::tab:hover { background-color: $hover; color: $text; border-color: $stroke; }
QTabWidget#mainTabs QTabBar::tab:selected {
    background-color: $accent; border: 1px solid $accent_top; color: $on_accent; font-weight: 700;
}
QTabWidget#mainTabs QTabBar::tab:selected:hover { background-color: $accent_hover; color: $on_accent; }
QWidget#tabPage, QWidget#mixerPanel, QWidget#mixerScrollContent { background: transparent; }
QScrollArea#mixerScroll { background: transparent; border: none; }
QScrollArea#mixerScroll > QWidget > QWidget { background: transparent; }
QFrame#mixerCard {
    background-color: $card; border: 1px solid $card_border; border-radius: 16px;
}
QFrame#mixerSub {
    background-color: $inset; border: 1px solid $divider; border-radius: 10px;
}
QLabel#mixerValue { color: $accent_text; font-size: 12px; font-weight: 700; }

QToolTip {
    background-color: $menu_bg; color: $text; border: 1px solid $pill_border; padding: 5px 8px;
}
"""


def _prepare_arrow_image(color: str = "#8fa0b3", theme_key: str = "dark") -> str:
    """Рисует стрелку для выпадающего списка и сохраняет её во временную папку."""
    path = os.path.join(tempfile.gettempdir(), f"loudpad_arrow_{theme_key}.png")
    try:
        pm = QPixmap(48, 48)
        pm.fill(Qt.GlobalColor.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        pen = QPen(QColor(color), 5.0)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        p.setPen(pen)
        chevron = QPainterPath()
        chevron.moveTo(13.0, 18.0)
        chevron.lineTo(24.0, 30.0)
        chevron.lineTo(35.0, 18.0)
        p.drawPath(chevron)
        p.end()
        if pm.save(path, "PNG"):
            return path
    except Exception:
        pass
    return ""


def _prepare_check_image(color: str = "#0a1016", theme_key: str = "dark") -> str:
    """Рисует галочку для чекбоксов и меню."""
    path = os.path.join(tempfile.gettempdir(), f"loudpad_check_{theme_key}.png")
    try:
        pm = QPixmap(48, 48)
        pm.fill(Qt.GlobalColor.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        pen = QPen(QColor(color), 6.0)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        p.setPen(pen)
        tick = QPainterPath()
        tick.moveTo(10.0, 25.0)
        tick.lineTo(20.0, 35.0)
        tick.lineTo(38.0, 14.0)
        p.drawPath(tick)
        p.end()
        if pm.save(path, "PNG"):
            return path
    except Exception:
        pass
    return ""


def _app_qss(theme: str = "dark") -> str:
    p = THEMES.get(theme, THEMES["dark"])
    arrow = _prepare_arrow_image(p["arrow_color"], p["key"])
    rule = ""
    if arrow:
        rule = 'QComboBox::down-arrow { image: url("%s"); width: 12px; height: 12px; }' % (
            arrow.replace("\\", "/")
        )
    check = _prepare_check_image(p["check_color"], p["key"])
    check_rule = check.replace("\\", "/") if check else ""
    mapping = dict(p)
    mapping["arrow_rule"] = rule
    mapping["check"] = check_rule
    return Template(QSS_TEMPLATE).substitute(mapping)


def _build_palette(p: dict) -> QPalette:
    pal = QPalette()
    role = QPalette.ColorRole
    colors = {
        role.Window: p["bg"],
        role.WindowText: p["text"],
        role.Base: p["inset"],
        role.AlternateBase: p["card"],
        role.Text: p["text"],
        role.Button: p["pill"],
        role.ButtonText: p["text"],
        role.BrightText: p["accent_top"],
        role.Highlight: p["accent"],
        role.HighlightedText: p["on_accent"],
        role.ToolTipBase: p["menu_bg"],
        role.ToolTipText: p["text"],
        role.PlaceholderText: p["text_faint"],
        role.Link: p["accent_text"],
        role.Light: p["hover"],
        role.Midlight: p["card_border"],
        role.Mid: p["stroke"],
        role.Dark: p["divider"],
    }
    for r, c in colors.items():
        pal.setColor(r, QColor(c))
    for r in (role.WindowText, role.Text, role.ButtonText):
        pal.setColor(QPalette.ColorGroup.Disabled, r, QColor(p["text_faint"]))
    return pal


def _dark_palette() -> QPalette:
    return _build_palette(THEMES["dark"])


def _make_logo_pixmap(size: int = 34, palette: dict | None = None) -> QPixmap:
    """Лаймовая плитка с буквой L — как логотип в шапке vwagq clicker."""
    p = palette or _ACTIVE_PALETTE
    scale = 2
    pm = QPixmap(size * scale, size * scale)
    pm.setDevicePixelRatio(scale)
    pm.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pm)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setPen(Qt.PenStyle.NoPen)
    s = float(size)
    rect = QRectF(0.5, 0.5, s - 1.0, s - 1.0)
    grad = QLinearGradient(rect.topLeft(), rect.bottomRight())
    grad.setColorAt(0.0, QColor(p["logo_top"]))
    grad.setColorAt(1.0, QColor(p["logo_bottom"]))
    path = QPainterPath()
    path.addRoundedRect(rect, s * 0.30, s * 0.30)
    painter.fillPath(path, QBrush(grad))
    font = QFont("Segoe UI")
    font.setPixelSize(max(10, int(round(s * 0.56))))
    font.setBold(True)
    painter.setFont(font)
    painter.setPen(QColor(p["logo_icon"]))
    painter.drawText(rect, int(Qt.AlignmentFlag.AlignCenter), "L")
    painter.end()
    return pm


def _make_app_icon() -> QIcon:
    return QIcon(_make_logo_pixmap(64, THEMES["dark"]))


# --------------------------------------------------------------------------
# Зимняя тема: снегопад, иней и сосульки поверх окна
# --------------------------------------------------------------------------

class SnowOverlay(QWidget):
    """Полупрозрачный слой поверх окна: иней, сосульки и падающий снег.

    Не принимает мышь и клавиатуру — только рисует поверх интерфейса.
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._rng = random.Random(20261226)
        self._flakes: list[dict] = []
        self._last_tick = time.monotonic()
        self._phase = 0.0
        self._frost_cache: QPixmap | None = None
        self._frost_size = (0, 0)
        self._timer = QTimer(self)
        self._timer.setInterval(33)
        self._timer.timeout.connect(self._step)
        self.hide()

    def is_running(self) -> bool:
        return self._timer.isActive()

    def start(self):
        w = max(1, self.width())
        h = max(1, self.height())
        if not self._flakes:
            self._seed(w, h)
        self._last_tick = time.monotonic()
        self._timer.start()
        self.show()
        self.raise_()

    def stop(self):
        self._timer.stop()
        self._flakes = []
        self.hide()

    def refresh_geometry(self):
        parent = self.parentWidget()
        if parent is not None:
            self.setGeometry(parent.rect())
        if self._timer.isActive():
            self.raise_()

    def _seed(self, w: int, h: int):
        rng = random.Random(20261226)
        count = max(26, min(84, int(w * h / 10500)))
        flakes = []
        for _ in range(count):
            depth = rng.random()
            radius = 0.9 + depth * 2.3
            flakes.append({
                "x": rng.uniform(0, w),
                "y": rng.uniform(-h * 0.2, h),
                "r": radius,
                "speed": 16.0 + depth * 58.0,
                "sway": 8.0 + depth * 24.0,
                "phase": rng.uniform(0.0, 6.283),
                "freq": 0.35 + rng.uniform(0.0, 0.5),
                "alpha": int(64 + depth * 126),
                "crystal": rng.random() < 0.26,
                "spin": rng.uniform(-1.5, 1.5),
                "ang": rng.uniform(0.0, 3.14),
            })
        self._flakes = flakes

    def resizeEvent(self, event):
        super().resizeEvent(event)
        w = max(1, self.width())
        h = max(1, self.height())
        if self._flakes:
            for f in self._flakes:
                f["x"] = min(float(w), max(0.0, f["x"] % max(1.0, float(w))))
                f["y"] = min(float(h), max(0.0, f["y"] % max(1.0, float(h))))
        elif self._timer.isActive():
            self._seed(w, h)

    def _step(self):
        now = time.monotonic()
        dt = max(0.0, min(0.08, now - self._last_tick))
        self._last_tick = now
        w = max(1, self.width())
        h = max(1, self.height())
        self._phase += dt
        for f in self._flakes:
            f["y"] += f["speed"] * dt
            f["x"] += math.sin(self._phase * f["freq"] + f["phase"]) * f["sway"] * dt
            f["ang"] += f["spin"] * dt
            if f["y"] - f["r"] > h + 4:
                f["y"] = -f["r"] - 4
                f["x"] = self._rng.uniform(0, w)
            if f["x"] < -6:
                f["x"] = w + 5
            elif f["x"] > w + 6:
                f["x"] = -5
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        w = float(self.width())
        h = float(self.height())
        if w <= 1.0 or h <= 1.0:
            return
        # Иней и сосульки статичны — рисуем их один раз в кэш-картинку,
        # а каждый кадр перерисовываем только падающий снег.
        size = (self.width(), self.height())
        if self._frost_cache is None or self._frost_size != size:
            dpr = self.devicePixelRatioF() or 1.0
            pm = QPixmap(int(w * dpr), int(h * dpr))
            pm.setDevicePixelRatio(dpr)
            pm.fill(Qt.GlobalColor.transparent)
            fp = QPainter(pm)
            fp.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            self._paint_frost(fp, w, h)
            fp.end()
            self._frost_cache = pm
            self._frost_size = size
        painter.drawPixmap(0, 0, self._frost_cache)
        self._paint_snow(painter, w, h)

    def _paint_frost(self, painter: QPainter, w: float, h: float):
        # Морозное свечение по углам
        corners = ((0.0, 0.0), (w, 0.0), (0.0, h), (w, h))
        for cx, cy in corners:
            grad = QRadialGradient(cx, cy, 190.0)
            grad.setColorAt(0.0, QColor(206, 238, 255, 46))
            grad.setColorAt(0.45, QColor(160, 214, 248, 18))
            grad.setColorAt(1.0, QColor(160, 214, 248, 0))
            painter.fillRect(QRectF(0.0, 0.0, w, h), QBrush(grad))

        # Ледяные кристаллы-лучи в углах
        rng = random.Random(4242)
        for cx, cy, sx, sy in ((0.0, 0.0, 1.0, 1.0), (w, 0.0, -1.0, 1.0),
                               (0.0, h, 1.0, -1.0), (w, h, -1.0, -1.0)):
            for _ in range(7):
                ang = rng.uniform(0.10, 1.35)
                length = rng.uniform(34.0, 108.0)
                half_w = rng.uniform(1.2, 3.4)
                dx = sx * math.cos(ang) * length
                dy = sy * math.sin(ang) * length
                nx = -math.sin(ang) * half_w
                ny = math.cos(ang) * half_w
                shard = QPainterPath()
                shard.moveTo(cx, cy)
                shard.lineTo(cx + dx + nx * sx, cy + dy + ny * sy)
                shard.lineTo(cx + dx - nx * sx, cy + dy - ny * sy)
                shard.closeSubpath()
                alpha = int(rng.uniform(26, 62))
                painter.fillPath(shard, QColor(218, 243, 255, alpha))
            ring_pen = QPen(QColor(214, 242, 255, 42), 1.2)
            painter.setPen(ring_pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawArc(QRectF(cx - 64.0, cy - 64.0, 128.0, 128.0), 0, 5760)

        # Снежная кромка и сосульки по верхнему краю окна
        top = QLinearGradient(0.0, 0.0, 0.0, 5.0)
        top.setColorAt(0.0, QColor(236, 250, 255, 120))
        top.setColorAt(1.0, QColor(200, 234, 255, 0))
        painter.fillRect(QRectF(0.0, 0.0, w, 5.0), QBrush(top))
        x = 4.0
        while x < w - 4.0:
            iw = rng.uniform(5.0, 11.0)
            il = rng.uniform(6.0, 24.0)
            ic = QPainterPath()
            ic.moveTo(x - iw / 2.0, 0.0)
            ic.lineTo(x + iw / 2.0, 0.0)
            ic.lineTo(x + rng.uniform(-1.0, 1.0), il)
            ic.closeSubpath()
            ig = QLinearGradient(x, 0.0, x, il)
            ig.setColorAt(0.0, QColor(226, 246, 255, 175))
            ig.setColorAt(1.0, QColor(170, 222, 255, 40))
            painter.fillPath(ic, QBrush(ig))
            x += rng.uniform(17.0, 40.0)

        # Тонкий снежный наст по нижнему краю
        drift = QPainterPath()
        drift.moveTo(0.0, h + 1.0)
        drift.lineTo(0.0, h - 5.0)
        steps = max(4, int(w // 46))
        seg = w / steps
        for i in range(steps):
            x0 = i * seg
            depth = 3.0 + 3.0 * math.sin(i * 1.7) + rng.uniform(0.0, 2.0)
            drift.cubicTo(x0 + seg * 0.30, h - 5.0 - depth, x0 + seg * 0.70, h - 5.0 - depth, x0 + seg, h - 5.0)
        drift.lineTo(w, h + 1.0)
        drift.closeSubpath()
        bottom = QLinearGradient(0.0, h - 12.0, 0.0, h)
        bottom.setColorAt(0.0, QColor(232, 248, 255, 110))
        bottom.setColorAt(1.0, QColor(190, 230, 255, 60))
        painter.fillPath(drift, QBrush(bottom))

    def _paint_snow(self, painter: QPainter, w: float, h: float):
        painter.setPen(Qt.PenStyle.NoPen)
        for f in self._flakes:
            x = f["x"]
            y = f["y"]
            r = f["r"]
            alpha = f["alpha"]
            if f["crystal"]:
                painter.setPen(QPen(QColor(240, 250, 255, min(255, alpha + 30)), 1.1))
                for k in range(3):
                    a = f["ang"] + k * math.pi / 3.0
                    dx = math.cos(a) * r * 2.1
                    dy = math.sin(a) * r * 2.1
                    painter.drawLine(QPointF(x - dx, y - dy), QPointF(x + dx, y + dy))
                painter.setPen(Qt.PenStyle.NoPen)
            else:
                painter.setBrush(QColor(210, 236, 255, alpha // 4))
                painter.drawEllipse(QPointF(x, y), r * 1.9, r * 1.9)
                painter.setBrush(QColor(248, 253, 255, alpha))
                painter.drawEllipse(QPointF(x, y), r, r)


class PadButton(QAbstractButton):
    """Кнопка-слот с собственной отрисовкой (поддерживает все темы и зимний декор)."""

    def __init__(self, slot: int, parent=None):
        super().__init__(parent)
        self.slot = slot
        self.title = ""
        self.hotkey = ""
        self.loop = False
        self.empty = True
        self.missing = False
        self.playing = False
        self.capturing = False
        self.progress = 0.0
        self._hover = False
        self.setMinimumSize(150, 96)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.setToolTip("Нажмите, чтобы выбрать звук")

    def enterEvent(self, event):
        self._hover = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._hover = False
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, event):
        p = _ACTIVE_PALETTE
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        rect = QRectF(self.rect()).adjusted(1.5, 1.5, -1.5, -1.5)
        path = QPainterPath()
        path.addRoundedRect(rect, 14.0, 14.0)
        hovered = self._hover or self.underMouse()
        winter = bool(p.get("winter"))

        if self.empty:
            self._paint_empty(painter, rect, path, hovered, p, winter)
            return

        if self.playing:
            fill = QColor(p["pad_play_bg"])
            border, bw = QColor(p["pad_play_border"]), 1.6
        elif self.capturing:
            fill = QColor(p["pad_capture_bg"])
            border, bw = QColor(p["pad_capture_border"]), 1.6
        elif self.missing:
            fill = QColor(p["pad_missing_bg_hover"] if hovered else p["pad_missing_bg"])
            border, bw = QColor(p["pad_missing_border"]), 1.3
        else:
            if self.isDown():
                fill = QColor(p["pad_bg_down"])
            elif hovered:
                fill = QColor(p["pad_bg_hover"])
            else:
                fill = QColor(p["pad_bg"])
            border, bw = (QColor(p["pad_border_hover"]) if hovered else QColor(p["pad_border"])), 1.3

        # Мягкая тень под карточкой слота
        sh = p.get("shadow_rgba")
        if sh and not self.isDown():
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(*sh))
            painter.drawRoundedRect(rect.adjusted(0.5, 2.5, -0.5, 2.5), 14.0, 14.0)

        painter.fillPath(path, fill)
        if winter:
            # «Замёрзшее стекло»: светлый блик сверху и холодное затемнение снизу
            frost = QLinearGradient(rect.topLeft(), rect.bottomLeft())
            frost.setColorAt(0.0, QColor(196, 238, 255, 52))
            frost.setColorAt(0.42, QColor(196, 238, 255, 0))
            frost.setColorAt(1.0, QColor(2, 12, 26, 64))
            painter.fillPath(path, QBrush(frost))
        painter.setPen(QPen(border, bw))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawPath(path)

        if self.playing and self.progress > 0.0:
            clip = QPainterPath()
            clip.addRoundedRect(rect.adjusted(2.0, 2.0, -2.0, -2.0), 12.0, 12.0)
            painter.save()
            painter.setClipPath(clip)
            w = rect.width() * max(0.0, min(1.0, self.progress))
            bar = QColor(p["pad_play_bar"])
            bar.setAlpha(int(p.get("pad_play_bar_alpha", 170)))
            painter.fillRect(
                QRectF(rect.left(), rect.bottom() - 6.0, w, 6.0),
                bar,
            )
            painter.restore()

        if winter:
            self._paint_snow_cap(painter, rect, path, intensity=1.0)

        # Название звука
        title_font = QFont(self.font())
        title_font.setPointSizeF(10.5)
        title_font.setBold(True)
        painter.setFont(title_font)
        fm = QFontMetrics(title_font)
        elided = fm.elidedText(self.title, Qt.TextElideMode.ElideRight, max(10, int(rect.width()) - 20))
        title_top = rect.center().y() - 13.0 - (8.0 if self.missing else 0.0)
        if self.playing:
            painter.setPen(QColor(p["pad_play_text"]))
        elif self.capturing:
            painter.setPen(QColor(p["pad_capture_text"]))
        elif self.missing:
            painter.setPen(QColor(p["pad_missing_text"]))
        else:
            painter.setPen(QColor(p["pad_text"]))
        painter.drawText(
            QRectF(rect.left() + 10.0, title_top, rect.width() - 20.0, 26.0),
            int(Qt.AlignmentFlag.AlignCenter), elided,
        )

        if self.missing:
            small = QFont(self.font())
            small.setPointSizeF(8.0)
            painter.setFont(small)
            painter.setPen(QColor(p["pad_missing_sub"]))
            painter.drawText(
                QRectF(rect.left() + 6.0, title_top + 26.0, rect.width() - 12.0, 18.0),
                int(Qt.AlignmentFlag.AlignCenter), "файл не найден — нажмите",
            )

        # Бейдж горячей клавиши
        if self.hotkey:
            key_font = QFont(self.font())
            key_font.setPointSizeF(7.5)
            key_font.setBold(True)
            kfm = QFontMetrics(key_font)
            tw = kfm.horizontalAdvance(self.hotkey)
            pill = QRectF(rect.left() + 9.0, rect.top() + 9.0, max(24.0, tw + 14.0), 19.0)
            pill_path = QPainterPath()
            pill_path.addRoundedRect(pill, 6.0, 6.0)
            painter.fillPath(
                pill_path,
                QColor(p["pad_play_hotkey_bg"] if self.playing else p["pad_hotkey_bg"]),
            )
            painter.setFont(key_font)
            painter.setPen(QColor(p["pad_play_hotkey_text"] if self.playing else p["pad_hotkey_text"]))
            painter.drawText(pill, int(Qt.AlignmentFlag.AlignCenter), self.hotkey)

        # Значок повтора
        if self.loop:
            loop_font = QFont(self.font())
            loop_font.setPointSizeF(11.5)
            loop_font.setBold(True)
            painter.setFont(loop_font)
            painter.setPen(QColor(p["pad_play_loop"] if self.playing else p["pad_loop"]))
            painter.drawText(
                QRectF(rect.right() - 28.0, rect.top() + 5.0, 20.0, 22.0),
                int(Qt.AlignmentFlag.AlignCenter), "↻",
            )

        if self.capturing:
            small = QFont(self.font())
            small.setPointSizeF(8.0)
            small.setItalic(True)
            painter.setFont(small)
            painter.setPen(QColor(p["pad_capture_border"]))
            painter.drawText(
                QRectF(rect.left() + 8.0, rect.bottom() - 24.0, rect.width() - 16.0, 18.0),
                int(Qt.AlignmentFlag.AlignCenter), "нажмите клавишу…",
            )

    def _paint_snow_cap(self, painter: QPainter, rect: QRectF, path: QPainterPath,
                        intensity: float = 1.0):
        """Сугроб со снегом и сосульками на верхней кромке слота."""
        painter.save()
        painter.setClipPath(path)
        left, right, top = rect.left(), rect.right(), rect.top()
        w = right - left
        h = max(10.0, min(21.0, 11.0 + rect.height() * 0.06)) * intensity
        snow = QPainterPath()
        snow.moveTo(left - 1.0, top - 1.0)
        snow.lineTo(left - 1.0, top + h * 0.42)
        n = 5
        seg = w / n
        bumps = (0.0, 0.34, 0.12, 0.44, 0.18)
        for i in range(n):
            x0 = left + i * seg
            x1 = x0 + seg
            d = h * (0.92 + bumps[i % len(bumps)])
            c1 = x0 + seg * 0.28
            c2 = x0 + seg * 0.72
            end_y = top + h * (0.42 + 0.10 * ((i + 1) % 2))
            snow.cubicTo(c1, top + d + 5.0, c2, top + d + 5.0, x1, end_y)
        snow.lineTo(right + 1.0, top - 1.0)
        snow.closeSubpath()
        grad = QLinearGradient(0.0, top, 0.0, top + h + 12.0)
        grad.setColorAt(0.0, QColor(252, 255, 255, 248))
        grad.setColorAt(0.52, QColor(214, 240, 255, 238))
        grad.setColorAt(1.0, QColor(158, 210, 243, 180))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.fillPath(snow, QBrush(grad))

        # Сосульки под снежной шапкой
        if intensity >= 0.9:
            icicles = ((0.13, 6.0, 9.0), (0.31, 4.5, 14.0), (0.52, 7.0, 8.0),
                       (0.71, 4.0, 13.0), (0.87, 5.5, 7.0))
            for fx, iw, il in icicles:
                cx = left + w * fx
                base_y = top + h * 0.84
                ic = QPainterPath()
                ic.moveTo(cx - iw / 2.0, base_y)
                ic.lineTo(cx + iw / 2.0, base_y)
                ic.lineTo(cx + 0.6, base_y + il)
                ic.closeSubpath()
                ig = QLinearGradient(cx, base_y, cx, base_y + il)
                ig.setColorAt(0.0, QColor(230, 247, 255, 200))
                ig.setColorAt(1.0, QColor(166, 220, 255, 70))
                painter.fillPath(ic, QBrush(ig))

        # Небольшие сугробы в нижних углах слота
        for side in (0, 1):
            drift = QPainterPath()
            base = rect.bottom() + 1.0
            span = min(46.0, w * 0.26)
            dh = 6.0 + rect.height() * 0.03
            if side == 0:
                x0 = left - 1.0
                drift.moveTo(x0, base)
                drift.lineTo(x0, base - dh * 0.55)
                drift.cubicTo(x0 + span * 0.25, base - dh * 1.6, x0 + span * 0.65, base - dh * 0.15, x0 + span, base)
            else:
                x1 = right + 1.0
                drift.moveTo(x1, base)
                drift.lineTo(x1, base - dh * 0.55)
                drift.cubicTo(x1 - span * 0.25, base - dh * 1.6, x1 - span * 0.65, base - dh * 0.15, x1 - span, base)
            drift.closeSubpath()
            dg = QLinearGradient(0.0, base - dh * 1.7, 0.0, base)
            dg.setColorAt(0.0, QColor(246, 252, 255, 225))
            dg.setColorAt(1.0, QColor(176, 222, 248, 150))
            painter.fillPath(drift, QBrush(dg))
        painter.restore()

    def _paint_empty(self, painter: QPainter, rect: QRectF, path: QPainterPath,
                     hovered: bool, p: dict, winter: bool):
        sh = p.get("shadow_rgba")
        if sh:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(sh[0], sh[1], sh[2], int(sh[3] * 0.5)))
            painter.drawRoundedRect(rect.adjusted(0.5, 2.5, -0.5, 2.5), 14.0, 14.0)
        painter.fillPath(path, QColor(p["empty_bg_hover"] if hovered else p["empty_bg"]))
        if winter:
            frost = QLinearGradient(rect.topLeft(), rect.bottomLeft())
            frost.setColorAt(0.0, QColor(196, 238, 255, 40))
            frost.setColorAt(0.5, QColor(196, 238, 255, 0))
            frost.setColorAt(1.0, QColor(2, 12, 26, 50))
            painter.fillPath(path, QBrush(frost))
        painter.setPen(QPen(
            QColor(p["empty_border_hover"] if hovered else p["empty_border"]),
            1.4, Qt.PenStyle.DashLine,
        ))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawPath(path)
        if winter:
            self._paint_snow_cap(painter, rect, path, intensity=0.72)
        plus_font = QFont(self.font())
        plus_font.setPointSizeF(15.0)
        plus_font.setBold(True)
        painter.setFont(plus_font)
        painter.setPen(QColor(p["empty_plus_hover"] if hovered else p["empty_plus"]))
        cy = rect.center().y()
        painter.drawText(
            QRectF(rect.left(), cy - 28.0, rect.width(), 32.0),
            int(Qt.AlignmentFlag.AlignCenter), "+",
        )
        small = QFont(self.font())
        small.setPointSizeF(8.5)
        painter.setFont(small)
        painter.setPen(QColor(p["empty_text_hover"] if hovered else p["empty_text"]))
        painter.drawText(
            QRectF(rect.left(), cy + 6.0, rect.width(), 20.0),
            int(Qt.AlignmentFlag.AlignCenter), "добавить звук",
        )


# --------------------------------------------------------------------------
# Вкладка «Микшер»: источники, уровни, обработка голоса, мониторинг
# --------------------------------------------------------------------------

def _cfg_get(cfg: dict, path):
    node = cfg
    for key in path:
        if isinstance(node, dict):
            node = node.get(key)
        elif isinstance(node, (list, tuple)) and isinstance(key, int) and 0 <= key < len(node):
            node = node[key]
        else:
            return None
    return node


def _cfg_set(cfg: dict, path, value):
    node = cfg
    for key in path[:-1]:
        nxt = node.get(key) if isinstance(node, dict) else None
        if nxt is None:
            nxt = []
            node[key] = nxt
        node = nxt
    if isinstance(node, dict):
        node[path[-1]] = value
    elif isinstance(node, list) and isinstance(path[-1], int) and 0 <= path[-1] < len(node):
        node[path[-1]] = value


def _same_hardware_name(name_a: str, name_b: str) -> bool:
    """Похоже ли, что два устройства — наушники и микрофон одной гарнитуры.

    Сравнивается часть имени в скобках: «Динамики (2- fifine Headset)» и
    «Микрофон (2- fifine Headset)» → «2- fifine headset». Нужно только для
    предупреждения об акустической обратной связи при мониторинге.
    """
    if not name_a or not name_b:
        return False

    def base(n: str) -> str:
        n = n.strip().lower()
        if " (" in n:
            return n.rsplit(" (", 1)[1].rstrip(")").strip()
        return n

    a, b = base(name_a), base(name_b)
    return bool(a) and a == b


class LevelMeter(QWidget):
    """Горизонтальный индикатор уровня (dBFS, шкала −60…0 дБ).

    Рисуется по активной палитре темы: плавный градиент от акцентного цвета
    через янтарный к коралловому, маркер пика и (опционально) LED перегрузки.
    """

    MIN_DB = -60.0
    MAX_DB = 0.0

    def __init__(self, parent=None, min_width: int = 120, height: int = 16, clip_led: bool = False):
        super().__init__(parent)
        self._level_db = -120.0
        self._peak_db = -120.0
        self._peak_hold = 0
        self._clip_hold = 0
        self._has_clip = bool(clip_led)
        self.setMinimumWidth(int(min_width))
        self.setFixedHeight(int(height))
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setToolTip("Уровень сигнала (dBFS)")

    def set_level(self, level_db, clip: bool = False):
        try:
            level_db = float(level_db)
        except Exception:
            level_db = -120.0
        if not math.isfinite(level_db):
            level_db = -120.0
        self._level_db = max(-120.0, min(0.0, level_db))
        if self._level_db >= self._peak_db:
            self._peak_db = self._level_db
            self._peak_hold = 14
        elif self._peak_hold > 0:
            self._peak_hold -= 1
        else:
            self._peak_db = max(self._level_db, self._peak_db - 1.5)
        if clip:
            self._clip_hold = 35
        elif self._clip_hold > 0:
            self._clip_hold -= 1
        self.update()

    def reset(self):
        self._level_db = -120.0
        self._peak_db = -120.0
        self._peak_hold = 0
        self._clip_hold = 0
        self.update()

    def _fraction(self, db: float) -> float:
        return max(0.0, min(1.0, (db - self.MIN_DB) / (self.MAX_DB - self.MIN_DB)))

    def paintEvent(self, event):
        p = _ACTIVE_PALETTE
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        led_space = 16.0 if self._has_clip else 0.0
        track = QRectF(rect.left(), rect.top() + 1.0, max(4.0, rect.width() - led_space - 1.0), rect.height() - 2.0)
        path = QPainterPath()
        path.addRoundedRect(track, 4.0, 4.0)
        painter.fillPath(path, QColor(p["inset"]))
        painter.setPen(QPen(QColor(p["pill_border"]), 1.0))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawPath(path)

        frac = self._fraction(self._level_db)
        if frac > 0.004:
            fill_w = max(3.0, (track.width() - 2.0) * frac)
            fill = QRectF(track.left() + 1.0, track.top() + 1.0, fill_w, track.height() - 2.0)
            grad = QLinearGradient(track.left(), 0.0, track.right(), 0.0)
            grad.setColorAt(0.0, QColor(p["accent"]))
            grad.setColorAt(0.68, QColor(p["accent"]))
            grad.setColorAt(0.82, QColor(p["amber"]))
            grad.setColorAt(0.94, QColor(p["coral"]))
            grad.setColorAt(1.0, QColor(p["coral"]))
            painter.save()
            painter.setClipPath(path)
            painter.fillRect(fill, QBrush(grad))
            painter.restore()

        peak_frac = self._fraction(self._peak_db)
        if peak_frac > 0.004:
            x = track.left() + 1.0 + (track.width() - 2.0) * peak_frac
            painter.setPen(QPen(QColor(p["text"]), 1.6))
            painter.drawLine(QPointF(x, track.top() + 2.0), QPointF(x, track.bottom() - 2.0))

        if self._has_clip:
            cx = rect.right() - 7.0
            cy = rect.center().y()
            led = QColor(p["coral"]) if self._clip_hold > 0 else QColor(p["divider"])
            painter.setPen(QPen(QColor(p["pill_border"]), 1.0))
            painter.setBrush(led)
            painter.drawEllipse(QPointF(cx, cy), 4.2, 4.2)
        painter.end()


class MixerPanel(QWidget):
    """Вкладка «Микшер»: микрофон + звуковая панель → один виртуальный выход.

    Панель только отображает состояние и меняет настройки; всей работой с
    аудиодвижком, устройствами и сохранением конфигурации управляет MainWindow
    (методы _on_mixer_changed, _on_mixer_mic_selected, _on_mixer_auto_default_toggled
    и т. д.). Настройки читаются из self._cfg (та же схема, что в
    pads.json → "mixer") и передаются в MainWindow методом get_config().
    """

    POLL_MS = 60

    def __init__(self, main_window):
        super().__init__(main_window)
        self.setObjectName("mixerPanel")
        self.main = main_window
        self._syncing = True
        self._cfg = default_mixer_config()
        self._params: dict = {}
        self._checks: dict = {}
        self._monitor_candidates: list = []
        self._mic_status_text = ""
        self._mic_status_kind = "info"
        self._monitor_status_text = "Мониторинг выключен."
        self._monitor_status_kind = "info"
        self._test_kind = "info"
        self._last_snap: dict = {}
        self._build_ui()
        self._syncing = False
        self._timer = QTimer(self)
        self._timer.setInterval(self.POLL_MS)
        self._timer.timeout.connect(self._tick)
        self._update_enabled_states()
        self._apply_static_styles()

    # ------------------------------------------------------------------
    # Построение интерфейса
    # ------------------------------------------------------------------
    def _card(self, title: str | None = None):
        frame = QFrame()
        frame.setObjectName("mixerCard")
        lay = QVBoxLayout(frame)
        lay.setContentsMargins(14, 12, 14, 12)
        lay.setSpacing(8)
        if title:
            head = QHBoxLayout()
            head.setSpacing(8)
            lbl = QLabel(title)
            lbl.setObjectName("sectionTitle")
            head.addWidget(lbl)
            head.addStretch(1)
            lay.addLayout(head)
        return frame, lay

    def _sub(self):
        frame = QFrame()
        frame.setObjectName("mixerSub")
        lay = QVBoxLayout(frame)
        lay.setContentsMargins(12, 10, 12, 10)
        lay.setSpacing(6)
        return frame, lay

    @staticmethod
    def _caption(text: str, width: int = 150) -> QLabel:
        lbl = QLabel(text)
        lbl.setObjectName("muted")
        lbl.setFixedWidth(int(width))
        return lbl

    @staticmethod
    def _hint(text: str, wrap: bool = True) -> QLabel:
        lbl = QLabel(text)
        lbl.setObjectName("hint")
        lbl.setWordWrap(wrap)
        return lbl

    # ---- параметры (слайдер + значение) ----
    def _make_param(self, path, lo, hi, step, fmt, tooltip: str | None = None,
                    slider_width: int | None = None):
        slider = QSlider(Qt.Orientation.Horizontal)
        steps = max(1, int(round((hi - lo) / float(step))))
        slider.setRange(0, steps)
        if slider_width:
            slider.setFixedWidth(int(slider_width))
        slider.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        slider.setCursor(Qt.CursorShape.PointingHandCursor)
        if tooltip:
            slider.setToolTip(tooltip)
        try:
            value = float(_cfg_get(self._cfg, path))
        except Exception:
            value = float(lo)
        idx = int(round((value - lo) / float(step)))
        idx = max(0, min(steps, idx))
        slider.blockSignals(True)
        slider.setValue(idx)
        slider.blockSignals(False)
        val_lbl = QLabel(fmt(lo + idx * step))
        val_lbl.setObjectName("mixerValue")
        val_lbl.setFixedWidth(56)
        val_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self._params[tuple(path)] = {
            "slider": slider, "label": val_lbl, "lo": float(lo), "step": float(step),
            "fmt": fmt, "path": tuple(path),
        }
        slider.valueChanged.connect(lambda i, p=tuple(path): self._on_param_changed(p, i))
        return slider, val_lbl

    def _set_param_value(self, path, value):
        entry = self._params.get(tuple(path))
        if entry is None:
            return
        try:
            idx = int(round((float(value) - entry["lo"]) / entry["step"]))
        except Exception:
            return
        slider = entry["slider"]
        slider.blockSignals(True)
        slider.setValue(max(0, min(slider.maximum(), idx)))
        slider.blockSignals(False)
        entry["label"].setText(entry["fmt"](entry["lo"] + idx * entry["step"]))

    def _on_param_changed(self, path, idx: int):
        entry = self._params.get(tuple(path))
        if entry is None:
            return
        value = entry["lo"] + int(idx) * entry["step"]
        value = round(float(value), 3)
        entry["label"].setText(entry["fmt"](value))
        _cfg_set(self._cfg, tuple(path), value)
        if not self._syncing:
            self._notify_changed()

    def _param_row(self, parent_layout, caption: str, path, lo, hi, step, fmt,
                   tooltip: str | None = None, caption_width: int = 124,
                   slider_width: int | None = None):
        row = QHBoxLayout()
        row.setSpacing(8)
        cap = self._caption(caption, caption_width)
        cap.setToolTip(tooltip or caption)
        row.addWidget(cap)
        slider, val_lbl = self._make_param(path, lo, hi, step, fmt, tooltip, slider_width)
        row.addWidget(slider, 1)
        row.addWidget(val_lbl)
        parent_layout.addLayout(row)
        return slider, val_lbl

    # ---- чекбоксы ----
    def _make_check(self, text: str, path, tooltip: str | None = None) -> QCheckBox:
        cb = QCheckBox(text)
        cb.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        cb.setCursor(Qt.CursorShape.PointingHandCursor)
        if tooltip:
            cb.setToolTip(tooltip)
        cb.setChecked(bool(_cfg_get(self._cfg, path)))
        cb.toggled.connect(lambda checked, p=tuple(path): self._on_check_toggled(p, checked))
        self._checks[tuple(path)] = cb
        return cb

    def _on_check_toggled(self, path, checked: bool):
        _cfg_set(self._cfg, path, bool(checked))
        self._update_enabled_states()
        if not self._syncing:
            self._notify_changed()

    def _set_check(self, path, checked: bool):
        cb = self._checks.get(tuple(path))
        if cb is None:
            return
        cb.blockSignals(True)
        cb.setChecked(bool(checked))
        cb.blockSignals(False)

    # ---- уведомление MainWindow об изменении настроек ----
    def _notify_changed(self):
        if self._syncing:
            return
        try:
            self.main._on_mixer_changed(self.get_config())
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Сборка виджетов
    # ------------------------------------------------------------------
    def _build_ui(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        scroll = QScrollArea()
        scroll.setObjectName("mixerScroll")
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        content = QWidget()
        content.setObjectName("mixerScrollContent")
        lay = QVBoxLayout(content)
        lay.setContentsMargins(2, 10, 12, 10)
        lay.setSpacing(12)

        # Заголовок вкладки
        top = QHBoxLayout()
        top.setSpacing(10)
        self.title_lbl = QLabel("Микшер")
        self.title_lbl.setObjectName("title")
        top.addWidget(self.title_lbl)
        self.subtitle_lbl = self._hint(
            "Голос гарнитуры и звуки слотов сводятся в один виртуальный микрофон — "
            "в игре и Discord достаточно выбрать его.",
            wrap=True,
        )
        self.subtitle_lbl.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        top.addWidget(self.subtitle_lbl, 1)
        lay.addLayout(top)

        lay.addWidget(self._build_sources_card())
        lay.addWidget(self._build_processing_card())
        lay.addWidget(self._build_monitor_card())
        lay.addWidget(self._build_device_card())

        # --- нижняя строка: тест и диагностика ---
        bottom = QHBoxLayout()
        bottom.setSpacing(10)
        self.test_btn = QPushButton("Тест микрофона и выхода")
        self.test_btn.setObjectName("linkBtn")
        self.test_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.test_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.test_btn.setToolTip(
            "Отправляет короткий тон в виртуальный выход (как звук слота).\n"
            "Говорите в микрофон: индикатор микрофона должен двигаться, а в игре/записи — быть слышны тон и голос."
        )
        self.test_btn.clicked.connect(self._on_test_clicked)
        bottom.addWidget(self.test_btn, 0)
        self.test_label = self._hint("", wrap=True)
        bottom.addWidget(self.test_label, 1)
        lay.addLayout(bottom)

        self.diag_label = self._hint("", wrap=True)
        lay.addWidget(self.diag_label)
        lay.addStretch(1)

        scroll.setWidget(content)
        outer.addWidget(scroll, 1)

    def _build_sources_card(self):
        card, lay = self._card("Источники и уровни")

        self.mixer_enabled_check = self._make_check(
            "Микшер включён — передавать голос микрофона вместе со звуками слотов",
            ("enabled",),
            "Если выключить, LoudPad работает как звуковая панель 1.1.0: в выход идут только звуки слотов.",
        )
        lay.addWidget(self.mixer_enabled_check)

        # ---- микрофон ----
        row = QHBoxLayout()
        row.setSpacing(8)
        self.mic_dot = QLabel("●")
        self.mic_dot.setFixedWidth(14)
        self.mic_dot.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.mic_dot.setToolTip("Индикатор сигнала микрофона")
        row.addWidget(self.mic_dot)
        row.addWidget(self._caption("Микрофон гарнитуры", 150))
        self.mic_combo = QComboBox()
        self.mic_combo.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.mic_combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.mic_combo.setMinimumWidth(140)
        self.mic_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.mic_combo.setMinimumContentsLength(8)
        self.mic_combo.setToolTip("Физический микрофон гарнитуры (виртуальные кабели не предлагаются — они создают петлю).")
        self.mic_combo.activated.connect(self._on_mic_combo_activated)
        row.addWidget(self.mic_combo, 2)
        self.mic_refresh_btn = QPushButton("↻")
        self.mic_refresh_btn.setObjectName("iconBtn")
        self.mic_refresh_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.mic_refresh_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.mic_refresh_btn.setToolTip("Обновить список микрофонов и переподключить выбранный")
        self.mic_refresh_btn.clicked.connect(
            lambda: self.main._refresh_mic_devices(keep_name=True, announce=True, restart=True)
        )
        row.addWidget(self.mic_refresh_btn)
        self.mic_meter = LevelMeter(min_width=72)
        self.mic_meter.setToolTip("Уровень обработанного голоса, отправляемого в микшер (после эффектов и громкости микрофона)")
        row.addWidget(self.mic_meter, 1)
        slider, val_lbl = self._make_param(
            ("mic_volume",), 0, 200, 1, lambda v: f"{v:.0f}%",
            "Громкость микрофона: 0–200 %. Не влияет на громкость звуков слотов.", 84,
        )
        row.addWidget(slider)
        row.addWidget(val_lbl)
        lay.addLayout(row)

        self.mic_status = self._hint("Микрофон не выбран.", wrap=True)
        lay.addWidget(self.mic_status)

        # ---- звуки слотов ----
        row = QHBoxLayout()
        row.setSpacing(8)
        row.addSpacing(14)
        row.addWidget(self._caption("Звуки слотов", 150))
        self.sounds_info = self._hint("", wrap=False)
        row.addWidget(self.sounds_info, 2)
        self.sounds_meter = LevelMeter(min_width=72)
        self.sounds_meter.setToolTip("Уровень звукового канала (звуки слотов × громкость панели)")
        row.addWidget(self.sounds_meter, 1)
        self.sounds_slider = QSlider(Qt.Orientation.Horizontal)
        self.sounds_slider.setRange(0, 100)
        self.sounds_slider.setFixedWidth(84)
        self.sounds_slider.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.sounds_slider.setCursor(Qt.CursorShape.PointingHandCursor)
        self.sounds_slider.setToolTip("Общая громкость звуков слотов (тот же ползунок, что и на звуковой панели)")
        self.sounds_slider.valueChanged.connect(self._on_sounds_slider)
        row.addWidget(self.sounds_slider)
        self.sounds_value = QLabel("90%")
        self.sounds_value.setObjectName("mixerValue")
        self.sounds_value.setFixedWidth(56)
        self.sounds_value.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        row.addWidget(self.sounds_value)
        lay.addLayout(row)

        # ---- мастер ----
        row = QHBoxLayout()
        row.setSpacing(8)
        row.addSpacing(14)
        row.addWidget(self._caption("Общий выход (Master)", 150))
        self.master_info = self._hint("", wrap=False)
        row.addWidget(self.master_info, 2)
        self.master_meter = LevelMeter(min_width=72, clip_led=True)
        self.master_meter.setToolTip("Итоговый уровень после мастер-лимитера; красный светодиод — перегрузка/срабатывание лимитера")
        row.addWidget(self.master_meter, 1)
        slider, val_lbl = self._make_param(
            ("master_volume",), 0, 150, 1, lambda v: f"{v:.0f}%",
            "Общая громкость итогового микса (голос + звуки), 0–150 %.", 84,
        )
        row.addWidget(slider)
        row.addWidget(val_lbl)
        lay.addLayout(row)

        # ---- виртуальный выход ----
        row = QHBoxLayout()
        row.setSpacing(8)
        row.addWidget(self._caption("Виртуальный выход", 150))
        self.output_combo = QComboBox()
        self.output_combo.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.output_combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.output_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.output_combo.setMinimumContentsLength(8)
        self.output_combo.setToolTip(
            "Устройство, в которое идут голос и звуки.\n"
            "Чтобы игра слышала их как микрофон, выберите ★-устройство виртуального кабеля (CABLE Input / Line 1)."
        )
        self.output_combo.activated.connect(self._on_output_combo_activated)
        row.addWidget(self.output_combo, 1)
        self.refresh_all_btn = QPushButton("↻")
        self.refresh_all_btn.setObjectName("iconBtn")
        self.refresh_all_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.refresh_all_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.refresh_all_btn.setToolTip("Обновить списки устройств вывода, ввода и мониторинга")
        self.refresh_all_btn.clicked.connect(self._on_refresh_all_clicked)
        row.addWidget(self.refresh_all_btn)
        lay.addLayout(row)

        self.output_status = self._hint("", wrap=True)
        lay.addWidget(self.output_status)
        return card

    def _build_processing_card(self):
        card, lay = self._card("Обработка голоса")
        self.processing_check = self._make_check(
            "Обработка голоса включена (общий выключатель цепочки)",
            ("processing_enabled",),
            "Порядок обработки: шумоподавление → шумовой гейт → эквалайзер → компрессор. "
            "Каждый эффект можно выключить отдельно; мастер-лимитер работает всегда.",
        )
        lay.addWidget(self.processing_check)

        grid = QGridLayout()
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(10)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 1)

        # ---- 1. Noise Suppression ----
        sub, sl = self._sub()
        self.ns_check = self._make_check("Шумоподавление (Noise Suppression)", ("noise_suppression", "enabled"))
        sl.addWidget(self.ns_check)
        row = QHBoxLayout()
        row.setSpacing(8)
        row.addWidget(self._caption("Движок", 110))
        self.ns_engine_combo = QComboBox()
        self.ns_engine_combo.addItem("RNNoise (нейросеть)", "rnnoise")
        self.ns_engine_combo.addItem("Встроенное спектральное", "spectral")
        self.ns_engine_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.ns_engine_combo.setMinimumContentsLength(8)
        self.ns_engine_combo.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.ns_engine_combo.setToolTip(
            "RNNoise — нативная библиотека rnnoise.dll (48 кГц), лучший результат на постоянном шуме.\n"
            "Встроенное спектральное подавление работает без нативных библиотек и на любой частоте."
        )
        cur_engine = _cfg_get(self._cfg, ("noise_suppression", "engine"))
        idx = self.ns_engine_combo.findData(cur_engine)
        self.ns_engine_combo.setCurrentIndex(idx if idx >= 0 else 0)
        self.ns_engine_combo.activated.connect(self._on_ns_engine_activated)
        row.addWidget(self.ns_engine_combo, 1)
        sl.addLayout(row)
        self._param_row(sl, "Сила", ("noise_suppression", "strength"), 0, 100, 1,
                        lambda v: f"{v:.0f}%",
                        "Сила шумоподавления: 0 % — выключено, выше — сильнее подавление фона "
                        "(и больше риск артефактов на тихой речи).")
        self.ns_live = self._hint("—")
        sl.addWidget(self.ns_live)
        sl.addStretch(1)
        grid.addWidget(sub, 0, 0)

        # ---- 2. Noise Gate ----
        sub, sl = self._sub()
        head = QHBoxLayout()
        self.gate_check = self._make_check("Шумовой гейт (Noise Gate)", ("noise_gate", "enabled"))
        head.addWidget(self.gate_check)
        head.addStretch(1)
        self.gate_state = QLabel("—")
        self.gate_state.setObjectName("mixerValue")
        head.addWidget(self.gate_state)
        sl.addLayout(head)
        self._param_row(sl, "Порог, дБ", ("noise_gate", "threshold_db"), -80, -10, 1,
                        lambda v: f"{v:.0f} дБ",
                        "Порог открытия гейта. Тише порога — гейт закрывается и ослабляет фон.")
        self._param_row(sl, "Атака, мс", ("noise_gate", "attack_ms"), 0.5, 50, 0.5,
                        lambda v: f"{v:.1f} мс",
                        "Скорость открытия гейта при появлении голоса.")
        self._param_row(sl, "Удержание, мс", ("noise_gate", "hold_ms"), 0, 400, 5,
                        lambda v: f"{v:.0f} мс",
                        "Сколько гейт остаётся открытым после того, как звук стал тише порога.")
        self._param_row(sl, "Восстановление, мс", ("noise_gate", "release_ms"), 10, 500, 5,
                        lambda v: f"{v:.0f} мс",
                        "Скорость плавного закрытия гейта (без щелчков).")
        self._param_row(sl, "Глубина, дБ", ("noise_gate", "range_db"), -80, 0, 1,
                        lambda v: f"{v:.0f} дБ",
                        "Насколько ослабляется сигнал в закрытом состоянии (0 дБ — гейт не ослабляет).")
        sl.addStretch(1)
        grid.addWidget(sub, 0, 1)

        # ---- 3. Equalizer ----
        sub, sl = self._sub()
        head = QHBoxLayout()
        self.eq_check = self._make_check("Эквалайзер (Equalizer)", ("eq", "enabled"))
        head.addWidget(self.eq_check)
        head.addStretch(1)
        self.eq_reset_btn = QPushButton("Сбросить")
        self.eq_reset_btn.setObjectName("rowBtn")
        self.eq_reset_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.eq_reset_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.eq_reset_btn.setToolTip("Вернуть все полосы эквалайзера к 0 дБ")
        self.eq_reset_btn.clicked.connect(self._reset_eq)
        head.addWidget(self.eq_reset_btn)
        sl.addLayout(head)
        for i, (name, kind, freq, _q) in enumerate(EQ_BANDS):
            kind_ru = {"lowshelf": "низкая полка", "highshelf": "высокая полка"}.get(kind, "пик")
            self._param_row(
                sl, name, ("eq", "gains", i), EQ_GAIN_MIN_DB, EQ_GAIN_MAX_DB, 0.5,
                lambda v: f"{v:+.1f} дБ",
                f"{name} — {kind_ru} ({freq:.0f} Гц). Усиление полосы: от {EQ_GAIN_MIN_DB:.0f} до +{EQ_GAIN_MAX_DB:.0f} дБ.",
            )
        sl.addStretch(1)
        grid.addWidget(sub, 1, 0)

        # ---- 4. Compressor ----
        sub, sl = self._sub()
        head = QHBoxLayout()
        self.comp_check = self._make_check("Компрессор (Compressor)", ("compressor", "enabled"))
        head.addWidget(self.comp_check)
        head.addStretch(1)
        self.comp_live = QLabel("GR: 0.0 дБ")
        self.comp_live.setObjectName("mixerValue")
        self.comp_live.setToolTip("Текущее снижение усиления компрессором")
        head.addWidget(self.comp_live)
        sl.addLayout(head)
        self._param_row(sl, "Порог, дБ", ("compressor", "threshold_db"), LIMITS["comp_threshold_db"][0], 0, 1,
                        lambda v: f"{v:.0f} дБ",
                        "Порог срабатывания компрессора: выше него громкость выравнивается.")
        self._param_row(sl, "Степень, :1", ("compressor", "ratio"), 1.0, 20.0, 0.5,
                        lambda v: f"{v:.1f}:1",
                        "Степень сжатия: 1:1 — компрессия выключена, 4:1 — громкий сигнал выше порога ослабляется в 4 раза.")
        self._param_row(sl, "Атака, мс", ("compressor", "attack_ms"), 0.5, 100, 0.5,
                        lambda v: f"{v:.1f} мс",
                        "Как быстро компрессор начинает сжимать громкий звук.")
        self._param_row(sl, "Восстановление, мс", ("compressor", "release_ms"), 10, 500, 5,
                        lambda v: f"{v:.0f} мс",
                        "Как быстро компрессор возвращает громкость после тихого звука.")
        self._param_row(sl, "Компенсация, дБ", ("compressor", "makeup_db"), -6, 18, 0.5,
                        lambda v: f"{v:+.1f} дБ",
                        "Makeup gain — добавка усиления после сжатия, чтобы вернуть громкость голоса.")
        sl.addStretch(1)
        grid.addWidget(sub, 1, 1)

        lay.addLayout(grid)

        # ---- 5. Master Limiter (всегда включён как защита выхода) ----
        sub, sl = self._sub()
        head = QHBoxLayout()
        lim_title = QLabel("Master Limiter — защита выхода")
        lim_title.setObjectName("sectionTitle")
        head.addWidget(lim_title)
        head.addStretch(1)
        self.limiter_state = QLabel("—")
        self.limiter_state.setObjectName("status")
        head.addWidget(self.limiter_state)
        sl.addLayout(head)
        row = QHBoxLayout()
        row.setSpacing(8)
        cap = self._caption("Потолок, дБ", 86)
        cap.setToolTip("Максимальный пик на выходе: от −6 до −0.1 dBFS")
        row.addWidget(cap)
        slider, val_lbl = self._make_param(
            ("limiter", "ceiling_db"), LIMITS["limiter_ceiling_db"][0], LIMITS["limiter_ceiling_db"][1], 0.1,
            lambda v: f"{v:.1f} дБ",
            "Потолок выходного сигнала (dBFS). Ниже 0 dBFS — запас от цифровой перегрузки.", 90,
        )
        row.addWidget(slider)
        row.addWidget(val_lbl)
        row.addSpacing(10)
        cap2 = self._caption("Восстановление, мс", 128)
        cap2.setToolTip("Скорость возврата усиления после громкого пика")
        row.addWidget(cap2)
        slider2, val_lbl2 = self._make_param(
            ("limiter", "release_ms"), LIMITS["limiter_release_ms"][0], LIMITS["limiter_release_ms"][1], 10,
            lambda v: f"{v:.0f} мс",
            "Как быстро лимитер возвращает усиление после пика (плавно, без «дыхания»).", 80,
        )
        row.addWidget(slider2)
        row.addWidget(val_lbl2)
        sl.addLayout(row)
        self.limiter_live = self._hint("Лимитер включён всегда: он не даёт сумме голоса и звуков перегрузить виртуальный выход.", wrap=True)
        sl.addWidget(self.limiter_live)
        lay.addWidget(sub)
        return card

    def _build_monitor_card(self):
        card, lay = self._card("Мониторинг (наушники)")

        row = QHBoxLayout()
        row.setSpacing(8)
        self.monitor_check = self._make_check(
            "Мониторинг включён", ("monitor_enabled",),
            "Слушать себя в наушниках. По умолчанию выключен; включается отдельным переключателем.",
        )
        row.addWidget(self.monitor_check)
        row.addStretch(1)
        row.addWidget(self._hint("Что слушать:", wrap=False))
        self.monitor_mode_combo = QComboBox()
        self.monitor_mode_combo.addItem("Обработанный голос", "voice")
        self.monitor_mode_combo.addItem("Итоговый микс", "mix")
        self.monitor_mode_combo.setToolTip("Обработанный голос — только микрофон после эффектов.\nИтоговый микс — то, что слышит игра: голос + звуки слотов после мастер-лимитера.")
        self.monitor_mode_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.monitor_mode_combo.setMinimumContentsLength(8)
        cur_mode = _cfg_get(self._cfg, ("monitor_mode",))
        idx = self.monitor_mode_combo.findData(cur_mode)
        self.monitor_mode_combo.setCurrentIndex(idx if idx >= 0 else 0)
        self.monitor_mode_combo.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.monitor_mode_combo.activated.connect(self._on_monitor_mode_activated)
        row.addWidget(self.monitor_mode_combo)
        lay.addLayout(row)

        row = QHBoxLayout()
        row.setSpacing(8)
        row.addWidget(self._caption("Устройство вывода", 150))
        self.monitor_device_combo = QComboBox()
        self.monitor_device_combo.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.monitor_device_combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.monitor_device_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.monitor_device_combo.setMinimumContentsLength(8)
        self.monitor_device_combo.setToolTip("Наушники или колонки для прослушивания. Виртуальный кабель и основной выход недоступны — это исключает петлю.")
        self.monitor_device_combo.activated.connect(self._on_monitor_device_activated)
        row.addWidget(self.monitor_device_combo, 1)
        slider, val_lbl = self._make_param(
            ("monitor_volume",), 0, 100, 1, lambda v: f"{v:.0f}%",
            "Громкость мониторинга (не влияет на то, что слышит игра/собеседник).", 84,
        )
        row.addWidget(slider)
        row.addWidget(val_lbl)
        lay.addLayout(row)

        self.monitor_status = self._hint(self._monitor_status_text, wrap=True)
        lay.addWidget(self.monitor_status)
        self.monitor_warn = QLabel("")
        self.monitor_warn.setObjectName("warnHint")
        self.monitor_warn.setWordWrap(True)
        self.monitor_warn.hide()
        lay.addWidget(self.monitor_warn)
        lay.addWidget(self._hint(
            "Используйте наушники. Виртуальный кабель и основной выход микшера в списке отсутствуют, "
            "поэтому программная петля «мониторинг → кабель → микрофон» невозможна. Если наушники и микрофон "
            "относятся к одной гарнитуре, громкость мониторинга лучше держать небольшой — иначе возможна "
            "акустическая обратная связь.",
            wrap=True,
        ))
        return card

    def _build_device_card(self):
        card, lay = self._card("Микрофон Windows по умолчанию")
        self.auto_default_check = QCheckBox(
            "Переключать микрофон Windows при запуске и восстанавливать при выходе"
        )
        self.auto_default_check.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.auto_default_check.setCursor(Qt.CursorShape.PointingHandCursor)
        self.auto_default_check.setToolTip(
            "LoudPad сохраняет исходные устройства записи для ролей «обычные приложения», «мультимедиа» и «связь» "
            "и назначает виртуальный микрофон (например, CABLE Output). При выходе прежние устройства возвращаются."
        )
        self.auto_default_check.toggled.connect(self._on_auto_default_toggled)
        lay.addWidget(self.auto_default_check)
        self.default_mic_desc = self._hint("", wrap=True)
        lay.addWidget(self.default_mic_desc)
        btns = QHBoxLayout()
        btns.setSpacing(8)
        self.restore_prev_btn = QPushButton("Вернуть прежний микрофон Windows")
        self.restore_prev_btn.setObjectName("rowBtn")
        self.restore_prev_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.restore_prev_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.restore_prev_btn.setToolTip(
            "Повторно восстановить сохранённые устройства записи Windows (например, после того как "
            "отключённый микрофон снова подключён)."
        )
        self.restore_prev_btn.clicked.connect(self._on_restore_prev_clicked)
        btns.addWidget(self.restore_prev_btn)
        self.discard_session_btn = QPushButton("Забыть сессию")
        self.discard_session_btn.setObjectName("rowBtn")
        self.discard_session_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.discard_session_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.discard_session_btn.setToolTip(
            "Удалить сохранённую сессию переключения без изменения устройств Windows. "
            "Если сейчас выбраны виртуальные устройства, они останутся выбранными."
        )
        self.discard_session_btn.clicked.connect(self._on_discard_session_clicked)
        btns.addWidget(self.discard_session_btn)
        btns.addStretch(1)
        lay.addLayout(btns)
        lay.addWidget(self._hint(
            "Сохраняются endpoint ID всех трёх ролей (Console, Multimedia, Communications). Если вы вручную "
            "сменили микрофон во время работы LoudPad, ваш выбор не перезаписывается. Если прежнее устройство "
            "отключено, случайное не выбирается — подключите его и нажмите «Вернуть прежний микрофон Windows».",
            wrap=True,
        ))
        return card

    # ------------------------------------------------------------------
    # Обработчики элементов управления
    # ------------------------------------------------------------------
    def _on_mic_combo_activated(self, index: int):
        name = self.mic_combo.itemData(index)
        if not name:
            self.set_mic_devices(self.main.mic_devices, self.main._mic_device_name)
            return
        try:
            self.main._on_mixer_mic_selected(str(name))
        except Exception:
            pass

    def _on_output_combo_activated(self, index: int):
        name = self.output_combo.itemData(index)
        if name:
            try:
                self.main._set_output_by_name(str(name))
            except Exception:
                pass

    def _on_sounds_slider(self, value: int):
        self.sounds_value.setText(f"{int(value)}%")
        if self._syncing:
            return
        try:
            if self.main.volume_slider.value() != int(value):
                self.main.volume_slider.setValue(int(value))
            self.main._schedule_save()
        except Exception:
            pass

    def set_sound_volume(self, value: int):
        """Синхронизация ползунка звуков с главным окном (без обратного вызова)."""
        value = max(0, min(100, int(value)))
        self.sounds_slider.blockSignals(True)
        self.sounds_slider.setValue(value)
        self.sounds_slider.blockSignals(False)
        self.sounds_value.setText(f"{value}%")

    def _on_ns_engine_activated(self, index: int):
        engine = self.ns_engine_combo.itemData(index)
        self._cfg["noise_suppression"]["engine"] = "spectral" if engine == "spectral" else "rnnoise"
        self._notify_changed()

    def _on_monitor_mode_activated(self, index: int):
        mode = self.monitor_mode_combo.itemData(index)
        self._cfg["monitor_mode"] = mode if mode in ("voice", "mix") else "voice"
        self._notify_changed()

    def _on_monitor_device_activated(self, index: int):
        name = self.monitor_device_combo.itemData(index)
        self._cfg["monitor_device"] = str(name) if name else None
        self._update_monitor_warning()
        self._notify_changed()

    def _on_auto_default_toggled(self, checked: bool):
        if self._syncing:
            return
        try:
            self.main._on_mixer_auto_default_toggled(bool(checked))
        except Exception:
            pass
        self.refresh_default_mic_state()

    def _on_restore_prev_clicked(self):
        try:
            self.main._restore_default_mic_manual()
        except Exception:
            pass
        self.refresh_default_mic_state()

    def _on_discard_session_clicked(self):
        try:
            self.main._discard_device_session()
        except Exception:
            pass
        self.refresh_default_mic_state()

    def _on_refresh_all_clicked(self):
        try:
            self.main._on_refresh_clicked()
        except Exception:
            pass

    def _reset_eq(self):
        for i in range(len(EQ_BANDS)):
            _cfg_set(self._cfg, ("eq", "gains", i), 0.0)
            self._set_param_value(("eq", "gains", i), 0.0)
        self._notify_changed()

    def _on_test_clicked(self):
        try:
            engine = self.main.engine
            if not engine.is_open:
                self._set_test_text(
                    "Выход не открыт — выберите виртуальный выход и проверьте, что устройство доступно.", "error")
                return
            engine.play_test_tone()
            name = self.main._current_device_name or "виртуальный выход"
            self._set_test_text(
                f"Тестовый тон 660 Гц отправлен в «{name}». Говорите в микрофон: индикатор «Микрофон» должен "
                "двигаться, а в игре/записи — быть слышны тон и голос.",
                "ok",
            )
            self.main._set_status(
                "Тест: тон отправлен в выход. Проверьте индикатор микрофона и звук в игре/записи.",
                "info", timeout=6000,
            )
        except Exception as exc:
            self._set_test_text(f"Не удалось выполнить тест: {_short_error(exc)}", "error")

    def _set_test_text(self, text: str, kind: str = "info"):
        self._test_kind = kind
        self.test_label.setStyleSheet(f"color: {_status_color(kind)}; font-size: 11px;")
        self.test_label.setText(text)
        self.test_label.setToolTip(text)

    # ------------------------------------------------------------------
    # Программное обновление состояния из MainWindow
    # ------------------------------------------------------------------
    def set_mic_devices(self, devices, target):
        """Заполняет список микрофонов (физические устройства; кабели исключены)."""
        physical = [d for d in (devices or []) if not d.get("virtual")]
        names = [d["name"] for d in physical]
        was_syncing = self._syncing
        self._syncing = True
        try:
            combo = self.mic_combo
            combo.blockSignals(True)
            combo.clear()
            for d in physical:
                label = ("★ " if d.get("default") else "") + d["name"]
                tip = d["name"] + ("\nМикрофон Windows по умолчанию" if d.get("default") else "")
                combo.addItem(label, d["name"])
                combo.setItemData(combo.count() - 1, tip, Qt.ItemDataRole.ToolTipRole)
            if target and target in names:
                combo.setCurrentIndex(names.index(target))
            elif target:
                combo.addItem(f"⚠ {target} — не найден", target)
                combo.setCurrentIndex(combo.count() - 1)
            elif not physical:
                combo.addItem("— физический микрофон не найден —", None)
            combo.blockSignals(False)
        finally:
            self._syncing = was_syncing
        self._update_enabled_states()

    def set_mic_status(self, text: str, kind: str = "info"):
        self._mic_status_text = text or ""
        self._mic_status_kind = kind
        self.mic_status.setStyleSheet(f"color: {_status_color(kind)}; font-size: 11px;")
        self.mic_status.setText(self._mic_status_text)
        self.mic_status.setToolTip(self._mic_status_text)

    def set_monitor_status(self, text: str, kind: str = "info"):
        self._monitor_status_text = text or ""
        self._monitor_status_kind = kind
        self.monitor_status.setStyleSheet(f"color: {_status_color(kind)}; font-size: 11px;")
        self.monitor_status.setText(self._monitor_status_text)
        self.monitor_status.setToolTip(self._monitor_status_text)

    def force_monitor_off(self, text: str):
        was = self._syncing
        self._syncing = True
        try:
            self._cfg["monitor_enabled"] = False
            self._set_check(("monitor_enabled",), False)
        finally:
            self._syncing = was
        self.set_monitor_status(text, "warn")
        self._update_enabled_states()

    def _populate_output_combo(self):
        main = self.main
        combo = self.output_combo
        combo.blockSignals(True)
        combo.clear()
        devices = main.devices or []
        for d in devices:
            combo.addItem(("★  " if d.get("virtual") else "") + d["name"], d["name"])
        names = [d["name"] for d in devices]
        cur = main._current_device_name
        if cur and cur in names:
            combo.setCurrentIndex(names.index(cur))
        elif not devices:
            combo.addItem("— устройства вывода не найдены —", None)
        combo.blockSignals(False)
        combo.setEnabled(bool(devices))

    def _populate_monitor_devices(self):
        main = self.main
        combo = self.monitor_device_combo
        out_name = main._current_device_name
        cands = [d for d in (main.devices or []) if not d.get("virtual") and d["name"] != out_name]
        cands.sort(key=lambda d: (not d.get("default"), d["name"].lower()))
        self._monitor_candidates = [d["name"] for d in cands]
        combo.blockSignals(True)
        combo.clear()
        for d in cands:
            combo.addItem(d["name"], d["name"])
        saved = self._cfg.get("monitor_device")
        names = list(self._monitor_candidates)
        if saved and saved in names:
            combo.setCurrentIndex(names.index(saved))
        elif saved:
            combo.addItem(f"⚠ {saved} — не найдено", saved)
            combo.setCurrentIndex(combo.count() - 1)
        elif not names:
            combo.addItem("— нет доступных устройств (нужны наушники или колонки) —", None)
        combo.blockSignals(False)

    def refresh_devices(self):
        """Вызывается MainWindow после обновления списка устройств вывода."""
        was = self._syncing
        self._syncing = True
        try:
            self._populate_output_combo()
            self._populate_monitor_devices()
        finally:
            self._syncing = was
        self.refresh_default_mic_state()
        self._update_monitor_warning()
        self._update_output_status_text()
        self._update_enabled_states()

    def refresh_output_state(self):
        self._populate_output_combo()
        self._update_output_status_text()
        self._populate_monitor_devices()
        self._update_enabled_states()

    def on_output_changed(self):
        """Вызывается MainWindow после смены основного вывода."""
        was = self._syncing
        self._syncing = True
        try:
            names = [d["name"] for d in (self.main.devices or [])]
            cur = self.main._current_device_name
            if cur in names:
                self.output_combo.setCurrentIndex(names.index(cur))
            self._populate_monitor_devices()
            need_notify = False
            if self._cfg.get("monitor_enabled"):
                saved = self._cfg.get("monitor_device")
                if not saved or saved not in self._monitor_candidates:
                    if self._monitor_candidates:
                        self._cfg["monitor_device"] = self._monitor_candidates[0]
                        idx = self.monitor_device_combo.findData(self._monitor_candidates[0])
                        if idx >= 0:
                            self.monitor_device_combo.setCurrentIndex(idx)
                        need_notify = True
                    else:
                        self._cfg["monitor_enabled"] = False
                        self._set_check(("monitor_enabled",), False)
                        need_notify = True
        finally:
            self._syncing = was
        self._update_monitor_warning()
        self._update_output_status_text()
        self._update_enabled_states()
        if need_notify:
            self._notify_changed()

    def refresh_all(self):
        self.refresh_devices()
        try:
            self.set_sound_volume(int(self.main.volume_slider.value()))
        except Exception:
            pass
        self._tick()

    def refresh_default_mic_state(self):
        main = self.main
        auto = bool(getattr(main, "_auto_default_mic", False))
        cb = self.auto_default_check
        cb.blockSignals(True)
        cb.setChecked(auto)
        cb.blockSignals(False)

        sess = getattr(main, "_device_session", None)
        has_session = False
        vname = ""
        try:
            has_session = bool(sess is not None and sess.has_session())
            if has_session:
                vname = sess.virtual_name() or ""
        except Exception:
            has_session = False
        eid, mic_name = None, None
        try:
            eid, mic_name = main._virtual_mic_target()
        except Exception:
            pass
        target_name = vname or mic_name or getattr(main, "_default_mic_name", "") or "виртуальный кабель"

        if has_session:
            text = (
                f"Сейчас запись Windows переключена на «{target_name}» (роли: обычные приложения, мультимедиа, связь). "
                "При выходе из LoudPad прежние устройства восстанавливаются."
            )
            if not auto:
                text += " Автопереключение при следующем запуске выключено."
            kind = "ok"
        elif auto:
            if eid:
                text = (
                    f"Автопереключение включено: при запуске запись Windows переключится на «{mic_name}» "
                    "для всех трёх ролей и вернётся к прежним устройствам при выходе."
                )
                kind = "info"
            else:
                text = (
                    "Автопереключение включено, но виртуальный микрофон не найден. Проверьте, что виртуальный "
                    "аудиокабель установлен и включён."
                )
                kind = "warn"
        else:
            text = (
                "Автопереключение выключено: устройства записи Windows не изменяются. Включите его, чтобы игры "
                "без выбора микрофона слышали голос и звуки через виртуальный кабель."
            )
            kind = "info"
        self.default_mic_desc.setStyleSheet(f"color: {_status_color(kind if kind != 'ok' else 'info')}; font-size: 11px;")
        self.default_mic_desc.setText(text)
        self.default_mic_desc.setToolTip(text)
        self.restore_prev_btn.setEnabled(has_session)
        self.discard_session_btn.setEnabled(has_session)
        self.auto_default_check.setEnabled(True)

    def sync_auto_default_mic(self, enabled: bool):
        self.auto_default_check.blockSignals(True)
        self.auto_default_check.setChecked(bool(enabled))
        self.auto_default_check.blockSignals(False)

    def set_config(self, cfg: dict):
        """Загружает настройки микшера в виджеты (без генерации событий)."""
        was = self._syncing
        self._syncing = True
        try:
            self._cfg = normalize_mixer_config(cfg, default_auto=bool((cfg or {}).get("auto_default_mic", True)))
            # чекбоксы
            for path, cb in self._checks.items():
                cb.blockSignals(True)
                cb.setChecked(bool(_cfg_get(self._cfg, path)))
                cb.blockSignals(False)
            # слайдеры
            for path, entry in self._params.items():
                try:
                    value = float(_cfg_get(self._cfg, path))
                except Exception:
                    value = entry["lo"]
                idx = int(round((value - entry["lo"]) / entry["step"]))
                idx = max(0, min(entry["slider"].maximum(), idx))
                entry["slider"].blockSignals(True)
                entry["slider"].setValue(idx)
                entry["slider"].blockSignals(False)
                entry["label"].setText(entry["fmt"](entry["lo"] + idx * entry["step"]))
            # комбобоксы
            idx = self.ns_engine_combo.findData(self._cfg["noise_suppression"]["engine"])
            self.ns_engine_combo.setCurrentIndex(idx if idx >= 0 else 0)
            idx = self.monitor_mode_combo.findData(self._cfg["monitor_mode"])
            self.monitor_mode_combo.setCurrentIndex(idx if idx >= 0 else 0)
            self._populate_monitor_devices()
            try:
                self.set_sound_volume(int(self.main.volume_slider.value()))
            except Exception:
                pass
        finally:
            self._syncing = was
        self._update_enabled_states()
        self._update_monitor_warning()
        self.refresh_default_mic_state()

    def get_config(self) -> dict:
        """Текущие настройки микшера (словарь схемы pads.json → mixer)."""
        cfg = copy.deepcopy(self._cfg)
        # Синхронизируем значения со слайдерами на случай программного изменения.
        for path, entry in self._params.items():
            value = entry["lo"] + int(entry["slider"].value()) * entry["step"]
            _cfg_set(cfg, path, round(float(value), 3))
        for path, cb in self._checks.items():
            _cfg_set(cfg, path, bool(cb.isChecked()))
        cfg["noise_suppression"]["engine"] = (
            "spectral" if self.ns_engine_combo.currentData() == "spectral" else "rnnoise"
        )
        mode = self.monitor_mode_combo.currentData()
        cfg["monitor_mode"] = mode if mode in ("voice", "mix") else "voice"
        dev = self.monitor_device_combo.currentData()
        if dev:
            cfg["monitor_device"] = str(dev)
        cfg["limiter"]["enabled"] = True
        return cfg

    # ------------------------------------------------------------------
    # Доступность элементов и подсказки
    # ------------------------------------------------------------------
    def _update_enabled_states(self):
        cfg = self._cfg
        mixer_on = bool(cfg.get("enabled", True))
        proc_on = bool(cfg.get("processing_enabled", True)) and mixer_on

        self.mic_combo.setEnabled(mixer_on and self.mic_combo.count() > 0)
        self.mic_refresh_btn.setEnabled(mixer_on)
        for path in (("mic_volume",),):
            entry = self._params.get(path)
            if entry:
                entry["slider"].setEnabled(mixer_on)
        self.processing_check.setEnabled(mixer_on)
        self.ns_check.setEnabled(proc_on)
        ns_on = proc_on and bool(cfg["noise_suppression"].get("enabled", True))
        self.ns_engine_combo.setEnabled(ns_on)
        self._set_slider_enabled(("noise_suppression", "strength"), ns_on)
        self.gate_check.setEnabled(proc_on)
        gate_on = proc_on and bool(cfg["noise_gate"].get("enabled", True))
        for name in ("threshold_db", "attack_ms", "hold_ms", "release_ms", "range_db"):
            self._set_slider_enabled(("noise_gate", name), gate_on)
        self.eq_check.setEnabled(proc_on)
        eq_on = proc_on and bool(cfg["eq"].get("enabled", False))
        self.eq_reset_btn.setEnabled(eq_on)
        for i in range(len(EQ_BANDS)):
            self._set_slider_enabled(("eq", "gains", i), eq_on)
        self.comp_check.setEnabled(proc_on)
        comp_on = proc_on and bool(cfg["compressor"].get("enabled", True))
        for name in ("threshold_db", "ratio", "attack_ms", "release_ms", "makeup_db"):
            self._set_slider_enabled(("compressor", name), comp_on)

        mon_on = bool(cfg.get("monitor_enabled", False))
        self.monitor_check.setEnabled(mixer_on)
        self.monitor_mode_combo.setEnabled(mixer_on and mon_on)
        self.monitor_device_combo.setEnabled(mixer_on and mon_on)
        self._set_slider_enabled(("monitor_volume",), mixer_on and mon_on)

    def _set_slider_enabled(self, path, enabled: bool):
        entry = self._params.get(tuple(path))
        if entry is not None:
            entry["slider"].setEnabled(bool(enabled))

    def _update_monitor_warning(self):
        warn = False
        text = ""
        if self._cfg.get("monitor_enabled"):
            dev = self.monitor_device_combo.currentData() or self._cfg.get("monitor_device")
            mic = getattr(self.main, "_mic_device_name", None)
            if dev and mic and _same_hardware_name(str(dev), str(mic)):
                warn = True
                text = (
                    "Внимание: устройство мониторинга и микрофон относятся к одной гарнитуре. "
                    "Слушайте в наушниках и не завышайте громкость мониторинга — иначе возможна акустическая обратная связь."
                )
        self.monitor_warn.setText(text)
        self.monitor_warn.setVisible(warn)

    def _update_output_status_text(self, snap: dict | None = None):
        main = self.main
        snap = snap if isinstance(snap, dict) and snap else (self._last_snap or {})
        name = main._current_device_name
        open_ = bool(snap.get("output_open")) if snap else False
        kind = "info"
        if not name:
            text = "Выход не выбран. Подключите виртуальный аудиокабель и нажмите ↻."
            kind = "warn"
        elif open_:
            dev = next((d for d in (main.devices or []) if d["name"] == name), None)
            virtual = bool(dev and dev.get("virtual"))
            mic_expected = _expected_mic_name(name) if virtual else None
            if virtual and mic_expected:
                text = (
                    f"Подключён: «{name}». В игре, Discord или Telegram выберите микрофон «{mic_expected}» "
                    "(или включите переключение микрофона Windows ниже)."
                )
                kind = "ok"
            elif virtual:
                text = f"Подключён: «{name}». В игре выберите микрофон этого виртуального кабеля."
                kind = "ok"
            else:
                text = (
                    f"Подключён: «{name}» — это обычный вывод (колонки/наушники), а не виртуальный кабель. "
                    "Для передачи голоса и звуков в игру выберите ★-устройство виртуального кабеля."
                )
                kind = "warn"
        else:
            err = getattr(main, "_open_error", None) or snap.get("error") or ""
            if err:
                text = f"Не удалось открыть «{name}»: {err}. Проверьте кабель и нажмите ↻ или выберите другой выход."
            else:
                text = f"Выход «{name}» сейчас не открыт. Проверьте устройство и нажмите ↻."
            kind = "error"
        self.output_status.setStyleSheet(f"color: {_status_color(kind)}; font-size: 11px;")
        self.output_status.setText(text)
        self.output_status.setToolTip(text)

    def _apply_static_styles(self):
        p = _ACTIVE_PALETTE
        self.mic_dot.setStyleSheet(f"color: {p['text_faint']}; font-size: 13px;")
        self.set_mic_status(self._mic_status_text or "Микрофон не выбран.", self._mic_status_kind)
        self.set_monitor_status(self._monitor_status_text, self._monitor_status_kind)
        self.diag_label.setStyleSheet(f"color: {p['text_faint']}; font-size: 11px;")
        self._set_test_text(self.test_label.text(), self._test_kind or "info")

    def on_theme_changed(self):
        """Тема сменилась: перекрашиваем индикаторы и статусные строки."""
        self._apply_static_styles()
        self.refresh_default_mic_state()
        self._update_output_status_text()
        for w in (self.mic_meter, self.sounds_meter, self.master_meter):
            w.update()
        self._tick()

    # ------------------------------------------------------------------
    # Периодическое обновление индикаторов
    # ------------------------------------------------------------------
    def showEvent(self, event):
        super().showEvent(event)
        if not self._timer.isActive():
            self._timer.start()
        QTimer.singleShot(0, self._tick)

    def hideEvent(self, event):
        self._timer.stop()
        super().hideEvent(event)

    def shutdown(self):
        try:
            self._timer.stop()
        except Exception:
            pass

    def _tick(self):
        try:
            snap = self.main.engine.get_meters()
        except Exception:
            return
        if not isinstance(snap, dict):
            return
        self._last_snap = snap
        p = _ACTIVE_PALETTE
        cfg = self._cfg
        mixer_on = bool(cfg.get("enabled", True))
        proc_on = mixer_on and bool(cfg.get("processing_enabled", True))

        # --- уровни ---
        self.mic_meter.set_level(snap.get("voice_peak_db", -120.0), False)
        self.sounds_meter.set_level(snap.get("sounds_peak_db", -120.0), False)
        clip_now = bool(snap.get("master_clipped")) or bool(snap.get("limiter_engaged"))
        self.master_meter.set_level(snap.get("master_peak_db", -120.0), clip_now)

        # --- микрофон: индикатор наличия сигнала ---
        running = snap.get("state") == "running"
        in_db = float(snap.get("input_peak_db", -120.0) or -120.0)
        if running and in_db > -55.0:
            dot_color = p["accent"]
        elif running:
            dot_color = p["ok"]
        else:
            dot_color = p["text_faint"]
        self.mic_dot.setStyleSheet(f"color: {dot_color}; font-size: 13px;")
        self.mic_dot.setToolTip(
            ("Микрофон работает" + (" — есть сигнал" if in_db > -55.0 else " — сигнал слабый/тишина"))
            if running else "Микрофон не активен"
        )

        # --- звуки / мастер: краткие подписи ---
        playing = int(snap.get("playing", 0) or 0)
        self.sounds_info.setText(f"играет слотов: {playing}" if playing else "тишина")
        gr = float(snap.get("limiter_gr_db", 0.0) or 0.0)
        engaged = bool(snap.get("limiter_engaged"))
        if engaged:
            lim_text = f"лимитер: −{max(gr, 0.1):.1f} дБ"
            lim_kind = "warn"
        else:
            lim_text = "лимитер: запас в норме"
            lim_kind = "ok"
        self.master_info.setStyleSheet(f"color: {_status_color(lim_kind)}; font-size: 11px;")
        self.master_info.setText(lim_text)
        self.limiter_state.setStyleSheet(f"color: {_status_color(lim_kind)}; font-size: 12px;")
        self.limiter_state.setText(("Срабатывает: −%.1f дБ" % max(gr, 0.1)) if engaged else "Запас в норме")
        if engaged:
            self.limiter_live.setStyleSheet(f"color: {_status_color('warn')}; font-size: 11px;")
            self.limiter_live.setText(
                f"Лимитер снижает усиление на {max(gr, 0.1):.1f} дБ — сумма голоса и звуков превысила потолок; "
                "перегрузки на выходе нет."
            )
        else:
            self.limiter_live.setStyleSheet(f"color: {_status_color('info')}; font-size: 11px;")
            self.limiter_live.setText(
                "Лимитер включён всегда: он не даёт сумме голоса и звуков перегрузить виртуальный выход."
            )

        # --- шумоподавление ---
        ns_cfg = cfg["noise_suppression"]
        ns_on = proc_on and bool(ns_cfg.get("enabled", True)) and float(ns_cfg.get("strength", 0.0)) > 0.0
        active_engine = str(snap.get("ns_engine", "off") or "off")
        if not ns_on:
            self.ns_live.setText("Выключено — голос проходит без шумоподавления.")
            self.ns_live.setStyleSheet(f"color: {_status_color('info')}; font-size: 11px;")
        elif not running:
            self.ns_live.setText("Ожидает микрофон…")
            self.ns_live.setStyleSheet(f"color: {_status_color('info')}; font-size: 11px;")
        elif active_engine == "rnnoise":
            vad = max(0.0, min(1.0, float(snap.get("vad", 0.0) or 0.0)))
            self.ns_live.setText(f"Активно: RNNoise (rnnoise.dll) · вероятность речи {vad * 100:.0f} %")
            self.ns_live.setStyleSheet(f"color: {_status_color('ok')}; font-size: 11px;")
        elif active_engine == "spectral":
            why = " (RNNoise недоступен или частота микрофона не 48 кГц)" if ns_cfg.get("engine") == "rnnoise" else ""
            self.ns_live.setText(f"Активно: встроенное спектральное · сила {float(ns_cfg.get('strength', 0.0)):.0f} %{why}")
            self.ns_live.setStyleSheet(f"color: {_status_color('ok')}; font-size: 11px;")
        else:
            self.ns_live.setText("—")
            self.ns_live.setStyleSheet(f"color: {_status_color('info')}; font-size: 11px;")

        # --- гейт ---
        if proc_on and cfg["noise_gate"].get("enabled", True) and running:
            if snap.get("gate_open"):
                self.gate_state.setText("открыт")
                self.gate_state.setStyleSheet(f"color: {_status_color('ok')};")
            else:
                self.gate_state.setText("закрыт")
                self.gate_state.setStyleSheet(f"color: {_status_color('warn')};")
        else:
            self.gate_state.setText("—")
            self.gate_state.setStyleSheet(f"color: {_status_color('info')};")

        # --- компрессор ---
        if proc_on and cfg["compressor"].get("enabled", True) and running:
            cgr = max(0.0, float(snap.get("compressor_gr_db", 0.0) or 0.0))
            self.comp_live.setText(f"GR: {cgr:.1f} дБ")
            self.comp_live.setStyleSheet(
                f"color: {_status_color('warn' if cgr > 0.05 else 'ok')};"
            )
        else:
            self.comp_live.setText("GR: —")
            self.comp_live.setStyleSheet(f"color: {_status_color('info')};")

        # --- статусы выхода / монитора / диагностика ---
        self._update_output_status_text(snap)
        if cfg.get("monitor_enabled") and snap.get("monitor_active"):
            if self._monitor_status_kind == "error":
                self.set_monitor_status(f"Мониторинг включён: «{snap.get('monitor_device', '')}».", "ok")
        lat = float(snap.get("latency_ms", 0.0) or 0.0)
        out_lat = float(snap.get("output_latency_ms", 0.0) or 0.0)
        under = int(snap.get("underruns", 0) or 0)
        over = int(snap.get("overflows", 0) or 0)
        xr = int(snap.get("xruns_out", 0) or 0) + int(snap.get("xruns", 0) or 0)
        load = float(snap.get("callback_load", 0.0) or 0.0) * 100.0
        rn = "RNNoise: найден" if snap.get("rnnoise_available") else "RNNoise: не найден (спектральное ШП)"
        self.diag_label.setText(
            f"Задержка тракта: ~{lat:.0f} мс (выход ≈ {out_lat:.0f} мс) · underrun: {under} · overflow: {over} · "
            f"xrun: {xr} · нагрузка аудиоколбэка: {load:.1f} % · {rn}"
        )


class MainWindow(QMainWindow):
    hotkeyPressed = pyqtSignal(int)     # из низкоуровневого хука клавиатуры

    def __init__(self):
        super().__init__()
        self.setWindowTitle("LoudPad — звуки в микрофон")
        self.setAcceptDrops(True)
        self.resize(960, 680)
        self.setMinimumSize(720, 520)

        self.bridge = EngineBridge()
        self.engine = AudioEngine([RESOURCE_DIR, APP_DIR])
        self.engine.on_finished = self.bridge.finished.emit
        self.engine.on_mic_event = self.bridge.micEvent.emit
        self.engine.on_monitor_event = self.bridge.monitorEvent.emit
        self.bridge.finished.connect(self._on_voice_finished)
        self.bridge.micEvent.connect(self._on_mic_event)
        self.bridge.monitorEvent.connect(self._on_monitor_event)
        self.hotkeyPressed.connect(self._on_hook_hotkey, Qt.ConnectionType.QueuedConnection)

        self.devices = []
        self.mic_devices = []
        self.pads = [self._make_empty_pad() for _ in range(SLOTS)]
        self.buttons = []
        self._current_device_name = None
        self._mic_device_name = None
        self._open_error = None
        self._last_dir = SOUNDS_DIR
        self._default_mic_enabled = False
        self._auto_default_mic = True
        self._default_mic_prev = {}
        self._legacy_default_mic_prev = {}
        self._default_mic_name = ""
        self._mixer_cfg = default_mixer_config()
        self._config_load_error = None
        self._config_backup_name = None
        self._migrated_from_version = None
        self._migration_backup_done = False
        self._device_session = None
        self._direct_device_changes = False
        self._output_retry_at = 0.0
        self._mic_retry_at = 0.0
        self._mic_test_started = 0.0
        self._mic_test_peak = -120.0
        self._startup_notices = []
        self._startup_done = False
        self._default_mic_target_id = ""
        self._rage_mode = False
        self._capture_slot = None
        self._registered = {}        # slot -> id глобальной горячей клавиши
        self._local_hotkeys = {}     # (vk, mods) -> slot
        self._hotkeys_muted = False  # временно выключены на время назначения клавиши
        self._hook_id = None         # дескриптор хука WH_KEYBOARD_LL
        self._hook_proc = None       # ссылка, чтобы ctypes не собрал callback
        self._hook_ok = False
        self._hook_down = set()      # зажатые клавиши (защита от автоповтора)
        self._loading = False
        self._hwnd = None
        self._theme_mode = "dark"
        self._resolved_theme = "dark"
        self._winter_promo_seen = True
        self._promo_active = False

        self._timer = QTimer(self)
        self._timer.setInterval(60)
        self._timer.timeout.connect(self._tick)

        self._status_timer = QTimer(self)
        self._status_timer.setSingleShot(True)
        self._status_timer.timeout.connect(self._restore_status)

        self._save_timer = QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.setInterval(350)
        self._save_timer.timeout.connect(self._save_config)

        self._health_timer = QTimer(self)
        self._health_timer.setInterval(1500)
        self._health_timer.timeout.connect(self._health_tick)

        self._build_ui()
        self._load_settings()
        for i in range(SLOTS):
            self._pad_ui(i)

        self._hwnd = int(self.winId())
        self._hotkey_filter = HotkeyFilter(self._on_hotkey_message)
        QApplication.instance().installNativeEventFilter(self._hotkey_filter)
        self._install_keyboard_hook()

        self._init_device_manager()
        self._refresh_devices()
        self._apply_all_hotkeys()
        self._restore_status()
        try:
            QApplication.instance().styleHints().colorSchemeChanged.connect(
                self._on_system_scheme_changed
            )
        except Exception:
            pass

        # Микшер: восстановление после падения, запуск микрофона, авто-смена
        # микрофона Windows (только после успешного открытия аудиотракта).
        self._startup_mixer_setup()
        self._health_timer.start()

        missing = sum(1 for p in self.pads if p.get("path") and p.get("missing"))
        if missing:
            self._set_status(
                f"Не найдено файлов: {missing}. Нажмите на такой слот, чтобы выбрать звук заново.",
                "warn", timeout=7000,
            )

        if self._config_load_error:
            QTimer.singleShot(300, self._show_config_load_error)

        # Одноразовое предложение зимней темы (после обновления или первого запуска).
        QTimer.singleShot(450, self._maybe_show_winter_promo)

    # ------------------------------------------------------------------
    # Построение интерфейса
    # ------------------------------------------------------------------
    def _make_empty_pad(self):
        return {
            "path": None, "name": None, "hotkey": None,
            "loop": False, "missing": False, "token": None,
        }

    def _muted_label(self, text: str) -> QLabel:
        lbl = QLabel(text)
        lbl.setObjectName("muted")
        return lbl

    def _build_ui(self):
        central = QWidget()
        central.setObjectName("central")
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(18, 14, 18, 10)
        root.setSpacing(10)

        # Шапка: логотип, название в стиле vwagq clicker, выбор устройства вывода
        header = QHBoxLayout()
        header.setSpacing(8)
        self.logo_label = QLabel()
        self.logo_label.setObjectName("logo")
        self.logo_label.setFixedSize(34, 34)
        self.logo_label.setPixmap(_make_logo_pixmap(34))
        header.addWidget(self.logo_label)
        brand_box = QVBoxLayout()
        brand_box.setContentsMargins(0, 0, 0, 0)
        brand_box.setSpacing(0)
        self.title_label = QLabel()
        self.title_label.setObjectName("brand")
        self.title_label.setTextFormat(Qt.TextFormat.RichText)
        brand_box.addWidget(self.title_label)
        brand_sub = QLabel("звуки в микрофон")
        brand_sub.setObjectName("brandSub")
        brand_box.addWidget(brand_sub)
        header.addLayout(brand_box)
        header.addSpacing(14)
        header.addWidget(self._muted_label("Вывод:"))
        self.device_combo = QComboBox()
        self.device_combo.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.device_combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.device_combo.setMinimumWidth(240)
        self.device_combo.setToolTip(
            "Куда выводить звук.\n"
            "Чтобы звук попал в микрофон, выберите ★-устройство виртуального кабеля."
        )
        self.device_combo.currentIndexChanged.connect(self._on_device_changed)
        header.addWidget(self.device_combo, 1)
        self.settings_btn = QPushButton("⚙")
        self.settings_btn.setObjectName("iconBtn")
        self.settings_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.settings_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.settings_btn.setToolTip("Настройки: тема оформления, горячие клавиши слотов")
        self.settings_btn.clicked.connect(self._open_settings)
        header.addWidget(self.settings_btn)
        self.refresh_btn = QPushButton("↻")
        self.refresh_btn.setObjectName("iconBtn")
        self.refresh_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.refresh_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.refresh_btn.setToolTip("Обновить список устройств вывода")
        self.refresh_btn.clicked.connect(self._on_refresh_clicked)
        header.addWidget(self.refresh_btn)
        root.addLayout(header)

        # Вкладки: «Звуковая панель» (прежний интерфейс) и «Микшер».
        self.tabs = QTabWidget()
        self.tabs.setObjectName("mainTabs")
        self.tabs.setDocumentMode(True)
        self.tabs.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.tabs.setCursor(Qt.CursorShape.PointingHandCursor)
        panel_page = QWidget()
        panel_page.setObjectName("tabPage")
        panel_root = QVBoxLayout(panel_page)
        panel_root.setContentsMargins(0, 10, 0, 0)
        panel_root.setSpacing(10)
        root.addWidget(self.tabs, 1)
        self.tabs.addTab(panel_page, "Звуковая панель")

        # Карточка управления: громкость, подсказка, рейдж, стоп
        self.controls_card = QFrame()
        self.controls_card.setObjectName("card")
        controls = QHBoxLayout(self.controls_card)
        controls.setContentsMargins(14, 10, 14, 10)
        controls.setSpacing(10)
        controls.addWidget(self._muted_label("Громкость"))
        self.volume_slider = QSlider(Qt.Orientation.Horizontal)
        self.volume_slider.setRange(0, 100)
        self.volume_slider.setValue(90)
        self.volume_slider.setFixedWidth(150)
        self.volume_slider.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.volume_slider.setCursor(Qt.CursorShape.PointingHandCursor)
        self.volume_slider.valueChanged.connect(self._on_volume_changed)
        controls.addWidget(self.volume_slider)
        self.volume_label = QLabel("90%")
        self.volume_label.setObjectName("value")
        self.volume_label.setFixedWidth(40)
        controls.addWidget(self.volume_label)
        controls.addStretch(1)
        hint = QLabel("ПКМ по слоту — меню · файлы можно перетаскивать")
        hint.setObjectName("hint")
        hint.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        controls.addWidget(hint)
        self.hint_label = hint
        controls.addSpacing(4)
        self.rage_btn = QPushButton("🔥 Рейдж")
        self.rage_btn.setObjectName("rageBtn")
        self.rage_btn.setCheckable(True)
        self.rage_btn.setMinimumWidth(92)
        self.rage_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.rage_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.rage_btn.toggled.connect(self._on_rage_toggled)
        controls.addWidget(self.rage_btn)
        self._update_rage_button()
        self.stop_btn = QPushButton("■  Стоп всё")
        self.stop_btn.setObjectName("stopBtn")
        self.stop_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.stop_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.stop_btn.setToolTip("Остановить все звуки (Esc)")
        self.stop_btn.clicked.connect(lambda: self._stop_all())
        controls.addWidget(self.stop_btn)
        panel_root.addWidget(self.controls_card)

        # Сетка слотов
        self.grid = QGridLayout()
        self.grid.setHorizontalSpacing(10)
        self.grid.setVerticalSpacing(10)
        for slot in range(SLOTS):
            btn = PadButton(slot)
            btn.clicked.connect(lambda checked=False, s=slot: self._on_pad_clicked(s))
            btn.customContextMenuRequested.connect(
                lambda pos, b=btn: self._show_pad_menu(b.slot, b.mapToGlobal(pos))
            )
            self.buttons.append(btn)
            row, col = divmod(slot, COLS)
            self.grid.addWidget(btn, row, col)
            self.grid.setColumnStretch(col, 1)
            self.grid.setRowStretch(row, 1)
        panel_root.addLayout(self.grid, 1)

        # Вкладка «Микшер»: голос гарнитуры + звуки → один виртуальный микрофон.
        self.mixer_panel = MixerPanel(self)
        self.tabs.addTab(self.mixer_panel, "Микшер")

        # Строка состояния
        self.status_label = QLabel()
        self.status_label.setObjectName("status")
        self.status_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        root.addWidget(self.status_label)

        # Декоративная подпись автора внизу окна: не выделяется, не копируется, не кликабельна
        self.author_label = QLabel(AUTHOR_FOOTER_TEXT)
        self.author_label.setObjectName("author")
        self.author_label.setTextFormat(Qt.TextFormat.PlainText)
        self.author_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.author_label.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.author_label.setTextInteractionFlags(Qt.TextInteractionFlag.NoTextInteraction)
        self.author_label.setContextMenuPolicy(Qt.ContextMenuPolicy.NoContextMenu)
        self.author_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.author_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        root.addWidget(self.author_label)

        # Слой зимней темы (снег, иней, сосульки) поверх содержимого окна
        self._snow = SnowOverlay(central)
        self._snow.setGeometry(central.rect())
        self._apply_theme("dark", save=False)

    # ------------------------------------------------------------------
    # Темы оформления
    # ------------------------------------------------------------------
    def _apply_theme(self, mode: str, save: bool = True):
        """Применяет тему: dark / light / system / winter. Логика звуков не меняется."""
        mode = mode if mode in _THEME_ORDER else "dark"
        resolved = _resolve_theme(mode)
        self._theme_mode = mode
        self._resolved_theme = resolved
        global _ACTIVE_PALETTE
        _ACTIVE_PALETTE = THEMES[resolved]
        p = _ACTIVE_PALETTE
        app = QApplication.instance()
        if app is not None:
            app.setPalette(_build_palette(p))
        self.setStyleSheet(_app_qss(resolved))
        if hasattr(self, "title_label"):
            self.title_label.setText(
                f'<span style="color:{p["text"]}">Loud</span>'
                f'<span style="color:{p["accent_text"]}">Pad</span>'
            )
        if hasattr(self, "logo_label"):
            self.logo_label.setPixmap(_make_logo_pixmap(34, p))
        snow = getattr(self, "_snow", None)
        if snow is not None:
            if resolved == "winter":
                snow.refresh_geometry()
                snow.start()
            else:
                snow.stop()
        for btn in getattr(self, "buttons", []):
            btn.update()
        panel = getattr(self, "mixer_panel", None)
        if panel is not None:
            panel.on_theme_changed()
        if hasattr(self, "status_label"):
            if getattr(self, "_capture_slot", None) is not None and self.status_label.text():
                self.status_label.setStyleSheet(
                    f"color: {_status_color('info')}; font-size: 12px; padding-top: 2px;"
                )
            else:
                self._restore_status()
        if save:
            self._save_config()

    def _on_system_scheme_changed(self, *args):
        try:
            if getattr(self, "_theme_mode", "") == "system" and _resolve_theme("system") != self._resolved_theme:
                self._apply_theme("system", save=False)
        except Exception:
            pass

    def resizeEvent(self, event):
        super().resizeEvent(event)
        snow = getattr(self, "_snow", None)
        if snow is not None:
            snow.refresh_geometry()
        hint = getattr(self, "hint_label", None)
        if hint is not None:
            hint.setVisible(self.width() >= 840)

    def changeEvent(self, event):
        super().changeEvent(event)
        try:
            if (event.type() == QEvent.Type.ActivationChange and self.isActiveWindow()
                    and getattr(self, "_theme_mode", "") == "system"
                    and _resolve_theme("system") != self._resolved_theme):
                self._apply_theme("system", save=False)
        except Exception:
            pass

    def _maybe_show_winter_promo(self):
        """Один раз предлагает зимнюю тему после обновления или первого запуска."""
        if getattr(self, "_winter_promo_seen", True) or getattr(self, "_promo_active", False):
            return
        if not self.isVisible():
            return
        self._promo_active = True
        try:
            if self._theme_mode == "winter":
                self._winter_promo_seen = True
                self._save_config()
                return
            dlg = WinterPromoDialog(self)
            if dlg.exec() == int(QDialog.DialogCode.Accepted):
                self._winter_promo_seen = True
                self._apply_theme("winter", save=False)
                self._save_config()
                self._set_status(
                    "Зимняя тема включена. Выключить её можно в ⚙ Настройках → Внешний вид.",
                    "ok", timeout=6500,
                )
            else:
                self._winter_promo_seen = True
                self._save_config()
                self._set_status(
                    "Зимняя тема доступна в ⚙ Настройках → Внешний вид → Тема оформления.",
                    "info", timeout=6000,
                )
        finally:
            self._promo_active = False

    # ------------------------------------------------------------------
    # Устройства вывода
    # ------------------------------------------------------------------
    def _refresh_devices(self):
        prev = self._current_device_name
        try:
            self.devices = list_output_devices()
        except Exception:
            self.devices = []

        self._loading = True
        combo = self.device_combo
        combo.blockSignals(True)
        combo.clear()
        for d in self.devices:
            combo.addItem(("★  " if d["virtual"] else "") + d["name"])

        # Приоритет: виртуальный кабель (звук в микрофон), если он есть.
        # Сохранённый выбор учитывается, только если это тоже виртуальное
        # устройство; иначе при установленном кабеле звук шёл бы в колонки.
        previous = next((i for i, d in enumerate(self.devices) if d["name"] == prev), None)
        has_virtual = any(d["virtual"] for d in self.devices)
        target = None
        if previous is not None and (not has_virtual or self.devices[previous]["virtual"]):
            target = previous
        if target is None:
            target = next((i for i, d in enumerate(self.devices) if d["virtual"]), None)
        if target is None and previous is not None:
            target = previous
        if target is None:
            target = next((i for i, d in enumerate(self.devices) if d["default"]), None)
        if target is None and self.devices:
            target = 0
        if target is not None:
            combo.setCurrentIndex(target)
        combo.blockSignals(False)
        self._loading = False

        chosen = self.devices[target]["name"] if target is not None else None
        changed = chosen != self._current_device_name
        if target is not None:
            ok = self._open_device(target)
            if changed:
                self._save_config()
            if changed and ok and getattr(self, "_startup_done", False):
                if self._auto_default_mic and self._path_ok_for_default_mic():
                    self._apply_default_mic_for_output(announce=False, save=True)
        else:
            self.engine.close()
            self._clear_playing_state()
            self._current_device_name = None
            self._open_error = None
        if hasattr(self, "mixer_panel"):
            self.mixer_panel.refresh_devices()

    def _open_device(self, combo_index: int) -> bool:
        if combo_index is None or not (0 <= combo_index < len(self.devices)):
            return False
        d = self.devices[combo_index]
        self._clear_playing_state()
        self._current_device_name = d["name"]
        self._open_error = None
        try:
            self.engine.open_device(d["index"])
            self._output_retry_at = 0.0
            return True
        except Exception as exc:
            self._open_error = _short_error(exc)
            return False

    def _on_device_changed(self, index: int):
        if self._loading or index < 0 or index >= len(self.devices):
            return
        ok = self._open_device(index)
        self._restore_status()
        self._save_config()
        if getattr(self, "_startup_done", False):
            if ok and self._auto_default_mic and self._path_ok_for_default_mic():
                self._apply_default_mic_for_output(announce=False, save=True)
            self._apply_monitor_state()
            self.mixer_panel.on_output_changed()

    def _set_output_by_name(self, name: str):
        idx = next((i for i, d in enumerate(self.devices) if d["name"] == name), None)
        if idx is None:
            self.mixer_panel.on_output_changed()
            return
        if idx != self.device_combo.currentIndex():
            self.device_combo.setCurrentIndex(idx)
        else:
            self.mixer_panel.on_output_changed()

    def _on_refresh_clicked(self):
        self._refresh_devices()
        self._refresh_mic_devices(restart=False)
        if getattr(self, "_startup_done", False):
            self._restart_lost_streams(force=True)
        self.mixer_panel.refresh_all()
        if self.devices and self._open_error is None:
            self._set_status("Список устройств обновлён.", "info", timeout=1800)
        else:
            self._restore_status()
        self._save_config()

    # ------------------------------------------------------------------
    # Микшер: связь интерфейса с аудиодвижком
    # ------------------------------------------------------------------
    def _on_volume_changed(self, value: int):
        self.volume_label.setText(f"{int(value)}%")
        self.engine.set_gain(max(0.0, min(1.0, value / 100.0)))
        if hasattr(self, "mixer_panel"):
            self.mixer_panel.set_sound_volume(int(value))
        if getattr(self, "_startup_done", False):
            self._push_mixer_config()

    def _probe_rnnoise(self) -> tuple[bool, str]:
        """Доступна ли нативная библиотека RNNoise (для подсказки в интерфейсе)."""
        try:
            path = find_rnnoise_dll([RESOURCE_DIR, APP_DIR,
                                     os.path.dirname(os.path.abspath(__file__))])
            return (bool(path), path or "")
        except Exception:
            return False, ""

    def _push_mixer_config(self):
        """Передаёт текущие настройки микшера в аудиодвижок."""
        try:
            gain = max(0.0, min(1.0, self.volume_slider.value() / 100.0))
            params = build_engine_params(self._mixer_cfg, gain)
            self.engine.configure_mixer(params)
        except Exception:
            pass

    def _schedule_save(self):
        if hasattr(self, "_save_timer"):
            self._save_timer.start()

    def _refresh_mic_devices(self, keep_name: bool = True, announce: bool = False,
                             restart: bool = True) -> bool:
        """Обновляет список микрофонов и при необходимости перезапускает поток."""
        try:
            self.mic_devices = list_input_devices()
        except Exception:
            self.mic_devices = []
        # Виртуальные кабели (CABLE Output, Line 1 и т. п.) в качестве источника
        # голоса не предлагаются: иначе голос уходил бы в петлю сам на себя.
        physical = [d for d in self.mic_devices if not d.get("virtual")]
        names = [d["name"] for d in physical]
        wanted = self._mic_device_name if keep_name else self._mixer_cfg.get("mic_device")
        target = None
        if wanted and wanted in names:
            target = wanted
        elif self._mixer_cfg.get("mic_device") in names:
            target = self._mixer_cfg["mic_device"]
        if target is None:
            pref = (
                next((d for d in physical if d.get("default")), None)
                or (physical[0] if physical else None)
            )
            target = pref["name"] if pref else None
        changed = target != self._mic_device_name
        self._mic_device_name = target
        if target is not None and self._mixer_cfg.get("mic_device") != target:
            self._mixer_cfg["mic_device"] = target
            changed = True
        if hasattr(self, "mixer_panel"):
            self.mixer_panel.set_mic_devices(self.mic_devices, target)
        if changed and keep_name is not None and self._startup_done and restart and target:
            self._start_selected_mic(announce=announce)
        if announce:
            self._set_status(
                f"Найдено микрофонов: {len(self.mic_devices)}."
                + (f" Выбран «{target}»." if target else " Микрофон не найден."),
                "info" if target else "warn", timeout=3200,
            )
        return bool(target)

    def _on_mixer_mic_selected(self, name: str):
        physical_names = [d["name"] for d in self.mic_devices if not d.get("virtual")]
        name = name if name in physical_names else None
        if name is None:
            # Виртуальный кабель или неизвестное устройство выбрать микрофоном нельзя.
            self.mixer_panel.set_mic_devices(self.mic_devices, self._mic_device_name)
            return
        if name == self._mic_device_name:
            self._push_mixer_config()
            return
        self._mic_device_name = name
        self._mixer_cfg["mic_device"] = name
        self._schedule_save()
        self._start_selected_mic(announce=True)

    def _on_mixer_changed(self, cfg: dict):
        """Любое изменение настроек на вкладке «Микшер»."""
        old_enabled = bool(self._mixer_cfg.get("enabled", True))
        self._mixer_cfg = normalize_mixer_config(cfg, default_auto=self._auto_default_mic)
        self._mixer_cfg["auto_default_mic"] = bool(self._auto_default_mic)
        self._push_mixer_config()
        enabled = bool(self._mixer_cfg["enabled"])
        if enabled != old_enabled:
            if enabled:
                self._start_selected_mic(announce=False)
            else:
                self.engine.stop_microphone()
                self.mixer_panel.set_mic_status("Микшер выключен — голос не передаётся, звуки работают как раньше.", "info")
                self._set_status("Микшер выключен: в кабель идут только звуки слотов.", "info", timeout=3500)
        self._apply_monitor_state()
        self._schedule_save()

    def _apply_monitor_state(self):
        """Включает/выключает/переключает мониторинг по текущим настройкам."""
        cfg = self._mixer_cfg
        want = bool(cfg.get("monitor_enabled", False)) and bool(cfg.get("enabled", True))
        panel = self.mixer_panel
        if not want:
            self.engine.clear_monitor_request()
            panel.set_monitor_status("Мониторинг выключен.", "info")
            return
        dev_name = cfg.get("monitor_device")
        if not dev_name:
            panel.set_monitor_status("Выберите устройство мониторинга (наушники).", "warn")
            return
        dev = next((d for d in self.devices if d["name"] == dev_name), None)
        if dev is None:
            panel.set_monitor_status(f"Устройство мониторинга «{dev_name}» не найдено.", "warn")
            return
        if dev_name == self._current_device_name:
            panel.set_monitor_status("Мониторинг не может идти в основной выход (петля). Выберите наушники.", "warn")
            return
        if dev.get("virtual"):
            panel.set_monitor_status("Виртуальный кабель нельзя использовать для мониторинга.", "warn")
            return
        volume = float(cfg.get("monitor_volume", 80.0)) / 100.0
        mode = cfg.get("monitor_mode", "voice")
        ok, msg = self.engine.set_monitor(dev["index"], volume, mode)
        if ok:
            panel.set_monitor_status(msg, "ok")
        else:
            panel.set_monitor_status("Мониторинг не запущен: " + msg, "error")

    def _on_monitor_event(self, kind: str, message: str):
        if kind == "error":
            self.engine.stop_monitor()
            self._mixer_cfg["monitor_enabled"] = False
            self.mixer_panel.force_monitor_off("Мониторинг остановлен: " + message)
            self._set_status("Мониторинг остановлен: " + message, "warn", timeout=6000)
            self._schedule_save()

    def _start_selected_mic(self, announce: bool = True) -> bool:
        if not self._mixer_cfg.get("enabled", True):
            self.engine.stop_microphone()
            self.mixer_panel.set_mic_status("Микшер выключен — микрофон не используется.", "info")
            return False
        name = self._mic_device_name
        if not name:
            self.engine.stop_microphone()
            self.mixer_panel.set_mic_status("Физический микрофон не найден. Подключите гарнитуру и нажмите ↻.", "warn")
            return False
        dev = next((d for d in self.mic_devices if d["name"] == name), None)
        if dev is None:
            self._refresh_mic_devices(restart=False)
            name = self._mic_device_name
            dev = next((d for d in self.mic_devices if d["name"] == name), None)
        if dev is None:
            self.engine.stop_microphone()
            self.mixer_panel.set_mic_status(f"Микрофон «{name}» не найден.", "warn")
            return False
        ok, msg = self.engine.start_microphone(dev["index"])
        if ok:
            self._mic_retry_at = 0.0
            self.mixer_panel.set_mic_status(msg, "ok")
            if announce:
                self._set_status(msg, "ok", timeout=3500)
        else:
            panel_msg = f"Микрофон «{_short_device_name(name)}» недоступен: {msg}"
            self.mixer_panel.set_mic_status(panel_msg, "error")
            if announce:
                self._set_status(panel_msg + " Звуки слотов продолжают работать.", "error", timeout=6000)
            self._mic_retry_at = time.time() + 3.0
        return ok

    def _on_mic_event(self, kind: str, message: str):
        if kind == "error":
            self.engine.stop_microphone()
            self._mic_retry_at = time.time() + 3.0
            self.mixer_panel.set_mic_status("Микрофон отключён: " + message, "error")
            self._set_status(
                "Микрофон отключён (" + message + "). Звуки продолжают работать; "
                "подключите гарнитуру — поток восстановится автоматически.",
                "error", timeout=9000,
            )

    def _startup_mixer_setup(self):
        recovery = {"status": "none", "message": ""}
        if self._device_session is not None:
            try:
                recovery = self._device_session.recover_stale_session()
            except Exception as exc:
                recovery = {"status": "failed", "message": f"Ошибка проверки сессии устройств: {_short_error(exc)}"}
        if recovery.get("message"):
            self._startup_notices.append(recovery)
        self._refresh_mic_devices(keep_name=False, restart=False)
        self._push_mixer_config()
        self._start_selected_mic(announce=False)
        self._startup_done = True
        self._apply_monitor_state()
        if self._auto_default_mic:
            if self._path_ok_for_default_mic():
                ok, msg = self._apply_default_mic_for_output(announce=False, save=False)
                if not ok and msg:
                    self._startup_notices.append({"status": "warn", "message": msg})
            else:
                if self._open_error:
                    why = "аудиовыход не открылся"
                elif self._mixer_cfg.get("enabled", True) and self._mic_device_name:
                    snap = self.engine.get_meters()
                    why = "микрофон недоступен: " + str(snap.get("error") or "не открылся")
                else:
                    why = "виртуальный кабель не выбран"
                self._startup_notices.append({
                    "status": "warn",
                    "message": "Устройство записи Windows не переключалось — " + why + ".",
                })
        shown_notice = False
        for notice in reversed(self._startup_notices):
            status = notice.get("status")
            if status in ("restored", "partial", "failed", "cleared", "warn", "active-other"):
                if status == "restored":
                    kind = "ok"
                elif status in ("cleared",):
                    kind = "info"
                else:
                    kind = "warn"
                self._set_status(notice.get("message", ""), kind, timeout=9000)
                shown_notice = True
                break
        if not shown_notice and not self._config_load_error:
            self._restore_status()
        self.mixer_panel.refresh_all()

    def _restart_lost_streams(self, force: bool = False):
        """Watchdog: переподключает выход/микрофон, если устройство пропало и вернулось."""
        now = time.time()
        if self._current_device_name and not self.engine.is_open:
            if force or now >= self._output_retry_at:
                self._output_retry_at = now + 3.0
                idx = next((i for i, d in enumerate(self.devices) if d["name"] == self._current_device_name), None)
                if idx is None:
                    self._refresh_devices()
                    idx = next((i for i, d in enumerate(self.devices) if d["name"] == self._current_device_name), None)
                if idx is not None and self._open_device(idx):
                    self._output_retry_at = 0.0
                    self._set_status(
                        f"Аудиовыход снова подключён: «{self._current_device_name}».",
                        "ok", timeout=4000,
                    )
                    self.mixer_panel.refresh_output_state()
                    if self._auto_default_mic and self._path_ok_for_default_mic():
                        self._apply_default_mic_for_output(announce=False, save=True)
                elif self._open_error:
                    self._set_status(
                        f"Аудиовыход «{self._current_device_name}» недоступен: {self._open_error}. "
                        "Звук и голос временно не передаются.",
                        "error", timeout=6000,
                    )
        if (self._mixer_cfg.get("enabled", True) and self._mic_device_name
                and getattr(self, "_startup_done", False)):
            snap = self.engine.get_meters()
            if snap.get("state") != "running":
                if force or now >= self._mic_retry_at:
                    self._mic_retry_at = now + 3.0
                    try:
                        fresh = list_input_devices()
                    except Exception:
                        fresh = []
                    dev = next((d for d in fresh if d["name"] == self._mic_device_name), None)
                    if dev is not None:
                        ok, msg = self.engine.start_microphone(dev["index"])
                        if ok:
                            self._mic_retry_at = 0.0
                            self.mixer_panel.set_mic_status("Микрофон снова подключён. " + msg, "ok")
                            self._set_status(
                                f"Микрофон снова подключён: «{_short_device_name(self._mic_device_name)}».",
                                "ok", timeout=3500,
                            )
                        else:
                            self.mixer_panel.set_mic_status("Микрофон недоступен: " + msg, "error")

    def _health_tick(self):
        try:
            self._restart_lost_streams(force=False)
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Микрофон Windows по умолчанию (Device Manager, все три роли)
    # ------------------------------------------------------------------
    def _init_device_manager(self):
        class _Backend:
            @staticmethod
            def list_capture_endpoints():
                return list_capture_endpoints()

            @staticmethod
            def get_default_capture(role):
                return get_default_capture_endpoint_id(role)

            @staticmethod
            def set_default_capture(eid, roles):
                set_default_capture_endpoint(eid, roles)

        self._device_session = DeviceSessionManager(_Backend(), DEVICE_SESSION_PATH)

    def _virtual_mic_target(self):
        """(endpoint_id, имя) устройства записи виртуального кабеля для текущего вывода."""
        current = next(
            (d for d in self.devices if d["name"] == self._current_device_name and d["virtual"]),
            None,
        )
        if current is None:
            current = next((d for d in self.devices if d["virtual"]), None)
        if current is None:
            return None, None
        try:
            eid, name = _find_virtual_capture_endpoint(current["name"])
        except Exception:
            return None, None
        return eid, (name or _expected_mic_name(current["name"]) or current["name"])

    def _path_ok_for_default_mic(self) -> bool:
        """Можно ли переключать устройство записи Windows: тракт уже проверен?"""
        if not self.engine.is_open or self._open_error:
            return False
        d = next((x for x in self.devices if x["name"] == self._current_device_name), None)
        if d is None or not d["virtual"]:
            return False
        if self._mixer_cfg.get("enabled", True) and self._mic_device_name:
            snap = self.engine.get_meters()
            if snap.get("state") != "running":
                return False
        eid, _name = self._virtual_mic_target()
        return bool(eid)

    def _apply_default_mic_for_output(self, announce: bool = True, save: bool = True):
        if self._device_session is None:
            return False, "Менеджер устройств ещё не готов."
        eid, mic_name = self._virtual_mic_target()
        if not eid:
            msg = "Виртуальный микрофон не найден. Проверьте, что виртуальный аудиокабель установлен и включён."
            if announce:
                self._set_status(msg, "warn", timeout=6000)
            return False, msg
        ok, msg = self._device_session.apply(
            eid, mic_name or "", fallback_previous=self._legacy_default_mic_prev,
        )
        if ok:
            self._legacy_default_mic_prev = {}
            self._default_mic_prev = self._device_session.previous_summary()
            self._default_mic_name = mic_name or ""
            self._default_mic_target_id = eid
            self._default_mic_enabled = self._device_session.has_session()
            if announce:
                self._set_status(
                    msg + " Игры без выбора микрофона будут использовать его.",
                    "ok", timeout=6000,
                )
            if save:
                self._schedule_save()
        else:
            if announce:
                self._set_status(msg, "warn", timeout=7000)
        if hasattr(self, "mixer_panel"):
            self.mixer_panel.refresh_default_mic_state()
        return ok, msg

    def _enable_default_mic(self, save: bool = True, announce: bool = True):
        """Включает автопереключение и сразу назначает виртуальный микрофон."""
        self._auto_default_mic = True
        ok, msg = self._apply_default_mic_for_output(announce=False, save=False)
        if save:
            self._save_config()
        if announce:
            if ok:
                self._set_status(msg + " Игры без выбора микрофона будут использовать его.", "ok", timeout=6000)
            else:
                self._set_status(msg, "warn", timeout=7000)
        if hasattr(self, "mixer_panel"):
            self.mixer_panel.sync_auto_default_mic(self._auto_default_mic)
            self.mixer_panel.refresh_default_mic_state()
        return ok, msg

    def _restore_default_mic(self):
        """Возвращает прежний микрофон по умолчанию. Возвращает (успех, текст)."""
        if self._device_session is None:
            return True, "Прежний микрофон восстанавливать не требуется."
        ok, msg = self._device_session.restore()
        self._default_mic_prev = self._device_session.previous_summary()
        self._default_mic_enabled = self._device_session.has_session()
        if ok:
            self._default_mic_name = ""
        if hasattr(self, "mixer_panel"):
            self.mixer_panel.refresh_default_mic_state()
        return ok, msg

    def _disable_default_mic(self, save: bool = True, announce: bool = True):
        ok, msg = self._restore_default_mic()
        self._auto_default_mic = False
        if ok:
            self._default_mic_enabled = False
            self._default_mic_prev = {}
            self._default_mic_name = ""
        if save:
            self._save_config()
        if announce:
            self._set_status(msg, "info" if ok else "warn", timeout=5500)
        if hasattr(self, "mixer_panel"):
            self.mixer_panel.sync_auto_default_mic(self._auto_default_mic)
            self.mixer_panel.refresh_default_mic_state()
        return ok, msg

    def _on_mixer_auto_default_toggled(self, checked: bool):
        if bool(checked) == bool(self._auto_default_mic) and not self._default_mic_enabled:
            self.mixer_panel.sync_auto_default_mic(self._auto_default_mic)
            return
        if checked:
            if not self._path_ok_for_default_mic():
                # Тракт ещё не готов — просто запоминаем настройку, применим,
                # когда выход и микрофон будут открыты.
                self._auto_default_mic = True
                self._save_config()
                self.mixer_panel.refresh_default_mic_state()
                self.mixer_panel.sync_auto_default_mic(True)
                self._set_status(
                    "Автопереключение микрофона Windows включено — применится, когда выход и микрофон будут готовы.",
                    "info", timeout=4500,
                )
                return
            self._enable_default_mic(save=True, announce=True)
        else:
            self._disable_default_mic(save=True, announce=True)

    def _restore_default_mic_manual(self):
        ok, msg = self._restore_default_mic()
        self._set_status(msg, "ok" if ok else "warn", timeout=7000)
        self._save_config()
        return ok, msg

    def _discard_device_session(self):
        if self._device_session is None:
            return
        msg = self._device_session.discard()
        self._default_mic_prev = {}
        self._default_mic_enabled = False
        self._legacy_default_mic_prev = {}
        self._set_status(msg + " Устройства Windows не изменялись.", "info", timeout=4500)
        self._save_config()
        self.mixer_panel.refresh_default_mic_state()

    # ------------------------------------------------------------------
    # Строка состояния
    # ------------------------------------------------------------------
    def _default_status(self):
        if not self.devices:
            return (
                "Аудиовыход не найден. Подключите устройство вывода или установите VB-Audio Virtual Cable.",
                "error",
            )
        if self._open_error:
            return (f"Не удалось открыть «{self._current_device_name}»: {self._open_error}", "error")
        d = next((x for x in self.devices if x["name"] == self._current_device_name), None)
        if d is None:
            return ("Устройство вывода не выбрано.", "warn")
        if d["virtual"]:
            mic = _expected_mic_name(d["name"])
            mixer_on = bool(self._mixer_cfg.get("enabled", True) and self._mic_device_name)
            lead = "Голос и звуки идут в" if mixer_on else "Звук идёт в"
            if mic:
                return (
                    f"{lead} «{_short_device_name(d['name'])}». "
                    f"В игре или чате выберите микрофон «{mic}».",
                    "ok",
                )
            return (
                f"{lead} «{d['name']}». В игре или чате выберите микрофон этого виртуального кабеля.",
                "ok",
            )
        if any(x["virtual"] for x in self.devices):
            return (f"«{d['name']}» — обычный вывод (в колонки). Для микрофона выберите ★-устройство.", "warn")
        return (
            f"«{d['name']}» — обычный вывод. Виртуальный кабель не найден: установите VB-Audio Virtual Cable.",
            "warn",
        )

    def _set_status(self, text: str, kind: str = "info", timeout=3500):
        color = _status_color(kind)
        self.status_label.setStyleSheet(f"color: {color}; font-size: 12px; padding-top: 2px;")
        self.status_label.setText(text)
        self.status_label.setToolTip(text)
        if timeout is None:
            self._status_timer.stop()
        else:
            self._status_timer.start(int(timeout))

    def _restore_status(self):
        if self._capture_slot is not None:
            return
        text, kind = self._default_status()
        self._set_status(text, kind, timeout=None)

    # ------------------------------------------------------------------
    # Рейдж-режим: звук неестественно громкий (усиление + клиппинг)
    # ------------------------------------------------------------------
    def _update_rage_button(self):
        on = bool(self._rage_mode)
        self.rage_btn.setText("🔥 РЕЙДЖ" if on else "🔥 Рейдж")
        tip = (
            "Рейдж-режим: звук становится неестественно громким и искажается.\n"
            "Каждый звук нормализуется по максимуму и усиливается сверх предела "
            "с жёстким ограничением — громче обычного максимума.\n"
            "Осторожно: очень громко, берегите слух и динамики!"
        )
        if on:
            tip += "\nСейчас включён. Нажмите, чтобы выключить."
        self.rage_btn.setToolTip(tip)

    def _on_rage_toggled(self, checked: bool):
        self._rage_mode = bool(checked)
        self.engine.set_rage(self._rage_mode)
        self._update_rage_button()
        self._save_config()
        if self._rage_mode:
            self._set_status(
                "Рейдж-режим включён: звук усилен до предела и искажается. Осторожно, очень громко!",
                "warn", timeout=4500,
            )
        else:
            self._set_status("Рейдж-режим выключен.", "info", timeout=2000)

    # ------------------------------------------------------------------
    # Слоты: отрисовка состояния, нажатия, воспроизведение
    # ------------------------------------------------------------------
    def _pad_ui(self, slot: int):
        pad = self.pads[slot]
        btn = self.buttons[slot]
        has_file = bool(pad.get("path"))
        btn.empty = not has_file
        btn.title = pad.get("name") or ""
        hk = pad.get("hotkey")
        btn.hotkey = hk["label"] if hk else ""
        btn.loop = bool(pad.get("loop"))
        btn.missing = bool(pad.get("missing")) if has_file else False
        btn.capturing = (self._capture_slot == slot)
        playing = bool(pad.get("token"))
        btn.playing = playing
        if not playing:
            btn.progress = 0.0

        if not has_file:
            btn.setToolTip("Нажмите, чтобы выбрать звук.\nАудиофайлы можно перетащить в окно.")
        elif pad.get("missing"):
            btn.setToolTip(f"Файл не найден:\n{pad['path']}\nНажмите, чтобы выбрать другой файл.")
        else:
            tip = f"{pad['name']}\n{pad['path']}"
            if pad.get("loop"):
                tip += "\nПовтор: вкл."
            if hk:
                tip += f"\nКлавиша: {hk['label']}"
            tip += "\nПКМ — меню слота"
            btn.setToolTip(tip)
        btn.update()

    def _clear_playing_state(self):
        for i, pad in enumerate(self.pads):
            pad["token"] = None
            self.buttons[i].progress = 0.0
            self._pad_ui(i)
        self._timer.stop()

    def _on_pad_clicked(self, slot: int):
        if self._capture_slot is not None:
            self._end_capture()
            return
        self.setFocus()
        pad = self.pads[slot]
        if not pad.get("path") or pad.get("missing"):
            self._choose_file(slot)
        else:
            self._toggle_pad(slot)

    def _toggle_pad(self, slot: int):
        if self._capture_slot is not None:
            return
        pad = self.pads[slot]
        if not pad.get("path"):
            return

        # Уже играет — останавливаем
        if pad.get("token"):
            self.engine.stop(slot)
            pad["token"] = None
            self._pad_ui(slot)
            if not any(p.get("token") for p in self.pads):
                self._timer.stop()
            return

        if pad.get("missing"):
            return
        path = pad["path"]
        if not os.path.isfile(path):
            pad["missing"] = True
            self._pad_ui(slot)
            self._set_status(
                f"Файл не найден: {path}. Нажмите на слот, чтобы выбрать другой.",
                "error", timeout=6000,
            )
            self._save_config()
            return
        if not self.engine.is_open:
            text, kind = self._default_status()
            if kind != "error":
                text, kind = "Нет активного аудиовыхода — выберите устройство вывода в списке сверху.", "error"
            self._set_status(text, kind, timeout=5000)
            return
        try:
            token = self.engine.play(slot, path, loop=bool(pad.get("loop")))
        except Exception as exc:
            self._set_status(
                f"Не удалось воспроизвести «{pad.get('name')}»: {_short_error(exc)}",
                "error", timeout=5000,
            )
            return
        pad["token"] = token
        self._pad_ui(slot)
        if not self._timer.isActive():
            self._timer.start()

    def _on_voice_finished(self, uid: int, token: int):
        if not (0 <= uid < SLOTS):
            return
        pad = self.pads[uid]
        if pad.get("token") == token:
            pad["token"] = None
            self._pad_ui(uid)
        if not any(p.get("token") for p in self.pads):
            self._timer.stop()

    def _tick(self):
        active = False
        for slot, pad in enumerate(self.pads):
            if not pad.get("token"):
                continue
            if not self.engine.is_playing(slot):
                pad["token"] = None
                self._pad_ui(slot)
                continue
            active = True
            prog = self.engine.get_progress(slot)
            self.buttons[slot].progress = prog if prog is not None else 0.0
            self.buttons[slot].update()
        if not active:
            self._timer.stop()

    def _stop_all(self):
        if not any(p.get("token") for p in self.pads):
            return
        self.engine.stop_all()
        self._clear_playing_state()
        self._set_status("Все звуки остановлены.", "info", timeout=1800)

    # ------------------------------------------------------------------
    # Работа со звуками
    # ------------------------------------------------------------------
    def _choose_file(self, slot: int):
        start_dir = self._last_dir if os.path.isdir(self._last_dir) else SOUNDS_DIR
        if not os.path.isdir(start_dir):
            start_dir = os.path.expanduser("~")
        path, _ = QFileDialog.getOpenFileName(
            self, f"Выберите звук для слота {slot + 1}", start_dir, AUDIO_FILTER
        )
        if not path:
            self._restore_status()
            return
        self._assign_file(slot, path)
        self.setFocus()

    def _assign_file(self, slot: int, path: str, announce: bool = True, save: bool = True) -> bool:
        path = os.path.abspath(path)
        try:
            self.engine.load(path)
        except Exception as exc:
            if announce:
                self._set_status(
                    f"Не удалось добавить «{os.path.basename(path)}»: {_short_error(exc)}",
                    "error", timeout=6000,
                )
            return False

        pad = self.pads[slot]
        if pad.get("token"):
            self.engine.stop(slot)
        pad["path"] = path
        pad["name"] = _pretty_name(path)
        pad["missing"] = False
        pad["loop"] = False
        pad["token"] = None
        parent = os.path.dirname(path)
        if os.path.isdir(parent):
            self._last_dir = parent
        self._pad_ui(slot)
        if not any(p.get("token") for p in self.pads):
            self._timer.stop()
        if save:
            self._save_config()
        if announce:
            self._set_status(f"Звук «{pad['name']}» добавлен в слот {slot + 1}.", "ok", timeout=2600)
        return True

    def _remove_pad(self, slot: int):
        pad = self.pads[slot]
        self.engine.stop(slot)
        had_hotkey = bool(pad.get("hotkey"))
        self.pads[slot] = self._make_empty_pad()
        if had_hotkey and self._capture_slot is None:
            self._apply_all_hotkeys()
        self._pad_ui(slot)
        if not any(p.get("token") for p in self.pads):
            self._timer.stop()
        self._save_config()
        self._set_status(f"Слот {slot + 1} освобождён.", "info", timeout=2000)

    def _set_loop(self, slot: int, checked: bool):
        pad = self.pads[slot]
        if not pad.get("path"):
            return
        pad["loop"] = bool(checked)
        if pad.get("token"):
            self.engine.set_loop(slot, pad["loop"])
        self._pad_ui(slot)
        self._save_config()
        self._set_status(
            f"Повтор для «{pad['name']}»: {'вкл.' if pad['loop'] else 'выкл.'}",
            "info", timeout=1800,
        )

    def _show_pad_menu(self, slot: int, global_pos):
        pad = self.pads[slot]
        menu = QMenu(self)
        if pad.get("path"):
            if pad.get("missing"):
                act = menu.addAction("Выбрать файл…")
                act.triggered.connect(lambda: self._choose_file(slot))
                act = menu.addAction("Убрать слот")
                act.triggered.connect(lambda: self._remove_pad(slot))
            else:
                act = menu.addAction("Остановить" if pad.get("token") else "Воспроизвести")
                act.triggered.connect(lambda: self._toggle_pad(slot))
                act = menu.addAction("Выбрать другой файл…")
                act.triggered.connect(lambda: self._choose_file(slot))
                act = menu.addAction("Повторять по кругу")
                act.setCheckable(True)
                act.setChecked(bool(pad.get("loop")))
                act.toggled.connect(lambda checked, s=slot: self._set_loop(s, checked))
                menu.addSeparator()
                act = menu.addAction("Назначить клавишу…")
                act.triggered.connect(lambda: self._begin_capture(slot))
                if pad.get("hotkey"):
                    act = menu.addAction("Снять клавишу")
                    act.triggered.connect(lambda: self._clear_hotkey(slot))
                menu.addSeparator()
                act = menu.addAction("Убрать звук")
                act.triggered.connect(lambda: self._remove_pad(slot))
        else:
            act = menu.addAction("Выбрать файл…")
            act.triggered.connect(lambda: self._choose_file(slot))
            if pad.get("hotkey"):
                act = menu.addAction("Снять клавишу")
                act.triggered.connect(lambda: self._clear_hotkey(slot))
        menu.addSeparator()
        act = menu.addAction("Настройки и горячие клавиши…")
        act.triggered.connect(self._open_settings)
        menu.exec(global_pos)

    def _open_settings(self):
        if self._capture_slot is not None:
            self._end_capture()
        dlg = SettingsDialog(self)
        dlg.exec()
        self._apply_all_hotkeys()
        self._restore_status()
        self.setFocus()

    # ------------------------------------------------------------------
    # Горячие клавиши
    # ------------------------------------------------------------------
    @staticmethod
    def _is_global_key(vk: int, mods: int) -> bool:
        if mods:
            return True
        if 0x70 <= vk <= 0x87:              # F1..F24
            return True
        if 0x60 <= vk <= 0x6F or vk == 0x90:  # цифровой блок (NumPad)
            return True
        if 0xB0 <= vk <= 0xB7 or vk in (0xAD, 0xAE):  # мультимедиа-клавиши
            return True
        return False

    def _unregister_global(self):
        self._hotkeys_muted = True
        if self._registered and self._hwnd:
            for hid in self._registered.values():
                try:
                    user32.UnregisterHotKey(self._hwnd, hid)
                except Exception:
                    pass
        self._registered = {}

    def _install_keyboard_hook(self):
        if os.name != "nt" or self._hook_id:
            return
        try:
            self._hook_proc = LowLevelKeyboardProc(self._keyboard_hook_proc)
            hmod = kernel32.GetModuleHandleW(None)
            hook = user32.SetWindowsHookExW(WH_KEYBOARD_LL, self._hook_proc, hmod, 0)
            if hook:
                self._hook_id = hook
                self._hook_ok = True
        except Exception:
            self._hook_id = None
            self._hook_ok = False

    def _uninstall_keyboard_hook(self):
        hook, self._hook_id = self._hook_id, None
        if hook:
            try:
                user32.UnhookWindowsHookEx(hook)
            except Exception:
                pass
        self._hook_proc = None
        self._hook_ok = False

    def _keyboard_hook_proc(self, n_code, w_param, l_param):
        """Низкоуровневый хук: ловит «локальные» клавиши (буквы/цифры) в любом окне."""
        try:
            if n_code == HC_ACTION:
                kb = ctypes.cast(l_param, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
                vk = int(kb.vkCode)
                if w_param in (WM_KEYDOWN, WM_SYSKEYDOWN):
                    if vk not in self._hook_down:
                        self._hook_down.add(vk)
                        if self._hook_ok and not self._hotkeys_muted and self._capture_slot is None:
                            mods = _current_modifier_state()
                            slot = self._local_hotkeys.get((vk, mods))
                            # Клавиши, зарегистрированные через RegisterHotKey, обрабатываются
                            # системой отдельно (WM_HOTKEY); здесь — только обычные клавиши.
                            if slot is not None and not self._is_global_key(vk, mods):
                                self.hotkeyPressed.emit(slot)
                elif w_param in (WM_KEYUP, WM_SYSKEYUP):
                    self._hook_down.discard(vk)
        except Exception:
            pass
        try:
            return user32.CallNextHookEx(self._hook_id, n_code, w_param, l_param)
        except Exception:
            return 0

    def _on_hook_hotkey(self, slot: int):
        if (0 <= slot < SLOTS and self._capture_slot is None
                and not self._hotkeys_muted and not self._loading):
            self._toggle_pad(slot)

    def _apply_all_hotkeys(self):
        self._unregister_global()
        self._local_hotkeys = {}
        used = set()
        for slot, pad in enumerate(self.pads):
            hk = pad.get("hotkey")
            if not hk:
                continue
            try:
                vk, mods = int(hk["vk"]), int(hk["mods"])
            except Exception:
                continue
            key = (vk, mods)
            if key in used:
                continue
            used.add(key)
            registered = False
            if self._hwnd and self._is_global_key(vk, mods):
                hid = HOTKEY_ID_BASE + slot
                try:
                    ok = user32.RegisterHotKey(self._hwnd, hid, mods | MOD_NOREPEAT, vk)
                except Exception:
                    ok = 0
                if ok:
                    self._registered[slot] = hid
                    registered = True
            if not registered:
                self._local_hotkeys[key] = slot
        self._hotkeys_muted = False

    def _on_hotkey_message(self, wparam: int):
        slot = int(wparam) - HOTKEY_ID_BASE
        if 0 <= slot < SLOTS and self._capture_slot is None and not self._hotkeys_muted:
            self._toggle_pad(slot)

    def _begin_capture(self, slot: int):
        pad = self.pads[slot]
        if not pad.get("path"):
            return
        old = self._capture_slot
        self._capture_slot = slot
        self._unregister_global()
        self._set_status(
            f"Нажмите клавишу для слота «{pad['name']}». Esc — отмена, Backspace — снять клавишу.",
            "info", timeout=None,
        )
        if old is not None and old != slot:
            self._pad_ui(old)
        self._pad_ui(slot)
        self.setFocus()

    def _end_capture(self, message: str | None = None, kind: str = "info"):
        if self._capture_slot is None:
            return
        slot = self._capture_slot
        self._capture_slot = None
        self._apply_all_hotkeys()
        self._pad_ui(slot)
        if message is None:
            self._restore_status()
        else:
            self._set_status(message, kind, timeout=5500)

    def _clear_hotkey(self, slot: int):
        pad = self.pads[slot]
        if not pad.get("hotkey"):
            return
        pad["hotkey"] = None
        if self._capture_slot is None:
            self._apply_all_hotkeys()
        self._pad_ui(slot)
        self._save_config()
        if self._capture_slot is None:
            self._set_status("Горячая клавиша снята.", "info", timeout=2000)

    @staticmethod
    def _mods_from_event(event) -> int:
        mods = 0
        m = event.modifiers()
        if m & Qt.KeyboardModifier.ControlModifier:
            mods |= MOD_CONTROL
        if m & Qt.KeyboardModifier.AltModifier:
            mods |= MOD_ALT
        if m & Qt.KeyboardModifier.ShiftModifier:
            mods |= MOD_SHIFT
        if m & Qt.KeyboardModifier.MetaModifier:
            mods |= MOD_WIN
        return mods

    @staticmethod
    def _hotkey_label(event, vk: int) -> str:
        try:
            label = QKeySequence(event.keyCombination()).toString(QKeySequence.SequenceFormat.NativeText)
        except Exception:
            label = ""
        return label or f"Key{vk}"

    def _assign_hotkey(self, slot: int, vk: int, mods: int, label: str):
        """Назначает клавишу слоту и сохраняет настройки. Возвращает (текст, тип)."""
        # Снимаем такую же комбинацию с других слотов
        for j, other in enumerate(self.pads):
            if j == slot:
                continue
            ohk = other.get("hotkey")
            if ohk and int(ohk.get("vk", -1)) == vk and int(ohk.get("mods", -1)) == mods:
                other["hotkey"] = None
                self._pad_ui(j)

        pad = self.pads[slot]
        pad["hotkey"] = {"label": label, "vk": vk, "mods": mods}
        self._capture_slot = None
        self._apply_all_hotkeys()
        self._pad_ui(slot)
        self._save_config()

        name = pad.get("name") or "звук"
        if slot in self._registered:
            return f"Клавиша {label} назначена на «{name}» — работает глобально.", "ok"
        if self._local_hotkeys.get((vk, mods)) == slot:
            if self._is_global_key(vk, mods):
                return (
                    f"Клавиша {label} занята другой программой — сработает только в активном окне LoudPad.",
                    "warn",
                )
            if self._hook_ok:
                return (
                    f"Клавиша {label} → «{name}»: работает и в свёрнутом окне, но срабатывает "
                    "в любой программе (в том числе при наборе текста) — для игр лучше F-клавиши или сочетания.",
                    "ok",
                )
            return (
                f"Клавиша {label} → «{name}» (только при активном окне; глобально — F1–F12, NumPad, Ctrl/Alt+…).",
                "ok",
            )
        return f"Не удалось назначить клавишу {label}.", "error"

    def _capture_key(self, event):
        slot = self._capture_slot
        if slot is None:
            return
        key = event.key()
        if key == Qt.Key.Key_Escape:
            self._end_capture("Назначение клавиши отменено.")
            return
        if key in (Qt.Key.Key_Backspace, Qt.Key.Key_Delete):
            self.pads[slot]["hotkey"] = None
            self._end_capture("Горячая клавиша снята.")
            self._save_config()
            return

        vk = int(event.nativeVirtualKey() or 0)
        if vk <= 0 or vk in MODIFIER_VKS:
            return

        mods = self._mods_from_event(event)
        label = self._hotkey_label(event, vk)
        msg, kind = self._assign_hotkey(slot, vk, mods, label)
        self._set_status(msg, kind, timeout=5500)

    # ------------------------------------------------------------------
    # Клавиатура и drag & drop
    # ------------------------------------------------------------------
    def keyPressEvent(self, event):
        if self._capture_slot is not None:
            self._capture_key(event)
            event.accept()
            return
        if event.isAutoRepeat():
            event.accept()
            return
        vk = int(event.nativeVirtualKey() or 0)
        mods = 0
        m = event.modifiers()
        if m & Qt.KeyboardModifier.ControlModifier:
            mods |= MOD_CONTROL
        if m & Qt.KeyboardModifier.AltModifier:
            mods |= MOD_ALT
        if m & Qt.KeyboardModifier.ShiftModifier:
            mods |= MOD_SHIFT
        if m & Qt.KeyboardModifier.MetaModifier:
            mods |= MOD_WIN

        slot = self._local_hotkeys.get((vk, mods))
        if slot is not None:
            self._toggle_pad(slot)
            event.accept()
            return
        if event.key() == Qt.Key.Key_Escape and any(p.get("token") for p in self.pads):
            self._stop_all()
            event.accept()
            return
        super().keyPressEvent(event)

    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event):
        if not event.mimeData().hasUrls():
            event.ignore()
            return
        if self._capture_slot is not None:
            self._end_capture()
        paths = []
        for url in event.mimeData().urls():
            if not url.isLocalFile():
                continue
            p = url.toLocalFile()
            if os.path.isdir(p):
                try:
                    entries = sorted(os.listdir(p))
                except OSError:
                    entries = []
                for n in entries:
                    full = os.path.join(p, n)
                    if os.path.isfile(full) and os.path.splitext(n)[1].lower() in AUDIO_EXTS:
                        paths.append(full)
            else:
                paths.append(p)
        event.acceptProposedAction()
        if not paths:
            self._set_status("В перетащенных объектах не найдено аудиофайлов.", "warn", timeout=4000)
            return

        added = 0
        failed = []
        for p in paths:
            slot = next((i for i, pd in enumerate(self.pads) if not pd.get("path")), None)
            if slot is None:
                failed.append("свободные слоты закончились")
                break
            if self._assign_file(slot, p, announce=False, save=False):
                added += 1
            else:
                failed.append(os.path.basename(p))
        if added:
            self._save_config()
        if failed and not added:
            tail = "…" if len(failed) > 3 else ""
            self._set_status(
                "Не удалось добавить: " + ", ".join(failed[:3]) + tail + ".",
                "error", timeout=6500,
            )
        elif failed:
            extra = f" и ещё {len(failed) - 3}" if len(failed) > 3 else ""
            self._set_status(
                f"Добавлено звуков: {added}. Пропущено: {', '.join(failed[:3])}{extra}.",
                "warn", timeout=6000,
            )
        elif added:
            self._set_status(f"Добавлено звуков: {added}.", "ok", timeout=2500)
        self.setFocus()

    # ------------------------------------------------------------------
    # Сохранение и загрузка настроек (pads.json рядом с программой)
    # ------------------------------------------------------------------
    @staticmethod
    def _stored_path(path: str) -> str:
        try:
            rel = os.path.relpath(path, APP_DIR)
            if rel != "." and not rel.startswith("..") and not os.path.isabs(rel):
                return rel.replace("\\", "/")
        except ValueError:
            pass
        return path

    def _load_settings(self):
        cfg = {}
        raw_text = None
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as fh:
                raw_text = fh.read()
            cfg = json.loads(raw_text)
            if not isinstance(cfg, dict):
                raise ValueError("корень файла настроек должен быть объектом JSON")
        except FileNotFoundError:
            cfg = {}
        except Exception as exc:
            # Файл настроек повреждён: сохраняем исходник в резервную копию,
            # показываем понятное сообщение и работаем со значениями по умолчанию,
            # не перезаписывая оригинал до первого сохранения.
            cfg = {}
            self._config_load_error = _short_error(exc, 200)
            try:
                stamp = time.strftime("%Y%m%d-%H%M%S")
                backup = CONFIG_PATH + f".corrupt-{stamp}.bak"
                if os.path.isfile(CONFIG_PATH):
                    shutil.copy2(CONFIG_PATH, backup)
                    self._config_backup_name = os.path.basename(backup)
            except Exception:
                pass

        try:
            version = int(cfg.get("version", 1))
        except Exception:
            version = 1
        if version < CONFIG_VERSION:
            self._migrated_from_version = version
            # Резервная копия старой конфигурации перед первой записью нового формата.
            try:
                if os.path.isfile(CONFIG_PATH) and not self._config_load_error:
                    backup = f"{CONFIG_PATH}.bak-v{version}"
                    if not os.path.exists(backup):
                        shutil.copy2(CONFIG_PATH, backup)
                        self._config_backup_name = backup
            except Exception:
                pass

        # Тема оформления и одноразовое предложение зимней темы (обновление 1.1.0).
        theme = cfg.get("theme")
        self._theme_mode = theme if theme in _THEME_ORDER else "dark"
        self._winter_promo_seen = bool(cfg.get("winter_promo_seen", False))

        dev = cfg.get("device")
        self._current_device_name = dev if isinstance(dev, str) and dev else None

        try:
            vol_num = float(cfg.get("volume", 90))
        except Exception:
            vol_num = 90.0
        # В старых версиях громкость хранилась долей 0..1 — переводим в проценты.
        if version < 2 and 0.0 < vol_num <= 1.0:
            vol_num *= 100.0
        vol = max(0, min(100, int(round(vol_num))))
        self.volume_slider.blockSignals(True)
        self.volume_slider.setValue(vol)
        self.volume_slider.blockSignals(False)
        self._on_volume_changed(vol)

        self._rage_mode = bool(cfg.get("rage", False))
        self.rage_btn.blockSignals(True)
        self.rage_btn.setChecked(self._rage_mode)
        self.rage_btn.blockSignals(False)
        self._update_rage_button()
        self.engine.set_rage(self._rage_mode)

        last_dir = cfg.get("last_dir")
        if isinstance(last_dir, str) and os.path.isdir(last_dir):
            self._last_dir = last_dir

        # Старые поля 1.0–1.1: прежний микрофон Windows (для миграции сессии).
        legacy_prev = {}
        old_prev = cfg.get("default_mic_prev")
        if isinstance(old_prev, dict):
            for key in ("console", "comms"):
                val = old_prev.get(key)
                if isinstance(val, str) and val:
                    legacy_prev[key] = val
        self._legacy_default_mic_prev = legacy_prev
        self._default_mic_prev = dict(legacy_prev)
        self._default_mic_name = ""

        # Микшер (новое в 1.2.0). Для старых конфигураций автопереключение
        # микрофона Windows по умолчанию включается по требованию версии 1.2.0;
        # для конфигураций v4 берётся сохранённый выбор пользователя.
        raw_mixer = cfg.get("mixer")
        if version >= CONFIG_VERSION:
            top_default = cfg.get("default_mic")
            default_auto = bool(top_default) if isinstance(top_default, bool) else True
            self._mixer_cfg = normalize_mixer_config(raw_mixer, default_auto=default_auto)
            if isinstance(raw_mixer, dict) and "auto_default_mic" in raw_mixer:
                self._auto_default_mic = bool(self._mixer_cfg["auto_default_mic"])
            else:
                self._auto_default_mic = default_auto
        else:
            self._mixer_cfg = normalize_mixer_config(raw_mixer, default_auto=True)
            self._auto_default_mic = True
        self._mixer_cfg["auto_default_mic"] = bool(self._auto_default_mic)
        self._default_mic_enabled = bool(self._auto_default_mic)
        self._mic_device_name = self._mixer_cfg.get("mic_device")

        pads_cfg = cfg.get("pads")
        if isinstance(pads_cfg, list):
            for i in range(min(SLOTS, len(pads_cfg))):
                p = pads_cfg[i]
                if not isinstance(p, dict):
                    continue
                raw = p.get("path")
                if not isinstance(raw, str) or not raw.strip():
                    continue
                raw = raw.strip()
                path = raw if os.path.isabs(raw) else os.path.normpath(os.path.join(APP_DIR, raw))
                name = p.get("name")
                if not isinstance(name, str) or not name.strip():
                    name = _pretty_name(path)
                hk = None
                h = p.get("hotkey")
                if isinstance(h, dict):
                    try:
                        hvk, hmods = int(h.get("vk")), int(h.get("mods"))
                        hlabel = str(h.get("label") or "").strip()
                    except Exception:
                        hvk, hmods, hlabel = 0, 0, ""
                    if hvk > 0 and hlabel:
                        hk = {"label": hlabel, "vk": hvk, "mods": hmods}
                self.pads[i] = {
                    "path": path,
                    "name": name.strip()[:60],
                    "hotkey": hk,
                    "loop": bool(p.get("loop", False)),
                    "missing": not os.path.isfile(path),
                    "token": None,
                }

        # Применяем сохранённую тему (для старого pads.json без "theme" — тёмная).
        self._apply_theme(self._theme_mode, save=False)
        # Настройки микшера — в виджеты (без сигналов) и в движок.
        if hasattr(self, "mixer_panel"):
            self.mixer_panel.set_config(self._mixer_cfg)
            self.mixer_panel.sync_auto_default_mic(self._auto_default_mic)
            self.mixer_panel.refresh_default_mic_state()
        self._push_mixer_config()

    def _save_config(self):
        try:
            mixer_cfg = self.mixer_panel.get_config() if hasattr(self, "mixer_panel") else dict(self._mixer_cfg)
        except Exception:
            mixer_cfg = dict(self._mixer_cfg)
        mixer_cfg["auto_default_mic"] = bool(self._auto_default_mic)
        mixer_cfg["mic_device"] = self._mic_device_name
        self._mixer_cfg = normalize_mixer_config(mixer_cfg, default_auto=self._auto_default_mic)
        self._mixer_cfg["auto_default_mic"] = bool(self._auto_default_mic)
        prev_summary = {}
        if self._device_session is not None and self._device_session.has_session():
            prev_summary = self._device_session.previous_summary()
        elif isinstance(self._default_mic_prev, dict):
            prev_summary = dict(self._default_mic_prev)
        cfg = {
            "version": CONFIG_VERSION,
            "theme": self._theme_mode,
            "winter_promo_seen": bool(getattr(self, "_winter_promo_seen", True)),
            "device": self._current_device_name,
            "volume": int(self.volume_slider.value()),
            "rage": bool(self._rage_mode),
            "last_dir": self._last_dir,
            "default_mic": bool(self._auto_default_mic),
            "default_mic_prev": prev_summary,
            "mixer": self._mixer_cfg,
            "pads": [],
        }
        for pad in self.pads:
            if not pad.get("path"):
                cfg["pads"].append(None)
            else:
                cfg["pads"].append({
                    "path": self._stored_path(pad["path"]),
                    "name": pad.get("name"),
                    "hotkey": pad.get("hotkey"),
                    "loop": bool(pad.get("loop")),
                })
        tmp = CONFIG_PATH + ".tmp"
        try:
            os.makedirs(APP_DIR, exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(cfg, fh, ensure_ascii=False, indent=2)
            os.replace(tmp, CONFIG_PATH)
        except Exception:
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except Exception:
                pass

    def _show_config_load_error(self):
        backup = self._config_backup_name or "резервная копия не создана"
        text = (
            "Не удалось прочитать файл настроек pads.json:\n"
            f"{self._config_load_error}\n\n"
            "LoudPad запущен со значениями по умолчанию. Исходный файл не удалён: "
            f"резервная копия — {backup}.\n"
            f"Папка настроек: {APP_DIR}"
        )
        self._set_status(
            "Файл настроек pads.json повреждён — загружены значения по умолчанию, "
            f"резервная копия: {backup}.",
            "error", timeout=None,
        )
        if os.environ.get("LOUDPAD_NO_DIALOGS"):
            return
        try:
            QMessageBox.warning(self, f"{APP_NAME} — ошибка конфигурации", text)
        except Exception:
            pass

    def closeEvent(self, event):
        try:
            if hasattr(self, "_save_timer"):
                self._save_timer.stop()
            if hasattr(self, "_health_timer"):
                self._health_timer.stop()
        except Exception:
            pass
        self._save_config()
        if self._device_session is not None and self._device_session.has_session():
            restore_ok, restore_msg = True, ""
            try:
                restore_ok, restore_msg = self._restore_default_mic()
            except Exception as exc:
                restore_ok, restore_msg = False, _short_error(exc)
            if not restore_ok and not os.environ.get("LOUDPAD_NO_DIALOGS"):
                # Не закрываем окно молча, если прежний микрофон Windows вернуть
                # не удалось (устройство отключено): показываем понятное
                # предупреждение. Сессия остаётся на диске для ручного восстановления.
                try:
                    QMessageBox.warning(
                        self,
                        f"{APP_NAME} — микрофон Windows не восстановлен",
                        (restore_msg or "Не удалось вернуть прежний микрофон Windows.")
                        + "\n\nСохранённая сессия оставлена. Подключите прежний микрофон и при следующем "
                          "запуске LoudPad восстановит его автоматически, либо нажмите «Вернуть прежний "
                          "микрофон Windows» на вкладке «Микшер».",
                    )
                except Exception:
                    pass
        try:
            self.mixer_panel.shutdown()
        except Exception:
            pass
        self._timer.stop()
        self._status_timer.stop()
        self._unregister_global()
        self._uninstall_keyboard_hook()
        try:
            QApplication.instance().removeNativeEventFilter(self._hotkey_filter)
        except Exception:
            pass
        try:
            self.engine.close()
        except Exception:
            pass
        event.accept()

class SettingsDialog(QDialog):
    """Окно настроек: тема оформления, автор, горячие клавиши всех слотов."""

    SLOT_W = 30
    NAME_W = 300
    BIND_W = 150
    ASSIGN_W = 150
    CLEAR_W = 76
    GAP = 8

    def __init__(self, main_window):
        super().__init__(main_window)
        self.main = main_window
        self._capture_slot = None
        self._rows = []
        self._theme_buttons = {}

        self.setWindowTitle("Настройки — LoudPad")
        self.setModal(True)
        self.setStyleSheet(main_window.styleSheet())
        self.resize(820, 780)
        self.setMinimumSize(760, 620)

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)

        title = QLabel("Настройки")
        title.setObjectName("title")
        root.addWidget(title)

        # --- Внешний вид: выбор темы оформления ---
        appearance = QFrame()
        appearance.setObjectName("card")
        appear_layout = QVBoxLayout(appearance)
        appear_layout.setContentsMargins(14, 12, 14, 12)
        appear_layout.setSpacing(8)

        appear_head = QHBoxLayout()
        appear_head.setSpacing(8)
        appear_title = QLabel("Внешний вид")
        appear_title.setObjectName("sectionTitle")
        appear_head.addWidget(appear_title)
        appear_head.addStretch(1)
        appear_now = QLabel("применяется сразу")
        appear_now.setObjectName("hint")
        appear_head.addWidget(appear_now)
        appear_layout.addLayout(appear_head)

        theme_row = QHBoxLayout()
        theme_row.setSpacing(8)
        self._theme_group = QButtonGroup(self)
        self._theme_group.setExclusive(True)
        for mode in _THEME_ORDER:
            btn = QPushButton(_THEME_LABELS[mode])
            btn.setObjectName("segBtn")
            btn.setCheckable(True)
            btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            btn.clicked.connect(lambda checked=False, m=mode: self._on_theme_selected(m))
            self._theme_group.addButton(btn)
            self._theme_buttons[mode] = btn
            theme_row.addWidget(btn, 1)
        appear_layout.addLayout(theme_row)

        self.theme_desc = QLabel()
        self.theme_desc.setObjectName("hint")
        self.theme_desc.setWordWrap(True)
        appear_layout.addWidget(self.theme_desc)
        root.addWidget(appearance)

        # --- О программе и автор ---
        about = QFrame()
        about.setObjectName("card")
        about_layout = QHBoxLayout(about)
        about_layout.setContentsMargins(14, 10, 14, 10)
        about_layout.setSpacing(10)
        about_text = QVBoxLayout()
        about_text.setSpacing(2)
        about_title = QLabel(f"{APP_NAME} {APP_VERSION}  ·  автор vwagq")
        about_title.setObjectName("sectionTitle")
        about_text.addWidget(about_title)
        about_sub = QLabel("Исходный код и обновления: github.com/vwagq/loudpad")
        about_sub.setObjectName("hint")
        about_text.addWidget(about_sub)
        about_layout.addLayout(about_text, 1)
        self.github_btn = QPushButton("Профиль на GitHub ↗")
        self.github_btn.setObjectName("linkBtn")
        self.github_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.github_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.github_btn.setToolTip(f"Открыть профиль {GITHUB_PROFILE_URL} в браузере")
        self.github_btn.clicked.connect(self._open_github)
        about_layout.addWidget(self.github_btn)
        root.addWidget(about)

        hint = QLabel(
            "Горячие клавиши слотов работают, даже когда LoudPad свёрнут: F1–F24, NumPad, "
            "мультимедиа-клавиши и сочетания с Ctrl / Alt / Shift / Win, а также обычные буквы и цифры. "
            "Учтите: назначенная буква или цифра будет срабатывать в любой программе, в том числе при "
            "наборе текста, поэтому для игр лучше выбирать F-клавиши, NumPad или сочетания."
        )
        hint.setObjectName("hint")
        hint.setWordWrap(True)
        root.addWidget(hint)

        if not _is_admin():
            admin_hint = QLabel(
                "LoudPad запущен без прав администратора: в играх и программах, запущенных "
                "от имени администратора, бинды работать не будут. Закройте LoudPad и запустите "
                "его от имени администратора (правый клик по ярлыку → «Запуск от имени администратора»)."
            )
            admin_hint.setObjectName("warnHint")
            admin_hint.setWordWrap(True)
            root.addWidget(admin_hint)

        # Микрофон Windows по умолчанию — для игр без выбора устройства ввода
        self._syncing_default = False
        mic_frame = QFrame()
        mic_frame.setObjectName("slotRow")
        mic_layout = QVBoxLayout(mic_frame)
        mic_layout.setContentsMargins(12, 8, 12, 8)
        mic_layout.setSpacing(4)
        self.default_mic_check = QCheckBox(
            "Сделать виртуальный кабель микрофоном Windows по умолчанию"
        )
        self.default_mic_check.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.default_mic_check.setCursor(Qt.CursorShape.PointingHandCursor)
        self._syncing_default = True
        self.default_mic_check.setChecked(bool(getattr(main_window, "_auto_default_mic", False)))
        self._syncing_default = False
        self.default_mic_check.toggled.connect(self._on_default_mic_toggled)
        mic_layout.addWidget(self.default_mic_check)
        self.default_mic_desc = QLabel()
        self.default_mic_desc.setObjectName("hint")
        self.default_mic_desc.setWordWrap(True)
        mic_layout.addWidget(self.default_mic_desc)
        root.addWidget(mic_frame)
        self._refresh_default_mic_desc()

        # Шапка таблицы
        head = QHBoxLayout()
        head.setSpacing(self.GAP)
        head.setContentsMargins(13, 0, 26, 0)
        for text, width in (
            ("№", self.SLOT_W), ("Звук", self.NAME_W), ("Клавиша", self.BIND_W),
            ("", self.ASSIGN_W), ("", self.CLEAR_W),
        ):
            lbl = QLabel(text)
            lbl.setObjectName("colHeader")
            lbl.setFixedWidth(width)
            lbl.setAlignment(Qt.AlignmentFlag.AlignCenter if text != "Звук" else Qt.AlignmentFlag.AlignLeft)
            head.addWidget(lbl)
        root.addLayout(head)

        # Список слотов
        scroll = QScrollArea()
        scroll.setObjectName("settingsScroll")
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        holder = QWidget()
        holder.setObjectName("settingsList")
        holder_layout = QVBoxLayout(holder)
        holder_layout.setContentsMargins(10, 10, 10, 10)
        holder_layout.setSpacing(6)

        for slot in range(SLOTS):
            frame = QFrame()
            frame.setObjectName("slotRow")
            row = QHBoxLayout(frame)
            row.setContentsMargins(8, 6, 8, 6)
            row.setSpacing(self.GAP)

            num = QLabel(str(slot + 1))
            num.setObjectName("rowNum")
            num.setFixedWidth(self.SLOT_W - 14)
            num.setAlignment(Qt.AlignmentFlag.AlignCenter)
            row.addWidget(num)
            row.addSpacing(self.GAP)

            name = QLabel()
            name.setFixedWidth(self.NAME_W)
            row.addWidget(name)

            bind = QLabel()
            bind.setFixedWidth(self.BIND_W)
            bind.setAlignment(Qt.AlignmentFlag.AlignCenter)
            row.addWidget(bind)

            assign_btn = QPushButton("Назначить…")
            assign_btn.setObjectName("rowBtn")
            assign_btn.setFixedWidth(self.ASSIGN_W)
            assign_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            assign_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            assign_btn.clicked.connect(lambda checked=False, s=slot: self._begin_capture(s))
            row.addWidget(assign_btn)

            clear_btn = QPushButton("Снять")
            clear_btn.setObjectName("rowBtn")
            clear_btn.setFixedWidth(self.CLEAR_W)
            clear_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            clear_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            clear_btn.clicked.connect(lambda checked=False, s=slot: self._on_clear(s))
            row.addWidget(clear_btn)

            holder_layout.addWidget(frame)
            self._rows.append({
                "frame": frame, "num": num, "name": name, "bind": bind,
                "assign": assign_btn, "clear": clear_btn,
            })
        holder_layout.addStretch(1)
        scroll.setWidget(holder)
        root.addWidget(scroll, 1)

        bottom = QHBoxLayout()
        bottom.setSpacing(10)
        self.info_label = QLabel()
        self.info_label.setObjectName("status")
        self.info_label.setWordWrap(True)
        self.info_label.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        bottom.addWidget(self.info_label, 1)
        close_btn = QPushButton("Закрыть")
        close_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        close_btn.clicked.connect(self.reject)
        bottom.addWidget(close_btn)
        root.addLayout(bottom)

        # Снежный слой для зимней темы (поверх окна настроек)
        self._snow = SnowOverlay(self)
        self._snow.setGeometry(self.rect())

        self._refresh_theme_ui()
        self._refresh_rows()
        self._show_info(
            "Выберите «Назначить…» и нажмите нужную клавишу. "
            "Esc — отмена, Backspace / Delete — снять клавишу.",
            "info",
        )

    # ---- тема оформления и автор ----
    def _refresh_theme_ui(self):
        mode = self.main._theme_mode
        for m, btn in self._theme_buttons.items():
            btn.setChecked(m == mode)
        self.theme_desc.setText(_theme_description(mode, self.main._resolved_theme))
        if self.main._resolved_theme == "winter":
            self._snow.setGeometry(self.rect())
            self._snow.start()
        else:
            self._snow.stop()
        QTimer.singleShot(0, self._snow.raise_)

    def _on_theme_selected(self, mode: str):
        if mode not in _THEME_ORDER:
            return
        changed = mode != self.main._theme_mode
        if changed:
            self.main._apply_theme(mode, save=True)
            self.setStyleSheet(self.main.styleSheet())
        self._refresh_theme_ui()
        self._refresh_rows()
        self._refresh_default_mic_desc()
        if changed:
            self._show_info(f"Тема оформления: {_THEME_LABELS[mode]}.", "ok")

    def _open_github(self):
        try:
            ok = QDesktopServices.openUrl(QUrl(GITHUB_PROFILE_URL))
        except Exception:
            ok = False
        if ok:
            self._show_info(f"Профиль автора открыт в браузере: {GITHUB_PROFILE_URL}", "ok")
        else:
            self._show_info(f"Не удалось открыть браузер. Ссылка: {GITHUB_PROFILE_URL}", "warn")

    # ---- микрофон Windows по умолчанию ----
    def _refresh_default_mic_desc(self):
        eid, mic_name = self.main._virtual_mic_target()
        active = bool(getattr(self.main, "_auto_default_mic", False))
        checked = self.default_mic_check.isChecked()
        if active or checked:
            name = mic_name or self.main._default_mic_name or "виртуальный кабель"
            self.default_mic_desc.setText(
                f"Микрофон Windows по умолчанию — «{name}» (роли: обычное, мультимедиа, связь). "
                "При запуске LoudPad сохраняет исходные устройства и переключает запись на виртуальный "
                "кабель, а при выходе возвращает прежние. Если во время работы вы вручную сменили "
                "микрофон в Windows, LoudPad не будет перезаписывать ваш выбор."
            )
        elif not eid:
            self.default_mic_desc.setText(
                "Виртуальный микрофон не найден — проверьте, что аудиокабель установлен и включён."
            )
        else:
            self.default_mic_desc.setText(
                f"Если включить, микрофоном Windows по умолчанию (обычное, мультимедиа, связь) станет «{mic_name}». "
                "Это нужно для игр без настройки микрофона: они берут системный микрофон по умолчанию. "
                "При выходе из LoudPad прежние устройства восстанавливаются."
            )
        self.default_mic_check.setEnabled(bool(eid) or checked)

    def _on_default_mic_toggled(self, checked: bool):
        if self._syncing_default:
            return
        if checked:
            ok, msg = self.main._enable_default_mic()
            if not ok:
                self._syncing_default = True
                self.default_mic_check.setChecked(False)
                self._syncing_default = False
            self._show_info(msg, "ok" if ok else "error")
        else:
            ok, msg = self.main._disable_default_mic()
            self._show_info(msg, "ok" if ok else "warn")
        self._refresh_default_mic_desc()

    # ---- отображение ----
    def _show_info(self, text: str, kind: str = "info"):
        color = _status_color(kind)
        self.info_label.setStyleSheet(f"color: {color}; font-size: 12px;")
        self.info_label.setText(text)
        self.info_label.setToolTip(text)

    def _refresh_rows(self):
        p = _ACTIVE_PALETTE
        for slot, row in enumerate(self._rows):
            pad = self.main.pads[slot]
            has_file = bool(pad.get("path"))
            capturing = self._capture_slot == slot

            frame = row["frame"]
            frame.setObjectName("slotRowCapture" if capturing else "slotRow")
            frame.style().unpolish(frame)
            frame.style().polish(frame)

            if not has_file:
                row["name"].setText("— пусто —")
                row["name"].setStyleSheet(f"color: {p['text_faint']};")
                row["name"].setToolTip("Слот пуст — добавьте звук в главном окне.")
                row["bind"].setText("—")
                row["bind"].setStyleSheet(f"color: {p['text_faint']}; font-size: 11px;")
                row["bind"].setToolTip("")
                row["assign"].setText("Назначить…")
                row["assign"].setEnabled(False)
                row["assign"].setStyleSheet("")
                row["clear"].setEnabled(False)
                continue

            full_name = pad.get("name") or "Звук"
            if pad.get("missing"):
                full_name += "  (файл не найден)"
            fm = QFontMetrics(row["name"].font())
            row["name"].setText(fm.elidedText(full_name, Qt.TextElideMode.ElideRight, self.NAME_W - 4))
            row["name"].setStyleSheet(
                f"color: {p['error'] if pad.get('missing') else p['text']};"
            )
            row["name"].setToolTip(full_name)

            hk = pad.get("hotkey")
            if hk:
                row["bind"].setText(hk.get("label", ""))
                row["bind"].setStyleSheet(
                    f"background-color: {p['bind_bg']}; color: {p['bind_text']}; border-radius: 7px;"
                    "font-weight: 700; font-size: 11px; padding: 3px 6px;"
                )
                row["bind"].setToolTip(f"Клавиша: {hk.get('label', '')}")
                row["clear"].setEnabled(True)
            else:
                row["bind"].setText("не назначена")
                row["bind"].setStyleSheet(f"color: {p['text_faint']}; font-size: 11px; padding: 3px 6px;")
                row["bind"].setToolTip("")
                row["clear"].setEnabled(False)

            if capturing:
                row["assign"].setText("Нажмите клавишу…")
                row["assign"].setStyleSheet(f"color: {p['amber']}; border-color: {p['amber']};")
            else:
                row["assign"].setText("Изменить…" if hk else "Назначить…")
                row["assign"].setStyleSheet("")
            row["assign"].setEnabled(True)

    # ---- захват клавиши ----
    def _begin_capture(self, slot: int):
        pad = self.main.pads[slot]
        if not pad.get("path"):
            return
        self._capture_slot = slot
        self.main._unregister_global()
        self._refresh_rows()
        self.setFocus(Qt.FocusReason.OtherFocusReason)
        try:
            self.grabKeyboard()
        except Exception:
            pass
        self._show_info(
            f"Нажмите клавишу для слота «{pad.get('name') or 'звук'}». "
            "Esc — отмена, Backspace / Delete — снять клавишу.",
            "info",
        )

    def _on_clear(self, slot: int):
        if self._capture_slot is not None:
            self._capture_slot = None
            try:
                self.releaseKeyboard()
            except Exception:
                pass
        self.main._clear_hotkey(slot)
        self._refresh_rows()
        self._show_info("Горячая клавиша снята.", "info")

    def _drop_capture(self, reregister: bool = True):
        if self._capture_slot is None:
            return
        self._capture_slot = None
        try:
            self.releaseKeyboard()
        except Exception:
            pass
        if reregister:
            self.main._apply_all_hotkeys()

    def keyPressEvent(self, event):
        if self._capture_slot is not None:
            if event.isAutoRepeat():
                event.accept()
                return
            key = event.key()
            if key == Qt.Key.Key_Escape:
                self._drop_capture()
                self._refresh_rows()
                self._show_info("Назначение клавиши отменено.", "info")
                event.accept()
                return
            if key in (Qt.Key.Key_Backspace, Qt.Key.Key_Delete):
                slot = self._capture_slot
                self._capture_slot = None
                try:
                    self.releaseKeyboard()
                except Exception:
                    pass
                self.main._clear_hotkey(slot)
                self._refresh_rows()
                self._show_info("Горячая клавиша снята.", "info")
                event.accept()
                return
            vk = int(event.nativeVirtualKey() or 0)
            if vk <= 0 or vk in MODIFIER_VKS:
                event.accept()
                return
            mods = self.main._mods_from_event(event)
            label = self.main._hotkey_label(event, vk)
            slot = self._capture_slot
            self._capture_slot = None
            try:
                self.releaseKeyboard()
            except Exception:
                pass
            msg, kind = self.main._assign_hotkey(slot, vk, mods, label)
            self._refresh_rows()
            self._show_info(msg, kind)
            event.accept()
            return

        if event.key() == Qt.Key.Key_Escape:
            self.reject()
            event.accept()
            return
        super().keyPressEvent(event)

    def done(self, result: int):
        self._drop_capture()
        try:
            self.releaseKeyboard()
        except Exception:
            pass
        super().done(result)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        snow = getattr(self, "_snow", None)
        if snow is not None:
            snow.setGeometry(self.rect())
            if snow.is_running():
                snow.raise_()

    def showEvent(self, event):
        super().showEvent(event)
        self.setFocus(Qt.FocusReason.OtherFocusReason)
        snow = getattr(self, "_snow", None)
        if snow is not None and snow.is_running():
            snow.raise_()


class WinterPromoDialog(QDialog):
    """Одноразовое предложение включить зимнюю тему (после обновления / первого запуска)."""

    def __init__(self, main_window):
        super().__init__(main_window)
        self.main = main_window
        self.setObjectName("promoDialog")
        self.setWindowTitle("Зимняя тема — LoudPad")
        self.setModal(True)
        self.setStyleSheet(main_window.styleSheet())
        self.setFixedWidth(560)

        root = QVBoxLayout(self)
        root.setContentsMargins(18, 18, 18, 16)
        root.setSpacing(12)

        card = QFrame()
        card.setObjectName("promoCard")
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(18, 16, 18, 16)
        card_layout.setSpacing(10)

        head = QHBoxLayout()
        head.setSpacing(12)
        flake = QLabel("❄")
        flake.setObjectName("promoFlake")
        flake.setFixedSize(48, 48)
        flake.setAlignment(Qt.AlignmentFlag.AlignCenter)
        head.addWidget(flake)
        titles = QVBoxLayout()
        titles.setSpacing(1)
        title = QLabel("Зимняя тема уже в LoudPad")
        title.setObjectName("title")
        titles.addWidget(title)
        subtitle = QLabel(f"Новое оформление в обновлении {APP_VERSION}")
        subtitle.setObjectName("hint")
        titles.addWidget(subtitle)
        head.addLayout(titles, 1)
        card_layout.addLayout(head)

        body = QLabel(
            "По окну идёт снег, на кнопках лежат сугробы и сосульки, а края интерфейса "
            "покрываются инеем. Зимняя тема не меняет звуки, слоты и горячие клавиши — "
            "это только оформление, и включить его можно в любой момент."
        )
        body.setObjectName("promoText")
        body.setWordWrap(True)
        card_layout.addWidget(body)

        where = QLabel(
            "Где включить: ⚙ Настройки → Внешний вид → Тема оформления → «❄ Зимняя»"
        )
        where.setObjectName("promoWhere")
        where.setWordWrap(True)
        card_layout.addWidget(where)
        root.addWidget(card)

        btns = QHBoxLayout()
        btns.setSpacing(10)
        enable_text = "❄  Включить зимнюю тему"
        self.enable_btn = QPushButton(enable_text)
        self.enable_btn.setObjectName("primaryBtn")
        self.enable_btn.setMinimumWidth(220)
        self.enable_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.enable_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.enable_btn.setDefault(True)
        self.enable_btn.clicked.connect(self.accept)
        self.later_btn = QPushButton("Настроить позже")
        self.later_btn.setObjectName("laterBtn")
        self.later_btn.setMinimumWidth(160)
        self.later_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.later_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.later_btn.clicked.connect(self.reject)
        btns.addStretch(1)
        btns.addWidget(self.later_btn)
        btns.addWidget(self.enable_btn)
        root.addLayout(btns)


# --------------------------------------------------------------------------
# Точка входа
# --------------------------------------------------------------------------

def main() -> int:
    try:
        os.makedirs(APP_DIR, exist_ok=True)
        os.makedirs(SOUNDS_DIR, exist_ok=True)
    except OSError:
        pass
    if os.name == "nt":
        try:
            # Своя группа на панели задач, чтобы значок окна не подменялся питоном.
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("LoudPad.Soundboard")
        except Exception:
            pass
    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setStyle("Fusion")
    app.setPalette(_dark_palette())
    app.setFont(QFont("Segoe UI", 9))
    app.setWindowIcon(_make_app_icon())
    win = MainWindow()
    win.show()
    win.setFocus()
    return app.exec()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as _startup_exc:
        _log_path = None
        try:
            os.makedirs(APP_DIR, exist_ok=True)
            with open(LOG_PATH, "a", encoding="utf-8") as _fh:
                _fh.write(
                    f"\n[{time.strftime('%Y-%m-%d %H:%M:%S')}] "
                    f"{APP_NAME} {APP_VERSION} (frozen={getattr(sys, 'frozen', False)})\n"
                )
                traceback.print_exc(file=_fh)
            _log_path = LOG_PATH
        except Exception:
            pass
        _show_fatal_error(_startup_exc, _log_path)
        sys.exit(1)




