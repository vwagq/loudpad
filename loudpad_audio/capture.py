"""Захват физического микрофона (гарнитуры) через sounddevice/PortAudio.

Поток открывается в моно (или стерео с усреднением, если драйвер не отдаёт
моно), предпочтительно на 48 кГц (нужно для RNNoise), с откатом на частоту
устройства по умолчанию. В колбэке выполняется только обработка голоса и
запись в кольцевой буфер: никаких блокировок, файлов и GUI-вызовов.
"""

from __future__ import annotations

import math
import threading

import numpy as np
import sounddevice as sd


def _peak_db(x: np.ndarray) -> float:
    if x is None or len(x) == 0:
        return -120.0
    peak = float(np.max(np.abs(x)))
    if peak <= 1e-6:
        return -120.0
    return 20.0 * math.log10(peak)


class MicCapture:
    def __init__(self, voice_chain, on_event=None):
        self._chain = voice_chain
        self._on_event = on_event
        self._stream = None
        self._ring = None
        self._lock = threading.Lock()
        self._stopping = False

        self.state = "stopped"          # stopped | running | error
        self.error = ""
        self.device_index = None
        self.device_name = ""
        self.rate = 48000
        self.channels = 1
        self.latency_ms = 0.0

        self.input_peak_db = -120.0
        self.output_peak_db = -120.0
        self.xruns = 0
        self.callbacks = 0
        self.process_errors = 0
        self.last_error = ""
        self.vad = 0.0
        self.gate_open = False
        self.gate_atten_db = 0.0
        self.compressor_gr_db = 0.0
        self.ns_engine = "off"

    # ---- управление ----
    @property
    def ring(self):
        return self._ring

    def start(self, device_index: int, ring=None, make_ring=None) -> bool:
        """Открывает поток. Возвращает True/False; текст ошибки — в self.error.

        ring — готовое кольцо; make_ring(rate) — фабрика, создающая кольцо под
        фактическую частоту захвата (она становится известна до старта потока).
        """
        self.stop()
        self._ring = ring
        self.device_index = int(device_index)
        self.error = ""
        self.last_error = ""
        try:
            info = sd.query_devices(self.device_index)
        except Exception as exc:
            self.state = "error"
            self.error = f"устройство не найдено ({exc})"
            self._ring = None
            return False
        self.device_name = str(info.get("name", "")).strip()
        try:
            max_in = int(info.get("max_input_channels", 0) or 0)
        except Exception:
            max_in = 0
        if max_in <= 0:
            self.state = "error"
            self.error = "у выбранного устройства нет входа"
            self._ring = None
            return False
        default_sr = int(round(float(info.get("default_samplerate") or 48000)))
        rates = []
        for r in (48000, default_sr):
            if 8000 <= r <= 192000 and r not in rates:
                rates.append(r)
        if not rates:
            rates = [48000]
        chans = [1]
        if max_in >= 2:
            chans.append(2)

        last_exc = None
        for rate in rates:
            for ch in chans:
                for latency in ("low", None):
                    stream = None
                    kwargs = dict(
                        samplerate=rate, channels=ch, dtype="float32",
                        device=self.device_index, callback=self._callback,
                        finished_callback=self._finished, blocksize=0,
                    )
                    if latency is not None:
                        kwargs["latency"] = latency
                    try:
                        stream = sd.InputStream(**kwargs)
                        self._stopping = False
                        if self._ring is None and make_ring is not None:
                            self._ring = make_ring(int(rate))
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
                    self.rate = int(rate)
                    self.channels = int(ch)
                    lat = getattr(stream, "latency", 0.0)
                    try:
                        if isinstance(lat, (tuple, list)):
                            lat = lat[0]
                        self.latency_ms = float(lat) * 1000.0
                    except Exception:
                        self.latency_ms = 0.0
                    self.state = "running"
                    self.error = ""
                    return True
        if self._stream is not None:
            try:
                self._stream.close()
            except Exception:
                pass
            self._stream = None
        self.state = "error"
        self.error = str(last_exc) if last_exc else "не удалось открыть микрофон"
        self._ring = None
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
        self.state = "stopped"
        self._stopping = False
        self.input_peak_db = -120.0
        self.output_peak_db = -120.0
        self.gate_open = False
        self.vad = 0.0
        self.compressor_gr_db = 0.0
        self.ns_engine = "off"

    @property
    def is_running(self) -> bool:
        stream = self._stream
        return stream is not None and bool(getattr(stream, "active", False))

    # ---- колбэки PortAudio ----
    def _finished(self):
        # Вызывается PortAudio, если поток завершился сам (например, устройство
        # выдернули). Намеренная остановка помечена флагом _stopping.
        if self._stopping:
            return
        with self._lock:
            stream = self._stream
            if stream is None:
                return
            self._stream = None
        self.state = "error"
        self.error = "поток микрофона неожиданно остановился — устройство отключено или занято"
        cb = self._on_event
        if cb is not None:
            try:
                cb("error", self.error)
            except Exception:
                pass

    def _callback(self, indata, frames, time_info, status):
        try:
            if status:
                self.xruns += 1
            arr = indata
            if arr.ndim == 2:
                mono = arr[:, 0] if arr.shape[1] == 1 else arr.mean(axis=1)
            else:
                mono = arr
            mono = np.asarray(mono, dtype=np.float32)
            self.input_peak_db = _peak_db(mono)
            try:
                processed, info = self._chain.process(mono, self.rate)
            except Exception as exc:
                self.process_errors += 1
                self.last_error = f"{exc.__class__.__name__}: {exc}"
                processed = mono
                info = {"vad": 0.0, "gate_open": False, "gate_atten_db": 0.0,
                        "compressor_gr_db": 0.0, "ns_engine": "off"}
            self.output_peak_db = _peak_db(processed)
            self.vad = float(info.get("vad", 0.0))
            self.gate_open = bool(info.get("gate_open", False))
            self.gate_atten_db = float(info.get("gate_atten_db", 0.0))
            self.compressor_gr_db = float(info.get("compressor_gr_db", 0.0))
            self.ns_engine = str(info.get("ns_engine", "off"))
            ring = self._ring
            if ring is not None:
                ring.write(processed)
            self.callbacks += 1
        except Exception as exc:  # последний рубеж: колбэк не должен бросать
            self.process_errors += 1
            self.last_error = f"{exc.__class__.__name__}: {exc}"

    # ---- снимок состояния ----
    def snapshot(self) -> dict:
        return {
            "state": self.state,
            "error": self.error or self.last_error,
            "device_index": self.device_index,
            "device_name": self.device_name,
            "rate": self.rate,
            "channels": self.channels,
            "latency_ms": self.latency_ms,
            "input_peak_db": self.input_peak_db,
            "output_peak_db": self.output_peak_db,
            "xruns": self.xruns,
            "callbacks": self.callbacks,
            "process_errors": self.process_errors,
            "vad": self.vad,
            "gate_open": self.gate_open,
            "gate_atten_db": self.gate_atten_db,
            "compressor_gr_db": self.compressor_gr_db,
            "ns_engine": self.ns_engine,
        }
