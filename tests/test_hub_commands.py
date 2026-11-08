"""Hub command and safety behaviour over the brand-neutral FakeDriver.

The hub is the single writer and the owner of every safety rule. These tests inject a
recording driver (no robot, no network) and pin:

* pulse sequences: one move per pulse, separated by the configured gap, with the overlay;
* stop: immediate, never throttled, cancels the sequence;
* turns: begin -> hold -> end for hold-turn robots, no hold/end for instant-angle robots;
* the watchdog: a stale driving overlay is stopped with the driver stop_motion() verb, and
  a bounded sequence (pulse train / hold turn) is exempt because it stops itself;
* panic stop: stop first, then stop the clean only when the robot was cleaning/returning;
* capability validation: goto/rooms/mode/drive/raw rejected with UnsupportedCommand or
  ValueError, and autonomous commands interrupt a running manual pulse with stop_motion();
* the command log keeps the wire-level rcp/body/code plus rtt_ms.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from server.contracts import Caller
from server.config import Settings  # noqa: E402
from server.hub import RobotHub  # noqa: E402
from server.map_service import MapServiceError  # noqa: E402
from server.robot import (  # noqa: E402
    ROBOT_KIND,
    CleaningCapabilities,
    CommandResult,
    MapCapabilities,
    MotionCapabilities,
    Position,
    PositionsEvent,
    RobotCapabilities,
    StateEvent,
    UnsupportedCommand,
)
from support import FakeDriver, FakeMapProvider, wait_until  # noqa: E402

WIRE_LOG_KEYS = {"ts", "rcp", "body", "code", "rtt_ms"}


class TimedDriver(FakeDriver):
    """FakeDriver that also records when each move reached the robot."""

    def __init__(self, **kwargs: object) -> None:
        super().__init__(**kwargs)  # type: ignore[arg-type]
        self.move_times: list[float] = []

    async def move(self, act: str, *, heading: int | None = None) -> CommandResult:
        self.move_times.append(time.monotonic())
        return await super().move(act, heading=heading)


class HubTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def make(
        self,
        *,
        capabilities: RobotCapabilities | None = None,
        map_provider: object | None = None,
        watchdog_s: float = 1.5,
        pulse_gap_s: float | None = None,
    ) -> tuple[RobotHub, TimedDriver]:
        settings = Settings(
            simulate=False,
            watchdog_s=watchdog_s,
            pulse_gap_s=pulse_gap_s,
            map_cache_dir=Path(self.tmp.name),
        )
        driver = TimedDriver(
            capabilities=capabilities or FakeDriver().capabilities,
            map_provider=map_provider,
        )
        return RobotHub(settings, driver=driver), driver


class StateAndLimitTests(HubTestCase):
    def test_capabilities_device_and_limits_are_published(self) -> None:
        capabilities = replace(FakeDriver().capabilities,
            motion=replace(FakeDriver().capabilities.motion, pulse_gap_s=2.5, turn_rate_deg_s=60.0)
        )

        async def scenario() -> None:
            hub, driver = self.make(
                capabilities=capabilities, watchdog_s=0.75, pulse_gap_s=1.25
            )
            await hub.start()
            try:
                state = hub.state
                self.assertEqual(state["capabilities"], capabilities.as_dict())
                self.assertEqual(state["device"], driver.identity.as_dict())
                self.assertIs(state["simulated"], False)
                limits = state["limits"]
                self.assertEqual(limits["watchdog_ms"], 750)
                self.assertEqual(limits["pulse_gap_ms"], 1250)
                self.assertEqual(limits["turn_rate_deg_s"], 60.0)
            finally:
                await hub.close()

        asyncio.run(scenario())

    def test_pulse_gap_falls_back_to_the_brand_capability(self) -> None:
        capabilities = replace(FakeDriver().capabilities, motion=replace(FakeDriver().capabilities.motion, pulse_gap_s=5.5))

        async def scenario() -> None:
            hub, _ = self.make(capabilities=capabilities, pulse_gap_s=None)
            await hub.start()
            try:
                self.assertEqual(hub.state["limits"]["pulse_gap_ms"], 5500)
            finally:
                await hub.close()

        asyncio.run(scenario())


class DrivePulseTests(HubTestCase):
    def test_one_move_per_pulse_with_the_brand_gap(self) -> None:
        capabilities = replace(FakeDriver().capabilities, motion=replace(FakeDriver().capabilities.motion, pulse_gap_s=0.06))

        async def scenario() -> None:
            hub, driver = self.make(capabilities=capabilities, pulse_gap_s=None)
            await hub.start()
            try:
                await hub._drive("forward", 3)
                self.assertTrue(
                    await wait_until(
                        lambda: len(driver.move_times) == 3
                        and hub.state["driving"] is None
                    )
                )
                self.assertEqual(
                    [args[0] for args, _ in driver.calls("move")],
                    ["forward", "forward", "forward"],
                )
                self.assertTrue(
                    all(kwargs == {"heading": None} for _, kwargs in driver.calls("move"))
                )
                gaps = [
                    later - earlier
                    for earlier, later in zip(driver.move_times, driver.move_times[1:])
                ]
                self.assertEqual(len(gaps), 2)
                for gap in gaps:
                    self.assertGreaterEqual(
                        gap, 0.04, f"pulses were not separated by the capability gap: {gaps}"
                    )
            finally:
                await hub.close()

        asyncio.run(scenario())

    def test_settings_pulse_gap_overrides_the_brand(self) -> None:
        # The brand says 10 s; the configured override must win (the test would time out
        # on a 2 s wait if the hub used the capability).
        capabilities = replace(FakeDriver().capabilities, motion=replace(FakeDriver().capabilities.motion, pulse_gap_s=10.0))

        async def scenario() -> None:
            hub, driver = self.make(capabilities=capabilities, pulse_gap_s=0.05)
            await hub.start()
            try:
                await hub._drive("forward", 2)
                self.assertTrue(
                    await wait_until(
                        lambda: len(driver.move_times) == 2, timeout=1.5
                    )
                )
            finally:
                await hub.close()

        asyncio.run(scenario())

    def test_heading_is_taken_from_the_live_pose(self) -> None:
        async def scenario() -> None:
            hub, driver = self.make()
            await hub.start()
            try:
                await driver.publish(
                    PositionsEvent(
                        positions=(
                            Position(kind=ROBOT_KIND, x=100, y=200, a=90),
                        )
                    )
                )
                self.assertEqual(hub.state["position"], {"x": 100, "y": 200, "a": 90})
                await hub._drive("forward", 1)
                self.assertTrue(await wait_until(lambda: driver.calls("move")))
                self.assertEqual(driver.calls("move")[0][1], {"heading": 90})
            finally:
                await hub.close()

        asyncio.run(scenario())

    def test_stop_wins_immediately(self) -> None:
        capabilities = replace(FakeDriver().capabilities, motion=replace(FakeDriver().capabilities.motion, pulse_gap_s=0.5))

        async def scenario() -> None:
            hub, driver = self.make(capabilities=capabilities)
            await hub.start()
            try:
                await hub._drive("forward", 5)
                self.assertTrue(await wait_until(lambda: len(driver.move_times) >= 1))
                await hub.stop(Caller(id="test"))
                self.assertEqual(driver.method_names()[-1], "stop_motion")
                self.assertIsNone(hub.state["driving"])
                moves_after_stop = len(driver.move_times)
                await asyncio.sleep(0.65)
                self.assertEqual(
                    len(driver.move_times),
                    moves_after_stop,
                    "the cancelled pulse sequence kept moving the robot",
                )
                log = hub.state["log"]
                self.assertEqual(log[-1]["rcp"], "move")
                self.assertEqual(log[-1]["body"], {"act": "stop"})
                self.assertEqual(hub.state["activity"]["robot"]["state"], "unknown")
            finally:
                await hub.close()

        asyncio.run(scenario())

    def test_same_act_re_drive_supersedes_the_previous_sequence(self) -> None:
        # Regression: a cancelled pulse loop must not clear the overlay of the sequence that
        # replaced it. Before the epoch guard, tapping the same direction again silently
        # dropped the new sequence's commands (its loop saw driving == None and returned).
        capabilities = replace(FakeDriver().capabilities, motion=replace(FakeDriver().capabilities.motion, pulse_gap_s=0.2))

        async def scenario() -> None:
            hub, driver = self.make(capabilities=capabilities, pulse_gap_s=None)
            await hub.start()
            try:
                await hub._drive("forward", 3)
                self.assertTrue(
                    await wait_until(lambda: len(driver.calls("move")) == 1)
                )
                await hub._drive("forward", 3)  # same act: supersedes the first sequence
                self.assertTrue(
                    await wait_until(
                        lambda: len(driver.calls("move")) == 4
                        and hub.state["driving"] is None,
                        timeout=3.0,
                    ),
                    f"expected 1 cancelled + 3 new moves, got {driver.method_names()}",
                )
                self.assertEqual(
                    [args[0] for args, _ in driver.calls("move")],
                    ["forward"] * 4,
                )
                self.assertIsNone(hub.state["driving"])
            finally:
                await hub.close()

        asyncio.run(scenario())

    def test_overlay_drives_the_activity_history(self) -> None:
        capabilities = replace(FakeDriver().capabilities, motion=replace(FakeDriver().capabilities.motion, pulse_gap_s=0.15))

        async def scenario() -> None:
            hub, driver = self.make(capabilities=capabilities)
            await hub.start()
            try:
                await hub._drive("forward", 2)
                self.assertTrue(await wait_until(lambda: len(driver.move_times) == 1))
                state = hub.state
                self.assertEqual(state["driving"], "forward")
                activity = state["activity"]["robot"]
                self.assertEqual(activity["state"], "manual")
                self.assertEqual(activity["detail"], "forward")
                self.assertTrue(
                    await wait_until(
                        lambda: hub.state["driving"] is None
                        and len(driver.move_times) == 2
                    )
                )
                state = hub.state
                self.assertIsNone(state["driving"])
                self.assertEqual(state["activity"]["robot"]["state"], "unknown")
                self.assertIsNone(state["activity"]["robot"]["detail"])
                history = state["activity"]["history"]
                self.assertEqual(history[0]["state"], "unknown")
                self.assertEqual(history[1]["state"], "manual")
                self.assertEqual(history[1]["detail"], "forward")
            finally:
                await hub.close()

        asyncio.run(scenario())


class TurnTests(HubTestCase):
    def test_hold_turn_begins_holds_and_ends(self) -> None:
        capabilities = replace(FakeDriver().capabilities,
            motion=replace(FakeDriver().capabilities.motion, turn_rate_deg_s=360.0)
        )

        async def scenario() -> None:
            hub, driver = self.make(capabilities=capabilities)
            await hub.start()
            try:
                await hub._turn_angle("left", 90)  # 90 / 360 = 0.25 s hold
                self.assertEqual(len(driver.calls("begin_turn")), 1)
                self.assertEqual(driver.calls("begin_turn")[0][0], ("left",))
                self.assertEqual(driver.calls("begin_turn")[0][1], {"heading": None, "degrees": 90})
                state = hub.state
                self.assertEqual(state["driving"], "turnLeft")
                self.assertEqual(state["activity"]["robot"]["detail"], "turnLeft")
                self.assertTrue(
                    await wait_until(
                        lambda: len(driver.calls("end_turn")) == 1, timeout=1.5
                    )
                )
                self.assertEqual(driver.calls("end_turn")[0], ((), {}))
                self.assertEqual(
                    [name for name in driver.method_names() if name in {"begin_turn", "end_turn"}],
                    ["begin_turn", "end_turn"],
                )
                self.assertIsNone(hub.state["driving"])
            finally:
                await hub.close()

        asyncio.run(scenario())

    def test_superseded_turn_does_not_clear_the_new_overlay(self) -> None:
        # Regression: the hold loop of a replaced turn must not clear the overlay of the new
        # turn when its cancellation finally runs (same epoch-guard class as the pulse fix).
        capabilities = replace(FakeDriver().capabilities,
            motion=replace(FakeDriver().capabilities.motion, turn_rate_deg_s=10.0)
        )

        async def scenario() -> None:
            hub, driver = self.make(capabilities=capabilities)
            await hub.start()
            try:
                await hub._turn_angle("left", 9)  # 9 / 10 = 0.9 s hold
                self.assertEqual(hub.state["driving"], "turnLeft")
                await hub._turn_angle("left", 9)  # replaces the first hold
                await asyncio.sleep(0.05)  # let the cancelled loop's finally run
                self.assertEqual(
                    hub.state["driving"],
                    "turnLeft",
                    "the superseded turn cleared the new turn's overlay",
                )
                self.assertTrue(
                    await wait_until(
                        lambda: len(driver.calls("end_turn")) == 1
                        and hub.state["driving"] is None,
                        timeout=2.0,
                    )
                )
                self.assertEqual(len(driver.calls("begin_turn")), 2)
                self.assertEqual(len(driver.calls("end_turn")), 1)
            finally:
                await hub.close()

        asyncio.run(scenario())

    def test_failed_end_turn_sends_a_fallback_stop(self) -> None:
        # The hold's only stop is end_turn. If that command raises or the firmware rejects
        # it, a robot whose turn does not self-terminate can keep rotating (the watchdog now
        # correctly exempts a bounded hold), so the hub must fall back to an explicit stop
        # instead of masking the failure.
        capabilities = replace(FakeDriver().capabilities, motion=replace(FakeDriver().capabilities.motion, turn_rate_deg_s=360.0))

        for mode in ("raise", "reject"):
            with self.subTest(mode=mode):

                async def scenario(mode: str = mode) -> None:
                    hub, driver = self.make(capabilities=capabilities)
                    if mode == "raise":
                        driver.fail_methods.add("end_turn")
                    else:
                        driver.results["end_turn"] = CommandResult(
                            rcp="move", body={"act": "stop"}, code=500, message="rejected"
                        )
                    await hub.start()
                    try:
                        await hub._turn_angle("left", 90)  # 90 / 360 = 0.25 s hold
                        self.assertTrue(
                            await wait_until(
                                lambda: len(driver.calls("end_turn")) == 1
                                and len(driver.calls("stop_motion")) == 1,
                                timeout=2.0,
                            )
                        )
                        self.assertEqual(len(driver.calls("stop_motion")), 1)
                        self.assertIsNone(hub.state["driving"])
                    finally:
                        await hub.close()

                asyncio.run(scenario())

    def test_instant_turn_sends_no_hold_and_no_end(self) -> None:
        capabilities = replace(FakeDriver().capabilities,
            motion=replace(FakeDriver().capabilities.motion, turn_style="instant", turn_rate_deg_s=None)
        )

        async def scenario() -> None:
            hub, driver = self.make(capabilities=capabilities)
            await hub.start()
            try:
                await hub._turn_angle("right", 90)
                self.assertEqual(len(driver.calls("begin_turn")), 1)
                self.assertIsNone(hub.state["driving"])
                await asyncio.sleep(0.1)
                self.assertEqual(driver.calls("end_turn"), [])
            finally:
                await hub.close()

        asyncio.run(scenario())

    def test_watchdog_stops_a_quiet_drive_with_stop_motion(self) -> None:
        # The watchdog is the last line of defence for a *stale driving overlay*: motion the
        # hub believes is happening but no bounded sequence is progressing. Put the hub in
        # exactly that state (a hold turn is now correctly exempt; see the turn tests below).
        async def scenario() -> None:
            hub, driver = self.make(watchdog_s=0.12)
            await hub.start()
            try:
                hub._set_driving("forward")
                hub._last_input = time.monotonic() - 1.0
                self.assertTrue(
                    await wait_until(
                        lambda: "stop_motion" in driver.method_names()
                        and hub.state["driving"] is None,
                        timeout=2.0,
                    )
                )
                self.assertEqual(driver.calls("stop_motion"), [((), {})])
                self.assertNotIn("move", driver.method_names())
                self.assertIn("watchdog", hub.state["error"] or "")
            finally:
                await hub.close()

        asyncio.run(scenario())

    def test_long_hold_turn_is_not_cut_short_by_the_watchdog(self) -> None:
        # Default T90 watchdog is 1.5 s and the measured rate is 51.4 deg/s, so any turn
        # over ~77 degrees holds longer than the watchdog. That hold is server-side work
        # ending in end_turn (a stop), not a client that went quiet: it must complete.
        capabilities = replace(FakeDriver().capabilities, motion=replace(FakeDriver().capabilities.motion, turn_rate_deg_s=200.0))

        async def scenario() -> None:
            hub, driver = self.make(capabilities=capabilities, watchdog_s=0.12)
            await hub.start()
            try:
                await hub._turn_angle("left", 90)  # 90 / 200 = 0.45 s hold, well past the watchdog
                self.assertEqual(hub.state["driving"], "turnLeft")
                self.assertTrue(
                    await wait_until(
                        lambda: hub.state["driving"] is None
                        and len(driver.calls("end_turn")) == 1,
                        timeout=2.0,
                    )
                )
                self.assertEqual(driver.calls("stop_motion"), [])
                self.assertNotIn("watchdog", hub.state["error"] or "")
                self.assertEqual(len(driver.calls("begin_turn")), 1)
            finally:
                await hub.close()

        asyncio.run(scenario())


class PanicStopTests(HubTestCase):
    def test_stop_motion_only_when_idle(self) -> None:
        async def scenario() -> None:
            hub, driver = self.make()
            await hub.start()
            try:
                await hub.stop(Caller(id="test"))
                self.assertEqual(driver.method_names(), ["stop_motion"])
                self.assertEqual(driver.calls("stop_cleaning"), [])
            finally:
                await hub.close()

        asyncio.run(scenario())

    def test_stop_then_stop_cleaning_when_cleaning_or_returning(self) -> None:
        for reported in ("cleaning", "returning"):
            with self.subTest(reported=reported):
                async def scenario(reported: str = reported) -> None:
                    hub, driver = self.make()
                    await hub.start()
                    try:
                        await driver.publish(StateEvent(state=reported))
                        self.assertEqual(hub.state["state"], reported)
                        await hub.stop(Caller(id="test"))
                        self.assertEqual(
                            driver.method_names(), ["stop_motion", "stop_cleaning"]
                        )
                    finally:
                        await hub.close()

                asyncio.run(scenario())

    def test_stop_cleaning_failure_does_not_break_the_panic_stop(self) -> None:
        async def scenario() -> None:
            hub, driver = self.make()
            await hub.start()
            try:
                await driver.publish(StateEvent(state="cleaning"))
                driver.fail_methods.add("stop_cleaning")
                await hub.stop(Caller(id="test"))  # must not raise
                self.assertEqual(driver.method_names(), ["stop_motion", "stop_cleaning"])
            finally:
                await hub.close()

        asyncio.run(scenario())


class InterruptTests(HubTestCase):
    def test_autonomous_command_stops_a_running_pulse_with_stop_motion(self) -> None:
        capabilities = replace(FakeDriver().capabilities, motion=replace(FakeDriver().capabilities.motion, pulse_gap_s=0.5))

        async def scenario() -> None:
            hub, driver = self.make(capabilities=capabilities)
            await hub.start()
            try:
                await hub._drive("forward", 5)
                self.assertTrue(await wait_until(lambda: driver.calls("move")))
                driver.clear()
                await hub._return_to_station()
                self.assertEqual(driver.method_names(), ["stop_motion", "go_home"])
                self.assertIsNone(hub.state["driving"])

                # A different act, so this test isolates the interrupt behaviour rather
                # than the (separately reported) same-act re-drive race.
                await hub._drive("backward", 5)
                self.assertTrue(await wait_until(lambda: driver.calls("move")))
                driver.clear()
                await hub._clean_rooms([1], count=1)
                self.assertEqual(
                    driver.method_names(), ["stop_motion", "clean_rooms"]
                )
            finally:
                await hub.close()

        asyncio.run(scenario())

    def test_no_stop_when_nothing_was_driving(self) -> None:
        async def scenario() -> None:
            hub, driver = self.make()
            await hub.start()
            try:
                await hub._return_to_station()
                await hub._clean_rooms([1], count=1)
                await hub._start_clean()
                self.assertEqual(
                    driver.method_names(), ["go_home", "clean_rooms", "start_clean"]
                )
            finally:
                await hub.close()

        asyncio.run(scenario())


class CapabilityValidationTests(HubTestCase):
    def test_point_cleaning_requires_the_explicit_capability(self) -> None:
        no_spot = replace(FakeDriver().capabilities,
            cleaning=CleaningCapabilities(clean_types=frozenset({"auto"})), point_cleaning=False
        )

        async def scenario() -> None:
            hub, driver = self.make(capabilities=no_spot)
            await hub.start()
            try:
                with self.assertRaises(UnsupportedCommand):
                    await hub._clean_at_point(10, 20)
                self.assertEqual(driver.calls("clean_at_point"), [])
            finally:
                await hub.close()

            # The hub validates the clean type; a brand without map support (the legacy
            # Ecovacs profile) raises from the driver itself, which is a 400 at the API.
            no_map = replace(FakeDriver().capabilities, map=MapCapabilities(available=False), point_cleaning=False)
            hub, driver = self.make(capabilities=no_map)
            driver.enforce_capabilities = True
            await hub.start()
            try:
                with self.assertRaises(UnsupportedCommand):
                    await hub._clean_at_point(10, 20)
            finally:
                await hub.close()

            hub, driver = self.make()
            await hub.start()
            try:
                await hub._clean_at_point(3200, 1800)
                self.assertEqual(
                    driver.calls("clean_at_point")[0], ((3200, 1800), {})
                )
            finally:
                await hub.close()

        asyncio.run(scenario())

    def test_clean_rooms_validates_capability_rooms_and_count(self) -> None:
        no_rooms = replace(FakeDriver().capabilities,
            cleaning=CleaningCapabilities(clean_types=frozenset({"auto"}))
        )

        async def scenario() -> None:
            hub, driver = self.make(capabilities=no_rooms)
            await hub.start()
            try:
                with self.assertRaises(UnsupportedCommand):
                    await hub._clean_rooms([1], count=1)
                self.assertEqual(driver.calls("clean_rooms"), [])
            finally:
                await hub.close()

            hub, driver = self.make()  # room_count_max == 5
            await hub.start()
            try:
                for rooms, count in (([], 1), ([1], 0), ([1], 6)):
                    with self.subTest(rooms=rooms, count=count):
                        with self.assertRaises(ValueError):
                            await hub._clean_rooms(rooms, count)
                self.assertEqual(driver.calls("clean_rooms"), [])
                await hub._clean_rooms([1, 2], count=2)
                self.assertEqual(
                    driver.calls("clean_rooms")[0], ((["1", "2"],), {"count": 2})
                )
            finally:
                await hub.close()

        asyncio.run(scenario())

    def test_set_mode_validates_the_declared_work_modes(self) -> None:
        vacuum_only = replace(FakeDriver().capabilities,
            cleaning=CleaningCapabilities(work_modes=frozenset({"vacuum"}))
        )

        async def scenario() -> None:
            hub, driver = self.make(capabilities=vacuum_only)
            await hub.start()
            try:
                with self.assertRaises(ValueError) as context:
                    await hub._set_mode("mop")
                self.assertIn("vacuum", str(context.exception))
                self.assertEqual(driver.calls("set_work_mode"), [])
                await hub._set_mode("vacuum")
                self.assertEqual(
                    driver.calls("set_work_mode")[0], (("vacuum",), {})
                )
            finally:
                await hub.close()

        asyncio.run(scenario())

    def test_drive_act_is_validated_but_stop_always_works(self) -> None:
        forward_only = replace(FakeDriver().capabilities,
            motion=replace(FakeDriver().capabilities.motion, acts=frozenset({"forward", "stop"}))
        )

        async def scenario() -> None:
            hub, driver = self.make(capabilities=forward_only)
            await hub.start()
            try:
                with self.assertRaises(ValueError):
                    await hub._drive("backward")
                await hub.stop(Caller(id="test"))
                self.assertEqual(driver.method_names(), ["stop_motion"])
            finally:
                await hub.close()

        asyncio.run(scenario())

    def test_raw_is_rejected_when_the_capability_is_absent(self) -> None:
        no_raw = replace(FakeDriver().capabilities, raw_commands=False)

        async def scenario() -> None:
            hub, driver = self.make(capabilities=no_raw)
            await hub.start()
            try:
                with self.assertRaises(ValueError) as context:
                    await hub._send_raw("getPos")
                self.assertIn("raw commands", str(context.exception))
                self.assertEqual(driver.calls("send_raw"), [])
            finally:
                await hub.close()

        asyncio.run(scenario())

    def test_raw_passthrough_returns_the_reply_and_logs_the_wire_command(self) -> None:
        reply = {"ret": "ok", "body": {"code": 0, "msg": "ok", "data": ["deebotPos"]}}

        async def scenario() -> None:
            hub, driver = self.make()
            driver.results["send_raw"] = CommandResult(
                rcp="getPos", body=["deebotPos"], code=0, message="ok", reply=reply
            )
            await hub.start()
            try:
                returned = await hub._send_raw("getPos", ["deebotPos"])
                self.assertEqual(returned, reply)
                self.assertEqual(
                    driver.calls("send_raw")[0],
                    (("getPos",), {"body": ["deebotPos"]}),
                )
                entry = hub.state["log"][-1]
                self.assertEqual(set(entry), WIRE_LOG_KEYS)
                self.assertEqual(entry["rcp"], "getPos")
                self.assertEqual(entry["body"], ["deebotPos"])
                self.assertEqual(entry["code"], 0)
                self.assertIsInstance(entry["rtt_ms"], int)
            finally:
                await hub.close()

        asyncio.run(scenario())


class CommandLogTests(HubTestCase):
    def test_move_log_entry_keeps_the_wire_level_shape(self) -> None:
        async def scenario() -> None:
            hub, driver = self.make()
            await hub.start()
            try:
                await hub._drive("forward", 1)
                self.assertTrue(
                    await wait_until(lambda: hub.state["driving"] is None)
                )
                entries = [entry for entry in hub.state["log"] if entry["rcp"] == "move"]
                self.assertEqual(len(entries), 1)
                entry = entries[0]
                self.assertEqual(set(entry), WIRE_LOG_KEYS)
                self.assertEqual(entry["body"], {"act": "forward"})
                self.assertEqual(entry["code"], 0)
                self.assertIsInstance(entry["rtt_ms"], int)
                self.assertIsInstance(entry["ts"], float)
            finally:
                await hub.close()

        asyncio.run(scenario())

    def test_failed_command_code_lands_in_state_error_and_the_log(self) -> None:
        async def scenario() -> None:
            hub, driver = self.make()
            driver.results["move"] = CommandResult(
                rcp="move", body={"act": "forward"}, code=20011, message="format error"
            )
            await hub.start()
            try:
                await hub._drive("forward", 1)
                self.assertTrue(
                    await wait_until(
                        lambda: "20011" in (hub.state["error"] or "")
                        and hub.state["driving"] is None
                    )
                )
                self.assertIn("format error", hub.state["error"])
                self.assertEqual(hub.state["log"][-1]["code"], 20011)
            finally:
                await hub.close()

        asyncio.run(scenario())


class MapFailureTests(HubTestCase):
    def test_map_load_failure_is_reported_but_connecting_succeeds(self) -> None:
        provider = FakeMapProvider()
        provider.fail_active_map = RuntimeError("map link down")

        async def scenario() -> None:
            hub, _ = self.make(map_provider=provider)
            await hub.start()
            try:
                state = hub.state
                self.assertTrue(state["connected"])
                self.assertFalse(state["map"]["loaded"])
                self.assertIn("map link down", state["map"]["error"])
                with self.assertRaises(MapServiceError):
                    await hub.ensure_map()
            finally:
                await hub.close()

        asyncio.run(scenario())

    def test_no_map_provider_explains_the_absent_capability(self) -> None:
        async def scenario() -> None:
            hub, _ = self.make()  # capabilities say map available, but no provider
            await hub.start()
            try:
                self.assertFalse(hub.state["map"]["loaded"])
                self.assertIn("no floorplan", hub.state["map"]["error"])
                with self.assertRaises(MapServiceError):
                    await hub.ensure_map()
            finally:
                await hub.close()

        asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()
