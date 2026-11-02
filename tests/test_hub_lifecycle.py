"""The gateway must never command the robot without a user action.

Two regressions are pinned here, because a robot that moves when the gateway starts or stops
is the failure mode the owner actually hit:

* **startup is read-only** - connecting runs only the state/map queries the gateway needs
  (here: the map provider reads); no move/charge/clean/set_work_mode command reaches the
  driver;
* **shutdown is silent unless something is driving** - a stop is sent only when a manual
  pulse/turn sequence is still active; an idle or docked robot receives no command.

Both use the brand-neutral FakeDriver from tests/support.py, so no robot, account or network
is involved.
"""

from __future__ import annotations

import asyncio
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from server.config import Settings  # noqa: E402
from server.hub import RobotHub  # noqa: E402
from support import FakeDriver, FakeMapProvider  # noqa: E402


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
                # No command was sent to the robot: the map is read through the provider.
                self.assertEqual(
                    self.driver.method_names(),
                    [],
                    "startup commanded the robot",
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


if __name__ == "__main__":
    unittest.main()
