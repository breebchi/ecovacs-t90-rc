"""Read-only Ecovacs parsers for schedules, saved plans, the run trigger and the clean trace.

The gateway never writes a schedule or a plan: this module decodes the three `get*` replies
the current firmware actually answers (measured read-only on a T90 PRO OMNI, fw 1.103.0):

* ``getSched_V2`` ``{"type": 1}`` -> ``data`` is a list of schedule objects. The plan reference
  is a JSON *string* (``content.jsonStr``) whose ``content.value`` is the plan qcid; the
  ``repeat`` field is a 7-character bitmap, **index 0 = Sunday** (``"0111110"`` = Mon-Fri).
* ``getQuickCommand`` ``{"type": "1"}`` -> ``data`` is a list of map groups, each with an
  ``array`` of plan objects. A plan's ``content`` is ``;``-separated room entries whose field
  1 is the room id, field 3 the repeat count and the rest opaque settings; the entry order is
  the plan order (the order the robot cleans the rooms).
* ``getMapTrace`` ``{"pointCount": 200, "traceStart": N}`` -> one page of the cleaned path as
  base64+compressed 5-byte records, decoded by ``.mapdata.decode_trace`` (flags bit 7 =
  pen-up). The raw int16 coordinates are **centimetres** (10 mm units), measured on the T90;
  this parser converts them to millimetres so canonical `TracePoint`s share the map/`getPos`
  frame (``x_mm = raw_x * 10``, no offset, no y-flip).
* ``getTimeZone`` -> ``data.code`` is the robot's IANA timezone (``"Europe/Berlin"``), which is
  the zone the schedule hour/minute are expressed in.

Every parser is defensive: the robot is the source of truth and firmware variants are
expected, so missing/opaque fields are tolerated (they become ``None``) rather than making
the whole panel fail. Shape violations that make a reply useless raise
:class:`AutomationDataError`.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Mapping

from server.robot.automation import (
    CleanPlan,
    CleanTrace,
    PlanRoom,
    RunStats,
    Schedule,
    TracePoint,
)

from . import mapdata
from .replies import reply_body

_LOGGER = logging.getLogger("ecovacs.automation")

#: Page size requested for `getMapTrace` (deebot-client uses 200; the reply echoes it).
TRACE_PAGE_SIZE = 200
#: Safety bound: never paginate more than this many pages in one read (~50k points).
MAX_TRACE_PAGES = 250

#: The raw `getMapTrace` int16 coordinates are 10 mm units (centimetres), measured on the T90
#: (protocol findings §5.1: a ×10 reading puts the path inside the floorplan with a ~190 mm
#: wall inset and ~100 mm point spacing). `mapdata.decode_trace` stays a raw-record decoder;
#: this parser is where the canonical millimetres are produced.
TRACE_RAW_UNIT_MM = 10


class AutomationDataError(ValueError):
    """A schedule/plan/trace reply does not match the documented shape."""


# --------------------------------------------------------------------------------------
# scalar helpers
# --------------------------------------------------------------------------------------
def _as_int(value: Any) -> int | None:
    """A wire number as int, tolerating numeric strings; None when unusable."""
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        try:
            return int(float(str(value).strip()))
        except (TypeError, ValueError):
            return None


def _as_float(value: Any) -> float | None:
    """A wire number as float, tolerating numeric strings; None when unusable."""
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        try:
            return float(str(value).strip())
        except (TypeError, ValueError):
            return None


def _as_text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _as_bool(value: Any, *, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    number = _as_int(value)
    if number is not None:
        return number != 0
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return default


def _as_param(value: Any) -> Any:
    """One raw plan field: empty -> None, numeric-looking -> number, else the raw string."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return int(text)
    except ValueError:
        pass
    try:
        return float(text)
    except ValueError:
        return text


def _reply_data(reply: Any) -> Any:
    return reply_body(reply).get("data")


# --------------------------------------------------------------------------------------
# getWorkState (trigger)
# --------------------------------------------------------------------------------------
def parse_trigger(reply: Any) -> str | None:
    """`data.robotState.trigger` ("schedule" / "app"), or None when not reported.

    The gateway reads the raw `getWorkState` reply on purpose: the deebot-client typed read
    would publish events, and these reads must not change the canonical event stream.
    """
    data = _reply_data(reply)
    if not isinstance(data, Mapping):
        return None
    robot_state = data.get("robotState")
    if not isinstance(robot_state, Mapping):
        return None
    return _as_text(robot_state.get("trigger"))


# --------------------------------------------------------------------------------------
# getTimeZone (schedule local timezone)
# --------------------------------------------------------------------------------------
def parse_timezone(reply: Any) -> str | None:
    """`data.code` from `getTimeZone`: the robot's IANA timezone (e.g. "Europe/Berlin").

    Schedule hour/minute are robot-local wall-clock time, so the hub's next-run arithmetic
    needs this zone; an absent/invalid value falls back to the server-local zone there.
    """
    data = _reply_data(reply)
    if not isinstance(data, Mapping):
        return None
    return _as_text(data.get("code"))


# --------------------------------------------------------------------------------------
# getStats (last-run identity/stats)
# --------------------------------------------------------------------------------------
def parse_run_stats(reply: Any) -> RunStats | None:
    """`data` of a raw `getStats` read as canonical `RunStats`.

    Measured T90 reply: `{"area": 47, "time": 4380, "cid": "474902523",
    "start": "1793694743", "type": ""}`. `start` is the authoritative run start (epoch
    seconds) and `cid` equals `getMapTrace.cleanId`; both are what the mission model needs to
    adopt a finished run when the gateway starts while the robot is idle. An absent/zero
    identity (docked before the first run) degrades to None.
    """
    data = _reply_data(reply)
    if not isinstance(data, Mapping):
        return None
    area = _as_float(data.get("area"))
    time_s = _as_int(data.get("time"))
    start = _as_float(data.get("start"))
    if start is not None and start <= 0:
        start = None
    clean_id = _as_text(data.get("cid"))
    if clean_id in {"", "0"}:
        clean_id = None
    if area is None and time_s is None and start is None and clean_id is None:
        return None
    return RunStats(area=area, time_s=time_s, start=start, clean_id=clean_id)


# --------------------------------------------------------------------------------------
# getSched_V2 (schedules)
# --------------------------------------------------------------------------------------
def _parse_weekdays(repeat: Any) -> tuple[bool, ...]:
    """The 7-character Sunday-first `repeat` bitmap as seven booleans.

    A missing/short bitmap is padded with False; any other character than ``1`` counts as
    "day not selected", so an unknown firmware spelling degrades to one-off instead of
    claiming a schedule runs on days it does not.
    """
    text = str(repeat) if isinstance(repeat, str) else ""
    return tuple(char == "1" for char in text[:7].ljust(7, "0"))


def _parse_schedule_content(entry: Mapping[str, Any]) -> tuple[str | None, str | None]:
    """The plan qcid/name embedded as a JSON string in `content.jsonStr`."""
    content = entry.get("content")
    if not isinstance(content, Mapping):
        return None, None
    raw = content.get("jsonStr")
    if not isinstance(raw, str) or not raw.strip():
        return None, None
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, TypeError, ValueError):
        _LOGGER.debug("ignoring unreadable schedule content.jsonStr: %r", raw[:200])
        return None, None
    if not isinstance(parsed, Mapping):
        return None, None
    inner = parsed.get("content")
    if not isinstance(inner, Mapping):
        return None, None
    return _as_text(inner.get("value")), _as_text(inner.get("name"))


def parse_schedule(entry: Any) -> Schedule | None:
    """One `getSched_V2.data[]` entry as a `Schedule`, or None when it has no usable sid."""
    if not isinstance(entry, Mapping):
        return None
    sid = _as_text(entry.get("sid"))
    if sid is None:
        return None
    plan_qcid, plan_name = _parse_schedule_content(entry)
    weekdays = _parse_weekdays(entry.get("repeat"))
    hour = _as_int(entry.get("hour"))
    minute = _as_int(entry.get("minute"))
    return Schedule(
        sid=sid,
        enabled=_as_bool(entry.get("enable"), default=True),
        hour=0 if hour is None else hour,
        minute=0 if minute is None else minute,
        weekdays=weekdays,
        # "0000000" = one-off / no day selected (docs: repeat bitmap, Sunday first).
        only_once=not any(weekdays),
        plan_qcid=plan_qcid,
        plan_name=plan_name,
        mid=_as_text(entry.get("mid")),
        map_name=_as_text(entry.get("mapNickName")),
        state=_as_int(entry.get("state")),
        trigger=_as_text(entry.get("trigger")),
    )


def parse_schedules(reply: Any) -> tuple[Schedule, ...]:
    """Every schedule in a `getSched_V2` reply, in reply order (empty on a missing list)."""
    data = _reply_data(reply)
    if not isinstance(data, list):
        return ()
    schedules = []
    for entry in data:
        schedule = parse_schedule(entry)
        if schedule is not None:
            schedules.append(schedule)
    return tuple(schedules)


# --------------------------------------------------------------------------------------
# getQuickCommand (saved plans)
# --------------------------------------------------------------------------------------
def parse_plan_room(entry: Any) -> PlanRoom | None:
    """One room entry of a plan's `content`, or None when it has no usable room id.

    Wire format: `,`-separated fields, split **keeping empty fields** (field 2 is legitimately
    `""`); field 1 is the room id and field 3 the repeat count. Fields 4-6 are per-room
    settings whose meaning is not measured, so `params` keeps the raw string fields after the
    room id verbatim (types/meaning are a brand detail the gateway never interprets).
    """
    if not isinstance(entry, str):
        return None
    text = entry.strip()
    if not text:
        return None
    fields = text.split(",")
    if len(fields) < 2:
        return None
    room_id = _as_int(fields[1])
    if room_id is None:
        return None
    count = _as_int(fields[3]) if len(fields) > 3 else None
    return PlanRoom(
        room_id=room_id,
        count=count,
        params=tuple(fields[2:]),
    )


def parse_plan(entry: Any, *, fallback_mid: str | None = None) -> CleanPlan | None:
    """One plan object as a `CleanPlan` (None when it has no usable qcid)."""
    if not isinstance(entry, Mapping):
        return None
    qcid = _as_text(entry.get("qcid"))
    if qcid is None:
        return None
    content = entry.get("content")
    rooms: list[PlanRoom] = []
    if isinstance(content, str) and content.strip():
        for segment in content.split(";"):
            room = parse_plan_room(segment)
            if room is not None:
                rooms.append(room)
    return CleanPlan(
        qcid=qcid,
        name=_as_text(entry.get("name")) or "",
        mid=_as_text(entry.get("mid")) or fallback_mid,
        icon=_as_text(entry.get("icon")),
        from_ai_recommend=_as_bool(entry.get("fromAiRecommend")),
        state=_as_int(entry.get("state")),
        rooms=tuple(rooms),
    )


def parse_plans(reply: Any) -> tuple[CleanPlan, ...]:
    """Every saved plan in a `getQuickCommand` reply, preserving group/plan order.

    The reply is a list of map groups (`{"array": [...], "mid", "supportBatchDel", "sort"}`);
    a firmware variant that returns the plan list directly is accepted too.
    """
    data = _reply_data(reply)
    if not isinstance(data, list):
        return ()
    plans: list[CleanPlan] = []
    for group in data:
        if isinstance(group, Mapping):
            fallback_mid = _as_text(group.get("mid"))
            array = group.get("array")
        else:
            fallback_mid = None
            array = group if isinstance(group, list) else None
        if not isinstance(array, list):
            continue
        for entry in array:
            plan = parse_plan(entry, fallback_mid=fallback_mid)
            if plan is not None:
                plans.append(plan)
    return tuple(plans)


# --------------------------------------------------------------------------------------
# getMapTrace (cleaned path)
# --------------------------------------------------------------------------------------
def parse_trace_page(reply: Any) -> dict[str, Any]:
    """Decode one `getMapTrace` page into the fields the pagination loop needs.

    Returns a mapping with `clean_id`, `mid`, `trace_id`, `total_count`, `trace_start`,
    `page_size` and `points` (a tuple of `TracePoint`). An empty `traceValue` is a valid
    "no run" answer and decodes to an empty point list.
    """
    data = _reply_data(reply)
    if not isinstance(data, Mapping):
        raise AutomationDataError("getMapTrace reply has no data object")
    clean_id = _as_text(data.get("cleanId"))
    if clean_id == "0":
        clean_id = None  # the firmware's "no run" placeholder
    mid = _as_text(data.get("mid"))
    trace_id = _as_text(data.get("tid"))
    total = _as_int(data.get("totalCount")) or 0
    start = _as_int(data.get("traceStart")) or 0
    page_size = _as_int(data.get("pointCount")) or TRACE_PAGE_SIZE
    if page_size <= 0:
        page_size = TRACE_PAGE_SIZE
    trace_value = data.get("traceValue")
    try:
        decoded = mapdata.decode_trace(
            trace_value if isinstance(trace_value, str) else None,
            start=start,
            total=total,
        )
    except mapdata.MapDataError as exc:
        raise AutomationDataError(f"getMapTrace payload could not be decoded: {exc}") from exc
    points = tuple(
        TracePoint(
            x=int(point["x"]) * TRACE_RAW_UNIT_MM,
            y=int(point["y"]) * TRACE_RAW_UNIT_MM,
            connected=bool(point["connected"]),
        )
        for point in decoded["points"]
    )
    return {
        "clean_id": clean_id,
        "mid": mid,
        "trace_id": trace_id,
        "total_count": total,
        "trace_start": start,
        "page_size": page_size,
        "points": points,
    }


def build_trace(
    first: Mapping[str, Any],
    pages: list[Mapping[str, Any]] | None = None,
    *,
    total_count: int | None = None,
) -> CleanTrace:
    """Merge the first trace page with any following pages into one `CleanTrace`.

    `total_count` overrides the first page's total when the robot grew the trace while the
    gateway was paging it (the last page then reports the larger authoritative count).
    """
    points: list[TracePoint] = list(first.get("points") or ())
    for page in pages or ():
        points.extend(page.get("points") or ())
    if total_count is None:
        total_count = int(first.get("total_count") or 0)
    return CleanTrace(
        mid=first.get("mid"),
        clean_id=first.get("clean_id"),
        trace_id=first.get("trace_id"),
        total_count=int(total_count),
        points=tuple(points),
    )


def can_append(previous: CleanTrace | None, first: Mapping[str, Any]) -> bool:
    """Whether a page-1 read can be continued from `previous` instead of re-read.

    Only the *same* run with a growing (or unchanged) total can be appended. A changed
    `clean_id`, a smaller total (the robot reset its trace) or a previous trace that was not
    complete forces a full read.
    """
    if previous is None or not isinstance(previous, CleanTrace):
        return False
    if previous.clean_id != first.get("clean_id"):
        return False
    if previous.total_count <= 0:
        return False
    if int(first.get("total_count") or 0) < previous.total_count:
        return False
    return len(previous.points) >= previous.total_count


__all__ = [
    "AutomationDataError",
    "MAX_TRACE_PAGES",
    "TRACE_PAGE_SIZE",
    "TRACE_RAW_UNIT_MM",
    "build_trace",
    "can_append",
    "parse_plan",
    "parse_plan_room",
    "parse_plans",
    "parse_run_stats",
    "parse_schedule",
    "parse_schedules",
    "parse_timezone",
    "parse_trace_page",
    "parse_trigger",
]
