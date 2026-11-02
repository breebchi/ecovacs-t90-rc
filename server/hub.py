"""Single-writer gateway from this process to one Ecovacs robot.

The robot is reachable only through Ecovacs' cloud MQTT broker, and the broker pushes
exactly one client per `client_device_id`. So all control has to funnel through one
process: this one. Everything else (browser tabs, scripts, HASS) talks to the HTTP/WS API.

Design notes that matter more than they look:

* **Dead-man switch.** Every drive command arms a timer. If nothing arrives within
  `watchdog_ms`, we send `move stop` ourselves. The cloud round trip stalls; the robot does
  not care and keeps executing the last thing it accepted.
* **Stop is never throttled.** Every other command can wait; `stop` goes out immediately.
* **Edge-triggered driving.** The UI sends `drive start` on keydown and `drive stop` on keyup.
  We do not stream a joystick at 30 Hz into a 300 ms link.
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from aiohttp import ClientSession
from deebot_client.api_client import ApiClient
from deebot_client.authentication import Authenticator
from deebot_client.commands.json.custom import CustomCommand
from deebot_client.commands.json.map import GetCachedMapInfo, GetMapInfoV2, GetMapSetV2
from deebot_client.device import Device
from deebot_client.exceptions import DeviceVerificationRequiredError
from deebot_client.events import (
    AvailabilityEvent,
    BatteryEvent,
    CachedMapInfoEvent,
    ErrorEvent,
    PositionsEvent,
    RoomsEvent,
    StateEvent,
    StationEvent,
    StatsEvent,
    WorkMode,
    WorkModeEvent,
)
from deebot_client.events.station import State as StationState
from deebot_client.hardware import get_static_device_info
from deebot_client.models import DeviceInfo
from deebot_client.mqtt_client import MqttClient, create_mqtt_config
from deebot_client.rs.map import PositionType

from . import simmaps
from .acts import DRIVE_ACTS, move_payload, turn_act, turn_hold_ms
from .activity import AT_STATION_TOLERANCE_MM, ActivityTracker, robot_state_name
from .auth import create_authenticator
from .map_service import MapService
from .replies import reply_code, reply_message

_LOGGER = logging.getLogger("hub")

FALLBACK_CLASS = "twunby"

# The UI's mode picker uses these names; the wire and deebot-client use the IntEnum.
# Exposing the string in state.work_mode keeps the confirmation honest and readable.
WORK_MODE_NAMES = {
    WorkMode.VACUUM: "vacuum",
    WorkMode.MOP: "mop",
    WorkMode.VACUUM_AND_MOP: "vacuumAndMop",
    WorkMode.MOP_AFTER_VACUUM: "mopAfterVacuum",
}


# --------------------------------------------------------------------------------------
# settings
# --------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Settings:
    email: str = field(default_factory=lambda: os.environ.get("ECOVACS_EMAIL", ""))
    password: str = field(default_factory=lambda: os.environ.get("ECOVACS_PASSWORD", ""))
    country: str = field(default_factory=lambda: os.environ.get("ECOVACS_COUNTRY", "DE").upper())
    device: str | None = field(default_factory=lambda: os.environ.get("ECOVACS_DEVICE") or None)
    force_class: str = field(
        default_factory=lambda: os.environ.get("ECOVACS_FORCE_CLASS") or FALLBACK_CLASS
    )
    simulate: bool = field(
        default_factory=lambda: os.environ.get("ECOVACS_SIMULATE", "").lower() in {"1", "true", "yes"}
    )
    client_id_file: Path = field(
        default_factory=lambda: Path(os.environ.get("ECOVACS_CLIENT_ID_FILE", ".ecovacs-client-id"))
    )
    min_move_interval_s: float = field(
        default_factory=lambda: float(os.environ.get("ECOVACS_MIN_MOVE_INTERVAL_MS", "250")) / 1000
    )
    watchdog_s: float = field(
        default_factory=lambda: float(os.environ.get("ECOVACS_WATCHDOG_MS", "1500")) / 1000
    )
    # One `move` is a discrete pulse of roughly a metre, not a continuous drive, so
    # repeating it needs a gap long enough for the robot to finish the previous one.
    pulse_gap_s: float = field(
        default_factory=lambda: float(os.environ.get("ECOVACS_PULSE_GAP_MS", "5500")) / 1000
    )
    # Degrees per second a held turn achieves; used to convert an angle request into a hold.
    turn_rate_deg_s: float = field(
        default_factory=lambda: float(os.environ.get("ECOVACS_TURN_RATE_DEG_S", "51.4"))
    )
    turn_step_deg: float = field(
        default_factory=lambda: float(os.environ.get("ECOVACS_TURN_STEP_DEG", "45"))
    )
    # Decoded floorplans are static per map revision; cache them locally, never in git.
    map_cache_dir: Path = field(
        default_factory=lambda: Path(os.environ.get("ECOVACS_MAP_CACHE_DIR", ".cache/maps"))
    )


def client_device_id(path: Path) -> str:
    """Stable id for this installation, distinct from the phone app's."""
    if path.exists():
        value = path.read_text(encoding="utf-8").strip()
        if value:
            return value
    value = uuid.uuid4().hex[:16]
    try:
        path.write_text(value, encoding="utf-8")
    except OSError:
        _LOGGER.warning("could not persist client id to %s", path)
    return value


# --------------------------------------------------------------------------------------
# transports
# --------------------------------------------------------------------------------------
class Transport(Protocol):
    """What the hub needs from a robot link."""

    simulated: bool
    device_info: dict[str, Any]

    async def start(self) -> None: ...
    async def stop(self) -> None: ...
    async def send(self, rcp: str, body: Any = None) -> dict[str, Any]: ...
    async def send_map(self, rcp: str, body: Any = None) -> dict[str, Any]: ...
    def on(self, event_type: type, callback: Any) -> Any: ...


class CloudTransport:
    """Real link: Ecovacs REST login + ngiot MQTT session."""

    simulated = False

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._session: ClientSession | None = None
        self._auth: Authenticator | None = None
        self._device: Device | None = None
        self._mqtt: MqttClient | None = None
        self._pending: list[tuple[type, Any]] = []
        self.device_info: dict[str, Any] = {}

    async def start(self) -> None:
        cfg = self._settings
        if not cfg.email or not cfg.password:
            raise RuntimeError("ECOVACS_EMAIL / ECOVACS_PASSWORD are not set")
        self._session = ClientSession()
        await self._session.__aenter__()
        self._auth, _rest = create_authenticator(
            self._session,
            device_id=client_device_id(cfg.client_id_file),
            country=cfg.country,
            email=cfg.email,
            password=cfg.password,
        )
        try:
            found = await ApiClient(self._auth).get_devices()
        except DeviceVerificationRequiredError as exc:
            raise RuntimeError(
                "Ecovacs requires device verification (error 1013). "
                "Run `.venv/bin/python tools/login.py` once to complete it."
            ) from exc
        # `get_devices()` splits robots by whether this release has a capability profile
        # for their `class`; unknown classes land in `not_supported`, not in `mqtt`.
        supported = [device.api for device in found.mqtt]
        unsupported = list(found.not_supported)
        if not supported and not unsupported:
            raise RuntimeError("no robots on this account")
        info = self._pick(supported or unsupported)

        device_class = str(info.get("class"))
        static = await get_static_device_info(device_class)
        profile_supported = static is not None
        if static is None:
            static = await get_static_device_info(cfg.force_class)
            if static is None:
                raise RuntimeError(
                    f"device class {device_class!r} has no profile, and the fallback "
                    f"{cfg.force_class!r} does not exist either"
                )
            _LOGGER.warning(
                "class %s is unknown to this deebot-client; borrowing the %s profile so "
                "commands can still be sent (capabilities may be wrong)",
                device_class,
                cfg.force_class,
            )
        self.device_info = {
            "did": info.get("did"),
            "name": info.get("deviceName"),
            "class": device_class,
            "model": info.get("model"),
            "ui_logic": info.get("UILogicId"),
            "profile_supported": profile_supported,
        }
        self._device = Device(DeviceInfo(api=info, static=static), self._auth)
        self._mqtt = MqttClient(
            create_mqtt_config(device_id=client_device_id(cfg.client_id_file), country=cfg.country),
            self._auth,
        )
        await self._device.initialize(self._mqtt)
        # Listeners registered before the device existed are attached now; anything the
        # robot publishes during initialize is still available via the initial get* poll
        # in RobotHub.start().
        for event_type, callback in self._pending:
            self._device.events.subscribe(event_type, callback)

    def _pick(self, devices: list[dict[str, Any]]) -> dict[str, Any]:
        """Choose a robot. Input is always the raw device dicts (`DeviceInfo.api`)."""
        wanted = (self._settings.device or "").lower()
        if not wanted:
            if len(devices) > 1:
                names = ", ".join(
                    f"{d.get('deviceName')} ({str(d.get('did'))[:6]}…)" for d in devices
                )
                raise RuntimeError(f"several robots ({names}); set ECOVACS_DEVICE")
            return devices[0]
        for dev in devices:
            haystack = f"{dev.get('did', '')} {dev.get('deviceName', '')}".lower()
            if wanted in haystack:
                return dev
        raise RuntimeError(f"no robot matched ECOVACS_DEVICE={wanted!r}")

    async def send(self, rcp: str, body: Any = None) -> dict[str, Any]:
        if self._device is None:
            raise RuntimeError("transport not started")
        return await self._device.execute_command(CustomCommand(rcp, body))

    async def send_map(self, rcp: str, body: Any = None) -> dict[str, Any]:
        """Map RCPs via the library's typed commands.

        `CustomCommand` re-dispatches every reply through the message layer; for
        `getMapSet_V2` that hits a stale V1-shaped handler and logs a spurious parse error.
        The typed commands parse the real V2 shapes and emit the normal map/rooms events.
        """
        if self._device is None:
            raise RuntimeError("transport not started")
        args = body if isinstance(body, dict) else {}
        if rcp == "getCachedMapInfo":
            command = GetCachedMapInfo()
        elif rcp == "getMapInfo_V2":
            command = GetMapInfoV2(str(args.get("mid", "")))
        elif rcp == "getMapSet_V2":
            command = GetMapSetV2(str(args.get("mid", "")), str(args.get("type", "ar")))
        else:
            return await self.send(rcp, body)
        return await self._device.execute_command(command)

    def on(self, event_type: type, callback: Any) -> Any:
        self._pending.append((event_type, callback))
        if self._device is None:
            return lambda: self._pending.remove((event_type, callback))
        return self._device.events.subscribe(event_type, callback)

    async def stop(self) -> None:
        for closer in (
            getattr(self._device, "teardown", None),
            getattr(self._mqtt, "disconnect", None),
            getattr(self._auth, "teardown", None),
        ):
            if closer is not None:
                try:
                    await closer()
                except Exception:  # noqa: BLE001 - best effort teardown
                    _LOGGER.debug("teardown step failed", exc_info=True)
        if self._session is not None:
            await self._session.__aexit__(None, None, None)


class SimulatedTransport:
    """Fake robot: lets you build and demo the UI with no account and no risk.

    It does not pretend to be a protocol oracle. It models the two hypotheses for `move`
    (pulse vs. continuous) so the UI's stop handling gets exercised either way.
    """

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

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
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
        self.device_info = {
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
        from deebot_client.events import Position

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
            if act in {"forward", "backward", "SpinLeft", "SpinRight", "trunAround", "stop"}:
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
                    (value for value, name in WORK_MODE_NAMES.items() if name == requested),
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


# --------------------------------------------------------------------------------------
# hub
# --------------------------------------------------------------------------------------
class RobotHub:
    """Owns the link, the state cache and every safety rule."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._transport: Transport | None = None
        self._state: dict[str, Any] = {
            "connected": False,
            "simulated": settings.simulate,
            "device": {},
            "battery": None,
            "state": None,
            "work_mode": None,
            "position": None,
            "station": None,
            "rooms": [],
            "map": {"mid": None, "name": "", "angle_deg": 0, "loaded": False, "rooms": 0},
            "driving": None,
            "error": None,
            "limits": {
                "watchdog_ms": int(settings.watchdog_s * 1000),
                "min_move_interval_ms": int(settings.min_move_interval_s * 1000),
                "pulse_gap_ms": int(settings.pulse_gap_s * 1000),
                "turn_rate_deg_s": settings.turn_rate_deg_s,
                "turn_step_deg": settings.turn_step_deg,
            },
        }
        self._activity = ActivityTracker()
        self._log: deque[dict[str, Any]] = deque(maxlen=60)
        self._subscribers: set[Any] = set()
        self._last_input = 0.0
        self._last_move_sent = 0.0
        self._watchdog: asyncio.Task[Any] | None = None
        self._pulses: asyncio.Task[Any] | None = None
        self._turn: asyncio.Task[Any] | None = None
        self._lock = asyncio.Lock()
        self._map_service: MapService | None = None

    # -- lifecycle -----------------------------------------------------------------
    async def start(self) -> None:
        self._transport = (
            SimulatedTransport(self.settings) if self.settings.simulate else CloudTransport(self.settings)
        )
        # Subscribe before connecting: both transports replay/buffer early events, and the
        # robot's first publish is the only chance to see battery and pose without polling.
        self._subscribe_events()
        await self._transport.start()
        self._state["device"] = dict(self._transport.device_info)
        self._state["connected"] = True
        self._map_service = MapService(self.settings.map_cache_dir, self._transport.send_map)
        self._watchdog = asyncio.create_task(self._watchdog_loop())
        try:
            await self.ensure_map()
        except Exception as exc:  # noqa: BLE001 - a map must not block connecting
            _LOGGER.warning("map load failed: %s", exc)
            self._state["map"] = {
                **self._state.get("map", {}),
                "loaded": False,
                "error": str(exc),
            }
        _LOGGER.info("hub started (%s)", "simulated" if self._transport.simulated else "cloud")

    async def ensure_map(self, *, refresh: bool = False) -> dict[str, Any]:
        """Load the floorplan if needed and publish its lightweight summary in state."""
        if self._map_service is None:
            raise RuntimeError("hub not started")
        try:
            scene = await self._map_service.ensure(refresh=refresh)
        except Exception as exc:  # noqa: BLE001 - keep the failure available to /api/map
            self._state["map"] = {
                **self._state.get("map", {}),
                "loaded": False,
                "error": str(exc),
            }
            await self._broadcast()
            raise
        self._state["map"] = {
            "mid": scene["mid"],
            "name": scene["name"],
            "angle_deg": scene["angle_deg"],
            "loaded": True,
            "rooms": len(scene["rooms"]),
            "bounds": scene["bounds"],
            "source": scene["source"],
            "revision": scene["revision"],
            "error": None,
        }
        # The map set carries the room ids even when the robot has not emitted RoomsEvent.
        if scene["rooms"]:
            self._state["rooms"] = [room["id"] for room in scene["rooms"]]
        await self._broadcast()
        return scene

    def _subscribe_events(self) -> None:
        assert self._transport is not None

        def make(label: str) -> Any:
            async def handler(event: Any) -> None:
                await self._apply(label, event)

            return handler

        for event_type, label in (
            (BatteryEvent, "battery"),
            (StateEvent, "state"),
            (PositionsEvent, "position"),
            (CachedMapInfoEvent, "map"),
            (RoomsEvent, "rooms"),
            (WorkModeEvent, "work_mode"),
            (StationEvent, "station_state"),
            (StatsEvent, "stats"),
            (ErrorEvent, "error"),
            (AvailabilityEvent, "available"),
        ):
            self._transport.on(event_type, make(label))

    async def _apply(self, label: str, event: Any) -> None:
        if label == "battery":
            self._state["battery"] = getattr(event, "battery", None) or getattr(event, "value", None)
        elif label == "state":
            # The library reports an IntEnum (real robot), the simulator a string; the API,
            # the activity history and stop_everything() all compare names.
            name = robot_state_name(getattr(event, "state", event))
            self._state["state"] = name
            self._activity.set_robot_state(name)
        elif label == "work_mode":
            # WorkModeEvent exposes `mode: WorkMode`; older shapes used `work_mode`.
            value = getattr(event, "work_mode", None)
            if value is None:
                value = getattr(event, "mode", event)
            if isinstance(value, WorkMode):
                self._state["work_mode"] = WORK_MODE_NAMES[value]
            else:
                self._state["work_mode"] = getattr(value, "value", str(value))
        elif label == "position":
            positions = [
                position
                for position in getattr(event, "positions", [])
                if getattr(position, "x", None) is not None
            ]
            for position in positions:
                if getattr(position, "type", None) == PositionType.CHARGER:
                    self._state["station"] = {
                        "x": position.x,
                        "y": position.y,
                        "a": position.a,
                    }
            # getPos emits deebotPos and chargePos. Keep the robot pose separate from the
            # station; only fall back to the first entry for legacy events without a type.
            deebot = next(
                (p for p in positions if getattr(p, "type", None) == PositionType.DEEBOT),
                None,
            )
            if deebot is None and positions and all(
                getattr(p, "type", None) is None for p in positions
            ):
                deebot = positions[0]
            if deebot is not None:
                self._state["position"] = {"x": deebot.x, "y": deebot.y, "a": deebot.a}
            self._recompute_at_station()
        elif label == "rooms":
            self._state["rooms"] = [getattr(r, "id", r) for r in getattr(event, "rooms", [])]
        elif label == "map":
            active = next(
                (m for m in getattr(event, "maps", []) if getattr(m, "using", False)),
                None,
            )
            if active is not None:
                mid = getattr(active, "id", None)
                scene = self._map_service.scene if self._map_service is not None else None
                if scene is not None and scene.get("mid") != mid and self._map_service is not None:
                    self._map_service.invalidate()
                try:
                    angle = int(getattr(active, "angle", 0) or 0)
                except (TypeError, ValueError):
                    angle = 0
                self._state["map"] = {
                    **self._state.get("map", {}),
                    "mid": mid,
                    "name": getattr(active, "name", ""),
                    "angle_deg": angle,
                    "loaded": bool(scene and scene.get("mid") == mid),
                }
        elif label == "station_state":
            self._activity.set_station_state(getattr(event, "state", event))
        elif label == "stats":
            self._activity.set_stats(
                getattr(event, "area", None),
                getattr(event, "time", None),
                getattr(event, "type", None),
            )
        elif label == "error":
            self._activity.set_error(
                getattr(event, "code", None),
                getattr(event, "description", None),
            )
        elif label == "available":
            self._activity.set_available(getattr(event, "available", None))
        await self._broadcast()

    def _recompute_at_station(self) -> None:
        """at_station is derived from the two live poses, never assumed from a command."""
        position = self._state.get("position")
        station = self._state.get("station")
        if not position or not station:
            self._activity.set_at_station(None)
            return
        distance = math.hypot(position["x"] - station["x"], position["y"] - station["y"])
        self._activity.set_at_station(distance <= AT_STATION_TOLERANCE_MM)

    async def close(self) -> None:
        # Only a manual sequence that is actually running needs a stop on the wire. The T90
        # accepts a `move` RCP even while docked, so an unconditional `move stop` made a
        # gateway restart look like "the robot drove forward by itself". Startup and an idle
        # shutdown must therefore never command the robot. Capture the driving state before
        # cancelling the tasks that own it.
        was_driving = self._state.get("driving")
        self._cancel_pulses()
        self._cancel_turn()
        if self._watchdog is not None:
            self._watchdog.cancel()
        if self._transport is not None:
            if was_driving is not None:
                try:
                    await self._send_move("stop")
                except Exception:  # noqa: BLE001
                    _LOGGER.debug("final stop failed", exc_info=True)
            else:
                _LOGGER.debug("nothing driving at shutdown; no robot command sent")
            await self._transport.stop()
        self._state["connected"] = False
        self._map_service = None
        self._state["map"] = {**self._state.get("map", {}), "loaded": False}
        # No motion or activity survives a disconnect; the next connection fills it again.
        self._set_driving(None)
        self._activity.reset()

    # -- state / subscribers ---------------------------------------------------------
    @property
    def state(self) -> dict[str, Any]:
        return {**self._state, "activity": self._activity.snapshot(), "log": list(self._log)}

    def subscribe(self, queue: asyncio.Queue[Any]) -> Any:
        self._subscribers.add(queue)

        def unsubscribe() -> None:
            self._subscribers.discard(queue)

        return unsubscribe

    async def _broadcast(self) -> None:
        if not self._subscribers:
            return
        payload = self.state
        for queue in list(self._subscribers):
            try:
                queue.put_nowait(payload)
            except asyncio.QueueFull:
                pass

    # -- commands --------------------------------------------------------------------
    async def send(self, rcp: str, body: Any = None) -> dict[str, Any]:
        """Low-level pass-through, used by the 'raw RCP' box in the UI."""
        if self._transport is None:
            raise RuntimeError("hub not started")
        started = time.monotonic()
        reply = await self._transport.send(rcp, body)
        rtt_ms = (time.monotonic() - started) * 1000
        code = reply_code(reply)
        self._log.append(
            {
                "ts": time.time(),
                "rcp": rcp,
                "body": body,
                "code": code,
                "rtt_ms": round(rtt_ms),
            }
        )
        if code not in (0, None):
            self._state["error"] = f"{rcp}: code {code} {reply_message(reply)}".strip()
        await self._broadcast()
        return reply

    def _set_driving(self, act: str | None) -> None:
        """The only writer of the manual-driving overlay (state + activity).

        Every start, supersede, stop and watchdog clear goes through here: the tracker needs
        to see each transition so "manual" history and "since" stay honest.
        """
        self._state["driving"] = act
        self._activity.set_driving(act)

    async def drive(self, act: str, pulses: int = 1) -> None:
        """Send one or more discrete move pulses. `stop` always wins, never throttled.

        Measured on a T90 PRO OMNI: a single `forward` covers roughly a metre and then
        stops by itself. So this is a *pulse* interface, not a hold-to-drive one — the UI
        taps a direction and may ask for several pulses in a row.
        """
        if act not in DRIVE_ACTS:
            raise ValueError(f"unknown act {act!r}")
        self._last_input = time.monotonic()
        if act == "stop":
            self._cancel_pulses()
            self._cancel_turn()
            self._set_driving(None)
            await self._send_move("stop")
            return
        self._cancel_pulses()
        count = max(1, min(int(pulses), 10))
        self._set_driving(act)
        self._state["error"] = None
        self._pulses = asyncio.create_task(self._pulse_loop(act, count))

    async def _pulse_loop(self, act: str, pulses: int) -> None:
        try:
            for index in range(pulses):
                if index:
                    await asyncio.sleep(self.settings.pulse_gap_s)
                if self._state.get("driving") != act:
                    return  # superseded by another direction or a stop
                # Keep the watchdog quiet while a multi-pulse sequence is in flight.
                self._last_input = time.monotonic()
                await self._send_move(act)
        finally:
            if self._state.get("driving") == act:
                self._set_driving(None)
            await self._broadcast()

    async def turn(self, direction: str, degrees: float) -> None:
        """Rotate by approximately `degrees`.

        A bare turn command runs ~4.2 s and covers ~200°, useless for aiming. But `move stop`
        interrupts it, so the primitive is: send the turn, wait degrees/rate, send stop.
        """
        act = turn_act(direction)
        self._cancel_pulses()
        self._cancel_turn()
        self._last_input = time.monotonic()
        self._state["error"] = None
        self._turn = asyncio.create_task(self._turn_loop(act, float(degrees)))

    async def _turn_loop(self, act: str, degrees: float) -> None:
        hold_s = turn_hold_ms(degrees, self.settings.turn_rate_deg_s) / 1000
        self._set_driving(act)
        try:
            await self._send_move(act)
            await asyncio.sleep(hold_s)
        finally:
            if self._state.get("driving") == act:
                self._set_driving(None)
        # Reached only when the sleep completed; a cancelled turn is stopped by whoever
        # cancelled it (drive('stop') / stop_everything() both send `move stop`).
        await self._send_move("stop")

    def _cancel_turn(self) -> None:
        if self._turn is not None and not self._turn.done():
            self._turn.cancel()
        self._turn = None

    def _cancel_pulses(self) -> None:
        if self._pulses is not None and not self._pulses.done():
            self._pulses.cancel()
        self._pulses = None

    async def _send_move(self, act: str) -> None:
        async with self._lock:
            self._last_move_sent = time.monotonic()
            position = self._state.get("position") or {}
            await self.send("move", move_payload(act, position.get("a")))

    async def goto(self, x: int, y: int) -> None:
        self._last_input = time.monotonic()
        await self.send("clean_V2", {"act": "start", "content": {"type": "mapPoint", "value": f"{x},{y}"}})

    async def _interrupt_motion(self) -> None:
        """Stop any local pulse/turn sequence before a new autonomous command.

        Returning to the station and starting a room clean are both long autonomous
        commands. A queued manual pulse must not run after them; if one is active, stop it
        on the wire first as well. The UI also disables room-confirm while `driving` is set,
        but this server-side guard means a stale tab (or the manual Rooms field) cannot race.
        """
        driving = self._state.get("driving")
        self._cancel_pulses()
        self._cancel_turn()
        self._set_driving(None)
        if driving:
            try:
                await self._send_move("stop")
            except Exception:  # noqa: BLE001 - still try to send the real command
                _LOGGER.warning("move/stop before autonomous command failed", exc_info=True)

    async def return_to_station(self) -> None:
        """Send the robot back to its charging station.

        The T90 profile exposes `charge` with `{"act": "go"}`. Interrupt any local pulse or
        turn sequence first so a queued command cannot run after the robot starts docking.
        """
        await self._interrupt_motion()
        self._last_input = time.monotonic()
        self._state["error"] = None
        await self.send("charge", {"act": "go"})

    async def clean_rooms(self, rooms: list[int], count: int = 1) -> None:
        """Start a freeClean for one or more rooms.

        Both the tap flow and the manual Rooms field may send several ids; the payload is one
        ``<count>,<room>`` pair per room. The robot applies its current work mode — this
        method intentionally does not set one.
        """
        await self._interrupt_motion()
        self._last_input = time.monotonic()
        self._state["error"] = None
        value = ";".join(f"{count},{room}" for room in rooms)
        await self.send("clean_V2", {"act": "start", "content": {"type": "freeClean", "value": value}})

    async def set_mode(self, mode: str) -> None:
        await self.send("setWorkMode", {"workMode": mode})

    async def start_clean(self) -> None:
        await self.send("clean_V2", {"act": "start", "content": {"type": "auto"}})

    async def stop_everything(self) -> None:
        """Panic. Try the cheap one first, then the reliable one."""
        self._cancel_pulses()
        self._cancel_turn()
        self._set_driving(None)
        self._last_input = time.monotonic()
        # Decide before the move-stop round trip: that reply can carry state events (the
        # robot may report idle), and the clean must still be stopped in that case.
        was_cleaning = self._state.get("state") in {"cleaning", "returning"}
        try:
            await self._send_move("stop")
        except Exception:  # noqa: BLE001
            _LOGGER.warning("move/stop failed", exc_info=True)
        if was_cleaning:
            try:
                await self.send("clean_V2", {"act": "stop_and_return", "content": {"type": ""}})
            except Exception:  # noqa: BLE001
                _LOGGER.warning("clean_V2/stop_and_return failed", exc_info=True)

    # -- safety ----------------------------------------------------------------------
    async def _watchdog_loop(self) -> None:
        """If the driver goes quiet while moving, stop the robot ourselves."""
        while True:
            await asyncio.sleep(0.1)
            driving = self._state.get("driving")
            if driving is None:
                continue
            if self._pulses is not None and not self._pulses.done():
                continue  # a bounded sequence is running; it stops itself
            if time.monotonic() - self._last_input < self.settings.watchdog_s:
                continue
            _LOGGER.warning("watchdog: no input for %.1fs while %s -- stopping", self.settings.watchdog_s, driving)
            self._cancel_pulses()
            self._set_driving(None)
            self._state["error"] = "watchdog stopped the robot (client went quiet)"
            try:
                await self._send_move("stop")
            except Exception:  # noqa: BLE001
                _LOGGER.exception("watchdog stop failed")
