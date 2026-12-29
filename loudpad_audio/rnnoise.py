"""Обёртка над нативной библиотекой RNNoise (rnnoise.dll, xiph/rnnoise, BSD-3).

RNNoise работает с кадрами ровно по 480 сэмплов (10 мс) при 48 кГц, моно,
float32. Обёртка сама накапливает входные блоки произвольного размера в кадры
и отдаёт результат без разрывов (задержка — один кадр). Если библиотека не
найдена или не загрузилась, VoiceChain использует встроенный спектральный
шумоподавитель.
"""

from __future__ import annotations

import ctypes
import os

import numpy as np

FRAME_SIZE = 480
SAMPLE_RATE = 48000


def find_rnnoise_dll(search_dirs=None) -> str | None:
    """Ищет rnnoise.dll в переданных папках (ресурсы сборки, папка программы)."""
    candidates = []
    for base in search_dirs or ():
        if not base:
            continue
        candidates.append(os.path.join(base, "rnnoise", "rnnoise.dll"))
        candidates.append(os.path.join(base, "rnnoise.dll"))
    pkg_dir = os.path.dirname(os.path.abspath(__file__))
    candidates.append(os.path.join(pkg_dir, "rnnoise", "rnnoise.dll"))
    candidates.append(os.path.join(pkg_dir, "rnnoise.dll"))
    seen = set()
    for path in candidates:
        key = os.path.normcase(os.path.abspath(path))
        if key in seen:
            continue
        seen.add(key)
        if os.path.isfile(path):
            return path
    return None


class RNNoiseDenoiser:
    """Потоковый денойзер RNNoise. process(x) → (wet, vad)."""

    frame_size = FRAME_SIZE

    def __init__(self, dll_path: str | None = None):
        if dll_path is None:
            dll_path = find_rnnoise_dll()
        if not dll_path or not os.path.isfile(dll_path):
            raise FileNotFoundError("rnnoise.dll не найден")
        lib = ctypes.CDLL(dll_path)
        lib.rnnoise_create.argtypes = [ctypes.c_void_p]
        lib.rnnoise_create.restype = ctypes.c_void_p
        lib.rnnoise_destroy.argtypes = [ctypes.c_void_p]
        lib.rnnoise_destroy.restype = None
        lib.rnnoise_process_frame.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_float),
            ctypes.POINTER(ctypes.c_float),
        ]
        lib.rnnoise_process_frame.restype = ctypes.c_float
        try:
            lib.rnnoise_get_frame_size.argtypes = []
            lib.rnnoise_get_frame_size.restype = ctypes.c_int
            frame = int(lib.rnnoise_get_frame_size()) or FRAME_SIZE
        except Exception:
            frame = FRAME_SIZE
        if frame != FRAME_SIZE:
            raise RuntimeError(f"неожиданный размер кадра RNNoise: {frame}")
        self._lib = lib
        self._dll_path = dll_path
        self._state = None
        self._optimize = True
        self.reset()

    @property
    def dll_path(self) -> str:
        return self._dll_path

    def _new_state(self):
        state = self._lib.rnnoise_create(None)
        if not state:
            raise RuntimeError("rnnoise_create вернул NULL")
        return state

    def reset(self):
        old = getattr(self, "_state", None)
        self._state = self._new_state()
        if old:
            try:
                self._lib.rnnoise_destroy(old)
            except Exception:
                pass
        self._in_buf = np.zeros(0, dtype=np.float32)
        self._pending = np.zeros(FRAME_SIZE, dtype=np.float32)
        self.last_vad = 0.0

    def close(self):
        old, self._state = self._state, None
        if old:
            try:
                self._lib.rnnoise_destroy(old)
            except Exception:
                pass

    def __del__(self):  # pragma: no cover - зависит от сборки мусора
        try:
            self.close()
        except Exception:
            pass

    def process(self, x: np.ndarray):
        x = np.asarray(x, dtype=np.float32)
        n = len(x)
        if n == 0:
            return np.zeros(0, dtype=np.float32), 0.0
        if self._state is None:
            self._state = self._new_state()
        self._in_buf = np.concatenate((self._in_buf, x))
        produced = []
        frame_ptr = ctypes.POINTER(ctypes.c_float)
        process = self._lib.rnnoise_process_frame
        state = self._state
        scale = 1.0 / 32768.0
        while len(self._in_buf) >= FRAME_SIZE:
            frame = self._in_buf[:FRAME_SIZE]
            self._in_buf = self._in_buf[FRAME_SIZE:]
            inp = np.ascontiguousarray(frame * 32768.0, dtype=np.float32)
            out = np.empty(FRAME_SIZE, dtype=np.float32)
            vad = float(process(
                state,
                out.ctypes.data_as(frame_ptr),
                inp.ctypes.data_as(frame_ptr),
            ))
            self.last_vad = vad
            produced.append((out * scale).astype(np.float32, copy=False))
        if produced:
            self._pending = np.concatenate([self._pending] + produced)
        if len(self._pending) >= n:
            out = self._pending[:n].copy()
            self._pending = self._pending[n:]
        else:
            out = np.concatenate((self._pending, np.zeros(n - len(self._pending), dtype=np.float32)))
            self._pending = np.zeros(0, dtype=np.float32)
        return out.astype(np.float32, copy=False), self.last_vad

    @property
    def latency_samples(self) -> int:
        return FRAME_SIZE
