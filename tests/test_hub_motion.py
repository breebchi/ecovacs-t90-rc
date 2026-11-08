"""Hub motion tracking: the live pose is the authority on "is the robot still moving?".

The measurements behind this file: the T90 acknowledges a manual `move` in ~100 ms and then
drives for several seconds without pushing a single state/pose event. A hub that trusts the
ack reports the old pose, keeps `at_station: true`, and lets a second command race the hop.
`RobotHub` therefore tracks the motion: it polls `RobotDriver.refresh_state()` (a typed live
read) until the pose has been quiet long enough, publishes `state.motion`, and reconciles the
coarse docked/idle state from the live pose once the robot has stopped.

The fakes here are brand-neutral: `FakeDriver.refresh_handler` publishes the poses the tracker
would read from a link, and the module-level tracker timings are shrunk with `patch.multiple`
so the assertions are deterministic and fast.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import server.hub as hub_module  # noqa: E402
from server.contracts import Caller
from server.config import Settings  # noqa: E402
from server.hub import RobotHub  # noqa: E402
from server.robot import (  # noqa: E402
    CHARGER_KIND,
    ROBOT_KIND,
    MotionCapabilities,
    Position,
    PositionsEvent,
    RobotCapabilities,
    StateEvent,
)
from support import FakeDriver, wait_until  # noqa: E402

#: Production tracker timings live in server.hub. The tests shrink them; `_MOTION_TIMEOUT_S`
#: and `_RETURN_START_TIMEOUT_S` are read where they matter per test.
FAST_MOTION = {
    "_MOTION_POLL_S": 0.01,
    "_MOTION_QUIET_S": 0.05,
    "_MOVE_GRACE_S": 0.05,
    "_TURN_GRACE_S": 0.05,
    "_RETURN_GRACE_S": 0.05,
    "_RETURN_START_TIMEOUT_S": 5.0,
}
STATION = (0, 0, 0)


def _positions(x: int, y: int, a: int) -> PositionsEvent:
    return PositionsEvent(
        positions=(
            Position(kind=ROBOT_KIND, x=x, y=y, a=a),
            Position(kind=CHARGER_KIND, x=STATION[0], y=STATION[1], a=STATION[2]),
        )
    )


class MotionTrackingTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = patch.multiple(hub_module, **FAST_MOTION)
        patcher.start()
        self.addCleanup(patcher.stop)

    def make(
        self, *, pulse_gap_s: float = 0.05, watchdog_s: float = 5.0
    ) -> tuple[RobotHub, FakeDriver]:
        settings = Settings(
            simulate=False,
            watchdog_s=watchdog_s,
            pulse_gap_s=pulse_gap_s,
            map_cache_dir=Path(self.tmp.name),
        )
        driver = FakeDriver(
            capabilities=replace(FakeDriver().capabilities,
                motion=replace(FakeDriver().capabilities.motion, pulse_gap_s=0.0)  # a settings gap wins
            )
        )
        return RobotHub(settings, driver=driver), driver

    async def publish_pose(
        self,
        driver: FakeDriver,
        *,
        x: int,
        y: int,
        a: int = 0,
        state: str | None = None,
    ) -> None:
        await driver.publish(_positions(x, y, a))
        if state is not None:
            await driver.publish(StateEvent(state=state))

    def pose_reader(self, driver: FakeDriver, poses: list[tuple[int, int, int]]):
        """A refresh handler replaying `poses`, then repeating the last one (the settled pose)."""
        remaining = list(poses)
        last: tuple[int, int, int] | None = None

        async def refresh() -> None:
            nonlocal last
            if remaining:
                last = remaining.pop(0)
            if last is not None:
                await driver.publish(_positions(*last))

        return refresh

    async def wait_settled(self, hub: RobotHub, *, timeout: float = 3.0) -> dict:
        await wait_until(
            lambda: isinstance(hub.state.get("motion"), dict)
            and hub.state["motion"].get("active") is False,
            timeout=timeout,
        )
        motion = hub.state["motion"]
        self.assertIsInstance(motion, dict)
        self.assertIs(motion.get("active"), False)
        return motion

    def test_move_tracks_the_live_pose_and_reconciles_docked(self) -> None:
        async def scenario() -> None:
            hub, driver = self.make()
            await hub.start()
            try:
                await self.publish_pose(driver, x=0, y=0, state="docked")
                driver.refresh_handler = self.pose_reader(
                    driver, [(0, 120, 0), (0, 320, 0), (0, 500, 0)]
                )
                await hub._drive("forward", 1)
                # The tracker is published before the first poll: state.motion is not None.
                motion = hub.state["motion"]
                self.assertIsInstance(motion, dict)
                self.assertIs(motion.get("active"), True)
                self.assertEqual(motion.get("kind"), "move")

                motion = await self.wait_settled(hub)
                self.assertIs(motion.get("settled"), True)
                self.assertIs(motion.get("timeout"), False)
                self.assertGreaterEqual(motion.get("distance_mm") or 0, 500)
                self.assertEqual(hub.state["position"], {"x": 0, "y": 500, "a": 0})
                # The stale "docked" report was reconciled from the live, off-station pose.
                self.assertIs(hub.state["activity"]["robot"]["at_station"], False)
                self.assertEqual(hub.state["state"], "idle")
                self.assertIs(motion.get("reconciled_state"), True)
                self.assertGreater(driver.refreshes, 0)
                # The live reads are not user commands: the wire log stays commands-only.
                self.assertTrue(hub.state["log"])
                self.assertEqual({entry["rcp"] for entry in hub.state["log"]}, {"move"})
            finally:
                await hub.close()

        asyncio.run(scenario())

    def test_a_pulse_the_robot_ignored_settles_without_moving(self) -> None:
        async def scenario() -> None:
            hub, driver = self.make()
            await hub.start()
            try:
                await self.publish_pose(driver, x=0, y=0, state="docked")
                driver.refresh_handler = self.pose_reader(driver, [(0, 0, 0)])
                await hub._drive("forward", 1)
                motion = await self.wait_settled(hub)
                self.assertIs(motion.get("settled"), True)
                self.assertEqual(motion.get("distance_mm"), 0)
                # Still on the charger: docked is right and must not be overwritten.
                self.assertEqual(hub.state["state"], "docked")
                self.assertIs(hub.state["activity"]["robot"]["at_station"], True)
                self.assertIs(motion.get("reconciled_state"), False)
            finally:
                await hub.close()

        asyncio.run(scenario())

    def test_a_move_that_never_reached_the_robot_is_surfaced(self) -> None:
        async def scenario() -> None:
            hub, driver = self.make()
            await hub.start()
            try:
                await self.publish_pose(driver, x=0, y=0, state="docked")
                driver.fail_methods.add("move")  # a link/transport failure, not a code
                driver.refresh_handler = self.pose_reader(driver, [(0, 0, 0)])
                await hub._drive("forward", 1)
                motion = await self.wait_settled(hub)
                self.assertIn("move", driver.method_names())
                self.assertIsNotNone(hub.state["error"])
                self.assertIn("command failed", hub.state["error"])
                # The tracker still did its job: no pose change, nothing "settled at moved".
                self.assertIs(motion.get("moved"), False)
                self.assertEqual(motion.get("distance_mm"), 0)
            finally:
                await hub.close()

        asyncio.run(scenario())

    def test_a_pulse_train_is_not_settled_between_its_pulses(self) -> None:
        async def scenario() -> None:
            hub, driver = self.make(pulse_gap_s=0.3)
            await hub.start()
            try:
                await self.publish_pose(driver, x=0, y=0, state="idle")
                driver.refresh_handler = self.pose_reader(driver, [(0, 0, 0)])
                await hub._drive("forward", 2)
                self.assertTrue(
                    await wait_until(lambda: len(driver.calls("move")) == 1)
                )
                # Well past the (shrunk) grace and quiet windows, but still inside the gap
                # of the pulse train: the sequence is one motion, so it is not settled.
                await asyncio.sleep(0.15)
                self.assertIs(hub.state["motion"]["active"], True)
                self.assertIs(hub.state["motion"]["settled"], False)
                await self.wait_settled(hub)
                self.assertEqual(len(driver.calls("move")), 2)
                self.assertIs(hub.state["motion"]["settled"], True)
            finally:
                await hub.close()

        asyncio.run(scenario())

    def test_return_tracks_the_robot_until_it_is_docked(self) -> None:
        async def scenario() -> None:
            hub, driver = self.make()
            await hub.start()
            try:
                await self.publish_pose(driver, x=1500, y=0, state="idle")
                driver.refresh_handler = self.pose_reader(
                    driver, [(1200, 0, 0), (700, 0, 0), (200, 0, 0), (0, 0, 0)]
                )
                await hub._return_to_station()
                motion = hub.state["motion"]
                self.assertEqual(motion.get("kind"), "return")
                motion = await self.wait_settled(hub)
                # The docked state comes from the live pose, not from the charge ack.
                self.assertIs(motion.get("settled"), True)
                self.assertIs(motion.get("reconciled_state"), True)
                self.assertIs(hub.state["activity"]["robot"]["at_station"], True)
                self.assertEqual(hub.state["state"], "docked")
                self.assertEqual(hub.state["position"], {"x": 0, "y": 0, "a": 0})
            finally:
                await hub.close()

        asyncio.run(scenario())

    def test_a_swallowed_return_is_sent_again_once(self) -> None:
        async def scenario() -> None:
            hub, driver = self.make()
            await hub.start()
            try:
                await self.publish_pose(driver, x=1500, y=0, state="idle")
                async def refresh() -> None:
                    # The first window shows the robot ignoring the charge (no movement);
                    # after the tracker re-sends it, the robot drives home.
                    if len(driver.calls("go_home")) < 2:
                        await driver.publish(_positions(1500, 0, 0))
                    else:
                        await driver.publish(_positions(600, 0, 0))

                driver.refresh_handler = refresh
                with patch.object(hub_module, "_RETURN_START_TIMEOUT_S", 0.05):
                    await hub._return_to_station()
                    motion = await self.wait_settled(hub)
                self.assertIs(motion.get("retried"), True)
                self.assertIs(motion.get("settled"), True)
                self.assertEqual(len(driver.calls("go_home")), 2)
                # One accepted command, one re-send, both in the wire log.
                self.assertEqual(
                    [entry["rcp"] for entry in hub.state["log"]], ["charge", "charge"]
                )
            finally:
                await hub.close()

        asyncio.run(scenario())

    def test_a_return_that_never_starts_is_not_reported_as_settled(self) -> None:
        async def scenario() -> None:
            hub, driver = self.make()
            await hub.start()
            try:
                await self.publish_pose(driver, x=1500, y=0, state="idle")
                driver.refresh_handler = self.pose_reader(driver, [(1500, 0, 0)])
                with patch.object(hub_module, "_RETURN_START_TIMEOUT_S", 0.05):
                    await hub._return_to_station()
                    motion = await self.wait_settled(hub)
                self.assertIs(motion.get("retried"), True)
                self.assertIs(motion.get("settled"), False)
                self.assertIs(motion.get("timeout"), True)
                self.assertEqual(len(driver.calls("go_home")), 2)
                # The stale pose was not rewritten: the robot is still off the dock.
                self.assertIs(hub.state["activity"]["robot"]["at_station"], False)
            finally:
                await hub.close()

        asyncio.run(scenario())

    def test_a_stop_during_the_return_rcp_is_not_undone_by_the_tracker(self) -> None:
        async def scenario() -> None:
            hub, driver = self.make()
            await hub.start()
            try:
                await self.publish_pose(driver, x=1500, y=0, state="idle")
                driver.refresh_handler = self.pose_reader(driver, [(1500, 0, 0)])
                # The charge RCP takes a while to answer, as on the real cloud link.
                driver.delay_s = 0.1
                returning = asyncio.create_task(hub._return_to_station())
                self.assertTrue(
                    await wait_until(lambda: len(driver.calls("go_home")) == 1)
                )
                await hub.stop(Caller(id="test"))
                await returning
                self.assertIsNone(hub._motion_task)  # noqa: SLF001
                await asyncio.sleep(0.25)
                # Without the supersede guard the tracker's auto re-send would drive home
                # again 12 s after the panic stop; with it, exactly one charge goes out.
                self.assertEqual(len(driver.calls("go_home")), 1)
            finally:
                await hub.close()

        asyncio.run(scenario())

    def test_a_command_during_a_return_blocks_the_automatic_resend(self) -> None:
        async def scenario() -> None:
            hub, driver = self.make()
            await hub.start()
            try:
                await self.publish_pose(driver, x=1500, y=0, state="idle")
                driver.refresh_handler = self.pose_reader(driver, [(1500, 0, 0)])
                with patch.object(hub_module, "_RETURN_START_TIMEOUT_S", 0.05):
                    await hub._return_to_station()
                    # Any command issued after the tracker starts (here a raw stop) must be
                    # allowed to win: the tracker may not auto-send another charge.
                    await hub._send_raw("move", {"act": "stop"})
                    motion = await self.wait_settled(hub)
                self.assertIs(motion.get("retried"), False)
                self.assertIs(motion.get("timeout"), True)
                self.assertEqual(len(driver.calls("go_home")), 1)
            finally:
                await hub.close()

        asyncio.run(scenario())

    def test_a_return_with_no_readable_pose_does_not_auto_resend(self) -> None:
        async def scenario() -> None:
            hub, driver = self.make()
            await hub.start()
            try:
                await self.publish_pose(driver, x=1500, y=0, state="idle")

                async def broken() -> None:
                    raise RuntimeError("getPos timed out")

                driver.refresh_handler = broken
                with patch.object(hub_module, "_RETURN_START_TIMEOUT_S", 0.05):
                    await hub._return_to_station()
                    motion = await self.wait_settled(hub)
                # The robot never moved, but the tracker could not prove that either: it
                # must not re-send the charge while blind.
                self.assertIs(motion.get("retried"), False)
                self.assertIs(motion.get("timeout"), True)
                self.assertEqual(len(driver.calls("go_home")), 1)
            finally:
                await hub.close()

        asyncio.run(scenario())

    def test_a_failing_live_read_still_ends_the_track_on_its_timeout(self) -> None:
        async def scenario() -> None:
            hub, driver = self.make()
            await hub.start()
            try:
                async def broken() -> None:
                    raise RuntimeError("getPos timed out")

                driver.refresh_handler = broken
                with patch.object(hub_module, "_MOTION_TIMEOUT_S", 0.15):
                    await hub._drive("forward", 1)
                    motion = await self.wait_settled(hub)
                self.assertIs(motion.get("settled"), False)
                self.assertIs(motion.get("timeout"), True)
                self.assertGreaterEqual(motion.get("refresh_errors") or 0, 1)
            finally:
                await hub.close()

        asyncio.run(scenario())

    def test_stop_cancels_the_tracker(self) -> None:
        async def scenario() -> None:
            hub, driver = self.make()
            await hub.start()
            try:
                await self.publish_pose(driver, x=0, y=0, state="docked")
                driver.refresh_handler = self.pose_reader(driver, [(0, 0, 0)])
                await hub._drive("forward", 1)
                self.assertIsNotNone(hub.state["motion"])
                await hub.stop(Caller(id="test"))
                self.assertIsNone(hub.state["motion"])
                self.assertIn("stop_motion", driver.method_names())
            finally:
                await hub.close()

        asyncio.run(scenario())

    def test_close_cancels_the_tracker(self) -> None:
        async def scenario() -> None:
            hub, driver = self.make()
            await hub.start()
            await self.publish_pose(driver, x=0, y=0, state="docked")
            driver.refresh_handler = self.pose_reader(driver, [(0, 0, 0)])
            await hub._drive("forward", 1)
            self.assertIsNotNone(hub.state["motion"])
            await hub.close()
            self.assertIsNone(hub.state["motion"])
            self.assertIsNone(hub._motion_task)  # noqa: SLF001 - lifecycle assertion

        asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()
