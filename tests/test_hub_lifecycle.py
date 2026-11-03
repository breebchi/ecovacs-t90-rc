"""The gateway must never command the robot without a user action.

Two regressions are pinned here, because a robot that moves when the gateway starts or stops
is the failure mode the owner actually hit:

* **startup is read-only** - connecting runs only the state/map queries the gateway needs
  plus, since M6, the read-only automation/mission reads (`getSched_V2`, `getQuickCommand`,
  `getTimeZone`, `getWorkState`, `getMapTrace`); no move/charge/clean/set_work_mode command
  reaches the driver;
* **shutdown is silent unless something is driving** - a stop is sent only when a manual
  pulse/turn sequence is still active; an idle or docked robot receives no command.

Most tests use the brand-neutral FakeDriver from tests/support.py; the wire-level test at the
end drives the real `EcovacsDriver` over a recording `FakeRobotLink` to prove every new RCP is
a `get*` read. No robot, account or network is involved.
"""

from __future__ import annotations

import asyncio
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from server.brands.ecovacs import simmaps  # noqa: E402
from server.brands.ecovacs.config import EcovacsSettings  # noqa: E402
from server.brands.ecovacs.driver import EcovacsDriver  # noqa: E402
from server.config import Settings  # noqa: E402
from server.hub import RobotHub  # noqa: E402
from support import FakeDriver, FakeMapProvider, FakeRobotLink, wait_until  # noqa: E402


class LifecycleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.settings = Settings(
            simulate=False, map_cache_dir=Path(self.tmp.name)
        )
        self.provider = FakeMapProvider()
        self.driver = FakeDriver(map_provider=self.provider)

    def _hub(self) -> RobotHub:
        return RobotHub(self.settings, driver=self.driver)

    def test_startup_is_read_only(self) -> None:
        async def scenario() -> None:
            hub = self._hub()
            await hub.start()
            try:
                # No command was sent to the robot: the map is read through the provider and
                # the M6 reads are read-only driver methods, never commands.
                self.assertEqual(
                    self.driver.method_names(),
                    [],
                    "startup commanded the robot",
                )
                # This profile has no automation capability, so start-up performs no read at
                # all and the state says why (instead of polling a 20003 RCP forever).
                self.assertEqual(self.driver.reads, [])
                self.assertEqual(
                    hub.state["automation"]["error"], "not supported by this robot"
                )
                self.assertEqual(self.provider.active_map_calls, 1)
                self.assertEqual(self.provider.load_scene_calls, 1)
                state = hub.state
                self.assertTrue(state["connected"])
                self.assertEqual(state["device"]["brand"], "fake")
                self.assertTrue(state["map"]["loaded"])
            finally:
                await hub.close()

        asyncio.run(scenario())

    def test_startup_reads_are_read_only_with_an_automation_capable_profile(self) -> None:
        from server.robot import AutomationCapabilities, RobotCapabilities

        capabilities = RobotCapabilities(
            automation=AutomationCapabilities(schedules=True, plans=True, trace=True)
        )
        driver = FakeDriver(
            capabilities=capabilities, map_provider=FakeMapProvider()
        )

        async def scenario() -> None:
            hub = RobotHub(self.settings, driver=driver)
            await hub.start()
            try:
                self.assertEqual(driver.commands, [], "startup commanded the robot")
                self.assertEqual(
                    set(driver.reads), {"read_automation", "read_mission"}
                )
                self.assertEqual(hub.state["automation"]["error"], None)
            finally:
                await hub.close()

        asyncio.run(scenario())

    def test_startup_map_failure_does_not_block_connecting(self) -> None:
        self.provider.fail_active_map = RuntimeError("map link down")

        async def scenario() -> None:
            hub = self._hub()
            await hub.start()
            try:
                state = hub.state
                self.assertTrue(state["connected"])
                self.assertFalse(state["map"]["loaded"])
                self.assertIn("map link down", state["map"]["error"])
            finally:
                await hub.close()

        asyncio.run(scenario())

    def test_idle_shutdown_sends_no_robot_command(self) -> None:
        async def scenario() -> None:
            hub = self._hub()
            await hub.start()
            self.driver.clear()
            await hub.close()
            self.assertEqual(
                self.driver.commands, [], "idle shutdown commanded the robot"
            )
            self.assertTrue(self.driver.stopped, "the link/driver must still be closed")
            self.assertFalse(hub.state["connected"])

        asyncio.run(scenario())

    def test_shutdown_with_a_running_manual_sequence_sends_stop(self) -> None:
        async def scenario() -> None:
            hub = self._hub()
            await hub.start()
            self.driver.clear()
            hub._set_driving("forward")  # noqa: SLF001 - the single-writer helper is the contract
            await hub.close()
            # The hub uses the driver's stop_motion() verb (wire RCP "move", body stop).
            self.assertEqual(
                [name for name, _, _ in self.driver.commands], ["stop_motion"]
            )
            self.assertEqual(self.driver.commands[0][1:], ((), {}))
            log = hub.state["log"]
            self.assertEqual(log[-1]["rcp"], "move")
            self.assertEqual(log[-1]["body"], {"act": "stop"})

        asyncio.run(scenario())


class StartupWireReadsTests(unittest.TestCase):
    """Wire-level proof: connecting plus the M6 monitor reads send `get*` RCPs only."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_every_startup_and_monitor_read_is_a_get_rcp(self) -> None:
        settings = Settings(simulate=True, map_cache_dir=Path(self.tmp.name))
        ecovacs = EcovacsSettings(
            email="me@example.com",
            password="secret",
            country="DE",
            device=None,
            force_class="twunby",
            profile="",
            client_id_file=Path("/tmp/ecovacs-lifecycle-test-id"),
            turn_rate_deg_s=51.4,
        )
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
            "getWorkState": simmaps.work_state_reply(),
            "getMapTrace": lambda body: simmaps.trace_reply(),
        }
        driver = EcovacsDriver(settings, ecovacs, link=link)
        hub = RobotHub(settings, driver=driver)

        async def scenario() -> None:
            await hub.start()
            try:
                self.assertTrue(
                    await wait_until(
                        lambda: any(
                            rcp == "getMapTrace" for rcp, _ in link.sent
                        ),
                        timeout=2.0,
                    ),
                    "the mission monitor never read the trace",
                )
                reads = [rcp for rcp, _ in link.sent] + [
                    rcp for rcp, _ in link.sent_typed
                ]
                self.assertTrue(reads, "no read reached the link")
                self.assertTrue(
                    all(rcp.startswith("get") for rcp in reads),
                    f"a non-get RCP reached the robot: {reads}",
                )
                for expected in (
                    "getCachedMapInfo",
                    "getMapInfo_V2",
                    "getMapSet_V2",
                    "getSched_V2",
                    "getQuickCommand",
                    "getTimeZone",
                    "getWorkState",
                    "getStats",
                    "getMapTrace",
                ):
                    self.assertIn(expected, reads)
                for forbidden in (
                    "move",
                    "charge",
                    "clean_V2",
                    "setWorkMode",
                    "stationAction",
                ):
                    self.assertNotIn(forbidden, reads)
                self.assertEqual(driver.capabilities.automation.as_dict(),
                                 {"schedules": True, "plans": True, "trace": True})
                # The initial automation read landed in state.
                self.assertEqual(hub.state["automation"]["error"], None)
            finally:
                before_close = len(link.sent) + len(link.sent_typed)
                await hub.close()
                self.assertEqual(
                    len(link.sent) + len(link.sent_typed),
                    before_close,
                    "an idle shutdown sent a robot command",
                )
                self.assertTrue(link.stopped)

        asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()
