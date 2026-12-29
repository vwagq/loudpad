"""Адаптивный кольцевой буфер между двумя аудиопотоками.

Используется дважды:
  * микрофон (вход) → основной выход: компенсирует разницу частот
    дискретизации и дрейф кварцев независимых устройств;
  * основной выход → мониторинг: то же самое для потока в наушники.

Идея: писатель кладёт сэмплы в кольцо (своя частота), читатель выбирает
нужное количество сэмплов через дробную позицию с линейной интерполяцией.
Заполнение буфера удерживается около целевого (target_ms): если оно выше,
читатель чуть ускоряется, если ниже — чуть замедляется (не более ±0.4 %,
на слух незаметно). При переполнении отбрасываются самые старые непрочитанные
сэмплы, при нехватке — блок добирается повтором последнего сэмпла и буфер
перевзводится (короткий underrun вместо щелчка/заикания). Все счётчики
ведутся без логирования в аудиоколбэке.
"""

from __future__ import annotations

import math
import threading

import numpy as np


class AdaptiveRing:
    def __init__(self, producer_rate: float, channels: int = 1,
                 capacity_sec: float = 0.6, target_ms: float = 30.0,
                 max_correction: float = 0.02):
        self.producer_rate = float(producer_rate)
        self.channels = int(channels)
        self.target_ms = float(target_ms)
        self.cap = max(256, int(self.producer_rate * capacity_sec))
        self._buf = np.zeros((self.cap, self.channels), dtype=np.float32)
        self._lock = threading.Lock()
        self._written = 0
        self._read_pos = 0.0
        self._primed = False
        self._target = max(64.0, self.producer_rate * self.target_ms / 1000.0)
        self._max_correction = float(max_correction)
        self.underruns = 0
        self.overflows = 0
        self.dropped_samples = 0
        self.total_written = 0
        self.total_read = 0

    # ---- писатель (аудиопоток-источник) ----
    def write(self, samples: np.ndarray):
        arr = np.asarray(samples, dtype=np.float32)
        if arr.ndim == 1:
            if self.channels != 1:
                arr = arr[:, None]
        elif arr.ndim == 2 and self.channels == 1:
            arr = arr[:, 0]
        if arr.ndim == 1:
            arr = arr[:, None]
        n = int(arr.shape[0])
        if n == 0:
            return
        cap = self.cap
        with self._lock:
            if n > cap:
                # Экстремальный блок: сохраняем только последние cap сэмплов.
                self.overflows += 1
                self.dropped_samples += n - cap
                arr = arr[-cap:]
                n = cap
            start = self._written
            free = cap - (start - int(self._read_pos))
            if n > free:
                drop = n - free
                new_pos = float(start + drop)
                if new_pos > self._read_pos:
                    self._read_pos = new_pos
                self.overflows += 1
                self.dropped_samples += drop
            pos = start % cap
            first = min(n, cap - pos)
            self._buf[pos:pos + first] = arr[:first]
            if n > first:
                self._buf[0:n - first] = arr[first:]
            self._written = start + n
            self.total_written += n
            # Страховка: читатель не может отставать больше ёмкости.
            if self._written - self._read_pos > cap:
                self._read_pos = float(self._written - cap)

    # ---- читатель (аудиопоток-потребитель) ----
    def read(self, frames: int, consumer_rate: float) -> np.ndarray:
        frames = int(frames)
        ch = self.channels
        if frames <= 0:
            return np.zeros((0,) if ch == 1 else (0, ch), dtype=np.float32)
        zeros = np.zeros((frames, ch), dtype=np.float32)
        with self._lock:
            written = self._written
            rpos = self._read_pos
            fill = written - rpos
            if not self._primed:
                if fill < self._target:
                    return zeros[:, 0] if ch == 1 else zeros
                self._primed = True
            target = self._target
            corr = 1.0 + max(-self._max_correction, min(
                self._max_correction, ((fill - target) / target) * 0.02
            ))
            step = (self.producer_rate / float(consumer_rate)) * corr
            pos = rpos + step * np.arange(frames, dtype=np.float64)
            i0 = np.floor(pos).astype(np.int64)
            need = int(i0[-1]) + 1
            if need > written - 1:
                # Недостаточно данных: отдаём валидную часть и ждём перевзвода.
                self.underruns += 1
                valid = int(np.searchsorted(pos, written - 1, side="left"))
                out = zeros
                if valid > 0:
                    vpos = pos[:valid]
                    vi0 = i0[:valid]
                    vfrac = (vpos - vi0).astype(np.float32).reshape(-1, 1)
                    cap = self.cap
                    out[:valid] = (
                        self._buf[vi0 % cap] * (1.0 - vfrac)
                        + self._buf[(vi0 + 1) % cap] * vfrac
                    )
                    out[valid:] = out[valid - 1]
                    self._read_pos = float(vpos[-1] + step)
                    self.total_read += valid
                else:
                    self._read_pos = float(written)
                self._primed = False
                return out[:, 0] if ch == 1 else out
            cap = self.cap
            frac = (pos - i0).astype(np.float32).reshape(-1, 1)
            out = (
                self._buf[i0 % cap] * (1.0 - frac)
                + self._buf[(i0 + 1) % cap] * frac
            ).astype(np.float32, copy=False)
            self._read_pos = float(pos[-1] + step)
            self.total_read += frames
            return out[:, 0] if ch == 1 else out

    # ---- диагностика ----
    def fill_ms(self) -> float:
        with self._lock:
            return max(0.0, self._written - self._read_pos) / self.producer_rate * 1000.0

    def stats(self) -> dict:
        with self._lock:
            fill_ms = max(0.0, self._written - self._read_pos) / self.producer_rate * 1000.0
            return {
                "underruns": int(self.underruns),
                "overflows": int(self.overflows),
                "dropped_samples": int(self.dropped_samples),
                "fill_ms": round(fill_ms, 2),
                "primed": bool(self._primed),
            }

    def reset(self):
        with self._lock:
            self._buf.fill(0.0)
            self._written = 0
            self._read_pos = 0.0
            self._primed = False
            self.underruns = 0
            self.overflows = 0
            self.dropped_samples = 0
            self.total_written = 0
            self.total_read = 0


def floor_div(a: float, b: int) -> int:
    return int(math.floor(a / float(b)))
