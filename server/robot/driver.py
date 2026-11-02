"""The interfaces the gateway talks to, and the smaller interfaces they are built from.

`RobotDriver` is the *whole* of what `RobotHub` knows about a robot. Every method answers a
`CommandResult`; a capability the robot does not have raises `UnsupportedCommand` (the hub
checks capabilities first, so this is belt and braces). A link failure raises
`RobotCommandError`.

The composition is deliberately split into small interfaces:

* `RobotDriver` - what the hub injects and uses; one object per connected robot.
* `EventSource` (`server.robot.events`) - canonical events, subscribed by the hub.
* `MapProvider` - floorplan fetch + decode, injected into the generic `MapService`.
* `RobotLink` - lower-level request/subscribe seam a brand composes its driver from.
  It is intentionally *not* what the hub consumes: a brand may implement the driver over
  a cloud API, a local socket or no link at all (a test fake).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Mapping, Protocol, Sequence

from .capabilities import RobotCapabilities
from .commands import CommandResult
from .events import EventSource
from .identity import RobotIdentity


@dataclass(frozen=True)
class MapDescriptor:
    """Which floorplan the robot is using, and what makes it stale.

    `revision` is opaque, JSON-serializable brand data used as the cache key (for the
    T90: mid + backupId + mts). The generic `MapService` only compares it for equality.
    """

    mid: str
    name: str = ""
    angle_deg: int = 0
    revision: Mapping[str, Any] = field(default_factory=dict)


class MapProvider(Protocol):
    """Fetch and decode one robot floorplan into the canonical scene shape.

    `load_scene` returns a mapping with at least `units`, `bounds`, `layers` and `rooms`;
    the exact scene JSON contract is documented in `docs/architecture.md` and pinned by
    `tests/test_map_service.py`. `active_map` returns None when the robot has no floorplan
    yet (not an error) and raises on a real link failure.
    """

    async def active_map(self) -> MapDescriptor | None:
        ...

    async def load_scene(self, descriptor: MapDescriptor) -> Mapping[str, Any]:
        ...


class RobotLink(Protocol):
    """A brand-owned request/event link (MQTT session, local API, fake).

    Only a brand driver uses this. The identity fields must be readable before `start()`
    when the brand knows them statically (a simulated robot does); otherwise they are filled
    in by `start()` and read afterwards.
    """

    simulated: bool
    device_class: str | None
    device_info: Mapping[str, Any]

    async def start(self) -> None:
        ...

    async def stop(self) -> None:
        ...

    async def send(self, rcp: str, body: Any = None) -> dict[str, Any]:
        ...

    async def send_map(self, rcp: str, body: Any = None) -> dict[str, Any]:
        """Map requests, which may need a typed command rather than the generic path."""
        ...

    def on(
        self, event_type: type, callback: Callable[[Any], Awaitable[None]]
    ) -> Callable[[], None]:
        ...


class RobotDriver(Protocol):
    """What `RobotHub` needs from one robot implementation.

    Lifecycle: `events` must be subscribed before `start()`; `identity` and `capabilities`
    are authoritative after `start()` (a cloud brand only learns the model from the login
    response, so before that they may report a provisional profile).
    """

    @property
    def identity(self) -> RobotIdentity:
        ...

    @property
    def capabilities(self) -> RobotCapabilities:
        ...

    @property
    def events(self) -> EventSource:
        ...

    @property
    def map_provider(self) -> MapProvider | None:
        """None when the robot has no floorplan support (or it is not connected yet)."""
        ...

    async def start(self) -> None:
        ...

    async def stop(self) -> None:
        ...

    async def move(self, act: str, *, heading: int | None = None) -> CommandResult:
        """Send one bounded movement command: forward, backward, turnLeft, turnRight,
        turnAround or stop. `heading` is the robot current heading in degrees, used by
        firmwares that require it as filler on turns."""
        ...

    async def stop_motion(self) -> CommandResult:
        """Stop the current movement immediately. Must be valid even when idle."""
        ...

    async def begin_turn(self, direction: str, *, heading: int | None = None) -> CommandResult:
        """Start a turn; the hub holds it for `capabilities.motion.turn_hold_s` then calls
        `end_turn`. A brand with exact-angle commands sends them here and returns at once."""
        ...

    async def end_turn(self) -> CommandResult:
        """Finish a held turn. A no-op (safe to call) for exact-angle robots."""
        ...

    async def go_home(self) -> CommandResult:
        """Send the robot back to its charging station."""
        ...

    async def go_to_point(self, x: int, y: int) -> CommandResult:
        """Drive to a map coordinate (millimetres in the map frame)."""
        ...

    async def clean_rooms(self, rooms: Sequence[int], count: int = 1) -> CommandResult:
        """Clean the given room ids, `count` times each."""
        ...

    async def start_clean(self) -> CommandResult:
        """Start an automatic clean of the whole floorplan."""
        ...

    async def stop_cleaning(self) -> CommandResult:
        """Stop an automatic clean (and normally send the robot back to its station).

        The panic stop calls this only when the robot reports cleaning/returning. A brand
        without a cleaning stop may fall back to go_home in its implementation.
        """
        ...

    async def set_work_mode(self, mode: str) -> CommandResult:
        """Select a canonical work mode (see CANONICAL_WORK_MODES)."""
        ...

    async def send_raw(self, rcp: str, body: Any = None) -> CommandResult:
        """Brand-native escape hatch behind `/api/raw`; only when `raw_commands` is true."""
        ...

