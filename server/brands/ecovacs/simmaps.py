"""A small synthetic floorplan for `--simulate`.

This is deliberately fake: three rectangular rooms, a border, and two obstacle boxes. It
exists so the map overlay can be built and tested without touching a real home, and so the
simulator's replies exercise the same base64+zstd payload path as the robot.

The geometry is in millimetres in the `getPos` frame; the simulated robot starts inside
room 1. The room order (1, 2, 3) is also the simulator's saved-plan order, so a clean trace
through the room centres produces an executed-room order that can be matched to a plan.

The module also owns the simulator's read-only automation fixtures (two saved plans, two
schedules) and the deterministic clean-trace path builder; `simulated.py` is the stateful
link that exposes them on the wire.
"""

from __future__ import annotations

import json
import math
from typing import Any, Iterable, Sequence

from . import mapdata

SIM_MID = "1000000001"
SIM_NAME = "Simulated map"
SIM_ANGLE = 0
SIM_START = (2000, 3000)
SIM_STATION = (700, 5100)  # inside room 1; the charger pose returned by getPos
SIM_MTS = 1700000001  # bumped when the simulated geometry changes (invalidates map cache)

#: Room id -> centre, in map order (the order of `_ROOMS`, the room rows and the plans).
SIM_ROOM_CENTRES = {
    1: (2000, 3000),
    2: (5800, 1700),
    3: (5800, 4400),
}
SIM_ROOM_NAMES = {1: "Living room", 2: "Kitchen", 3: "Bedroom"}

#: The saved plans served by `getQuickCommand`, in reply order.
SIM_PLAN_QCID_DAILY = "9001"
SIM_PLAN_NAME_DAILY = "Sim Daily"
SIM_PLAN_QCID_DEEP = "9002"
SIM_PLAN_NAME_DEEP = "Sim Deep"
SIM_PLAN_DAILY_ROOMS: tuple[int, ...] = (1, 2, 3)
SIM_PLAN_DEEP_ROOMS: tuple[int, ...] = (3,)

#: The schedules served by `getSched_V2` (all local times; Sunday-first bitmaps).
SIM_SCHEDULE_DAILY = {
    "sid": "sim-1",
    "enable": 1,
    "hour": 9,
    "minute": 30,
    "repeat": "0111110",  # Mon-Fri
    "plan_qcid": SIM_PLAN_QCID_DAILY,
    "plan_name": SIM_PLAN_NAME_DAILY,
}
SIM_SCHEDULE_DEEP = {
    "sid": "sim-2",
    "enable": 0,
    "hour": 13,
    "minute": 0,
    "repeat": "0000001",  # Saturday
    "plan_qcid": SIM_PLAN_QCID_DEEP,
    "plan_name": SIM_PLAN_NAME_DEEP,
}

#: Clean-trace growth granularity: the simulated trace reveals this many points per stats tick.
#: (The contract's example is 24; the simulator reveals 48 so a 3-room demo plan shows
#: 1/3 -> 2/3 -> 3/3 inside a short UI/browser test while every room still dwells >= 60
#: points for the tracker's min-dwell visit filter.)
SIM_TRACE_POINTS_PER_TICK = 48
#: The deterministic in-room loop around each room centre: the real trace gives each planned
#: room hundreds of points, so the simulator must dwell long enough for the tracker's
#: min-dwell visit filter (>= 60 points in a room) to see a clean, not a doorway transit.
SIM_TRACE_LOOP_RADIUS_MM = 250
SIM_TRACE_LOOP_LAPS = 2
SIM_TRACE_STEP_MM = 60
#: Hard cap on the simulated trace length: a long-running demo/test keeps ticking stats but
#: stops revealing new trace points here, so `/api/trace` can never grow unbounded.
SIM_TRACE_MAX_POINTS = 8000

#: After the last planned room the simulated robot moves to this out-of-room "parking" point
#: (in the gap between room 1 and rooms 2/3) and stays there until the clean is stopped. That
#: is what lets the mission report the plan complete (all rooms done, no current room) while
#: the clean is still running; the measured trace similarly ends away from the first rooms.
SIM_TRACE_PARK = (3800, 4400)

_OUTLINE = ["0;0,0,1;8000,0,1;8000,6000,1;0,6000,1;0,0,1"]
_ROOMS = [
    "1;400,400;3600,400;3600,5600;400,5600",
    "2;4000,400;7600,400;7600,3000;4000,3000",
    "3;4000,3200;7600,3200;7600,5600;4000,5600",
]
_BLOCKS = [
    "1;1500,1500;2200,1500;2200,2200;1500,2200",
    "2;6000,4000;6800,4000;6800,4800;6000,4800",
]
_ROOM_ROWS = [
    [
        "1", "Living room", "0", "2", "1",
        str(SIM_ROOM_CENTRES[1][0]), str(SIM_ROOM_CENTRES[1][1]),
        "1-0-2", " ", "1", "0", "0",
    ],
    [
        "2", "Kitchen", "0", "1", "2",
        str(SIM_ROOM_CENTRES[2][0]), str(SIM_ROOM_CENTRES[2][1]),
        "1-0-2", " ", "1", "0", "0",
    ],
    [
        "3", "Bedroom", "0", "2", "3",
        str(SIM_ROOM_CENTRES[3][0]), str(SIM_ROOM_CENTRES[3][1]),
        "1-0-2", " ", "1", "0", "0",
    ],
]


def parse_free_clean_rooms(value: str) -> list[int]:
    """Known room ids in a freeClean value such as ``"1,2"`` or ``"1,1;1,2"``.

    Pairs are ``<count>,<room>`` and may repeat rooms; keep the first occurrence only.
    """
    rooms: list[int] = []
    for pair in str(value or "").split(";"):
        parts = [part.strip() for part in pair.split(",")]
        if len(parts) != 2:
            continue
        try:
            int(parts[0])
            room = int(parts[1])
        except ValueError:
            continue
        if room in SIM_ROOM_CENTRES and room not in rooms:
            rooms.append(room)
    return rooms


def parse_free_clean_room(value: str) -> int | None:
    """First known room id in a freeClean value, or None."""
    rooms = parse_free_clean_rooms(value)
    return rooms[0] if rooms else None


# --------------------------------------------------------------------------------------
# reply envelopes
# --------------------------------------------------------------------------------------
def _reply(data: dict[str, Any]) -> dict[str, Any]:
    return {
        "ret": "ok",
        "body": {"code": 0, "data": data, "msg": "ok"},
        "header": {"fwVer": "sim", "ver": "0.0.1"},
    }


def _empty_slot(index: int) -> dict[str, Any]:
    return {
        "angle": 0,
        "backupId": "0",
        "built": 0,
        "index": index,
        "isFastBuilding": 0,
        "lock": 0,
        "mid": "0",
        "mts": 0,
        "name": "",
        "show": 0,
        "status": 1,
        "userOprated": 0,
        "userSetting": {"blockFallDetection": 1},
        "userUsing": 0,
        "using": 0,
    }


def cached_map_info_reply() -> dict[str, Any]:
    active = {
        "angle": SIM_ANGLE,
        "backupId": "42",
        "built": 1,
        "index": 0,
        "isFastBuilding": 0,
        "lock": 0,
        "mid": SIM_MID,
        "mts": SIM_MTS,
        "name": SIM_NAME,
        "show": 1,
        "status": 0,
        "userOprated": 1,
        "userSetting": {"blockFallDetection": 0},
        "userUsing": 1,
        "using": 1,
    }
    return _reply({"enable": 0, "info": [active, *(_empty_slot(i) for i in (1, 2, 3))]})


def map_info_reply() -> dict[str, Any]:
    layers = [["1", *_OUTLINE], ["2", *_ROOMS], ["6", *_BLOCKS]]
    raw = json.dumps(layers, separators=(",", ":")).encode("utf-8")
    return _reply(
        {
            "batid": "sim",
            "index": "1",
            "info": mapdata.encode_payload(layers),
            "infoSize": len(raw),
            "mid": SIM_MID,
            "msgid": "",
            "outlineComplete": 1,
            "outlineVer": "1",
            "serial": "1",
            "type": "0",
            "using": 1,
        }
    )


def map_set_reply(set_type: str = "ar") -> dict[str, Any]:
    if set_type != "ar":
        rows: list[Any] = []
    else:
        rows = _ROOM_ROWS
    raw = json.dumps(rows, separators=(",", ":")).encode("utf-8")
    return _reply(
        {
            "batid": "sim",
            "infoSize": len(raw),
            "mid": SIM_MID,
            "msid": "1",
            "subsets": mapdata.encode_payload(rows),
            "type": set_type,
        }
    )


# --------------------------------------------------------------------------------------
# read-only automation fixtures (schedules / saved plans)
# --------------------------------------------------------------------------------------
def plan_content(room_ids: Iterable[int], count: int = 1) -> str:
    """A plan `content` value: one `,`-separated entry per room, in plan order."""
    return ";".join(f"1,{int(room)},,{int(count)},0,15,0,0,0" for room in room_ids)


def _plan_object(
    *, qcid: str, name: str, icon: str, rooms: Sequence[int], count: int = 1
) -> dict[str, Any]:
    return {
        "qcid": qcid,
        "name": name,
        "icon": icon,
        "mid": SIM_MID,
        "fromAiRecommend": 1,
        "state": 0,
        "type": 1,
        "content": plan_content(rooms, count),
    }


def quick_command_reply() -> dict[str, Any]:
    """`getQuickCommand` reply: one map group with the two saved plans (§1.2 shape)."""
    return _reply(
        [
            {
                "array": [
                    _plan_object(
                        qcid=SIM_PLAN_QCID_DAILY,
                        name=SIM_PLAN_NAME_DAILY,
                        icon="map-customize-daily",
                        rooms=SIM_PLAN_DAILY_ROOMS,
                    ),
                    _plan_object(
                        qcid=SIM_PLAN_QCID_DEEP,
                        name=SIM_PLAN_NAME_DEEP,
                        icon="map-customize-sweepdrag",
                        rooms=SIM_PLAN_DEEP_ROOMS,
                    ),
                ],
                "mid": SIM_MID,
                "sort": "",
                "supportBatchDel": 1,
            }
        ]
    )


def _schedule_content(plan_name: str, plan_qcid: str) -> dict[str, str]:
    inner = {
        "content": {
            "entrust": 0,
            "name": plan_name,
            "type": "qcClean",
            "value": plan_qcid,
        },
        "router": "plan",
    }
    return {"jsonStr": json.dumps(inner, separators=(",", ":")), "name": "clean"}


def _schedule_object(spec: dict[str, Any]) -> dict[str, Any]:
    return {
        "content": _schedule_content(spec["plan_name"], spec["plan_qcid"]),
        "enable": int(spec["enable"]),
        "hour": int(spec["hour"]),
        "minute": int(spec["minute"]),
        "index": 0,
        "mid": SIM_MID,
        "mapNickName": SIM_NAME,
        "repeat": str(spec["repeat"]),
        "sid": str(spec["sid"]),
        "state": 0,
        "supportBatchDel": 1,
        "trigger": "app",
    }


def sched_reply() -> dict[str, Any]:
    """`getSched_V2` reply: enabled Mon-Fri 09:30 and disabled Sat 13:00 (§1.1 shape)."""
    return _reply(
        [_schedule_object(SIM_SCHEDULE_DAILY), _schedule_object(SIM_SCHEDULE_DEEP)]
    )


def timezone_reply(code: str = "Europe/Berlin", tzm: int = 60) -> dict[str, Any]:
    """`getTimeZone` reply (verified read-only: `data.code` is the IANA zone, `tzm` minutes)."""
    return _reply({"code": code, "isReset": 0, "tzm": int(tzm)})


def run_stats_reply(
    *,
    area: float = 0.0,
    time_s: int = 0,
    start: float | None = None,
    clean_id: str | None = None,
    clean_type: str = "",
) -> dict[str, Any]:
    """Raw `getStats` reply: the last run's area/time plus its `start`/`cid` identity."""
    return _reply(
        {
            "aiopen": 1,
            "aitypes": [],
            "area": area,
            "avoidCount": 0,
            "cid": clean_id or "0",
            "enablePowerMop": 0,
            "powerMopType": 1,
            "res": "sim",
            "start": "" if start is None else str(int(start)),
            "stopReason": "",
            "time": int(time_s),
            "type": clean_type,
        }
    )


def work_state_reply(
    trigger: str = "app",
    robot_state: str = "idle",
    station_state: str = "idle",
    *,
    paused: int = 0,
) -> dict[str, Any]:
    """Raw `getWorkState` reply, including `robotState.trigger` (the mission source)."""
    return _reply(
        {
            "paused": int(paused),
            "robotState": {"state": robot_state, "trigger": trigger},
            "stationState": {"state": station_state, "trigger": "app"},
        }
    )


# --------------------------------------------------------------------------------------
# clean trace
# --------------------------------------------------------------------------------------
def _segment_points(
    start: tuple[int, int], end: tuple[int, int], step_mm: int
) -> list[tuple[int, int]]:
    """Points from `start` (exclusive) to `end` (inclusive) in ~`step_mm` steps."""
    dx, dy = end[0] - start[0], end[1] - start[1]
    length = math.hypot(dx, dy)
    if length <= 0:
        return []
    count = max(1, int(math.ceil(length / max(1, step_mm))))
    return [
        (
            int(round(start[0] + dx * index / count)),
            int(round(start[1] + dy * index / count)),
        )
        for index in range(1, count + 1)
    ]


def _loop_points(
    centre: tuple[int, int], radius: int, step_mm: int, laps: int = 1
) -> list[tuple[int, int]]:
    """A deterministic square loop around a room centre (starts/ends at the centre)."""
    x, y = centre
    corners = [
        (x - radius, y - radius),
        (x + radius, y - radius),
        (x + radius, y + radius),
        (x - radius, y + radius),
    ]
    points: list[tuple[int, int]] = [(x, y)]
    previous = (x, y)
    for _ in range(max(1, int(laps))):
        for corner in corners:
            points.extend(_segment_points(previous, corner, step_mm))
            previous = corner
    points.extend(_segment_points(previous, (x, y), step_mm))
    return points


def trace_path(
    start: tuple[int, int],
    room_ids: Sequence[int],
    *,
    step_mm: int = SIM_TRACE_STEP_MM,
    loop_radius_mm: int = SIM_TRACE_LOOP_RADIUS_MM,
    loop_laps: int = SIM_TRACE_LOOP_LAPS,
    park: tuple[int, int] | None = SIM_TRACE_PARK,
) -> list[tuple[int, int, bool]]:
    """The deterministic simulated clean path: per room, transit + in-room dwell loop.

    The real trace gives every planned room a long dwell (hundreds of points), so the
    simulated one dwells with a deterministic square loop around each room centre; a short
    transit in between is the doorway crossing the mission tracker's min-dwell filter must
    ignore. The first point of every new sub-path is a pen-up (``connected=False``), so the
    decoded trace exercises the `connected` flag. The path ends with a short transit to an
    out-of-room parking point so a completed plan stops being "current" while the clean is
    still running (the UI can show all rooms done).
    """
    # The cleaned path starts in the first cleaned room (or at the current pose when a run
    # has no named rooms): starting from the dock would falsely "clean" the transit rooms.
    centres: list[tuple[int, int]] = []
    for room_id in room_ids:
        centre = SIM_ROOM_CENTRES.get(int(room_id))
        if centre is not None and (not centres or centre != centres[-1]):
            centres.append(centre)
    if not centres:
        centres = [(int(start[0]), int(start[1]))]

    points: list[tuple[int, int, bool]] = []
    previous_centre: tuple[int, int] | None = None
    for index, centre in enumerate(centres):
        if index > 0 and previous_centre is not None:
            leg = _segment_points(previous_centre, centre, step_mm)
            for position, point in enumerate(leg):
                points.append((point[0], point[1], position != 0))
        loop = _loop_points(centre, loop_radius_mm, step_mm, loop_laps)
        # The loop starts and ends at the centre; skip a duplicate when the transit ended
        # exactly there, and pen-up only for the very first point of a new sub-path.
        skip = (
            1
            if points
            and points[-1][0] == loop[0][0]
            and points[-1][1] == loop[0][1]
            else 0
        )
        for position, point in enumerate(loop[skip:]):
            connected = not (position == 0 and skip == 0 and index > 0 and not points)
            points.append((point[0], point[1], connected))
        previous_centre = centre

    if park is not None and (centres[-1][0], centres[-1][1]) != (int(park[0]), int(park[1])):
        leg = _segment_points(centres[-1], (int(park[0]), int(park[1])), step_mm)
        for position, point in enumerate(leg):
            points.append((point[0], point[1], position != 0))
    return points


#: The raw `getMapTrace` int16 record unit: centimetres (10 mm), measured on the T90.
#: The simulator builds points in canonical millimetres and encodes raw = mm / 10, exactly
#: the inverse of the production parser's `raw * 10`.
SIM_TRACE_RAW_UNIT_MM = 10


def trace_reply(
    *,
    clean_id: str | None = None,
    trace_id: str | None = None,
    points: Sequence[tuple[int, int, bool]] = (),
    start: int = 0,
    page_size: int = 200,
) -> dict[str, Any]:
    """One `getMapTrace` page: base64+compressed 5-byte raw records of the requested slice.

    `points` are canonical millimetres; the wire carries them divided by
    `SIM_TRACE_RAW_UNIT_MM` (the robot's 10 mm trace unit). The runtime decoder accepts both
    zstd and LZMA pages; the simulator uses zstd just as the map payloads do.
    """
    start = max(0, int(start))
    page_size = max(1, int(page_size))
    page = list(points)[start : start + page_size]
    raw = [
        (
            int(round(int(x) / SIM_TRACE_RAW_UNIT_MM)),
            int(round(int(y) / SIM_TRACE_RAW_UNIT_MM)),
            bool(connected),
        )
        for x, y, connected in page
    ]
    return _reply(
        {
            "cleanId": clean_id or "0",
            "mid": SIM_MID,
            "pointCount": page_size,
            "tid": trace_id or "0",
            "totalCount": len(points),
            "traceStart": start,
            "traceValue": mapdata.encode_trace_points(raw) if raw else "",
        }
    )


def map_trace_reply() -> dict[str, Any]:
    """The documented empty trace (no run yet), kept for direct fixture use."""
    return trace_reply()


__all__ = [
    "SIM_MID",
    "SIM_NAME",
    "SIM_PLAN_DAILY_ROOMS",
    "SIM_PLAN_DEEP_ROOMS",
    "SIM_PLAN_NAME_DAILY",
    "SIM_PLAN_NAME_DEEP",
    "SIM_PLAN_QCID_DAILY",
    "SIM_PLAN_QCID_DEEP",
    "SIM_ROOM_CENTRES",
    "SIM_ROOM_NAMES",
    "SIM_SCHEDULE_DAILY",
    "SIM_SCHEDULE_DEEP",
    "SIM_START",
    "SIM_STATION",
    "SIM_TRACE_MAX_POINTS",
    "SIM_TRACE_POINTS_PER_TICK",
    "SIM_TRACE_RAW_UNIT_MM",
    "timezone_reply",
    "cached_map_info_reply",
    "map_info_reply",
    "map_set_reply",
    "map_trace_reply",
    "parse_free_clean_room",
    "parse_free_clean_rooms",
    "plan_content",
    "quick_command_reply",
    "run_stats_reply",
    "sched_reply",
    "trace_path",
    "trace_reply",
    "work_state_reply",
]
