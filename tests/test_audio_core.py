"""Автотесты аудиоподсистемы LoudPad (без GUI и без реального железа).

Запуск из корня репозитория:
    python -m unittest discover -s tests -v
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time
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
from loudpad_audio.device_manager import DeviceSessionManager  # noqa: E402
from loudpad_audio.dsp import (  # noqa: E402
    BiquadEQ,
    Compressor,
    LookaheadLimiter,
    NoiseGate,
    SpectralNoiseSuppressor,
    lin_to_db,
)
from loudpad_audio.mixer import MixerCore  # noqa: E402
from loudpad_audio.rnnoise import RNNoiseDenoiser, find_rnnoise_dll  # noqa: E402
from loudpad_audio.voice import VoiceChain  # noqa: E402

SR = 48000
RNNOISE_DIR = os.path.join(ROOT, "rnnoise", "rnnoise.dll")


def sine(freq, seconds, amp=0.5, sr=SR, phase=0.0):
    t = np.arange(int(round(seconds * sr)), dtype=np.float64) / sr
    return (amp * np.sin(2 * np.pi * freq * t + phase)).astype(np.float32)


def rms(x):
    x = np.asarray(x, dtype=np.float64)
    return float(np.sqrt(np.mean(x * x))) if len(x) else 0.0


def process_blocks(obj, x, block=480):
    out = []
    for i in range(0, len(x), block):
        out.append(obj.process(x[i:i + block]))
    return np.concatenate(out) if out else np.zeros(0, dtype=np.float32)


# --------------------------------------------------------------------------
# DSP
# --------------------------------------------------------------------------

class TestLimiter(unittest.TestCase):
    def test_never_exceeds_ceiling(self):
        ceiling = 0.9
        lim = LookaheadLimiter(SR, ceiling=ceiling, release_ms=80.0, lookahead_ms=2.0)
        L = lim.latency_samples
        self.assertGreater(L, 0)
        rng = np.random.default_rng(1)
        # Громкие пики, сумма каналов сильно выше 1.0, тишина, снова пики.
        x = np.zeros((SR * 2, 2), dtype=np.float32)
        x[1000:3000, 0] = np.sin(2 * np.pi * 440 * np.arange(2000) / SR) * 3.5
        x[1000:3000, 1] = np.sin(2 * np.pi * 660 * np.arange(2000) / SR) * 2.5
        x[10000:12000, 0] = rng.normal(0, 2.0, 2000)
        x[20000:21000, :] = 0.7
        y = np.concatenate([lim.process(x[i:i + 480]) for i in range(0, len(x), 480)])
        self.assertEqual(y.shape, x.shape)
        self.assertTrue(np.isfinite(y).all())
        self.assertLessEqual(float(np.max(np.abs(y))), ceiling + 1e-5)
        # Лимитер должен был сработать на громком участке.
        lim.reset()
        crest = 0.0
        for i in range(1000, 3000, 480):
            lim.process(x[i:i + 480])
            crest = max(crest, lim.last_gr_db)
        self.assertGreater(crest, 6.0)

    def test_transparent_below_threshold_and_delay(self):
        lim = LookaheadLimiter(SR, ceiling=0.95, release_ms=50.0, lookahead_ms=2.0)
        L = lim.latency_samples
        sig = sine(440, 0.5, amp=0.3)[:, None].repeat(2, axis=1).astype(np.float32)
        y = np.concatenate([lim.process(sig[i:i + 480]) for i in range(0, len(sig), 480)])
        # После начала (задержка L) сигнал должен совпадать с задержанным входом.
        np.testing.assert_allclose(y[L:], sig[:len(sig) - L], atol=2e-4)
        self.assertEqual(lim.last_gr_db, 0.0)

    def test_mono_and_block_sizes(self):
        lim = LookaheadLimiter(SR, ceiling=0.5, release_ms=40.0, lookahead_ms=1.0)
        x = (np.sin(2 * np.pi * 200 * np.arange(5000) / SR) * 1.2).astype(np.float32)
        chunks = []
        pos = 0
        for n in (37, 480, 100, 1024, 1, 777):
            chunks.append(lim.process(x[pos:pos + n]))
            pos += n
        y = np.concatenate(chunks)
        self.assertLessEqual(float(np.max(np.abs(y))), 0.5 + 1e-5)
        self.assertTrue(np.isfinite(y).all())


class TestNoiseGate(unittest.TestCase):
    def test_closed_on_noise_open_on_signal(self):
        gate = NoiseGate(SR)
        gate.configure(-40.0, 5.0, 50.0, 60.0, -50.0, SR)
        rng = np.random.default_rng(3)
        quiet = (rng.normal(0, 0.002, SR // 2)).astype(np.float32)  # ~ -54 дБ
        y_quiet = process_blocks(gate, quiet)
        self.assertFalse(gate._open)
        self.assertLess(rms(y_quiet[SR // 4:]) / max(rms(quiet[SR // 4:]), 1e-9), 0.05)

        loud = sine(300, 0.5, amp=0.3)
        y_loud = process_blocks(gate, loud)
        self.assertTrue(gate._open)
        # После атаки сигнал проходит практически без ослабления.
        self.assertGreater(rms(y_loud[SR // 10:]) / rms(loud[SR // 10:]), 0.9)

        # Тишина снова закрывает гейт после hold + release.
        tail = process_blocks(gate, np.zeros(SR // 2, dtype=np.float32))
        self.assertFalse(gate._open)
        self.assertLess(abs(tail[-1]), 1e-4)

    def test_no_clicks_on_tone(self):
        gate = NoiseGate(SR)
        gate.configure(-30.0, 2.0, 20.0, 40.0, -60.0, SR)
        x = np.concatenate([np.zeros(4800, dtype=np.float32), sine(440, 0.4, 0.3), np.zeros(9600, dtype=np.float32)])
        y = process_blocks(gate, x)
        # Максимальный скачок между соседними сэмплами: у тона 440 Гц амплитудой 0.3
        # это ~0.017; плавные переходы гейта не должны давать больших ступенек.
        self.assertLess(float(np.max(np.abs(np.diff(y)))), 0.05)


class TestCompressor(unittest.TestCase):
    def test_gain_reduction_and_makeup(self):
        comp = Compressor(SR)
        comp.configure(-18.0, 4.0, 2.0, 50.0, 0.0, SR)
        x = sine(500, 1.5, amp=0.95)
        y = process_blocks(comp, x)
        tail = y[int(0.8 * SR):]
        # Детектор пиков синуса в среднем на ~3 дБ ниже её амплитуды, поэтому
        # установившееся усиление считается по уровню детектора.
        level_est = lin_to_db(0.95) - 3.0
        expected_peak_db = lin_to_db(0.95) - (level_est - (-18.0)) * (1.0 - 1.0 / 4.0)
        peak_db = lin_to_db(float(np.max(np.abs(tail))))
        self.assertAlmostEqual(peak_db, expected_peak_db, delta=1.2)
        self.assertGreater(comp.last_gr_db, 9.0)

        # Наклон выше порога: +12 дБ на входе дают +3 дБ на выходе при ratio 4.
        def steady_peak_db(amp):
            c = Compressor(SR)
            c.configure(-24.0, 4.0, 2.0, 30.0, 0.0, SR)
            yy = process_blocks(c, sine(500, 1.2, amp=amp))
            return lin_to_db(float(np.max(np.abs(yy[int(0.7 * SR):]))))

        self.assertAlmostEqual(steady_peak_db(0.8) - steady_peak_db(0.2), 12.0 / 4.0, delta=0.6)

    def test_below_threshold_passes_with_makeup(self):
        comp = Compressor(SR)
        comp.configure(-10.0, 4.0, 2.0, 50.0, 3.0, SR)
        x = sine(500, 0.5, amp=0.05)  # -26 дБ, ниже порога
        y = process_blocks(comp, x)
        ratio = rms(y[SR // 4:]) / rms(x[SR // 4:])
        self.assertAlmostEqual(lin_to_db(ratio), 3.0, delta=0.6)


class TestEQ(unittest.TestCase):
    def test_flat_is_bypass(self):
        eq = BiquadEQ([("lowshelf", 80, 0.707), ("peaking", 1500, 1.0)], SR)
        eq.configure([0.0, 0.0], SR)
        x = sine(1000, 0.1, 0.4)
        np.testing.assert_array_equal(eq.process(x), x)

    def test_peak_boost(self):
        eq = BiquadEQ([("lowshelf", 80, 0.707), ("peaking", 1500, 1.0),
                       ("peaking", 4000, 1.0), ("highshelf", 10000, 0.707)], SR)
        eq.configure([0.0, 9.0, 0.0, 0.0], SR)
        y = process_blocks(eq, sine(1500, 1.0, 0.1))[SR // 2:]
        gain_db = lin_to_db(rms(y) / rms(sine(1500, 0.3, 0.1)))
        self.assertAlmostEqual(gain_db, 9.0, delta=0.6)
        # Далеко от полосы усиление почти не меняется.
        eq.reset()
        eq.configure([0.0, 9.0, 0.0, 0.0], SR)
        y2 = process_blocks(eq, sine(7000, 1.0, 0.1))[SR // 2:]
        gain2 = lin_to_db(rms(y2) / rms(sine(7000, 0.3, 0.1)))
        self.assertLess(abs(gain2), 1.0)

    def test_shelves(self):
        eq = BiquadEQ([("lowshelf", 80, 0.707), ("highshelf", 10000, 0.707)], SR)
        eq.configure([6.0, -6.0], SR)
        low = process_blocks(eq, sine(30, 1.0, 0.1))[SR // 2:]
        self.assertGreater(lin_to_db(rms(low) / rms(sine(30, 0.3, 0.1))), 4.5)
        eq.reset()
        high = process_blocks(eq, sine(16000, 1.0, 0.1))[SR // 2:]
        self.assertLess(lin_to_db(rms(high) / rms(sine(16000, 0.3, 0.1))), -4.5)


class TestSpectralNS(unittest.TestCase):
    def test_reduces_stationary_noise_and_keeps_length(self):
        ns = SpectralNoiseSuppressor(60.0)
        rng = np.random.default_rng(5)
        noise = rng.normal(0, 0.05, SR * 2).astype(np.float32)
        # Неравные блоки: выход всегда той же длины.
        out = []
        pos = 0
        for n in (480, 333, 1024, 111, 512, 257):
            while pos < len(noise):
                out.append(ns.process(noise[pos:pos + n]))
                pos += n
        y = np.concatenate(out)
        self.assertEqual(len(y), len(noise))
        self.assertTrue(np.isfinite(y).all())
        # После накопления профиля шума (первая секунда) шум должен упасть заметно.
        reduction_db = lin_to_db(rms(y[SR:]) / max(rms(noise[SR:]), 1e-9))
        self.assertLess(reduction_db, -10.0)

    def test_tone_preserved(self):
        ns = SpectralNoiseSuppressor(60.0)
        rng = np.random.default_rng(6)
        noise = rng.normal(0, 0.02, SR * 2).astype(np.float32)
        tone = sine(1000, 1.0, 0.2)
        # 0.7 с только шум (профиль фона), затем 1.0 с шум + тон.
        x = np.concatenate((noise[:int(0.7 * SR)], (tone + noise[int(0.7 * SR):int(1.7 * SR)]).astype(np.float32)))
        y = process_blocks(ns, x)
        seg_in = x[int(1.0 * SR):int(1.7 * SR)]
        seg_out = y[int(1.0 * SR):int(1.7 * SR)]
        win = np.hanning(len(seg_in))
        spec_in = np.abs(np.fft.rfft(seg_in * win))
        spec_out = np.abs(np.fft.rfft(seg_out * win))
        freqs = np.fft.rfftfreq(len(seg_in), 1 / SR)
        band = (freqs > 900) & (freqs < 1100)
        tone_in = float(np.max(spec_in[band]))
        tone_out = float(np.max(spec_out[band]))
        self.assertGreater(tone_out / tone_in, 0.8)
        high = freqs > 5000
        noise_ratio = float(np.median(spec_out[high])) / float(np.median(spec_in[high]))
        self.assertLess(noise_ratio, 0.5)

    def test_strength_zero_bypass(self):
        ns = SpectralNoiseSuppressor(0.0)
        x = sine(440, 0.05, 0.2)
        np.testing.assert_array_equal(ns.process(x), x)


# --------------------------------------------------------------------------
# RNNoise и цепочка голоса
# --------------------------------------------------------------------------

@unittest.skipUnless(os.path.isfile(RNNOISE_DIR), "rnnoise.dll отсутствует в репозитории")
class TestRNNoise(unittest.TestCase):
    def test_dll_found_and_processes(self):
        path = find_rnnoise_dll([ROOT])
        self.assertIsNotNone(path)
        dn = RNNoiseDenoiser(path)
        rng = np.random.default_rng(7)
        noise = rng.normal(0, 0.03, SR).astype(np.float32)
        out = []
        for i in range(0, len(noise), 480):
            y, vad = dn.process(noise[i:i + 480])
            out.append(y)
        y = np.concatenate(out)
        self.assertEqual(len(y), len(noise))
        self.assertTrue(np.isfinite(y).all())
        red = lin_to_db(rms(y[SR // 2:]) / rms(noise[SR // 2:]))
        self.assertLess(red, -10.0)
        dn.close()

    def test_irregular_block_sizes_preserve_length(self):
        dn = RNNoiseDenoiser(RNNOISE_DIR)
        x = sine(220, 0.3, 0.1)
        out = []
        pos = 0
        for n in (1, 17, 480, 333, 1000, 512, 7):
            while pos < len(x):
                y, _ = dn.process(x[pos:pos + n])
                out.append(y)
                pos += n
        y = np.concatenate(out)
        self.assertEqual(len(y), len(x))
        dn.close()


class TestVoiceChain(unittest.TestCase):
    def _params(self, **overrides):
        cfg = default_mixer_config()
        cfg["eq"]["gains"] = [0.0, 3.0, 0.0, 0.0, -3.0]
        cfg.update(overrides)
        return build_engine_params(cfg)["processing"]

    def test_chain_runs_with_all_effects_and_blocks(self):
        chain = VoiceChain([ROOT])
        self.assertTrue(chain.rnnoise_available)
        chain.configure(self._params())
        x = sine(440, 0.5, 0.2)
        rng = np.random.default_rng(9)
        x = (x + rng.normal(0, 0.01, len(x))).astype(np.float32)
        out = []
        pos = 0
        for n in (480, 333, 480, 1024, 111):
            while pos < len(x):
                y, info = chain.process(x[pos:pos + n], SR)
                self.assertEqual(len(y), n)
                out.append(y)
                pos += n
        y = np.concatenate(out)
        self.assertEqual(len(y), len(x))
        self.assertTrue(np.isfinite(y).all())
        self.assertEqual(chain.ns_engine_active, "rnnoise")
        self.assertIsNone(chain.last_error)

    def test_chain_fallback_to_spectral_at_44100(self):
        chain = VoiceChain([ROOT])
        chain.configure(self._params())
        y, info = chain.process(sine(440, 0.1, 0.2, sr=44100), 44100)
        self.assertTrue(np.isfinite(y).all())
        self.assertEqual(info["ns_engine"], "spectral")

    def test_toggles_dont_crash(self):
        chain = VoiceChain([ROOT])
        p = self._params()
        p["noise_suppression"]["enabled"] = False
        p["noise_gate"]["enabled"] = False
        p["eq"]["enabled"] = False
        p["compressor"]["enabled"] = False
        chain.configure(p)
        x = sine(300, 0.05, 0.2)
        y, info = chain.process(x, SR)
        np.testing.assert_allclose(y, x, atol=1e-6)
        self.assertEqual(info["ns_engine"], "off")
        p["processing_enabled"] = False
        chain.configure(p)
        y2, _ = chain.process(x, SR)
        np.testing.assert_allclose(y2, x, atol=1e-6)

    def test_performance_budget(self):
        chain = VoiceChain([ROOT])
        p = self._params()
        p["eq"]["enabled"] = True
        chain.configure(p)
        rng = np.random.default_rng(11)
        blocks = [rng.normal(0, 0.05, 480).astype(np.float32) for _ in range(100)]
        chain.process(blocks[0], SR)
        t0 = time.perf_counter()
        for b in blocks:
            chain.process(b, SR)
        per_block_ms = (time.perf_counter() - t0) / len(blocks) * 1000.0
        # Блок 480 сэмплов = 10 мс реального времени; обработка должна укладываться
        # с большим запасом (обычно 2-4 мс даже с RNNoise).
        self.assertLess(per_block_ms, 8.0, f"обработка блока слишком медленная: {per_block_ms:.2f} мс")


# --------------------------------------------------------------------------
# Кольцевой буфер
# --------------------------------------------------------------------------

class TestAdaptiveRing(unittest.TestCase):
    def test_resampling_48k_to_44k1(self):
        ring = AdaptiveRing(48000, channels=1, target_ms=30.0)
        src = sine(1000, 1.0, 0.5, sr=48000)
        out = []
        for i in range(0, len(src), 480):
            ring.write(src[i:i + 480])
            # 480 сэмплов при 48k — это 441 сэмпл при 44.1k
            out.append(ring.read(441, 44100))
        y = np.concatenate(out)
        self.assertTrue(np.isfinite(y).all())
        self.assertEqual(ring.overflows, 0)
        # После первичного заполнения (30 мс) сигнал идёт с частотой ~1 кГц.
        tail = y[4410:]
        spec = np.abs(np.fft.rfft(tail * np.hanning(len(tail))))
        freqs = np.fft.rfftfreq(len(tail), 1 / 44100.0)
        peak_freq = float(freqs[int(np.argmax(spec))])
        self.assertAlmostEqual(peak_freq, 1000.0, delta=3.0)
        self.assertGreater(rms(tail), 0.25)
        stats = ring.stats()
        self.assertEqual(stats["overflows"], 0)
        self.assertLess(stats["underruns"], 3)

    def test_drift_compensation(self):
        # Писатель быстрее читателя на 0.2 % (2000 ppm) — буфер должен
        # удерживать заполнение и не переполняться/не опустошаться.
        ring = AdaptiveRing(48000, channels=2, target_ms=30.0)
        chunks = 48000 * 10 // 480  # 10 секунд
        block = sine(440, 480 / 48000, 0.3)[:, None].repeat(2, axis=1)
        max_fill = 0.0
        min_fill_after_prime = 1e9
        for i in range(chunks):
            ring.write(block)
            # читаем 479 сэмплов вместо 480 на той же частоте (имитация дрейфа
            # часов: писатель «быстрее» на ~2000 ppm)
            if i >= 3:
                ring.read(479, 48000)
            fill = ring.fill_ms()
            if i > 60:
                max_fill = max(max_fill, fill)
                min_fill_after_prime = min(min_fill_after_prime, fill)
        self.assertGreater(min_fill_after_prime, 5.0)
        self.assertLess(max_fill, 80.0)
        self.assertEqual(ring.overflows, 0)
        self.assertLess(ring.underruns, 3)

    def test_overflow_drops_oldest_and_underrun_counts(self):
        ring = AdaptiveRing(8000, channels=1, capacity_sec=0.1, target_ms=10.0)
        ring.write(np.ones(2000, dtype=np.float32))
        self.assertGreaterEqual(ring.overflows, 1)
        # Читаем при 8k: должны получить свежие данные (последние ~800 сэмплов).
        y = ring.read(800, 8000)
        self.assertEqual(len(y), 800)
        self.assertTrue(np.allclose(y, 1.0))
        # Без новых данных чтение даёт underrun и нули/повтор.
        y2 = ring.read(800, 8000)
        self.assertEqual(len(y2), 800)
        self.assertGreaterEqual(ring.underruns, 1)


# --------------------------------------------------------------------------
# Ядро микширования
# --------------------------------------------------------------------------

class TestMixerCore(unittest.TestCase):
    def test_voice_plus_sounds_without_clipping(self):
        core = MixerCore()
        ring = AdaptiveRing(48000, channels=1, target_ms=10.0)
        core.set_mic_ring(ring)
        params = build_engine_params(default_mixer_config(), sound_gain=1.0)
        params["master_volume"] = 1.5
        params["mic_volume"] = 2.0
        core.update_settings(params)
        # Наполняем кольцо голосом.
        voice = sine(220, 0.05, 0.6)
        for i in range(0, len(voice), 480):
            ring.write(voice[i:i + 480])
        sounds = np.zeros((480, 2), dtype=np.float32)
        sounds[:, 0] = sine(440, 480 / SR, 0.9)
        sounds[:, 1] = sounds[:, 0]
        # Первые блоки — задержка лимитера/подготовка кольца; прогоняем ещё.
        outs = []
        for _ in range(60):
            ring.write(sine(220, 480 / SR, 0.6))
            outs.append(core.process(sounds, 480, SR))
        y = np.concatenate(outs)
        self.assertTrue(np.isfinite(y).all())
        self.assertLessEqual(float(np.max(np.abs(y))), params["limiter_ceiling"] + 1e-5)
        self.assertGreater(core.limiter_engaged_count, 0)
        self.assertGreater(core.voice_peak_db, -20.0)
        self.assertGreater(core.sounds_peak_db, -5.0)

    def test_inactive_mixer_returns_sounds(self):
        core = MixerCore()
        params = build_engine_params(default_mixer_config())
        params["active"] = False
        core.update_settings(params)
        self.assertFalse(core.is_active)

    def test_monitor_tap_mix(self):
        core = MixerCore()
        params = build_engine_params(default_mixer_config(), sound_gain=1.0)
        params["monitor_mode"] = "mix"
        params["monitor_volume"] = 0.5
        core.update_settings(params)
        mring = AdaptiveRing(48000, channels=2, target_ms=10.0)
        core.set_monitor_ring(mring)
        sounds = np.zeros((480, 2), dtype=np.float32)
        sounds[:, :] = 0.25
        for _ in range(40):
            core.process(sounds, 480, SR)
        y = mring.read(480, 48000)
        self.assertEqual(y.shape, (480, 2))
        self.assertGreater(float(np.max(np.abs(y))), 0.1)
        self.assertLessEqual(float(np.max(np.abs(y))), 0.5 * 0.25 + 1e-3)


# --------------------------------------------------------------------------
# Конфигурация
# --------------------------------------------------------------------------

class TestConfig(unittest.TestCase):
    def test_defaults_roundtrip(self):
        cfg = default_mixer_config()
        norm = normalize_mixer_config(json.loads(json.dumps(cfg)))
        self.assertEqual(norm, cfg)
        self.assertFalse(norm["monitor_enabled"])
        self.assertTrue(norm["limiter"]["enabled"])

    def test_bad_values_clamped(self):
        raw = {
            "mic_volume": 9999, "master_volume": "oops", "monitor_enabled": "false",
            "monitor_mode": "hack", "noise_suppression": {"engine": "magic", "strength": -5},
            "eq": {"gains": [99, -99, "x", None]},
            "compressor": {"ratio": 0.1, "threshold_db": None},
            "limiter": {"enabled": False, "ceiling_db": 3},
            "noise_gate": {"threshold_db": -500, "hold_ms": 99999},
        }
        cfg = normalize_mixer_config(raw, default_auto=False)
        self.assertEqual(cfg["mic_volume"], 200.0)
        self.assertEqual(cfg["master_volume"], 100.0)
        self.assertFalse(cfg["monitor_enabled"])
        self.assertEqual(cfg["monitor_mode"], "voice")
        self.assertEqual(cfg["noise_suppression"]["engine"], "rnnoise")
        self.assertEqual(cfg["noise_suppression"]["strength"], 0.0)
        self.assertEqual(cfg["eq"]["gains"][0], 12.0)
        self.assertEqual(cfg["eq"]["gains"][1], -12.0)
        self.assertEqual(len(cfg["eq"]["gains"]), 5)
        self.assertEqual(cfg["compressor"]["ratio"], 1.0)
        self.assertEqual(cfg["compressor"]["threshold_db"], -18.0)
        self.assertTrue(cfg["limiter"]["enabled"])
        self.assertEqual(cfg["limiter"]["ceiling_db"], -0.1)
        self.assertEqual(cfg["noise_gate"]["threshold_db"], -80.0)
        self.assertEqual(cfg["noise_gate"]["hold_ms"], 400.0)
        self.assertFalse(cfg["auto_default_mic"])

    def test_garbage_section(self):
        cfg = normalize_mixer_config("not a dict", default_auto=False)
        self.assertEqual(cfg, {**default_mixer_config(), "auto_default_mic": False})

    def test_engine_params(self):
        cfg = default_mixer_config()
        cfg["mic_volume"] = 150
        cfg["master_volume"] = 50
        cfg["limiter"]["ceiling_db"] = -1.0
        p = build_engine_params(cfg, sound_gain=0.8)
        self.assertAlmostEqual(p["mic_volume"], 1.5)
        self.assertAlmostEqual(p["master_volume"], 0.5)
        self.assertAlmostEqual(p["sound_gain"], 0.8)
        self.assertAlmostEqual(p["limiter_ceiling"], 10 ** (-1 / 20), places=4)


# --------------------------------------------------------------------------
# DeviceSessionManager
# --------------------------------------------------------------------------

class FakeBackend:
    def __init__(self, endpoints=None, defaults=None):
        self.endpoints = dict(endpoints or {})
        self.defaults = {0: None, 1: None, 2: None}
        if defaults:
            self.defaults.update(defaults)
        self.calls = []
        self.fail_ids = set()
        self.raise_on_read = False

    def list_capture_endpoints(self):
        if self.raise_on_read:
            raise OSError("COM error")
        return list(self.endpoints.items())

    def get_default_capture(self, role):
        return self.defaults.get(role)

    def set_default_capture(self, eid, roles):
        self.calls.append((eid, tuple(roles)))
        if eid in self.fail_ids:
            raise OSError("SetDefaultEndpoint failed")
        for r in roles:
            self.defaults[r] = eid


class TestDeviceManager(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lp_dev_")
        self.state = os.path.join(self.tmp, "device_session.json")
        self.eps = {"mic": "Real Mic", "cable": "CABLE Output", "hdmi": "HDMI Mic", "usb": "USB Mic"}
        self.backend = FakeBackend(self.eps, {0: "mic", 1: "mic", 2: "usb"})
        self.dead = lambda pid: False
        self.mgr = DeviceSessionManager(self.backend, self.state, pid_check=self.dead)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_apply_saves_all_roles_and_restore(self):
        ok, msg = self.mgr.apply("cable", "CABLE Output")
        self.assertTrue(ok, msg)
        self.assertEqual(self.backend.defaults, {0: "cable", 1: "cable", 2: "cable"})
        self.assertTrue(self.mgr.has_session())
        with open(self.state, encoding="utf-8") as fh:
            sess = json.load(fh)
        self.assertEqual(sess["previous"], {"0": "mic", "1": "mic", "2": "usb"})
        self.assertEqual(sess["virtual_id"], "cable")
        ok, msg = self.mgr.restore()
        self.assertTrue(ok, msg)
        self.assertEqual(self.backend.defaults, {0: "mic", 1: "mic", 2: "usb"})
        self.assertFalse(os.path.exists(self.state))
        self.assertFalse(self.mgr.has_session())

    def test_restore_keeps_manual_choice(self):
        self.mgr.apply("cable", "CABLE Output")
        # Пользователь вручную поставил HDMI микрофон в Communications.
        self.backend.defaults[2] = "hdmi"
        ok, msg = self.mgr.restore()
        self.assertTrue(ok, msg)
        self.assertEqual(self.backend.defaults, {0: "mic", 1: "mic", 2: "hdmi"})
        self.assertIn("вручную", msg)
        self.assertFalse(os.path.exists(self.state))

    def test_missing_previous_endpoint_not_replaced_randomly(self):
        self.mgr.apply("cable", "CABLE Output")
        del self.backend.endpoints["usb"]  # прежний USB-микрофон отключён
        ok, msg = self.mgr.restore()
        self.assertFalse(ok)
        self.assertIn("Не удалось вернуть", msg)
        # Роли, которые можно вернуть, восстановлены; USB-роль осталась на кабеле.
        self.assertEqual(self.backend.defaults, {0: "mic", 1: "mic", 2: "cable"})
        self.assertTrue(os.path.exists(self.state))
        with open(self.state, encoding="utf-8") as fh:
            self.assertEqual(json.load(fh)["previous"], {"2": "usb"})
        # Устройство вернулось — повторное восстановление завершает дело.
        self.backend.endpoints["usb"] = "USB Mic"
        ok, msg = self.mgr.restore()
        self.assertTrue(ok, msg)
        self.assertEqual(self.backend.defaults, {0: "mic", 1: "mic", 2: "usb"})
        self.assertFalse(os.path.exists(self.state))

    def test_reapply_same_virtual_does_not_overwrite_previous(self):
        self.mgr.apply("cable", "CABLE Output")
        ok, _ = self.mgr.apply("cable", "CABLE Output")
        self.assertTrue(ok)
        with open(self.state, encoding="utf-8") as fh:
            self.assertEqual(json.load(fh)["previous"], {"0": "mic", "1": "mic", "2": "usb"})

    def test_already_virtual_not_saved_as_previous(self):
        self.backend.defaults = {0: "cable", 1: "cable", 2: "cable"}
        ok, msg = self.mgr.apply("cable", "CABLE Output")
        self.assertTrue(ok, msg)
        self.assertFalse(self.mgr.has_session())
        self.assertFalse(os.path.exists(self.state))

    def test_legacy_previous_used_when_already_virtual(self):
        self.backend.defaults = {0: "cable", 1: "cable", 2: "cable"}
        ok, _ = self.mgr.apply("cable", "CABLE Output", fallback_previous={"console": "mic", "comms": "usb"})
        self.assertTrue(ok)
        self.assertTrue(self.mgr.has_session())
        ok, _ = self.mgr.restore()
        self.assertTrue(ok)
        self.assertEqual(self.backend.defaults, {0: "mic", 1: "mic", 2: "usb"})

    def test_switching_virtual_output_restores_then_reapplies(self):
        self.mgr.apply("cable", "CABLE Output")
        ok, _ = self.mgr.apply("hdmi", "HDMI In")
        self.assertTrue(ok)
        # Прежние устройства (реальный микрофон) должны остаться в сессии.
        with open(self.state, encoding="utf-8") as fh:
            sess = json.load(fh)
        self.assertEqual(sess["virtual_id"], "hdmi")
        self.assertEqual(sess["previous"], {"0": "mic", "1": "mic", "2": "usb"})
        self.assertEqual(self.backend.defaults, {0: "hdmi", 1: "hdmi", 2: "hdmi"})

    def test_failure_rolls_back(self):
        self.backend.fail_ids.add("cable")
        ok, msg = self.mgr.apply("cable", "CABLE Output")
        self.assertFalse(ok)
        self.assertIn("Не удалось", msg)
        self.assertEqual(self.backend.defaults, {0: "mic", 1: "mic", 2: "usb"})

    def test_stale_session_recovery(self):
        self.mgr.apply("cable", "CABLE Output")
        # Имитируем падение: файл остался, процесс «мёртв», Windows всё ещё на кабеле.
        mgr2 = DeviceSessionManager(self.backend, self.state, pid_check=self.dead)
        res = mgr2.recover_stale_session()
        self.assertEqual(res["status"], "restored", res)
        self.assertEqual(self.backend.defaults, {0: "mic", 1: "mic", 2: "usb"})
        self.assertFalse(os.path.exists(self.state))

    def test_stale_session_restores_only_remaining_virtual_roles(self):
        self.mgr.apply("cable", "CABLE Output")
        self.backend.defaults[0] = "hdmi"  # пользователь уже выбрал другое для Console
        mgr2 = DeviceSessionManager(self.backend, self.state, pid_check=self.dead)
        res = mgr2.recover_stale_session()
        self.assertEqual(res["status"], "restored", res)
        # Роль 0 не перезаписана, остальные роли возвращены к прежним устройствам.
        self.assertEqual(self.backend.defaults, {0: "hdmi", 1: "mic", 2: "usb"})
        self.assertFalse(os.path.exists(self.state))

    def test_stale_session_cleared_when_all_roles_changed(self):
        self.mgr.apply("cable", "CABLE Output")
        self.backend.defaults = {0: "hdmi", 1: "hdmi", 2: "hdmi"}
        calls_before = len(self.backend.calls)
        mgr2 = DeviceSessionManager(self.backend, self.state, pid_check=self.dead)
        res = mgr2.recover_stale_session()
        self.assertEqual(res["status"], "cleared", res)
        self.assertEqual(len(self.backend.calls), calls_before)
        self.assertEqual(self.backend.defaults, {0: "hdmi", 1: "hdmi", 2: "hdmi"})
        self.assertFalse(os.path.exists(self.state))

    def test_stale_session_other_pid_alive(self):
        self.mgr.apply("cable", "CABLE Output")
        with open(self.state, encoding="utf-8") as fh:
            sess = json.load(fh)
        sess["pid"] = 424242  # «другой живой процесс»
        with open(self.state, "w", encoding="utf-8") as fh:
            json.dump(sess, fh)
        mgr2 = DeviceSessionManager(self.backend, self.state, pid_check=lambda pid: pid == 424242)
        res = mgr2.recover_stale_session()
        self.assertEqual(res["status"], "active-other", res)
        self.assertEqual(self.backend.defaults, {0: "cable", 1: "cable", 2: "cable"})

    def test_corrupt_state_file_is_ignored(self):
        with open(self.state, "w", encoding="utf-8") as fh:
            fh.write("{broken")
        mgr = DeviceSessionManager(self.backend, self.state, pid_check=self.dead)
        res = mgr.recover_stale_session()
        self.assertEqual(res["status"], "none")
        self.assertFalse(mgr.has_session())

    def test_restore_without_session(self):
        ok, msg = self.mgr.restore()
        self.assertTrue(ok)
        self.assertEqual(self.backend.calls, [])

    def test_pid_alive_real_processes(self):
        from loudpad_audio.device_manager import pid_alive
        self.assertTrue(pid_alive(os.getpid()))
        self.assertFalse(pid_alive(99999999))


if __name__ == "__main__":
    unittest.main(verbosity=2)
