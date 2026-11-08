"""What a robot can do, expressed once for every brand.

A capability set is *data*, not behaviour. The hub validates requests against it, and the
browser uses it to decide which controls to offer. A brand builds one from its model
profile (Ecovacs: `server/brands/ecovacs/models.py`); nothing here knows about any vendor
wire format.

The canonical names below are the vocabulary of the HTTP/WebSocket API and of
`server.activity`. They stay stable even when a brand translates them at its boundary:
older Ecovacs models send `SpinLeft` where this firmware sends `turnLeft`, and a future
brand may call the work modes anything it likes - the hub only sees the canonical name.

Add a new capability field only when at least two brands could reasonably disagree about
it. Everything else belongs in a brand profile.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

from .commands import UnsupportedCommand

#: Every drive act the API may ask for, regardless of brand.
CANONICAL_DRIVE_ACTS: tuple[str, ...] = (
    "forward",
    "backward",
    "turnLeft",
    "turnRight",
    "turnAround",
    "stop",
)

#: Work modes the API and UI speak; a brand maps them onto its own wire values.
CANONICAL_WORK_MODES: tuple[str, ...] = (
    "vacuum",
    "mop",
    "vacuumAndMop",
    "mopAfterVacuum",
)

#: Cleaning entry points the API exposes.
CANONICAL_CLEAN_TYPES: tuple[str, ...] = ("auto", "spot", "rooms")

#: "pulse" = a command is a self-terminating hop (the T90); "continuous" = it runs until stopped.
MOTION_STYLES: tuple[str, ...] = ("pulse", "continuous")

#: How a requested angle is achieved: hold a bare turn then stop, send an exact angle, or not at all.
TURN_STYLES: tuple[str, ...] = ("hold", "instant", "none")

MAP_UNITS: tuple[str, ...] = ("mm", "cm", "m", "px")


def _check_subset(values: frozenset[str], allowed: tuple[str, ...], what: str) -> None:
    unknown = values - frozenset(allowed)
    if unknown:
        raise ValueError(f"unknown {what}: {sorted(unknown)} (allowed: {list(allowed)})")


@dataclass(frozen=True)
class MotionCapabilities:
    """How the robot moves, and how the gateway has to drive it.

    `style == "pulse"` means one command is a discrete, self-terminating hop, so repeating
    it needs a gap longer than the hop (`pulse_gap_s`). `"continuous"` means a command runs
    until `stop`; the hub still re-sends it for multi-pulse requests, so a brand using
    continuous motion should declare `pulse_gap_s = 0` and let the watchdog and stop do the
    work.

    Turns are expressed as an angle, but the *mechanism* differs: `"hold"` sends a bare turn
    and interrupts it after `degrees / turn_rate_deg_s`; `"instant"` sends a command that
    already carries the angle (hold is zero); `"none"` removes the capability.
    """

    acts: frozenset[str] = field(default_factory=frozenset)
    style: str = "pulse"
    pulse_gap_s: float = 0.0
    min_interval_s: float = 0.0
    turn_style: str = "none"
    turn_rate_deg_s: float | None = None
    turn_steps_deg: tuple[float, ...] = ()
    turn_min_hold_s: float = 0.0
    turn_max_degrees: float = 360.0

    def __post_init__(self) -> None:
        calibration = (self.pulse_gap_s, self.min_interval_s, self.turn_min_hold_s,
                       self.turn_max_degrees, *self.turn_steps_deg)
        if self.turn_rate_deg_s is not None:
            calibration += (self.turn_rate_deg_s,)
        if not all(math.isfinite(value) for value in calibration):
            raise ValueError("motion calibration must be finite")
        _check_subset(self.acts, CANONICAL_DRIVE_ACTS, "drive acts")
        if self.style not in MOTION_STYLES:
            raise ValueError(f"unknown motion style {self.style!r}")
        if self.turn_style not in TURN_STYLES:
            raise ValueError(f"unknown turn style {self.turn_style!r}")
        if self.pulse_gap_s < 0 or self.min_interval_s < 0:
            raise ValueError("motion timings must not be negative")
        if self.turn_style == "hold" and not (self.turn_rate_deg_s and self.turn_rate_deg_s > 0):
            raise ValueError("a hold turn needs a positive turn_rate_deg_s")
        if self.turn_min_hold_s < 0 or self.turn_max_degrees <= 0:
            raise ValueError("turn limits must be positive")
        if any(step <= 0 for step in self.turn_steps_deg):
            raise ValueError("turn steps must be positive angles")

    def supports(self, act: str) -> bool:
        return act in self.acts

    def turn_hold_s(self, degrees: float) -> float:
        """How long to hold a turn command to rotate approximately `degrees`.

        Clamped rather than validated, exactly like the original measured model: a 0 degree
        request becomes the minimum hold (a nudge) and anything beyond `turn_max_degrees`
        becomes one full revolution.
        """
        if not math.isfinite(degrees):
            raise ValueError("turn angle must be finite")
        if self.turn_style == "instant":
            return 0.0
        if self.turn_style == "none" or not self.turn_rate_deg_s:
            raise UnsupportedCommand("this robot cannot turn by a given angle")
        magnitude = min(abs(float(degrees)), float(self.turn_max_degrees))
        return max(float(self.turn_min_hold_s), magnitude / float(self.turn_rate_deg_s))

    def as_dict(self) -> dict[str, Any]:
        return {
            "acts": sorted(self.acts),
            "style": self.style,
            "pulse_gap_ms": int(round(self.pulse_gap_s * 1000)),
            "min_interval_ms": int(round(self.min_interval_s * 1000)),
            "turn": {
                "style": self.turn_style,
                "rate_deg_s": self.turn_rate_deg_s,
                "steps_deg": list(self.turn_steps_deg),
            },
        }


@dataclass(frozen=True)
class CleaningCapabilities:
    """Which cleaning entry points exist, and in which work modes."""

    work_modes: frozenset[str] = field(default_factory=frozenset)
    clean_types: frozenset[str] = field(default_factory=frozenset)
    room_count_max: int = 1

    def __post_init__(self) -> None:
        _check_subset(self.work_modes, CANONICAL_WORK_MODES, "work modes")
        _check_subset(self.clean_types, CANONICAL_CLEAN_TYPES, "clean types")
        if self.room_count_max < 1:
            raise ValueError("room_count_max must be at least 1")

    def supports_work_mode(self, mode: str) -> bool:
        return mode in self.work_modes

    def supports_clean_type(self, clean_type: str) -> bool:
        return clean_type in self.clean_types

    def as_dict(self) -> dict[str, Any]:
        return {
            "work_modes": [mode for mode in CANONICAL_WORK_MODES if mode in self.work_modes],
            "clean_types": [kind for kind in CANONICAL_CLEAN_TYPES if kind in self.clean_types],
            "room_count_max": self.room_count_max,
        }


@dataclass(frozen=True)
class StationCapabilities:
    """Whether a charging station exists that the robot can be sent back to."""

    available: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {"available": self.available}


@dataclass(frozen=True)
class MapCapabilities:
    """Floorplan support; adapters normalize all coordinates to millimetres."""

    available: bool = False
    units: str = "mm"
    rooms: bool = False

    def __post_init__(self) -> None:
        if self.units != "mm":
            raise ValueError("canonical map coordinates must use millimetres")

    def as_dict(self) -> dict[str, Any]:
        return {"available": self.available, "units": self.units, "rooms": self.rooms}


@dataclass(frozen=True)
class AutomationCapabilities:
    """Which read-only automation/observation features the robot can answer.

    All three are *reads*: saved plans (`getQuickCommand`), schedules (`getSched_V2`) and a
    clean trace (`getMapTrace`). A brand that cannot answer them declares them absent; the hub
    then says "not supported by this robot" instead of polling, and the UI hides the panels.
    """

    schedules: bool = False
    plans: bool = False
    trace: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "schedules": self.schedules,
            "plans": self.plans,
            "trace": self.trace,
        }


@dataclass(frozen=True)
class RobotCapabilities:
    """The full capability set of one connected robot."""

    motion: MotionCapabilities = field(default_factory=MotionCapabilities)
    cleaning: CleaningCapabilities = field(default_factory=CleaningCapabilities)
    station: StationCapabilities = field(default_factory=StationCapabilities)
    map: MapCapabilities = field(default_factory=MapCapabilities)
    automation: AutomationCapabilities = field(default_factory=AutomationCapabilities)
    pose: bool = False
    point_cleaning: bool = False
    point_navigation: bool = False
    stop_motion: bool = False
    stop_cleaning_effect: str = "none"
    raw_commands: bool = False

    def __post_init__(self) -> None:
        if self.stop_cleaning_effect not in {"none", "hold", "return", "unknown"}:
            raise ValueError("invalid cleaning stop effect")
        if (self.point_cleaning or self.point_navigation) and not self.map.available:
            raise ValueError("point operations require a map")

    def supports_drive(self, act: str) -> bool:
        return self.motion.supports(act)

    def supports_work_mode(self, mode: str) -> bool:
        return self.cleaning.supports_work_mode(mode)

    def supports_clean_type(self, clean_type: str) -> bool:
        return self.cleaning.supports_clean_type(clean_type)

    def as_dict(self) -> dict[str, Any]:
        """The `state.capabilities` payload the UI and API clients read."""
        return {
            "drive": self.motion.as_dict(),
            "cleaning": self.cleaning.as_dict(),
            "station": self.station.as_dict(),
            "map": self.map.as_dict(),
            "automation": self.automation.as_dict(),
            "pose": self.pose,
            "point_cleaning": self.point_cleaning,
            "point_navigation": self.point_navigation,
            "stop_motion": self.stop_motion,
            "stop_cleaning_effect": self.stop_cleaning_effect,
            "raw_commands": self.raw_commands,
        }

