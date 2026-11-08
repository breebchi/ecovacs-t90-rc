"""Hub integration tests for the read-only M6 automation + mission wiring.

Uses the brand-neutral `FakeDriver` from `tests/support.py`, so no robot/network is involved:
the hub must read automation once on connect, poll the mission readout, cache the trace for
`/api/trace`, wake both read loops on a transition into cleaning, surface failures as strings
and cancel the poll tasks on close — without ever sending a command.
"""

from __future__ import annotations

import asyncio
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from server.brands.ecovacs import simmaps  # noqa: E402
from server.brands.ecovacs.config import EcovacsSettings  # noqa: E402
from server.brands.ecovacs.driver import EcovacsDriver  # noqa: E402
from server.config import Settings  # noqa: E402
from server.hub import RobotHub  # noqa: E402
from server.robot import (  # noqa: E402
    AutomationCapabilities,
    AutomationSnapshot,
    CleanPlan,
    CleanTrace,
    MissionReadout,
    PlanRoom,
    RobotCapabilities,
    RunStats,
    Schedule,
    StateEvent,
    StatsEvent,
    TracePoint,
)
from support import FakeDriver, FakeMapProvider, FakeRobotLink, wait_until  # noqa: E402

MID = "fake-map"
DAY_EVERY_DAY = (True,) * 7


def _capabilities(*, automation: bool = True, trace: bool = True) -> RobotCapabilities:
    return replace(FakeDriver().capabilities,
        automation=AutomationCapabilities(
            schedules=automation, plans=automation, trace=trace
        )
    )


def _trace(*, clean_id: str = "clean-1", points: int = 70, total: int | None = None) -> CleanTrace:
    """A trace that dwells in the synthetic scene's room 1 (points at 2000,3000 mm)."""
    pts = tuple(TracePoint(x=1500 + (index % 50), y=2500) for index in range(points))
    return CleanTrace(
        mid=MID,
        clean_id=clean_id,
        trace_id="t1",
        total_count=total if total is not None else points,
        points=pts,
    )


def _two_room_trace(*, clean_id: str = "c-live", per_room: int = 70) -> CleanTrace:
    """A trace that dwells in scene room 1 (2000,3000 mm) then room 2 (5800,3000 mm)."""
    points: list[TracePoint] = []
    for centre_x in (1500, 5000):
        points.extend(
            TracePoint(x=centre_x + (index % 50), y=2500)
            for index in range(per_room)
        )
    return CleanTrace(
        mid=MID,
        clean_id=clean_id,
        trace_id="t1",
        total_count=len(points),
        points=tuple(points),
    )


def _automation() -> AutomationSnapshot:
    return AutomationSnapshot(
        plans=(
            CleanPlan(
                qcid="p1",
                name="Fake plan",
                mid=MID,
                rooms=(PlanRoom(room_id="1", count=1), PlanRoom(room_id="2", count=1)),
            ),
        ),
        schedules=(
            Schedule(
                sid="s1",
                hour=9,
                minute=30,
                weekdays=DAY_EVERY_DAY,
                plan_qcid="p1",
                plan_name="Fake plan",
            ),
        ),
        timezone="UTC",
    )


class M6HubTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def make(
        self, *, capabilities: RobotCapabilities | None = None, driver: FakeDriver | None = None
    ) -> tuple[RobotHub, FakeDriver]:
        settings = Settings(simulate=False, map_cache_dir=Path(self.tmp.name))
        if driver is None:
            driver = FakeDriver(
                capabilities=capabilities if capabilities is not None else _capabilities(),
                map_provider=FakeMapProvider(),
            )
            driver.automation = _automation()
            driver.mission = MissionReadout(trigger="app", trace=_trace())
        return RobotHub(settings, driver=driver), driver


class StateKeysTests(M6HubTestCase):
    def test_state_keys_exist_before_start(self) -> None:
        hub, _ = self.make()
        state = hub.state
        self.assertIn("automation", state)
        self.assertIn("mission", state)
        self.assertEqual(
            state["automation"],
            {
                "plans": [],
                "schedules": [],
                "timezone": None,
                "fetched": None,
                "error": None,
            },
        )
        mission = state["mission"]
        self.assertFalse(mission["active"])
        self.assertIsNone(mission["plan"])
        self.assertIsNone(mission["clean_id"])
        self.assertEqual(mission["samples"], [])

    def test_capabilities_publish_automation(self) -> None:
        hub, _ = self.make()

        async def scenario() -> None:
            await hub.start()
            try:
                self.assertEqual(
                    hub.state["capabilities"]["automation"],
                    {"schedules": True, "plans": True, "trace": True},
                )
            finally:
                await hub.close()

        asyncio.run(scenario())

    def test_disconnected_trace_payload_is_503(self) -> None:
        hub, _ = self.make()
        payload, status = asyncio.run(hub.trace_payload())
        self.assertEqual(status, 503)
        self.assertEqual(payload["points"], [])
        self.assertIn("not connected", payload["error"])


class StartupReadsTests(M6HubTestCase):
    def test_startup_reads_automation_and_mission_and_sends_no_command(self) -> None:
        hub, driver = self.make()

        async def scenario() -> None:
            await hub.start()
            try:
                self.assertTrue(driver.started)
                self.assertEqual(driver.commands, [], "monitoring sent a command")
                self.assertIn("read_automation", driver.reads)
                self.assertIn("read_mission", driver.reads)
                self.assertTrue(set(driver.reads) <= {"read_automation", "read_mission", "refresh_state"})
                state = hub.state
                automation = state["automation"]
                self.assertEqual(automation["error"], None)
                self.assertIsNotNone(automation["fetched"])
                self.assertEqual([plan["qcid"] for plan in automation["plans"]], ["p1"])
                self.assertEqual(
                    [room["name"] for room in automation["plans"][0]["rooms"]],
                    ["Room one", "Room two"],
                )
                self.assertEqual(automation["schedules"][0]["sid"], "s1")
                self.assertEqual(automation["schedules"][0]["plan_qcid"], "p1")
                self.assertIsNotNone(automation["schedules"][0]["next_run"])
                # A trace with a clean id is last-run evidence even with no cleaning
                # transition (a restart while docked), so the summary is adopted.
                self.assertFalse(state["mission"]["active"])
                self.assertEqual(state["mission"]["clean_id"], "clean-1")
                self.assertEqual(state["mission"]["trace"]["clean_id"], "clean-1")
                payload, status = await hub.trace_payload()
                self.assertEqual(status, 200)
                self.assertEqual(payload["clean_id"], "clean-1")
                self.assertEqual(payload["total"], 70)
            finally:
                await hub.close()

        asyncio.run(scenario())

    def test_trace_payload_is_served_from_the_hub_cache(self) -> None:
        hub, driver = self.make()

        async def scenario() -> None:
            await hub.start()
            try:
                reads_before = driver.mission_reads
                payload, status = await hub.trace_payload()
                self.assertEqual(status, 200)
                self.assertEqual(payload["clean_id"], "clean-1")
                self.assertEqual(payload["mid"], MID)
                self.assertEqual(payload["total"], 70)
                self.assertEqual(payload["total"], len(payload["points"]))
                self.assertEqual(payload["points"][0], [1500, 2500, 1])
                self.assertEqual(driver.mission_reads, reads_before)  # cache-only
                self.assertIsNone(payload["error"])
            finally:
                await hub.close()

        asyncio.run(scenario())

    def test_refresh_forces_a_full_read(self) -> None:
        hub, driver = self.make()

        async def scenario() -> None:
            await hub.start()
            try:
                driver.mission = MissionReadout(trigger="app", trace=_trace(clean_id="clean-2", points=80))
                cached, _ = await hub.trace_payload()
                self.assertEqual(cached["clean_id"], "clean-1")  # still the public cache
                refreshed, status = await hub.trace_payload(refresh=True)
                self.assertEqual(status, 200)
                self.assertEqual(refreshed["clean_id"], "clean-2")
                self.assertEqual(refreshed["total"], 80)
                self.assertIsNone(
                    driver.mission_previous_traces[-1],
                    "refresh=1 must be a full re-read",
                )
            finally:
                await hub.close()

        asyncio.run(scenario())

    def test_poll_after_a_read_passes_the_cached_trace(self) -> None:
        hub, driver = self.make()

        async def scenario() -> None:
            await hub.start()
            try:
                cached = hub._trace  # noqa: SLF001 - the cache is the point of the test
                self.assertIsNotNone(cached)
                await hub._refresh_mission()  # noqa: SLF001
                self.assertIs(driver.mission_previous_traces[-1], cached)
            finally:
                await hub.close()

        asyncio.run(scenario())


class UnsupportedTests(M6HubTestCase):
    def test_profile_without_automation_never_reads_and_says_so(self) -> None:
        hub, driver = self.make(capabilities=RobotCapabilities(), driver=None)

        async def scenario() -> None:
            await hub.start()
            try:
                self.assertEqual(driver.reads, [])
                state = hub.state
                self.assertEqual(state["automation"]["plans"], [])
                self.assertEqual(state["automation"]["error"], "not supported by this robot")
                self.assertEqual(state["mission"]["error"], "not supported by this robot")
                payload, status = await hub.trace_payload()
                self.assertEqual(status, 409)
                self.assertEqual(payload["points"], [])
            finally:
                await hub.close()

        asyncio.run(scenario())

    def test_trace_only_capability_still_polls_the_mission(self) -> None:
        capabilities = _capabilities(automation=False, trace=True)
        driver = FakeDriver(capabilities=capabilities, map_provider=FakeMapProvider())
        driver.mission = MissionReadout(trigger="app", trace=_trace())
        hub, driver = self.make(driver=driver)

        async def scenario() -> None:
            await hub.start()
            try:
                self.assertIn("read_mission", driver.reads)
                self.assertNotIn("read_automation", driver.reads)
                self.assertEqual(hub.state["automation"]["error"], "not supported by this robot")
                self.assertIsNotNone(hub._trace)  # noqa: SLF001 - cached for /api/trace
                payload, status = await hub.trace_payload()
                self.assertEqual(status, 200)
                self.assertEqual(payload["clean_id"], "clean-1")
            finally:
                await hub.close()

        asyncio.run(scenario())


class LastRunAdoptionTests(M6HubTestCase):
    """A hub that starts while the robot is idle adopts the finished run (live restart)."""

    RUN_START = 1_800_000_000.0

    def _make_live_like(self) -> tuple[RobotHub, FakeDriver, int, int]:
        occurrence = datetime.fromtimestamp(
            self.RUN_START - 143, tz=timezone.utc  # 09:32:23 vs a 09:30 schedule
        )
        driver = FakeDriver(
            capabilities=_capabilities(), map_provider=FakeMapProvider()
        )
        driver.automation = AutomationSnapshot(
            plans=(
                CleanPlan(
                    qcid="p1",
                    name="Fake plan",
                    mid=MID,
                    rooms=(PlanRoom(room_id="1"), PlanRoom(room_id="2")),
                ),
            ),
            schedules=(
                Schedule(
                    sid="s1",
                    hour=occurrence.hour,
                    minute=occurrence.minute,
                    weekdays=DAY_EVERY_DAY,
                    plan_qcid="p1",
                    plan_name="Fake plan",
                ),
            ),
            timezone="UTC",
        )
        driver.mission = MissionReadout()  # nothing read yet
        hub, driver = self.make(driver=driver)
        return hub, driver, occurrence.hour, occurrence.minute

    def test_docked_connect_populates_the_last_run_mission(self) -> None:
        hub, driver, _, _ = self._make_live_like()

        async def scenario() -> None:
            await hub.start()
            try:
                await driver.publish(StateEvent("docked"))
                await driver.publish(StatsEvent(area=47, time_s=4380, type=""))
                driver.mission = MissionReadout(
                    trigger="schedule",
                    trace=_two_room_trace(),
                    stats=RunStats(
                        area=47,
                        time_s=4380,
                        start=self.RUN_START,
                        clean_id="c-live",
                    ),
                )
                await hub._refresh_mission()  # noqa: SLF001 - the first mission poll
                mission = hub.state["mission"]
                self.assertFalse(mission["active"])
                self.assertEqual(mission["phase"], "docked")
                self.assertEqual(mission["clean_id"], "c-live")
                self.assertEqual(mission["started"], self.RUN_START)
                self.assertEqual(mission["trigger"], "schedule")
                self.assertEqual(
                    mission["attribution"],
                    {"kind": "schedule", "sid": "s1", "confidence": "exact"},
                )
                self.assertEqual(mission["plan"]["qcid"], "p1")
                self.assertEqual(mission["executed_rooms"], ["1", "2"])
                self.assertEqual(
                    mission["progress"],
                    {"rooms_total": 2, "rooms_done": 2, "fraction": 1.0},
                )
                self.assertEqual(mission["stats"], {"area": 47, "time_s": 4380})
                self.assertGreaterEqual(len(mission["samples"]), 1)
                self.assertEqual(mission["trace"]["clean_id"], "c-live")
                self.assertEqual(mission["trace"]["total"], 140)
                self.assertIsNone(mission["error"])
                # /api/trace is served from the same read.
                payload, status = await hub.trace_payload()
                self.assertEqual(status, 200)
                self.assertEqual(payload["clean_id"], "c-live")
                self.assertEqual(payload["total"], 140)
            finally:
                await hub.close()

        asyncio.run(scenario())

    def test_a_later_clean_after_adoption_starts_a_new_session(self) -> None:
        hub, driver, _, _ = self._make_live_like()
        new_start = self.RUN_START + 3600

        async def scenario() -> None:
            await hub.start()
            try:
                await driver.publish(StateEvent("docked"))
                await driver.publish(StatsEvent(area=47, time_s=4380, type=""))
                driver.mission = MissionReadout(
                    trigger="schedule",
                    trace=_two_room_trace(),
                    stats=RunStats(
                        area=47, time_s=4380, start=self.RUN_START, clean_id="c-live"
                    ),
                )
                await hub._refresh_mission()  # noqa: SLF001
                self.assertEqual(hub.state["mission"]["clean_id"], "c-live")
                # A new clean starts (exactly the normal live transition).
                await driver.publish(StateEvent("cleaning"))
                driver.mission = MissionReadout(
                    trigger="app",
                    trace=_two_room_trace(clean_id="c-new", per_room=70),
                    stats=RunStats(
                        area=1, time_s=60, start=new_start, clean_id="c-new"
                    ),
                )
                await hub._refresh_mission()  # noqa: SLF001
                running = hub.state["mission"]
                self.assertTrue(running["active"])
                self.assertEqual(running["clean_id"], "c-new")
                self.assertEqual(running["started"], new_start)
                # The new run finishes: its summary is kept with all visited rooms done.
                await driver.publish(StateEvent("docked"))
                await driver.publish(StatsEvent(area=5, time_s=600, type="auto"))
                driver.mission = MissionReadout(
                    trigger="app",
                    trace=_two_room_trace(clean_id="c-new"),
                    stats=RunStats(
                        area=5, time_s=600, start=new_start, clean_id="c-new"
                    ),
                )
                await hub._refresh_mission()  # noqa: SLF001
                summary = hub.state["mission"]
                self.assertFalse(summary["active"])
                self.assertEqual(summary["clean_id"], "c-new")
                self.assertEqual(summary["executed_rooms"], ["1", "2"])
                self.assertEqual(summary["progress"]["rooms_done"], 2)
                self.assertEqual(summary["stats"], {"area": 5, "time_s": 600})
                self.assertGreaterEqual(len(summary["samples"]), 1)
            finally:
                await hub.close()

        asyncio.run(scenario())


class LiveDockedRestartTests(M6HubTestCase):
    """The exact live defect: connect while docked, last run still in getStats/getMapTrace.

    Drives the real production path (EcovacsDriver parsers over a recording RobotLink, the
    generic MapService and the hub), so the wire replies are decoded exactly like the live
    gateway and `/api/state.mission` must not stay empty.
    """

    def test_connect_while_docked_adopts_the_last_run(self) -> None:
        settings = Settings(simulate=True, map_cache_dir=Path(self.tmp.name))
        ecovacs = EcovacsSettings(
            email="me@example.com",
            password="secret",
            country="DE",
            device=None,
            force_class="twunby",
            profile="",
            client_id_file=Path("/tmp/ecovacs-m6-hub-test-id"),
            turn_rate_deg_s=51.4,
        )
        # The measured last run: start 09:32:23 local on the Mon-Fri 09:30 schedule.
        last_run = simmaps.trace_path((simmaps.SIM_START), list(simmaps.SIM_PLAN_DAILY_ROOMS))
        link = FakeRobotLink(
            simulated=True,
            device_class="twunby",
            device_info={
                "did": "did-1",
                "name": "Simulated robot",
                "class": "twunby",
                "model": "SIMULATED",
                "ui_logic": "pascal_ww_h_pascalh5",
                "profile_supported": True,
            },
        )
        link.typed_responses = {
            "getCachedMapInfo": simmaps.cached_map_info_reply(),
            "getMapInfo_V2": simmaps.map_info_reply(),
            "getMapSet_V2": lambda body: simmaps.map_set_reply(
                str((body or {}).get("type", "ar"))
            ),
        }
        link.responses = {
            "getSched_V2": simmaps.sched_reply(),
            "getQuickCommand": simmaps.quick_command_reply(),
            "getTimeZone": simmaps.timezone_reply(),
            "getWorkState": simmaps.work_state_reply("schedule", "idle", "idle"),
            "getStats": simmaps.run_stats_reply(
                area=47,
                time_s=4380,
                start=1793694743.0,  # 2026-11-03 09:32:23 Europe/Berlin
                clean_id="474902523",
                clean_type="",
            ),
            "getMapTrace": lambda body: simmaps.trace_reply(
                clean_id="474902523",
                trace_id="trace-live",
                points=last_run,
                start=int((body or {}).get("traceStart", 0)),
                page_size=int((body or {}).get("pointCount", 200)),
            ),
        }
        driver = EcovacsDriver(settings, ecovacs, link=link)
        hub = RobotHub(settings, driver=driver)

        async def scenario() -> None:
            await hub.start()
            try:
                self.assertTrue(
                    await wait_until(
                        lambda: hub.state["mission"]["clean_id"] == "474902523",
                        timeout=2.0,
                    ),
                    f"mission was not adopted: {hub.state['mission']}",
                )
                mission = hub.state["mission"]
                self.assertFalse(mission["active"])
                self.assertEqual(mission["phase"], "unknown")  # no events from the fake link
                self.assertEqual(mission["started"], 1793694743.0)
                self.assertEqual(mission["trigger"], "schedule")
                self.assertEqual(
                    mission["attribution"],
                    {"kind": "schedule", "sid": "sim-1", "confidence": "exact"},
                )
                self.assertEqual(mission["plan"]["qcid"], "9001")
                self.assertEqual(mission["executed_rooms"], ["1", "2", "3"])
                self.assertEqual(
                    mission["progress"],
                    {"rooms_total": 3, "rooms_done": 3, "fraction": 1.0},
                )
                self.assertEqual(mission["stats"], {"area": 47, "time_s": 4380})
                self.assertEqual(len(mission["samples"]), 1)
                self.assertEqual(mission["trace"]["clean_id"], "474902523")
                self.assertEqual(mission["trace"]["total"], len(last_run))
                payload, status = await hub.trace_payload()
                self.assertEqual(status, 200)
                self.assertEqual(payload["clean_id"], "474902523")
                self.assertEqual(payload["total"], len(last_run))
                self.assertEqual(len(payload["points"]), len(last_run))
                # Read-only start-up: every RCP that reached the link is a get* read.
                reads = [rcp for rcp, _ in link.sent] + [
                    rcp for rcp, _ in link.sent_typed
                ]
                self.assertTrue(all(rcp.startswith("get") for rcp in reads))
                self.assertIn("getStats", reads)
            finally:
                await hub.close()

        asyncio.run(scenario())


class WakeAndFailureTests(M6HubTestCase):
    def test_cleaning_transition_wakes_the_mission_read(self) -> None:
        hub, driver = self.make()

        async def scenario() -> None:
            await hub.start()
            try:
                reads_before = driver.mission_reads
                await driver.publish(StateEvent("cleaning"))
                self.assertTrue(
                    await wait_until(lambda: driver.mission_reads > reads_before, timeout=1.0),
                    "the cleaning transition did not wake the mission read",
                )
                self.assertTrue(hub.state["mission"]["active"])
                self.assertEqual(hub.state["mission"]["phase"], "cleaning")
            finally:
                await hub.close()

        asyncio.run(scenario())

    def test_cleaning_transition_refreshes_stale_automation_once(self) -> None:
        hub, driver = self.make()

        async def scenario() -> None:
            await hub.start()
            try:
                hub._automation_fetched = time.time() - 20.0  # noqa: SLF001 - stale snapshot
                reads_before = driver.automation_reads
                await driver.publish(StateEvent("cleaning"))
                self.assertTrue(
                    await wait_until(
                        lambda: driver.automation_reads > reads_before, timeout=1.0
                    ),
                    "a stale automation snapshot was not refreshed on the clean transition",
                )
            finally:
                await hub.close()

        asyncio.run(scenario())

    def test_recent_automation_is_not_refreshed_on_a_clean_transition(self) -> None:
        hub, driver = self.make()

        async def scenario() -> None:
            await hub.start()
            try:
                reads_before = driver.automation_reads
                await driver.publish(StateEvent("cleaning"))
                await asyncio.sleep(0.2)
                self.assertEqual(driver.automation_reads, reads_before)
            finally:
                await hub.close()

        asyncio.run(scenario())

    def test_failed_mission_read_is_surfaced_not_raised(self) -> None:
        hub, driver = self.make()

        async def scenario() -> None:
            await hub.start()
            try:
                driver.fail_methods.add("read_mission")
                await hub._refresh_mission()  # noqa: SLF001
                state = hub.state
                self.assertTrue(state["connected"])
                self.assertIn("mission read failed", state["mission"]["error"])
                # The cached trace survives a failed read.
                self.assertIsNotNone(hub._trace)  # noqa: SLF001
                self.assertEqual(hub._trace.clean_id, "clean-1")  # noqa: SLF001
                payload, status = await hub.trace_payload()
                self.assertEqual(status, 200)
                self.assertIn("mission read failed", payload["error"])
            finally:
                driver.fail_methods.discard("read_mission")
                await hub.close()

        asyncio.run(scenario())

    def test_failed_automation_read_is_surfaced_not_raised(self) -> None:
        hub, driver = self.make()

        async def scenario() -> None:
            await hub.start()
            try:
                driver.fail_methods.add("read_automation")
                self.assertFalse(await hub._refresh_automation())  # noqa: SLF001
                self.assertIn("automation read failed", hub.state["automation"]["error"])
                driver.fail_methods.discard("read_automation")
                self.assertTrue(await hub._refresh_automation())  # noqa: SLF001
                self.assertIsNone(hub.state["automation"]["error"])
            finally:
                await hub.close()

        asyncio.run(scenario())


class ShutdownTests(M6HubTestCase):
    def test_close_cancels_the_poll_tasks_and_resets_the_caches(self) -> None:
        hub, driver = self.make()

        async def scenario() -> None:
            await hub.start()
            self.assertIsNotNone(hub._automation_task)  # noqa: SLF001
            self.assertIsNotNone(hub._mission_task)  # noqa: SLF001
            await hub.close()
            self.assertIsNone(hub._automation_task)  # noqa: SLF001
            self.assertIsNone(hub._mission_task)  # noqa: SLF001
            self.assertTrue(driver.stopped)
            self.assertEqual(driver.commands, [])
            self.assertIsNone(hub._trace)  # noqa: SLF001
            mission = hub.state["mission"]
            self.assertFalse(mission["active"])
            self.assertIsNone(mission["clean_id"])

        asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()
