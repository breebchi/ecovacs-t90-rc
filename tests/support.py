"""Reusable, brand-neutral test doubles for the gateway test suite.

Everything here implements one of the frozen contracts in `server.robot`:

* `FakeEventBus` - an `EventSource`: subscribe and emit canonical events.
* `FakeDriver`    - a complete `RobotDriver`: configurable identity/capabilities, every
  command recorded as `(method, args, kwargs)`, no network.
* `FakeMapProvider` - a `MapProvider` over a small in-memory scene and an opaque revision.
* `FakeBrandPlugin` - a `BrandPlugin` factory wrapping a `FakeDriver`.
* `FakeRobotLink`  - a `RobotLink` (the brand-internal seam) that records wire payloads and
  pushes fake robot events; used by the Ecovacs driver tests.

They are dependency-free (stdlib only), offline, and async-friendly: awaiting an emit calls
the subscribed hub callbacks directly, so event handling is deterministic.
"""

from __future__ import annotations

import asyncio
import copy
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any, Awaitable, Callable, Mapping, Sequence

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from server.config import Settings
from server.robot import (
    AutomationSnapshot,
    CleanTrace,
    CommandResult,
    MapDescriptor,
    MissionReadout,
    ModelProfile,
    RobotCapabilities,
    MotionCapabilities, CleaningCapabilities, StationCapabilities, MapCapabilities,
    CANONICAL_DRIVE_ACTS, CANONICAL_WORK_MODES, CANONICAL_CLEAN_TYPES,
    RobotCommandError,
    RobotEvent,
    RobotIdentity,
    UnsupportedCommand,
)

__all__ = [
    "FakeBrandPlugin",
    "FakeDriver",
    "FakeEventBus",
    "FakeMapProvider",
    "FakeRobotLink",
    "simple_scene",
    "wait_until",
]


async def wait_until(
    predicate: Callable[[], bool],
    *,
    timeout: float = 2.0,
    interval: float = 0.01,
) -> bool:
    """Await until predicate() is true (or the timeout expires). Returns the final value.

    Hub behaviour is task-based (pulse loops, turns, the watchdog), so tests poll a
    deterministic condition instead of sleeping a fixed amount.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(interval)
    return bool(predicate())


# --------------------------------------------------------------------------------------
# event source
# --------------------------------------------------------------------------------------
class FakeEventBus:
    """In-memory `EventSource`: `on` subscribes, `emit` awaits every callback.

    Subscription is safe before "start" (there is no start): the hub subscribes first and
    the test emits afterwards, exactly like a driver replaying buffered early events.
    """

    def __init__(self) -> None:
        self._handlers: dict[type, list[Callable[[Any], Awaitable[None]]]] = {}
        self.emitted: list[RobotEvent] = []
        self.subscriptions: list[type] = []

    def on(
        self, event_type: type, callback: Callable[[Any], Awaitable[None]]
    ) -> Callable[[], None]:
        self.subscriptions.append(event_type)
        handlers = self._handlers.setdefault(event_type, [])
        handlers.append(callback)

        def unsubscribe() -> None:
            try:
                handlers.remove(callback)
            except ValueError:  # already unsubscribed
                pass

        return unsubscribe

    def handler_count(self, event_type: type) -> int:
        return len(self._handlers.get(event_type, ()))

    @property
    def subscribed_types(self) -> tuple[type, ...]:
        return tuple(self.subscriptions)

    async def emit(self, event: RobotEvent) -> None:
        """Publish one canonical event to every matching subscriber, in order."""
        self.emitted.append(event)
        for event_type, handlers in list(self._handlers.items()):
            if isinstance(event, event_type):
                for callback in list(handlers):
                    await callback(event)

    async def emit_all(self, events: Sequence[RobotEvent]) -> None:
        for event in events:
            await self.emit(event)

    def emitted_of(self, event_type: type) -> list[RobotEvent]:
        return [event for event in self.emitted if isinstance(event, event_type)]


# --------------------------------------------------------------------------------------
# driver
# --------------------------------------------------------------------------------------
#: The RCP a fake driver reports for each command method (the hub logs this wire shape).
_METHOD_RCP: dict[str, str] = {
    "move": "move",
    "stop_motion": "move",
    "begin_turn": "move",
    "end_turn": "move",
    "go_home": "charge",
    "clean_at_point": "clean_V2",
    "clean_rooms": "clean_V2",
    "start_clean": "clean_V2",
    "stop_cleaning": "clean_V2",
    "set_work_mode": "setWorkMode",
}

_TURN_ACTS = frozenset({"turnLeft", "turnRight", "turnAround"})


class FakeDriver:
    """A complete `RobotDriver` that records commands instead of sending them.

    `commands` holds `(method, args, kwargs)` tuples in call order. Answer behaviour can be
    tweaked per test: `results` overrides a command's `CommandResult`, and `fail_methods` /
    `unsupported_methods` make a method raise `RobotCommandError` / `UnsupportedCommand`.
    Capability checks are opt-in (`enforce_capabilities`): the hub is supposed to validate
    first, so the default fake never second-guesses it.
    """

    def __init__(
        self,
        *,
        identity: RobotIdentity | None = None,
        capabilities: RobotCapabilities | None = None,
        events: FakeEventBus | None = None,
        map_provider: Any | None = None,
        start_error: Exception | None = None,
    ) -> None:
        self.identity = identity or RobotIdentity(
            brand="fake",
            name="Fake robot",
            model="FAKE",
            device_class="fakeclass",
            device_id="fake-did",
            ui_logic="fake_ui",
        )
        self.capabilities = capabilities or RobotCapabilities(
            motion=MotionCapabilities(acts=frozenset(CANONICAL_DRIVE_ACTS), pulse_gap_s=5.5,
                min_interval_s=0.25, turn_style="hold", turn_rate_deg_s=51.4,
                turn_steps_deg=(15.0, 30.0, 45.0, 90.0, 180.0), turn_min_hold_s=0.06),
            cleaning=CleaningCapabilities(work_modes=frozenset(CANONICAL_WORK_MODES),
                clean_types=frozenset(CANONICAL_CLEAN_TYPES), room_count_max=5),
            station=StationCapabilities(available=True), map=MapCapabilities(available=True, rooms=True),
            pose=True, point_cleaning=True, stop_motion=True, stop_cleaning_effect="return", raw_commands=True,
        )
        self.events = events or FakeEventBus()
        self.map_provider = map_provider
        self.start_error = start_error
        self.started = False
        self.stopped = False
        self.commands: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
        self.results: dict[str, CommandResult] = {}
        self.fail_methods: set[str] = set()
        self.unsupported_methods: set[str] = set()
        self.enforce_capabilities = False
        self.delay_s = 0.0
        #: How often the hub's motion tracker has asked for a live read.
        self.refreshes = 0
        #: Optional coroutine run by `refresh_state()`; tests use it to publish poses as if
        #: the link had answered the read (the fake has no wire, so this *is* the live pose).
        self.refresh_handler: Callable[[], Awaitable[None]] | None = None
        # -- M6 read-only reads (never commands) ---------------------------------------
        #: The snapshot `read_automation()` answers with; tests replace it per scenario.
        self.automation = AutomationSnapshot()
        #: The readout `read_mission()` answers with.
        self.mission = MissionReadout()
        #: Optional callable building the readout per call (receives the previous trace).
        self.mission_read_handler: (
            Callable[[CleanTrace | None], MissionReadout] | None
        ) = None
        #: Read methods the hub invoked, in order (read-only observation, no commands).
        self.reads: list[str] = []
        #: The `previous_trace` argument of every `read_mission()` call.
        self.mission_previous_traces: list[CleanTrace | None] = []
        self.automation_reads = 0
        self.mission_reads = 0

    # -- lifecycle -----------------------------------------------------------------
    async def start(self) -> None:
        if self.start_error is not None:
            raise self.start_error
        self.started = True

    async def stop(self) -> None:
        self.stopped = True
        self.started = False

    async def refresh_state(self) -> None:
        """No link to read: count the poll and let a test publish the live pose."""
        self.refreshes += 1
        self.reads.append("refresh_state")
        if self.refresh_handler is not None:
            await self.refresh_handler()

    # -- read-only automation / mission reads (M6) ---------------------------------
    async def read_automation(self) -> AutomationSnapshot:
        """Record the read and answer the configured snapshot (no wire, no command)."""
        self.automation_reads += 1
        self.reads.append("read_automation")
        if "read_automation" in self.fail_methods:
            raise RobotCommandError("fake read_automation link failure")
        if "read_automation" in self.unsupported_methods:
            raise UnsupportedCommand("fake read_automation is unsupported")
        return self.automation

    async def read_mission(self, previous_trace: CleanTrace | None = None) -> MissionReadout:
        """Record the read and answer the configured readout (no wire, no command)."""
        self.mission_reads += 1
        self.reads.append("read_mission")
        self.mission_previous_traces.append(previous_trace)
        if "read_mission" in self.fail_methods:
            raise RobotCommandError("fake read_mission link failure")
        if "read_mission" in self.unsupported_methods:
            raise UnsupportedCommand("fake read_mission is unsupported")
        if self.mission_read_handler is not None:
            return self.mission_read_handler(previous_trace)
        return self.mission

    # -- inspection helpers --------------------------------------------------------
    def calls(self, method: str) -> list[tuple[tuple[Any, ...], dict[str, Any]]]:
        return [(args, kwargs) for name, args, kwargs in self.commands if name == method]

    def method_names(self) -> list[str]:
        return [name for name, _, _ in self.commands]

    def clear(self) -> None:
        self.commands.clear()

    async def publish(self, event: RobotEvent) -> None:
        """Emit a canonical event through this driver's event source."""
        await self.events.emit(event)

    # -- command plumbing ----------------------------------------------------------
    async def _command(
        self,
        method: str,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
        body: Any,
        *,
        rcp: str | None = None,
    ) -> CommandResult:
        self.commands.append((method, args, kwargs))
        if self.delay_s > 0:
            await asyncio.sleep(self.delay_s)
        self._enforce(method, args, kwargs)
        if method in self.fail_methods:
            raise RobotCommandError(f"fake {method} link failure")
        if method in self.unsupported_methods:
            raise UnsupportedCommand(f"fake {method} is unsupported")
        override = self.results.get(method)
        if override is not None:
            return override
        return CommandResult(rcp=rcp or _METHOD_RCP[method], body=body, acknowledgement="accepted", code=0, message="ok")

    def _enforce(self, method: str, args: tuple[Any, ...], kwargs: dict[str, Any]) -> None:
        if not self.enforce_capabilities:
            return
        caps = self.capabilities
        if method == "move":
            act = str(args[0]) if args else ""
            if not caps.supports_drive(act):
                raise UnsupportedCommand(f"drive act {act!r} is not supported")
        elif method == "begin_turn":
            direction = str(args[0]) if args else ""
            act = "turnLeft" if direction == "left" else "turnRight"
            if not caps.supports_drive(act):
                raise UnsupportedCommand(f"turn {direction!r} is not supported")
        elif method == "go_home":
            if not caps.station.available:
                raise UnsupportedCommand("no charging station")
        elif method in {"clean_at_point", "clean_rooms"}:
            if not caps.map.available:
                raise UnsupportedCommand("no map support")
            if method == "clean_rooms" and not caps.supports_clean_type("rooms"):
                raise UnsupportedCommand("room cleaning is not supported")
        elif method == "start_clean":
            if not caps.supports_clean_type("auto"):
                raise UnsupportedCommand("auto cleaning is not supported")
        elif method == "set_work_mode":
            mode = str(args[0]) if args else ""
            if not caps.supports_work_mode(mode):
                raise UnsupportedCommand(f"work mode {mode!r} is not supported")
        elif method == "send_raw":
            if not caps.raw_commands:
                raise UnsupportedCommand("raw commands are not supported")

    # -- motion --------------------------------------------------------------------
    async def move(self, act: str, *, heading: int | None = None) -> CommandResult:
        body: dict[str, Any] = {"act": act}
        if act in _TURN_ACTS and heading is not None:
            body["a"] = int(heading)
        return await self._command("move", (act,), {"heading": heading}, body)

    async def stop_motion(self) -> CommandResult:
        return await self._command("stop_motion", (), {}, {"act": "stop"})

    async def begin_turn(self, direction: str, *, degrees: float, heading: int | None = None) -> CommandResult:
        body: dict[str, Any] = {"act": direction}
        if heading is not None:
            body["a"] = int(heading)
        return await self._command("begin_turn", (direction,), {"heading": heading, "degrees": degrees}, body)

    async def end_turn(self) -> CommandResult:
        return await self._command("end_turn", (), {}, {"act": "stop"})

    # -- cleaning / station --------------------------------------------------------
    async def go_home(self) -> CommandResult:
        return await self._command("go_home", (), {}, {"act": "go"})

    async def clean_at_point(self, x: int, y: int) -> CommandResult:
        body = {"act": "start", "content": {"type": "mapPoint", "value": f"{x},{y}"}}
        return await self._command("clean_at_point", (x, y), {}, body)

    async def navigate_to_point(self, x: int, y: int) -> CommandResult:
        return await self._command("navigate_to_point", (x, y), {}, {"x": x, "y": y}, rcp="navigate")

    async def clean_rooms(self, rooms: Sequence[str], count: int = 1) -> CommandResult:
        value = ";".join(f"{count},{room}" for room in rooms)
        body = {"act": "start", "content": {"type": "freeClean", "value": value}}
        return await self._command("clean_rooms", (list(rooms),), {"count": count}, body)

    async def start_clean(self) -> CommandResult:
        body = {"act": "start", "content": {"type": "auto"}}
        return await self._command("start_clean", (), {}, body)

    async def stop_cleaning(self) -> CommandResult:
        body = {"act": "stop_and_return", "content": {"type": ""}}
        return await self._command("stop_cleaning", (), {}, body)

    async def set_work_mode(self, mode: str) -> CommandResult:
        return await self._command("set_work_mode", (mode,), {}, {"workMode": mode})

    async def send_raw(self, rcp: str, body: Any = None) -> CommandResult:
        return await self._command("send_raw", (rcp,), {"body": body}, body, rcp=rcp)


# --------------------------------------------------------------------------------------
# map provider
# --------------------------------------------------------------------------------------
def simple_scene() -> dict[str, Any]:
    """A tiny but canonical two-room scene: the minimum a `MapProvider` must return."""
    return {
        "units": "mm",
        "frame_id": "fake:fake-map",
        "bounds": {
            "min_x": 0,
            "min_y": 0,
            "max_x": 8000,
            "max_y": 6000,
            "width": 8000,
            "height": 6000,
        },
        "layers": {
            "outline": [
                {
                    "id": "1",
                    "closed": True,
                    "points": [
                        {"x": 0, "y": 0},
                        {"x": 8000, "y": 0},
                        {"x": 8000, "y": 6000},
                        {"x": 0, "y": 6000},
                    ],
                    "point_count": 4,
                }
            ],
            "room": [
                {
                    "id": "1",
                    "closed": True,
                    "points": [
                        {"x": 400, "y": 400},
                        {"x": 3600, "y": 400},
                        {"x": 3600, "y": 5600},
                        {"x": 400, "y": 5600},
                    ],
                    "point_count": 4,
                    "room_id": "1",
                    "name": "Room one",
                },
                {
                    "id": "2",
                    "closed": True,
                    "points": [
                        {"x": 4000, "y": 400},
                        {"x": 7600, "y": 400},
                        {"x": 7600, "y": 5600},
                        {"x": 4000, "y": 5600},
                    ],
                    "point_count": 4,
                    "room_id": "2",
                    "name": "Room two",
                },
            ],
            "blockline": [],
        },
        "rooms": [
            {"id": "1", "name": "Room one", "center_x_mm": 2000, "center_y_mm": 3000},
            {"id": "2", "name": "Room two", "center_x_mm": 5800, "center_y_mm": 3000},
        ],
    }


class FakeMapProvider:
    """In-memory `MapProvider`: one descriptor, one scene, call counters.

    `descriptor` is the active map (`None` = the robot has no floorplan yet); `revision`
    is opaque brand data that the generic service only compares for equality. Change the
    revision (or `descriptor`) between `ensure` calls to force a refetch.
    """

    def __init__(
        self,
        descriptor: MapDescriptor | None = None,
        scene: Mapping[str, Any] | None = None,
    ) -> None:
        self.descriptor: MapDescriptor | None = (
            descriptor
            if descriptor is not None
            else MapDescriptor(
                mid="fake-map",
                frame_id="fake:fake-map",
                name="Fake map",
                angle_deg=0,
                revision={"mid": "fake-map", "backup_id": "1", "mts": 1700000000},
            )
        )
        self.scene: dict[str, Any] = (
            copy.deepcopy(dict(scene)) if scene is not None else simple_scene()
        )
        self.active_map_calls = 0
        self.load_scene_calls = 0
        self.loaded_descriptors: list[MapDescriptor] = []
        self.fail_active_map: Exception | None = None
        self.fail_load_scene: Exception | None = None
        self.delay_s = 0.0

    async def active_map(self) -> MapDescriptor | None:
        self.active_map_calls += 1
        if self.delay_s > 0:
            await asyncio.sleep(self.delay_s)
        if self.fail_active_map is not None:
            raise self.fail_active_map
        return self.descriptor

    async def load_scene(self, descriptor: MapDescriptor) -> Mapping[str, Any]:
        self.load_scene_calls += 1
        self.loaded_descriptors.append(descriptor)
        if self.delay_s > 0:
            await asyncio.sleep(self.delay_s)
        if self.fail_load_scene is not None:
            raise self.fail_load_scene
        return copy.deepcopy(self.scene)

    def bump_revision(self, **changes: Any) -> None:
        """Change the opaque revision so the service sees a new map revision."""
        if self.descriptor is None:
            raise AssertionError("FakeMapProvider has no active descriptor")
        revision = {**dict(self.descriptor.revision), **changes}
        self.descriptor = replace(self.descriptor, revision=revision)


# --------------------------------------------------------------------------------------
# brand plugin
# --------------------------------------------------------------------------------------
class FakeBrandPlugin:
    """A `BrandPlugin` that records the settings it was asked to build a driver from.

    `models` is the brand's `known_models()` catalogue, in matching order; pass
    `ModelProfile` objects when a test needs a multi-generation family (/api/brands,
    registry.describe()).

    """

    def __init__(
        self,
        name: str = "fake",
        *,
        display_name: str | None = None,
        supports_simulation: bool = True,
        driver: Any | None = None,
        driver_factory: Callable[[Settings], Any] | None = None,
        models: Sequence[ModelProfile] | None = None,
        profile: str | None = None,
        profile_label: str | None = None,
        protocol: str | None = None,
        profile_verified: bool | None = None,
    ) -> None:
        self.name = name
        self.display_name = display_name or f"{name.title()} (fake)"
        self.supports_simulation = supports_simulation
        self.driver = driver
        self.driver_factory = driver_factory
        self.models: tuple[ModelProfile, ...] = tuple(models or ())
        # Identity metadata a single-model fake driver reports (multi-model tests pass
        # their own identity to FakeDriver instead).
        self.profile = profile
        self.profile_label = profile_label
        self.protocol = protocol
        self.profile_verified = profile_verified
        self.created_with: list[Settings] = []
        self.create_error: Exception | None = None

    def known_models(self) -> tuple[ModelProfile, ...]:
        return self.models

    def create_driver(self, settings: Settings) -> Any:
        self.created_with.append(settings)
        if self.create_error is not None:
            raise self.create_error
        if self.driver_factory is not None:
            return self.driver_factory(settings)
        if self.driver is not None:
            return self.driver
        return FakeDriver(
            identity=RobotIdentity(
                brand=self.name,
                name=self.display_name,
                model="FAKE",
                device_class="fakeclass",
                device_id=f"{self.name}-did",
                simulated=bool(settings.simulate),
                profile=self.profile,
                profile_label=self.profile_label,
                protocol=self.protocol,
                profile_verified=self.profile_verified,
            )
        )


# --------------------------------------------------------------------------------------
# robot link (brand-internal seam)
# --------------------------------------------------------------------------------------
class FakeRobotLink:
    """In-memory `RobotLink`: records sent RCPs, answers from tables, emits fake events.

    `responses` / `typed_responses` map an RCP to a reply dict or a callable taking the body.
    Events emitted before `start()` are buffered and replayed when it runs, mirroring the
    contract that `on` must be safe to call before the link is connected.
    """

    def __init__(
        self,
        *,
        simulated: bool = False,
        device_class: str | None = "fakeclass",
        device_info: Mapping[str, Any] | None = None,
    ) -> None:
        self.simulated = simulated
        self.device_class = device_class
        self.device_info: dict[str, Any] = dict(
            device_info
            if device_info is not None
            else {
                "did": "fake-did",
                "name": "Fake robot",
                "class": device_class,
                "model": "FAKE",
                "ui_logic": "fake_ui",
                "profile_supported": True,
            }
        )
        self.sent: list[tuple[str, Any]] = []
        self.sent_typed: list[tuple[str, Any]] = []
        self.responses: dict[str, Any] = {}
        self.typed_responses: dict[str, Any] = {}
        self.errors: dict[str, Exception] = {}
        self.default_reply: dict[str, Any] = {"ret": "ok", "body": {"code": 0, "msg": "ok"}}
        self.start_error: Exception | None = None
        self.started = False
        self.stopped = False
        self.delay_s = 0.0
        self.pending_events: list[Any] = []
        self._handlers: dict[type, list[Callable[[Any], Awaitable[None]]]] = {}

    # -- lifecycle -----------------------------------------------------------------
    async def start(self) -> None:
        if self.start_error is not None:
            raise self.start_error
        self.started = True
        pending, self.pending_events = self.pending_events, []
        for event in pending:
            await self._dispatch(event)

    async def stop(self) -> None:
        self.stopped = True
        self.started = False

    # -- requests ------------------------------------------------------------------
    async def send(self, rcp: str, body: Any = None) -> dict[str, Any]:
        self.sent.append((rcp, body))
        return await self._reply(self.responses, rcp, body)

    async def send_typed(self, rcp: str, body: Any = None) -> dict[str, Any]:
        self.sent_typed.append((rcp, body))
        return await self._reply(self.typed_responses, rcp, body)

    async def _reply(
        self, table: Mapping[str, Any], rcp: str, body: Any
    ) -> dict[str, Any]:
        if self.delay_s > 0:
            await asyncio.sleep(self.delay_s)
        if rcp in self.errors:
            raise self.errors[rcp]
        value = table.get(rcp)
        if callable(value):
            value = value(body)
        if value is None:
            return copy.deepcopy(self.default_reply)
        return copy.deepcopy(value)

    # -- events --------------------------------------------------------------------
    def on(
        self, event_type: type, callback: Callable[[Any], Awaitable[None]]
    ) -> Callable[[], None]:
        handlers = self._handlers.setdefault(event_type, [])
        handlers.append(callback)

        def unsubscribe() -> None:
            try:
                handlers.remove(callback)
            except ValueError:
                pass

        return unsubscribe

    async def emit(self, event: Any) -> None:
        """Publish a native (brand) event; buffered until `start()` has run."""
        if not self.started:
            self.pending_events.append(event)
            return
        await self._dispatch(event)

    async def _dispatch(self, event: Any) -> None:
        for event_type, handlers in list(self._handlers.items()):
            if isinstance(event_type, type) and isinstance(event, event_type):
                for callback in list(handlers):
                    await callback(event)

    @property
    def subscribed_types(self) -> tuple[type, ...]:
        return tuple(self._handlers)
