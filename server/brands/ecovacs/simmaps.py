"""A small synthetic floorplan for `--simulate`.

This is deliberately fake: two rectangular rooms, a border, and two obstacle boxes. It
exists so the map overlay can be built and tested without touching a real home, and so the
simulator's replies exercise the same base64+zstd JSON path as the robot.

The geometry is in millimetres in the `getPos` frame; the simulated robot starts at
`(2000, 3000)`, inside room 1.
"""

from __future__ import annotations

import json
from typing import Any

from . import mapdata

SIM_MID = "1000000001"
SIM_NAME = "Simulated map"
SIM_ANGLE = 0
SIM_START = (2000, 3000)
SIM_STATION = (700, 5100)  # inside room 1; the charger pose returned by getPos
SIM_MTS = 1700000000

# Where a simulated room clean "finishes". The simulator is not a cleaning-model oracle;
# it only needs an observable end pose for the selected room.
SIM_ROOM_CENTRES = {1: (2000, 3000), 2: (5800, 3000)}

_OUTLINE = ["0;0,0,1;8000,0,1;8000,6000,1;0,6000,1;0,0,1"]
_ROOMS = [
    "1;400,400;3600,400;3600,5600;400,5600",
    "2;4000,400;7600,400;7600,5600;4000,5600",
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


def map_trace_reply() -> dict[str, Any]:
    return _reply(
        {
            "cleanId": "0",
            "mid": SIM_MID,
            "pointCount": 200,
            "tid": "0",
            "totalCount": 0,
            "traceStart": 0,
            "traceValue": "",
        }
    )
