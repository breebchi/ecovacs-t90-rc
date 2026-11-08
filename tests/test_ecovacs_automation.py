"""Tests for the read-only Ecovacs automation/mission reads (`get*` RCPs only).

Covers the production parsers for `getSched_V2` / `getQuickCommand` / `getWorkState` /
`getMapTrace` / `getTimeZone`, the driver's incremental trace paging, and the capability
gate: a profile without the automation capability must raise `UnsupportedCommand` before a
single byte goes to the link. Everything runs over a recording `FakeRobotLink`, no network.
"""

from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from server.brands.ecovacs import mapdata  # noqa: E402
from server.brands.ecovacs.automation import (  # noqa: E402
    MAX_TRACE_PAGES,
    parse_plan,
    parse_plan_room,
    parse_plans,
    parse_schedule,
    parse_schedules,
    parse_timezone,
    parse_trace_page,
    parse_trigger,
)
from server.brands.ecovacs.config import EcovacsSettings  # noqa: E402
from server.brands.ecovacs.driver import EcovacsDriver  # noqa: E402
from server.robot import (  # noqa: E402
    CleanTrace,
    RobotCommandError,
    RunStats,
    TracePoint,
    UnsupportedCommand,
)
from server.config import Settings  # noqa: E402
from support import FakeRobotLink  # noqa: E402

CLEAN_ID = "sim-clean-1"
MID = "1000000001"


# --------------------------------------------------------------------------------------
# fixtures (synthetic values only: no real room/plan/schedule names)
# --------------------------------------------------------------------------------------
def schedule_entry(
    *,
    sid: str = "s1",
    enable: int = 1,
    hour: int = 9,
    minute: int = 30,
    repeat: str = "0111110",
    plan_qcid: str | None = "9001",
    plan_name: str = "Sim Daily",
    **overrides: object,
) -> dict:
    content = {
        "jsonStr": (
            '{"content":{"entrust":0,"name":"' + plan_name + '",'
            '"type":"qcClean","value":"' + str(plan_qcid) + '"},"router":"plan"}'
        ),
        "name": "clean",
    }
    entry = {
        "content": content,
        "enable": enable,
        "hour": hour,
        "minute": minute,
        "index": 0,
        "mid": MID,
        "mapNickName": "Map A",
        "repeat": repeat,
        "sid": sid,
        "state": 0,
        "supportBatchDel": 1,
        "trigger": "app",
    }
    entry.update(overrides)
    return entry


def plan_object(
    *,
    qcid: str = "9001",
    name: str = "Sim Daily",
    content: str = "1,1,,1,0,15,0,0,0;1,2,,1,0,15,0,0,0;1,3,,1,0,15,0,0,0",
    **overrides: object,
) -> dict:
    entry = {
        "qcid": qcid,
        "name": name,
        "icon": "map-customize-daily",
        "mid": MID,
        "fromAiRecommend": 1,
        "state": 0,
        "type": 1,
        "content": content,
    }
    entry.update(overrides)
    return entry


def reply(data: object, *, code: int = 0, msg: str = "ok") -> dict:
    return {"ret": "ok", "resp": {"body": {"code": code, "msg": msg, "data": data}}}


def trace_page(
    raw_points: list[tuple[int, int, bool]],
    *,
    total: int | None = None,
    start: int = 0,
    clean_id: str | None = CLEAN_ID,
    mid: str = MID,
    tid: str = "tid-1",
) -> dict:
    """One `getMapTrace` reply. `raw_points` are raw int16 record units (centimetres)."""
    data = {
        "cleanId": clean_id or "0",
        "mid": mid,
        "pointCount": 200,
        "tid": tid,
        "totalCount": total if total is not None else start + len(raw_points),
        "traceStart": start,
        "traceValue": mapdata.encode_trace_points(raw_points) if raw_points else "",
    }
    return reply(data)


def _raw_points(count: int, *, start_x: int = 100) -> list[tuple[int, int, bool]]:
    return [(start_x + index, 200, index % 17 != 0) for index in range(count)]


def _ecovacs(profile: str = "") -> EcovacsSettings:
    return EcovacsSettings(
        email="me@example.com",
        password="secret",
        country="DE",
        device=None,
        force_class="twunby",
        profile=profile,
        client_id_file=Path("/tmp/ecovacs-automation-test-id"),
        turn_rate_deg_s=51.4,
    )


def _driver(link: FakeRobotLink | None = None, *, profile: str = "") -> EcovacsDriver:
    return EcovacsDriver(
        Settings(simulate=True), _ecovacs(profile), link=link or FakeRobotLink()
    )


class DriverScenario(unittest.TestCase):
    def run_started(self, scenario, *, link: FakeRobotLink | None = None, profile: str = "") -> None:
        async def wrapper() -> None:
            active = link if link is not None else FakeRobotLink()
            driver = _driver(active, profile=profile)
            await driver.start()
            try:
                await scenario(driver, active)
            finally:
                await driver.stop()

        asyncio.run(wrapper())


# --------------------------------------------------------------------------------------
# parser unit tests
# --------------------------------------------------------------------------------------
class ScheduleParserTests(unittest.TestCase):
    def test_full_schedule_including_the_plan_reference(self) -> None:
        schedule = parse_schedule(schedule_entry())
        self.assertIsNotNone(schedule)
        assert schedule is not None
        self.assertEqual(schedule.sid, "s1")
        self.assertTrue(schedule.enabled)
        self.assertEqual((schedule.hour, schedule.minute), (9, 30))
        self.assertEqual(schedule.weekdays, (False, True, True, True, True, True, False))
        self.assertFalse(schedule.only_once)
        self.assertEqual(schedule.plan_qcid, "9001")
        self.assertEqual(schedule.plan_name, "Sim Daily")
        self.assertEqual(schedule.mid, MID)
        self.assertEqual(schedule.map_name, "Map A")
        self.assertEqual(schedule.state, 0)
        self.assertEqual(schedule.trigger, "app")  # creator source, NOT the run trigger

    def test_weekday_bitmap_is_sunday_first(self) -> None:
        sunday = parse_schedule(schedule_entry(repeat="1000000"))
        assert sunday is not None
        self.assertEqual(sunday.weekdays[0], True)  # Sunday is index 0
        self.assertEqual(sum(sunday.weekdays), 1)
        saturday = parse_schedule(schedule_entry(repeat="0000001"))
        assert saturday is not None
        self.assertEqual(saturday.weekdays[6], True)  # Saturday is index 6
        self.assertFalse(saturday.weekdays[0])

    def test_all_zero_repeat_is_a_one_off(self) -> None:
        schedule = parse_schedule(schedule_entry(repeat="0000000"))
        assert schedule is not None
        self.assertEqual(schedule.weekdays, (False,) * 7)
        self.assertTrue(schedule.only_once)

    def test_disabled_schedule_is_kept(self) -> None:
        schedule = parse_schedule(schedule_entry(enable=0))
        assert schedule is not None
        self.assertFalse(schedule.enabled)

    def test_unreadable_json_string_degrades_to_no_plan(self) -> None:
        entry = schedule_entry()
        entry["content"] = {"jsonStr": "{not json", "name": "clean"}
        schedule = parse_schedule(entry)
        assert schedule is not None
        self.assertIsNone(schedule.plan_qcid)
        self.assertIsNone(schedule.plan_name)

    def test_missing_fields_are_tolerated(self) -> None:
        schedule = parse_schedule({"sid": "x", "repeat": "0111110"})
        assert schedule is not None
        self.assertEqual((schedule.hour, schedule.minute), (0, 0))
        self.assertIsNone(schedule.plan_qcid)
        self.assertIsNone(schedule.mid)

    def test_entries_without_an_sid_are_skipped(self) -> None:
        payload = reply([schedule_entry(), {"repeat": "0111110"}, "junk"])
        schedules = parse_schedules(payload)
        self.assertEqual([schedule.sid for schedule in schedules], ["s1"])

    def test_empty_or_missing_data_is_empty(self) -> None:
        self.assertEqual(parse_schedules(reply([])), ())
        self.assertEqual(parse_schedules({"ret": "ok"}), ())


class PlanParserTests(unittest.TestCase):
    def test_plan_order_count_and_raw_params(self) -> None:
        content = "1,5,,1,0,15,0,0,0;1,7,,2,1,25,3,0,0;1,11,,1,0,15,0,0,0"
        plan = parse_plan(plan_object(content=content))
        assert plan is not None
        self.assertEqual(plan.qcid, "9001")
        self.assertEqual(plan.name, "Sim Daily")
        self.assertTrue(plan.from_ai_recommend)
        self.assertEqual([room.room_id for room in plan.rooms], ["5", "7", "11"])
        self.assertEqual([room.count for room in plan.rooms], [1, 2, 1])
        # Raw string fields after the room id are preserved verbatim ("" stays "").
        self.assertEqual(plan.rooms[0].params, ("", "1", "0", "15", "0", "0", "0"))
        self.assertEqual(plan.rooms[1].params, ("", "2", "1", "25", "3", "0", "0"))

    def test_empty_fields_are_kept(self) -> None:
        room = parse_plan_room("1,5,,1,0,15,0,0,0")
        assert room is not None
        self.assertEqual(room.params[0], "")

    def test_room_entry_without_a_room_id_is_skipped(self) -> None:
        plan = parse_plan(plan_object(content="junk;;1,5,,1,0,15,0,0,0"))
        assert plan is not None
        self.assertEqual([room.room_id for room in plan.rooms], ["5"])

    def test_multiple_map_groups_are_flattened_in_order(self) -> None:
        payload = reply(
            [
                {
                    "array": [plan_object(qcid="9001", content="1,1,,1,0,15,0,0,0")],
                    "mid": MID,
                    "sort": "",
                    "supportBatchDel": 1,
                },
                {
                    "array": [
                        plan_object(
                            qcid="9002",
                            name="Sim Deep",
                            content="1,3,,1,0,25,3,0,0",
                            mid=None,
                        )
                    ],
                    "mid": "other-mid",
                },
            ]
        )
        plans = parse_plans(payload)
        self.assertEqual([(plan.qcid, plan.mid) for plan in plans], [("9001", MID), ("9002", "other-mid")])
        self.assertEqual(plans[1].rooms[0].room_id, "3")

    def test_plan_mid_falls_back_to_the_group_mid(self) -> None:
        payload = reply([{"array": [plan_object(mid=None)], "mid": MID}])
        plans = parse_plans(payload)
        self.assertEqual(plans[0].mid, MID)

    def test_empty_data(self) -> None:
        self.assertEqual(parse_plans(reply([])), ())
        self.assertEqual(parse_plans({"ret": "ok"}), ())


class TriggerAndTimezoneParserTests(unittest.TestCase):
    def test_trigger(self) -> None:
        self.assertEqual(parse_trigger(reply({"robotState": {"trigger": "schedule"}})), "schedule")
        self.assertEqual(parse_trigger(reply({"robotState": {"trigger": "app"}})), "app")
        self.assertIsNone(parse_trigger(reply({"paused": 0})))
        self.assertIsNone(parse_trigger({"ret": "ok"}))

    def test_timezone(self) -> None:
        self.assertEqual(
            parse_timezone(reply({"code": "Europe/Berlin", "isReset": 0, "tzm": 60})),
            "Europe/Berlin",
        )
        self.assertIsNone(parse_timezone(reply({})))
        self.assertIsNone(parse_timezone({"ret": "ok"}))


class RunStatsParserTests(unittest.TestCase):
    def test_last_run_identity_and_values(self) -> None:
        from server.brands.ecovacs.automation import parse_run_stats

        stats = parse_run_stats(
            reply(
                {
                    "area": 47,
                    "time": 4380,
                    "cid": "474902523",
                    "start": "1793694743",
                    "type": "",
                }
            )
        )
        self.assertEqual(
            stats,
            RunStats(area=47.0, time_s=4380, start=1793694743.0, clean_id="474902523"),
        )

    def test_missing_or_zero_identity_degrades(self) -> None:
        from server.brands.ecovacs.automation import parse_run_stats

        no_run = parse_run_stats(reply({"area": 0, "time": 0, "cid": "0", "start": ""}))
        self.assertIsNotNone(no_run)
        assert no_run is not None
        self.assertIsNone(no_run.start)
        self.assertIsNone(no_run.clean_id)
        self.assertIsNone(parse_run_stats({"ret": "ok"}))
        self.assertIsNone(parse_run_stats(reply({})))


class TraceParserTests(unittest.TestCase):
    def test_raw_records_are_converted_from_centimetres_to_millimetres(self) -> None:
        payload = trace_page([(3219, -1265, True), (3217, -1268, False)], start=0)
        page = parse_trace_page(payload)
        self.assertEqual([(point.x, point.y) for point in page["points"]], [(32190, -12650), (32170, -12680)])
        self.assertEqual([point.connected for point in page["points"]], [True, False])

    def test_pen_up_flag_becomes_connected_false(self) -> None:
        page = parse_trace_page(trace_page([(1, 2, False), (3, 4, True)]))
        self.assertEqual(page["points"][0].connected, False)
        self.assertEqual(page["points"][1].connected, True)

    def test_clean_id_and_zero_placeholder(self) -> None:
        page = parse_trace_page(trace_page([], clean_id="0", total=0))
        self.assertIsNone(page["clean_id"])
        page = parse_trace_page(trace_page([(1, 2, True)]))
        self.assertEqual(page["clean_id"], CLEAN_ID)
        self.assertEqual(page["mid"], MID)

    def test_empty_trace_is_valid(self) -> None:
        page = parse_trace_page(trace_page([], total=0))
        self.assertEqual(page["total_count"], 0)
        self.assertEqual(page["points"], ())

    def test_missing_data_raises(self) -> None:
        from server.brands.ecovacs.automation import AutomationDataError

        with self.assertRaises(AutomationDataError):
            parse_trace_page({"ret": "ok", "body": {"code": 0}})


# --------------------------------------------------------------------------------------
# driver reads: the RCPs and their bodies
# --------------------------------------------------------------------------------------
class AutomationReadTests(DriverScenario):
    def test_read_automation_sends_only_get_rcps_and_parses_everything(self) -> None:
        link = FakeRobotLink()
        link.responses = {
            "getSched_V2": reply([schedule_entry(), schedule_entry(sid="s2", enable=0, repeat="0000001", plan_qcid="9002", plan_name="Sim Deep")]),
            "getQuickCommand": reply(
                [
                    {
                        "array": [
                            plan_object(),
                            plan_object(qcid="9002", name="Sim Deep", content="1,3,,1,0,25,3,0,0"),
                        ],
                        "mid": MID,
                    }
                ]
            ),
            "getTimeZone": reply({"code": "Europe/Berlin", "isReset": 0, "tzm": 60}),
        }

        async def scenario(driver: EcovacsDriver, active_link: FakeRobotLink) -> None:
            snapshot = await driver.read_automation()
            self.assertEqual([schedule.sid for schedule in snapshot.schedules], ["s1", "s2"])
            self.assertEqual([plan.qcid for plan in snapshot.plans], ["9001", "9002"])
            self.assertEqual(snapshot.timezone, "Europe/Berlin")
            # Every read is a get* RCP; nothing state-changing, no typed event reads.
            self.assertEqual(
                active_link.sent,
                [
                    ("getSched_V2", {"type": 1}),
                    ("getQuickCommand", {"type": "1"}),
                    ("getTimeZone", None),
                ],
            )
            self.assertEqual(active_link.sent_typed, [])
            for rcp, _ in active_link.sent:
                self.assertTrue(rcp.startswith("get"), rcp)

        self.run_started(scenario, link=link)

    def test_read_automation_tolerates_a_firmware_without_a_timezone(self) -> None:
        link = FakeRobotLink()
        link.responses = {
            "getSched_V2": reply([]),
            "getQuickCommand": reply([]),
        }
        link.errors = {"getTimeZone": RuntimeError("no reply")}

        async def scenario(driver: EcovacsDriver, active_link: FakeRobotLink) -> None:
            snapshot = await driver.read_automation()
            self.assertIsNone(snapshot.timezone)
            self.assertEqual(snapshot.plans, ())
            self.assertEqual(snapshot.schedules, ())

        self.run_started(scenario, link=link)

    def test_legacy_profile_refuses_the_read_before_sending(self) -> None:
        link = FakeRobotLink()

        async def scenario(driver: EcovacsDriver, active_link: FakeRobotLink) -> None:
            with self.assertRaises(UnsupportedCommand):
                await driver.read_automation()
            with self.assertRaises(UnsupportedCommand):
                await driver.read_mission()
            self.assertEqual(active_link.sent, [])
            self.assertEqual(active_link.sent_typed, [])

        self.run_started(scenario, link=link, profile="legacy")

    def test_firmware_error_code_is_a_robot_command_error(self) -> None:
        link = FakeRobotLink()
        link.responses = {"getSched_V2": reply(None, code=20003, msg="rcp not support")}

        async def scenario(driver: EcovacsDriver, active_link: FakeRobotLink) -> None:
            with self.assertRaises(RobotCommandError):
                await driver.read_automation()

        self.run_started(scenario, link=link)


class MissionReadTests(DriverScenario):
    def test_read_mission_reads_trigger_raw_and_pages_the_whole_trace(self) -> None:
        raw = _raw_points(250)
        link = FakeRobotLink()
        link.responses = {
            "getWorkState": reply(
                {"robotState": {"state": "cleaning", "trigger": "schedule"}}
            ),
            "getMapTrace": lambda body: trace_page(
                raw[(body or {}).get("traceStart", 0) : (body or {}).get("traceStart", 0) + 200],
                start=(body or {}).get("traceStart", 0),
                total=len(raw),
            ),
        }

        async def scenario(driver: EcovacsDriver, active_link: FakeRobotLink) -> None:
            readout = await driver.read_mission()
            self.assertEqual(readout.trigger, "schedule")
            assert readout.trace is not None
            self.assertEqual(readout.trace.clean_id, CLEAN_ID)
            self.assertEqual(readout.trace.total_count, 250)
            self.assertEqual(len(readout.trace.points), 250)
            # Canonical mm, no events published from the read.
            self.assertEqual(readout.trace.points[0].x, raw[0][0] * 10)
            self.assertEqual(
                [body for rcp, body in active_link.sent if rcp == "getMapTrace"],
                [{"pointCount": 200, "traceStart": 0}, {"pointCount": 200, "traceStart": 200}],
            )
            self.assertIn(("getWorkState", None), active_link.sent)
            self.assertIn(("getStats", None), active_link.sent)
            self.assertEqual(active_link.sent_typed, [])

        self.run_started(scenario, link=link)

    def test_incremental_read_only_fetches_the_new_pages(self) -> None:
        raw = _raw_points(300)
        previous = CleanTrace(
            mid=MID,
            clean_id=CLEAN_ID,
            trace_id="tid-1",
            total_count=200,
            points=tuple(TracePoint(x=index * 10, y=2000) for index in range(100, 200)),
        )
        link = FakeRobotLink()
        link.responses = {
            "getWorkState": reply({"robotState": {"trigger": "app"}}),
            "getMapTrace": lambda body: trace_page(
                raw[(body or {}).get("traceStart", 0) : (body or {}).get("traceStart", 0) + 200],
                start=(body or {}).get("traceStart", 0),
                total=len(raw),
            ),
        }

        async def scenario(driver: EcovacsDriver, active_link: FakeRobotLink) -> None:
            readout = await driver.read_mission(previous)
            assert readout.trace is not None
            self.assertEqual(len(readout.trace.points), 300)
            self.assertEqual(readout.trace.total_count, 300)
            # No duplicate points across the merge boundary (previous 200 + new 100).
            xs = [point.x for point in readout.trace.points]
            self.assertEqual(len(set(xs)), 300)
            # Page 1 is always read to learn clean_id/total, then only the appended page.
            self.assertEqual(
                [body for rcp, body in active_link.sent if rcp == "getMapTrace"],
                [{"pointCount": 200, "traceStart": 0}, {"pointCount": 200, "traceStart": 200}],
            )

        self.run_started(scenario, link=link)

    def test_unchanged_total_costs_one_page(self) -> None:
        raw = _raw_points(200)
        previous = CleanTrace(
            mid=MID,
            clean_id=CLEAN_ID,
            trace_id="tid-1",
            total_count=200,
            points=tuple(TracePoint(x=index * 10, y=2000) for index in range(100, 300)),
        )
        link = FakeRobotLink()
        link.responses = {
            "getWorkState": reply({"robotState": {"trigger": "app"}}),
            "getMapTrace": lambda body: trace_page(
                raw[(body or {}).get("traceStart", 0) : (body or {}).get("traceStart", 0) + 200],
                start=(body or {}).get("traceStart", 0),
                total=len(raw),
            ),
        }

        async def scenario(driver: EcovacsDriver, active_link: FakeRobotLink) -> None:
            readout = await driver.read_mission(previous)
            assert readout.trace is not None
            self.assertEqual(readout.trace.total_count, 200)
            self.assertEqual(len(readout.trace.points), 200)
            self.assertEqual(
                [body for rcp, body in active_link.sent if rcp == "getMapTrace"],
                [{"pointCount": 200, "traceStart": 0}],
            )

        self.run_started(scenario, link=link)

    def test_changed_clean_id_forces_a_full_read(self) -> None:
        previous = CleanTrace(
            mid=MID,
            clean_id="old-clean",
            total_count=200,
            points=tuple(TracePoint(x=1, y=2) for _ in range(200)),
        )
        raw = _raw_points(50)
        link = FakeRobotLink()
        link.responses = {
            "getWorkState": reply({"robotState": {"trigger": "app"}}),
            "getMapTrace": lambda body: trace_page(
                raw[(body or {}).get("traceStart", 0) : (body or {}).get("traceStart", 0) + 200],
                start=(body or {}).get("traceStart", 0),
                total=len(raw),
            ),
        }

        async def scenario(driver: EcovacsDriver, active_link: FakeRobotLink) -> None:
            readout = await driver.read_mission(previous)
            assert readout.trace is not None
            self.assertEqual(readout.trace.clean_id, CLEAN_ID)
            self.assertEqual(len(readout.trace.points), 50)
            self.assertEqual(
                [body for rcp, body in active_link.sent if rcp == "getMapTrace"],
                [{"pointCount": 200, "traceStart": 0}],
            )

        self.run_started(scenario, link=link)

    def test_trace_growing_during_pagination_updates_the_total(self) -> None:
        # Page 1 says 250 points; while paging, the robot reports 300 on the next page.
        raw = _raw_points(300)
        link = FakeRobotLink()

        def page(body: dict) -> dict:
            start = int((body or {}).get("traceStart", 0))
            reported_total = 250 if start == 0 else 300
            return trace_page(raw[start : start + 200], start=start, total=reported_total)

        link.responses = {
            "getWorkState": reply({"robotState": {"trigger": "app"}}),
            "getMapTrace": page,
        }

        async def scenario(driver: EcovacsDriver, active_link: FakeRobotLink) -> None:
            readout = await driver.read_mission()
            assert readout.trace is not None
            self.assertEqual(readout.trace.total_count, 300)
            self.assertEqual(len(readout.trace.points), 300)
            # The page that grew mid-read contributes its own tail; no duplication.
            xs = [point.x for point in readout.trace.points]
            self.assertEqual(len(set(xs)), 300)

        self.run_started(scenario, link=link)

    def test_read_mission_returns_the_last_run_stats_identity(self) -> None:
        link = FakeRobotLink()
        link.responses = {
            "getWorkState": reply(
                {"robotState": {"state": "idle", "trigger": "schedule"}}
            ),
            "getStats": reply(
                {
                    "area": 47,
                    "time": 4380,
                    "cid": "474902523",
                    "start": "1793694743",
                    "type": "",
                }
            ),
            "getMapTrace": trace_page([], total=0, clean_id=None),
        }

        async def scenario(driver: EcovacsDriver, active_link: FakeRobotLink) -> None:
            readout = await driver.read_mission()
            self.assertEqual(readout.trigger, "schedule")
            self.assertEqual(
                readout.stats,
                RunStats(area=47.0, time_s=4380, start=1793694743.0, clean_id="474902523"),
            )
            # The extra read is still a read-only get* RCP; no typed/event read either.
            self.assertIn(("getStats", None), active_link.sent)
            self.assertTrue(all(rcp.startswith("get") for rcp, _ in active_link.sent))
            self.assertEqual(active_link.sent_typed, [])

        self.run_started(scenario, link=link)

    def test_a_failing_get_stats_does_not_hide_the_mission(self) -> None:
        link = FakeRobotLink()
        link.responses = {
            "getWorkState": reply({"robotState": {"trigger": "app"}}),
            "getMapTrace": trace_page([], total=0, clean_id=None),
        }
        link.errors = {"getStats": RuntimeError("no reply")}

        async def scenario(driver: EcovacsDriver, active_link: FakeRobotLink) -> None:
            readout = await driver.read_mission()
            self.assertEqual(readout.trigger, "app")
            self.assertIsNone(readout.stats)
            assert readout.trace is not None
            self.assertEqual(readout.trace.total_count, 0)

        self.run_started(scenario, link=link)

    def test_empty_trace_is_a_valid_answer(self) -> None:
        link = FakeRobotLink()
        link.responses = {
            "getWorkState": reply({"robotState": {"trigger": "app"}}),
            "getMapTrace": trace_page([], total=0, clean_id=None),
        }

        async def scenario(driver: EcovacsDriver, active_link: FakeRobotLink) -> None:
            readout = await driver.read_mission()
            self.assertEqual(readout.trigger, "app")
            assert readout.trace is not None
            self.assertEqual(readout.trace.total_count, 0)
            self.assertIsNone(readout.trace.clean_id)
            self.assertEqual(readout.trace.points, ())

        self.run_started(scenario, link=link)


if __name__ == "__main__":
    unittest.main()
