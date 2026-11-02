"""What the robot and the base station are currently doing.

A pure model: no asyncio, no MQTT, no filesystem, no clock of its own. `RobotHub` feeds it
from the brand-neutral events in `server.robot.events` (a brand adapter has already
normalized the vendor values) and from manual-drive commands, and exposes the result as the
`activity` key of `GET /api/state` (and of every websocket state frame).

Two details shape the snapshot:

* **Names, not numbers.** `deebot_client.models.State` (robot) and
  `deebot_client.events.station.State` (station) are IntEnums, and the raw `.value` is
  meaningless in the UI. The mappings below accept the enum member, its `int` value and the
  plain string name, so the simulator (which emits strings) and the real robot (which emits
  enums) produce identical state names.
* **Manual driving is an overlay, not a state.** A direction pulse is a hub-level fact
  (`state.driving`), not something the robot reports. While it is set the effective state is
  `manual` with the act as detail; robot state events that arrive meanwhile only update the
  *reported* state underneath. Clearing the overlay restores the latest reported state and
  records exactly one history entry.

`since` is always the start of the **effective** state, so it restarts when the overlay is
cleared. History stores effective-state transitions only, newest first, capped at 12.
"""

from __future__ import annotations

import time
from collections import deque
from typing import Any, Callable

UNKNOWN = "unknown"
MANUAL = "manual"

#: `deebot_client.models.State` -> the names the API and UI speak (1..6 in the library).
ROBOT_STATE_NAMES: dict[int, str] = {
    1: "idle",
    2: "cleaning",
    3: "returning",
    4: "docked",
    5: "error",
    6: "paused",
}

#: `deebot_client.events.station.State` -> names (0..3 in the library).
STATION_STATE_NAMES: dict[int, str] = {
    0: "idle",
    1: "emptying_dustbin",
    2: "washing_mop",
    3: "drying_mop",
}

#: Every value `robot.state` can take; manual and unknown are tracker-only.
ROBOT_STATES: tuple[str, ...] = (
    "idle",
    "cleaning",
    "returning",
    "docked",
    "paused",
    "error",
    "manual",
    "unknown",
)

#: Every value `station.state` can take.
STATION_STATES: tuple[str, ...] = (
    "idle",
    "emptying_dustbin",
    "washing_mop",
    "drying_mop",
    "unknown",
)

#: Both poses closer than this are "at the station" (millimetres, getPos frame).
AT_STATION_TOLERANCE_MM = 75.0

#: Newest-first transitions kept by the tracker.
HISTORY_LIMIT = 12

_ROBOT_ALIASES: dict[str, str] = {name: name for name in ROBOT_STATE_NAMES.values()}
_STATION_ALIASES: dict[str, str] = {name: name for name in STATION_STATE_NAMES.values()}


def _text(value: str) -> str:
    """Loose normalization so "Cleaning", "cleaning" and "CLEANING" agree."""
    return value.strip().lower().replace("-", "_").replace(" ", "_")


def _name(value: Any, names_by_number: dict[int, str], aliases: dict[str, str]) -> str:
    """Resolve an IntEnum member, its `int` value or its name to the canonical name."""
    # bool is an int subclass; True must not become robot state 1 / station state 0.
    if value is None or isinstance(value, bool):
        return UNKNOWN
    if isinstance(value, str):
        text = _text(value)
        if text in aliases:
            return aliases[text]
        if text.lstrip("+-").isdigit():
            return names_by_number.get(int(text), UNKNOWN)
        return UNKNOWN
    member_name = getattr(value, "name", None)
    if isinstance(member_name, str) and _text(member_name) in aliases:
        return aliases[_text(member_name)]
    if isinstance(value, int):
        return names_by_number.get(int(value), UNKNOWN)
    inner = getattr(value, "value", None)
    if inner is not None and inner is not value:
        return _name(inner, names_by_number, aliases)
    return UNKNOWN


def robot_state_name(value: Any) -> str:
    """Normalize a robot state (State IntEnum, int 1..6 or string) to its name."""
    return _name(value, ROBOT_STATE_NAMES, _ROBOT_ALIASES)


def station_state_name(value: Any) -> str:
    """Normalize a station state (station State IntEnum, int 0..3 or string) to its name."""
    return _name(value, STATION_STATE_NAMES, _STATION_ALIASES)


class ActivityTracker:
    """Effective robot/station activity built from reported events plus the drive overlay.

    The clock is injectable (`now` returns epoch seconds) so tests can assert `since` and
    `updated` exactly. Every setter returns `True` when the stored value actually changed.
    """

    def __init__(self, now: Callable[[], float] = time.time) -> None:
        self._now = now
        self.reset()

    # -- lifecycle -------------------------------------------------------------------
    def reset(self) -> None:
        """Forget everything. The hub calls this on close; the next events fill it again."""
        self._reported_robot: str | None = None
        self._robot_since: float | None = None
        self._station: str | None = None
        self._station_since: float | None = None
        self._driving: str | None = None
        self._at_station: bool | None = None
        self._stats: dict[str, Any] | None = None
        self._error: dict[str, Any] | None = None
        self._available: bool | None = None
        self._history: deque[dict[str, Any]] = deque(maxlen=HISTORY_LIMIT)
        self._updated: float | None = None

    # -- reported states -------------------------------------------------------------
    def set_robot_state(self, state: Any, detail: str | None = None) -> bool:
        """Apply a reported robot state (a StateEvent or its normalized name).

        `detail` is accepted for interface symmetry with the contract; the robot never
        reports one, and the snapshot only exposes a detail for manual driving.
        """
        name = robot_state_name(state)
        if name == self._reported_robot:
            return False
        now = self._now()
        self._reported_robot = name
        self._updated = now
        if self._driving is None:
            # "since" is meaningless for unknown, so it stays null in that case.
            self._robot_since = now if name != UNKNOWN else None
            self._record(now, "robot", name, None)
        # While driving, the change is invisible: the overlay stays "manual" and "since"
        # keeps pointing at the start of the manual sequence (one transition on clear).
        return True

    def set_station_state(self, state: Any) -> bool:
        """Apply a reported base-station state (StationEvent or its normalized name)."""
        name = station_state_name(state)
        if name == self._station:
            return False
        now = self._now()
        self._station = name
        self._station_since = now if name != UNKNOWN else None
        self._updated = now
        self._record(now, "station", name, None)
        return True

    # -- manual-driving overlay ------------------------------------------------------
    def set_driving(self, act: str | None) -> bool:
        """Start, change or clear the manual-driving overlay.

        Starting records one "manual" transition; changing the act while it runs only
        changes the detail; clearing restores the latest reported state with one transition
        and restarts `since`.
        """
        driving = str(act) if act else None
        if driving == self._driving:
            return False
        now = self._now()
        previous = self._driving
        self._driving = driving
        self._updated = now
        if driving is not None:
            if previous is None:
                self._robot_since = now
                self._record(now, "robot", MANUAL, driving)
        else:
            restored = self.effective_robot_state
            self._robot_since = now if restored != UNKNOWN else None
            self._record(now, "robot", restored, None)
        return True

    # -- derived facts ---------------------------------------------------------------
    def set_at_station(self, at_station: bool | None) -> bool:
        """Record whether the two live poses are within `AT_STATION_TOLERANCE_MM`."""
        value = None if at_station is None else bool(at_station)
        if value == self._at_station:
            return False
        self._at_station = value
        self._updated = self._now()
        return True

    def set_stats(self, area: Any = None, time: Any = None, type: Any = None) -> bool:
        """Store the last StatsEvent exactly as reported; never fabricated."""
        stats = {"area": area, "time": time, "type": type}
        if stats == self._stats:
            return False
        self._stats = stats
        self._updated = self._now()
        return True

    def set_error(self, code: Any = None, description: Any = None) -> bool:
        """Store the last ErrorEvent `{code, description}`; later events overwrite it."""
        error = {"code": code, "description": description}
        if error == self._error:
            return False
        self._error = error
        self._updated = self._now()
        return True

    def set_available(self, available: bool | None) -> bool:
        """Record robot reachability (AvailabilityEvent); null until reported."""
        value = None if available is None else bool(available)
        if value == self._available:
            return False
        self._available = value
        self._updated = self._now()
        return True

    # -- read-only -------------------------------------------------------------------
    @property
    def effective_robot_state(self) -> str:
        """The state the UI should show: the overlay while driving, else the report."""
        if self._driving is not None:
            return MANUAL
        return self._reported_robot or UNKNOWN

    def snapshot(self) -> dict[str, Any]:
        """The full `activity` payload. Every key is always present, unknown is null."""
        state = self.effective_robot_state
        return {
            "robot": {
                "state": state,
                "detail": self._driving,
                "since": self._robot_since if state != UNKNOWN else None,
                "at_station": self._at_station,
                "stats": None if self._stats is None else dict(self._stats),
                "error": None if self._error is None else dict(self._error),
            },
            "station": {
                "state": self._station or UNKNOWN,
                "since": self._station_since,
            },
            "available": self._available,
            "history": [dict(entry) for entry in self._history],
            "updated": self._updated,
        }

    # -- internals -------------------------------------------------------------------
    def _record(self, ts: float, who: str, state: str, detail: str | None) -> None:
        self._history.appendleft({"ts": ts, "who": who, "state": state, "detail": detail})
