"""Схема настроек микшера LoudPad 1.2.0.

Все значения хранятся в pads.json в разделе "mixer". Загрузчик терпимо
относится к отсутствующим/битым полям: подставляет безопасные значения по
умолчанию и ограничивает диапазоны, чтобы старые и новые конфигурации
открывались без ручной правки.
"""

from __future__ import annotations

import copy
import math

# Полосы эквалайзера: (подпись, тип фильтра, частота Гц, добротность).
EQ_BANDS = (
    ("80 Гц", "lowshelf", 80.0, 0.707),
    ("250 Гц", "peaking", 250.0, 1.0),
    ("1.5 кГц", "peaking", 1500.0, 1.0),
    ("4 кГц", "peaking", 4000.0, 1.0),
    ("10 кГц", "highshelf", 10000.0, 0.707),
)

EQ_GAIN_MIN_DB = -12.0
EQ_GAIN_MAX_DB = 12.0

NS_ENGINES = ("rnnoise", "spectral")

# Пределы параметров (используются и в UI, и при нормализации конфигурации).
LIMITS = {
    "mic_volume": (0.0, 200.0),
    "master_volume": (0.0, 150.0),
    "monitor_volume": (0.0, 100.0),
    "ns_strength": (0.0, 100.0),
    "gate_threshold_db": (-80.0, -10.0),
    "gate_attack_ms": (0.5, 50.0),
    "gate_hold_ms": (0.0, 400.0),
    "gate_release_ms": (10.0, 500.0),
    "gate_range_db": (-80.0, 0.0),
    "comp_threshold_db": (-48.0, 0.0),
    "comp_ratio": (1.0, 20.0),
    "comp_attack_ms": (0.5, 100.0),
    "comp_release_ms": (10.0, 500.0),
    "comp_makeup_db": (-6.0, 18.0),
    "limiter_ceiling_db": (-6.0, -0.1),
    "limiter_release_ms": (20.0, 500.0),
}


def default_mixer_config() -> dict:
    """Настройки микшера по умолчанию (безопасные, без мониторинга)."""
    return {
        "enabled": True,
        "mic_device": None,
        "mic_volume": 100,
        "master_volume": 100,
        "monitor_enabled": False,
        "monitor_device": None,
        "monitor_volume": 80,
        "monitor_mode": "voice",
        "processing_enabled": True,
        "noise_suppression": {
            "enabled": True,
            "engine": "rnnoise",
            "strength": 60,
        },
        "noise_gate": {
            "enabled": True,
            "threshold_db": -50.0,
            "attack_ms": 5.0,
            "hold_ms": 80.0,
            "release_ms": 120.0,
            "range_db": -50.0,
        },
        "eq": {
            "enabled": False,
            "gains": [0.0, 0.0, 0.0, 0.0, 0.0],
        },
        "compressor": {
            "enabled": True,
            "threshold_db": -18.0,
            "ratio": 3.0,
            "attack_ms": 8.0,
            "release_ms": 120.0,
            "makeup_db": 0.0,
        },
        "limiter": {
            "enabled": True,
            "ceiling_db": -0.5,
            "release_ms": 120.0,
        },
        "auto_default_mic": True,
    }


def _as_bool(value, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("1", "true", "yes", "on", "да"):
            return True
        if low in ("0", "false", "no", "off", "нет"):
            return False
    return default


def _as_float(value, default: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return float(default)
    if not math.isfinite(number):
        return float(default)
    return number


def _clamped(value, default: float, limits: tuple[float, float]) -> float:
    low, high = limits
    return max(low, min(high, _as_float(value, default)))


def _as_round(value: float, digits: int = 2) -> float:
    return round(float(value), digits)


def _as_name(value) -> str | None:
    if isinstance(value, str):
        text = value.strip()
        if text:
            return text[:200]
    return None


def normalize_mixer_config(raw, *, default_auto: bool = True) -> dict:
    """Приводит сохранённый раздел "mixer" к полной безопасной схеме."""
    cfg = default_mixer_config()
    if not isinstance(raw, dict):
        cfg["auto_default_mic"] = bool(default_auto)
        return cfg

    cfg["enabled"] = _as_bool(raw.get("enabled"), cfg["enabled"])
    cfg["mic_device"] = _as_name(raw.get("mic_device"))
    cfg["mic_volume"] = _as_round(_clamped(raw.get("mic_volume"), 100.0, LIMITS["mic_volume"]), 1)
    cfg["master_volume"] = _as_round(_clamped(raw.get("master_volume"), 100.0, LIMITS["master_volume"]), 1)
    cfg["monitor_enabled"] = _as_bool(raw.get("monitor_enabled"), False)
    cfg["monitor_device"] = _as_name(raw.get("monitor_device"))
    cfg["monitor_volume"] = _as_round(_clamped(raw.get("monitor_volume"), 80.0, LIMITS["monitor_volume"]), 1)
    mode = raw.get("monitor_mode")
    cfg["monitor_mode"] = mode if mode in ("voice", "mix") else "voice"
    cfg["processing_enabled"] = _as_bool(raw.get("processing_enabled"), True)

    ns = raw.get("noise_suppression")
    if isinstance(ns, dict):
        cfg["noise_suppression"]["enabled"] = _as_bool(ns.get("enabled"), True)
        engine = ns.get("engine")
        cfg["noise_suppression"]["engine"] = engine if engine in NS_ENGINES else "rnnoise"
        cfg["noise_suppression"]["strength"] = _as_round(
            _clamped(ns.get("strength"), 60.0, LIMITS["ns_strength"]), 1
        )

    gate = raw.get("noise_gate")
    if isinstance(gate, dict):
        d = cfg["noise_gate"]
        d["enabled"] = _as_bool(gate.get("enabled"), d["enabled"])
        d["threshold_db"] = _as_round(_clamped(gate.get("threshold_db"), d["threshold_db"], LIMITS["gate_threshold_db"]), 1)
        d["attack_ms"] = _as_round(_clamped(gate.get("attack_ms"), d["attack_ms"], LIMITS["gate_attack_ms"]), 1)
        d["hold_ms"] = _as_round(_clamped(gate.get("hold_ms"), d["hold_ms"], LIMITS["gate_hold_ms"]), 1)
        d["release_ms"] = _as_round(_clamped(gate.get("release_ms"), d["release_ms"], LIMITS["gate_release_ms"]), 1)
        d["range_db"] = _as_round(_clamped(gate.get("range_db"), d["range_db"], LIMITS["gate_range_db"]), 1)

    eq = raw.get("eq")
    if isinstance(eq, dict):
        cfg["eq"]["enabled"] = _as_bool(eq.get("enabled"), False)
        gains = eq.get("gains")
        if isinstance(gains, (list, tuple)):
            out = []
            for i in range(len(EQ_BANDS)):
                base = cfg["eq"]["gains"][i]
                if i < len(gains):
                    base = _clamped(gains[i], base, (EQ_GAIN_MIN_DB, EQ_GAIN_MAX_DB))
                out.append(_as_round(base, 1))
            cfg["eq"]["gains"] = out

    comp = raw.get("compressor")
    if isinstance(comp, dict):
        d = cfg["compressor"]
        d["enabled"] = _as_bool(comp.get("enabled"), d["enabled"])
        d["threshold_db"] = _as_round(_clamped(comp.get("threshold_db"), d["threshold_db"], LIMITS["comp_threshold_db"]), 1)
        d["ratio"] = _as_round(_clamped(comp.get("ratio"), d["ratio"], LIMITS["comp_ratio"]), 1)
        d["attack_ms"] = _as_round(_clamped(comp.get("attack_ms"), d["attack_ms"], LIMITS["comp_attack_ms"]), 1)
        d["release_ms"] = _as_round(_clamped(comp.get("release_ms"), d["release_ms"], LIMITS["comp_release_ms"]), 1)
        d["makeup_db"] = _as_round(_clamped(comp.get("makeup_db"), d["makeup_db"], LIMITS["comp_makeup_db"]), 1)

    lim = raw.get("limiter")
    if isinstance(lim, dict):
        d = cfg["limiter"]
        # Лимитер — защита выхода, поэтому он всегда включён; поле оставлено
        # для совместимости схемы.
        d["enabled"] = True
        d["ceiling_db"] = _as_round(_clamped(lim.get("ceiling_db"), d["ceiling_db"], LIMITS["limiter_ceiling_db"]), 2)
        d["release_ms"] = _as_round(_clamped(lim.get("release_ms"), d["release_ms"], LIMITS["limiter_release_ms"]), 1)

    cfg["auto_default_mic"] = _as_bool(raw.get("auto_default_mic"), bool(default_auto))
    return cfg


def build_engine_params(mixer_cfg: dict, sound_gain: float = 0.9) -> dict:
    """Преобразует настройки микшера (проценты/dB) в параметры аудиодвижка.

    sound_gain — громкость звуковой панели (0..1) из основного ползунка.
    Master применяется уже внутри ядра микшера к сумме голоса и звуков.
    """
    cfg = normalize_mixer_config(mixer_cfg)
    lim = cfg["limiter"]
    ceiling = 10.0 ** (float(lim["ceiling_db"]) / 20.0)
    return {
        "active": bool(cfg["enabled"]),
        "mic_volume": float(cfg["mic_volume"]) / 100.0,
        "sound_gain": float(max(0.0, min(1.0, sound_gain))),
        "master_volume": float(cfg["master_volume"]) / 100.0,
        "limiter_enabled": True,
        "limiter_ceiling": float(max(0.05, min(0.999, ceiling))),
        "limiter_release_ms": float(lim["release_ms"]),
        "monitor_mode": cfg["monitor_mode"],
        "monitor_volume": float(cfg["monitor_volume"]) / 100.0,
        "processing": copy.deepcopy({
            "processing_enabled": cfg["processing_enabled"],
            "noise_suppression": cfg["noise_suppression"],
            "noise_gate": cfg["noise_gate"],
            "eq": cfg["eq"],
            "compressor": cfg["compressor"],
        }),
    }
