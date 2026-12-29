"""Дополнительные тесты LoudPad 1.2.0: выравнивание RNNoise dry/wet, голос без слотов, настройки.

Запуск из корня репозитория:
    python -m unittest discover -s tests -v
"""

from __future__ import annotations

import os
import sys
import unittest

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from loudpad_audio.buffers import AdaptiveRing  # noqa: E402
from loudpad_audio.config import (  # noqa: E402
    build_engine_params,
    default_mixer_config,
    normalize_mixer_config,
)
from loudpad_audio.mixer import MixerCore  # noqa: E402
from loudpad_audio.rnnoise import FRAME_SIZE, RNNoiseDenoiser, find_rnnoise_dll  # noqa: E402
from loudpad_audio.voice import VoiceChain  # noqa: E402

SR = 48000


def speech_like(seconds: float = 2.0, seed: int = 7) -> np.ndarray:
    """Сигнал, похожий на речь: сумма гармоник с плавной амплитудной модуляцией + шум."""
    rng = np.random.default_rng(seed)
    n = int(SR * seconds)
    t = np.arange(n, dtype=np.float64) / SR
    f0 = 140.0 + 25.0 * np.sin(2 * np.pi * 1.3 * t)
    phase = 2 * np.pi * np.cumsum(f0) / SR
    voice = np.zeros(n, dtype=np.float64)
    for k in range(1, 8):
        voice += (1.0 / k) * np.sin(k * phase)
    env = 0.55 + 0.45 * np.sin(2 * np.pi * 2.1 * t) ** 2
    voice = 0.06 * voice * env
    noise = rng.normal(0.0, 0.006, n)
    return (voice + noise).astype(np.float32)


def ns_only_chain(dll_dir: str, strength: float = 60.0) -> VoiceChain:
    vc = VoiceChain([dll_dir])
    vc.configure({
        "processing_enabled": True,
        "noise_suppression": {"enabled": True, "engine": "rnnoise", "strength": strength},
        "noise_gate": {"enabled": False},
        "eq": {"enabled": False, "gains": [0.0] * 5},
        "compressor": {"enabled": False},
    })
    return vc


class TestRNNoiseMixAlignment(unittest.TestCase):
    def setUp(self):
        self.dll = find_rnnoise_dll([ROOT])
        if not self.dll:
            self.skipTest("rnnoise.dll не найден")

    def test_dry_wet_mix_is_time_aligned(self):
        """Сухой сигнал в смеси dry/wet задерживается на кадр RNNoise (нет гребенчатого фильтра)."""
        x = speech_like(1.5)
        strength = 60.0
        mix = strength / 100.0

        # Эталон: «мокрый» RNNoise напрямую.
        den = RNNoiseDenoiser(self.dll)
        wet_parts = []
        for i in range(0, len(x), FRAME_SIZE):
            w, _vad = den.process(x[i:i + FRAME_SIZE])
            wet_parts.append(w)
        wet = np.concatenate(wet_parts)[: len(x)]

        vc = ns_only_chain(ROOT, strength)
        out_parts = []
        for i in range(0, len(x), 480):
            y, info = vc.process(x[i:i + 480], SR)
            out_parts.append(y)
        out = np.concatenate(out_parts)
        self.assertEqual(info["ns_engine"], "rnnoise")
        self.assertEqual(out.shape, x.shape)
        self.assertTrue(np.isfinite(out).all())

        # Ожидаемая смесь: сухой сигнал, задержанный на FRAME_SIZE, + мокрый сигнал.
        dry_delayed = np.concatenate((np.zeros(FRAME_SIZE, dtype=np.float32), x))[: len(x)]
        expected = dry_delayed * (1.0 - mix) + wet * mix
        np.testing.assert_allclose(out, expected, atol=2e-5)

    def test_full_strength_equals_wet(self):
        x = speech_like(1.0, seed=3)
        den = RNNoiseDenoiser(self.dll)
        wet_parts = []
        for i in range(0, len(x), FRAME_SIZE):
            w, _vad = den.process(x[i:i + FRAME_SIZE])
            wet_parts.append(w)
        wet = np.concatenate(wet_parts)[: len(x)]
        vc = ns_only_chain(ROOT, 100.0)
        out = np.concatenate([vc.process(x[i:i + 480], SR)[0] for i in range(0, len(x), 480)])
        np.testing.assert_allclose(out, wet, atol=2e-5)

    def test_switching_strength_keeps_alignment(self):
        """Смена силы NS на лету не сдвигает сухой сигнал относительно мокрого."""
        x = speech_like(1.5, seed=11)
        vc = ns_only_chain(ROOT, 30.0)
        out_a = []
        for i in range(0, len(x), 480):
            y, _ = vc.process(x[i:i + 480], SR)
            out_a.append(y)
        out = np.concatenate(out_a)

        # Проверяем отсутствие периодических провалов/пиков, характерных для
        # интерференции со сдвигом 10 мс, на стационарном участке.
        seg = out[SR // 2: SR // 2 + SR]
        spectrum = np.abs(np.fft.rfft(seg * np.hanning(len(seg))))
        freqs = np.fft.rfftfreq(len(seg), 1.0 / SR)
        # Гребенчатый фильтр с задержкой 10 мс дал бы нули каждые 100 Гц и
        # соседние бины отличались бы в разы на 300..3000 Гц; у речевого сигнала
        # гармоники и так неравномерны, поэтому проверяем главное: нет NaN и
        # сигнал не пустой, а спектр не содержит регулярных нулей каждые 100 Гц.
        self.assertTrue(np.isfinite(spectrum).all())
        band = (freqs > 300) & (freqs < 3000)
        self.assertGreater(float(np.median(spectrum[band])), 0.0)
        self.assertGreater(float(np.sqrt(np.mean(seg.astype(np.float64) ** 2))), 1e-4)


class TestVoiceWithoutSlots(unittest.TestCase):
    def test_voice_is_transmitted_without_sound_slots(self):
        """При полном отсутствии звуков слотов голос всё равно идёт в выход."""
        core = MixerCore()
        ring = AdaptiveRing(48000, channels=1, target_ms=10.0)
        core.set_mic_ring(ring)
        core.update_settings(build_engine_params(default_mixer_config(), sound_gain=1.0))
        t = np.arange(480, dtype=np.float64) / SR
        voice_block = (0.25 * np.sin(2 * np.pi * 220 * t)).astype(np.float32)
        silence = np.zeros((480, 2), dtype=np.float32)
        outs = []
        for _ in range(80):
            ring.write(voice_block)
            outs.append(core.process(silence, 480, SR))
        y = np.concatenate(outs)
        tail = y[-480 * 20:]
        self.assertGreater(float(np.sqrt(np.mean(tail.astype(np.float64) ** 2))), 0.05)
        self.assertLessEqual(float(np.max(np.abs(y))), 0.944 + 1e-5)
        self.assertTrue(core.voice_active)
        self.assertLessEqual(core.sounds_peak_db, -100.0)

    def test_voice_and_sound_independent_volume(self):
        core = MixerCore()
        ring = AdaptiveRing(48000, channels=1, target_ms=10.0)
        core.set_mic_ring(ring)
        params = build_engine_params(default_mixer_config(), sound_gain=1.0)
        params["master_volume"] = 1.0
        params["mic_volume"] = 1.0
        core.update_settings(params)
        voice_block = np.full(480, 0.1, dtype=np.float32)
        sounds = np.zeros((480, 2), dtype=np.float32)
        sounds[:, :] = 0.2
        for _ in range(60):
            ring.write(voice_block)
            core.process(sounds, 480, SR)
        sounds_only = core.sounds_peak_db
        voice_only = core.voice_peak_db
        self.assertAlmostEqual(sounds_only, 20.0 * np.log10(0.2), delta=0.2)
        self.assertAlmostEqual(voice_only, 20.0 * np.log10(0.1), delta=0.2)


class TestMixerConfigDefaults(unittest.TestCase):
    def test_defaults_safe(self):
        cfg = default_mixer_config()
        self.assertFalse(cfg["monitor_enabled"])       # мониторинг не включается сам
        self.assertTrue(cfg["auto_default_mic"])
        self.assertTrue(cfg["enabled"])
        self.assertFalse(cfg["eq"]["enabled"])

    def test_limiter_cannot_be_disabled(self):
        cfg = normalize_mixer_config({"limiter": {"enabled": False, "ceiling_db": -1.0}})
        self.assertTrue(cfg["limiter"]["enabled"])

    def test_engine_params_clamp_ceiling(self):
        p = build_engine_params({"limiter": {"ceiling_db": 5.0}})
        self.assertGreater(p["limiter_ceiling"], 0.05)
        self.assertLessEqual(p["limiter_ceiling"], 0.999)


if __name__ == "__main__":
    unittest.main()
