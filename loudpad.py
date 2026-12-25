"""LoudPad — простая звуковая панель.

Звуки со слотов воспроизводятся в выбранное устройство вывода. Чтобы звук
попадал в микрофон (в игру, Discord и т. п.), в качестве вывода нужно выбрать
виртуальный аудиокабель (например, «CABLE Input» от VB-Audio Virtual Cable),
а в игре/чате — соответствующий виртуальный микрофон («CABLE Output»).
"""

from __future__ import annotations

import ctypes
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import uuid
from ctypes import wintypes

import numpy as np
import sounddevice as sd
import soundfile as sf
from PyQt6.QtCore import (
    QAbstractNativeEventFilter,
    QObject,
    QRectF,
    Qt,
    QTimer,
    pyqtSignal,
)
from PyQt6.QtGui import (
    QColor,
    QFont,
    QFontMetrics,
    QIcon,
    QKeySequence,
    QPainter,
    QPainterPath,
    QPalette,
    QPen,
    QPixmap,
)
from PyQt6.QtWidgets import (
    QAbstractButton,
    QApplication,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMenu,
    QPushButton,
    QCheckBox,
    QScrollArea,
    QSizePolicy,
    QSlider,
    QVBoxLayout,
    QWidget,
)

# --------------------------------------------------------------------------
# Константы
# --------------------------------------------------------------------------

APP_NAME = "LoudPad"
APP_VERSION = "1.0.0"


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

STATUS_COLORS = {
    "info": "#9fb0c9",
    "ok": "#8fe6b6",
    "warn": "#ffd479",
    "error": "#ff9a9a",
}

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
    """Мост из аудиопотока в GUI-поток."""
    finished = pyqtSignal(int, int)


class AudioEngine:
    """Микшер: вывод через PortAudio (sounddevice) в выбранное устройство."""

    def __init__(self):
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
            return
        raise RuntimeError(f"не удалось открыть устройство ({_short_error(last_err, 120)})")

    def close(self):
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

    # ---- аудиопоток ----
    def _callback(self, outdata, frames, time_info, status):
        ended = []
        try:
            out = np.zeros((frames, 2), dtype=np.float32)
            with self._lock:
                voices = self._voices
                if not voices:
                    outdata.fill(0)
                    return
                gain = self._gain
                rage = self._rage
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
                if rage:
                    # Каждый звук нормализован по пику; громкость — сверх предела
                    # с жёстким клиппингом: предельно громко и «грязно».
                    out *= gain * RAGE_BOOST
                elif gain != 1.0:
                    out *= gain
                np.clip(out, -1.0, 1.0, out=out)
            outdata[:] = out
        except Exception:
            try:
                outdata.fill(0)
            except Exception:
                pass
            return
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


class PadButton(QAbstractButton):
    """Кнопка-слот с собственной отрисовкой."""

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
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        rect = QRectF(self.rect()).adjusted(1.5, 1.5, -1.5, -1.5)
        path = QPainterPath()
        path.addRoundedRect(rect, 10.0, 10.0)
        hovered = self._hover or self.underMouse()

        if self.empty:
            self._paint_empty(painter, rect, path, hovered)
            return

        if self.playing:
            fill, border, bw = QColor("#173d2d"), QColor("#3ddc84"), 2.0
        elif self.capturing:
            fill, border, bw = QColor("#3a3220"), QColor("#ffc857"), 2.0
        elif self.missing:
            fill = QColor("#3b2830") if hovered else QColor("#301f27")
            border, bw = QColor("#a25a66"), 1.3
        else:
            if self.isDown():
                fill = QColor("#1e2634")
            elif hovered:
                fill = QColor("#2d394e")
            else:
                fill = QColor("#242d3d")
            border, bw = (QColor("#6382b0") if hovered else QColor("#3d4a61")), 1.3

        painter.fillPath(path, fill)
        painter.setPen(QPen(border, bw))
        painter.drawPath(path)

        if self.playing and self.progress > 0.0:
            clip = QPainterPath()
            clip.addRoundedRect(rect.adjusted(2.0, 2.0, -2.0, -2.0), 8.0, 8.0)
            painter.save()
            painter.setClipPath(clip)
            w = rect.width() * max(0.0, min(1.0, self.progress))
            painter.fillRect(
                QRectF(rect.left(), rect.bottom() - 6.0, w, 6.0),
                QColor(61, 220, 132, 150),
            )
            painter.restore()

        # Название звука
        title_font = QFont(self.font())
        title_font.setPointSizeF(10.5)
        title_font.setBold(True)
        painter.setFont(title_font)
        fm = QFontMetrics(title_font)
        elided = fm.elidedText(self.title, Qt.TextElideMode.ElideRight, max(10, int(rect.width()) - 20))
        title_top = rect.center().y() - 13.0 - (8.0 if self.missing else 0.0)
        if self.playing:
            painter.setPen(QColor("#eafff3"))
        elif self.missing:
            painter.setPen(QColor("#d79aa3"))
        else:
            painter.setPen(QColor("#e8eef8"))
        painter.drawText(
            QRectF(rect.left() + 10.0, title_top, rect.width() - 20.0, 26.0),
            int(Qt.AlignmentFlag.AlignCenter), elided,
        )

        if self.missing:
            small = QFont(self.font())
            small.setPointSizeF(8.0)
            painter.setFont(small)
            painter.setPen(QColor("#c0848d"))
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
            pill = QRectF(rect.left() + 8.0, rect.top() + 8.0, max(22.0, tw + 12.0), 18.0)
            pill_path = QPainterPath()
            pill_path.addRoundedRect(pill, 5.0, 5.0)
            painter.fillPath(
                pill_path,
                QColor(61, 220, 132, 46) if self.playing else QColor(255, 255, 255, 20),
            )
            painter.setFont(key_font)
            painter.setPen(QColor("#a8f0c9") if self.playing else QColor("#b3c1d8"))
            painter.drawText(pill, int(Qt.AlignmentFlag.AlignCenter), self.hotkey)

        # Значок повтора
        if self.loop:
            loop_font = QFont(self.font())
            loop_font.setPointSizeF(11.5)
            loop_font.setBold(True)
            painter.setFont(loop_font)
            painter.setPen(QColor("#8fe6b6") if self.playing else QColor("#8b9bb5"))
            painter.drawText(
                QRectF(rect.right() - 27.0, rect.top() + 5.0, 20.0, 22.0),
                int(Qt.AlignmentFlag.AlignCenter), "↻",
            )

        if self.capturing:
            small = QFont(self.font())
            small.setPointSizeF(8.0)
            small.setItalic(True)
            painter.setFont(small)
            painter.setPen(QColor("#ffd479"))
            painter.drawText(
                QRectF(rect.left() + 8.0, rect.bottom() - 24.0, rect.width() - 16.0, 18.0),
                int(Qt.AlignmentFlag.AlignCenter), "нажмите клавишу…",
            )

    def _paint_empty(self, painter, rect, path, hovered):
        painter.fillPath(path, QColor("#222a39") if hovered else QColor("#1a202c"))
        painter.setPen(QPen(
            QColor("#5a6d8f") if hovered else QColor("#343e52"),
            1.4, Qt.PenStyle.DashLine,
        ))
        painter.drawPath(path)
        plus_font = QFont(self.font())
        plus_font.setPointSizeF(15.0)
        plus_font.setBold(True)
        painter.setFont(plus_font)
        painter.setPen(QColor("#9db0cf") if hovered else QColor("#65728a"))
        cy = rect.center().y()
        painter.drawText(
            QRectF(rect.left(), cy - 28.0, rect.width(), 32.0),
            int(Qt.AlignmentFlag.AlignCenter), "+",
        )
        small = QFont(self.font())
        small.setPointSizeF(8.5)
        painter.setFont(small)
        painter.setPen(QColor("#7b8ba6") if hovered else QColor("#556075"))
        painter.drawText(
            QRectF(rect.left(), cy + 6.0, rect.width(), 20.0),
            int(Qt.AlignmentFlag.AlignCenter), "добавить звук",
        )


# --------------------------------------------------------------------------
# Оформление
# --------------------------------------------------------------------------

QSS = """
QWidget#central { background-color: #151a23; }
QLabel { color: #c9d4e6; font-size: 12px; }
QLabel#title { color: #f2f6ff; font-size: 20px; font-weight: 800; }
QLabel#muted { color: #8d9bb3; font-size: 12px; }
QLabel#hint { color: #64718a; font-size: 11px; }
QLabel#status { font-size: 12px; color: #9fb0c9; padding-top: 2px; }

QComboBox {
    background-color: #1c2330; border: 1px solid #3a4659; border-radius: 7px;
    padding: 5px 10px; color: #e3eaf5; font-size: 12px; min-height: 18px;
}
QComboBox:hover { border-color: #56688a; }
QComboBox:focus { border-color: #5aa9ff; }
QComboBox::drop-down { border: none; width: 28px; }
/*ARROW_RULE*/
QComboBox QAbstractItemView {
    background-color: #1c2330; color: #e3eaf5; border: 1px solid #3a4659;
    outline: 0; padding: 4px; selection-background-color: #2a4a75;
    selection-color: #ffffff;
}

QPushButton {
    background-color: #202837; border: 1px solid #3a4659; border-radius: 7px;
    padding: 5px 12px; color: #dfe7f3; font-size: 12px; font-weight: 600;
}
QPushButton:hover { background-color: #283347; border-color: #56688a; }
QPushButton:pressed { background-color: #1b2230; }
QPushButton#iconBtn {
    padding: 0px; font-family: "Segoe UI Symbol"; font-size: 18px; font-weight: 400;
    min-width: 32px; max-width: 32px; min-height: 30px; max-height: 30px;
}
QPushButton#stopBtn:hover {
    background-color: #3a2730; border-color: #a35a68; color: #ffd7dd;
}
QPushButton#rageBtn { padding: 5px 12px; color: #ffb37a; border-color: #5b3a2a; }
QPushButton#rageBtn:hover { background-color: #33241f; border-color: #b86b3c; color: #ffd0a8; }
QPushButton#rageBtn:checked {
    background-color: #6b1f1f; border: 1px solid #ff5c5c; color: #fff0f0;
}
QPushButton#rageBtn:checked:hover { background-color: #822626; border-color: #ff8080; }
QPushButton#rowBtn { padding: 4px 10px; font-size: 11px; }
QPushButton#rowBtn:disabled { color: #5c6678; border-color: #2b3648; background-color: #1b2230; }

QDialog { background-color: #151a23; }
QScrollArea#settingsScroll {
    background-color: #151a23; border: 1px solid #2b3648; border-radius: 8px;
}
QScrollArea#settingsScroll > QWidget > QWidget { background-color: #151a23; }
QWidget#settingsList { background-color: #151a23; }
QFrame#slotRow {
    background-color: #1b2230; border: 1px solid #2b3648; border-radius: 7px;
}
QFrame#slotRowCapture {
    background-color: #2e2a1d; border: 1px solid #ffc857; border-radius: 7px;
}
QLabel#colHeader { color: #64718a; font-size: 11px; font-weight: 600; }
QCheckBox { color: #e3eaf5; font-size: 12px; font-weight: 600; spacing: 8px; }
QCheckBox:disabled { color: #5c6678; }
QCheckBox::indicator {
    width: 15px; height: 15px; border: 1px solid #4a5870; border-radius: 4px;
    background: #182030;
}
QCheckBox::indicator:hover { border-color: #5aa9ff; }
QCheckBox::indicator:checked { background: #3ddc84; border-color: #3ddc84; }
QCheckBox::indicator:disabled { background: #182030; border-color: #2b3648; }

QSlider::groove:horizontal { height: 5px; background: #323d51; border-radius: 2px; }
QSlider::sub-page:horizontal { background: #5aa9ff; border-radius: 2px; }
QSlider::handle:horizontal {
    width: 14px; height: 14px; margin: -5px 0; border-radius: 7px;
    background: #e8f0ff;
}
QSlider::handle:horizontal:hover { background: #ffffff; }

QMenu {
    background-color: #1c2330; color: #e3eaf5; border: 1px solid #3a4659;
    padding: 5px;
}
QMenu::item { padding: 6px 24px 6px 28px; border-radius: 4px; }
QMenu::item:selected { background-color: #2a4a75; }
QMenu::item:disabled { color: #5c6678; }
QMenu::separator { height: 1px; background: #334055; margin: 4px 6px; }
QMenu::indicator {
    width: 13px; height: 13px; left: 8px;
    border: 1px solid #4a5870; border-radius: 3px; background: #182030;
}
QMenu::indicator:checked { background: #3ddc84; border-color: #3ddc84; }
"""


def _prepare_arrow_image() -> str:
    """Рисует стрелку для выпадающего списка и сохраняет её во временную папку."""
    path = os.path.join(tempfile.gettempdir(), "loudpad_arrow_down.png")
    try:
        pm = QPixmap(48, 48)
        pm.fill(Qt.GlobalColor.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        pen = QPen(QColor("#9fb0c9"), 5.0)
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


def _app_qss() -> str:
    arrow = _prepare_arrow_image()
    if arrow:
        rule = (
            'QComboBox::down-arrow { image: url("%s"); width: 12px; height: 12px; }'
            % arrow.replace("\\", "/")
        )
    else:
        rule = ""
    return QSS.replace("/*ARROW_RULE*/", rule)


def _dark_palette() -> QPalette:
    pal = QPalette()
    role = QPalette.ColorRole
    colors = {
        role.Window: "#151a23",
        role.WindowText: "#e3eaf5",
        role.Base: "#1a202c",
        role.AlternateBase: "#202837",
        role.Text: "#e3eaf5",
        role.Button: "#242d3d",
        role.ButtonText: "#e3eaf5",
        role.BrightText: "#ffffff",
        role.Highlight: "#2a4a75",
        role.HighlightedText: "#ffffff",
        role.ToolTipBase: "#1c2330",
        role.ToolTipText: "#e3eaf5",
        role.PlaceholderText: "#6b7890",
        role.Link: "#5aa9ff",
    }
    for r, c in colors.items():
        pal.setColor(r, QColor(c))
    for r in (role.WindowText, role.Text, role.ButtonText):
        pal.setColor(QPalette.ColorGroup.Disabled, r, QColor("#5c6678"))
    return pal


def _make_app_icon() -> QIcon:
    pm = QPixmap(64, 64)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor("#3ddc84"))
    p.drawRoundedRect(4, 4, 56, 56, 14, 14)
    p.setPen(QColor("#0f1a14"))
    f = QFont("Segoe UI")
    f.setPixelSize(32)
    f.setBold(True)
    p.setFont(f)
    p.drawText(pm.rect(), int(Qt.AlignmentFlag.AlignCenter), "L")
    p.end()
    return QIcon(pm)


class MainWindow(QMainWindow):
    hotkeyPressed = pyqtSignal(int)     # из низкоуровневого хука клавиатуры

    def __init__(self):
        super().__init__()
        self.setWindowTitle("LoudPad — звуки в микрофон")
        self.setAcceptDrops(True)
        self.resize(860, 620)
        self.setMinimumSize(680, 500)

        self.bridge = EngineBridge()
        self.engine = AudioEngine()
        self.engine.on_finished = self.bridge.finished.emit
        self.bridge.finished.connect(self._on_voice_finished)
        self.hotkeyPressed.connect(self._on_hook_hotkey, Qt.ConnectionType.QueuedConnection)

        self.devices = []
        self.pads = [self._make_empty_pad() for _ in range(SLOTS)]
        self.buttons = []
        self._current_device_name = None
        self._open_error = None
        self._last_dir = SOUNDS_DIR
        self._default_mic_enabled = False
        self._default_mic_prev = {}
        self._default_mic_name = ""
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

        self._timer = QTimer(self)
        self._timer.setInterval(60)
        self._timer.timeout.connect(self._tick)

        self._status_timer = QTimer(self)
        self._status_timer.setSingleShot(True)
        self._status_timer.timeout.connect(self._restore_status)

        self._build_ui()
        self._load_settings()
        for i in range(SLOTS):
            self._pad_ui(i)

        self._hwnd = int(self.winId())
        self._hotkey_filter = HotkeyFilter(self._on_hotkey_message)
        QApplication.instance().installNativeEventFilter(self._hotkey_filter)
        self._install_keyboard_hook()

        self._refresh_devices()
        self._apply_all_hotkeys()
        self._restore_status()

        if self._default_mic_enabled:
            ok, msg = self._enable_default_mic(save=True, announce=False)
            if not ok:
                self._default_mic_enabled = False
                self._save_config()
                self._set_status(msg, "warn", timeout=7000)

        missing = sum(1 for p in self.pads if p.get("path") and p.get("missing"))
        if missing:
            self._set_status(
                f"Не найдено файлов: {missing}. Нажмите на такой слот, чтобы выбрать звук заново.",
                "warn", timeout=7000,
            )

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
        self.setStyleSheet(_app_qss())
        central = QWidget()
        central.setObjectName("central")
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(16, 14, 16, 12)
        root.setSpacing(10)

        # Верхняя строка: название, выбор устройства вывода, обновление
        header = QHBoxLayout()
        header.setSpacing(8)
        title = QLabel("LoudPad")
        title.setObjectName("title")
        header.addWidget(title)
        header.addSpacing(16)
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
        self.settings_btn.setToolTip("Настройки и горячие клавиши слотов")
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

        # Строка управления: громкость, подсказка, стоп
        controls = QHBoxLayout()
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
        self.volume_label.setFixedWidth(38)
        controls.addWidget(self.volume_label)
        controls.addStretch(1)
        hint = QLabel("ПКМ по слоту — меню · файлы можно перетаскивать")
        hint.setObjectName("hint")
        controls.addWidget(hint)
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
        root.addLayout(controls)

        # Сетка слотов
        self.grid = QGridLayout()
        self.grid.setHorizontalSpacing(8)
        self.grid.setVerticalSpacing(8)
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
        root.addLayout(self.grid, 1)

        # Строка состояния
        self.status_label = QLabel()
        self.status_label.setObjectName("status")
        self.status_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        root.addWidget(self.status_label)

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
            self._open_device(target)
            if changed:
                self._save_config()
        else:
            self.engine.close()
            self._clear_playing_state()
            self._current_device_name = None
            self._open_error = None

    def _open_device(self, combo_index: int) -> bool:
        d = self.devices[combo_index]
        self._clear_playing_state()
        self._current_device_name = d["name"]
        self._open_error = None
        try:
            self.engine.open_device(d["index"])
            return True
        except Exception as exc:
            self._open_error = _short_error(exc)
            return False

    def _on_device_changed(self, index: int):
        if self._loading or index < 0 or index >= len(self.devices):
            return
        self._open_device(index)
        self._restore_status()
        self._save_config()

    def _on_refresh_clicked(self):
        self._refresh_devices()
        if self.devices and self._open_error is None:
            self._set_status("Список устройств обновлён.", "info", timeout=1800)
        else:
            self._restore_status()
        self._save_config()

    # ------------------------------------------------------------------
    # Микрофон Windows по умолчанию (для игр без настройки ввода)
    # ------------------------------------------------------------------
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

    def _enable_default_mic(self, save: bool = True, announce: bool = True):
        eid, mic_name = self._virtual_mic_target()
        if not eid:
            return (
                False,
                "Виртуальный микрофон не найден. Проверьте, что виртуальный аудиокабель установлен и включён.",
            )
        try:
            cur_console = get_default_capture_endpoint_id(0) or ""
            cur_comms = get_default_capture_endpoint_id(2) or cur_console
            prev = dict(self._default_mic_prev) if isinstance(self._default_mic_prev, dict) else {}
            already = cur_console == eid or cur_comms == eid
            if already and (prev.get("console") or prev.get("comms")):
                pass        # сохраняем ранее запомненный прежний микрофон
            else:
                prev = {"console": cur_console, "comms": cur_comms}
            set_default_capture_endpoint(eid, (0, 1, 2))
        except Exception as exc:
            return False, f"Не удалось сменить микрофон по умолчанию: {_short_error(exc)}"

        self._default_mic_prev = prev
        self._default_mic_enabled = True
        self._default_mic_name = mic_name or ""
        if save:
            self._save_config()
        msg = f"Микрофон Windows по умолчанию — «{mic_name or 'виртуальный кабель'}»."
        if announce:
            self._set_status(msg + " Игры без выбора микрофона будут использовать его.", "ok", timeout=6000)
        return True, msg

    def _restore_default_mic(self):
        """Возвращает прежний микрофон по умолчанию. Возвращает (успех, текст)."""
        prev = self._default_mic_prev if isinstance(self._default_mic_prev, dict) else {}
        console = prev.get("console") or ""
        comms = prev.get("comms") or console
        target_id, _ = self._virtual_mic_target()
        errors = []
        try:
            if console and console != target_id:
                set_default_capture_endpoint(console, (0, 1))
            if comms and comms != target_id:
                set_default_capture_endpoint(comms, (2,))
        except Exception as exc:
            errors.append(_short_error(exc))
        if errors:
            return False, "Не удалось вернуть прежний микрофон: " + "; ".join(errors)
        return True, "Прежний микрофон по умолчанию восстановлен."

    def _disable_default_mic(self, save: bool = True, announce: bool = True):
        ok, msg = self._restore_default_mic()
        self._default_mic_enabled = False
        self._default_mic_prev = {}
        self._default_mic_name = ""
        if save:
            self._save_config()
        if announce:
            self._set_status(msg, "info" if ok else "warn", timeout=4500)
        return ok, msg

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
            if mic:
                return (
                    f"Звук идёт в «{_short_device_name(d['name'])}». "
                    f"В игре или чате выберите микрофон «{mic}».",
                    "ok",
                )
            return (
                f"Звук идёт в «{d['name']}». В игре или чате выберите микрофон этого виртуального кабеля.",
                "ok",
            )
        if any(x["virtual"] for x in self.devices):
            return (f"«{d['name']}» — обычный вывод (в колонки). Для микрофона выберите ★-устройство.", "warn")
        return (
            f"«{d['name']}» — обычный вывод. Виртуальный кабель не найден: установите VB-Audio Virtual Cable.",
            "warn",
        )

    def _set_status(self, text: str, kind: str = "info", timeout=3500):
        color = STATUS_COLORS.get(kind, STATUS_COLORS["info"])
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
    # Громкость
    # ------------------------------------------------------------------
    def _on_volume_changed(self, value: int):
        self.volume_label.setText(f"{int(value)}%")
        self.engine.set_gain(max(0.0, min(1.0, value / 100.0)))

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
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as fh:
                cfg = json.load(fh)
        except Exception:
            cfg = {}
        if not isinstance(cfg, dict):
            cfg = {}

        dev = cfg.get("device")
        self._current_device_name = dev if isinstance(dev, str) and dev else None

        try:
            version = int(cfg.get("version", 1))
        except Exception:
            version = 1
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

        self._default_mic_enabled = bool(cfg.get("default_mic", False))
        self._default_mic_prev = {}
        prev = cfg.get("default_mic_prev")
        if isinstance(prev, dict):
            for key in ("console", "comms"):
                val = prev.get(key)
                if isinstance(val, str) and val:
                    self._default_mic_prev[key] = val
        self._default_mic_name = ""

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

    def _save_config(self):
        cfg = {
            "version": 2,
            "device": self._current_device_name,
            "volume": int(self.volume_slider.value()),
            "rage": bool(self._rage_mode),
            "last_dir": self._last_dir,
            "default_mic": bool(self._default_mic_enabled),
            "default_mic_prev": dict(self._default_mic_prev) if self._default_mic_prev else {},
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
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(cfg, fh, ensure_ascii=False, indent=2)
            os.replace(tmp, CONFIG_PATH)
        except Exception:
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except Exception:
                pass

    def closeEvent(self, event):
        self._save_config()
        if self._default_mic_enabled:
            try:
                self._restore_default_mic()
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
    """Окно настроек: горячие клавиши всех слотов."""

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

        self.setWindowTitle("Настройки — LoudPad")
        self.setModal(True)
        self.setStyleSheet(main_window.styleSheet())
        self.resize(800, 700)
        self.setMinimumSize(760, 580)

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)

        title = QLabel("Настройки")
        title.setObjectName("title")
        root.addWidget(title)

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
            admin_hint.setObjectName("hint")
            admin_hint.setWordWrap(True)
            admin_hint.setStyleSheet("color: #ffd479; font-size: 11px;")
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
        self.default_mic_check.setChecked(bool(main_window._default_mic_enabled))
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
            num.setFixedWidth(self.SLOT_W - 14)
            num.setAlignment(Qt.AlignmentFlag.AlignCenter)
            num.setStyleSheet(
                "background-color: #242d3d; color: #9fb0c9; border-radius: 6px;"
                "font-weight: 700; font-size: 11px; padding: 3px 0px;"
            )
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

        self._refresh_rows()
        self._show_info(
            "Выберите «Назначить…» и нажмите нужную клавишу. "
            "Esc — отмена, Backspace / Delete — снять клавишу.",
            "info",
        )

    # ---- микрофон Windows по умолчанию ----
    def _refresh_default_mic_desc(self):
        eid, mic_name = self.main._virtual_mic_target()
        active = bool(self.main._default_mic_enabled)
        checked = self.default_mic_check.isChecked()
        if active or checked:
            name = mic_name or self.main._default_mic_name or "виртуальный кабель"
            self.default_mic_desc.setText(
                f"Сейчас микрофон Windows по умолчанию — «{name}». Игры и программы, где нельзя выбрать "
                "микрофон (или выбрано «По умолчанию»), будут слышать звуки из LoudPad. "
                "При выходе из LoudPad прежний микрофон восстанавливается."
            )
        elif not eid:
            self.default_mic_desc.setText(
                "Виртуальный микрофон не найден — проверьте, что аудиокабель установлен и включён."
            )
        else:
            self.default_mic_desc.setText(
                f"Если включить, микрофоном Windows по умолчанию станет «{mic_name}». Это нужно для игр, "
                "в которых нет настройки микрофона: они берут системный микрофон по умолчанию. "
                "При выходе из LoudPad прежний микрофон восстанавливается."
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
        color = STATUS_COLORS.get(kind, STATUS_COLORS["info"])
        self.info_label.setStyleSheet(f"color: {color}; font-size: 12px;")
        self.info_label.setText(text)
        self.info_label.setToolTip(text)

    def _refresh_rows(self):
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
                row["name"].setStyleSheet("color: #64718a;")
                row["name"].setToolTip("Слот пуст — добавьте звук в главном окне.")
                row["bind"].setText("—")
                row["bind"].setStyleSheet("color: #64718a; font-size: 11px;")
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
            row["name"].setStyleSheet("color: #e8eef8;" if not pad.get("missing") else "color: #d79aa3;")
            row["name"].setToolTip(full_name)

            hk = pad.get("hotkey")
            if hk:
                row["bind"].setText(hk.get("label", ""))
                row["bind"].setStyleSheet(
                    "background-color: #173d2d; color: #a8f0c9; border-radius: 6px;"
                    "font-weight: 700; font-size: 11px; padding: 3px 6px;"
                )
                row["bind"].setToolTip(f"Клавиша: {hk.get('label', '')}")
                row["clear"].setEnabled(True)
            else:
                row["bind"].setText("не назначена")
                row["bind"].setStyleSheet("color: #64718a; font-size: 11px; padding: 3px 6px;")
                row["bind"].setToolTip("")
                row["clear"].setEnabled(False)

            if capturing:
                row["assign"].setText("Нажмите клавишу…")
                row["assign"].setStyleSheet("color: #ffd479; border-color: #ffc857;")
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

    def showEvent(self, event):
        super().showEvent(event)
        self.setFocus(Qt.FocusReason.OtherFocusReason)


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




