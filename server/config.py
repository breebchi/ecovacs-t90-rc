"""Brand-neutral gateway policy. Vendor credentials live in the brand package."""
from __future__ import annotations

import math
import os
from dataclasses import dataclass, field
from pathlib import Path


def _text(name: str, default: str = "") -> str:
    return os.environ.get(name) or default


def _number(name: str, default: float) -> float:
    return float(_text(name, str(default)))


def _flag(name: str, default: bool = False) -> bool:
    value = _text(name, str(default)).lower()
    if value not in {"true", "false", "1", "0", "yes", "no", "on", "off"}:
        raise ValueError(f"{name} must be a boolean")
    return value in {"true", "1", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    brand: str = field(default_factory=lambda: _text("ROBOT_BRAND", "ecovacs").strip().lower())
    profile: str = field(default_factory=lambda: _text("ROBOT_PROFILE").strip())
    device: str | None = field(default_factory=lambda: _text("ROBOT_DEVICE") or None)
    simulate: bool = field(default_factory=lambda: _flag("ROBOT_SIMULATE"))
    watchdog_s: float = field(default_factory=lambda: _number("ROBOT_WATCHDOG_MS", 1500) / 1000)
    min_move_interval_s: float = field(default_factory=lambda: _number("ROBOT_MIN_MOVE_INTERVAL_MS", 250) / 1000)
    pulse_gap_s: float | None = field(default_factory=lambda: float(os.environ["ROBOT_PULSE_GAP_MS"]) / 1000 if os.environ.get("ROBOT_PULSE_GAP_MS") else None)
    map_cache_dir: Path = field(default_factory=lambda: Path(_text("ROBOT_MAP_CACHE_DIR", ".cache/maps")))
    read_only: bool = field(default_factory=lambda: _flag("ROBOT_READ_ONLY"))
    allow_unverified: bool = field(default_factory=lambda: _flag("ROBOT_ALLOW_UNVERIFIED"))
    allow_raw: bool = field(default_factory=lambda: _flag("ROBOT_ALLOW_RAW"))
    freshness_s: float = 10.0

    def __post_init__(self) -> None:
        for name in ("watchdog_s", "freshness_s", "min_move_interval_s", "pulse_gap_s"):
            value = getattr(self, name)
            if value is not None and (not math.isfinite(value) or value < 0 or (name in {"watchdog_s", "freshness_s"} and value == 0)):
                raise ValueError(f"{name} must be finite and {'positive' if name in {'watchdog_s', 'freshness_s'} else 'nonnegative'}")

    def effective_pulse_gap_s(self, fallback: float) -> float:
        return fallback if self.pulse_gap_s is None else self.pulse_gap_s
