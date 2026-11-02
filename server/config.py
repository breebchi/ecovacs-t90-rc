"""Gateway-wide settings, independent of any robot brand.

Brand-specific credentials and tuning live inside the brand package (for Ecovacs, see
`server/brands/ecovacs/config.py`). This dataclass holds only policy every robot needs:
which brand to load, whether to simulate, the dead-man timeout, the pulse-gap override and
where decoded floorplans are cached.

Environment lookup for every field: the `ROBOT_*` variable wins, then the legacy
`ECOVACS_*` name (so existing `.env` files and `start.sh` keep working), then the default.

`ROBOT_PROFILE` and `ROBOT_DEVICE` are the brand-neutral way to say "force this model
generation" / "pick this physical robot". A brand still honours its own historical names
(`ECOVACS_PROFILE`, `ECOVACS_DEVICE`) as aliases, and its model catalogue validates the id.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _text(primary: str, legacy: str | None, default: str) -> str:
    value = os.environ.get(primary)
    if value in (None, ""):
        value = os.environ.get(legacy) if legacy else None
    return default if value in (None, "") else value


def _number(primary: str, legacy: str | None, default: float) -> float:
    raw = _text(primary, legacy, "")
    if raw == "":
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _flag(primary: str, legacy: str | None, default: bool) -> bool:
    raw = _text(primary, legacy, "").strip().lower()
    if raw == "":
        return default
    return raw in {"1", "true", "yes", "on"}


def _milliseconds(primary: str, legacy: str | None, default_ms: float) -> float:
    return _number(primary, legacy, default_ms) / 1000.0


def _optional_milliseconds(primary: str, legacy: str | None) -> float | None:
    raw = _text(primary, legacy, "")
    if raw == "":
        return None
    try:
        return float(raw) / 1000.0
    except ValueError:
        return None


@dataclass(frozen=True)
class Settings:
    """Policy shared by every robot brand. Per-brand tunables do not belong here."""

    brand: str = field(
        default_factory=lambda: _text("ROBOT_BRAND", "ECOVACS_BRAND", "ecovacs").strip().lower()
    )
    #: Force one model profile id (the brand's ModelCatalog resolves it). Empty = detect.
    profile: str = field(default_factory=lambda: os.environ.get("ROBOT_PROFILE", "").strip())
    #: Select one robot when the account has several (brand-specific match rules apply).
    device: str | None = field(
        default_factory=lambda: os.environ.get("ROBOT_DEVICE") or None
    )
    simulate: bool = field(
        default_factory=lambda: _flag("ROBOT_SIMULATE", "ECOVACS_SIMULATE", False)
    )
    # Safety policy: how long the driver may go quiet while moving before we stop the robot.
    watchdog_s: float = field(
        default_factory=lambda: _milliseconds("ROBOT_WATCHDOG_MS", "ECOVACS_WATCHDOG_MS", 1500.0)
    )
    # Only reported in state.limits; the hub has no reason to enforce it yet.
    min_move_interval_s: float = field(
        default_factory=lambda: _milliseconds(
            "ROBOT_MIN_MOVE_INTERVAL_MS", "ECOVACS_MIN_MOVE_INTERVAL_MS", 250.0
        )
    )
    # None means "use the brand motion capability"; an explicit value overrides it.
    pulse_gap_s: float | None = field(
        default_factory=lambda: _optional_milliseconds(
            "ROBOT_PULSE_GAP_MS", "ECOVACS_PULSE_GAP_MS"
        )
    )
    map_cache_dir: Path = field(
        default_factory=lambda: Path(
            _text("ROBOT_MAP_CACHE_DIR", "ECOVACS_MAP_CACHE_DIR", ".cache/maps")
        )
    )

    def effective_pulse_gap_s(self, fallback: float) -> float:
        """The configured pulse gap, or the brand capability default when unset."""
        return fallback if self.pulse_gap_s is None else self.pulse_gap_s

