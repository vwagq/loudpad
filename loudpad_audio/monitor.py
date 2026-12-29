"""Опциональный мониторинг (обработанный голос или итоговый микс) в наушники.

Поток мониторинга читает данные из AdaptiveRing, которую наполняет основной
аудиоколбэк. Устройство мониторинга выбирает пользователь; интерфейс не даёт
выбрать основной выход/виртуальный кабель, чтобы не создавать петлю.
"""

from __future__ import annotations

import threading

import numpy as np
import sounddevice as sd


class MonitorOutput:
    def __init__(self, ring, device_index: int, rate: int, on_event=None):
        self._ring = ring
        self._device_index = int(device_index)
        self._rate = int(rate)
        self._on_event = on_event
        self._stream = None
        self._lock = threading.Lock()
        self._stopping = False
        self.channels = 2
        self.active = False
        self.error = ""
        self.xruns = 0
        self.latency_ms = 0.0
        self.device_name = ""

    def start(self) -> bool:
        self.stop()
        self.error = ""
        try:
            info = sd.query_devices(self._device_index)
        except Exception as exc:
            self.error = f"устройство мониторинга не найдено ({exc})"
            return False
        self.device_name = str(info.get("name", "")).strip()
        try:
            max_out = int(info.get("max_output_channels", 0) or 0)
        except Exception:
            max_out = 0
        if max_out <= 0:
            self.error = "у выбранного устройства мониторинга нет выхода"
            return False
        self.channels = 2 if max_out >= 2 else 1
        last_exc = None
        for latency in ("low", None):
            stream = None
            kwargs = dict(
                samplerate=self._rate, channels=self.channels, dtype="float32",
                device=self._device_index, callback=self._callback,
                finished_callback=self._finished, blocksize=0,
            )
            if latency is not None:
                kwargs["latency"] = latency
            try:
                stream = sd.OutputStream(**kwargs)
                self._stopping = False
                self._stream = stream
                stream.start()
            except Exception as exc:
                last_exc = exc
                self._stream = None
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        pass
                continue
            lat = getattr(stream, "latency", 0.0)
            try:
                if isinstance(lat, (tuple, list)):
                    lat = lat[0]
                self.latency_ms = float(lat) * 1000.0
            except Exception:
                self.latency_ms = 0.0
            self.active = True
            self.error = ""
            return True
        self.error = str(last_exc) if last_exc else "не удалось открыть устройство мониторинга"
        return False

    def stop(self):
        with self._lock:
            stream, self._stream = self._stream, None
            self._stopping = True
            self._ring = None
        if stream is not None:
            try:
                stream.stop()
            except Exception:
                pass
            try:
                stream.close()
            except Exception:
                pass
        self._stopping = False
        self.active = False

    def _finished(self):
        if self._stopping:
            return
        with self._lock:
            if self._stream is None:
                return
            self._stream = None
        self.active = False
        self.error = "поток мониторинга неожиданно остановился — устройство отключено"
        cb = self._on_event
        if cb is not None:
            try:
                cb("error", self.error)
            except Exception:
                pass

    def _callback(self, outdata, frames, time_info, status):
        try:
            if status:
                self.xruns += 1
            ring = self._ring
            if ring is None:
                outdata.fill(0)
                return
            data = ring.read(frames, self._rate)
            if self.channels == 1:
                outdata[:, 0] = np.clip(data.mean(axis=1), -0.98, 0.98)
            else:
                np.clip(data, -0.98, 0.98, out=outdata)
        except Exception:
            try:
                outdata.fill(0)
            except Exception:
                pass
