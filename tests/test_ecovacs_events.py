"""Tests for the deebot-client -> canonical event adapter.

The adapter is the only place the gateway's event vocabulary touches the vendor SDK. These
tests feed it the native objects a real robot/simulator publishes and assert the exact
canonical dataclasses the hub consumes: names not numbers, robot vs charger positions, the
map the robot is using, and stats whose time stays in seconds.
"""

from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from deebot_client.events import (  # noqa: E402
    AvailabilityEvent as NativeAvailabilityEvent,
)
from deebot_client.events import (  # noqa: E402
    BatteryEvent as NativeBatteryEvent,
)
from deebot_client.events import (  # noqa: E402
    CachedMapInfoEvent as NativeCachedMapInfoEvent,
)
from deebot_client.events import (
    ErrorEvent as NativeErrorEvent,
)
from deebot_client.events import (
    Position,
    PositionsEvent as NativePositionsEvent,
    RoomsEvent as NativeRoomsEvent,
    StateEvent as NativeStateEvent,
    StationEvent as NativeStationEvent,
    StatsEvent as NativeStatsEvent,
    WorkMode,
    WorkModeEvent as NativeWorkModeEvent,
)
from deebot_client.events.map import Map  # noqa: E402
from deebot_client.events.station import State as StationState  # noqa: E402
from deebot_client.models import Room  # noqa: E402
from deebot_client.models import State as RobotState  # noqa: E402
from deebot_client.rs.map import PositionType, RotationAngle  # noqa: E402

from server.brands.ecovacs.events import EventBus  # noqa: E402
from server.robot import (  # noqa: E402
    CHARGER_KIND,
    EVENT_TYPES,
    ROBOT_KIND,
    AvailabilityEvent,
    BatteryEvent,
    ErrorEvent,
    MapInfoEvent,
    Position as CanonicalPosition,
    PositionsEvent,
    RobotEvent,
    RoomsEvent,
    StateEvent,
    StationStateEvent,
    StatsEvent,
    WorkModeEvent,
)
from support import FakeRobotLink  # noqa: E402


class EventAdapterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.link = FakeRobotLink()
        self.bus = EventBus(self.link)
        self.received: list[RobotEvent] = []
        for event_type in EVENT_TYPES:
            self.bus.on(event_type, self._record)

    async def _record(self, event: RobotEvent) -> None:
        self.received.append(event)

    def _emit(self, *events: object) -> list[RobotEvent]:
        async def scenario() -> None:
            await self.link.start()
            for event in events:
                await self.link.emit(event)

        asyncio.run(scenario())
        return self.received

    # -- battery / state names -------------------------------------------------------
    def test_battery(self) -> None:
        self.assertEqual(
            self._emit(NativeBatteryEvent(88)), [BatteryEvent(battery=88)]
        )

    def test_robot_state_names(self) -> None:
        expected = {
            RobotState.IDLE: "idle",
            RobotState.CLEANING: "cleaning",
            RobotState.RETURNING: "returning",
            RobotState.DOCKED: "docked",
            RobotState.ERROR: "error",
            RobotState.PAUSED: "paused",
        }
        self._emit(*(NativeStateEvent(member) for member in expected))
        self.assertEqual(
            self.received,
            [StateEvent(state=name) for name in expected.values()],
        )

    def test_station_state_names(self) -> None:
        expected = {
            StationState.IDLE: "idle",
            StationState.EMPTYING_DUSTBIN: "emptying_dustbin",
            StationState.WASHING_MOP: "washing_mop",
            StationState.DRYING_MOP: "drying_mop",
        }
        self._emit(*(NativeStationEvent(member) for member in expected))
        self.assertEqual(
            self.received,
            [StationStateEvent(state=name) for name in expected.values()],
        )

    def test_work_mode_names(self) -> None:
        expected = {
            WorkMode.VACUUM: "vacuum",
            WorkMode.MOP: "mop",
            WorkMode.VACUUM_AND_MOP: "vacuumAndMop",
            WorkMode.MOP_AFTER_VACUUM: "mopAfterVacuum",
        }
        self._emit(*(NativeWorkModeEvent(member) for member in expected))
        self.assertEqual(
            self.received, [WorkModeEvent(mode=name) for name in expected.values()]
        )

    def test_work_mode_string_fallback(self) -> None:
        # Older event shapes may carry a plain string instead of the WorkMode enum. The
        # link only dispatches native event classes, so exercise the adapter branch directly.
        asyncio.run(self.bus._on_work_mode(SimpleNamespace(mode="vacuum")))  # noqa: SLF001
        self.assertEqual(self.received, [WorkModeEvent(mode="vacuum")])

    # -- positions -------------------------------------------------------------------
    def test_positions_become_robot_and_charger_kinds(self) -> None:
        self._emit(
            NativePositionsEvent(
                positions=[
                    Position(type=PositionType.DEEBOT, x=2000, y=3000, a=90),
                    Position(type=PositionType.CHARGER, x=700, y=5100, a=0),
                ]
            )
        )
        self.assertEqual(
            self.received,
            [
                PositionsEvent(
                    positions=(
                        CanonicalPosition(kind=ROBOT_KIND, x=2000, y=3000, a=90),
                        CanonicalPosition(kind=CHARGER_KIND, x=700, y=5100, a=0),
                    )
                )
            ],
        )

    def test_positions_filter_missing_coordinates_and_default_to_robot(self) -> None:
        self._emit(
            NativePositionsEvent(
                positions=[
                    SimpleNamespace(type=None, x=None, y=20, a=None),
                    SimpleNamespace(type=None, x=10, y=20, a=None),
                ]
            )
        )
        self.assertEqual(
            self.received,
            [
                PositionsEvent(
                    positions=(
                        CanonicalPosition(kind=ROBOT_KIND, x=10, y=20, a=None),
                    )
                )
            ],
        )

    # -- map / rooms -----------------------------------------------------------------
    def test_cached_map_info_selects_the_map_in_use(self) -> None:
        self._emit(
            NativeCachedMapInfoEvent(
                maps={
                    Map(
                        id="999",
                        name="Old map",
                        using=False,
                        built=True,
                        angle=RotationAngle.DEG_0,
                    ),
                    Map(
                        id="111",
                        name="Kitchen map",
                        using=True,
                        built=True,
                        angle=RotationAngle.DEG_90,
                    ),
                }
            )
        )
        self.assertEqual(
            self.received,
            [MapInfoEvent(mid="111", name="Kitchen map", angle_deg=90)],
        )

    def test_cached_map_info_without_an_active_map_is_silent(self) -> None:
        self._emit(
            NativeCachedMapInfoEvent(
                maps={
                    Map(
                        id="111",
                        name="Kitchen map",
                        using=False,
                        built=True,
                        angle=RotationAngle.DEG_0,
                    )
                }
            )
        )
        self.assertEqual(self.received, [])

    def test_rooms_event(self) -> None:
        self._emit(
            NativeRoomsEvent(
                map_id="111",
                rooms=[
                    Room(name="Kitchen", id=2, coordinates=""),
                    Room(name="Living room", id=1, coordinates=""),
                ],
            )
        )
        self.assertEqual(self.received, [RoomsEvent(rooms=("2", "1"))])

    # -- stats / error / availability ------------------------------------------------
    def test_stats_keep_seconds_and_the_report_type(self) -> None:
        self._emit(NativeStatsEvent(area=12.5, time=1260, type="freeClean"))
        self.assertEqual(
            self.received,
            [StatsEvent(area=12.5, time_s=1260, type="freeClean")],
        )

    def test_error(self) -> None:
        self._emit(NativeErrorEvent(code=100, description="wheel stuck"))
        self.assertEqual(
            self.received, [ErrorEvent(code=100, description="wheel stuck")]
        )

    def test_availability(self) -> None:
        self._emit(
            NativeAvailabilityEvent(available=True),
            NativeAvailabilityEvent(available=False),
        )
        self.assertEqual(
            self.received,
            [AvailabilityEvent(available=True), AvailabilityEvent(available=False)],
        )

    # -- subscription semantics ------------------------------------------------------
    def test_only_the_matching_canonical_type_is_published(self) -> None:
        seen: list[RobotEvent] = []

        async def record(event: RobotEvent) -> None:
            seen.append(event)

        self.bus.on(StateEvent, record)
        self._emit(NativeBatteryEvent(50))
        self.assertEqual(seen, [])

    def test_subscribe_before_the_link_starts_receives_buffered_events(self) -> None:
        self.assertFalse(self.link.started)

        async def scenario() -> None:
            await self.link.emit(NativeBatteryEvent(77))  # buffered by the link
            self.assertTrue(self.link.pending_events)
            await self.link.start()  # replayed to the adapter's handlers

        asyncio.run(scenario())
        self.assertEqual(self.received, [BatteryEvent(battery=77)])

    def test_failing_subscriber_does_not_stop_the_others(self) -> None:
        seen: list[RobotEvent] = []

        async def broken(event: RobotEvent) -> None:
            raise RuntimeError("subscriber bug")

        async def healthy(event: RobotEvent) -> None:
            seen.append(event)

        self.received.clear()
        self.bus.on(StateEvent, broken)
        self.bus.on(StateEvent, healthy)
        self._emit(NativeStateEvent(RobotState.CLEANING))
        self.assertIn(StateEvent(state="cleaning"), seen)

    def test_unsubscribe(self) -> None:
        self.received.clear()
        unsubscribe = self.bus.on(StateEvent, self._record)
        unsubscribe()
        unsubscribe()  # idempotent
        self._emit(NativeStateEvent(RobotState.IDLE))
        self.assertNotIn(StateEvent(state="idle"), self.received)

    def test_attach_twice_is_an_error(self) -> None:
        with self.assertRaises(RuntimeError):
            self.bus.attach(FakeRobotLink())

    def test_native_subscriptions_cover_every_event_the_hub_needs(self) -> None:
        expected = {
            NativeBatteryEvent,
            NativeStateEvent,
            NativePositionsEvent,
            NativeCachedMapInfoEvent,
            NativeRoomsEvent,
            NativeWorkModeEvent,
            NativeStationEvent,
            NativeStatsEvent,
            NativeErrorEvent,
            NativeAvailabilityEvent,
        }
        self.assertEqual(set(self.link.subscribed_types), expected)


if __name__ == "__main__":
    unittest.main()
