"""Brand-neutral automation and mission data: schedules, saved plans and clean traces.

Everything here is *read-only* observation. The gateway never creates, edits or deletes a
schedule or plan: a brand implements `RobotDriver.read_automation()`/`read_mission()` by
reading its own `get*` RCPs, and this vocabulary is what the hub, `server/mission.py` and the
browser see. No motion/clean/charge/set/station command is introduced by these types.

The shapes are deliberately small and JSON-friendly:

* `PlanRoom`/`CleanPlan` - a saved cleaning plan: an ordered list of rooms (the plan order is
  the order the robot cleans them) plus opaque per-room settings the gateway only preserves.
  `count` is the repeat count observed on the wire; `params` keeps the rest of each raw room
  entry untouched, because its meaning is not measured.
* `Schedule` - one scheduled run: local hour/minute in the robot's timezone, a Sunday-first
  weekday bitmap, the plan it triggers, and pass-through fields the gateway never interprets
  (`state`, `trigger`).
* `AutomationSnapshot` - the two lists plus the robot/account timezone when a brand can report
  one. Measured on the T90 (fw 1.103.0): `getTimeZone` answers
  `{"code": "Europe/Berlin", "tzm": 60}` and the Ecovacs driver fills `timezone` from
  `data.code` (an IANA id); the hub falls back to the server-local timezone only when a
  firmware rejects that read.
* `TracePoint`/`CleanTrace` - the cleaned path. A trace point is millimetres in the same frame
  as `getPos` and the floorplan; `connected=False` is a pen-up break between sub-paths.
* `MissionReadout` - what one mission poll reports: the robot's own trigger
  (`"schedule"` / `"app"`) and the trace of the current or last run.

Nothing in this module knows a vendor RCP, an asyncio loop or a clock.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class PlanRoom:
    """One room entry of a saved plan, in plan order.

    `count` is the measured repeat count for that room. `params` preserves the remaining raw
    fields of the brand entry (opaque settings); a brand must not lose them, the gateway must
    not interpret them.
    """

    room_id: int
    count: int | None = None
    params: tuple[Any, ...] = ()


@dataclass(frozen=True)
class CleanPlan:
    """A saved cleaning plan (`getQuickCommand` / quick-command group entry).

    `qcid` is the plan id a schedule references. `mid` is the map the plan belongs to: several
    maps may have plans, and only the plans of the active map address the current floorplan.
    """

    qcid: str
    name: str = ""
    mid: str | None = None
    icon: str | None = None
    from_ai_recommend: bool = False
    state: int | None = None
    rooms: tuple[PlanRoom, ...] = ()


@dataclass(frozen=True)
class Schedule:
    """One scheduled cleaning run.

    `weekdays` is a Sunday-first bitmap (`weekdays[0]` = Sunday, `weekdays[6]` = Saturday),
    matching the 7-character `repeat` field on the wire. An all-False bitmap means one-off /
    no day selected (`only_once`). `hour`/`minute` are in the robot's local timezone.
    """

    sid: str
    enabled: bool = True
    hour: int = 0
    minute: int = 0
    weekdays: tuple[bool, ...] = (False,) * 7  # Sunday..Saturday
    only_once: bool = False
    plan_qcid: str | None = None
    plan_name: str | None = None
    mid: str | None = None
    map_name: str | None = None
    state: int | None = None
    trigger: str | None = None


@dataclass(frozen=True)
class AutomationSnapshot:
    """Everything the schedules/plans panel shows, fetched at one point in time."""

    plans: tuple[CleanPlan, ...] = ()
    schedules: tuple[Schedule, ...] = ()
    timezone: str | None = None  # robot/account tz if reported


@dataclass(frozen=True)
class TracePoint:
    """One cleaned-path point in millimetres (same frame as `getPos`/the floorplan).

    `connected=False` means "pen up": the next point starts a new sub-path.
    """

    x: int
    y: int
    connected: bool = True


@dataclass(frozen=True)
class CleanTrace:
    """The decoded trace of a clean, possibly spanning several paged reads.

    `total_count` is the authoritative number of points the robot reported (not the page
    size); `points` may currently be shorter while a run is still growing.
    """

    mid: str | None = None
    clean_id: str | None = None
    trace_id: str | None = None
    total_count: int = 0
    points: tuple[TracePoint, ...] = ()


@dataclass(frozen=True)
class RunStats:
    """Last-run statistics from a raw `getStats` read, including the run identity.

    The canonical `StatsEvent` (area/time/type) deliberately carries only what the vendor
    event stream pushes; on a gateway start while the robot is idle the *previous* run is
    still in `getStats`, and `start` (epoch seconds) plus `clean_id` are what let the mission
    model adopt that last run and attribute it to a schedule. Units are the measured wire
    units: `area` m², `time_s` seconds.
    """

    area: float | None = None
    time_s: int | None = None
    start: float | None = None
    clean_id: str | None = None


@dataclass(frozen=True)
class MissionReadout:
    """One mission poll: the run trigger, the cleaned path and the last-run stats.

    `stats` is optional (best effort): a firmware that cannot answer the raw `getStats` read
    still gives a usable trigger/trace.
    """

    trigger: str | None = None
    trace: CleanTrace | None = None
    stats: RunStats | None = None


__all__ = [
    "AutomationSnapshot",
    "CleanPlan",
    "CleanTrace",
    "MissionReadout",
    "PlanRoom",
    "RunStats",
    "Schedule",
    "TracePoint",
]
