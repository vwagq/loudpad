"""Ядро микширования: голос микрофона + звуки LoudPad → Master Limiter.

Вызывается из аудиоколбэка основного выхода (AudioEngine._callback):
  * читает обработанный голос из AdaptiveRing (микрофон → выход);
  * складывает его со стерео-шиной звуков (уже умноженной на громкость
    звуковой панели и, при необходимости, обработанной рейдж-режимом);
  * применяет громкость микрофона и Master;
  * пропускает сумму через look-ahead лимитер (защита от перегрузки);
  * при включённом мониторинге кладёт в мониторинговый AdaptiveRing либо
    обработанный голос, либо итоговый микс.
"""

from __future__ import annotations

import math
import threading

import numpy as np

from .dsp import LookaheadLimiter
from .rnnoise import FRAME_SIZE as RNNOISE_FRAME


def _peak_db(x: np.ndarray) -> float:
    if x is None or len(x) == 0:
        return -120.0
    peak = float(np.max(np.abs(x)))
    if peak <= 1e-6:
        return -120.0
    return 20.0 * math.log10(peak)


class MixerCore:
    def __init__(self):
        self._limiter = LookaheadLimiter(48000, 0.944, 120.0, lookahead_ms=2.0)
        self._params: dict | None = None
        self._pending: dict | None = None
        self._lock = threading.Lock()
        self._active = False
        self._mic_volume = 1.0
        self._master = 1.0
        self._limiter_enabled = True
        self._limiter_ceiling = 0.944
        self._limiter_release_ms = 120.0
        self._monitor_mode = "voice"
        self._monitor_volume = 0.8

        # Кольца, разделяемые с другими потоками (просто ссылки).
        self._mic_ring = None
        self._monitor_ring = None

        self.sounds_peak_db = -120.0
        self.voice_peak_db = -120.0
        self.master_peak_db = -120.0
        self.limiter_gr_db = 0.0
        self.limiter_engaged = False
        self.limiter_engaged_count = 0
        self.limiter_active = True
        self.master_clipped = False
        self.process_errors = 0
        self.voice_active = False

    # ---- настройки ----
    def update_settings(self, params: dict):
        """Вызывается из GUI-потока; применяется аудиопотоком на границе блока."""
        if not isinstance(params, dict):
            return
        self._pending = params
        self._active = bool(params.get("active", False))

    @property
    def is_active(self) -> bool:
        return bool(self._active)

    def _apply(self, p: dict, rate: int):
        self._mic_volume = float(p.get("mic_volume", 1.0))
        self._master = float(p.get("master_volume", 1.0))
        self._limiter_enabled = bool(p.get("limiter_enabled", True))
        self._limiter_ceiling = float(p.get("limiter_ceiling", 0.944))
        self._limiter_release_ms = float(p.get("limiter_release_ms", 120.0))
        self._monitor_mode = p.get("monitor_mode", "voice")
        self._monitor_volume = float(p.get("monitor_volume", 0.8))
        self._limiter.configure(rate, self._limiter_ceiling, self._limiter_release_ms)

    def set_mic_ring(self, ring):
        self._mic_ring = ring

    def set_monitor_ring(self, ring):
        self._monitor_ring = ring

    def reset_meters(self):
        self.sounds_peak_db = -120.0
        self.voice_peak_db = -120.0
        self.master_peak_db = -120.0
        self.limiter_gr_db = 0.0
        self.limiter_engaged = False

    @property
    def latency_samples(self) -> int:
        return self._limiter.latency_samples

    # ---- обработка блока (аудиопоток) ----
    def process(self, sounds: np.ndarray, frames: int, rate: int) -> np.ndarray:
        try:
            if self._pending is not None:
                p, self._pending = self._pending, None
                self._params = p
                self._apply(p, rate)
            elif self._limiter._sr != int(rate):  # частота устройства сменилась
                self._limiter.configure(rate)

            sounds = np.asarray(sounds, dtype=np.float32)
            if sounds.ndim == 1:
                sounds = np.repeat(sounds[:, None], 2, axis=1)
            if sounds.shape[0] != frames:
                fixed = np.zeros((frames, 2), dtype=np.float32)
                n = min(frames, sounds.shape[0])
                fixed[:n] = sounds[:n]
                sounds = fixed

            # Голос из кольцевого буфера (адаптивное ресемплирование/дрейф).
            mic_st = None
            ring = self._mic_ring
            if ring is not None:
                try:
                    voice = ring.read(frames, rate)
                    if len(voice) != frames:
                        v = np.zeros(frames, dtype=np.float32)
                        n = min(frames, len(voice))
                        v[:n] = voice[:n]
                        voice = v
                    if self._mic_volume != 1.0:
                        voice = voice * self._mic_volume
                    mic_st = voice[:, None]
                except Exception:
                    self.process_errors += 1
                    mic_st = None

            mix = sounds.astype(np.float32, copy=True)
            if mic_st is not None:
                mix += mic_st
            if self._master != 1.0:
                mix *= self._master
            if not np.isfinite(mix).all():
                mix = np.nan_to_num(mix, copy=True)
            self.sounds_peak_db = _peak_db(sounds)
            self.voice_peak_db = _peak_db(mic_st) if mic_st is not None else -120.0

            if self._limiter_enabled:
                final = self._limiter.process(mix)
                gr = float(self._limiter.last_gr_db)
                self.limiter_gr_db = gr
                engaged = gr > 0.05
                if engaged and not self.limiter_engaged:
                    self.limiter_engaged_count += 1
                self.limiter_engaged = engaged
                self.limiter_active = True
            else:
                final = np.clip(mix, -self._limiter_ceiling, self._limiter_ceiling).astype(np.float32)
                self.limiter_gr_db = 0.0
                self.limiter_engaged = False
                self.limiter_active = False
            self.master_peak_db = _peak_db(final)
            pre_peak = float(np.max(np.abs(mix))) if frames else 0.0
            self.master_clipped = pre_peak > 1.0

            # ---- мониторинг ----
            mring = self._monitor_ring
            if mring is not None:
                try:
                    if self._monitor_mode == "mix":
                        tap = final * self._monitor_volume
                    else:
                        if mic_st is not None:
                            tap = np.repeat(mic_st * self._monitor_volume, 2, axis=1).astype(np.float32, copy=False)
                        else:
                            tap = np.zeros((frames, 2), dtype=np.float32)
                    if not np.isfinite(tap).all():
                        tap = np.nan_to_num(tap, copy=True)
                    np.clip(tap, -0.98, 0.98, out=tap)
                    mring.write(tap.astype(np.float32, copy=False))
                except Exception:
                    self.process_errors += 1
            self.voice_active = mic_st is not None
            return final
        except Exception:
            # Аварийный обход: тишина лучше, чем сбой всего колбэка.
            self.process_errors += 1
            try:
                return np.clip(np.asarray(sounds, dtype=np.float32), -1.0, 1.0)
            except Exception:
                return np.zeros((int(frames), 2), dtype=np.float32)

    def snapshot(self) -> dict:
        return {
            "sounds_peak_db": float(self.sounds_peak_db),
            "voice_peak_db": float(self.voice_peak_db),
            "master_peak_db": float(self.master_peak_db),
            "limiter_gr_db": float(self.limiter_gr_db),
            "limiter_engaged": bool(self.limiter_engaged),
            "limiter_engaged_count": int(self.limiter_engaged_count),
            "limiter_active": bool(self.limiter_active),
            "master_clipped": bool(self.master_clipped),
            "process_errors": int(self.process_errors),
            "voice_active": bool(self.voice_active),
        }


__all__ = ["MixerCore", "RNNOISE_FRAME"]
