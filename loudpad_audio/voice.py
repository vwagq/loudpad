"""Цепочка обработки голоса: Noise Suppression → Noise Gate → EQ → Compressor.

Каждый эффект можно включить/выключить независимо. Параметры обновляются из
GUI-потока безопасно: configure() лишь складывает новый снимок настроек, а
применяет его аудиопоток в начале следующего блока (без блокировок в
аудиоколбэке). Ошибка любого эффекта изолирована: он обходится, голос
продолжает идти.
"""

from __future__ import annotations

import copy

import numpy as np

from .config import EQ_BANDS
from .dsp import (
    BiquadEQ,
    Compressor,
    NoiseGate,
    SpectralNoiseSuppressor,
)
from .rnnoise import FRAME_SIZE as RNNOISE_FRAME_SIZE, RNNoiseDenoiser, find_rnnoise_dll


class VoiceChain:
    def __init__(self, rnnoise_dirs=None):
        self._rnnoise_dirs = list(rnnoise_dirs or [])
        self._rnnoise: RNNoiseDenoiser | None = None
        self._rnnoise_checked = False
        self._rnnoise_error: str | None = None
        self._spectral = SpectralNoiseSuppressor(60.0)
        self._gate = NoiseGate(48000)
        self._eq = BiquadEQ([(kind, freq, q) for _name, kind, freq, q in EQ_BANDS], 48000)
        self._comp = Compressor(48000)

        self._pending: dict | None = None
        self._processing_enabled = True
        self._ns_enabled = True
        self._ns_engine_requested = "rnnoise"
        self._ns_engine_active = "off"
        self._ns_strength = 60.0
        self._gate_enabled = True
        self._eq_enabled = False
        self._eq_gains = [0.0] * len(EQ_BANDS)
        self._comp_enabled = True
        self._sr = 48000

        self._prev_ns_active = False
        self._prev_ns_engine = "off"
        # Линия задержки «сухого» сигнала для RNNoise: мокрый сигнал RNNoise
        # задержан на один кадр (480 сэмплов), поэтому при смешивании dry/wet
        # сухой сигнал тоже нужно задержать — иначе получится гребенчатый фильтр
        # (эхо/«металлический» призвук) из-за суммирования со сдвигом 10 мс.
        self._rnnoise_dry_tail = np.zeros(RNNOISE_FRAME_SIZE, dtype=np.float32)
        self._prev_gate_active = False
        self._prev_eq_active = False
        self._prev_comp_active = False
        self._ns_error_serial = 0

        # Показатели для индикаторов (читает GUI-поток).
        self.vad = 0.0
        self.gate_open = False
        self.gate_atten_db = 0.0
        self.compressor_gr_db = 0.0
        self.last_error: str | None = None

    # ---- доступность RNNoise ----
    def _ensure_rnnoise(self):
        if self._rnnoise_checked:
            return
        self._rnnoise_checked = True
        try:
            path = find_rnnoise_dll(self._rnnoise_dirs)
            if not path:
                self._rnnoise_error = "rnnoise.dll не найден"
                return
            self._rnnoise = RNNoiseDenoiser(path)
            self._rnnoise_error = None
        except Exception as exc:  # библиотека не загрузилась — остаёмся на spectral
            self._rnnoise = None
            self._rnnoise_error = f"{exc.__class__.__name__}: {exc}"

    @property
    def rnnoise_available(self) -> bool:
        self._ensure_rnnoise()
        return self._rnnoise is not None

    @property
    def rnnoise_error(self) -> str | None:
        self._ensure_rnnoise()
        return self._rnnoise_error

    @property
    def rnnoise_path(self) -> str | None:
        return getattr(self._rnnoise, "dll_path", None) if self._rnnoise else None

    @property
    def ns_engine_active(self) -> str:
        """Фактически используемый движок шумоподавления в текущем блоке."""
        return self._ns_engine_active if self._ns_enabled else "off"

    # ---- настройки ----
    def configure(self, processing: dict | None):
        if isinstance(processing, dict):
            self._pending = copy.deepcopy(processing)

    def _apply_pending(self, sr: int):
        p = self._pending
        self._pending = None
        if not isinstance(p, dict):
            return
        self._sr = int(sr)
        self._processing_enabled = bool(p.get("processing_enabled", True))

        ns = p.get("noise_suppression") or {}
        self._ns_enabled = bool(ns.get("enabled", True))
        engine = ns.get("engine", "rnnoise")
        self._ns_engine_requested = engine if engine in ("rnnoise", "spectral") else "rnnoise"
        try:
            self._ns_strength = max(0.0, min(100.0, float(ns.get("strength", 60.0))))
        except (TypeError, ValueError):
            self._ns_strength = 60.0
        self._ensure_rnnoise()
        if self._ns_engine_requested == "rnnoise" and self._rnnoise is not None and self._sr == 48000:
            self._ns_engine_active = "rnnoise"
        else:
            self._ns_engine_active = "spectral"
        self._spectral.configure(self._ns_strength)

        gate = p.get("noise_gate") or {}
        self._gate_enabled = bool(gate.get("enabled", True))
        try:
            self._gate.configure(
                float(gate.get("threshold_db", -50.0)),
                float(gate.get("attack_ms", 5.0)),
                float(gate.get("hold_ms", 80.0)),
                float(gate.get("release_ms", 120.0)),
                float(gate.get("range_db", -50.0)),
                self._sr,
            )
        except (TypeError, ValueError):
            self._gate.configure(-50.0, 5.0, 80.0, 120.0, -50.0, self._sr)

        eq = p.get("eq") or {}
        self._eq_enabled = bool(eq.get("enabled", False))
        gains = eq.get("gains")
        if isinstance(gains, (list, tuple)) and len(gains) >= len(EQ_BANDS):
            try:
                self._eq_gains = [float(g) for g in gains[: len(EQ_BANDS)]]
            except (TypeError, ValueError):
                pass
        self._eq.configure(self._eq_gains, self._sr)

        comp = p.get("compressor") or {}
        self._comp_enabled = bool(comp.get("enabled", True))
        try:
            self._comp.configure(
                float(comp.get("threshold_db", -18.0)),
                float(comp.get("ratio", 3.0)),
                float(comp.get("attack_ms", 8.0)),
                float(comp.get("release_ms", 120.0)),
                float(comp.get("makeup_db", 0.0)),
                self._sr,
            )
        except (TypeError, ValueError):
            self._comp.configure(-18.0, 3.0, 8.0, 120.0, 0.0, self._sr)

    def reset(self):
        self._spectral.reset()
        if self._rnnoise is not None:
            try:
                self._rnnoise.reset()
            except Exception:
                pass
        self._rnnoise_dry_tail.fill(0.0)
        self._prev_ns_engine = "off"
        self._gate.reset()
        self._eq.reset()
        self._comp.reset()

    # ---- обработка блока ----
    def process(self, x: np.ndarray, sr: int):
        """Обрабатывает моно-блок float32. Возвращает (signal, info)."""
        sr = int(sr)
        if self._pending is not None:
            try:
                self._apply_pending(sr)
            except Exception as exc:  # настройки не должны ронять звук
                self.last_error = f"apply: {exc}"
        dry = np.asarray(x, dtype=np.float32)
        n = len(dry)
        if n == 0:
            return dry, {"vad": 0.0, "gate_open": False, "gate_atten_db": 0.0,
                          "compressor_gr_db": 0.0, "ns_engine": self.ns_engine_active}
        if not self._processing_enabled:
            self._prev_ns_active = self._prev_gate_active = False
            self._prev_eq_active = self._prev_comp_active = False
            self.gate_open = False
            self.compressor_gr_db = 0.0
            return dry.copy(), {"vad": 0.0, "gate_open": False, "gate_atten_db": 0.0,
                                "compressor_gr_db": 0.0, "ns_engine": "off"}

        y = dry

        # 1. Noise Suppression
        ns_active = bool(self._ns_enabled and self._ns_strength > 0.0)
        if ns_active:
            try:
                if not self._prev_ns_active or self._prev_ns_engine != self._ns_engine_active:
                    # После выключенного состояния или смены движка начинаем с чистого профиля.
                    self._spectral.reset()
                    self._rnnoise_dry_tail.fill(0.0)
                    if self._ns_engine_active == "rnnoise" and self._rnnoise is not None:
                        self._rnnoise.reset()
                if self._ns_engine_active == "rnnoise" and self._rnnoise is not None:
                    wet, vad = self._rnnoise.process(dry)
                    mix = self._ns_strength / 100.0
                    # Задерживаем сухой сигнал на кадр RNNoise (480 сэмплов) и
                    # только потом смешиваем: dry и wet синхронны по времени.
                    ext = np.concatenate((self._rnnoise_dry_tail, dry))
                    dry_delayed = ext[:n].copy()
                    self._rnnoise_dry_tail = ext[n:].copy()
                    y = (dry_delayed * (1.0 - mix) + wet * mix).astype(np.float32, copy=False)
                    self.vad = float(vad)
                else:
                    y = self._spectral.process(dry)
                    self.vad = 0.0
            except Exception as exc:
                self.last_error = f"noise_suppression: {exc}"
                self._ns_error_serial += 1
                y = dry.copy()
        else:
            self.vad = 0.0
        self._prev_ns_active = ns_active
        self._prev_ns_engine = self._ns_engine_active if ns_active else "off"

        # 2. Noise Gate
        gate_active = bool(self._gate_enabled)
        if gate_active:
            try:
                if not self._prev_gate_active:
                    self._gate.reset()
                y = self._gate.process(y)
                self.gate_open = bool(self._gate.is_open)
                self.gate_atten_db = float(self._gate.last_atten_db)
            except Exception as exc:
                self.last_error = f"noise_gate: {exc}"
                self.gate_open = True
                self.gate_atten_db = 0.0
        else:
            self.gate_open = False
            self.gate_atten_db = 0.0
        self._prev_gate_active = gate_active

        # 3. Equalizer
        eq_active = bool(self._eq_enabled)
        if eq_active:
            try:
                if not self._prev_eq_active:
                    self._eq.reset()
                self._eq.configure(self._eq_gains, self._sr)
                y = self._eq.process(y)
            except Exception as exc:
                self.last_error = f"equalizer: {exc}"
        self._prev_eq_active = eq_active

        # 4. Compressor
        comp_active = bool(self._comp_enabled)
        if comp_active:
            try:
                if not self._prev_comp_active:
                    self._comp.reset()
                y = self._comp.process(y)
                self.compressor_gr_db = float(self._comp.last_gr_db)
            except Exception as exc:
                self.last_error = f"compressor: {exc}"
                self.compressor_gr_db = 0.0
        else:
            self.compressor_gr_db = 0.0
        self._prev_comp_active = comp_active

        # Защита от NaN/Inf и диких значений после эквалайзера/компрессора.
        if not np.isfinite(y).all():
            y = np.nan_to_num(y, copy=True)
        y = np.clip(y, -8.0, 8.0).astype(np.float32, copy=False)
        return y, {
            "vad": float(self.vad),
            "gate_open": bool(self.gate_open),
            "gate_atten_db": float(self.gate_atten_db),
            "compressor_gr_db": float(self.compressor_gr_db),
            "ns_engine": self.ns_engine_active,
        }
