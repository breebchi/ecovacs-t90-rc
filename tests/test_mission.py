"""Tests for the pure current-mission model (`server/mission.py`).

Covers the point-in-polygon room mapping, the schedule next-run/days helpers (including the
Sunday-first bitmap and one-off semantics), the exact-schedule and inferred-plan attribution
rules (window, prefix, ambiguity), the min-dwell executed-room order, samples/reset semantics
and the payload shape. No hub, no asyncio, no clock: the tracker is fed `now` explicitly.
"""

from __future__ import annotations

import sys
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from server.mission import (  # noqa: E402
    MIN_DWELL_GAP_POINTS,
    MIN_DWELL_POINTS,
    SAMPLE_LIMIT,
    SCHEDULE_WINDOW_AFTER_S,
    SCHEDULE_WINDOW_BEFORE_S,
    MissionTracker,
    automation_payload,
    point_in_polygon,
    room_at_point,
    scene_rooms,
    schedule_days_text,
    schedule_next_run,
    schedule_next_run_text,
    schedule_occurrences_around,
    unsupported_automation_payload,
)
from server.robot.automation import (  # noqa: E402
    AutomationSnapshot,
    CleanPlan,
    CleanTrace,
    MissionReadout,
    PlanRoom,
    RunStats,
    Schedule,
    TracePoint,
)

TZ = "Europe/Berlin"
ZONE = ZoneInfo(TZ)
NOW = datetime(2026, 11, 3, 13, 0, tzinfo=ZONE)  # a Tuesday afternoon
NOW_EPOCH = NOW.timestamp()


def epoch(*, day: int = 3, hour: int = 13, minute: int = 0, second: int = 0) -> float:
    return datetime(2026, 11, day, hour, minute, second, tzinfo=ZONE).timestamp()


def rooms() -> list[dict]:
    """Three disjoint rooms in the map frame (millimetres)."""
    return [
        {"id": "1", "name": "Room one", "points": ((0, 0), (1000, 0), (1000, 1000), (0, 1000))},
        {"id": "2", "name": "Room two", "points": ((2000, 0), (3000, 0), (3000, 1000), (2000, 1000))},
        {"id": "3", "name": "Room three", "points": ((0, 2000), (1000, 2000), (1000, 3000), (0, 3000))},
    ]


ROOM_ONE = (500, 500)
ROOM_TWO = (2500, 500)
ROOM_THREE = (500, 2500)


def points_in(room_xy: tuple[int, int], count: int, *, start: int = 0) -> tuple[TracePoint, ...]:
    x, y = room_xy
    return tuple(TracePoint(x=x + (index % 7), y=y) for index in range(start, start + count))


def trace(room_ids: list[int], per_room: int = 70, *, clean_id: str = "clean-1") -> CleanTrace:
    centres = {1: ROOM_ONE, 2: ROOM_TWO, 3: ROOM_THREE}
    points: list[TracePoint] = []
    for room_id in room_ids:
        points.extend(points_in(centres[room_id], per_room, start=len(points)))
    return CleanTrace(
        mid="map-1",
        clean_id=clean_id,
        trace_id="trace-1",
        total_count=len(points),
        points=tuple(points),
    )


def activity(
    *,
    state: str = "cleaning",
    since: float | None = 1000.0,
    stats: dict | None = None,
    updated: float | None = 1000.0,
) -> dict:
    return {
        "robot": {
            "state": state,
            "detail": None,
            "since": since,
            "at_station": None,
            "stats": dict(stats) if stats else None,
            "error": None,
        },
        "station": {"state": "idle", "since": None},
        "available": True,
        "history": [],
        "updated": updated,
    }


PLAN_DAILY = CleanPlan(
    qcid="9001",
    name="Sim Daily",
    mid="map-1",
    icon="map-customize-daily",
    from_ai_recommend=True,
    state=0,
    rooms=tuple(PlanRoom(room_id=str(room), count=1, params=("", "1", "0", "15", "0", "0", "0")) for room in (1, 2, 3)),
)
PLAN_DEEP = CleanPlan(
    qcid="9002", name="Sim Deep", mid="map-1", rooms=(PlanRoom(room_id="3", count=1),)
)
SCHEDULE_DAILY = Schedule(
    sid="s1",
    enabled=True,
    hour=9,
    minute=30,
    weekdays=(False, True, True, True, True, True, False),
    plan_qcid="9001",
    plan_name="Sim Daily",
    mid="map-1",
    map_name="Map A",
    state=0,
    trigger="app",
)


def make_tracker(
    *,
    plans: tuple[CleanPlan, ...] = (PLAN_DAILY, PLAN_DEEP),
    schedules: tuple[Schedule, ...] = (SCHEDULE_DAILY,),
    now: float | None = NOW_EPOCH,
) -> MissionTracker:
    tracker = MissionTracker()
    tracker.set_now(now)
    tracker.set_rooms(rooms())
    tracker.set_automation(AutomationSnapshot(plans=plans, schedules=schedules, timezone=TZ))
    return tracker


def feed(
    tracker: MissionTracker,
    *,
    now: float = 1000.0,
    state: str = "cleaning",
    since: float | None = 1000.0,
    stats: dict | None = None,
    pose: tuple[float, float] | None = None,
) -> None:
    tracker.set_now(now)
    tracker.set_activity_snapshot(activity(state=state, since=since, stats=stats, updated=now))
    if pose is not None:
        tracker.set_pose(*pose)


# --------------------------------------------------------------------------------------
# geometry
# --------------------------------------------------------------------------------------
class PointInPolygonTests(unittest.TestCase):
    SQUARE = ((0, 0), (10, 0), (10, 10), (0, 10))

    def test_inside_outside(self) -> None:
        self.assertTrue(point_in_polygon(5, 5, self.SQUARE))
        self.assertFalse(point_in_polygon(15, 5, self.SQUARE))
        self.assertFalse(point_in_polygon(-1, 5, self.SQUARE))

    def test_boundary_and_corners_count_as_inside(self) -> None:
        self.assertTrue(point_in_polygon(0, 5, self.SQUARE))
        self.assertTrue(point_in_polygon(10, 5, self.SQUARE))
        self.assertTrue(point_in_polygon(5, 0, self.SQUARE))
        self.assertTrue(point_in_polygon(0, 0, self.SQUARE))
        self.assertTrue(point_in_polygon(10, 10, self.SQUARE))

    def test_degenerate_polygons_never_match(self) -> None:
        self.assertFalse(point_in_polygon(0, 0, ()))
        self.assertFalse(point_in_polygon(0, 0, ((0, 0),)))
        self.assertFalse(point_in_polygon(0, 0, ((0, 0), (10, 10))))
        self.assertFalse(point_in_polygon(5, 5, ((0, 0), (1, 1), (2, 2))))

    def test_room_at_point_and_degenerate_input(self) -> None:
        self.assertEqual(room_at_point(rooms(), *ROOM_ONE), "1")
        self.assertEqual(room_at_point(rooms(), *ROOM_TWO), "2")
        self.assertIsNone(room_at_point(rooms(), 1500, 500))
        self.assertIsNone(room_at_point(rooms(), None, 500))
        self.assertIsNone(room_at_point(rooms(), "junk", 500))
        self.assertIsNone(room_at_point([{"name": "no id", "points": self.SQUARE}], 5, 5))

    def test_room_ids_are_opaque_and_not_integer_coerced(self) -> None:
        room = {"id": "kitchen-west", "points": self.SQUARE}
        self.assertEqual(room_at_point([room], 5, 5), "kitchen-west")
        self.assertIsNone(room_at_point([{**room, "id": 1}], 5, 5))

    def test_room_polygon_accepts_lists_dicts_and_mappings(self) -> None:
        room = {
            "id": "1",
            "points": [[0, 0], {"x": 10, "y": 0}, (10, 10), (0, 10)],
        }
        self.assertEqual(room_at_point([room], 5, 5), "1")

    def test_scene_rooms_merges_names_and_polygons(self) -> None:
        scene = {
            "rooms": [
                {"id": "1", "name": "Room one", "center_x_mm": 500, "center_y_mm": 500},
                {"id": "2", "name": "Room two"},
            ],
            "layers": {
                "room": [
                    {"id": "1", "room_id": "1", "points": [{"x": 0, "y": 0}, {"x": 10, "y": 0}, {"x": 10, "y": 10}, {"x": 0, "y": 10}]},
                    "junk",
                ]
            },
        }
        merged = scene_rooms(scene)
        self.assertEqual([room["id"] for room in merged], ["1", "2"])
        self.assertEqual(merged[0]["name"], "Room one")
        self.assertEqual(len(merged[0]["points"]), 4)
        self.assertEqual(merged[1]["points"], ())
        self.assertEqual(scene_rooms(None), [])
        self.assertEqual(scene_rooms({"rooms": "nope"}), [])


# --------------------------------------------------------------------------------------
# schedule helpers
# --------------------------------------------------------------------------------------
class ScheduleDaysTextTests(unittest.TestCase):
    def test_texts(self) -> None:
        cases = {
            (False, True, True, True, True, True, False): "Mon-Fri",
            (True, False, False, False, False, False, True): "Sat-Sun",
            (True,) * 7: "Every day",
            (False, False, False, False, False, False, True): "Sat",
            (True, False, True, False, False, False, False): "Sun, Tue",
            (False,) * 7: "Once",
        }
        for weekdays, expected in cases.items():
            with self.subTest(weekdays=weekdays):
                self.assertEqual(
                    schedule_days_text(Schedule(sid="s", weekdays=weekdays)), expected
                )
        self.assertEqual(
            schedule_days_text(Schedule(sid="s", weekdays=(False,) * 7, only_once=True)),
            "Once",
        )

    def test_next_run_text(self) -> None:
        self.assertEqual(schedule_next_run_text(SCHEDULE_DAILY), "Mon-Fri 09:30")
        disabled = Schedule(sid="s", enabled=False, hour=13, minute=0)
        self.assertEqual(schedule_next_run_text(disabled), "Once 13:00")


class ScheduleNextRunTests(unittest.TestCase):
    def test_recurring_schedule_next_occurrence(self) -> None:
        # Tuesday 13:00 -> Wednesday 09:30 local.
        expected = epoch(day=4, hour=9, minute=30)
        self.assertEqual(schedule_next_run(SCHEDULE_DAILY, NOW_EPOCH, TZ), expected)

    def test_today_still_ahead(self) -> None:
        schedule = Schedule(sid="s", hour=14, minute=0, weekdays=(False, True, True, True, True, True, False))
        self.assertEqual(
            schedule_next_run(schedule, NOW_EPOCH, TZ), epoch(day=3, hour=14, minute=0)
        )

    def test_disabled_never_fires(self) -> None:
        schedule = Schedule(sid="s", enabled=False, hour=14, minute=0, weekdays=(True,) * 7)
        self.assertIsNone(schedule_next_run(schedule, NOW_EPOCH, TZ))

    def test_one_off_not_has_a_future_time_only_today(self) -> None:
        later = Schedule(sid="s", hour=14, minute=0, weekdays=(False,) * 7, only_once=True)
        self.assertEqual(schedule_next_run(later, NOW_EPOCH, TZ), epoch(day=3, hour=14, minute=0))
        earlier = Schedule(sid="s", hour=9, minute=0, weekdays=(False,) * 7, only_once=True)
        self.assertIsNone(schedule_next_run(earlier, NOW_EPOCH, TZ))

    def test_sunday_only_uses_bitmap_index_zero(self) -> None:
        # Sunday 2026-11-08 09:00.
        schedule = Schedule(sid="s", hour=9, minute=0, weekdays=(True,) + (False,) * 6)
        self.assertEqual(
            schedule_next_run(schedule, NOW_EPOCH, TZ), epoch(day=8, hour=9, minute=0)
        )

    def test_invalid_time_is_none(self) -> None:
        self.assertIsNone(
            schedule_next_run(Schedule(sid="s", hour=25, minute=0, weekdays=(True,) * 7), NOW_EPOCH, TZ)
        )

    def test_unknown_timezone_falls_back_to_local(self) -> None:
        next_run = schedule_next_run(SCHEDULE_DAILY, NOW_EPOCH, "Not/AZone")
        self.assertIsNotNone(next_run)
        self.assertGreater(next_run, NOW_EPOCH)

    def test_occurrences_around(self) -> None:
        occurrences = schedule_occurrences_around(SCHEDULE_DAILY, epoch(day=3, hour=9, minute=32), TZ)
        self.assertIn(epoch(day=3, hour=9, minute=30), occurrences)


# --------------------------------------------------------------------------------------
# tracker: session + attribution
# --------------------------------------------------------------------------------------
class EmptySnapshotTests(unittest.TestCase):
    def test_before_any_mission_only_the_phase_is_filled(self) -> None:
        tracker = make_tracker()
        snapshot = tracker.snapshot()
        self.assertFalse(snapshot["active"])
        self.assertEqual(snapshot["phase"], "unknown")
        for key in (
            "clean_id",
            "started",
            "updated",
            "trigger",
            "source",
            "attribution",
            "plan",
            "current_room",
            "stats",
            "trace",
            "error",
        ):
            self.assertIsNone(snapshot[key], key)
        self.assertEqual(snapshot["executed_rooms"], [])
        self.assertEqual(snapshot["samples"], [])
        self.assertIsNone(snapshot["progress_provenance"])
        self.assertEqual(
            snapshot["progress"], {"rooms_total": 0, "rooms_done": 0, "fraction": None}
        )
        self.assertEqual(
            set(snapshot),
            {
                "active",
                "phase",
                "clean_id",
                "started",
                "updated",
                "trigger",
                "source",
                "attribution",
                "plan",
                "executed_rooms",
                "current_room",
                "progress",
                "progress_provenance",
                "stats",
                "samples",
                "trace",
                "error",
            },
        )

    def test_idle_with_a_last_run_is_adopted_as_the_summary(self) -> None:
        # The live restart case: the gateway starts idle with the finished run still
        # reported. That is a last-run session (active false), not an empty state.
        tracker = make_tracker()
        feed(tracker, now=1000.0, state="idle", since=990.0,
             stats={"area": 11, "time": 600, "cid": "c1"},
             pose=ROOM_ONE)
        tracker.set_mission_readout(
            MissionReadout(trigger="app", trace=trace([1, 2], clean_id="c1"))
        )
        snapshot = tracker.snapshot()
        self.assertFalse(snapshot["active"])
        self.assertEqual(snapshot["clean_id"], "c1")
        self.assertEqual(snapshot["started"], 990.0)
        self.assertEqual(snapshot["executed_rooms"], ["1", "2"])
        self.assertEqual(snapshot["progress_provenance"], "inferred_trace_room_visits")
        self.assertEqual(snapshot["progress"]["rooms_done"], 2)
        self.assertEqual(snapshot["source"], "plan")


class SessionAndSamplesTests(unittest.TestCase):
    def test_clean_start_uses_the_activity_since_fallback(self) -> None:
        tracker = make_tracker()
        feed(tracker, now=1000.0, state="cleaning", since=995.0)
        snapshot = tracker.snapshot()
        self.assertTrue(snapshot["active"])
        self.assertEqual(snapshot["phase"], "cleaning")
        self.assertEqual(snapshot["started"], 995.0)
        self.assertEqual(snapshot["updated"], 1000.0)

    def test_stats_start_wins_over_the_fallback_and_clean_id_comes_from_the_trace(self) -> None:
        tracker = make_tracker()
        feed(tracker, now=1000.0, state="cleaning", since=995.0,
             stats={"area": 1, "time": 60, "start": 990, "cid": "c1"})
        tracker.set_mission_readout(
            MissionReadout(trigger="app", trace=trace([1], clean_id="c1"))
        )
        snapshot = tracker.snapshot()
        self.assertEqual(snapshot["started"], 990.0)
        self.assertEqual(snapshot["clean_id"], "c1")

    def test_samples_are_appended_on_changed_stats_and_capped(self) -> None:
        tracker = make_tracker()
        feed(tracker, now=1000.0, state="cleaning")
        for index in range(SAMPLE_LIMIT + 5):
            feed(
                tracker,
                now=1000.0 + index,
                state="cleaning",
                stats={"area": 2.5 * index, "time": 60 * index},
            )
        snapshot = tracker.snapshot()
        self.assertEqual(len(snapshot["samples"]), SAMPLE_LIMIT)
        self.assertEqual(snapshot["samples"][-1], {"ts": 1000.0 + SAMPLE_LIMIT + 4,
                                                   "area": 2.5 * (SAMPLE_LIMIT + 4),
                                                   "time_s": 60 * (SAMPLE_LIMIT + 4)})
        self.assertEqual(snapshot["samples"][0]["area"], 2.5 * 5)  # oldest dropped
        self.assertEqual(snapshot["stats"], {"area": 2.5 * (SAMPLE_LIMIT + 4),
                                             "time_s": 60 * (SAMPLE_LIMIT + 4)})
        # A duplicate stats snapshot is not a new sample.
        feed(tracker, now=2000.0, state="cleaning",
             stats={"area": 2.5 * (SAMPLE_LIMIT + 4), "time": 60 * (SAMPLE_LIMIT + 4)})
        self.assertEqual(len(tracker.snapshot()["samples"]), SAMPLE_LIMIT)

    def test_a_new_clean_id_resets_samples_and_attribution(self) -> None:
        tracker = make_tracker()
        feed(tracker, now=1000.0, state="cleaning",
             stats={"area": 1, "time": 60, "start": 995})
        tracker.set_mission_readout(MissionReadout(trigger="app", trace=trace([1])))
        feed(tracker, now=1010.0, state="cleaning",
             stats={"area": 2.5, "time": 120, "start": 995})
        self.assertTrue(tracker.snapshot()["samples"])
        self.assertIsNotNone(tracker.snapshot()["attribution"])
        feed(tracker, now=1100.0, state="cleaning",
             stats={"area": 1, "time": 60, "start": 1005})
        tracker.set_mission_readout(
            MissionReadout(trigger="app", trace=trace([2], clean_id="clean-2"))
        )
        snapshot = tracker.snapshot()
        self.assertEqual(snapshot["clean_id"], "clean-2")
        self.assertEqual(snapshot["samples"], [])
        self.assertEqual(snapshot["executed_rooms"], ["2"])

    def test_return_to_station_keeps_the_last_run_summary(self) -> None:
        # Regression: the activity `since` restarts on every state transition and must not
        # start a new mission or wipe the summary after the clean finished.
        tracker = make_tracker()
        feed(tracker, now=1000.0, state="cleaning", since=995.0,
             stats={"area": 2.5, "time": 60})
        tracker.set_mission_readout(MissionReadout(trigger="app", trace=trace([1])))
        feed(tracker, now=1100.0, state="cleaning", since=995.0,
             stats={"area": 5.0, "time": 120})
        before = tracker.snapshot()
        feed(tracker, now=1200.0, state="returning", since=1195.0,
             stats={"area": 5.0, "time": 120})
        during = tracker.snapshot()
        feed(tracker, now=1210.0, state="docked", since=1205.0,
             stats={"area": 5.0, "time": 120})
        after = tracker.snapshot()
        for snapshot in (during, after):
            self.assertEqual(snapshot["clean_id"], before["clean_id"])
            self.assertEqual(snapshot["started"], before["started"])
            self.assertEqual(snapshot["stats"], before["stats"])
            self.assertEqual(snapshot["samples"], before["samples"])
            self.assertEqual(snapshot["attribution"], before["attribution"])
        self.assertTrue(during["active"])
        self.assertEqual(during["phase"], "returning")
        self.assertFalse(after["active"])
        self.assertEqual(after["phase"], "docked")


class LastRunAdoptionTests(unittest.TestCase):
    """A gateway that starts while the robot is idle adopts the finished run's summary.

    This is the live restart case: statistics, trigger and trace of the last completed run
    are still reported, but no cleaning transition will ever arrive, so the tracker itself
    must turn that evidence into the contract's last-run summary.
    """

    DOCKED_SINCE = epoch(day=3, hour=10, minute=45)
    RUN_START = epoch(day=3, hour=9, minute=32, second=23)  # 09:32:23, +143 s vs 09:30

    def _dock(self, tracker: MissionTracker, stats: dict | None = None) -> None:
        tracker.set_now(epoch(day=3, hour=11, minute=0))
        tracker.set_activity_snapshot(
            activity(
                state="docked",
                since=self.DOCKED_SINCE,
                stats=stats if stats is not None else {"area": 47, "time": 4380, "type": ""},
            )
        )

    def _readout(self, *, clean_id: str = "clean-1", trigger: str = "schedule") -> MissionReadout:
        return MissionReadout(
            trigger=trigger,
            trace=trace([1, 2, 3], clean_id=clean_id),
            stats=RunStats(
                area=47, time_s=4380, start=self.RUN_START, clean_id=clean_id
            ),
        )

    def test_docked_connect_adopts_the_last_run_summary(self) -> None:
        tracker = make_tracker()
        self._dock(tracker)
        tracker.set_mission_readout(self._readout())
        snapshot = tracker.snapshot()
        self.assertFalse(snapshot["active"])
        self.assertEqual(snapshot["phase"], "docked")
        self.assertEqual(snapshot["clean_id"], "clean-1")
        self.assertEqual(snapshot["started"], self.RUN_START)
        self.assertEqual(snapshot["trigger"], "schedule")
        self.assertEqual(snapshot["source"], "schedule")
        self.assertEqual(
            snapshot["attribution"],
            {"kind": "schedule", "sid": "s1", "confidence": "exact"},
        )
        self.assertEqual(snapshot["plan"]["qcid"], "9001")
        self.assertEqual(snapshot["executed_rooms"], ["1", "2", "3"])
        self.assertEqual(
            snapshot["progress"], {"rooms_total": 3, "rooms_done": 3, "fraction": 1.0}
        )
        self.assertEqual(snapshot["stats"], {"area": 47, "time_s": 4380})
        self.assertEqual(len(snapshot["samples"]), 1)
        self.assertEqual(snapshot["samples"][0]["area"], 47)
        self.assertEqual(snapshot["trace"]["clean_id"], "clean-1")
        self.assertEqual(snapshot["trace"]["total"], 210)

    def test_docked_connect_without_automation_still_shows_the_run(self) -> None:
        tracker = make_tracker(plans=(), schedules=())
        self._dock(tracker)
        tracker.set_mission_readout(self._readout())
        snapshot = tracker.snapshot()
        self.assertFalse(snapshot["active"])
        self.assertEqual(snapshot["clean_id"], "clean-1")
        self.assertEqual(snapshot["started"], self.RUN_START)
        self.assertEqual(snapshot["executed_rooms"], ["1", "2", "3"])
        self.assertEqual(snapshot["stats"], {"area": 47, "time_s": 4380})
        self.assertEqual(len(snapshot["samples"]), 1)
        self.assertIsNone(snapshot["plan"])
        self.assertIsNone(snapshot["attribution"])
        self.assertEqual(snapshot["progress"]["rooms_total"], 0)

    def test_docked_robot_without_a_run_stays_empty(self) -> None:
        tracker = make_tracker()
        tracker.set_now(epoch(day=3, hour=11, minute=0))
        tracker.set_activity_snapshot(
            activity(
                state="docked",
                since=self.DOCKED_SINCE,
                stats={"area": 0, "time": 0, "type": ""},
            )
        )
        tracker.set_mission_readout(
            MissionReadout(
                trigger="app",
                trace=CleanTrace(clean_id=None, total_count=0, points=()),
                stats=RunStats(area=0.0, time_s=0),
            )
        )
        snapshot = tracker.snapshot()
        self.assertFalse(snapshot["active"])
        self.assertIsNone(snapshot["clean_id"])
        self.assertIsNone(snapshot["plan"])
        self.assertEqual(snapshot["samples"], [])
        self.assertIsNone(snapshot["trace"])

    def test_identity_is_completed_by_the_first_readout(self) -> None:
        # The activity side only has a non-zero stats snapshot (no run identity yet); the
        # first readout then supplies clean_id/stats.start and the exact attribution.
        tracker = make_tracker()
        tracker.set_now(epoch(day=3, hour=11, minute=0))
        tracker.set_activity_snapshot(
            activity(
                state="docked",
                since=self.DOCKED_SINCE,
                stats={"area": 47, "time": 4380, "type": ""},
            )
        )
        early = tracker.snapshot()
        self.assertEqual(early["stats"], {"area": 47, "time_s": 4380})
        self.assertEqual(len(early["samples"]), 1)
        self.assertIsNone(early["clean_id"])
        tracker.set_mission_readout(self._readout())
        snapshot = tracker.snapshot()
        self.assertEqual(snapshot["clean_id"], "clean-1")
        self.assertEqual(snapshot["started"], self.RUN_START)  # stats.start, not the dock since
        self.assertEqual(snapshot["attribution"]["confidence"], "exact")

    def test_a_subsequent_clean_starts_a_new_session_and_keeps_its_summary(self) -> None:
        tracker = make_tracker()
        self._dock(tracker)
        tracker.set_mission_readout(self._readout())
        self.assertEqual(tracker.snapshot()["clean_id"], "clean-1")
        # A real clean now starts: new clean id + newer stats.start -> new session.
        new_start = self.RUN_START + 3600
        tracker.set_now(epoch(day=3, hour=12, minute=0))
        tracker.set_activity_snapshot(
            activity(state="cleaning", since=new_start, stats={"area": 1, "time": 60})
        )
        tracker.set_mission_readout(
            MissionReadout(
                trigger="app",
                trace=trace([1], clean_id="clean-2"),
                stats=RunStats(area=1, time_s=60, start=new_start, clean_id="clean-2"),
            )
        )
        running = tracker.snapshot()
        self.assertTrue(running["active"])
        self.assertEqual(running["clean_id"], "clean-2")
        self.assertEqual(running["started"], new_start)
        self.assertEqual(running["executed_rooms"], ["1"])
        self.assertLessEqual(len(running["samples"]), 1)  # not the old run's 47 m² curve
        # The robot docks again: the new run's summary is kept.
        tracker.set_now(epoch(day=3, hour=12, minute=5))
        tracker.set_activity_snapshot(
            activity(
                state="docked",
                since=epoch(day=3, hour=12, minute=2),
                stats={"area": 3, "time": 180, "type": "auto"},
            )
        )
        summary = tracker.snapshot()
        self.assertFalse(summary["active"])
        self.assertEqual(summary["clean_id"], "clean-2")
        self.assertEqual(summary["executed_rooms"], ["1"])
        self.assertEqual(summary["stats"], {"area": 3, "time_s": 180})


class AttributionTests(unittest.TestCase):
    def _scheduled_run(self, *, start: float, tracker: MissionTracker | None = None) -> dict:
        tracker = tracker or make_tracker()
        feed(tracker, now=start + 30, state="cleaning", since=start,
             stats={"area": 1, "time": 60, "start": start, "cid": "clean-1"})
        tracker.set_mission_readout(
            MissionReadout(trigger="schedule", trace=trace([1, 2]))
        )
        return tracker.snapshot()

    def test_window_constants_are_minus_two_to_plus_ten_minutes(self) -> None:
        self.assertEqual(SCHEDULE_WINDOW_BEFORE_S, 120.0)
        self.assertEqual(SCHEDULE_WINDOW_AFTER_S, 600.0)

    def test_exact_attribution_inside_the_window(self) -> None:
        occurrence = epoch(day=3, hour=9, minute=30)
        snapshot = self._scheduled_run(start=occurrence + 143)  # 09:32:23
        self.assertEqual(snapshot["trigger"], "schedule")
        self.assertEqual(snapshot["source"], "schedule")
        self.assertEqual(
            snapshot["attribution"], {"kind": "schedule", "sid": "s1", "confidence": "exact"}
        )
        self.assertEqual(snapshot["plan"]["qcid"], "9001")
        self.assertEqual(
            [room["id"] for room in snapshot["plan"]["rooms"]], ["1", "2", "3"]
        )

    def test_exact_attribution_window_edges(self) -> None:
        occurrence = epoch(day=3, hour=9, minute=30)
        self.assertIsNotNone(
            self._scheduled_run(start=occurrence - 120)["attribution"]
        )
        self.assertIsNotNone(
            self._scheduled_run(start=occurrence + 600)["attribution"]
        )
        outside = self._scheduled_run(start=occurrence + 601)
        self.assertIsNone(outside["attribution"])
        self.assertEqual(outside["source"], "schedule")  # the run says it was scheduled
        self.assertIsNone(outside["plan"])

    def test_disabled_schedule_never_attributes(self) -> None:
        tracker = make_tracker(
            schedules=(Schedule(sid="s1", enabled=False, hour=9, minute=30,
                                weekdays=(True,) * 7, plan_qcid="9001"),)
        )
        occurrence = epoch(day=3, hour=9, minute=30)
        snapshot = self._scheduled_run(start=occurrence + 60, tracker=tracker)
        self.assertIsNone(snapshot["attribution"])

    def test_inferred_plan_prefix_match(self) -> None:
        tracker = make_tracker()
        feed(tracker, now=1000.0, state="cleaning", since=995.0)
        tracker.set_mission_readout(MissionReadout(trigger="app", trace=trace([1, 2])))
        snapshot = tracker.snapshot()
        self.assertEqual(snapshot["source"], "plan")
        self.assertEqual(
            snapshot["attribution"], {"kind": "plan", "qcid": "9001", "confidence": "inferred"}
        )
        self.assertEqual(snapshot["plan"]["name"], "Sim Daily")
        self.assertEqual(snapshot["executed_rooms"], ["1", "2"])
        self.assertEqual(snapshot["progress"]["rooms_total"], 3)

    def test_ambiguous_prefix_match_leaves_the_plan_null(self) -> None:
        twin = CleanPlan(qcid="9003", name="Twin", mid="map-1",
                         rooms=tuple(PlanRoom(room_id=str(room)) for room in (1, 2, 3)))
        tracker = make_tracker(plans=(PLAN_DAILY, twin))
        feed(tracker, now=1000.0, state="cleaning", since=995.0)
        tracker.set_mission_readout(MissionReadout(trigger="app", trace=trace([1, 2])))
        snapshot = tracker.snapshot()
        self.assertIsNone(snapshot["attribution"])
        self.assertIsNone(snapshot["plan"])
        self.assertEqual(snapshot["source"], "app")
        self.assertEqual(snapshot["executed_rooms"], ["1", "2"])

    def test_no_matching_plan_shows_the_executed_order_only(self) -> None:
        tracker = make_tracker()
        feed(tracker, now=1000.0, state="cleaning", since=995.0)
        tracker.set_mission_readout(MissionReadout(trigger="app", trace=trace([2])))
        snapshot = tracker.snapshot()
        self.assertIsNone(snapshot["attribution"])
        self.assertIsNone(snapshot["plan"])
        self.assertEqual(snapshot["executed_rooms"], ["2"])
        self.assertEqual(snapshot["source"], "app")
        self.assertEqual(snapshot["progress"], {"rooms_total": 0, "rooms_done": 0, "fraction": None})

    def test_other_map_plans_are_not_used_for_inference(self) -> None:
        other = CleanPlan(qcid="9009", name="Other map", mid="other-map",
                          rooms=tuple(PlanRoom(room_id=str(room)) for room in (1, 2)))
        tracker = make_tracker(plans=(other,))
        feed(tracker, now=1000.0, state="cleaning", since=995.0)
        tracker.set_mission_readout(MissionReadout(trigger="app", trace=trace([1])))
        self.assertIsNone(tracker.snapshot()["attribution"])


# --------------------------------------------------------------------------------------
# tracker: dwell-filtered executed rooms / chips / progress
# --------------------------------------------------------------------------------------
class DwellAndChipsTests(unittest.TestCase):
    def test_dwell_threshold_drops_doorway_transits(self) -> None:
        tracker = make_tracker()
        feed(tracker, now=1000.0, state="cleaning", since=995.0)
        transit = points_in(ROOM_TWO, MIN_DWELL_POINTS - 1)
        points = (
            points_in(ROOM_ONE, MIN_DWELL_POINTS)
            + transit
            + points_in(ROOM_ONE, MIN_DWELL_POINTS, start=MIN_DWELL_POINTS + len(transit))
        )
        tracker.set_mission_readout(
            MissionReadout(trigger="app", trace=CleanTrace(clean_id="c1", total_count=len(points), points=points))
        )
        snapshot = tracker.snapshot()
        self.assertEqual(snapshot["executed_rooms"], ["1"])
        self.assertEqual(MIN_DWELL_GAP_POINTS, 60)

    def test_dwell_threshold_is_inclusive(self) -> None:
        tracker = make_tracker(plans=())
        feed(tracker, now=1000.0, state="cleaning", since=995.0)
        points = points_in(ROOM_ONE, MIN_DWELL_POINTS) + points_in(ROOM_TWO, MIN_DWELL_POINTS)
        tracker.set_mission_readout(
            MissionReadout(trigger="app", trace=CleanTrace(clean_id="c1", total_count=len(points), points=points))
        )
        self.assertEqual(tracker.snapshot()["executed_rooms"], ["1", "2"])

    def test_chips_are_current_while_cleaning_and_done_after(self) -> None:
        tracker = make_tracker()
        feed(tracker, now=1000.0, state="cleaning", since=995.0)
        tracker.set_pose(*ROOM_TWO)
        tracker.set_mission_readout(MissionReadout(trigger="app", trace=trace([1, 2])))
        snapshot = tracker.snapshot()
        self.assertEqual(snapshot["executed_rooms"], ["1", "2"])
        self.assertEqual(
            [room["state"] for room in snapshot["plan"]["rooms"]],
            ["done", "current", "pending"],
        )
        self.assertEqual(snapshot["current_room"], {"id": "2", "name": "Room two"})
        self.assertEqual(snapshot["progress"], {"rooms_total": 3, "rooms_done": 1, "fraction": 0.3333})
        # Once the robot has left room 2 (or the run ended) the visited rooms are done.
        feed(tracker, now=1100.0, state="idle", since=1095.0)
        snapshot = tracker.snapshot()
        self.assertFalse(snapshot["active"])
        self.assertEqual(
            [room["state"] for room in snapshot["plan"]["rooms"]],
            ["done", "done", "pending"],
        )
        self.assertEqual(snapshot["progress"]["rooms_done"], 2)
        self.assertEqual(snapshot["progress"]["fraction"], 0.6667)

    def test_current_room_falls_back_to_the_last_trace_point(self) -> None:
        tracker = make_tracker()
        feed(tracker, now=1000.0, state="cleaning", since=995.0)
        tracker.set_pose(None, None)
        tracker.set_mission_readout(MissionReadout(trigger="app", trace=trace([1])))
        self.assertEqual(tracker.snapshot()["current_room"], {"id": "1", "name": "Room one"})

    def test_trace_summary_and_error_are_exposed(self) -> None:
        tracker = make_tracker()
        feed(tracker, now=1000.0, state="cleaning", since=995.0)
        tracker.set_mission_readout(
            MissionReadout(trigger="app", trace=trace([1])),
            error=None,
            trace_error="trace read failed: boom",
        )
        snapshot = tracker.snapshot()
        self.assertEqual(snapshot["trace"]["clean_id"], "clean-1")
        self.assertEqual(snapshot["trace"]["total"], 70)
        self.assertEqual(snapshot["trace"]["updated"], 1000.0)
        self.assertEqual(snapshot["trace"]["error"], "trace read failed: boom")
        self.assertIsNone(snapshot["error"])

    def test_failed_readouts_are_strings_and_do_not_crash(self) -> None:
        tracker = make_tracker()
        feed(tracker, now=1000.0, state="cleaning", since=995.0)
        tracker.set_mission_readout(None, error="mission read failed: boom")
        snapshot = tracker.snapshot()
        self.assertEqual(snapshot["error"], "mission read failed: boom")
        self.assertEqual(snapshot["active"], True)

    def test_reset_clears_everything(self) -> None:
        tracker = make_tracker()
        feed(tracker, now=1000.0, state="cleaning", since=995.0,
             stats={"area": 1, "time": 60})
        tracker.set_mission_readout(MissionReadout(trigger="app", trace=trace([1])))
        tracker.reset()
        snapshot = tracker.snapshot()
        self.assertFalse(snapshot["active"])
        self.assertIsNone(snapshot["started"])
        self.assertEqual(snapshot["executed_rooms"], [])
        self.assertEqual(snapshot["samples"], [])
        self.assertIsNone(snapshot["plan"])


# --------------------------------------------------------------------------------------
# payload builders
# --------------------------------------------------------------------------------------
class AutomationPayloadTests(unittest.TestCase):
    def test_plans_schedules_and_room_names(self) -> None:
        other_plan = CleanPlan(qcid="9009", name="Other", mid="other-map",
                               rooms=(PlanRoom(room_id="1"),))
        snapshot = AutomationSnapshot(
            plans=(PLAN_DAILY, other_plan),
            schedules=(SCHEDULE_DAILY,),
            timezone=TZ,
        )
        payload = automation_payload(
            snapshot,
            active_mid="map-1",
            rooms=rooms(),
            now=NOW_EPOCH,
            fetched=1234.0,
            error=None,
        )
        self.assertEqual(payload["timezone"], TZ)
        self.assertEqual(payload["fetched"], 1234.0)
        self.assertIsNone(payload["error"])
        daily = payload["plans"][0]
        self.assertEqual(daily["qcid"], "9001")
        self.assertEqual([room["id"] for room in daily["rooms"]], ["1", "2", "3"])
        self.assertEqual([room["name"] for room in daily["rooms"]],
                         ["Room one", "Room two", "Room three"])
        self.assertEqual(daily["rooms"][0]["count"], 1)
        self.assertEqual(daily["rooms"][0]["params"], ["", "1", "0", "15", "0", "0", "0"])
        other = payload["plans"][1]
        self.assertIsNone(other["rooms"][0]["name"])  # another map: names unknown
        schedule = payload["schedules"][0]
        self.assertEqual(schedule["sid"], "s1")
        self.assertEqual(schedule["weekdays"], [False, True, True, True, True, True, False])
        self.assertEqual(schedule["next_run"], epoch(day=4, hour=9, minute=30))
        self.assertEqual(schedule["next_run_text"], "Mon-Fri 09:30")
        self.assertEqual(schedule["plan_qcid"], "9001")
        self.assertEqual(schedule["trigger"], "app")

    def test_payload_is_json_serializable(self) -> None:
        import json

        payload = automation_payload(
            AutomationSnapshot(plans=(PLAN_DAILY,), schedules=(SCHEDULE_DAILY,)),
            active_mid="map-1",
            rooms=rooms(),
            now=NOW_EPOCH,
        )
        json.dumps(payload)

    def test_disabled_schedule_has_no_next_run_but_keeps_its_text(self) -> None:
        disabled = Schedule(sid="s2", enabled=False, hour=13, minute=0,
                            weekdays=(False, False, False, False, False, False, True),
                            plan_qcid="9002", plan_name="Sim Deep")
        payload = automation_payload(
            AutomationSnapshot(schedules=(disabled,), timezone=TZ), now=NOW_EPOCH
        )
        schedule = payload["schedules"][0]
        self.assertIsNone(schedule["next_run"])
        self.assertEqual(schedule["next_run_text"], "Sat 13:00")

    def test_unsupported_payload(self) -> None:
        payload = unsupported_automation_payload()
        self.assertEqual(payload["plans"], [])
        self.assertEqual(payload["schedules"], [])
        self.assertEqual(payload["error"], "not supported by this robot")


if __name__ == "__main__":
    unittest.main()
