"""A fake robot link for `--simulate`: no account, no cloud, no risk.

The simulator is deliberately not a protocol oracle. It models the observable behaviour the
UI, tests and docs rely on: a pulse-like `move`, a return that is visible before docking, a
station cycle with fixed timings, room-centre jumps after a room clean, and the same native
deebot-client events the real link produces.

Because it is a `RobotLink` (not a driver), the real `EcovacsDriver` and the canonical
`EventBus` sit in front of it exactly as they do for the cloud link: simulation exercises
the production translation path, not a parallel one.

**Turns are intentionally not modelled.** The old simulator only ever changed the pose for
the legacy `SpinLeft` / `SpinRight` / `trunAround` acts; the T90 wire acts this driver sends
(`turnLeft` / `turnRight` / `turnAround`) were accepted and ignored, so turns produced no
pose change. That observable behaviour is preserved on purpose — `tests/smoke_test.py` and
the documented demo flows depend on it, and "fixing" it here would hide the real robot's
turn mechanics instead of showing them.
"""

from __future__ import annotations

import asyncio
import math
import time
from typing import Any

from deebot_client.events import (
    AvailabilityEvent,
    BatteryEvent,
    Position,
    PositionsEvent,
    StateEvent,
    StationEvent,
    StatsEvent,
    WorkMode,
    WorkModeEvent,
)
from deebot_client.events.station import State as StationState
from deebot_client.rs.map import PositionType

from . import simmaps


#: The acts the old simulator actually modelled: a closed set from the older dialect. T90
#: turn acts fall through to the default "ok" reply without touching the pose (see above).
_MODELLED_MOVE_ACTS = frozenset(
    {"forward", "backward", "SpinLeft", "SpinRight", "trunAround", "stop"}
)


class SimulatedLink:
    """Fake robot link. Emits the same native deebot-client events as the old transport."""

    simulated = True

    # Observable, deterministic station behaviour; these timings are part of the activity
    # contract (see .tmp/activity-contract.md) and the smoke/browser checks rely on them.
    STATS_TICK_S = 2.5
    STATION_ACTION_S = 3.0
    RETURN_S = 1.0
    STATION_CYCLE: tuple[tuple[StationState, float], ...] = (
        (StationState.EMPTYING_DUSTBIN, 1.5),
        (StationState.WASHING_MOP, 1.5),
        (StationState.DRYING_MOP, 2.5),
    )

    def __init__(self) -> None:
        self._subs: dict[type, list[Any]] = {}
        self._x, self._y = (float(value) for value in simmaps.SIM_START)
        self._heading = 90.0
        self._moving: str | None = None
        self._moving_until = 0.0
        self._speed_mm_s = 300.0
        self._turn_deg_s = 60.0
        self._pulse_s = 3.0
        self._task: asyncio.Task[Any] | None = None
        self._stats_task: asyncio.Task[Any] | None = None
        self._station_task: asyncio.Task[Any] | None = None
        self._return_task: asyncio.Task[Any] | None = None
        # Static identity: a simulated robot knows who it is before it starts.
        self.device_class: str | None = "twunby"
        self.device_info: dict[str, Any] = {
            "did": "sim-" + "0" * 8,
            "name": "DEEBOT T90 PRO OMNI (simulated)",
            "class": "twunby",
            "model": "SIMULATED",
            "ui_logic": "pascal_ww_h_pascalh5",
            "profile_supported": True,
        }

    async def start(self) -> None:
        self._task = asyncio.create_task(self._loop())
        await self._emit(BatteryEvent(88))
        await self._emit(StateEvent("idle"))
        await self._emit(WorkModeEvent(WorkMode.VACUUM))
        await self._emit_positions()
        await self._emit(AvailabilityEvent(available=True))
        await self._emit(StationEvent(StationState.IDLE))

    async def stop(self) -> None:
        tasks = [
            task
            for task in (self._task, self._stats_task, self._station_task, self._return_task)
            if task is not None
        ]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._task = self._stats_task = self._station_task = self._return_task = None

    async def _emit(self, event: Any) -> None:
        for callback in self._subs.get(type(event), []):
            await callback(event)

    async def _emit_positions(self) -> None:
        await self._emit(
            PositionsEvent(
                positions=[
                    Position(
                        type=PositionType.DEEBOT,
                        x=int(self._x),
                        y=int(self._y),
                        a=int(self._heading),
                    ),
                    Position(
                        type=PositionType.CHARGER,
                        x=int(simmaps.SIM_STATION[0]),
                        y=int(simmaps.SIM_STATION[1]),
                        a=0,
                    ),
                ]
            )
        )

    # -- simulated autonomous behaviour -------------------------------------------------
    def _cancel_stats(self) -> None:
        if self._stats_task is not None and not self._stats_task.done():
            self._stats_task.cancel()
        self._stats_task = None

    def _cancel_station(self) -> None:
        if self._station_task is not None and not self._station_task.done():
            self._station_task.cancel()
        self._station_task = None

    def _start_stats(self, clean_type: str) -> None:
        self._cancel_stats()
        self._stats_task = asyncio.create_task(self._stats_loop(clean_type))

    async def _stats_loop(self, clean_type: str) -> None:
        """A plausible getStats/onStats stream: area and time only ever grow.

        `StatsEvent.time` is in **seconds** (deebot-client's HA sensor divides by 60 for its
        minutes sensor; measured on the real T90: 1260 s = 21 min), so a tick adds a minute of
        cleaning time as 60 s.
        """
        area = 0.0
        seconds = 0
        try:
            while True:
                await asyncio.sleep(self.STATS_TICK_S)
                area = round(area + 2.5, 1)
                seconds += 60
                await self._emit(StatsEvent(area=area, time=seconds, type=clean_type))
        finally:
            if self._stats_task is asyncio.current_task():
                self._stats_task = None

    def _start_station_cycle(self) -> None:
        self._cancel_station()
        self._station_task = asyncio.create_task(self._station_loop())

    async def _station_loop(self) -> None:
        """emptying_dustbin 1.5 s -> washing_mop 1.5 s -> drying_mop 2.5 s -> idle."""
        try:
            for state, delay in self.STATION_CYCLE:
                await self._emit(StationEvent(state))
                await asyncio.sleep(delay)
            await self._emit(StationEvent(StationState.IDLE))
        finally:
            if self._station_task is asyncio.current_task():
                self._station_task = None

    def _start_station_action(self, state: StationState) -> None:
        self._cancel_station()
        self._station_task = asyncio.create_task(self._station_action_loop(state))

    async def _station_action_loop(self, state: StationState) -> None:
        """A raw stationAction (act: 1, type: N) runs for a few seconds, then idles."""
        try:
            await self._emit(StationEvent(state))
            await asyncio.sleep(self.STATION_ACTION_S)
            await self._emit(StationEvent(StationState.IDLE))
        finally:
            if self._station_task is asyncio.current_task():
                self._station_task = None

    def _cancel_return(self) -> None:
        if self._return_task is not None and not self._return_task.done():
            self._return_task.cancel()
        self._return_task = None

    def _start_return(self) -> None:
        """Return + dock in the background, like a real robot (the RCP reply is immediate)."""
        self._cancel_return()
        self._cancel_stats()
        self._moving = None
        self._return_task = asyncio.create_task(self._return_loop())

    async def _return_loop(self) -> None:
        """returning -> dock -> station cycle; background so /api/state can observe it."""
        try:
            await self._emit(StateEvent("returning"))
            await asyncio.sleep(self.RETURN_S)  # keeps "returning" observable
            self._x, self._y = (float(value) for value in simmaps.SIM_STATION)
            self._heading = 0.0
            await self._emit_positions()
            await self._emit(StateEvent("docked"))
            self._start_station_cycle()
        finally:
            if self._return_task is asyncio.current_task():
                self._return_task = None

    async def _loop(self) -> None:
        last = time.monotonic()
        while True:
            await asyncio.sleep(0.1)
            now = time.monotonic()
            dt = now - last
            last = now
            if self._moving is None:
                continue
            if now >= self._moving_until:
                # A real `move` command is a discrete pulse that ends by itself.
                self._moving = None
                await self._emit(StateEvent("idle"))
                continue
            if self._moving in {"forward", "backward"}:
                sign = 1 if self._moving == "forward" else -1
                rad = math.radians(self._heading)
                self._x += sign * self._speed_mm_s * dt * math.cos(rad)
                self._y += sign * self._speed_mm_s * dt * math.sin(rad)
            else:
                sign = 1 if self._moving in {"SpinLeft", "trunAround"} else -1
                self._heading = (self._heading + sign * self._turn_deg_s * dt) % 360
            await self._emit_positions()

    def on(self, event_type: type, callback: Any) -> Any:
        handlers = self._subs.setdefault(event_type, [])
        handlers.append(callback)

        def unsubscribe() -> None:
            handlers.remove(callback)

        return unsubscribe

    async def send_map(self, rcp: str, body: Any = None) -> dict[str, Any]:
        await asyncio.sleep(0.03)
        if rcp == "getCachedMapInfo":
            return simmaps.cached_map_info_reply()
        if rcp == "getMapInfo_V2":
            return simmaps.map_info_reply()
        if rcp == "getMapSet_V2":
            set_type = str((body or {}).get("type", "ar")) if isinstance(body, dict) else "ar"
            return simmaps.map_set_reply(set_type)
        if rcp == "getMapTrace":
            return simmaps.map_trace_reply()
        return await self.send(rcp, body)

    async def send(self, rcp: str, body: Any = None) -> dict[str, Any]:
        await asyncio.sleep(0.18)  # pretend there is a cloud in the middle
        if rcp == "move" and isinstance(body, dict):
            act = body.get("act")
            if act in _MODELLED_MOVE_ACTS:
                self._cancel_return()  # a manual move overrides a return in progress
                if act == "stop":
                    # Clearing the pulse must not fake a state event: whether the robot is
                    # idle/cleaning is reported by the robot, the pulse is the hub overlay.
                    self._moving = None
                else:
                    self._moving = act
                    self._moving_until = time.monotonic() + self._pulse_s
                    # No StateEvent("cleaning") here: a manual pulse is a *hub* overlay
                    # (state.driving -> activity "manual"), not a robot-reported clean.
                return {"ret": "ok", "body": {"code": 0, "msg": "ok"}}
        if rcp == "charge" and isinstance(body, dict) and body.get("act") == "go":
            # Quick teleport-dock, but keep returning -> docked -> station cycle observable
            # exactly like a real return. The reply is sent at once; the motion is a task.
            self._start_return()
            return {"ret": "ok", "body": {"code": 0, "msg": "ok"}}
        if rcp == "clean_V2" and isinstance(body, dict):
            act = body.get("act")
            content = body.get("content") or {}
            clean_type = str(content.get("type") or "")
            if act == "stop_and_return":
                self._start_return()
                return {"ret": "ok", "body": {"code": 0, "msg": "ok"}}
            if act == "start":
                # A manual pulse or a return must not resurrect itself on top of a clean.
                self._cancel_return()
                self._moving = None
                if clean_type == "mapPoint":
                    try:
                        x_str, y_str = str(content.get("value", "0,0")).split(",")
                        self._x, self._y = float(x_str), float(y_str)
                    except ValueError:
                        pass
                    await self._emit_positions()
                elif clean_type == "freeClean":
                    # Observable, not an oracle: jump to the first selected room's centre so
                    # the UI/smoke test can see which room was cleaned first. A real robot
                    # drives and cleans every polygon; do not model a cleaning path.
                    rooms = simmaps.parse_free_clean_rooms(str(content.get("value", "")))
                    if rooms:
                        self._x, self._y = (
                            float(value) for value in simmaps.SIM_ROOM_CENTRES[rooms[0]]
                        )
                        await self._emit_positions()
                # Every clean type is observable as cleaning + a growing stats stream.
                await self._emit(StateEvent("cleaning"))
                self._start_stats(clean_type or "auto")
                return {"ret": "ok", "body": {"code": 0, "msg": "ok"}}
        if rcp == "stationAction" and isinstance(body, dict):
            # Raw station command body: {"act": 1, "type": 1|2|4}; the type names the cycle.
            try:
                action = int(body.get("type"))
            except (TypeError, ValueError):
                action = None
            station_state = {
                1: StationState.EMPTYING_DUSTBIN,
                2: StationState.DRYING_MOP,
                4: StationState.WASHING_MOP,
            }.get(action)
            if station_state is not None:
                self._start_station_action(station_state)
            return {"ret": "ok", "body": {"code": 0, "msg": "ok"}}
        if rcp == "setWorkMode" and isinstance(body, dict):
            # Our hub sends {"workMode": name}; deebot-client's typed command uses {"mode": int}.
            requested = body.get("workMode", body.get("mode"))
            mode: WorkMode | None = None
            if isinstance(requested, str):
                mode = next(
                    (value for value, name in _WORK_MODE_NAMES.items() if name == requested),
                    None,
                )
            elif isinstance(requested, int):
                try:
                    mode = WorkMode(requested)
                except ValueError:
                    pass
            if mode is not None:
                await self._emit(WorkModeEvent(mode))
            return {"ret": "ok", "body": {"code": 0, "msg": "ok"}}
        if rcp in {"getPos", "getBattery", "getCachedMapInfo", "getWorkState", "getChargeState"}:
            return {"ret": "ok", "body": {"code": 0, "msg": "ok"}}
        return {"ret": "ok", "body": {"code": 0, "msg": "ok"}}


#: The simulator's own wire-name table; the driver sends canonical names on the T90 path.
_WORK_MODE_NAMES = {
    WorkMode.VACUUM: "vacuum",
    WorkMode.MOP: "mop",
    WorkMode.VACUUM_AND_MOP: "vacuumAndMop",
    WorkMode.MOP_AFTER_VACUUM: "mopAfterVacuum",
}


__all__ = ["SimulatedLink"]
