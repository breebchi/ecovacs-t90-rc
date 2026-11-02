"""Single-writer gateway from this process to one robot, whatever its brand.

The robot is reachable only through its brand driver (a cloud MQTT session for the Ecovacs
T90), and the broker pushes exactly one client per device id. So all control has to funnel
through one process: this one. Everything else (browser tabs, scripts, HASS) talks to the
HTTP/WS API.

The hub knows nothing about a brand. It is constructed with a server.robot.RobotDriver (or
asks the registry for one from server.config.Settings), consumes the canonical event
vocabulary and validates every request against the driver's declared capabilities.

Design notes that matter more than they look:

* **Dead-man switch.** Every drive command arms a timer. If nothing arrives within
  watchdog_ms, we send a stop ourselves. The cloud round trip stalls; the robot does not care
  and keeps executing the last thing it accepted.
* **Stop is never throttled.** Every other command can wait; stop goes out immediately.
* **Edge-triggered driving.** The UI sends drive start on keydown and drive stop on keyup.
  We do not stream a joystick at 30 Hz into a 300 ms link.
* **The command log is wire-level.** Every CommandResult carries the brand RCP/body/code, so
  /api/raw, the smoke test and a firmware quirk stay debuggable through the core.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections import deque
from collections.abc import Mapping
from typing import Any, Awaitable, Callable

from .activity import AT_STATION_TOLERANCE_MM, ActivityTracker, robot_state_name
from .config import Settings
from .map_service import MapService, MapServiceError
from .robot import (
    CHARGER_KIND,
    ROBOT_KIND,
    AvailabilityEvent,
    BatteryEvent,
    CommandResult,
    ErrorEvent,
    MapInfoEvent,
    MotionCapabilities,
    PositionsEvent,
    RobotCapabilities,
    RobotDriver,
    RoomsEvent,
    StateEvent,
    StationStateEvent,
    StatsEvent,
    UnsupportedCommand,
    WorkModeEvent,
    create_driver,
)

_LOGGER = logging.getLogger("hub")

#: The overlay label for an angled turn, so state.driving and the activity history keep the
#: drive-act vocabulary the UI speaks (the driver method takes left/right).
_TURN_OVERLAY_ACTS: dict[str, str] = {"left": "turnLeft", "right": "turnRight"}


class RobotHub:
    """Owns the driver, the state cache and every safety rule."""

    def __init__(self, settings: Settings, driver: RobotDriver | None = None) -> None:
        self.settings = settings
        self._driver = driver
        self._injected_driver = driver is not None
        self._state: dict[str, Any] = {
            "connected": False,
            "simulated": bool(settings.simulate),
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
            "limits": self._build_limits(MotionCapabilities()),
            "capabilities": {},
        }
        self._activity = ActivityTracker()
        self._log: deque[dict[str, Any]] = deque(maxlen=60)
        self._subscribers: set[asyncio.Queue[Any]] = set()
        self._last_input = 0.0
        self._watchdog: asyncio.Task[Any] | None = None
        self._pulses: asyncio.Task[Any] | None = None
        self._turn: asyncio.Task[Any] | None = None
        self._motion_epoch = 0
        self._lock = asyncio.Lock()
        self._map_service: MapService | None = None

    # -- lifecycle -----------------------------------------------------------------
    async def start(self) -> None:
        driver = self._driver
        if driver is None:
            driver = create_driver(self.settings)
            self._driver = driver
        # Subscribe before connecting: brand drivers buffer/replay early events, and the
        # robot's first publish is the only chance to see battery and pose without polling.
        self._subscribe_events(driver)
        await driver.start()
        identity = driver.identity
        capabilities = driver.capabilities
        self._state["device"] = identity.as_dict()
        self._state["simulated"] = bool(identity.simulated)
        self._state["capabilities"] = capabilities.as_dict()
        self._state["limits"] = self._build_limits(capabilities.motion)
        self._state["connected"] = True
        if driver.map_provider is not None and capabilities.map.available:
            self._map_service = MapService(
                self.settings.map_cache_dir, driver.map_provider
            )
        self._watchdog = asyncio.create_task(self._watchdog_loop())
        if self._map_service is not None:
            try:
                await self.ensure_map()
            except Exception as exc:  # noqa: BLE001 - a map must not block connecting
                _LOGGER.warning("map load failed: %s", exc)
                self._state["map"] = {
                    **self._state.get("map", {}),
                    "loaded": False,
                    "error": str(exc),
                }
        else:
            # The capability is absent (or the brand has no provider): explain it in state
            # rather than refusing to connect.
            self._state["map"] = {
                **self._state.get("map", {}),
                "loaded": False,
                "error": "this robot has no floorplan",
            }
        _LOGGER.info(
            "hub started (%s)", "simulated" if identity.simulated else "connected"
        )

    async def ensure_map(self, *, refresh: bool = False) -> dict[str, Any]:
        """Load the floorplan if needed and publish its lightweight summary in state."""
        if self._map_service is None:
            if self._driver is None or not self._state.get("connected"):
                raise RuntimeError("hub not started")
            raise MapServiceError("this robot has no floorplan")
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

    def _subscribe_events(self, driver: RobotDriver) -> None:
        def make(label: str) -> Callable[[Any], Awaitable[None]]:
            async def handler(event: Any) -> None:
                await self._apply(label, event)

            return handler

        for event_type, label in (
            (BatteryEvent, "battery"),
            (StateEvent, "state"),
            (PositionsEvent, "position"),
            (MapInfoEvent, "map"),
            (RoomsEvent, "rooms"),
            (WorkModeEvent, "work_mode"),
            (StationStateEvent, "station_state"),
            (StatsEvent, "stats"),
            (ErrorEvent, "error"),
            (AvailabilityEvent, "available"),
        ):
            driver.events.on(event_type, make(label))

    async def _apply(self, label: str, event: Any) -> None:
        if label == "battery":
            self._state["battery"] = getattr(event, "battery", None)
        elif label == "state":
            name = robot_state_name(getattr(event, "state", event))
            self._state["state"] = name
            self._activity.set_robot_state(name)
        elif label == "work_mode":
            # The canonical adapter normalizes the brand enum to a name.
            self._state["work_mode"] = getattr(event, "mode", None)
        elif label == "position":
            positions = [
                position
                for position in getattr(event, "positions", ()) or ()
                if getattr(position, "x", None) is not None
            ]
            for position in positions:
                if getattr(position, "kind", None) == CHARGER_KIND:
                    self._state["station"] = {
                        "x": position.x,
                        "y": position.y,
                        "a": position.a,
                    }
            # Keep the robot pose separate from the station; only fall back to the first
            # entry for legacy events that carry no kind at all.
            deebot = next(
                (p for p in positions if getattr(p, "kind", None) == ROBOT_KIND), None
            )
            if deebot is None and positions and all(
                getattr(p, "kind", None) is None for p in positions
            ):
                deebot = positions[0]
            if deebot is not None:
                self._state["position"] = {"x": deebot.x, "y": deebot.y, "a": deebot.a}
            self._recompute_at_station()
        elif label == "rooms":
            self._state["rooms"] = list(getattr(event, "rooms", ()) or ())
        elif label == "map":
            mid = getattr(event, "mid", None)
            if mid is not None:
                scene = self._map_service.scene if self._map_service is not None else None
                if (
                    scene is not None
                    and scene.get("mid") != mid
                    and self._map_service is not None
                ):
                    self._map_service.invalidate()
                try:
                    angle = int(getattr(event, "angle_deg", 0) or 0)
                except (TypeError, ValueError):
                    angle = 0
                self._state["map"] = {
                    **self._state.get("map", {}),
                    "mid": mid,
                    "name": getattr(event, "name", ""),
                    "angle_deg": angle,
                    "loaded": bool(scene and scene.get("mid") == mid),
                }
        elif label == "station_state":
            self._activity.set_station_state(getattr(event, "state", event))
        elif label == "stats":
            self._activity.set_stats(event.area, event.time_s, event.type)
        elif label == "error":
            self._activity.set_error(event.code, event.description)
        elif label == "available":
            self._activity.set_available(event.available)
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
        # Only a manual sequence that is actually running needs a stop on the wire. The
        # robot accepts a stop even while docked, so an unconditional stop made a gateway
        # restart look like "the robot drove forward by itself". Startup and an idle shutdown
        # must therefore never command the robot. Capture the driving state before cancelling
        # the tasks that own it.
        was_driving = self._state.get("driving")
        self._cancel_pulses()
        self._cancel_turn()
        if self._watchdog is not None:
            self._watchdog.cancel()
            self._watchdog = None
        driver = self._driver
        if driver is not None:
            if was_driving is not None:
                try:
                    await self._send_stop()
                except Exception:  # noqa: BLE001
                    _LOGGER.debug("final stop failed", exc_info=True)
            else:
                _LOGGER.debug("nothing driving at shutdown; no robot command sent")
            await driver.stop()
            if not self._injected_driver:
                # A brand-created driver cannot be restarted; a fresh start() builds a new one.
                self._driver = None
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

    def subscribe(self, queue: asyncio.Queue[Any]) -> Callable[[], None]:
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

    # -- capabilities / limits -------------------------------------------------------
    def _build_limits(self, motion: MotionCapabilities) -> dict[str, Any]:
        """state.limits: settings policy merged with the brand's motion model."""
        pulse_gap_s = self.settings.effective_pulse_gap_s(motion.pulse_gap_s)
        steps = motion.turn_steps_deg
        # Legacy key: the UI's old single turn-step value. Keep the middle capability step.
        middle_step = steps[len(steps) // 2] if steps else 45.0
        return {
            "watchdog_ms": int(self.settings.watchdog_s * 1000),
            "min_move_interval_ms": int(self.settings.min_move_interval_s * 1000),
            "pulse_gap_ms": int(round(pulse_gap_s * 1000)),
            "turn_rate_deg_s": motion.turn_rate_deg_s,
            "turn_step_deg": middle_step,
        }

    def _require_driver(self) -> RobotDriver:
        if self._driver is None:
            raise RuntimeError("hub not started")
        return self._driver

    @property
    def capabilities(self) -> RobotCapabilities:
        """The connected robot's declared capabilities (also published in state)."""
        return self._require_driver().capabilities

    # -- commands --------------------------------------------------------------------
    async def _command(
        self, call: Callable[[], Awaitable[CommandResult]]
    ) -> CommandResult:
        """Run one driver command: time it, log the wire payload, surface errors."""
        started = time.monotonic()
        result = await call()
        rtt_ms = (time.monotonic() - started) * 1000
        self._log.append(
            {"ts": time.time(), **result.as_log_entry(), "rtt_ms": round(rtt_ms)}
        )
        if not result.ok:
            self._state["error"] = (
                f"{result.rcp}: code {result.code} {result.message}".strip()
            )
        await self._broadcast()
        return result

    async def send(self, rcp: str, body: Any = None) -> dict[str, Any]:
        """Raw pass-through, used by the 'raw RCP' box in the UI.

        Returns the brand's raw reply mapping, exactly like /api/raw always has; the command
        is still logged and its decoded code still surfaces in state.error.
        """
        driver = self._require_driver()
        if not driver.capabilities.raw_commands:
            raise ValueError("raw commands are not supported by this robot")
        result = await self._command(lambda: driver.send_raw(rcp, body))
        reply = result.reply
        return dict(reply) if isinstance(reply, Mapping) else {}

    def _set_driving(self, act: str | None) -> None:
        """The only writer of the manual-driving overlay (state + activity).

        Every start, supersede, stop and watchdog clear goes through here: the tracker needs
        to see each transition so "manual" history and "since" stay honest.
        """
        self._state["driving"] = act
        self._activity.set_driving(act)

    async def drive(self, act: str, pulses: int = 1) -> None:
        """Send one or more discrete move pulses. stop always wins, never throttled.

        A brand declares its motion model in capabilities: pulse robots need a gap between
        self-terminating hops, continuous robots run until stopped (their brand sets a zero
        gap). The hub keeps the same pulse loop for both, so a new brand does not change the
        safety rules.
        """
        capabilities = self.capabilities
        if act not in capabilities.motion.acts:
            raise ValueError(
                f"drive act {act!r} is not supported by this robot "
                f"(supported: {sorted(capabilities.motion.acts)})"
            )
        self._last_input = time.monotonic()
        if act == "stop":
            self._cancel_pulses()
            self._cancel_turn()
            self._set_driving(None)
            await self._send_stop()
            return
        self._cancel_pulses()
        count = max(1, min(int(pulses), 10))
        # Capture the epoch AFTER cancelling: the cancelled loop must not clear the overlay
        # of the sequence that replaced it (a same-act re-drive is a new sequence).
        epoch = self._motion_epoch
        self._set_driving(act)
        self._state["error"] = None
        self._pulses = asyncio.create_task(self._pulse_loop(act, count, epoch))

    async def _pulse_loop(self, act: str, pulses: int, epoch: int) -> None:
        gap_s = self.settings.effective_pulse_gap_s(self.capabilities.motion.pulse_gap_s)
        try:
            for index in range(pulses):
                if index:
                    await asyncio.sleep(gap_s)
                if epoch != self._motion_epoch or self._state.get("driving") != act:
                    return  # superseded by another direction, the same act, or a stop
                # Keep the watchdog quiet while a multi-pulse sequence is in flight.
                self._last_input = time.monotonic()
                await self._send_move(act)
        finally:
            # Only the sequence that still owns the overlay may clear it.
            if epoch == self._motion_epoch and self._state.get("driving") == act:
                self._set_driving(None)
            await self._broadcast()

    async def turn(self, direction: str, degrees: float) -> None:
        """Rotate by approximately degrees.

        A hold-turn brand sends a bare turn and the hub interrupts it when the angle is
        reached; an exact-angle brand returns from begin_turn immediately (hold 0, no
        overlay, no end_turn). An invalid direction is the driver's ValueError.
        """
        capabilities = self.capabilities
        hold_s = capabilities.motion.turn_hold_s(degrees)
        self._cancel_pulses()
        self._cancel_turn()
        epoch = self._motion_epoch
        self._last_input = time.monotonic()
        self._state["error"] = None
        heading = (self._state.get("position") or {}).get("a")
        driver = self._require_driver()
        # Await the start synchronously: an invalid direction or an unsupported turn is a
        # ValueError for the API instead of an exception lost in a background task.
        await self._command(lambda: driver.begin_turn(direction, heading=heading))
        if epoch != self._motion_epoch:
            return  # superseded while the turn command was in flight
        if hold_s <= 0:
            return  # exact-angle robot: begin_turn already did the whole turn
        overlay = _TURN_OVERLAY_ACTS.get(direction, direction)
        self._set_driving(overlay)
        self._turn = asyncio.create_task(self._turn_loop(overlay, hold_s, epoch))

    async def _turn_loop(self, overlay: str, hold_s: float, epoch: int) -> None:
        try:
            await asyncio.sleep(hold_s)
        finally:
            # A superseded turn must not clear the overlay of the command that replaced it.
            if epoch == self._motion_epoch and self._state.get("driving") == overlay:
                self._set_driving(None)
        # Reached only when the hold actually completed; a cancelled turn is stopped by
        # whoever cancelled it (drive('stop') / stop_everything() already send a stop).
        driver = self._require_driver()
        try:
            await self._command(lambda: driver.end_turn())
        except Exception:  # noqa: BLE001 - the hold already ended; keep the task quiet
            _LOGGER.warning("end_turn failed", exc_info=True)

    def _cancel_turn(self) -> None:
        self._motion_epoch += 1
        if self._turn is not None and not self._turn.done():
            self._turn.cancel()
        self._turn = None

    def _cancel_pulses(self) -> None:
        self._motion_epoch += 1
        if self._pulses is not None and not self._pulses.done():
            self._pulses.cancel()
        self._pulses = None

    async def _send_move(self, act: str) -> CommandResult:
        driver = self._require_driver()
        async with self._lock:
            position = self._state.get("position") or {}
            heading = position.get("a")
            return await self._command(lambda: driver.move(act, heading=heading))

    async def _send_stop(self) -> CommandResult:
        """Stop motion now: the one command that is never throttled, even when idle."""
        driver = self._require_driver()
        async with self._lock:
            return await self._command(lambda: driver.stop_motion())

    async def goto(self, x: int, y: int) -> None:
        if not self.capabilities.cleaning.supports_clean_type("spot"):
            raise UnsupportedCommand(
                "this robot does not support cleaning a point on the map"
            )
        self._last_input = time.monotonic()
        driver = self._require_driver()
        await self._command(lambda: driver.go_to_point(x, y))

    async def _interrupt_motion(self) -> None:
        """Stop any local pulse/turn sequence before a new autonomous command.

        Returning to the station and starting a room clean are both long autonomous
        commands. A queued manual pulse must not run after them; if one is active, stop it
        on the wire first as well. The UI also disables room-confirm while driving is set,
        but this server-side guard means a stale tab (or the manual Rooms field) cannot race.
        """
        driving = self._state.get("driving")
        self._cancel_pulses()
        self._cancel_turn()
        self._set_driving(None)
        if driving:
            try:
                await self._send_stop()
            except Exception:  # noqa: BLE001 - still try to send the real command
                _LOGGER.warning("move/stop before autonomous command failed", exc_info=True)

    async def return_to_station(self) -> None:
        """Send the robot back to its charging station."""
        if not self.capabilities.station.available:
            raise UnsupportedCommand("this robot has no charging station")
        await self._interrupt_motion()
        self._last_input = time.monotonic()
        self._state["error"] = None
        driver = self._require_driver()
        await self._command(lambda: driver.go_home())

    async def clean_rooms(self, rooms: list[int], count: int = 1) -> None:
        """Start a clean of one or more room ids, count times each.

        The robot applies its current work mode; this method intentionally does not set one.
        """
        capabilities = self.capabilities
        if not capabilities.cleaning.supports_clean_type("rooms"):
            raise UnsupportedCommand("this robot does not support cleaning specific rooms")
        room_ids = [int(room) for room in rooms or []]
        if not room_ids:
            raise ValueError("rooms must contain at least one room id")
        maximum = capabilities.cleaning.room_count_max
        if not 1 <= int(count) <= maximum:
            raise ValueError(f"count must be between 1 and {maximum}")
        await self._interrupt_motion()
        self._last_input = time.monotonic()
        self._state["error"] = None
        driver = self._require_driver()
        await self._command(lambda: driver.clean_rooms(room_ids, int(count)))

    async def set_mode(self, mode: str) -> None:
        capabilities = self.capabilities
        if not capabilities.cleaning.supports_work_mode(mode):
            raise ValueError(
                f"work mode {mode!r} is not supported by this robot "
                f"(supported: {capabilities.cleaning.as_dict()['work_modes']})"
            )
        driver = self._require_driver()
        await self._command(lambda: driver.set_work_mode(mode))

    async def start_clean(self) -> None:
        if not self.capabilities.cleaning.supports_clean_type("auto"):
            raise UnsupportedCommand("this robot does not support automatic cleaning")
        driver = self._require_driver()
        await self._command(lambda: driver.start_clean())

    async def stop_everything(self) -> None:
        """Panic. Stop motion first, then stop a clean/return that was already running."""
        self._cancel_pulses()
        self._cancel_turn()
        self._set_driving(None)
        self._last_input = time.monotonic()
        # Decide before the stop round trip: that reply can carry state events (the robot
        # may report idle), and the clean must still be stopped in that case.
        was_cleaning = self._state.get("state") in {"cleaning", "returning"}
        try:
            await self._send_stop()
        except Exception:  # noqa: BLE001
            _LOGGER.warning("stop_motion failed", exc_info=True)
        if was_cleaning:
            driver = self._require_driver()
            try:
                await self._command(lambda: driver.stop_cleaning())
            except Exception:  # noqa: BLE001
                _LOGGER.warning("stop_cleaning failed", exc_info=True)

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
            _LOGGER.warning(
                "watchdog: no input for %.1fs while %s -- stopping",
                self.settings.watchdog_s,
                driving,
            )
            self._cancel_pulses()
            self._set_driving(None)
            self._state["error"] = "watchdog stopped the robot (client went quiet)"
            try:
                await self._send_stop()
            except Exception:  # noqa: BLE001
                _LOGGER.exception("watchdog stop failed")
