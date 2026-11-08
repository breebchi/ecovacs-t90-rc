"""Canonical robot events.

A brand adapter converts its native event objects into these dataclasses, and the hub only
ever sees this vocabulary. That is what keeps deebot-client (or any future vendor SDK) out
of the core: a new event shape is added here once, then mapped by each brand.

Event *names* stay strings from `server.activity`, so the activity model, the API and the UI
share one vocabulary. Values arrive already normalized: a `StateEvent` carries "cleaning",
never an IntEnum member or a raw number. The compact `on(event_type, callback)` subscription
shape matches deebot-client and is easy to fake in tests.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Protocol

#: Canonical kinds of a position. `robot` is the pose, `charger` the station pose.
ROBOT_KIND = "robot"
CHARGER_KIND = "charger"


class RobotEvent:
    """Marker base class for canonical events. Never instantiated itself."""


@dataclass(frozen=True)
class BatteryEvent(RobotEvent):
    battery: int | None = None


@dataclass(frozen=True)
class StateEvent(RobotEvent):
    """Canonical robot state name: idle, cleaning, returning, docked, paused, error, unknown."""

    state: str = "unknown"


@dataclass(frozen=True)
class Position:
    kind: str
    x: int
    y: int
    a: int | None = None


@dataclass(frozen=True)
class PositionsEvent(RobotEvent):
    positions: tuple[Position, ...] = ()


@dataclass(frozen=True)
class MapInfoEvent(RobotEvent):
    """The map the robot is currently using; the hub invalidates its cache when it changes."""

    mid: str | None = None
    frame_id: str | None = None
    revision: Any = None
    name: str = ""
    angle_deg: int = 0


@dataclass(frozen=True)
class RoomsEvent(RobotEvent):
    rooms: tuple[str, ...] = ()


@dataclass(frozen=True)
class WorkModeEvent(RobotEvent):
    """Canonical work mode name: vacuum, mop, vacuumAndMop, mopAfterVacuum."""

    mode: str = "unknown"


@dataclass(frozen=True)
class StationStateEvent(RobotEvent):
    """Canonical station state name, from `server.activity`."""

    state: str = "unknown"


@dataclass(frozen=True)
class StatsEvent(RobotEvent):
    """Last cleaning stats exactly as reported; the adapter normalizes the time unit."""

    area: float | None = None
    time_s: int | None = None
    type: str | None = None


@dataclass(frozen=True)
class ErrorEvent(RobotEvent):
    code: int | None = None
    description: str | None = None


@dataclass(frozen=True)
class AvailabilityEvent(RobotEvent):
    available: bool | None = None


#: Every event class a driver can publish. Tests iterate this to prove conformance.
EVENT_TYPES: tuple[type[RobotEvent], ...] = (
    BatteryEvent,
    StateEvent,
    PositionsEvent,
    MapInfoEvent,
    RoomsEvent,
    WorkModeEvent,
    StationStateEvent,
    StatsEvent,
    ErrorEvent,
    AvailabilityEvent,
)


class EventSource(Protocol):
    """Where the hub subscribes to canonical events; implemented by every driver.

    `on` must be safe to call before `start()`: brands buffer early events so the first
    robot publish (battery, pose) is not lost while the link is still connecting.
    """

    def on(
        self,
        event_type: type[RobotEvent],
        callback: Callable[[Any], Awaitable[None]],
    ) -> Callable[[], None]:
        """Subscribe; returns an unsubscribe function."""
        ...

