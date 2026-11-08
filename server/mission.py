"""Current mission: which planned task is running, how far it got, and what comes next.

A pure model, in the same spirit as `server/activity.py`: no asyncio, no MQTT, no clock of
its own. `RobotHub` feeds it (the caller supplies `now`, the room polygons of the active map,
the live pose, the activity snapshot and the read-only automation/mission reads), and the
result is the `mission` key of `GET /api/state` and of every WebSocket state frame.

Two halves live here:

* **The tracker.** `MissionTracker` turns the read-only inputs into one snapshot:
  session identity (`clean_id`, `started`), the plan attribution (exact schedule / inferred
  saved plan), the per-room states, progress, executed room order, the stats evolution
  curve (`samples`) and the trace summary.
* **The schedule helpers.** `schedule_next_run`, `schedule_days_text`,
  `schedule_next_run_text` and `schedule_occurrences_around` implement the local-time
  arithmetic once, with an explicit `tz` (robot/account timezone when known, server local
  timezone otherwise) so the hub and the tests share one implementation.

Room polygons come from the decoded map scene: the polygon of room *n* is the
`scene["layers"]["room"]` entry whose `room_id` is *n*; `scene_rooms()` merges those polygons
with the `scene["rooms"]` names/ids, and `room_at_point()` is a ray-casting point-in-polygon
test tolerant of degenerate polygons.

Attribution rules (see the M6 contract):

* the robot reports why a run started (`trigger`): `"schedule"` or `"app"`;
* `"schedule"` + a run start within `[-2 min, +10 min]` of a schedule's local occurrence is an
  **exact** attribution to that schedule and its plan (`kind: "schedule"`, `confidence:
  "exact"`);
* an app-started run has no robot-reported plan. If the executed room order from the trace is
  a non-empty prefix of a saved plan's room order, that plan is the **inferred** attribution
  (`kind: "plan"`, `confidence: "inferred"`); otherwise the plan is `null` and the executed
  order is shown alone.

A new `clean_id` (or a newer run start) starts a new mission and resets the samples, the
executed rooms and the attribution. The inverse case matters just as much: a gateway that
**starts while the robot is idle** still has the last completed run reported by `getStats`
(area/time/start/cid) and `getMapTrace` (clean id + path), so the first sync with that evidence
adopts it as a *last-run session* (`active: false`) and shows the finished run's plan,
progress, stats and trace instead of an empty panel forever.

Errors from the read-only streams are surfaced as strings in the snapshot, never raised:
this module cannot crash the hub.
"""

from __future__ import annotations

import datetime as _dt
from typing import Any, Iterable, Mapping, Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .robot.automation import (
    AutomationSnapshot,
    CleanPlan,
    CleanTrace,
    MissionReadout,
    RunStats,
    Schedule,
)

#: Stats samples kept for the mission "evolution curve" (oldest dropped first).
SAMPLE_LIMIT = 120

#: Robot states that mean "a cleaning mission is running".
ACTIVE_PHASES: frozenset[str] = frozenset({"cleaning", "paused", "returning"})

#: The manual-driving overlay only counts as active when a clean mission is already running.
MANUAL_PHASE = "manual"

#: Exact schedule attribution window around the scheduled local occurrence.
SCHEDULE_WINDOW_BEFORE_S = 120.0
SCHEDULE_WINDOW_AFTER_S = 600.0

#: A room visit shorter than this many trace points is a doorway transit, not a clean: the
#: measured run crossed Salon with an 87-point strip but its real clean had 958 points. The
#: value comes from the protocol findings' visit analysis (cluster, then drop visits < 60).
MIN_DWELL_POINTS = 60
#: Two trace points assigned to the same room more than this many indices apart belong to
#: separate visits (the findings cluster per-room indices with gaps <= 60 points).
MIN_DWELL_GAP_POINTS = 60

#: Sunday-first day names, matching the wire's `repeat` bitmap order.
WEEKDAY_NAMES: tuple[str, ...] = ("Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat")

_WEEKEND = (True, False, False, False, False, False, True)
_WEEKDAYS = (False, True, True, True, True, True, False)


# --------------------------------------------------------------------------------------
# weekday helpers
# --------------------------------------------------------------------------------------
def _normalized_weekdays(weekdays: Sequence[Any] | None) -> tuple[bool, ...]:
    """A schedule's weekday bitmap as exactly seven booleans (Sunday first)."""
    values = tuple(bool(value) for value in (weekdays or ()))
    if len(values) == 7:
        return values
    return values[:7] + (False,) * (7 - len(values))


def _local_weekday_index(date: _dt.date) -> int:
    """`datetime.date.weekday()` (Mon=0) -> the Sunday-first bitmap index."""
    return (date.weekday() + 1) % 7


def _resolve_zone(tz: str | None) -> ZoneInfo | None:
    """The robot timezone when usable, else None (meaning: server local time)."""
    if not tz:
        return None
    try:
        return ZoneInfo(str(tz))
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return None


def _local_datetime(epoch: float, tz: str | None) -> _dt.datetime:
    """`epoch` as a wall clock in `tz` (naive local time when the tz is unknown)."""
    zone = _resolve_zone(tz)
    if zone is not None:
        return _dt.datetime.fromtimestamp(float(epoch), zone)
    return _dt.datetime.fromtimestamp(float(epoch))


def _valid_time(schedule: Schedule) -> bool:
    try:
        hour = int(schedule.hour)
        minute = int(schedule.minute)
    except (TypeError, ValueError):
        return False
    return 0 <= hour <= 23 and 0 <= minute <= 59


def schedule_days_text(schedule: Schedule) -> str:
    """Human weekday text for a schedule, e.g. `"Mon-Fri"`, `"Sat"`, `"Every day"`."""
    weekdays = _normalized_weekdays(schedule.weekdays)
    repeat = schedule.only_once or not any(weekdays)
    if repeat:
        return "Once"
    if all(weekdays):
        return "Every day"
    if weekdays == _WEEKDAYS:
        return "Mon-Fri"
    if weekdays == _WEEKEND:
        return "Sat-Sun"
    return ", ".join(
        name for name, enabled in zip(WEEKDAY_NAMES, weekdays) if enabled
    )


def _occurrence_epochs(
    schedule: Schedule,
    around: float,
    tz: str | None,
    *,
    day_offsets: Iterable[int] = (-1, 0, 1),
) -> list[float]:
    """Scheduled local occurrences of `schedule` on the days around `around`."""
    if not _valid_time(schedule):
        return []
    local = _local_datetime(around, tz)
    weekdays = _normalized_weekdays(schedule.weekdays)
    one_off = schedule.only_once or not any(weekdays)
    occurrences: list[float] = []
    for offset in day_offsets:
        day = local.date() + _dt.timedelta(days=offset)
        if one_off:
            if offset != 0:
                continue
        elif not weekdays[_local_weekday_index(day)]:
            continue
        candidate = local.replace(
            year=day.year, month=day.month, day=day.day, hour=0, minute=0, second=0,
            microsecond=0,
        ) + _dt.timedelta(hours=int(schedule.hour), minutes=int(schedule.minute))
        try:
            occurrences.append(float(candidate.timestamp()))
        except (OverflowError, OSError, ValueError):
            continue
    return occurrences


def schedule_occurrences_around(
    schedule: Schedule, epoch: float, tz: str | None = None
) -> tuple[float, ...]:
    """Every scheduled occurrence within one day either side of `epoch` (unsorted)."""
    return tuple(_occurrence_epochs(schedule, epoch, tz))


def schedule_next_run(
    schedule: Schedule, now: float, tz: str | None = None
) -> float | None:
    """Epoch seconds of the next scheduled occurrence, or None.

    Strictly in the future (`> now`); disabled schedules never fire. A one-off / no-day
    schedule is "today at HH:MM" only, and answers None once that time has passed.
    """
    if not schedule.enabled or not _valid_time(schedule):
        return None
    weekdays = _normalized_weekdays(schedule.weekdays)
    one_off = schedule.only_once or not any(weekdays)
    local = _local_datetime(now, tz)
    # A weekly cycle needs at most 7 days of look-ahead; offset 0 is today, offset 7 the
    # same weekday next week, so 8 candidates cover a missed time today.
    for offset in range(8):
        day = local.date() + _dt.timedelta(days=offset)
        if one_off:
            if offset != 0:
                break
        elif not weekdays[_local_weekday_index(day)]:
            continue
        candidate = local.replace(
            year=day.year, month=day.month, day=day.day, hour=0, minute=0, second=0,
            microsecond=0,
        ) + _dt.timedelta(hours=int(schedule.hour), minutes=int(schedule.minute))
        try:
            epoch = float(candidate.timestamp())
        except (OverflowError, OSError, ValueError):
            continue
        if epoch > float(now):
            return epoch
    return None


def schedule_next_run_text(
    schedule: Schedule, now: float | None = None, tz: str | None = None
) -> str:
    """`"<days> HH:MM"` for the schedules panel (`next_run` carries the epoch)."""
    days = schedule_days_text(schedule)
    try:
        return f"{days} {int(schedule.hour):02d}:{int(schedule.minute):02d}"
    except (TypeError, ValueError):
        return days


# --------------------------------------------------------------------------------------
# room polygons
# --------------------------------------------------------------------------------------
def _coerce_point(point: Any) -> tuple[float, float] | None:
    """One polygon point as `(x, y)`; accepts mappings, pairs and lists."""
    if isinstance(point, Mapping):
        try:
            return float(point["x"]), float(point["y"])
        except (KeyError, TypeError, ValueError):
            return None
    if isinstance(point, (list, tuple)) and len(point) >= 2:
        try:
            return float(point[0]), float(point[1])
        except (TypeError, ValueError):
            return None
    return None


def room_polygon(room: Mapping[str, Any]) -> tuple[tuple[float, float], ...]:
    """The polygon of one room mapping, as `(x, y)` pairs (empty when it has none)."""
    raw = room.get("points") or room.get("polygon") or ()
    if not isinstance(raw, Iterable) or isinstance(raw, (str, bytes)):
        return ()
    points: list[tuple[float, float]] = []
    for point in raw:
        coerced = _coerce_point(point)
        if coerced is not None:
            points.append(coerced)
    return tuple(points)


def _on_segment(
    x: float, y: float, x1: float, y1: float, x2: float, y2: float
) -> bool:
    """True when (x, y) lies on the closed segment (1, 2), with a tiny tolerance."""
    cross = (x2 - x1) * (y - y1) - (y2 - y1) * (x - x1)
    scale = max(1.0, abs(x2 - x1) + abs(y2 - y1))
    if abs(cross) > 1e-9 * scale:
        return False
    return (
        min(x1, x2) - 1e-9 <= x <= max(x1, x2) + 1e-9
        and min(y1, y2) - 1e-9 <= y <= max(y1, y2) + 1e-9
    )


def point_in_polygon(
    x: float, y: float, polygon: Sequence[tuple[float, float]]
) -> bool:
    """Ray-casting point-in-polygon, with the boundary counting as inside.

    Degenerate polygons (fewer than three distinct points) never contain a point; they are
    accepted rather than raising, because a room may be reported without usable geometry.
    """
    points = [(float(px), float(py)) for px, py in polygon]
    if len(points) < 3:
        return False
    inside = False
    count = len(points)
    previous = count - 1
    for current in range(count):
        cx, cy = points[current]
        px, py = points[previous]
        if _on_segment(x, y, px, py, cx, cy):
            return True
        # Standard ray casting; the `(yi > y) != (yj > y)` guard skips horizontal edges.
        if (cy > y) != (py > y):
            crossing_x = (px - cx) * (y - cy) / (py - cy) + cx
            if x < crossing_x:
                inside = not inside
        previous = current
    return inside


def _room_id(room: Mapping[str, Any]) -> str | None:
    value = room.get("room_id", room.get("id"))
    return value if isinstance(value, str) and value else None


def room_at_point(
    rooms: Sequence[Mapping[str, Any]], x: float | int | None, y: float | int | None
) -> str | None:
    """The id of the room whose polygon contains `(x, y)`, else None.

    `rooms` is a sequence of mappings with an `id` and a `points`/`polygon` list; the first
    room whose polygon contains the point wins (rooms are disjoint on a real floorplan).
    """
    if x is None or y is None:
        return None
    try:
        px, py = float(x), float(y)
    except (TypeError, ValueError):
        return None
    for room in rooms:
        room_id = _room_id(room)
        if room_id is None:
            continue
        polygon = room_polygon(room)
        if point_in_polygon(px, py, polygon):
            return room_id
    return None


def scene_rooms(scene: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    """The active map scene's rooms with their polygons attached.

    `scene["rooms"]` carries ids and names (`map_service` wrapper), while the geometry lives
    in `scene["layers"]["room"]` (one entry per room polygon). This merges the two into the
    list `MissionTracker.set_rooms()` wants, keeping the scene order (which is the order the
    browser and the room records use). A room without a polygon is still listed.
    """
    if not isinstance(scene, Mapping):
        return []
    raw_rooms = scene.get("rooms")
    if not isinstance(raw_rooms, (list, tuple)):
        return []
    layers = scene.get("layers")
    polygons: dict[str, tuple[Any, ...]] = {}
    if isinstance(layers, Mapping):
        for layer in layers.get("room") or ():
            if not isinstance(layer, Mapping):
                continue
            room_id = _room_id(layer)
            if room_id is None:
                continue
            points = room_polygon(layer)
            if points:
                polygons.setdefault(room_id, tuple(points))
    merged: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw_room in raw_rooms:
        if not isinstance(raw_room, Mapping):
            continue
        room_id = _room_id(raw_room)
        if room_id is None or room_id in seen:
            continue
        seen.add(room_id)
        merged.append(
            {
                "id": room_id,
                "name": str(raw_room.get("name") or ""),
                "points": polygons.get(room_id, ()),
            }
        )
    return merged


# --------------------------------------------------------------------------------------
# payload builders
# --------------------------------------------------------------------------------------
def _room_names(rooms: Sequence[Mapping[str, Any]]) -> dict[str, str]:
    names: dict[str, str] = {}
    for room in rooms:
        room_id = _room_id(room)
        if room_id is not None:
            names[room_id] = str(room.get("name") or "")
    return names


def _plan_payload(plan: CleanPlan, names: Mapping[int, str] | None) -> dict[str, Any]:
    resolved = names if names is not None else {}
    return {
        "qcid": plan.qcid,
        "name": plan.name,
        "mid": plan.mid,
        "icon": plan.icon,
        "from_ai_recommend": plan.from_ai_recommend,
        "state": plan.state,
        "rooms": [
            {
                "id": room.room_id,
                "name": resolved.get(room.room_id),
                "count": room.count,
                "params": list(room.params),
            }
            for room in plan.rooms
        ],
    }


def _schedule_payload(
    schedule: Schedule, now: float | None, tz: str | None
) -> dict[str, Any]:
    next_run: float | None = None
    if now is not None:
        next_run = schedule_next_run(schedule, now, tz)
    return {
        "sid": schedule.sid,
        "enabled": schedule.enabled,
        "hour": schedule.hour,
        "minute": schedule.minute,
        "weekdays": list(_normalized_weekdays(schedule.weekdays)),
        "only_once": schedule.only_once,
        "plan_qcid": schedule.plan_qcid,
        "plan_name": schedule.plan_name,
        "mid": schedule.mid,
        "map_name": schedule.map_name,
        "state": schedule.state,
        "trigger": schedule.trigger,
        "next_run": next_run,
        "next_run_text": schedule_next_run_text(schedule, now, tz),
    }


def automation_payload(
    snapshot: AutomationSnapshot,
    *,
    active_mid: str | None = None,
    rooms: Sequence[Mapping[str, Any]] = (),
    now: float | None = None,
    fetched: float | None = None,
    error: str | None = None,
) -> dict[str, Any]:
    """The `state.automation` payload (§4.1).

    Room names resolve against the active map scene: a plan for another `mid` is still
    listed (the UI filters by the active map), but its room names are `null`. `next_run` is
    computed relative to `now` in the robot timezone when known, else server local time.
    """
    names = _room_names(rooms)
    plans = []
    for plan in snapshot.plans:
        plan_names = (
            names if plan.mid is None or active_mid is None or plan.mid == active_mid else None
        )
        plans.append(_plan_payload(plan, plan_names))
    tz = snapshot.timezone
    return {
        "plans": plans,
        "schedules": [
            _schedule_payload(schedule, now, tz) for schedule in snapshot.schedules
        ],
        "timezone": tz,
        "fetched": fetched,
        "error": error,
    }


def unsupported_automation_payload() -> dict[str, Any]:
    """`state.automation` for a robot/profile without the automation capability."""
    return {
        "plans": [],
        "schedules": [],
        "timezone": None,
        "fetched": None,
        "error": "not supported by this robot",
    }


# --------------------------------------------------------------------------------------
# the tracker
# --------------------------------------------------------------------------------------
def _infer_plan(
    plans: Sequence[CleanPlan],
    executed: Sequence[int],
    trace_mid: str | None,
) -> CleanPlan | None:
    """The saved plan whose room order starts with the executed room order, if *unique*.

    The executed order must be a non-empty prefix of the plan order (the measured run
    followed its plan as a prefix, never as a strict equality). Saved plans can share a room
    order (the protocol findings' Daily and Deep plans do), and the trace cannot distinguish
    them, so an ambiguous match attributes nothing ("do not claim a specific plan on
    ambiguity"); only the schedule content can be an exact plan source.
    """
    if not executed:
        return None
    matches: list[CleanPlan] = []
    length = len(executed)
    for plan in plans:
        if not plan.rooms:
            continue
        if plan.mid and trace_mid and plan.mid != trace_mid:
            continue
        plan_order = [room.room_id for room in plan.rooms]
        if length > len(plan_order) or list(executed) != plan_order[:length]:
            continue
        matches.append(plan)
    return matches[0] if len(matches) == 1 else None


class MissionTracker:
    """The current-mission snapshot, fed by the hub (see the module docstring).

    Every setter is cheap, idempotent and tolerant of partial data: the hub calls them in
    whatever order the events arrive (activity, pose, trace, schedule refresh, clock), and
    the snapshot always has the full key set. The tracker never raises on bad input.
    """

    def __init__(self) -> None:
        self.reset()

    # -- lifecycle -------------------------------------------------------------------
    def reset(self) -> None:
        """Forget everything (the hub calls this on close)."""
        self._now: float | None = None
        self._activity: dict[str, Any] = {}
        self._automation: AutomationSnapshot = AutomationSnapshot()
        self._readout: MissionReadout = MissionReadout()
        self._readout_stats: RunStats | None = None
        self._trace: CleanTrace | None = None
        self._trace_updated: float | None = None
        self._pose: tuple[float, float] | None = None
        self._rooms: tuple[dict[str, Any], ...] = ()
        self._room_names: dict[str, str] = {}
        # session state
        self._session_ever = False
        self._active = False
        self._was_active = False
        self._phase = "unknown"
        self._clean_id: str | None = None
        self._started: float | None = None
        #: The run start only when it came from `stats.start` (the authoritative run start).
        #: The activity `since` fallback is for display only: it changes with every state
        #: transition (cleaning -> returning -> docked) and must never start a new mission.
        self._stats_started: float | None = None
        self._trigger: str | None = None
        self._samples: list[dict[str, Any]] = []
        self._last_sample: tuple[Any, Any] | None = None
        self._stats: dict[str, Any] | None = None
        self._attribution: dict[str, Any] | None = None
        self._plan: CleanPlan | None = None
        self._executed: tuple[str, ...] = ()
        self._done_rooms: frozenset[str] = frozenset()
        self._executed_key: tuple[Any, ...] | None = None
        self._source = "unknown"
        self._current_room_id: str | None = None
        self._current_key: tuple[Any, ...] | None = None
        self._error: str | None = None
        self._trace_error: str | None = None
        self._updated: float | None = None

    # -- inputs ----------------------------------------------------------------------
    def set_now(self, ts: float | None) -> None:
        """Set the caller-supplied clock; the module never reads a clock itself."""
        try:
            self._now = None if ts is None else float(ts)
        except (TypeError, ValueError):
            return
        if self._now is not None:
            self._updated = self._now

    def set_activity_snapshot(self, activity: Mapping[str, Any] | None) -> None:
        """Apply the `activity` snapshot (`server.activity.ActivityTracker.snapshot()`)."""
        self._activity = dict(activity) if isinstance(activity, Mapping) else {}
        self._sync_session()
        self._sync_attribution()

    def set_automation(self, snapshot: AutomationSnapshot | None) -> None:
        """Apply a read-only schedules/plans snapshot (or None when the read failed)."""
        self._automation = snapshot if isinstance(snapshot, AutomationSnapshot) else AutomationSnapshot()
        self._sync_attribution()

    def set_mission_readout(
        self,
        readout: MissionReadout | None,
        *,
        error: str | None = None,
        trace_error: str | None = None,
    ) -> None:
        """Apply one `RobotDriver.read_mission()` answer (or record a failed read)."""
        if isinstance(readout, MissionReadout):
            self._readout = readout
            self._trigger = readout.trigger
            if isinstance(readout.stats, RunStats):
                self._readout_stats = readout.stats
            # Run the session mechanics once from the activity side (a run that has just
            # started is recognised even before its trace identity arrives), then apply the
            # trace and run them again: a *new* trace clean_id then starts the real session
            # without discarding the freshly-read trace points.
            self._sync_session()
            if isinstance(readout.trace, CleanTrace):
                self._trace = readout.trace
                self._trace_updated = self._now
            self._error = error
            self._trace_error = trace_error
        else:
            self._error = error
            self._trace_error = trace_error
        self._sync_session()
        self._sync_attribution()

    def set_pose(self, x: float | int | None, y: float | int | None) -> None:
        """Apply the live robot pose (millimetres, map frame)."""
        if x is None or y is None:
            self._pose = None
        else:
            try:
                self._pose = (float(x), float(y))
            except (TypeError, ValueError):
                return
        self._current_key = None

    def set_rooms(self, rooms: Sequence[Mapping[str, Any]] | None) -> None:
        """Apply the active map's room polygons (`mission.scene_rooms(scene)`)."""
        normalized: list[dict[str, Any]] = []
        for room in rooms or ():
            if not isinstance(room, Mapping):
                continue
            room_id = _room_id(room)
            if room_id is None:
                continue
            normalized.append(
                {
                    "id": room_id,
                    "name": str(room.get("name") or ""),
                    "points": room_polygon(room),
                }
            )
        self._rooms = tuple(normalized)
        self._room_names = _room_names(normalized)
        self._executed_key = None
        self._current_key = None
        self._sync_session()
        self._sync_attribution()

    # -- derived session mechanics ---------------------------------------------------
    def _activity_state(self) -> str:
        robot = self._activity.get("robot")
        if not isinstance(robot, Mapping):
            return "unknown"
        return str(robot.get("state") or "unknown")

    def _activity_since(self) -> float | None:
        robot = self._activity.get("robot")
        if not isinstance(robot, Mapping):
            return None
        since = robot.get("since")
        try:
            return None if since is None else float(since)
        except (TypeError, ValueError):
            return None

    def _activity_stats(self) -> dict[str, Any] | None:
        robot = self._activity.get("robot")
        if not isinstance(robot, Mapping):
            return None
        stats = robot.get("stats")
        if not isinstance(stats, Mapping):
            return None
        return dict(stats)

    @staticmethod
    def _stats_float(stats: Mapping[str, Any] | None, key: str) -> float | None:
        if not stats:
            return None
        value = stats.get(key)
        try:
            return None if value is None else float(value)
        except (TypeError, ValueError):
            return None

    def _session_identity(self) -> tuple[str | None, float | None, float | None]:
        """The run identity: `(clean_id, started_for_display, authoritative_start)`.

        `authoritative_start` is `stats.start` and is the only value allowed to start a new
        mission; `started_for_display` falls back to the activity `since` when the firmware
        does not report a stats start (the `since` restarts on cleaning -> returning -> docked,
        so it must never reset the last-session summary).
        """
        stats = self._activity_stats() or {}
        run_stats = self._readout_stats
        trace = self._trace
        clean_id = None
        if trace is not None and trace.clean_id not in (None, "", "0"):
            clean_id = str(trace.clean_id)
        if clean_id is None:
            cid = stats.get("cid")
            if cid not in (None, "", "0"):
                clean_id = str(cid)
        if clean_id is None and run_stats is not None and run_stats.clean_id is not None:
            clean_id = str(run_stats.clean_id)
        authoritative_start = self._stats_float(stats, "start")
        if authoritative_start is None and run_stats is not None:
            authoritative_start = run_stats.start
        started = authoritative_start
        if started is None:
            started = self._activity_since()
        return clean_id, started, authoritative_start

    def _begin_session(
        self, clean_id: str | None, started: float | None, *, active: bool = True
    ) -> None:
        self._session_ever = True
        self._active = active
        self._clean_id = clean_id
        # A last-run adoption has an authoritative `stats.start`; a live run without one
        # falls back to the activity `since` (display only, never resets a mission).
        self._started = started if started is not None else self._now
        self._samples = []
        # Mark the current stats as already seen: they may still belong to the previous run
        # until the new run reports its own, and must not seed the new run's curve.
        self._last_sample = self._current_stats_point()
        self._stats = None
        self._executed = ()
        self._done_rooms = frozenset()
        self._executed_key = None
        self._attribution = None
        self._plan = None
        self._current_room_id = None
        self._current_key = None
        self._error = None
        self._trace_error = None

    def _sync_session(self) -> None:
        """Start/reset the mission from the activity snapshot and the trace identity."""
        phase = self._activity_state()
        self._phase = phase
        active = phase in ACTIVE_PHASES or (phase == MANUAL_PHASE and self._active)
        was_active = self._was_active
        self._active = active
        clean_id, started, stats_start = self._session_identity()

        if not self._session_ever:
            if active:
                self._begin_session(clean_id, started)
                self._stats_started = stats_start
            elif self._has_last_run_evidence(clean_id, stats_start):
                # The gateway connected (or first polled) while the robot was idle, but a
                # finished run is still reported by getStats/getMapTrace: adopt it as a
                # last-run session (active stays false) instead of showing an empty mission
                # forever. The condition covers a first activity frame that is already
                # `docked` with stats, and a trace read before any activity arrived.
                self._begin_session(clean_id, started, active=False)
                self._stats_started = stats_start
                self._seed_samples()
        else:
            new_run = False
            if active and not was_active:
                new_run = True  # the previous primary run ended; this is a new one
            elif (
                active
                and clean_id is not None
                and self._clean_id is not None
                and clean_id != self._clean_id
            ):
                new_run = True  # a new run always reports a new clean id
            elif (
                active
                and stats_start is not None
                and self._stats_started is not None
                and stats_start > self._stats_started + 1.0
            ):
                new_run = True  # a newer run start (stats.start) starts a new mission
            if new_run:
                self._begin_session(clean_id, started)
                self._stats_started = stats_start
            else:
                self._adopt_identity(clean_id, started, stats_start)
            if self._session_ever:
                self._update_samples()

        self._was_active = self._active

    def _adopt_identity(
        self, clean_id: str | None, started: float | None, stats_start: float | None
    ) -> None:
        """Fill in a session's identity as the read-only sources report more of it.

        The authoritative `stats.start` (activity stats or the raw `getStats` read) replaces
        the display-only activity-`since` fallback when it arrives later, so the last-run
        summary's `started` is the run start, not the dock transition time.
        """
        if self._clean_id is None and clean_id is not None:
            self._clean_id = clean_id
        if stats_start is not None:
            if self._stats_started is None:
                self._stats_started = stats_start
                self._started = stats_start
        elif self._started is None and started is not None:
            self._started = started

    def _has_last_run_evidence(
        self, clean_id: str | None, stats_start: float | None
    ) -> bool:
        """Is there a finished run worth adopting as the last-run summary?

        A trace/clean id or an authoritative run start are strong evidence; so is a
        non-zero stats snapshot (activity events or the raw getStats read). A docked robot
        that has never run (zeroed stats, no trace) keeps the empty "no mission yet" state.
        """
        if clean_id is not None or stats_start is not None:
            return True
        stats = self._activity_stats()
        if stats is not None:
            area, time_s = stats.get("area"), stats.get("time")
            if area not in (None, 0) or time_s not in (None, 0):
                return True
        run_stats = self._readout_stats
        if run_stats is not None:
            if run_stats.start is not None or run_stats.clean_id is not None:
                return True
            if run_stats.area not in (None, 0) or run_stats.time_s not in (None, 0):
                return True
        return False

    def _current_stats_point(self) -> tuple[Any, Any] | None:
        """The latest `(area, time)` from the activity events or the readout's getStats."""
        stats = self._activity_stats()
        if stats is not None:
            area, time_s = stats.get("area"), stats.get("time")
            if area is not None or time_s is not None:
                return (area, time_s)
        run_stats = self._readout_stats
        if run_stats is not None and (
            run_stats.area is not None or run_stats.time_s is not None
        ):
            return (run_stats.area, run_stats.time_s)
        return None

    def _seed_samples(self) -> None:
        """Seed the last-run curve with the current stats point (one sample)."""
        self._last_sample = None
        self._update_samples()

    def _sample_now(self) -> float | None:
        if self._now is not None:
            return self._now
        activity = self._activity
        try:
            updated = activity.get("updated")
            return None if updated is None else float(updated)
        except (TypeError, ValueError):
            return None

    def _update_samples(self) -> None:
        if not self._session_ever:
            return
        point = self._current_stats_point()
        if point is None:
            return
        area, time = point
        key = (area, time)
        if key == self._last_sample:
            return
        self._last_sample = key
        self._samples.append({"ts": self._sample_now(), "area": area, "time_s": time})
        if len(self._samples) > SAMPLE_LIMIT:
            del self._samples[: len(self._samples) - SAMPLE_LIMIT]
        self._stats = {"area": area, "time_s": time}

    # -- derived room/trace state ----------------------------------------------------
    def _room_visits(self) -> tuple[str, ...]:
        """Executed room order: rooms with a dwell-visited clean, first-visit order.

        The measured trace visits every planned room in plan order but also transits
        doorways (a short strip inside a room on the way through). Per room, consecutive
        assigned trace indices with gaps <= `MIN_DWELL_GAP_POINTS` are clustered into a
        visit; visits shorter than `MIN_DWELL_POINTS` are doorways and are dropped. The
        surviving first-visit order is the executed order, and the same rooms are the ones
        the plan treats as done.
        """
        trace = self._trace
        if trace is None or not trace.points or not self._rooms:
            self._executed = ()
            self._done_rooms = frozenset()
            return ()
        key = (id(trace), len(trace.points), len(self._rooms), self._rooms_key())
        if self._executed_key == key:
            return self._executed
        by_room: dict[str, list[int]] = {}
        for index, point in enumerate(trace.points):
            room_id = room_at_point(self._rooms, point.x, point.y)
            if room_id is not None:
                by_room.setdefault(room_id, []).append(index)
        visits: list[tuple[int, str]] = []  # (first trace index, room id)
        for room_id, indices in by_room.items():
            start = indices[0]
            count = 1
            previous = indices[0]
            for index in indices[1:]:
                if index - previous <= MIN_DWELL_GAP_POINTS:
                    count += 1
                else:
                    if count >= MIN_DWELL_POINTS:
                        visits.append((start, room_id))
                    start = index
                    count = 1
                previous = index
            if count >= MIN_DWELL_POINTS:
                visits.append((start, room_id))
        visits.sort()
        executed: list[str] = []
        seen: set[str] = set()
        for _, room_id in visits:
            if room_id not in seen:
                seen.add(room_id)
                executed.append(room_id)
        self._executed = tuple(executed)
        self._done_rooms = frozenset(seen)
        self._executed_key = key
        return self._executed

    def _rooms_key(self) -> tuple[Any, ...]:
        return tuple(
            (room["id"], room.get("name"), room.get("points")) for room in self._rooms
        )

    def _current_trace_room(self) -> str | None:
        """The room of the *latest* trace point (the last known cleaning position)."""
        trace = self._trace
        if trace is None or not trace.points or not self._rooms:
            return None
        return room_at_point(self._rooms, trace.points[-1].x, trace.points[-1].y)

    def _current_room(self) -> str | None:
        trace = self._trace
        pose = self._pose
        key = (
            None if pose is None else (int(pose[0]), int(pose[1])),
            None if trace is None else len(trace.points),
            len(self._rooms),
        )
        if key == self._current_key:
            return self._current_room_id
        room_id: str | None = None
        if pose is not None:
            room_id = room_at_point(self._rooms, pose[0], pose[1])
        if room_id is None:
            room_id = self._current_trace_room()
        self._current_room_id = room_id
        self._current_key = key
        return room_id

    def _sync_attribution(self) -> None:
        """Exact schedule attribution first, then the inferred saved-plan fallback."""
        attribution: dict[str, Any] | None = None
        plan: CleanPlan | None = None
        trigger = self._trigger
        tz = self._automation.timezone
        started = self._started
        if self._session_ever and trigger == "schedule" and started is not None:
            for schedule in self._automation.schedules:
                if not schedule.enabled:
                    continue
                for occurrence in schedule_occurrences_around(schedule, started, tz):
                    delta = started - occurrence
                    if -SCHEDULE_WINDOW_BEFORE_S <= delta <= SCHEDULE_WINDOW_AFTER_S:
                        attribution = {
                            "kind": "schedule",
                            "sid": schedule.sid,
                            "confidence": "exact",
                        }
                        plan = self._plan_by_qcid(schedule.plan_qcid)
                        break
                if attribution is not None:
                    break
        if attribution is None and self._session_ever and trigger != "schedule":
            # Only app/unknown runs fall back to a saved plan; a run the robot itself says was
            # scheduled is attributed from the schedule content or not at all (the trace can
            # never identify the plan when several share a room order).
            inferred = _infer_plan(
                self._automation.plans, self._room_visits(), self._trace_mid()
            )
            if inferred is not None:
                attribution = {
                    "kind": "plan",
                    "qcid": inferred.qcid,
                    "confidence": "inferred",
                }
                plan = inferred
        self._attribution = attribution
        self._plan = plan
        if attribution is not None:
            self._source = str(attribution["kind"])
        elif trigger in {"schedule", "app"}:
            self._source = trigger
        else:
            self._source = "unknown"

    def _trace_mid(self) -> str | None:
        trace = self._trace
        return None if trace is None else trace.mid

    def _plan_by_qcid(self, qcid: str | None) -> CleanPlan | None:
        if not qcid:
            return None
        for plan in self._automation.plans:
            if str(plan.qcid) == str(qcid):
                return plan
        return None

    # -- output ----------------------------------------------------------------------
    @staticmethod
    def _empty_snapshot(phase: str, error: str | None = None) -> dict[str, Any]:
        """The payload before any mission exists: all nulls, only `phase` mirrors activity.

        A failed/unsupported mission read is still surfaced as an error string even when no
        mission has been observed yet, so the UI can explain the missing panel.
        """
        return {
            "active": False,
            "phase": phase,
            "clean_id": None,
            "started": None,
            "updated": None,
            "trigger": None,
            "source": None,
            "attribution": None,
            "plan": None,
            "executed_rooms": [],
            "current_room": None,
            "progress": {"rooms_total": 0, "rooms_done": 0, "fraction": None},
            "progress_provenance": None,
            "stats": None,
            "samples": [],
            "trace": None,
            "error": error,
        }

    def snapshot(self) -> dict[str, Any]:
        """The `mission` payload (§4.2); every key is always present.

        Before any mission was observed, only `phase` (the activity state name) is filled:
        the rest is null/empty, per the state contract ("else all nulls").
        """
        if not self._session_ever:
            return self._empty_snapshot(self._phase, self._error)
        current_id = self._current_room()
        current_room = None
        if current_id is not None:
            current_room = {
                "id": current_id,
                "name": self._room_names.get(current_id),
            }
        plan_payload = None
        progress = {"rooms_total": 0, "rooms_done": 0, "fraction": None}
        plan = self._plan
        if self._session_ever and self._attribution is not None and plan is not None:
            visited = set(self._room_visits())
            rooms_payload: list[dict[str, Any]] = []
            rooms_done = 0
            for room in plan.rooms:
                # A room the robot is cleaning right now is "current", even when an earlier
                # dwell visit already qualifies: done must not be claimed mid-clean. Once the
                # run is over the last-run summary shows the completed state.
                is_current = (
                    self._active and current_id is not None and room.room_id == current_id
                )
                done = room.room_id in visited and not is_current
                if is_current:
                    state = "current"
                elif done:
                    rooms_done += 1
                    state = "done"
                else:
                    state = "pending"
                rooms_payload.append(
                    {
                        "id": room.room_id,
                        "name": self._room_names.get(room.room_id),
                        "count": room.count,
                        "state": state,
                    }
                )
            total = len(plan.rooms)
            plan_payload = {
                "qcid": plan.qcid,
                "name": plan.name,
                "rooms": rooms_payload,
            }
            progress = {
                "rooms_total": total,
                "rooms_done": rooms_done,
                "fraction": None if not total else round(rooms_done / total, 4),
            }
        trace_payload = None
        if self._trace is not None:
            trace_payload = {
                "mid": self._trace.mid,
                "clean_id": self._trace.clean_id,
                "total": self._trace.total_count,
                "updated": self._trace_updated,
                "error": self._trace_error,
            }
        return {
            "active": bool(self._active),
            "phase": self._phase,
            "clean_id": self._clean_id,
            "started": self._started,
            "updated": self._updated,
            "trigger": self._trigger,
            "source": self._source,
            "attribution": None if self._attribution is None else dict(self._attribution),
            "plan": plan_payload,
            "executed_rooms": list(self._room_visits()),
            "current_room": current_room,
            "progress": progress,
            "progress_provenance": "inferred_trace_room_visits",
            "stats": None if self._stats is None else dict(self._stats),
            "samples": [dict(sample) for sample in self._samples],
            "trace": trace_payload,
            "error": self._error,
        }


__all__ = [
    "ACTIVE_PHASES",
    "MANUAL_PHASE",
    "SAMPLE_LIMIT",
    "SCHEDULE_WINDOW_AFTER_S",
    "SCHEDULE_WINDOW_BEFORE_S",
    "WEEKDAY_NAMES",
    "MissionTracker",
    "automation_payload",
    "point_in_polygon",
    "room_at_point",
    "room_polygon",
    "scene_rooms",
    "schedule_days_text",
    "schedule_next_run",
    "schedule_next_run_text",
    "schedule_occurrences_around",
    "unsupported_automation_payload",
]
