"""Canonical event adapter: deebot_client events -> `server.robot.events` dataclasses.

This is the only place the core's event vocabulary touches deebot-client. The rest of the
gateway subscribes to canonical events and never sees an IntEnum, a `deebot_client` class or
a vendor-specific field name.

Two details are deliberate:

* **Names, not numbers.** Robot state, station state and work mode are translated here with
  the shared normalizers in `server.activity`, so the live robot (IntEnums) and the simulator
  (plain strings) produce exactly the same canonical values.
* **Subscribed before the link starts.** `EventBus.attach(link)` registers the native
  listeners; the driver calls it before `link.start()` and the hub subscribes to the
  canonical events before calling `driver.start()`. The robot's first publish (battery, pose,
  work mode) therefore cannot be lost while the link is still connecting.
"""

from __future__ import annotations

import logging
from typing import Any, Awaitable, Callable

from deebot_client.events import (
    AvailabilityEvent as NativeAvailabilityEvent,
)
from deebot_client.events import (
    BatteryEvent as NativeBatteryEvent,
)
from deebot_client.events import (
    CachedMapInfoEvent as NativeCachedMapInfoEvent,
)
from deebot_client.events import (
    ErrorEvent as NativeErrorEvent,
)
from deebot_client.events import (
    PositionsEvent as NativePositionsEvent,
)
from deebot_client.events import (
    RoomsEvent as NativeRoomsEvent,
)
from deebot_client.events import (
    StateEvent as NativeStateEvent,
)
from deebot_client.events import (
    StationEvent as NativeStationEvent,
)
from deebot_client.events import (
    StatsEvent as NativeStatsEvent,
)
from deebot_client.events import (
    WorkMode as NativeWorkMode,
)
from deebot_client.events import (
    WorkModeEvent as NativeWorkModeEvent,
)
from deebot_client.rs.map import PositionType

from server.activity import robot_state_name, station_state_name
from server.robot.driver import RobotLink
from server.robot.events import (
    CHARGER_KIND,
    ROBOT_KIND,
    AvailabilityEvent,
    BatteryEvent,
    ErrorEvent,
    MapInfoEvent,
    Position,
    PositionsEvent,
    RobotEvent,
    RoomsEvent,
    StateEvent,
    StationStateEvent,
    StatsEvent,
    WorkModeEvent,
)

_LOGGER = logging.getLogger("ecovacs.events")

EventHandler = Callable[[Any], Awaitable[None]]

#: deebot_client's `WorkMode` IntEnum -> the canonical names the API and UI speak. This is
#: the same vocabulary as `server.robot.capabilities.CANONICAL_WORK_MODES`.
WORK_MODE_NAMES: dict[NativeWorkMode, str] = {
    NativeWorkMode.VACUUM: "vacuum",
    NativeWorkMode.MOP: "mop",
    NativeWorkMode.VACUUM_AND_MOP: "vacuumAndMop",
    NativeWorkMode.MOP_AFTER_VACUUM: "mopAfterVacuum",
}


def _angle_degrees(value: Any) -> int:
    """`Map.angle` is a RotationAngle that converts to degrees via `int()`; never fail."""
    if value is None:
        return 0
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


class EventBus:
    """The brand's `EventSource`: native deebot events in, canonical events out.

    `on()` is safe to call before the link exists: subscriptions are collected and every
    event published after `attach()` is delivered to them. A subscriber that raises is
    logged and skipped so one bad consumer cannot stop the robot's event stream.
    """

    def __init__(self, link: RobotLink | None = None) -> None:
        self._subscribers: dict[type[RobotEvent], list[EventHandler]] = {}
        self._link: RobotLink | None = None
        self._unsubscribes: list[Callable[[], None]] = []
        if link is not None:
            self.attach(link)

    @property
    def link(self) -> RobotLink | None:
        """The link the native subscriptions are attached to, if any."""
        return self._link

    # -- wiring ----------------------------------------------------------------------
    def attach(self, link: RobotLink) -> None:
        """Subscribe the native handlers to `link`. Call this BEFORE `link.start()`."""
        if self._link is not None:
            raise RuntimeError("the Ecovacs event adapter is already attached to a link")
        self._link = link
        for native_type, handler in (
            (NativeBatteryEvent, self._on_battery),
            (NativeStateEvent, self._on_state),
            (NativePositionsEvent, self._on_positions),
            (NativeCachedMapInfoEvent, self._on_cached_map_info),
            (NativeRoomsEvent, self._on_rooms),
            (NativeWorkModeEvent, self._on_work_mode),
            (NativeStationEvent, self._on_station),
            (NativeStatsEvent, self._on_stats),
            (NativeErrorEvent, self._on_error),
            (NativeAvailabilityEvent, self._on_availability),
        ):
            self._unsubscribes.append(link.on(native_type, handler))

    def detach(self) -> None:
        """Drop the native subscriptions (used when the link is being thrown away)."""
        for unsubscribe in self._unsubscribes:
            try:
                unsubscribe()
            except Exception:  # noqa: BLE001 - best effort; the link may already be closed
                _LOGGER.debug("event unsubscribe failed", exc_info=True)
        self._unsubscribes.clear()
        self._link = None

    # -- EventSource -----------------------------------------------------------------
    def on(
        self,
        event_type: type[RobotEvent],
        callback: EventHandler,
    ) -> Callable[[], None]:
        """Subscribe to one canonical event type; returns an unsubscribe function."""
        handlers = self._subscribers.setdefault(event_type, [])
        handlers.append(callback)

        def unsubscribe() -> None:
            try:
                handlers.remove(callback)
            except ValueError:
                pass  # already removed; unsubscribe stays idempotent

        return unsubscribe

    async def _publish(self, event: RobotEvent) -> None:
        for callback in tuple(self._subscribers.get(type(event), ())):
            try:
                await callback(event)
            except Exception:  # noqa: BLE001 - never break the robot event stream
                _LOGGER.warning(
                    "canonical event subscriber failed for %s",
                    type(event).__name__,
                    exc_info=True,
                )

    async def apply_work_state_reply(self, reply: Any) -> None:
        # The SDK omits the robot event for an explicit idle/idle reply.
        from .replies import reply_body, reply_code
        data = reply_body(reply).get("data")
        if reply_code(reply) != 0 or not isinstance(data, dict) or data.get("paused") == 1:
            return
        robot, station = data.get("robotState"), data.get("stationState")
        if (isinstance(robot, dict) and robot.get("state") == "idle"
                and isinstance(station, dict) and station.get("state") == "idle"):
            await self._publish(StateEvent(state="idle"))

    # -- native handlers -------------------------------------------------------------
    async def _on_battery(self, event: Any) -> None:
        battery = getattr(event, "battery", None)
        if battery is None:
            battery = getattr(event, "value", None)
        await self._publish(BatteryEvent(battery=battery))

    async def _on_state(self, event: Any) -> None:
        await self._publish(StateEvent(state=robot_state_name(getattr(event, "state", event))))

    async def _on_positions(self, event: Any) -> None:
        positions: list[Position] = []
        for position in getattr(event, "positions", ()) or ():
            if getattr(position, "x", None) is None:
                continue
            # getPos emits both deebotPos and chargePos; only the charger pose is the
            # station. An untyped legacy entry is treated as the robot pose, as before.
            kind = (
                CHARGER_KIND
                if getattr(position, "type", None) == PositionType.CHARGER
                else ROBOT_KIND
            )
            positions.append(
                Position(
                    kind=kind,
                    x=position.x,
                    y=position.y,
                    a=getattr(position, "a", None),
                )
            )
        await self._publish(PositionsEvent(positions=tuple(positions)))

    async def _on_cached_map_info(self, event: Any) -> None:
        active = next(
            (m for m in getattr(event, "maps", ()) if getattr(m, "using", False)),
            None,
        )
        if active is None:
            return  # no map selected yet: nothing canonical to report (not an empty map)
        await self._publish(
            MapInfoEvent(
                mid=getattr(active, "id", None),
                name=str(getattr(active, "name", "") or ""),
                angle_deg=_angle_degrees(getattr(active, "angle", 0)),
            )
        )

    async def _on_rooms(self, event: Any) -> None:
        await self._publish(
            RoomsEvent(
                rooms=tuple(str(getattr(room, "id", room)) for room in getattr(event, "rooms", ()) or ())
            )
        )

    async def _on_work_mode(self, event: Any) -> None:
        # WorkModeEvent exposes `mode: WorkMode`; older shapes used `work_mode`.
        value = getattr(event, "work_mode", None)
        if value is None:
            value = getattr(event, "mode", event)
        if isinstance(value, NativeWorkMode):
            name = WORK_MODE_NAMES.get(value, "unknown")
        else:
            raw = getattr(value, "value", value)
            name = str(raw)
        await self._publish(WorkModeEvent(mode=name))

    async def _on_station(self, event: Any) -> None:
        await self._publish(
            StationStateEvent(state=station_state_name(getattr(event, "state", event)))
        )

    async def _on_stats(self, event: Any) -> None:
        # StatsEvent.time is already in seconds (measured: 1260 s = 21 min); kept as-is.
        await self._publish(
            StatsEvent(
                area=getattr(event, "area", None),
                time_s=getattr(event, "time", None),
                type=getattr(event, "type", None),
            )
        )

    async def _on_error(self, event: Any) -> None:
        await self._publish(
            ErrorEvent(
                code=getattr(event, "code", None),
                description=getattr(event, "description", None),
            )
        )

    async def _on_availability(self, event: Any) -> None:
        await self._publish(AvailabilityEvent(available=getattr(event, "available", None)))


__all__ = ["EventBus", "EventHandler", "WORK_MODE_NAMES"]
