"""Аудиоподсистема LoudPad 1.2.0: микшер, обработка голоса, устройство Windows.

Пакет не зависит от PyQt6 и от loudpad.py — его можно использовать и тестировать
отдельно. Внутри:
    config.py         — схема настроек микшера и значения по умолчанию;
    dsp.py            — Noise Gate, эквалайзер, компрессор, лимитер, шумоподавитель;
    rnnoise.py        — обёртка над нативной библиотекой RNNoise (rnnoise.dll);
    voice.py          — цепочка обработки голоса (NS → Gate → EQ → Compressor);
    buffers.py        — адаптивный кольцевой буфер (дрейф, underrun/overflow);
    capture.py        — захват физического микрофона;
    monitor.py        — опциональный мониторинг в наушники;
    mixer.py          — ядро микширования голоса и звуков + Master Limiter;
    device_manager.py — управление устройствами записи Windows по умолчанию.
"""

from .config import (
    EQ_BANDS,
    build_engine_params,
    default_mixer_config,
    normalize_mixer_config,
)

__all__ = [
    "EQ_BANDS",
    "build_engine_params",
    "default_mixer_config",
    "normalize_mixer_config",
]
