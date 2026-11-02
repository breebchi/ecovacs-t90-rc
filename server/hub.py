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
from deebot_client.device import Device
from deebot_client.exceptions import DeviceVerificationRequiredError
from deebot_client.events import (
    BatteryEvent,
    CachedMapInfoEvent,
    PositionsEvent,
    RoomsEvent,
    StateEvent,
    WorkModeEvent,
)
from deebot_client.hardware import get_static_device_info
from deebot_client.models import DeviceInfo
from deebot_client.mqtt_client import MqttClient, create_mqtt_config

from .acts import DRIVE_ACTS, move_payload, turn_act, turn_hold_ms
from .auth import create_authenticator
from .replies import reply_code, reply_message

_LOGGER = logging.getLogger("hub")

FALLBACK_CLASS = "twunby"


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

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._subs: dict[type, list[Any]] = {}
        self._x, self._y, self._heading = 0.0, 0.0, 90.0
        self._moving: str | None = None
        self._moving_until = 0.0
        self._speed_mm_s = 300.0
        self._turn_deg_s = 60.0
        self._pulse_s = 3.0
        self._task: asyncio.Task[Any] | None = None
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
        await self._emit_positions()

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()

    async def _emit(self, event: Any) -> None:
        for callback in self._subs.get(type(event), []):
            await callback(event)

    async def _emit_positions(self) -> None:
        from deebot_client.events import Position
        from deebot_client.rs.map import PositionType

        await self._emit(
            PositionsEvent(
                positions=[
                    Position(
                        type=PositionType.DEEBOT,
                        x=int(self._x),
                        y=int(self._y),
                        a=int(self._heading),
                    )
                ]
            )
        )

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

    async def send(self, rcp: str, body: Any = None) -> dict[str, Any]:
        await asyncio.sleep(0.18)  # pretend there is a cloud in the middle
        if rcp == "move" and isinstance(body, dict):
            act = body.get("act")
            if act in {"forward", "backward", "SpinLeft", "SpinRight", "trunAround", "stop"}:
                if act == "stop":
                    self._moving = None
                    await self._emit(StateEvent("idle"))
                else:
                    self._moving = act
                    self._moving_until = time.monotonic() + self._pulse_s
                    await self._emit(StateEvent("cleaning"))
                return {"ret": "ok", "body": {"code": 0, "msg": "ok"}}
        if rcp == "clean_V2" and isinstance(body, dict):
            content = body.get("content") or {}
            if content.get("type") == "mapPoint":
                try:
                    x_str, y_str = str(content.get("value", "0,0")).split(",")
                    self._x, self._y = float(x_str), float(y_str)
                except ValueError:
                    pass
                await self._emit_positions()
                return {"ret": "ok", "body": {"code": 0, "msg": "ok"}}
            if content.get("type") == "freeClean":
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
            "rooms": [],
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
        self._log: deque[dict[str, Any]] = deque(maxlen=60)
        self._subscribers: set[Any] = set()
        self._last_input = 0.0
        self._last_move_sent = 0.0
        self._watchdog: asyncio.Task[Any] | None = None
        self._pulses: asyncio.Task[Any] | None = None
        self._turn: asyncio.Task[Any] | None = None
        self._lock = asyncio.Lock()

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
        self._watchdog = asyncio.create_task(self._watchdog_loop())
        _LOGGER.info("hub started (%s)", "simulated" if self._transport.simulated else "cloud")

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
        ):
            self._transport.on(event_type, make(label))

    async def _apply(self, label: str, event: Any) -> None:
        if label == "battery":
            self._state["battery"] = getattr(event, "battery", None) or getattr(event, "value", None)
        elif label == "state":
            value = getattr(event, "state", event)
            self._state["state"] = getattr(value, "value", str(value))
        elif label == "work_mode":
            # WorkModeEvent exposes `mode: WorkMode`; older shapes used `work_mode`.
            value = getattr(event, "work_mode", None) or getattr(event, "mode", event)
            self._state["work_mode"] = getattr(value, "value", str(value))
        elif label == "position":
            positions = getattr(event, "positions", [])
            for position in positions:
                if getattr(position, "x", None) is not None:
                    self._state["position"] = {"x": position.x, "y": position.y, "a": position.a}
                    break
        elif label == "rooms":
            self._state["rooms"] = [getattr(r, "id", r) for r in getattr(event, "rooms", [])]
        elif label == "map":
            self._state["map"] = str(event)[:400]
        await self._broadcast()

    async def close(self) -> None:
        self._cancel_pulses()
        self._cancel_turn()
        if self._watchdog is not None:
            self._watchdog.cancel()
        if self._transport is not None:
            try:
                await self._send_move("stop")
            except Exception:  # noqa: BLE001
                _LOGGER.debug("final stop failed", exc_info=True)
            await self._transport.stop()
        self._state["connected"] = False

    # -- state / subscribers ---------------------------------------------------------
    @property
    def state(self) -> dict[str, Any]:
        return {**self._state, "log": list(self._log)}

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
            self._state["driving"] = None
            await self._send_move("stop")
            return
        self._cancel_pulses()
        count = max(1, min(int(pulses), 10))
        self._state["driving"] = act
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
                self._state["driving"] = None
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
        self._state["driving"] = act
        try:
            await self._send_move(act)
            await asyncio.sleep(hold_s)
        finally:
            if self._state.get("driving") == act:
                self._state["driving"] = None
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

    async def clean_rooms(self, rooms: list[int], count: int = 1) -> None:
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
        self._state["driving"] = None
        self._last_input = time.monotonic()
        try:
            await self._send_move("stop")
        except Exception:  # noqa: BLE001
            _LOGGER.warning("move/stop failed", exc_info=True)
        if self._state.get("state") in {"cleaning", "returning"}:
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
            self._state["driving"] = None
            self._state["error"] = "watchdog stopped the robot (client went quiet)"
            try:
                await self._send_move("stop")
            except Exception:  # noqa: BLE001
                _LOGGER.exception("watchdog stop failed")
