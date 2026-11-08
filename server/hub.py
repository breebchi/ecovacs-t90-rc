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
import uuid
import copy
from contextvars import ContextVar
from collections.abc import AsyncIterator
from collections import deque
from collections.abc import Mapping
from typing import Any, Awaitable, Callable

from .contracts import (ActionRecord, ActionRequest, Caller, ControlRequest, ControlResult,
                        Description, MapContext, Observation, Preview, Reading, ServiceError, StopResult)
from .activity import AT_STATION_TOLERANCE_MM, ActivityTracker, robot_state_name
from .config import Settings
from .map_service import MapService, MapServiceError
from .mission import (
    MissionTracker,
    automation_payload,
    scene_rooms,
    unsupported_automation_payload,
)
from .robot import (
    CHARGER_KIND,
    ROBOT_KIND,
    AvailabilityEvent,
    AutomationSnapshot,
    BatteryEvent,
    CleanTrace,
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
    describe_brands,
)

_LOGGER = logging.getLogger("hub")

#: The overlay label for an angled turn, so state.driving and the activity history keep the
#: drive-act vocabulary the UI speaks (the driver method takes left/right).
_TURN_OVERLAY_ACTS: dict[str, str] = {"left": "turnLeft", "right": "turnRight"}

#: Motion tracking after a manual move/turn or a return. Some firmwares (the measured T90)
#: acknowledge the RCP and then drive for seconds without pushing anything, so a state cache
#: that only listens to pushes freezes at the pre-move pose. The hub polls the driver's typed
#: live reads (`RobotDriver.refresh_state`) until the pose has been quiet for `_MOTION_QUIET_S`.
_MOTION_POLL_S = 0.5
#: How long the pose must stay unchanged before the motion counts as settled. Measured on the
#: T90: a hop can pause for ~2 s mid-drive (obstacle/ manoeuvre), so a shorter window would
#: call the pulse settled before it resumes.
_MOTION_QUIET_S = 2.5
#: How long a tracked motion may take to *start* before the stale cached pose is trusted.
#: Measured on the T90: a pulse from the dock does not change the pose for ~3.5 s (it is
#: still undocking), and the return drive starts ~2 s after the ack. A pulse that the robot
#: ignores settles after this + `_MOTION_QUIET_S`.
_MOVE_GRACE_S = 6.0
_TURN_GRACE_S = 4.0
_RETURN_GRACE_S = 4.0
#: A return that has produced no pose change after this long was not honoured (measured: the
#: T90 accepts `charge`/`go` with code 0 and sometimes just ignores it). The tracker re-sends
#: it once, and gives up after a second window instead of calling the old pose "settled".
_RETURN_START_TIMEOUT_S = 12.0
#: Upper bounds for a pulse/turn track and for a return-to-station track.
_MOTION_TIMEOUT_S = 30.0
_RETURN_TIMEOUT_S = 180.0

#: Read-only automation (schedules/plans) refresh: once on connect, then every 60 s, plus one
#: forced read shortly after a transition into cleaning (a scheduled run may pick a new plan).
_AUTOMATION_REFRESH_S = 60.0
#: A clean transition only forces a refresh when the last read is older than this, so a
#: flapping state cannot turn the transition rule into a poll.
_AUTOMATION_CLEAN_REFRESH_S = 10.0
#: Mission readout (trigger + trace) poll: fast while a clean runs, slow otherwise (still
#: picks up the last-run trace finalisation when idle).
_MISSION_POLL_ACTIVE_S = 5.0
_MISSION_POLL_IDLE_S = 20.0

#: Sentinel for "the mission tracker has not seen this map revision yet".
_UNSET = object()
# Child motion tasks inherit the action fence, checked immediately before native I/O.
_ACTION_FENCE: ContextVar[tuple[str, int, int] | None] = ContextVar("action_fence", default=None)


class RobotHub:
    """Owns the driver, the state cache and every safety rule."""

    def __init__(self, settings: Settings, driver: RobotDriver | None = None) -> None:
        self.instance_id = str(uuid.uuid4())
        self.connection_generation = 0
        self._sequence = 0
        self._receipts: dict[str, float] = {}
        self._reading_values: dict[str, Any] = {}
        self._owner: str | None = None
        self._unreconciled = True
        self._current_action: str | None = None
        self._actions: dict[str, ActionRecord] = {}
        self._primary_commands: set[str] = set()
        self._continuation_failed: set[str] = set()
        self._action_tasks: dict[str, asyncio.Task[Any]] = {}
        self._action_changed: dict[str, asyncio.Event] = {}
        self._admission_lock = asyncio.Lock()
        self._lifecycle_lock = asyncio.Lock()
        self._dispatch_epoch = 0
        self._stopping = 0
        self._service_subscribers: set[asyncio.Queue[Observation]] = set()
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
            "motion": None,
            "error": None,
            "limits": self._build_limits(MotionCapabilities()),
            "capabilities": {},
        }
        self._activity = ActivityTracker()
        self._log: deque[dict[str, Any]] = deque(maxlen=60)
        self._last_input = 0.0
        self._last_heartbeat = 0.0
        self._watchdog: asyncio.Task[Any] | None = None
        self._pulses: asyncio.Task[Any] | None = None
        self._turn: asyncio.Task[Any] | None = None
        self._motion_task: asyncio.Task[Any] | None = None
        self._motion_seq = 0
        self._motion_epoch = 0
        #: Bumped by every logged driver command; a tracker may only auto-retry when no other
        #: command has been issued since it started (a panic stop must never be overridden).
        self._command_epoch = 0
        self._lock = asyncio.Lock()
        self._map_service: MapService | None = None
        # -- M6 read-only automation + current mission ---------------------------------
        self._mission = MissionTracker()
        self._automation = AutomationSnapshot()
        self._automation_fetched: float | None = None
        self._automation_error: str | None = None
        #: None = not started yet, False = the profile has no schedules/plans read,
        #: True = the read is supported (the error field explains failures).
        self._automation_supported: bool | None = None
        self._mission_supported: bool | None = None
        self._trace: CleanTrace | None = None
        self._trace_updated: float | None = None
        self._trace_error: str | None = None
        self._mission_read_error: str | None = None
        #: Room polygons of the active scene, merged for the tracker and plan room names.
        self._scene_room_list: list[dict[str, Any]] = []
        self._mission_rooms_revision: Any = _UNSET
        self._automation_task: asyncio.Task[Any] | None = None
        self._mission_task: asyncio.Task[Any] | None = None
        self._automation_wake = asyncio.Event()
        self._mission_wake = asyncio.Event()
        self._automation_lock = asyncio.Lock()
        self._mission_read_lock = asyncio.Lock()

    # -- lifecycle -----------------------------------------------------------------
    async def start(self) -> None:
        if self._state.get("connected"):
            return
        self.connection_generation += 1
        self._receipts.clear()
        self._reading_values.clear()
        self._unreconciled = True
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
        await self._start_monitors(capabilities)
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
            "frame_id": scene["frame_id"],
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
        # The mission tracker attributes trace points to rooms, so it needs the polygons.
        self._sync_mission_rooms()
        await self._broadcast()
        return scene

    def _subscribe_events(self, driver: RobotDriver) -> None:
        generation = self.connection_generation
        def make(label: str) -> Callable[[Any], Awaitable[None]]:
            async def handler(event: Any) -> None:
                if generation == self.connection_generation and driver is self._driver:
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
            previous = self._state.get("state")
            name = robot_state_name(getattr(event, "state", event))
            self._state["state"] = name
            self._activity.set_robot_state(name)
            if name in {"cleaning", "returning"} and self._current_action is None:
                self._unreconciled = True
            if name == "cleaning" and previous != "cleaning":
                # A scheduled run can change the plan: force one automation refresh, but
                # only for this transition (not on every poll of the cleaning state).
                self._request_automation_refresh()
                # Read the new run's trigger/trace now instead of after the idle poll
                # interval, so the first mission frame is 1/3 of a clean, not already done.
                self._mission_wake.set()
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
            # Robot and station readings are independent canonical observations.
            deebot = next(
                (p for p in positions if getattr(p, "kind", None) == ROBOT_KIND), None
            )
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
                    and (scene.get("mid") != mid
                         or (getattr(event, "revision", None) is not None and scene.get("revision") != event.revision)
                         or (getattr(event, "frame_id", None) is not None and scene.get("frame_id") != event.frame_id))
                    and self._map_service is not None
                ):
                    self._map_service.invalidate()
                    scene = None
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
        # Receipt time changes only when the corresponding driver event arrives.
        if label == "position":
            if any(getattr(p, "kind", None) == ROBOT_KIND for p in positions):
                self._receipts["position"] = time.time()
            if any(getattr(p, "kind", None) == CHARGER_KIND for p in positions):
                self._receipts["station"] = time.time()
        else:
            self._receipts[label] = time.time()
        if label == "station_state":
            self._state["station_state"] = str(getattr(event, "state", event))
        if label != "position":
            if label == "stats":
                value = {"area": event.area, "time_s": event.time_s, "type": event.type}
            elif label == "error":
                value = {"code": event.code, "description": event.description}
            elif label == "available":
                value = event.available
            else:
                value = self._state.get(label)
            self._reading_values[label] = copy.deepcopy(value)
        self._sync_mission_inputs()
        await self._broadcast()

    def _at_station(self) -> bool | None:
        """Distance-derived: are the live robot and charger poses within tolerance?"""
        position = self._state.get("position")
        station = self._state.get("station")
        if not position or not station:
            return None
        if position.get("x") is None or position.get("y") is None:
            return None
        distance = math.hypot(
            position["x"] - station["x"], position["y"] - station["y"]
        )
        return distance <= AT_STATION_TOLERANCE_MM

    def _recompute_at_station(self) -> None:
        """at_station is derived from the two live poses, never assumed from a command."""
        self._activity.set_at_station(self._at_station())

    # -- read-only automation + current mission (M6) ---------------------------------
    async def _start_monitors(self, capabilities: RobotCapabilities) -> None:
        """Start the two read-only poll loops and fill the first automation snapshot.

        The automation snapshot is awaited once here (contract: "once on connect"); the
        mission readout is the first iteration of its own loop, so connecting never waits for
        a long trace read. Both loops are cancelled and awaited in `close()`.
        """
        automation = capabilities.automation
        self._automation_supported = bool(automation.schedules or automation.plans)
        self._mission_supported = bool(automation.trace)
        if self._automation_supported:
            await self._refresh_automation()
        else:
            self._automation = AutomationSnapshot()
            self._automation_error = "not supported by this robot"
            self._mission.set_automation(self._automation)
        if not self._mission_supported:
            self._mission_read_error = "not supported by this robot"
            self._trace_error = self._mission_read_error
            self._mission.set_mission_readout(
                None, error=self._mission_read_error, trace_error=self._trace_error
            )
        self._automation_task = asyncio.create_task(self._automation_loop())
        self._mission_task = asyncio.create_task(self._mission_loop())
        # Let the first (read-only) mission iteration run before start() returns: a fake or
        # simulated driver answers instantly, and the UI must not wait for a whole poll.
        await asyncio.sleep(0)

    async def _stop_monitors(self) -> None:
        """Cancel and await the read-only poll loops (never leave a task behind on close)."""
        tasks = [
            task
            for task in (self._automation_task, self._mission_task)
            if task is not None
        ]
        self._automation_task = None
        self._mission_task = None
        for task in tasks:
            try:
                task.cancel()
            except RuntimeError:
                # The task's event loop is already closed (tests start and close a hub in
                # separate asyncio.run() calls); cancelling it is all we can do.
                pass
        if tasks:
            try:
                await asyncio.gather(*tasks, return_exceptions=True)
            except (RuntimeError, ValueError):
                # Same cross-loop case: a task belongs to a loop this coroutine is not
                # running on. The tasks hold no resources once cancelled.
                pass
        self._automation_wake.clear()
        self._mission_wake.clear()

    def _automation_state(self) -> dict[str, Any]:
        """The `state.automation` payload (cached snapshot + live next-run arithmetic)."""
        if self._automation_supported is False:
            return unsupported_automation_payload()
        map_state = self._state.get("map")
        active_mid = map_state.get("mid") if isinstance(map_state, Mapping) else None
        return automation_payload(
            self._automation,
            active_mid=active_mid,
            rooms=self._scene_room_list,
            now=time.time(),
            fetched=self._automation_fetched,
            error=self._automation_error,
        )

    async def _refresh_automation(self) -> bool:
        """One read-only schedules/plans read; failures are logged, kept and never fatal."""
        driver = self._driver
        if driver is None or not self._state.get("connected"):
            return False
        async with self._automation_lock:
            try:
                snapshot = await driver.read_automation()
            except UnsupportedCommand as exc:
                self._automation_supported = False
                self._automation_error = str(exc) or "not supported by this robot"
                _LOGGER.info("automation reads are not supported: %s", exc)
                self._mission.set_automation(self._automation)
                await self._broadcast()
                return False
            except Exception as exc:  # noqa: BLE001 - a failed read must not crash the hub
                self._automation_error = (
                    f"automation read failed: {type(exc).__name__}: {exc}"
                )
                _LOGGER.debug("automation read failed", exc_info=True)
                await self._broadcast()
                return False
            self._automation = snapshot
            self._automation_fetched = time.time()
            self._automation_error = None
            self._automation_supported = True
        self._mission.set_automation(self._automation)
        await self._broadcast()
        return True

    async def _automation_loop(self) -> None:
        """Refresh automation every 60 s or earlier when a clean transition asked for it."""
        try:
            while True:
                try:
                    await asyncio.wait_for(
                        self._automation_wake.wait(), timeout=_AUTOMATION_REFRESH_S
                    )
                except asyncio.TimeoutError:
                    pass
                self._automation_wake.clear()
                await self._refresh_automation()
        except asyncio.CancelledError:
            raise

    def _request_automation_refresh(self) -> None:
        """Ask the loop for one refresh after a transition into cleaning (not every poll).

        Only if the last read is older than the grace window: a run can start seconds after
        connect, and re-reading two RCPs immediately would be redundant.
        """
        if self._automation_supported is False:
            return
        fetched = self._automation_fetched
        if fetched is not None and (time.time() - fetched) < _AUTOMATION_CLEAN_REFRESH_S:
            return
        self._automation_wake.set()

    async def _refresh_mission(self, *, full: bool = False) -> bool:
        """One read-only mission readout (trigger + trace), cached for `/api/trace`.

        The hub keeps the last decoded `CleanTrace` and passes it to the driver, which pages
        only the new points while the same run grows. `full=True` forces a full re-read (the
        `/api/trace?refresh=1` path). A failed read keeps the last data and surfaces a string;
        it never raises into the poll loop.
        """
        driver = self._driver
        if driver is None or not self._state.get("connected"):
            return False
        async with self._mission_read_lock:
            previous = None if full else self._trace
            try:
                readout = await driver.read_mission(previous)
            except UnsupportedCommand as exc:
                self._mission_supported = False
                self._mission_read_error = str(exc) or "not supported by this robot"
                _LOGGER.info("mission reads are not supported: %s", exc)
                self._trace_error = self._mission_read_error
                self._sync_mission_inputs()
                self._mission.set_mission_readout(
                    None,
                    error=self._mission_read_error,
                    trace_error=self._trace_error,
                )
                await self._broadcast()
                return False
            except Exception as exc:  # noqa: BLE001 - keep last data, never crash the hub
                self._mission_read_error = (
                    f"mission read failed: {type(exc).__name__}: {exc}"
                )
                _LOGGER.debug("mission read failed", exc_info=True)
                self._trace_error = self._mission_read_error
                self._sync_mission_inputs()
                self._mission.set_mission_readout(
                    None,
                    error=self._mission_read_error,
                    trace_error=self._trace_error,
                )
                await self._broadcast()
                return False
            self._mission_read_error = None
            self._trace_error = None
            if readout.trace is not None:
                self._trace = readout.trace
                self._trace_updated = time.time()
        self._sync_mission_inputs()
        self._mission.set_mission_readout(readout)
        await self._broadcast()
        return True

    async def _mission_loop(self) -> None:
        """Poll the mission readout: 5 s while a clean runs, 20 s otherwise.

        A transition into `cleaning` sets `_mission_wake`, so the first read of a new run
        happens immediately (the trigger/trace are then read-only and bounded) and the
        following reads keep the 5 s cleaning cadence.
        """
        try:
            while True:
                if self._mission_supported is not False:
                    await self._refresh_mission()
                state = self._state.get("state")
                delay = (
                    _MISSION_POLL_ACTIVE_S
                    if state in {"cleaning", "paused"}
                    else _MISSION_POLL_IDLE_S
                )
                try:
                    await asyncio.wait_for(self._mission_wake.wait(), timeout=delay)
                except asyncio.TimeoutError:
                    pass
                self._mission_wake.clear()
        except asyncio.CancelledError:
            raise

    def _sync_mission_inputs(self) -> None:
        """Feed the tracker the caller-owned clock, activity, pose and room polygons."""
        self._mission.set_now(time.time())
        self._mission.set_activity_snapshot(self._activity.snapshot())
        position = self._state.get("position") or {}
        self._mission.set_pose(position.get("x"), position.get("y"))
        self._sync_mission_rooms()

    def _sync_mission_rooms(self) -> None:
        """Push the active scene's room polygons to the tracker when the map revision changes."""
        scene = self._map_service.scene if self._map_service is not None else None
        revision = scene.get("revision") if isinstance(scene, Mapping) else None
        if self._mission_rooms_revision is not _UNSET and revision == self._mission_rooms_revision:
            return
        rooms = scene_rooms(scene)
        self._scene_room_list = rooms
        self._mission_rooms_revision = revision
        self._mission.set_rooms(rooms)

    async def trace_payload(self, *, refresh: bool = False) -> tuple[dict[str, Any], int]:
        """`GET /api/trace` body and status, served from the hub's cached trace.

        `refresh=True` forces one full read-only `read_mission()` trace read. A disconnected
        hub answers 503, a profile without the trace capability 409; both with empty points.
        A failed read keeps the cached points and adds an `error` string.
        """
        empty: dict[str, Any] = {
            "clean_id": None,
            "mid": None,
            "total": 0,
            "points": [],
            "updated": None,
        }
        driver = self._driver
        if driver is None or not self._state.get("connected"):
            return {**empty, "error": "robot is not connected"}, 503
        if self._mission_supported is False:
            return {**empty, "error": "not supported by this robot"}, 409
        if refresh:
            await self._refresh_mission(full=True)
        trace = self._trace
        if trace is None:
            error = self._mission_read_error
            return {**empty, "error": error}, 503 if error else 200
        points = [
            [point.x, point.y, 1 if point.connected else 0] for point in trace.points
        ]
        return (
            {
                "clean_id": trace.clean_id,
                "mid": trace.mid,
                "total": trace.total_count,
                "points": points,
                "updated": self._trace_updated,
                "error": self._trace_error or self._mission_read_error,
            },
            200,
        )

    async def close(self) -> None:
        # Only a manual sequence that is actually running needs a stop on the wire. The
        # robot accepts a stop even while docked, so an unconditional stop made a gateway
        # restart look like "the robot drove forward by itself". Startup and an idle shutdown
        # must therefore never command the robot. Capture the driving state before cancelling
        # the tasks that own it.
        was_driving = self._state.get("driving")
        motion = self._state.get("motion") or {}
        was_driving = was_driving or (motion.get("active") and motion.get("kind") in {"move", "turn"})
        self._invalidate_actions("connection closed")
        self.connection_generation += 1
        self._receipts.clear()
        self._reading_values.clear()
        self._unreconciled = True
        await self._stop_monitors()
        self._cancel_pulses()
        self._cancel_turn()
        self._cancel_motion_tracking()
        if self._watchdog is not None:
            self._watchdog.cancel()
            self._watchdog = None
        driver = self._driver
        if driver is not None:
            if was_driving:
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
        # Same for the read-only automation/mission caches: nothing is fabricated while
        # disconnected, the next connection fills them from the robot again.
        self._mission.reset()
        self._automation = AutomationSnapshot()
        self._automation_fetched = None
        self._automation_error = None
        self._automation_supported = None
        self._mission_supported = None
        self._trace = None
        self._trace_updated = None
        self._trace_error = None
        self._mission_read_error = None
        self._scene_room_list = []
        self._mission_rooms_revision = _UNSET

    # -- state / subscribers ---------------------------------------------------------
    @property
    def state(self) -> dict[str, Any]:
        return {
            **self._state,
            "activity": self._activity.snapshot(),
            "automation": self._automation_state(),
            "mission": self._mission.snapshot(),
            "log": list(self._log),
        }

    async def subscribe(self) -> AsyncIterator[Observation]:
        queue: asyncio.Queue[Observation] = asyncio.Queue(maxsize=1)
        self._service_subscribers.add(queue)
        try:
            snapshot = await self.observe()
            yield snapshot
            while True:
                deadlines = [reading.received_at + self.settings.freshness_s
                             for reading in snapshot.readings.values()
                             if reading.fresh and reading.received_at is not None]
                timeout = max(.001, min(deadlines) - time.time()) if deadlines else None
                try:
                    await asyncio.wait_for(queue.get(), timeout=timeout)
                except asyncio.TimeoutError:
                    self._sequence += 1
                snapshot = await self.observe()
                yield snapshot
        finally:
            self._service_subscribers.discard(queue)

    async def _broadcast(self) -> None:
        self._sequence += 1
        if self._service_subscribers:
            snapshot = await self.observe()
            for queue in tuple(self._service_subscribers):
                if queue.full():
                    queue.get_nowait()
                queue.put_nowait(snapshot)

    # -- capabilities / limits -------------------------------------------------------
    def _build_limits(self, motion: MotionCapabilities) -> dict[str, Any]:
        """state.limits: settings policy merged with the brand's motion model."""
        pulse_gap_s = self.settings.effective_pulse_gap_s(motion.pulse_gap_s)
        return {
            "watchdog_ms": int(self.settings.watchdog_s * 1000),
            "min_move_interval_ms": int(self.settings.min_move_interval_s * 1000),
            "pulse_gap_ms": int(round(pulse_gap_s * 1000)),
            "turn_rate_deg_s": motion.turn_rate_deg_s,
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
        self, call: Callable[[], Awaitable[CommandResult]], *, context: bool = True
    ) -> CommandResult:
        """Run one driver command: time it, log the wire payload, surface errors."""
        self._check_fence(context=context)
        fence = _ACTION_FENCE.get()
        if context and fence is not None:
            await self._refresh_action_map(self._actions[fence[0]].request)
            self._check_fence(context=context)
        self._command_epoch += 1
        started = time.monotonic()
        try:
            result = await call()
        except Exception as exc:
            # A command that never produced a result (link/transport failure) must be visible
            # in state even when it was sent from a background task; re-raise for the caller.
            self._state["error"] = f"command failed: {type(exc).__name__}: {exc}"
            await self._broadcast()
            raise
        fence = _ACTION_FENCE.get()
        if fence and fence[0] in self._actions:
            record = self._actions[fence[0]]
            if record.id not in self._primary_commands:
                self._primary_commands.add(record.id)
                record.acknowledgement = result.acknowledgement
            else:
                record.observed_result.setdefault("continuation_acknowledgements", []).append(result.acknowledgement)
                if not result.ok:
                    self._continuation_failed.add(record.id)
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

    async def _send_raw(self, rcp: str, body: Any = None) -> dict[str, Any]:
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
        self._sync_mission_inputs()

    async def _drive(self, act: str, pulses: int = 1) -> None:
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
        self._cancel_pulses()
        self._cancel_turn()
        count = max(1, min(int(pulses), 10))
        # Capture the epoch AFTER cancelling: the cancelled loop must not clear the overlay
        # of the sequence that replaced it (a same-act re-drive is a new sequence).
        epoch = self._motion_epoch
        self._set_driving(act)
        self._state["error"] = None
        self._pulses = asyncio.create_task(self._pulse_loop(act, count, epoch))
        # The RCP ack is the start of the hop, not the end of it: track the live pose until
        # the robot is actually quiet (the T90 pushes nothing after a manual pulse).
        self._start_motion_tracking(
            "move", grace_s=_MOVE_GRACE_S, timeout_s=_MOTION_TIMEOUT_S
        )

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
                try:
                    result = await self._send_move(act, epoch=epoch)
                    if not result.ok:
                        if self.capabilities.motion.style == "continuous" and result.acknowledgement == "unknown":
                            await self._send_stop()
                        return
                except Exception:  # noqa: BLE001 - already surfaced in state.error by _command
                    _LOGGER.warning("move %s did not reach the robot", act, exc_info=True)
                    if _ACTION_FENCE.get() is not None:
                        raise
                    return
            if self.capabilities.motion.style == "continuous":
                await asyncio.sleep(self.settings.watchdog_s)
                if epoch == self._motion_epoch:
                    await self._send_stop()
        finally:
            # Only the sequence that still owns the overlay may clear it.
            if epoch == self._motion_epoch and self._state.get("driving") == act:
                self._set_driving(None)
            await self._broadcast()

    async def _turn_angle(self, direction: str, degrees: float) -> None:
        """Rotate by approximately degrees.

        A hold-turn brand sends a bare turn and the hub interrupts it when the angle is
        reached; an exact-angle brand returns from begin_turn immediately (hold 0, no
        overlay, no end_turn). An invalid direction is the driver's ValueError.
        """
        capabilities = self.capabilities
        hold_s = capabilities.motion.turn_hold_s(degrees)
        self._cancel_pulses()
        self._cancel_turn()
        self._cancel_motion_tracking()
        epoch = self._motion_epoch
        self._last_input = time.monotonic()
        self._state["error"] = None
        heading = (self._state.get("position") or {}).get("a")
        driver = self._require_driver()
        # Await the start synchronously: an invalid direction or an unsupported turn is a
        # ValueError for the API instead of an exception lost in a background task.
        command_epoch = self._command_epoch
        result = await self._command(lambda: driver.begin_turn(direction, degrees=degrees, heading=heading))
        if not result.ok:
            if result.acknowledgement == "unknown":
                await self._send_stop()
            return
        if epoch != self._motion_epoch or self._command_epoch != command_epoch + 1:
            return  # superseded while the turn command was in flight
        self._start_motion_tracking(
            "turn", grace_s=_TURN_GRACE_S, timeout_s=_MOTION_TIMEOUT_S
        )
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
        if epoch != self._motion_epoch:
            return
        driver = self._require_driver()
        result: CommandResult | None = None
        try:
            result = await self._command(lambda: driver.end_turn(), context=False)
        except Exception:  # noqa: BLE001 - the hold already ended; keep the task quiet
            _LOGGER.warning("end_turn failed", exc_info=True)
        if epoch != self._motion_epoch:
            return
        if result is None or not result.ok:
            # The hold ended but its stop did not reach the robot. The overlay is already
            # cleared and the watchdog rightly exempts bounded sequences, so a robot whose
            # turn command does not self-terminate would keep rotating: send an explicit
            # stop as the fallback. (The T90's bare turn self-terminates after ~4.2 s; a
            # brand with a continuous turn commands depends on this stop.)
            try:
                await self._send_stop()
            except Exception:  # noqa: BLE001 - nothing more we can do; keep the task quiet
                _LOGGER.exception("fallback stop after a failed end_turn failed")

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

    async def _send_move(self, act: str, *, epoch: int | None = None) -> CommandResult:
        driver = self._require_driver()
        async with self._lock:
            if epoch is not None and epoch != self._motion_epoch:
                raise asyncio.CancelledError
            position = self._state.get("position") or {}
            heading = position.get("a")
            return await self._command(lambda: driver.move(act, heading=heading))

    async def _send_stop(self) -> CommandResult:
        """Stop motion now: the one command that is never throttled, even when idle."""
        driver = self._require_driver()
        async with self._lock:
            return await self._command(lambda: driver.stop_motion(), context=False)

    async def _clean_at_point(self, x: int, y: int) -> None:
        if not self.capabilities.point_cleaning:
            raise UnsupportedCommand(
                "this robot does not support cleaning a point on the map"
            )
        self._last_input = time.monotonic()
        driver = self._require_driver()
        await self._command(lambda: driver.clean_at_point(x, y))

    async def _interrupt_motion(self) -> None:
        """Stop any local pulse/turn sequence before a new autonomous command.

        Returning to the station and starting a room clean are both long autonomous
        commands. A queued manual pulse must not run after them; if one is active, stop it
        on the wire first as well. The UI also disables room-confirm while driving is set,
        but this server-side guard means a stale tab (or the manual Rooms field) cannot race.
        """
        driving = self._state.get("driving")
        motion = self._state.get("motion")
        # An in-flight manual hop/turn must be stopped on the wire before the autonomous
        # command. A tracked *return* is not manual motion: the new command supersedes it and
        # the tracker is simply replaced (a stop would interrupt the docking approach).
        motion_active = bool(
            isinstance(motion, Mapping)
            and motion.get("active")
            and motion.get("kind") in {"move", "turn"}
        )
        self._cancel_pulses()
        self._cancel_turn()
        self._cancel_motion_tracking()
        self._set_driving(None)
        if driving or motion_active:
            try:
                await self._send_stop()
            except Exception:  # noqa: BLE001 - still try to send the real command
                _LOGGER.warning("move/stop before autonomous command failed", exc_info=True)

    async def _return_to_station(self) -> None:
        """Send the robot back to its charging station."""
        if not self.capabilities.station.available:
            raise UnsupportedCommand("this robot has no charging station")
        await self._interrupt_motion()
        self._last_input = time.monotonic()
        self._state["error"] = None
        # Capture the generation before awaiting the RCP: a stop (or another command) issued
        # while `charge` is in flight must win, not be undone by the tracker's auto re-send.
        motion_seq = self._motion_seq
        command_epoch = self._command_epoch
        driver = self._require_driver()
        await self._command(lambda: driver.go_home())
        if (
            self._motion_seq != motion_seq
            or self._command_epoch != command_epoch + 1
        ):
            _LOGGER.info("return command was superseded while in flight; not tracking it")
            return
        # The ack means "the robot accepted the return", not "it is docked": follow the pose
        # until it actually stops (and reconcile docked from that live pose).
        self._start_motion_tracking(
            "return", grace_s=_RETURN_GRACE_S, timeout_s=_RETURN_TIMEOUT_S
        )

    async def _clean_rooms(self, rooms: list[str], count: int = 1) -> None:
        """Start a clean of one or more room ids, count times each.

        The robot applies its current work mode; this method intentionally does not set one.
        """
        capabilities = self.capabilities
        if not capabilities.cleaning.supports_clean_type("rooms"):
            raise UnsupportedCommand("this robot does not support cleaning specific rooms")
        room_ids = [str(room) for room in rooms or []]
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

    async def _set_mode(self, mode: str) -> None:
        capabilities = self.capabilities
        if not capabilities.cleaning.supports_work_mode(mode):
            raise ValueError(
                f"work mode {mode!r} is not supported by this robot "
                f"(supported: {capabilities.cleaning.as_dict()['work_modes']})"
            )
        driver = self._require_driver()
        await self._command(lambda: driver.set_work_mode(mode))

    async def _start_clean(self) -> None:
        if not self.capabilities.cleaning.supports_clean_type("auto"):
            raise UnsupportedCommand("this robot does not support automatic cleaning")
        driver = self._require_driver()
        await self._command(lambda: driver.start_clean())

    # -- motion tracking -------------------------------------------------------------
    def _start_motion_tracking(
        self, kind: str, *, grace_s: float, timeout_s: float
    ) -> None:
        """Poll the live pose after a bounded motion until the robot is actually quiet.

        The command ack is the *start* of the motion. On the measured T90 a manual pulse is
        acknowledged in ~100 ms and the robot then drives for ~5 s, pushing nothing at all;
        the cached pose would stay at the pre-move value. The tracker asks the driver for a
        typed live read (`refresh_state`) every `_MOTION_POLL_S` and publishes
        `state.motion`, so `state.position`/`at_station` stop lying during and after a move,
        and MCP's `robot_settle`/`robot_wait_for_idle` can wait for the physical motion.
        """
        self._cancel_motion_tracking()
        seq = self._motion_seq
        position = self._state.get("position") or {}
        start_position: dict[str, Any] | None = None
        if position.get("x") is not None and position.get("y") is not None:
            start_position = {
                "x": position.get("x"),
                "y": position.get("y"),
                "a": position.get("a"),
            }
        self._state["motion"] = {
            "active": True,
            "kind": kind,
            "started": time.time(),
            "elapsed_s": 0.0,
            "quiet_s": 0.0,
            "refresh_errors": 0,
            "start_position": start_position,
            "settled": False,
            "timeout": False,
        }
        self._motion_task = asyncio.create_task(
            self._motion_loop(
                seq, kind, grace_s, timeout_s, start_position, self._command_epoch
            )
        )

    def _cancel_motion_tracking(self) -> None:
        """Stop tracking; the next command owns the robot again."""
        self._motion_seq += 1
        if self._motion_task is not None and not self._motion_task.done():
            self._motion_task.cancel()
        self._motion_task = None
        if self._state.get("motion") is not None:
            self._state["motion"] = None

    def _bounded_motion_running(self) -> bool:
        return bool(
            (self._pulses is not None and not self._pulses.done())
            or (self._turn is not None and not self._turn.done())
        )

    def _pose_key(self) -> tuple[Any, Any, Any] | None:
        position = self._state.get("position")
        if not position or position.get("x") is None or position.get("y") is None:
            return None
        return (position.get("x"), position.get("y"), position.get("a"))

    def _motion_delta(
        self, start_position: dict[str, Any] | None
    ) -> dict[str, Any]:
        """Measured displacement for the tracker payload; null when a pose is missing."""
        position = self._state.get("position")
        if start_position is None or position is None:
            return {"distance_mm": None, "heading_change_deg": None}
        dx = position["x"] - start_position["x"]
        dy = position["y"] - start_position["y"]
        before = start_position.get("a")
        after = position.get("a")
        heading: float | None = None
        if before is not None and after is not None:
            heading = round(
                (float(after) - float(before) + 180.0) % 360.0 - 180.0, 1
            )
        return {"distance_mm": round(math.hypot(dx, dy)), "heading_change_deg": heading}

    async def _motion_loop(
        self,
        seq: int,
        kind: str,
        grace_s: float,
        timeout_s: float,
        start_position: dict[str, Any] | None,
        start_command_epoch: int,
    ) -> None:
        started = time.monotonic()
        initial_key = self._pose_key()
        last_key = initial_key
        last_change = started
        moved = False
        # A return is retried once if the robot never starts moving after the charge RCP.
        window_start = started
        return_retries = 1 if kind == "return" else 0
        retried = False
        pose_seen = False
        refresh_errors = 0
        settled = False
        timed_out = False
        try:
            while True:
                await asyncio.sleep(_MOTION_POLL_S)
                if seq != self._motion_seq:
                    return
                try:
                    receipt = self._receipts.get("position")
                    await self._require_driver().refresh_state()
                    refresh_errors = 0
                    pose_seen = pose_seen or self._receipts.get("position") != receipt
                except Exception:  # noqa: BLE001 - a failed read only means "no update"
                    refresh_errors += 1
                    _LOGGER.debug("motion refresh failed", exc_info=True)
                now = time.monotonic()
                key = self._pose_key()
                if key is not None:
                    if initial_key is None:
                        initial_key = key
                    if key != last_key:
                        last_key = key
                        last_change = now
                    if key != initial_key:
                        moved = True
                elapsed = now - started
                quiet = now - last_change
                at_station = self._at_station()
                # A return the robot never started is not a settle: the T90 sometimes takes
                # the charge RCP (code 0) and does nothing. Re-send it once after the start
                # window, then give up honestly instead of calling the stale pose "docked".
                if kind == "return" and not moved and not at_station:
                    window = now - window_start
                    if window >= _RETURN_START_TIMEOUT_S:
                        # Re-send only when the live pose is readable *and* no other command
                        # has been issued since this tracker started: a panic stop, a clean
                        # or a raw RCP must never be overridden by an automatic re-send.
                        can_retry = (
                            return_retries > 0
                            and pose_seen
                            and refresh_errors == 0
                            and self._command_epoch == start_command_epoch
                        )
                        if can_retry:
                            _LOGGER.warning(
                                "return command was accepted but the robot did not move "
                                "for %.0fs; sending it again",
                                window,
                            )
                            return_retries -= 1
                            retried = True
                            window_start = now
                            last_change = now
                            if seq != self._motion_seq:
                                return
                            try:
                                await self._command(
                                    lambda: self._retry_return(seq, start_command_epoch)
                                )
                            except Exception:  # noqa: BLE001 - tracker reports the timeout
                                _LOGGER.warning(
                                    "re-sending the return failed", exc_info=True
                                )
                            continue
                        timed_out = True
                        break
                # A running pulse train / held turn is not done even if a gap makes the pose
                # look quiet; it is one motion until the sequence ends. A tracker that cannot
                # read the pose (refresh_errors) never claims "quiet" — it runs to the timeout.
                # A return settles only once the robot has moved (or already is at the dock).
                settled = (
                    not self._bounded_motion_running()
                    and pose_seen
                    and refresh_errors == 0
                    and self._fresh("position")
                    and elapsed >= grace_s
                    and quiet >= _MOTION_QUIET_S
                    and (kind != "return" or moved or bool(at_station))
                )
                timed_out = timed_out or elapsed >= timeout_s
                self._state["motion"] = {
                    **self._state["motion"],
                    "active": True,
                    "elapsed_s": round(elapsed, 1),
                    "quiet_s": round(quiet, 1),
                    "refresh_errors": refresh_errors,
                    "retried": retried,
                    "moved": moved,
                }
                await self._broadcast()
                if settled or timed_out:
                    break
            # The pose may have been updated by the last live read; recompute derived facts
            # before deciding docked/idle. Only a confirmed-quiet settle may rewrite them.
            self._recompute_at_station()
            reconciled = self._reconcile_pose_state() if settled else False
            final = {
                "active": False,
                "kind": kind,
                "started": self._state["motion"]["started"],
                "elapsed_s": round(time.monotonic() - started, 1),
                "quiet_s": round(time.monotonic() - last_change, 1),
                "refresh_errors": refresh_errors,
                "start_position": start_position,
                "settled": settled,
                "timeout": timed_out,
                "retried": retried,
                "moved": moved,
                "reconciled_state": reconciled,
            }
            final.update(self._motion_delta(start_position))
            self._state["motion"] = final
            await self._broadcast()
            _LOGGER.info(
                "motion %s %s after %.1fs: %s, moved %s mm",
                kind,
                "settled" if settled else "timed out",
                final["elapsed_s"],
                self._state.get("state"),
                final.get("distance_mm"),
            )
        except asyncio.CancelledError:
            raise
        finally:
            if seq == self._motion_seq and self._motion_task is asyncio.current_task():
                self._motion_task = None

    def _reconcile_pose_state(self) -> bool:
        """Bring the coarse docked/idle state in line with the live pose after a settle.

        The T90's work-state reply reports `idle` whether the robot is docked or standing in
        the room, and after a manual pulse it reports nothing at all; the pose is then the
        only authority for that one distinction. Only the coarse docked/idle pair is rewritten
        — a genuine cleaning/returning/paused/error report is never replaced. This is a
        pose-derived display state (75 mm tolerance): a stale charger pose can mis-infer the
        dock, so it is not a safety interlock.
        """
        at_station = self._at_station()
        if at_station is None:
            return False
        current = self._state.get("state")
        if at_station and current in {None, "unknown", "idle", "returning"}:
            target = "docked"
        elif not at_station and current in {None, "unknown", "docked"}:
            # The T90 reports idle whether it is docked or standing in the room; a quiet pose
            # away from the charger means the coarse state is idle, even if no state event
            # ever arrived after this connection.
            target = "idle"
        else:
            return False
        if target == current:
            return False
        self._state["state"] = target
        self._activity.set_robot_state(target)
        return True

    # -- safety ----------------------------------------------------------------------
    async def _watchdog_loop(self) -> None:
        """If the driver goes quiet while moving, stop the robot ourselves.

        A bounded sequence (pulse train or hold turn) is exempt: it already ends with its own
        stop, and a client that asked for a 180 degree turn is not "quiet" while the hub holds
        the command. Without this exemption the default 1.5 s watchdog cut every T90 turn
        longer than ~77 degrees short, because the hold is server-side work, not client input.
        """
        while True:
            await asyncio.sleep(0.1)
            record = self._actions.get(self._current_action) if self._current_action else None
            if (record and record.state in {"accepted", "running"}
                    and record.request.operation in {"move", "turn"}
                    and time.monotonic() - self._last_heartbeat >= self.settings.watchdog_s):
                await self.stop(Caller(id="deadman"))
                continue
            driving = self._state.get("driving")
            if driving is None:
                continue
            if self._pulses is not None and not self._pulses.done():
                continue  # a bounded pulse sequence is running; it stops itself
            if self._turn is not None and not self._turn.done():
                continue  # a bounded hold turn is running; end_turn stops it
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

    # -- shared application boundary -----------------------------------------------
    def _fresh(self, field: str) -> bool:
        received = self._receipts.get(field)
        return bool(self._state.get("connected") and received is not None
                    and time.time() - received <= self.settings.freshness_s)

    def _map_context(self) -> MapContext | None:
        scene = self._map_service.scene if self._map_service else None
        if not scene or not self._state.get("map", {}).get("loaded"):
            return None
        return MapContext(mid=str(scene["mid"]), frame_id=scene["frame_id"], revision=scene["revision"])

    def _policy_allows(self) -> bool:
        device = self._state.get("device", {})
        return not self.settings.read_only and bool(
            self.settings.allow_unverified
            or (device.get("profile_verified") and device.get("profile_supported")))

    async def describe(self) -> Description:
        declared = copy.deepcopy(self._state.get("capabilities", {}))
        effective = copy.deepcopy(declared)
        if not self._policy_allows():
            if "drive" in effective:
                effective["drive"]["acts"] = []
                effective["drive"]["turn"]["style"] = "none"
            if "cleaning" in effective:
                effective["cleaning"].update(clean_types=[], work_modes=[])
            effective.update(point_cleaning=False, point_navigation=False, raw_commands=False)
            if "station" in effective:
                effective["station"]["available"] = False
        else:
            effective["raw_commands"] = bool(self.settings.allow_raw and declared.get("raw_commands"))
        return Description(instance_id=self.instance_id, brand=self._state.get("device", {}).get("brand", self.settings.brand),
                           profile=self._state.get("device", {}).get("profile") or self.settings.profile,
                           policy={"read_only": self.settings.read_only,
                                   "allow_unverified": self.settings.allow_unverified,
                                   "allow_raw": self.settings.allow_raw},
                           declared_capabilities=declared, effective_capabilities=effective, brands=describe_brands())

    async def observe(self) -> Observation:
        readings = {key: Reading(value=copy.deepcopy(self._reading_values.get(key, self._state.get(key))),
                                received_at=received, fresh=self._fresh(key))
                    for key, received in self._receipts.items()}
        for key in ("position", "state", "battery", "station", "work_mode", "station_state"):
            readings.setdefault(key, Reading(value=copy.deepcopy(self._state.get(key))))
        return Observation(instance_id=self.instance_id, connection_generation=self.connection_generation,
                           sequence=self._sequence, generated_at=time.time(),
                           connected=bool(self._state.get("connected")),
                           device=copy.deepcopy(self._state.get("device", {})),
                           capabilities=(await self.describe()).effective_capabilities,
                           control_owner=self._owner, unreconciled=self._unreconciled,
                           readings=readings, map=self._map_context(), current_action=self._current_action,
                           state={**copy.deepcopy(self.state), "capabilities": (await self.describe()).effective_capabilities})

    async def connect(self, caller: Caller) -> Observation:
        if self._stopping:
            raise ServiceError("conflict", "stop attempts are still in progress")
        async with self._lifecycle_lock:
            if not self._state.get("connected"):
                try:
                    await self.start()
                except Exception as exc:
                    await self.close()
                    raise ServiceError("unavailable", str(exc)) from exc
        await self._broadcast()
        return await self.observe()

    async def disconnect(self, caller: Caller) -> Observation:
        if self._stopping:
            raise ServiceError("conflict", "stop attempts are still in progress")
        async with self._lifecycle_lock:
            if self._owner is not None and self._owner != caller.id:
                raise ServiceError("conflict", "another caller owns control")
            await self.close()
        await self._broadcast()
        return await self.observe()

    async def get_map(self, *, refresh: bool = False) -> dict:
        if not self._state.get("connected"):
            raise ServiceError("unavailable", "robot is disconnected")
        if not self.capabilities.map.available:
            raise ServiceError("unsupported", "this robot has no floorplan")
        try:
            return await self.ensure_map(refresh=refresh)
        except Exception as exc:
            raise ServiceError("unavailable", str(exc)) from exc

    async def get_trace(self, *, refresh: bool = False) -> dict:
        payload, status = await self.trace_payload(refresh=refresh)
        if status != 200:
            raise ServiceError("unsupported" if status in {409, 501} else "unavailable", str(payload.get("error", "trace unavailable")))
        return payload

    def _recovery_evidence(self) -> bool:
        record = self._actions.get(self._current_action) if self._current_action else None
        if record and record.request.operation in {"move", "turn", "raw"}:
            return False  # idle can be reported during motion; raw effects are deliberately unclassified
        return self._fresh("state") and self._reading_values.get("state") in {"idle", "docked", "charging"}

    async def take_control(self, caller: Caller, request: ControlRequest) -> ControlResult:
        if self._stopping:
            raise ServiceError("conflict", "stop attempts are still in progress")
        if (self._state.get("connected") and not request.reviewed_recovery
                and self._current_action is None
                and (not self._fresh("state") or (self.capabilities.pose and not self._fresh("position")))):
            await self._refresh_state_evidence()
        async with self._admission_lock:
            if self._stopping:
                raise ServiceError("conflict", "stop attempts are still in progress")
            if self._current_action is not None:
                current = self._actions[self._current_action]
                recovered = self._recovery_evidence() and self._receipts.get("state", 0) > current.updated_at
                if not request.reviewed_recovery and not recovered:
                    raise ServiceError("conflict", "an action is active or requires recovery")
                if current.state not in {"unknown", "failed", "canceled"}:
                    raise ServiceError("conflict", "stop the active action before recovery")
            if self._unreconciled:
                if request.reviewed_recovery or self._recovery_evidence():
                    self._unreconciled = False
                    self._current_action = None
                else:
                    raise ServiceError("conflict", "fresh idle evidence or reviewed recovery is required")
            if self._owner not in {None, caller.id} and not request.takeover:
                raise ServiceError("conflict", "another caller owns control; explicit takeover is required")
            self._owner = caller.id
            self._last_input = self._last_heartbeat = time.monotonic()
        await self._broadcast()
        return ControlResult(owner=self._owner, unreconciled=self._unreconciled)

    async def release_control(self, caller: Caller) -> ControlResult:
        async with self._admission_lock:
            self._require_owner(caller)
            if self._current_action or self._unreconciled:
                raise ServiceError("conflict", "action outcome must be reconciled before releasing control")
            self._owner = None
        await self._broadcast()
        return ControlResult(owner=None)

    async def heartbeat(self, caller: Caller) -> ControlResult:
        self._require_owner(caller)
        self._last_input = self._last_heartbeat = time.monotonic()
        return ControlResult(owner=self._owner, unreconciled=self._unreconciled)

    async def _refresh_state_evidence(self) -> None:
        generation, driver, epoch = self.connection_generation, self._require_driver(), self._dispatch_epoch
        if self._stopping:
            raise ServiceError("conflict", "stop attempts are still in progress")
        try:
            await driver.refresh_state()
        except Exception as exc:
            raise ServiceError("unavailable", f"state refresh failed: {exc}") from exc
        if generation != self.connection_generation or driver is not self._driver or epoch != self._dispatch_epoch:
            raise ServiceError("stale", "connection or control context changed during state refresh")
        if self._stopping:
            raise ServiceError("conflict", "stop attempts are still in progress")

    def _require_owner(self, caller: Caller) -> None:
        if self._owner != caller.id:
            raise ServiceError("conflict", "take control before submitting commands")

    def _validate_action(self, request: ActionRequest, *, preview: bool = False, freshness: bool = True) -> None:
        if not self._state.get("connected"):
            raise ServiceError("unavailable", "robot is disconnected")
        if request.expected_instance_id != self.instance_id or request.expected_connection_generation != self.connection_generation:
            raise ServiceError("stale", "application instance or connection generation changed")
        if request.expected_map_revision is not None and request.expected_map_revision != self._map_context():
            raise ServiceError("stale", "map context changed")
        if not preview and not self._policy_allows():
            raise ServiceError("forbidden", "robot control is disabled by policy")
        c, op, args = self.capabilities, request.operation, request.arguments
        if op == "raw" and not self.settings.allow_raw:
            raise ServiceError("forbidden", "raw commands are disabled")
        supported = {
            "move": lambda: args.direction in c.motion.acts,
            "turn": lambda: c.motion.turn_style != "none" and args.degrees <= c.motion.turn_max_degrees,
            "clean_rooms": lambda: c.cleaning.supports_clean_type("rooms"),
            "clean_at_point": lambda: c.point_cleaning,
            "navigate_to": lambda: c.point_navigation,
            "automatic_clean": lambda: c.cleaning.supports_clean_type("auto"),
            "work_mode": lambda: c.cleaning.supports_work_mode(args.mode),
            "return_to_station": lambda: c.station.available,
            "raw": lambda: c.raw_commands,
        }
        if not supported[op]():
            raise ServiceError("unsupported", f"{op} is unsupported by this robot")
        if op in {"clean_rooms", "clean_at_point", "navigate_to"}:
            if request.expected_map_revision is None or self._map_context() is None:
                raise ServiceError("stale", "this operation requires current map context")
            scene = self._map_service.scene
            if op == "clean_rooms":
                if args.count > c.cleaning.room_count_max:
                    raise ServiceError("invalid", "room repetition exceeds model limit")
                if not set(args.rooms).issubset({str(room["id"]) for room in scene["rooms"]}):
                    raise ServiceError("invalid", "room IDs do not belong to the current map")
            else:
                bounds = scene["bounds"]
                if not (bounds["min_x"] <= args.x <= bounds["max_x"] and bounds["min_y"] <= args.y <= bounds["max_y"]):
                    raise ServiceError("invalid", "point is outside map bounds")
        if op in {"move", "turn"} and (not c.pose or (freshness and not self._fresh("position"))):
            raise ServiceError("stale", "manual motion requires a fresh robot pose")

    async def preview(self, caller: Caller, request: ActionRequest) -> Preview:
        # Preview evaluates physical validity even in read-only policy, without acquiring control.
        self._validate_action(request, preview=True, freshness=False)
        if request.operation in {"move", "turn"} and not self._fresh("position"):
            await self._refresh_state_evidence()
        await self._refresh_action_map(request)
        self._validate_action(request, preview=True)
        return Preview(request=request, effect=f"{request.operation}: {request.arguments.model_dump()}")

    def _prune_actions(self) -> None:
        cutoff = time.time() - 1800
        for action_id, record in list(self._actions.items()):
            if record.completed_at is not None and record.completed_at < cutoff and action_id != self._current_action:
                del self._actions[action_id]
                self._action_changed.pop(action_id, None)
                self._action_tasks.pop(action_id, None)
                self._primary_commands.discard(action_id)
                self._continuation_failed.discard(action_id)

    def _retained_request(self, caller: Caller, request: ActionRequest) -> ActionRecord | None:
        self._prune_actions()
        for record in self._actions.values():
            if record.caller_id == caller.id and record.request.request_id == request.request_id:
                if record.request != request:
                    raise ServiceError("conflict", "request ID was already used with a different payload")
                return record.model_copy(deep=True)
        return None

    async def _refresh_action_map(self, request: ActionRequest) -> None:
        expected = request.expected_map_revision
        if expected is None:
            return
        if self._map_service is None or self._driver is None or self._driver.map_provider is None:
            raise ServiceError("stale", "map context is unavailable")
        generation, epoch = self.connection_generation, self._dispatch_epoch
        try:
            descriptor = await self._driver.map_provider.active_map()
        except Exception as exc:
            raise ServiceError("unavailable", f"map revision check failed: {exc}") from exc
        if generation != self.connection_generation or epoch != self._dispatch_epoch:
            raise ServiceError("stale", "connection or control context changed during map refresh")
        current = (MapContext(mid=str(descriptor.mid), frame_id=descriptor.frame_id,
                              revision=dict(descriptor.revision)) if descriptor else None)
        if current != expected:
            self._map_service.invalidate()
            self._state["map"]["loaded"] = False
            raise ServiceError("stale", "live map revision changed; reload the map before retrying")

    async def submit(self, caller: Caller, request: ActionRequest) -> ActionRecord:
        retained = self._retained_request(caller, request)
        if retained is not None:
            return retained
        self._require_owner(caller)
        self._validate_action(request, freshness=False)
        if request.operation in {"move", "turn"} and not self._fresh("position"):
            await self._refresh_state_evidence()
        await self._refresh_action_map(request)
        async with self._admission_lock:
            retained = self._retained_request(caller, request)
            if retained is not None:
                return retained
            if self._stopping:
                raise ServiceError("conflict", "stop attempts are still in progress")
            self._require_owner(caller)
            self._validate_action(request)
            if self._current_action or self._unreconciled:
                raise ServiceError("conflict", "robot is busy or requires recovery")
            if len(self._actions) >= 256:
                raise ServiceError("conflict", "action record capacity reached; retained records cannot be evicted")
            now = time.time()
            record = ActionRecord(id=str(uuid.uuid4()), caller_id=caller.id, request=request.model_copy(deep=True),
                                  connection_generation=self.connection_generation, created_at=now, updated_at=now)
            self._actions[record.id] = record
            self._action_changed[record.id] = asyncio.Event()
            self._current_action = record.id
            if request.operation in {"move", "turn"}:
                self._last_heartbeat = time.monotonic()
            self._action_tasks[record.id] = asyncio.create_task(self._run_action(record, self._dispatch_epoch))
        await self._broadcast()
        return record.model_copy(deep=True)

    def _check_fence(self, *, context: bool = True) -> None:
        fence = _ACTION_FENCE.get()
        if fence is not None:
            action_id, generation, epoch = fence
            if (self._current_action != action_id or generation != self.connection_generation
                    or epoch != self._dispatch_epoch):
                raise asyncio.CancelledError
            request = self._actions[action_id].request
            if context and request.expected_map_revision is not None and request.expected_map_revision != self._map_context():
                raise ServiceError("stale", "map context changed before native dispatch")

    def _update_action(self, record: ActionRecord, state: str, *, reason: str | None = None) -> None:
        record.state = state
        record.reason = reason
        record.updated_at = time.time()
        if state in {"succeeded", "failed", "canceled", "unknown"}:
            record.completed_at = record.updated_at
        self._action_changed[record.id].set()
        self._action_changed[record.id] = asyncio.Event()

    async def _run_action(self, record: ActionRecord, epoch: int) -> None:
        token = _ACTION_FENCE.set((record.id, record.connection_generation, epoch))
        try:
            self._check_fence()
            self._validate_action(record.request)
            self._update_action(record, "running")
            await self._broadcast()
            request, args = record.request, record.request.arguments
            start_receipts = dict(self._receipts)
            if request.operation == "move":
                await self._drive(args.direction, args.pulses)
                if self._pulses:
                    await self._pulses
            elif request.operation == "turn":
                await self._turn_angle(args.direction, args.degrees)
                if self._turn:
                    await self._turn
            elif request.operation == "clean_rooms":
                await self._clean_rooms(args.rooms, args.count)
            elif request.operation == "clean_at_point":
                await self._clean_at_point(args.x, args.y)
            elif request.operation == "navigate_to":
                await self._command(lambda: self._require_driver().navigate_to_point(args.x, args.y))
            elif request.operation == "automatic_clean":
                await self._start_clean()
            elif request.operation == "work_mode":
                await self._set_mode(args.mode)
            elif request.operation == "return_to_station":
                await self._return_to_station()
            elif request.operation == "raw":
                await self._send_raw(args.rcp, args.body)
            self._check_fence()
            if record.acknowledgement == "rejected":
                self._cancel_motion_tracking()
                self._update_action(record, "failed", reason="native command rejected")
                self._current_action = None
                return
            if record.id in self._continuation_failed:
                self._unreconciled = True
                self._update_action(record, "unknown", reason="a continuation command was not acknowledged")
                return
            if request.operation == "work_mode" and record.acknowledgement == "accepted":
                record.observed_result = {"reported_mode": self._state.get("work_mode"),
                                          "mode_confirmed": self._receipts.get("work_mode") != start_receipts.get("work_mode")
                                          and self._state.get("work_mode") == args.mode}
                self._update_action(record, "succeeded", reason="native acknowledgement; reported mode is separate evidence")
                self._current_action = None
                return
            if request.operation in {"move", "turn", "return_to_station"} and self._motion_task:
                await self._motion_task
                self._check_fence()
                motion = dict(self._state.get("motion") or {})
                record.observed_result.update(motion)
                if motion.get("settled"):
                    if request.operation != "return_to_station":
                        # Stillness is observable; command achievement requires model calibration.
                        record.observed_result["requested_motion_achieved"] = None
                        self._unreconciled = True
                        self._update_action(record, "unknown", reason="observed stillness; requested displacement is not verified")
                        return
                    if self._fresh("state") and self._receipts.get("state", 0) > record.created_at and self._reading_values.get("state") in {"docked", "charging"}:
                        self._update_action(record, "succeeded", reason="fresh docking evidence")
                        self._current_action = None
                        return
            self._unreconciled = True
            self._update_action(record, "unknown", reason="native acknowledgement does not establish physical completion")
        except asyncio.CancelledError:
            if record.state not in {"canceled", "unknown", "stopping"}:
                self._unreconciled = True
                self._update_action(record, "unknown", reason="dispatch interrupted; physical outcome unknown")
        except Exception as exc:
            self._unreconciled = True
            self._update_action(record, "unknown", reason=f"{type(exc).__name__}: {exc}")
        finally:
            _ACTION_FENCE.reset(token)
            await self._broadcast()

    async def get_action(self, action_id: str) -> ActionRecord:
        self._prune_actions()
        if action_id not in self._actions:
            raise ServiceError("missing", "action is absent or expired; inspect current robot state")
        return self._actions[action_id].model_copy(deep=True)

    async def wait_action(self, action_id: str, *, timeout_s: float = 30) -> ActionRecord:
        if not math.isfinite(timeout_s) or not 0 <= timeout_s <= 30:
            raise ServiceError("invalid", "timeout_s must be between 0 and 30")
        record = await self.get_action(action_id)
        if record.state not in {"succeeded", "failed", "canceled", "unknown"}:
            event = self._action_changed[action_id]
            try:
                await asyncio.wait_for(event.wait(), timeout_s)
            except asyncio.TimeoutError:
                pass
        return await self.get_action(action_id)

    def _invalidate_actions(self, reason: str) -> None:
        self._dispatch_epoch += 1
        for action_id, task in tuple(self._action_tasks.items()):
            if not task.done() and task is not asyncio.current_task():
                task.cancel()
        if self._current_action:
            record = self._actions[self._current_action]
            self._update_action(record, "unknown", reason=reason)
            self._unreconciled = True

    async def cancel(self, caller: Caller, action_id: str) -> StopResult:
        await self.get_action(action_id)
        if action_id != self._current_action:
            raise ServiceError("conflict", "action no longer owns the physical lane")
        return await self.stop(caller)

    async def stop(self, caller: Caller) -> StopResult:
        self._stopping += 1
        try:
            current = self._actions.get(self._current_action) if self._current_action else None
            operation = current.request.operation if current else None
            # Invalidate queued native work before the first await, including held-turn fallback stops.
            self._invalidate_actions("stop requested; interruption not yet confirmed")
            if current is not None:
                self._update_action(current, "stopping", reason="native stop attempts in progress")
            self._cancel_pulses()
            self._cancel_turn()
            self._cancel_motion_tracking()
            self._set_driving(None)
            if not self._state.get("connected") or self._driver is None:
                if current is not None:
                    self._update_action(current, "unknown", reason="disconnected; no native stop attempt")
                return StopResult(local_cancellation=current is not None, attempted=False, errors=["robot is disconnected"])
            was_cleaning = (self._state.get("state") in {"cleaning", "returning"}
                            or operation in {"clean_rooms", "clean_at_point", "automatic_clean", "return_to_station", "navigate_to", "raw"})
            await self._broadcast()
            before = time.time()
            results, errors = [], []
            token = _ACTION_FENCE.set(None)
            try:
                if self.capabilities.stop_motion:
                    try:
                        results.append(await self._send_stop())
                    except Exception as exc:
                        errors.append(str(exc))
                if was_cleaning and self.capabilities.stop_cleaning_effect != "none":
                    try:
                        results.append(await self._command(lambda: self._require_driver().stop_cleaning()))
                    except Exception as exc:
                        errors.append(str(exc))
            finally:
                _ACTION_FENCE.reset(token)
            # Some models report idle throughout manual motion; it cannot prove interruption.
            observed = bool(was_cleaning and operation not in {"move", "turn", "raw"}
                            and self._receipts.get("state", 0) >= before
                            and self._reading_values.get("state") in {"idle", "docked", "charging", "paused"})
            effect = self.capabilities.stop_cleaning_effect if was_cleaning else "hold" if self.capabilities.stop_motion else "none"
            if observed and effect != "return":
                self._unreconciled = False
                if self._current_action:
                    self._update_action(self._actions[self._current_action], "canceled", reason="fresh interruption evidence")
                    self._current_action = None
            elif results or errors:
                self._unreconciled = True
            result = StopResult(local_cancellation=current is not None, attempted=bool(results or errors),
                              acknowledgement="accepted" if results and all(r.ok for r in results) and not errors else "rejected" if any(r.acknowledgement == "rejected" for r in results) and not errors else "unknown",
                              observed_interruption=observed, effect=effect, errors=errors)
            if current is not None:
                current.observed_result["stop"] = result.model_dump(mode="json")
                if current.state == "stopping":
                    self._update_action(current, "unknown", reason="stop attempted; physical interruption unconfirmed")
            await self._broadcast()
            return result
        finally:
            self._stopping -= 1

    async def _retry_return(self, seq: int, command_epoch: int) -> CommandResult:
        if seq != self._motion_seq or self._command_epoch != command_epoch + 1:
            raise asyncio.CancelledError
        return await self._require_driver().go_home()
