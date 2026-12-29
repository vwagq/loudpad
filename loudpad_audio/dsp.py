"""DSP-компоненты обработки голоса и защиты выхода (только NumPy).

Все классы потоковые: обрабатывают блоки произвольной длины и хранят
внутреннее состояние между вызовами. Тяжёлые для Python рекурсивные участки
написаны компактными циклами по заранее преобразованным спискам (это заметно
быстрее, чем операции с numpy-скалярами поэлементно). Для эквалайзера
используется scipy.signal.lfilter, если scipy установлен; без него работает
такой же встроенный цикл.
"""

from __future__ import annotations

import math

import numpy as np

try:  # необязательное ускорение; в обязательные зависимости не входит
    from scipy.signal import lfilter as _scipy_lfilter  # type: ignore
except Exception:  # pragma: no cover - зависит от окружения
    _scipy_lfilter = None

EPS = 1e-12


def db_to_lin(db: float) -> float:
    return 10.0 ** (float(db) / 20.0)


def lin_to_db(value: float) -> float:
    return 20.0 * math.log10(max(float(value), 1e-9))


def peak_db(x: np.ndarray) -> float:
    """Пиковый уровень блока в dBFS (тишина → -120 дБ)."""
    if x is None or len(x) == 0:
        return -120.0
    peak = float(np.max(np.abs(x)))
    if peak <= 1e-6:
        return -120.0
    return 20.0 * math.log10(peak)


# --------------------------------------------------------------------------
# Эквалайзер: набор биквадов (RBJ Audio EQ Cookbook)
# --------------------------------------------------------------------------

def _biquad_coeffs(kind: str, freq: float, q: float, gain_db: float, sr: int):
    """Коэффициенты биквада (b0, b1, b2, a1, a2) с a0 = 1."""
    freq = max(10.0, min(float(freq), sr * 0.45))
    w0 = 2.0 * math.pi * freq / float(sr)
    cos_w = math.cos(w0)
    sin_w = math.sin(w0)
    a = 10.0 ** (gain_db / 40.0)
    if kind == "peaking":
        alpha = sin_w / (2.0 * max(q, 0.1))
        b0 = 1.0 + alpha * a
        b1 = -2.0 * cos_w
        b2 = 1.0 - alpha * a
        a0 = 1.0 + alpha / a
        a1 = -2.0 * cos_w
        a2 = 1.0 - alpha / a
    elif kind in ("lowshelf", "highshelf"):
        # Полка с наклоном S = 1.
        alpha = sin_w / 2.0 * math.sqrt(2.0)
        sqrt_a = math.sqrt(a)
        two_sqrt_a_alpha = 2.0 * sqrt_a * alpha
        if kind == "lowshelf":
            b0 = a * ((a + 1.0) - (a - 1.0) * cos_w + two_sqrt_a_alpha)
            b1 = 2.0 * a * ((a - 1.0) - (a + 1.0) * cos_w)
            b2 = a * ((a + 1.0) - (a - 1.0) * cos_w - two_sqrt_a_alpha)
            a0 = (a + 1.0) + (a - 1.0) * cos_w + two_sqrt_a_alpha
            a1 = -2.0 * ((a - 1.0) + (a + 1.0) * cos_w)
            a2 = (a + 1.0) + (a - 1.0) * cos_w - two_sqrt_a_alpha
        else:
            b0 = a * ((a + 1.0) + (a - 1.0) * cos_w + two_sqrt_a_alpha)
            b1 = -2.0 * a * ((a - 1.0) + (a + 1.0) * cos_w)
            b2 = a * ((a + 1.0) + (a - 1.0) * cos_w - two_sqrt_a_alpha)
            a0 = (a + 1.0) - (a - 1.0) * cos_w + two_sqrt_a_alpha
            a1 = 2.0 * ((a - 1.0) - (a + 1.0) * cos_w)
            a2 = (a + 1.0) - (a - 1.0) * cos_w - two_sqrt_a_alpha
    else:
        raise ValueError(f"неизвестный тип фильтра: {kind}")
    return (b0 / a0, b1 / a0, b2 / a0, a1 / a0, a2 / a0)


class BiquadEQ:
    """Параметрический эквалайзер из нескольких последовательных биквадов.

    bands — последовательность (kind, freq_hz, q). Усиления задаются в dB.
    При усилении около 0 дБ полоса отключается (точное пропускание сигнала).
    """

    def __init__(self, bands, sr: int = 48000):
        self._bands = tuple(bands)
        self._sr = int(sr)
        self._gains = None
        self._coeffs = None
        n = len(self._bands)
        self._state = np.zeros((n, 2), dtype=np.float64)

    @property
    def latency_samples(self) -> int:
        return 0

    def reset(self):
        self._state.fill(0.0)

    def configure(self, gains, sr: int):
        gains = tuple(round(float(g), 2) for g in gains[: len(self._bands)])
        if len(gains) < len(self._bands):
            gains = gains + (0.0,) * (len(self._bands) - len(gains))
        sr = int(sr)
        if gains == self._gains and sr == self._sr:
            return
        if sr != self._sr:
            self._sr = sr
            self._state.fill(0.0)
        self._gains = gains
        self._coeffs = [
            None if abs(g) < 0.05 else _biquad_coeffs(kind, freq, q, g, sr)
            for (kind, freq, q), g in zip(self._bands, gains)
        ]

    def process(self, x: np.ndarray) -> np.ndarray:
        coeffs = self._coeffs
        if not coeffs or all(c is None for c in coeffs):
            return x
        y = np.array(x, dtype=np.float32, copy=True)
        n = len(y)
        if n == 0:
            return y
        if _scipy_lfilter is not None:
            for idx, c in enumerate(coeffs):
                if c is None:
                    continue
                b0, b1, b2, a1, a2 = c
                y, zi = _scipy_lfilter(
                    [b0, b1, b2], [1.0, a1, a2], y, zi=self._state[idx]
                )
                self._state[idx] = zi
            return np.asarray(y, dtype=np.float32)
        for idx, c in enumerate(coeffs):
            if c is None:
                continue
            b0, b1, b2, a1, a2 = c
            z1 = float(self._state[idx, 0])
            z2 = float(self._state[idx, 1])
            xs = y.tolist()
            out = [0.0] * n
            for i in range(n):
                xi = xs[i]
                yi = b0 * xi + z1
                z1 = b1 * xi - a1 * yi + z2
                z2 = b2 * xi - a2 * yi
                out[i] = yi
            self._state[idx, 0] = z1
            self._state[idx, 1] = z2
            y = np.asarray(out, dtype=np.float32)
        return y


# --------------------------------------------------------------------------
# Noise Gate
# --------------------------------------------------------------------------

class NoiseGate:
    """Плавный шумовой гейт с порогом, attack, hold, release и глубиной закрытия.

    Гистерезис 3 дБ не даёт гейту «дребезжать» на границе порога. Закрытое
    состояние ослабляет сигнал на range_db (а не в абсолютный ноль), поэтому
    переходы получаются мягкими и без щелчков.
    """

    HYSTERESIS_DB = 3.0

    def __init__(self, sr: int = 48000):
        self._sr = int(sr)
        self._params = (-50.0, 5.0, 80.0, 120.0, -50.0)
        self._apply_params()
        self.reset()

    def reset(self):
        self._env = 0.0
        self._gain = self._floor
        self._open = False
        self._hold_left = 0.0
        self.last_atten_db = lin_to_db(self._floor)

    def configure(self, threshold_db: float, attack_ms: float, hold_ms: float,
                  release_ms: float, range_db: float, sr: int):
        sr = int(sr)
        params = (float(threshold_db), float(attack_ms), float(hold_ms),
                  float(release_ms), float(range_db))
        if params == self._params and sr == self._sr:
            return
        reset = sr != self._sr
        self._params = params
        self._sr = sr
        self._apply_params()
        if reset:
            self.reset()
        else:
            # Плавно подтягиваем текущее усиление к новой глубине закрытия.
            self._gain = max(self._floor, min(1.0, self._gain))

    def _apply_params(self):
        thr_db, attack_ms, hold_ms, release_ms, range_db = self._params
        sr = float(self._sr)
        self._thr = db_to_lin(thr_db)
        self._thr_close = db_to_lin(thr_db - self.HYSTERESIS_DB)
        self._floor = db_to_lin(max(-90.0, min(0.0, range_db)))
        self._hold_s = max(0.0, hold_ms / 1000.0)
        self._env_decay = math.exp(-1.0 / (0.010 * sr))
        att_s = max(0.0002, attack_ms / 1000.0)
        rel_s = max(0.001, release_ms / 1000.0)
        self._att_coef = 1.0 - math.exp(-2.302585 / (att_s * sr))
        self._rel_coef = 1.0 - math.exp(-2.302585 / (rel_s * sr))
        self._dt = 1.0 / sr

    @property
    def is_open(self) -> bool:
        return self._open

    def process(self, x: np.ndarray) -> np.ndarray:
        xs = np.asarray(x, dtype=np.float64).tolist()
        n = len(xs)
        if n == 0:
            return np.zeros(0, dtype=np.float32)
        out = [0.0] * n
        env = self._env
        decay = self._env_decay
        thr = self._thr
        thr_close = self._thr_close
        floor = self._floor
        open_state = self._open
        hold_left = self._hold_left
        hold_s = self._hold_s
        dt = self._dt
        att = self._att_coef
        rel = self._rel_coef
        gain = self._gain
        for i in range(n):
            sample = xs[i]
            mag = sample if sample >= 0.0 else -sample
            env = env * decay
            if mag > env:
                env = mag
            if open_state:
                if env < thr_close:
                    hold_left -= dt
                    if hold_left <= 0.0:
                        open_state = False
                else:
                    hold_left = hold_s
            elif env >= thr:
                open_state = True
                hold_left = hold_s
            target = 1.0 if open_state else floor
            if target > gain:
                gain += (target - gain) * att
            elif target < gain:
                gain += (target - gain) * rel
            out[i] = sample * gain
        self._env = env
        self._gain = gain
        self._open = open_state
        self._hold_left = hold_left
        self.last_atten_db = lin_to_db(gain)
        return np.asarray(out, dtype=np.float32)


# --------------------------------------------------------------------------
# Компрессор
# --------------------------------------------------------------------------

class Compressor:
    """Компрессор с мягким коленом (6 дБ), attack/release и makeup gain."""

    KNEE_DB = 6.0

    def __init__(self, sr: int = 48000):
        self._sr = int(sr)
        self._params = (-18.0, 3.0, 8.0, 120.0, 0.0)
        self._apply_params()
        self.reset()

    def reset(self):
        self._level_db = -90.0
        self.last_gr_db = 0.0

    def configure(self, threshold_db: float, ratio: float, attack_ms: float,
                  release_ms: float, makeup_db: float, sr: int):
        sr = int(sr)
        params = (float(threshold_db), max(1.0, float(ratio)), float(attack_ms),
                  float(release_ms), float(makeup_db))
        if params == self._params and sr == self._sr:
            return
        reset = sr != self._sr
        self._params = params
        self._sr = sr
        self._apply_params()
        if reset:
            self.reset()

    def _apply_params(self):
        thr_db, ratio, attack_ms, release_ms, makeup_db = self._params
        sr = float(self._sr)
        self._thr = thr_db
        self._slope = 1.0 - 1.0 / max(1.0, ratio)
        self._makeup_lin = db_to_lin(makeup_db)
        att_s = max(0.0001, attack_ms / 1000.0)
        rel_s = max(0.001, release_ms / 1000.0)
        self._att = 1.0 - math.exp(-1.0 / (att_s * sr))
        self._rel = 1.0 - math.exp(-1.0 / (rel_s * sr))
        self._knee_half = self.KNEE_DB / 2.0
        self._knee = self.KNEE_DB

    def process(self, x: np.ndarray) -> np.ndarray:
        xs = np.asarray(x, dtype=np.float64).tolist()
        n = len(xs)
        if n == 0:
            return np.zeros(0, dtype=np.float32)
        out = [0.0] * n
        level = self._level_db
        att = self._att
        rel = self._rel
        thr = self._thr
        slope = self._slope
        makeup = self._makeup_lin
        knee_half = self._knee_half
        knee = self._knee
        log10 = math.log10
        max_gr = 0.0
        for i in range(n):
            sample = xs[i]
            mag = sample if sample >= 0.0 else -sample
            lvl = 20.0 * log10(mag + 1e-9)
            if lvl > level:
                level += (lvl - level) * att
            else:
                level += (lvl - level) * rel
            over = level - thr
            if over <= -knee_half:
                gr = 0.0
            elif over >= knee_half:
                gr = over * slope
            else:
                t = over + knee_half
                gr = slope * t * t / (2.0 * knee)
            if gr > max_gr:
                max_gr = gr
            if gr > 0.0:
                out[i] = sample * (10.0 ** ((makeup - gr) / 20.0))
            else:
                out[i] = sample * makeup
        self._level_db = level
        self.last_gr_db = max_gr
        return np.asarray(out, dtype=np.float32)


# --------------------------------------------------------------------------
# Master Limiter (look-ahead, стерео-связанный)
# --------------------------------------------------------------------------

class LookaheadLimiter:
    """Прозрачный ограничитель с задержкой 2 мс и плавным восстановлением.

    Алгоритм:
      * c[n] — требуемое усиление, чтобы пик не превысил ceiling;
      * q[n] — минимум c[n-L..n] (скользящее окно «заглядывает» в буфер
        задержки на L сэмплов);
      * a[n] — среднее q[n-L+1..n]: плавная атака ровно за L сэмплов до пика;
      * r[n] — восстановление с заданной release-постоянной (медленнее атаки).
    Выход y[n] = x[n-L] * r[n]. Гарантия: r[n] <= c[n-L], то есть |y| <=
    ceiling для любого входа (без «просвистов» между отсчётами).
    """

    def __init__(self, sr: int = 48000, ceiling: float = 0.944,
                 release_ms: float = 120.0, lookahead_ms: float = 2.0):
        self._sr = int(sr)
        self._ceiling = float(ceiling)
        self._release_ms = float(release_ms)
        self._lookahead_ms = float(lookahead_ms)
        self._channels = 2
        self._alloc()
        self.reset()

    def _alloc(self):
        sr = float(self._sr)
        self._L = max(1, int(round(sr * self._lookahead_ms / 1000.0)))
        rel_s = max(0.005, self._release_ms / 1000.0)
        self._rel = math.exp(-1.0 / (rel_s * sr))

    def configure(self, sr: int, ceiling: float | None = None,
                  release_ms: float | None = None):
        sr = int(sr)
        changed = False
        if ceiling is not None:
            ceiling = float(max(0.05, min(0.999, ceiling)))
            if abs(ceiling - self._ceiling) > 1e-6:
                self._ceiling = ceiling
        if release_ms is not None:
            release_ms = float(release_ms)
            if abs(release_ms - self._release_ms) > 1e-6:
                self._release_ms = release_ms
                changed = True
        if sr != self._sr:
            self._sr = sr
            changed = True
        if changed:
            self._alloc()
            self.reset()

    @property
    def latency_samples(self) -> int:
        return self._L

    def reset(self):
        L = self._L
        self._c_hist = np.ones(L, dtype=np.float64)
        self._q_hist = np.ones(max(0, L - 1), dtype=np.float64)
        self._r = 1.0
        self._delay = np.zeros((L, self._channels), dtype=np.float32)
        self.last_gr_db = 0.0

    def process(self, x: np.ndarray) -> np.ndarray:
        """x: (N,) или (N, C); возвращает массив той же формы (задержан на L)."""
        arr = np.asarray(x, dtype=np.float32)
        if arr.ndim == 1:
            arr = arr[:, None]
            squeeze = True
        else:
            squeeze = False
        n, ch = arr.shape
        if ch != self._channels:
            self._channels = ch
            self.reset()
        L = self._L
        if n == 0:
            return np.zeros((0, ch), dtype=np.float32)

        peaks = np.max(np.abs(arr), axis=1) if ch > 1 else np.abs(arr[:, 0])
        c = np.minimum(1.0, self._ceiling / np.maximum(peaks, EPS))

        ext_c = np.concatenate((self._c_hist, c))
        # окна длины L+1, заканчивающиеся на текущем сэмпле
        win_c = np.lib.stride_tricks.sliding_window_view(ext_c, L + 1)
        q = win_c.min(axis=1)

        ext_q = np.concatenate((self._q_hist, q))
        win_q = np.lib.stride_tricks.sliding_window_view(ext_q, L)
        a = win_q.mean(axis=1)

        rel = self._rel
        r = self._r
        one_minus_rel = 1.0 - rel
        g = [0.0] * n
        for i, ai in enumerate(a.tolist()):
            cand = rel * r + one_minus_rel * ai
            if ai < cand:
                r = ai
            else:
                r = cand
            g[i] = r
        self._r = r
        self._c_hist = ext_c[-L:].copy()
        if L > 1:
            self._q_hist = ext_q[-(L - 1):].copy()

        ext_x = np.concatenate((self._delay, arr), axis=0)
        g_arr = np.asarray(g, dtype=np.float32)
        y = ext_x[:n] * g_arr[:, None]
        self._delay = ext_x[-L:].copy()

        min_gain = float(g_arr.min())
        self.last_gr_db = -20.0 * math.log10(max(min_gain, 1e-6)) if min_gain < 1.0 else 0.0
        y = np.clip(y, -self._ceiling, self._ceiling).astype(np.float32, copy=False)
        if squeeze:
            return y[:, 0]
        return y


# --------------------------------------------------------------------------
# Встроенный спектральный шумоподавитель (fallback без RNNoise)
# --------------------------------------------------------------------------

class SpectralNoiseSuppressor:
    """Потоковый спектральный шумоподавитель (WOLA, sqrt-Hann, 50% перекрытие).

    Оценивает стационарный шум по минимумам сглаженного спектра и применяет
    ослабление по правилу Винера с «избыточным вычитанием». Хорошо убирает
    постоянный фон (вентилятор, гул, шипение), но не заменяет нейросетевой
    RNNoise для сложных шумов. Задержка — один кадр (512 сэмплов ≈ 10.7 мс).
    """

    FRAME = 512
    HOP = 256

    def __init__(self, strength: float = 60.0):
        n = np.arange(self.FRAME, dtype=np.float64)
        hann = 0.5 - 0.5 * np.cos(2.0 * np.pi * n / self.FRAME)
        self._window = np.sqrt(np.maximum(hann, 0.0)).astype(np.float32)
        self._strength = float(strength)
        self._update_params()
        self.reset()

    def _update_params(self):
        s = max(0.0, min(100.0, self._strength)) / 100.0
        self._floor_db = -(6.0 + 24.0 * s)
        self._floor_lin = db_to_lin(self._floor_db)
        self._beta = 1.2 + 2.0 * s
        self._bypass = s <= 0.001

    def configure(self, strength: float):
        strength = float(strength)
        if strength != self._strength:
            self._strength = strength
            self._update_params()

    @property
    def latency_samples(self) -> int:
        return self.FRAME

    def reset(self):
        self._in_buf = np.zeros(0, dtype=np.float32)
        self._ola = np.zeros(self.FRAME, dtype=np.float32)
        self._pending = np.zeros(self.FRAME, dtype=np.float32)
        self._smooth = None
        self._pmin = None
        self._frames_seen = 0
        self._gain_prev = np.ones(self.FRAME // 2 + 1, dtype=np.float32)
        self.last_gain = 1.0

    def process(self, x: np.ndarray) -> np.ndarray:
        x = np.asarray(x, dtype=np.float32)
        n = len(x)
        if n == 0:
            return np.zeros(0, dtype=np.float32)
        if self._bypass:
            return x
        frame_n = self.FRAME
        hop = self.HOP
        self._in_buf = np.concatenate((self._in_buf, x))
        produced = []
        window = self._window
        while len(self._in_buf) >= frame_n:
            frame = self._in_buf[:frame_n] * window
            spec = np.fft.rfft(frame)
            power = (spec.real * spec.real + spec.imag * spec.imag).astype(np.float64)
            # Первые ~130 мс спектр не подавляется: за это время трекер
            # набирает минимальный профиль фона, не искажая начало фразы.
            warmup = self._frames_seen < 24
            self._frames_seen += 1
            if self._smooth is None:
                self._smooth = power.copy()
                self._pmin = power.copy()
            else:
                self._smooth = 0.80 * self._smooth + 0.20 * power
                # Минимум «забывает» старое значение медленно (примерно ×1.15 за
                # секунду), чтобы стационарный тон или долгая речь не принимались
                # за шум слишком быстро.
                self._pmin = np.minimum(self._smooth, self._pmin * 1.0008)
            if warmup:
                gain_s = np.ones(self.FRAME // 2 + 1, dtype=np.float32)
                self._gain_prev = gain_s.copy()
                self.last_gain = 1.0
            else:
                noise = self._pmin * 2.0 + 1e-12
                post = power / noise
                gain = np.sqrt(np.maximum(self._floor_lin ** 2, 1.0 - self._beta / np.maximum(post, 1e-6)))
                gain = np.clip(gain, 0.0, 1.0).astype(np.float32)
                # Сглаживание по частоте [0.25, 0.5, 0.25].
                padded = np.concatenate((gain[:1], gain, gain[-1:]))
                gain_f = 0.25 * padded[:-2] + 0.5 * padded[1:-1] + 0.25 * padded[2:]
                # Сглаживание во времени (уменьшает «музыкальный» шум).
                gain_s = 0.45 * self._gain_prev + 0.55 * gain_f
                self._gain_prev = gain_s.astype(np.float32, copy=True)
                self.last_gain = float(gain_s.mean())
            out_frame = np.fft.irfft(spec * gain_s, frame_n).astype(np.float32) * window
            self._ola += out_frame
            produced.append(self._ola[:hop].copy())
            self._ola = np.concatenate((self._ola[hop:], np.zeros(hop, dtype=np.float32)))
            self._in_buf = self._in_buf[hop:]
        if produced:
            self._pending = np.concatenate([self._pending] + produced)
        # Отдаём ровно n сэмплов; в начале добавляются нули задержки.
        if len(self._pending) >= n:
            out = self._pending[:n]
            self._pending = self._pending[n:]
        else:
            out = np.concatenate((self._pending, np.zeros(n - len(self._pending), dtype=np.float32)))
            self._pending = np.zeros(0, dtype=np.float32)
        return out.astype(np.float32, copy=False)
