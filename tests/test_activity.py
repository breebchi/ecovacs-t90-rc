"""Tests for the pure activity model ("what is the robot doing right now?").

Run: .venv/bin/python -m unittest discover -s tests -p "test_*.py"

Covers what can be wrong without a robot: the state-name mapping (the library talks IntEnums,
the simulator plain strings, the API names) and the manual-driving overlay, where the
interesting question is exactly which transitions history records.
"""

from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from deebot_client.events.station import State as StationState  # noqa: E402
from deebot_client.models import State as RobotState  # noqa: E402

from server.activity import (  # noqa: E402
    ActivityTracker,
    robot_state_name,
    station_state_name,
)
from server.config import Settings  # noqa: E402
from server.hub import RobotHub  # noqa: E402

EMPTY_ACTIVITY = {
    "robot": {
        "state": "unknown",
        "detail": None,
        "since": None,
        "at_station": None,
        "stats": None,
        "error": None,
    },
    "station": {"state": "unknown", "since": None},
    "available": None,
    "history": [],
    "updated": None,
}


class FakeClock:
    """Deterministic epoch clock for asserting `since` and `updated` exactly."""

    def __init__(self, start: float = 1000.0) -> None:
        self.value = start

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float = 1.0) -> float:
        self.value += seconds
        return self.value


def _tracker(start: float = 1000.0) -> tuple[ActivityTracker, FakeClock]:
    clock = FakeClock(start)
    return ActivityTracker(now=clock), clock


class RobotStateNameTests(unittest.TestCase):
    def test_enum_members_map_to_names(self) -> None:
        expected = {
            RobotState.IDLE: "idle",
            RobotState.CLEANING: "cleaning",
            RobotState.RETURNING: "returning",
            RobotState.DOCKED: "docked",
            RobotState.ERROR: "error",
            RobotState.PAUSED: "paused",
        }
        for member, name in expected.items():
            with self.subTest(member=member):
                self.assertEqual(robot_state_name(member), name)

    def test_int_values_map_to_names(self) -> None:
        expected = {
            1: "idle",
            2: "cleaning",
            3: "returning",
            4: "docked",
            5: "error",
            6: "paused",
        }
        for value, name in expected.items():
            with self.subTest(value=value):
                self.assertEqual(robot_state_name(value), name)

    def test_strings_map_to_names(self) -> None:
        for value, name in {
            "idle": "idle",
            "CLEANING": "cleaning",
            " Returning ": "returning",
            "docked": "docked",
            "Error": "error",
            "paused": "paused",
            "2": "cleaning",
        }.items():
            with self.subTest(value=value):
                self.assertEqual(robot_state_name(value), name)

    def test_unknown_values_become_unknown(self) -> None:
        for value in (None, 0, 7, -1, "dancing", "", "manual", "unknown", object(), True):
            with self.subTest(value=value):
                self.assertEqual(robot_state_name(value), "unknown")


class StationStateNameTests(unittest.TestCase):
    def test_enum_members_map_to_names(self) -> None:
        self.assertEqual(station_state_name(StationState.IDLE), "idle")
        self.assertEqual(station_state_name(StationState.EMPTYING_DUSTBIN), "emptying_dustbin")
        self.assertEqual(station_state_name(StationState.WASHING_MOP), "washing_mop")
        self.assertEqual(station_state_name(StationState.DRYING_MOP), "drying_mop")

    def test_int_values_map_to_names(self) -> None:
        # 0 is IDLE, and an IntEnum member with value 0 is still a valid input.
        self.assertEqual(station_state_name(0), "idle")
        self.assertEqual(station_state_name(1), "emptying_dustbin")
        self.assertEqual(station_state_name(2), "washing_mop")
        self.assertEqual(station_state_name(3), "drying_mop")

    def test_strings_map_to_names(self) -> None:
        for value, name in {
            "idle": "idle",
            "EMPTYING_DUSTBIN": "emptying_dustbin",
            "Washing Mop": "washing_mop",
            "drying-mop": "drying_mop",
            "2": "washing_mop",
        }.items():
            with self.subTest(value=value):
                self.assertEqual(station_state_name(value), name)

    def test_unknown_values_become_unknown(self) -> None:
        for value in (None, 4, -1, "sweeping", "unknown", object(), False):
            with self.subTest(value=value):
                self.assertEqual(station_state_name(value), "unknown")


class InitialSnapshotTests(unittest.TestCase):
    def test_snapshot_starts_empty(self) -> None:
        tracker, _ = _tracker()
        self.assertEqual(tracker.snapshot(), EMPTY_ACTIVITY)

    def test_all_keys_are_always_present(self) -> None:
        tracker, _ = _tracker()
        tracker.set_robot_state(RobotState.CLEANING)
        tracker.set_driving("forward")
        snapshot = tracker.snapshot()
        self.assertEqual(
            set(snapshot), {"robot", "station", "available", "history", "updated"}
        )
        self.assertEqual(
            set(snapshot["robot"]),
            {"state", "detail", "since", "at_station", "stats", "error"},
        )
        self.assertEqual(set(snapshot["station"]), {"state", "since"})
        self.assertEqual(set(snapshot["history"][0]), {"ts", "who", "state", "detail"})


class TransitionTests(unittest.TestCase):
    def test_robot_state_records_a_transition(self) -> None:
        tracker, clock = _tracker(1000.0)
        self.assertTrue(tracker.set_robot_state(RobotState.CLEANING))
        snapshot = tracker.snapshot()
        self.assertEqual(snapshot["robot"]["state"], "cleaning")
        self.assertEqual(snapshot["robot"]["since"], 1000.0)
        self.assertEqual(snapshot["updated"], 1000.0)
        self.assertEqual(
            snapshot["history"],
            [{"ts": 1000.0, "who": "robot", "state": "cleaning", "detail": None}],
        )

    def test_same_robot_state_is_not_a_transition(self) -> None:
        tracker, clock = _tracker(1000.0)
        tracker.set_robot_state("cleaning")
        first = tracker.snapshot()
        clock.advance(5)
        self.assertFalse(tracker.set_robot_state(RobotState.CLEANING))
        self.assertEqual(tracker.snapshot(), first)

    def test_unknown_robot_state_has_no_since(self) -> None:
        tracker, clock = _tracker(1000.0)
        tracker.set_robot_state("cleaning")
        clock.advance(2)
        self.assertTrue(tracker.set_robot_state("robot fell over"))
        snapshot = tracker.snapshot()
        self.assertEqual(snapshot["robot"]["state"], "unknown")
        self.assertIsNone(snapshot["robot"]["since"])
        self.assertEqual(snapshot["history"][0]["state"], "unknown")
        self.assertEqual(snapshot["history"][0]["ts"], 1002.0)

    def test_station_state_records_a_transition(self) -> None:
        tracker, clock = _tracker(500.0)
        self.assertTrue(tracker.set_station_state(StationState.WASHING_MOP))
        snapshot = tracker.snapshot()
        self.assertEqual(snapshot["station"], {"state": "washing_mop", "since": 500.0})
        self.assertEqual(
            snapshot["history"],
            [{"ts": 500.0, "who": "station", "state": "washing_mop", "detail": None}],
        )
        clock.advance(1)
        self.assertFalse(tracker.set_station_state(StationState.WASHING_MOP))

    def test_history_is_newest_first(self) -> None:
        tracker, clock = _tracker(1000.0)
        tracker.set_robot_state("cleaning")
        clock.advance(1)
        tracker.set_station_state("idle")
        clock.advance(1)
        tracker.set_robot_state("paused")
        self.assertEqual(
            [(entry["who"], entry["state"]) for entry in tracker.snapshot()["history"]],
            [("robot", "paused"), ("station", "idle"), ("robot", "cleaning")],
        )
        self.assertEqual(
            [entry["ts"] for entry in tracker.snapshot()["history"]], [1002.0, 1001.0, 1000.0]
        )

    def test_history_is_capped_at_twelve(self) -> None:
        tracker, clock = _tracker(1000.0)
        cycle = (
            StationState.IDLE,
            StationState.EMPTYING_DUSTBIN,
            StationState.WASHING_MOP,
            StationState.DRYING_MOP,
        )
        states = list(cycle) * 4  # 16 transitions
        for state in states:
            tracker.set_station_state(state)
            clock.advance(1)
        history = tracker.snapshot()["history"]
        self.assertEqual(len(history), 12)
        self.assertEqual(
            [entry["state"] for entry in history],
            [station_state_name(state) for state in reversed(states[-12:])],
        )
        self.assertEqual(history[0]["ts"], 1015.0)  # oldest transitions fell off

    def test_robot_detail_stays_null_unless_manual(self) -> None:
        tracker, _ = _tracker()
        tracker.set_robot_state("cleaning", detail="should-not-leak")
        self.assertIsNone(tracker.snapshot()["robot"]["detail"])
        self.assertIsNone(tracker.snapshot()["history"][0]["detail"])


class ManualOverlayTests(unittest.TestCase):
    def test_driving_overrides_the_reported_state(self) -> None:
        tracker, clock = _tracker(100.0)
        tracker.set_robot_state("cleaning")
        clock.advance(5)
        self.assertTrue(tracker.set_driving("forward"))
        snapshot = tracker.snapshot()
        self.assertEqual(snapshot["robot"]["state"], "manual")
        self.assertEqual(snapshot["robot"]["detail"], "forward")
        self.assertEqual(snapshot["robot"]["since"], 105.0)
        self.assertEqual(snapshot["history"][0]["who"], "robot")
        self.assertEqual(snapshot["history"][0]["state"], "manual")
        self.assertEqual(snapshot["history"][0]["detail"], "forward")

    def test_reported_updates_while_driving_are_silent(self) -> None:
        tracker, clock = _tracker(100.0)
        tracker.set_robot_state("cleaning")
        clock.advance(5)
        tracker.set_driving("turnLeft")
        history_before = tracker.snapshot()["history"]
        clock.advance(2)
        self.assertTrue(tracker.set_robot_state("paused"))
        snapshot = tracker.snapshot()
        self.assertEqual(snapshot["robot"]["state"], "manual")
        self.assertEqual(snapshot["robot"]["detail"], "turnLeft")
        self.assertEqual(snapshot["robot"]["since"], 105.0)  # did not restart
        self.assertEqual(snapshot["history"], history_before)

    def test_clearing_restores_the_reported_state_and_restarts_since(self) -> None:
        tracker, clock = _tracker(100.0)
        tracker.set_robot_state("cleaning")
        clock.advance(5)
        tracker.set_driving("forward")
        clock.advance(2)
        tracker.set_robot_state("paused")
        clock.advance(3)
        self.assertTrue(tracker.set_driving(None))
        snapshot = tracker.snapshot()
        self.assertEqual(snapshot["robot"]["state"], "paused")
        self.assertIsNone(snapshot["robot"]["detail"])
        self.assertEqual(snapshot["robot"]["since"], 110.0)
        self.assertEqual(snapshot["history"][0]["state"], "paused")
        self.assertIsNone(snapshot["history"][0]["detail"])
        self.assertEqual(snapshot["history"][1]["state"], "manual")
        self.assertEqual(snapshot["history"][2]["state"], "cleaning")

    def test_changing_the_act_while_driving_only_changes_the_detail(self) -> None:
        tracker, clock = _tracker(100.0)
        tracker.set_robot_state("idle")
        clock.advance(1)
        tracker.set_driving("forward")
        history = tracker.snapshot()["history"]
        clock.advance(1)
        self.assertTrue(tracker.set_driving("turnRight"))
        snapshot = tracker.snapshot()
        self.assertEqual(snapshot["robot"]["state"], "manual")
        self.assertEqual(snapshot["robot"]["detail"], "turnRight")
        self.assertEqual(snapshot["robot"]["since"], 101.0)  # manual sequence start
        self.assertEqual(snapshot["history"], history)

    def test_same_act_is_not_a_change(self) -> None:
        tracker, _ = _tracker()
        self.assertTrue(tracker.set_driving("forward"))
        self.assertFalse(tracker.set_driving("forward"))

    def test_clearing_without_driving_is_a_noop(self) -> None:
        tracker, _ = _tracker()
        self.assertFalse(tracker.set_driving(None))
        self.assertEqual(tracker.snapshot(), EMPTY_ACTIVITY)

    def test_clearing_without_a_reported_state_restores_unknown(self) -> None:
        tracker, clock = _tracker(100.0)
        tracker.set_driving("backward")
        clock.advance(1)
        self.assertTrue(tracker.set_driving(None))
        snapshot = tracker.snapshot()
        self.assertEqual(snapshot["robot"]["state"], "unknown")
        self.assertIsNone(snapshot["robot"]["since"])
        self.assertEqual([entry["state"] for entry in snapshot["history"]], ["unknown", "manual"])


class DerivedFieldTests(unittest.TestCase):
    def test_at_station_values(self) -> None:
        tracker, _ = _tracker()
        self.assertIsNone(tracker.snapshot()["robot"]["at_station"])
        self.assertTrue(tracker.set_at_station(True))
        self.assertIs(tracker.snapshot()["robot"]["at_station"], True)
        self.assertFalse(tracker.set_at_station(True))
        self.assertTrue(tracker.set_at_station(False))
        self.assertIs(tracker.snapshot()["robot"]["at_station"], False)
        self.assertTrue(tracker.set_at_station(None))
        self.assertIsNone(tracker.snapshot()["robot"]["at_station"])

    def test_at_station_is_not_a_history_entry(self) -> None:
        tracker, _ = _tracker()
        tracker.set_at_station(True)
        tracker.set_at_station(False)
        self.assertEqual(tracker.snapshot()["history"], [])

    def test_stats_are_stored_exactly(self) -> None:
        tracker, _ = _tracker()
        self.assertIsNone(tracker.snapshot()["robot"]["stats"])
        self.assertTrue(tracker.set_stats(12.5, 4, "freeClean"))
        self.assertEqual(
            tracker.snapshot()["robot"]["stats"],
            {"area": 12.5, "time": 4, "type": "freeClean"},
        )
        self.assertFalse(tracker.set_stats(12.5, 4, "freeClean"))
        self.assertTrue(tracker.set_stats(13.0, 5, "auto"))
        self.assertEqual(len(tracker.snapshot()["history"]), 0)

    def test_error_keeps_the_last_reported_one(self) -> None:
        tracker, _ = _tracker()
        self.assertIsNone(tracker.snapshot()["robot"]["error"])
        self.assertTrue(tracker.set_error(100, "wheel stuck"))
        self.assertEqual(
            tracker.snapshot()["robot"]["error"],
            {"code": 100, "description": "wheel stuck"},
        )
        self.assertFalse(tracker.set_error(100, "wheel stuck"))
        self.assertTrue(tracker.set_error(None, None))
        self.assertEqual(
            tracker.snapshot()["robot"]["error"], {"code": None, "description": None}
        )

    def test_available_values(self) -> None:
        tracker, _ = _tracker()
        self.assertIsNone(tracker.snapshot()["available"])
        self.assertTrue(tracker.set_available(True))
        self.assertIs(tracker.snapshot()["available"], True)
        self.assertTrue(tracker.set_available(False))
        self.assertIs(tracker.snapshot()["available"], False)
        self.assertFalse(tracker.set_available(False))
        self.assertTrue(tracker.set_available(None))
        self.assertIsNone(tracker.snapshot()["available"])


class ResetTests(unittest.TestCase):
    def test_reset_forgets_everything(self) -> None:
        tracker, clock = _tracker(100.0)
        tracker.set_robot_state("cleaning")
        tracker.set_station_state(StationState.DRYING_MOP)
        tracker.set_driving("forward")
        tracker.set_at_station(True)
        tracker.set_stats(1.0, 2, "auto")
        tracker.set_error(5, "oops")
        tracker.set_available(True)
        clock.advance(10)
        tracker.reset()
        self.assertEqual(tracker.snapshot(), EMPTY_ACTIVITY)

    def test_tracker_is_usable_after_reset(self) -> None:
        tracker, clock = _tracker(100.0)
        tracker.set_robot_state("cleaning")
        tracker.reset()
        clock.advance(1)
        tracker.set_robot_state("docked")
        snapshot = tracker.snapshot()
        self.assertEqual(snapshot["robot"]["state"], "docked")
        self.assertEqual(snapshot["robot"]["since"], 101.0)
        self.assertEqual(len(snapshot["history"]), 1)


class SnapshotIsolationTests(unittest.TestCase):
    def test_snapshot_is_a_copy(self) -> None:
        tracker, _ = _tracker()
        tracker.set_robot_state("cleaning")
        tracker.set_stats(12.5, 4, "freeClean")
        tracker.set_error(7, "desc")
        snapshot = tracker.snapshot()
        snapshot["robot"]["stats"]["area"] = 999
        snapshot["robot"]["error"]["code"] = 0
        snapshot["history"].clear()
        fresh = tracker.snapshot()
        self.assertEqual(
            fresh["robot"]["stats"], {"area": 12.5, "time": 4, "type": "freeClean"}
        )
        self.assertEqual(fresh["robot"]["error"], {"code": 7, "description": "desc"})
        self.assertEqual(len(fresh["history"]), 1)


class HubIntegrationTests(unittest.TestCase):
    """The hub is the only writer; check the state payload it exposes without starting it."""

    def test_state_carries_the_activity_snapshot(self) -> None:
        hub = RobotHub(Settings())
        state = hub.state
        self.assertEqual(state["activity"], EMPTY_ACTIVITY)
        self.assertEqual(state["log"], [])
        self.assertIsNone(state["driving"])

    def test_set_driving_helper_feeds_the_tracker(self) -> None:
        hub = RobotHub(Settings())
        hub._set_driving("forward")  # noqa: SLF001 - the single-writer helper is the contract
        state = hub.state
        self.assertEqual(state["driving"], "forward")
        self.assertEqual(state["activity"]["robot"]["state"], "manual")
        self.assertEqual(state["activity"]["robot"]["detail"], "forward")
        hub._set_driving(None)
        self.assertIsNone(hub.state["driving"])
        self.assertEqual(hub.state["activity"]["robot"]["state"], "unknown")

    def test_close_resets_the_activity(self) -> None:
        hub = RobotHub(Settings())
        hub._set_driving("forward")  # noqa: SLF001
        asyncio.run(hub.close())
        self.assertIsNone(hub.state["driving"])
        self.assertEqual(hub.state["activity"], EMPTY_ACTIVITY)


if __name__ == "__main__":
    unittest.main()
