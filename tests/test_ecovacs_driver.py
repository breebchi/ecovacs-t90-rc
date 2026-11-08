"""Tests for the Ecovacs RobotDriver over a recording RobotLink (no network).

Everything here is the wire contract: the exact RCP and body the pre-refactor hub sent, the
command-result decoding from both Ecovacs reply envelopes, capability gating for the legacy
dialect, and the error taxonomy (UnsupportedCommand vs RobotCommandError vs link failure).
"""

from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path
from dataclasses import replace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from server.brands.ecovacs.config import EcovacsSettings  # noqa: E402
from server.brands.ecovacs.driver import BRAND_NAME, EcovacsDriver  # noqa: E402
from server.brands.ecovacs.link import CloudLink  # noqa: E402
from server.brands.ecovacs.models import LEGACY_MODEL, T90_MODEL  # noqa: E402
from server.config import Settings  # noqa: E402
from server.robot import (  # noqa: E402
    CANONICAL_DRIVE_ACTS,
    RobotCommandError,
    UnsupportedCommand,
)
from support import FakeRobotLink  # noqa: E402

DIRECT_OK = {
    "ret": "ok",
    "body": {"code": 0, "msg": "ok", "data": ["deebotPos"], "header": {"fwVer": "sim"}},
}
WRAPPED_ERROR = {
    "ret": "ok",
    "resp": {
        "body": {"code": 20004, "msg": "unkown act type"},
        "header": {"fwVer": "1.103.0"},
    },
    "id": "9mrZ",
}


def _ecovacs(profile: str = "") -> EcovacsSettings:
    return EcovacsSettings(
        email="me@example.com",
        password="secret",
        country="DE",
        device=None,
        force_class="twunby",
        profile=profile,
        client_id_file=Path("/tmp/ecovacs-driver-test-id"),
        turn_rate_deg_s=51.4,
    )


def _link(
    *,
    device_class: str | None = "twunby",
    device_info: dict | None = None,
    simulated: bool = True,
) -> FakeRobotLink:
    info = {
        "did": "did-1",
        "name": "DEEBOT T90 PRO OMNI",
        "class": device_class,
        "model": "DEEBOT T90 PRO OMNI",
        "ui_logic": "pascal_ww_h_pascalh5",
        "profile_supported": True,
    }
    if device_info is not None:
        info.update(device_info)
    return FakeRobotLink(
        simulated=simulated, device_class=device_class, device_info=info
    )


def _driver(
    link: FakeRobotLink | None,
    *,
    profile: str = "",
    settings: Settings | None = None,
) -> EcovacsDriver:
    return EcovacsDriver(
        settings if settings is not None else Settings(simulate=True),
        _ecovacs(profile),
        link=link,
    )


class StartedDriverTestCase(unittest.TestCase):
    """Runs one scenario against a started driver and always stops it."""

    def run_started(
        self,
        scenario,  # noqa: ANN001 - async callable(driver, link)
        *,
        link: FakeRobotLink | None = None,
        profile: str = "",
    ) -> None:
        async def wrapper() -> None:
            active_link = link if link is not None else _link()
            driver = _driver(active_link, profile=profile)
            await driver.start()
            try:
                await scenario(driver, active_link)
            finally:
                await driver.stop()

        asyncio.run(wrapper())


class IdentityTests(StartedDriverTestCase):
    def test_identity_and_capabilities_after_start(self) -> None:
        async def scenario(driver: EcovacsDriver, link: FakeRobotLink) -> None:
            identity = driver.identity
            self.assertEqual(identity.brand, BRAND_NAME)
            self.assertEqual(identity.name, "DEEBOT T90 PRO OMNI")
            self.assertEqual(identity.model, "DEEBOT T90 PRO OMNI")
            self.assertEqual(identity.device_class, "twunby")
            self.assertEqual(identity.device_id, "did-1")
            self.assertEqual(identity.ui_logic, "pascal_ww_h_pascalh5")
            self.assertTrue(identity.simulated)
            self.assertTrue(identity.profile_supported)
            # Brand-neutral model metadata, surfaced through /api/state device.
            self.assertEqual(identity.profile, "t90")
            self.assertEqual(identity.profile_label, "Ecovacs T90 (experimental service)")
            self.assertEqual(identity.protocol, "ecovacs-ngiot-v2")
            self.assertIs(identity.profile_verified, True)
            self.assertIs(driver.model, T90_MODEL)
            self.assertEqual(driver.profile.id, "t90")
            self.assertEqual(driver.profile.capabilities, driver.capabilities)
            self.assertEqual(
                driver.capabilities.motion.acts, frozenset(CANONICAL_DRIVE_ACTS)
            )
            self.assertEqual(driver.capabilities.motion.pulse_gap_s, 5.5)
            self.assertTrue(driver.capabilities.map.available)
            self.assertIsNotNone(driver.map_provider)
            self.assertIs(driver.events.link, link)

        self.run_started(scenario)

    def test_unknown_device_class_borrows_the_t90_model(self) -> None:
        # Neither the class nor the marketing model string identifies this robot.
        link = _link(
            device_class="mystery-class",
            device_info={"model": "MYSTERYBOT 2000"},
        )

        async def scenario(driver: EcovacsDriver, active_link: FakeRobotLink) -> None:
            self.assertIs(driver.model, T90_MODEL)
            self.assertEqual(driver.profile.id, "t90")
            self.assertFalse(driver.identity.profile_supported)
            # Borrowed fallback: the T90 generation is measured (profile_verified true) but
            # the gateway says it was NOT identified as this robot (profile_supported false).
            self.assertIs(driver.identity.profile_verified, True)
            self.assertEqual(
                driver.capabilities.as_dict(), T90_MODEL.capabilities(_ecovacs()).as_dict()
            )

        self.run_started(scenario, link=link)

    def test_model_string_matches_t90_even_with_an_unknown_class(self) -> None:
        # A renamed class still identifies itself in the model string (DeviceMatch model
        # pattern), so it is a real match, not a borrowed fallback.
        link = _link(
            device_class="renamed-class",
            device_info={"model": "DEEBOT T90 PRO OMNI"},
        )

        async def scenario(driver: EcovacsDriver, active_link: FakeRobotLink) -> None:
            self.assertIs(driver.model, T90_MODEL)
            self.assertEqual(driver.identity.profile, "t90")
            self.assertTrue(driver.identity.profile_supported)
            self.assertIs(driver.identity.profile_verified, True)

        self.run_started(scenario, link=link)

    def test_forced_legacy_model_is_selected(self) -> None:
        async def scenario(driver: EcovacsDriver, link: FakeRobotLink) -> None:
            self.assertIs(driver.model, LEGACY_MODEL)
            self.assertEqual(driver.profile.id, "legacy")
            self.assertTrue(driver.identity.profile_supported)
            self.assertIs(driver.identity.profile_verified, False)
            self.assertIn("UNVERIFIED", driver.identity.profile_label or "")
            self.assertEqual(driver.identity.protocol, "ecovacs-legacy")
            self.assertFalse(driver.capabilities.map.available)
            self.assertIsNone(driver.map_provider)

        self.run_started(scenario, profile="legacy")

    def test_settings_profile_forces_the_generation(self) -> None:
        # The brand-neutral ROBOT_PROFILE selector reaches the brand through Settings.profile.
        async def scenario() -> None:
            link = _link()
            driver = EcovacsDriver(
                Settings(simulate=True, profile="legacy"), _ecovacs(), link=link
            )
            self.assertEqual(driver.identity.profile, "legacy")  # provisional, before start
            await driver.start()
            try:
                self.assertIs(driver.model, LEGACY_MODEL)
                self.assertEqual(driver.identity.profile, "legacy")
                self.assertIs(driver.identity.profile_verified, False)
                self.assertTrue(driver.identity.profile_supported)
            finally:
                await driver.stop()

        asyncio.run(scenario())

    def test_unknown_forced_profile_fails_fast(self) -> None:
        with self.assertRaises(ValueError) as context:
            _driver(_link(), settings=Settings(simulate=True, profile="t900"))
        message = str(context.exception)
        self.assertIn("t900", message)
        self.assertIn("t90", message)
        self.assertIn("legacy", message)

    def test_provisional_identity_before_start(self) -> None:
        driver = EcovacsDriver(Settings(simulate=True), _ecovacs(), link=None)
        identity = driver.identity
        self.assertTrue(identity.simulated)
        self.assertEqual(identity.profile, "t90")
        self.assertIs(identity.profile_verified, True)
        self.assertTrue(identity.profile_supported)

    def test_stop_closes_the_link(self) -> None:
        async def scenario(driver: EcovacsDriver, link: FakeRobotLink) -> None:
            self.assertTrue(link.started)
            self.assertIsNotNone(driver.map_provider)

        async def wrapper() -> None:
            link = _link()
            driver = _driver(link)
            await driver.start()
            await scenario(driver, link)
            await driver.stop()
            self.assertTrue(link.stopped)
            self.assertFalse(link.started)
            self.assertIsNone(driver.map_provider)
            await driver.stop()  # idempotent

        asyncio.run(wrapper())


class LifecycleErrorTests(unittest.TestCase):
    def test_commands_before_start_raise_robot_command_error(self) -> None:
        driver = _driver(_link())

        async def scenario() -> None:
            with self.assertRaises(RobotCommandError):
                await driver.move("forward")
            with self.assertRaises(RobotCommandError):
                await driver.stop_motion()
            with self.assertRaises(RobotCommandError):
                await driver.go_home()
            with self.assertRaises(RobotCommandError):
                await driver.send_raw("getPos")

        asyncio.run(scenario())

    def test_link_start_failure_is_raised_and_torn_down(self) -> None:
        link = _link()
        link.start_error = RuntimeError("MQTT refused the session")
        driver = _driver(link)

        async def scenario() -> None:
            with self.assertRaises(RuntimeError) as context:
                await driver.start()
            self.assertIn("MQTT refused", str(context.exception))

        asyncio.run(scenario())
        self.assertTrue(link.stopped)
        self.assertIsNone(driver.events.link)

    def test_missing_credentials_fail_before_any_network(self) -> None:
        settings = Settings(simulate=False)
        ecovacs = EcovacsSettings(
            email="",
            password="",
            country="DE",
            device=None,
            force_class="twunby",
            profile="",
            client_id_file=Path("/tmp/ecovacs-driver-test-id"),
            turn_rate_deg_s=51.4,
        )
        driver = EcovacsDriver(settings, ecovacs, link=None)

        async def scenario() -> None:
            with self.assertRaises(RuntimeError) as context:
                await driver.start()
            self.assertIn("ECOVACS_EMAIL", str(context.exception))

        asyncio.run(scenario())


class MovePayloadTests(StartedDriverTestCase):
    def test_t90_move_payloads(self) -> None:
        async def scenario(driver: EcovacsDriver, link: FakeRobotLink) -> None:
            await driver.move("forward")
            self.assertEqual(link.sent[-1], ("move", {"act": "forward"}))
            await driver.move("forward", heading=45)
            self.assertEqual(link.sent[-1], ("move", {"act": "forward"}))
            await driver.move("backward")
            self.assertEqual(link.sent[-1], ("move", {"act": "backward"}))
            await driver.move("turnLeft", heading=178)
            self.assertEqual(link.sent[-1], ("move", {"act": "turnLeft", "a": 178}))
            await driver.move("turnLeft")
            self.assertEqual(link.sent[-1], ("move", {"act": "turnLeft", "a": 0}))
            await driver.begin_turn("left", degrees=30, heading=178)
            self.assertEqual(link.sent[-1], ("move", {"act": "turnLeft", "a": 178}))
            await driver.begin_turn("right", degrees=30)
            self.assertEqual(link.sent[-1], ("move", {"act": "turnRight", "a": 0}))
            await driver.end_turn()
            self.assertEqual(link.sent[-1], ("move", {"act": "stop"}))
            await driver.stop_motion()
            self.assertEqual(link.sent[-1], ("move", {"act": "stop"}))

        self.run_started(scenario)

    def test_exact_turn_receives_degrees_and_needs_no_end_send(self) -> None:
        async def scenario(driver: EcovacsDriver, link: FakeRobotLink) -> None:
            driver._capabilities = replace(driver.capabilities,
                motion=replace(driver.capabilities.motion, turn_style="instant"))
            await driver.begin_turn("right", degrees=42.5, heading=178)
            self.assertEqual(link.sent, [("move", {"act": "turnRight", "a": 42.5})])
            await driver.end_turn()
            self.assertEqual(len(link.sent), 1)
        self.run_started(scenario)

    def test_stop_is_independent_of_ordinary_drive_acts(self) -> None:
        async def scenario(driver: EcovacsDriver, link: FakeRobotLink) -> None:
            driver._capabilities = replace(driver.capabilities,
                motion=replace(driver.capabilities.motion, acts=frozenset()))
            await driver.stop_motion()
            self.assertEqual(link.sent, [("move", {"act": "stop"})])
        self.run_started(scenario)

    def test_invalid_angle_never_sends(self) -> None:
        async def scenario(driver: EcovacsDriver, link: FakeRobotLink) -> None:
            for angle in (0, -1, 361, float("nan"), float("inf")):
                with self.assertRaises(ValueError):
                    await driver.begin_turn("left", degrees=angle)
            self.assertEqual(link.sent, [])
        self.run_started(scenario)

    def test_point_cleaning_cannot_be_mistaken_for_navigation(self) -> None:
        async def scenario(driver: EcovacsDriver, link: FakeRobotLink) -> None:
            self.assertTrue(driver.capabilities.point_cleaning)
            self.assertFalse(driver.capabilities.point_navigation)
            self.assertEqual(driver.capabilities.stop_cleaning_effect, "return")
            with self.assertRaises(UnsupportedCommand):
                await driver.navigate_to_point(1, 2)
            self.assertEqual(link.sent, [])
        self.run_started(scenario)

    def test_legacy_move_payloads_have_no_a_field(self) -> None:
        async def scenario(driver: EcovacsDriver, link: FakeRobotLink) -> None:
            await driver.move("turnLeft", heading=178)
            self.assertEqual(link.sent[-1], ("move", {"act": "SpinLeft"}))
            await driver.move("turnRight", heading=178)
            self.assertEqual(link.sent[-1], ("move", {"act": "SpinRight"}))
            await driver.move("turnAround", heading=178)
            self.assertEqual(link.sent[-1], ("move", {"act": "trunAround"}))
            await driver.begin_turn("left", degrees=30, heading=178)
            self.assertEqual(link.sent[-1], ("move", {"act": "SpinLeft"}))
            await driver.end_turn()
            self.assertEqual(link.sent[-1], ("move", {"act": "stop"}))

        self.run_started(scenario, profile="legacy")

    def test_unknown_act_and_direction_are_value_errors(self) -> None:
        async def scenario(driver: EcovacsDriver, link: FakeRobotLink) -> None:
            with self.assertRaises(ValueError):
                await driver.move("warp")
            with self.assertRaises(ValueError):
                await driver.begin_turn("sideways", degrees=30)
            self.assertEqual(link.sent, [])

        self.run_started(scenario)


class CommandPayloadTests(StartedDriverTestCase):
    def test_exact_payloads(self) -> None:
        async def scenario(driver: EcovacsDriver, link: FakeRobotLink) -> None:
            await driver.go_home()
            self.assertEqual(link.sent[-1], ("charge", {"act": "go"}))
            await driver.clean_at_point(3200, 1800)
            self.assertEqual(
                link.sent[-1],
                (
                    "clean_V2",
                    {
                        "act": "start",
                        "content": {"type": "mapPoint", "value": "3200,1800"},
                    },
                ),
            )
            await driver.clean_rooms(["1", "2"], count=2)
            self.assertEqual(
                link.sent[-1],
                (
                    "clean_V2",
                    {
                        "act": "start",
                        "content": {"type": "freeClean", "value": "2,1;2,2"},
                    },
                ),
            )
            await driver.start_clean()
            self.assertEqual(
                link.sent[-1],
                ("clean_V2", {"act": "start", "content": {"type": "auto"}}),
            )
            await driver.set_work_mode("mop")
            self.assertEqual(link.sent[-1], ("setWorkMode", {"workMode": "mop"}))
            await driver.stop_cleaning()
            self.assertEqual(
                link.sent[-1],
                (
                    "clean_V2",
                    {"act": "stop_and_return", "content": {"type": ""}},
                ),
            )

        self.run_started(scenario)

    def test_legacy_stop_cleaning_falls_back_to_go_home(self) -> None:
        async def scenario(driver: EcovacsDriver, link: FakeRobotLink) -> None:
            await driver.stop_cleaning()
            self.assertEqual(link.sent[-1], ("charge", {"act": "go"}))

        self.run_started(scenario, profile="legacy")

    def test_legacy_goto_and_room_cleaning_are_unsupported(self) -> None:
        async def scenario(driver: EcovacsDriver, link: FakeRobotLink) -> None:
            with self.assertRaises(UnsupportedCommand):
                await driver.clean_at_point(100, 200)
            with self.assertRaises(UnsupportedCommand):
                await driver.clean_rooms(["1"])
            self.assertIsNone(driver.map_provider)
            # Auto cleaning is declared by the legacy profile and still goes out.
            await driver.start_clean()
            self.assertEqual(
                link.sent[-1],
                ("clean_V2", {"act": "start", "content": {"type": "auto"}}),
            )

        self.run_started(scenario, profile="legacy")


class CommandResultTests(StartedDriverTestCase):
    def test_direct_envelope_is_decoded(self) -> None:
        async def scenario(driver: EcovacsDriver, link: FakeRobotLink) -> None:
            link.responses["getPos"] = DIRECT_OK
            result = await driver.send_raw("getPos", ["deebotPos"])
            self.assertEqual(result.rcp, "getPos")
            self.assertEqual(result.body, ["deebotPos"])
            self.assertEqual(result.code, 0)
            self.assertEqual(result.message, "ok")
            self.assertTrue(result.ok)
            self.assertEqual(result.reply, DIRECT_OK)
            self.assertEqual(
                result.as_log_entry(),
                {"rcp": "getPos", "body": ["deebotPos"], "code": 0},
            )

        self.run_started(scenario)

    def test_wrapped_envelope_is_decoded(self) -> None:
        async def scenario(driver: EcovacsDriver, link: FakeRobotLink) -> None:
            link.responses["move"] = WRAPPED_ERROR
            result = await driver.move("forward")
            self.assertEqual(result.code, 20004)
            self.assertEqual(result.message, "unkown act type")
            self.assertFalse(result.ok)
            self.assertEqual(result.reply, WRAPPED_ERROR)

        self.run_started(scenario)

    def test_link_failure_becomes_robot_command_error(self) -> None:
        async def scenario(driver: EcovacsDriver, link: FakeRobotLink) -> None:
            link.errors["move"] = RuntimeError("mqtt connection lost")
            with self.assertRaises(RobotCommandError) as context:
                await driver.move("forward")
            self.assertIn("mqtt connection lost", str(context.exception))

        self.run_started(scenario)


class CloudLinkTransportTests(unittest.TestCase):
    """An empty raw_response means the command never reached the robot, not "code 0"."""

    class _DeadDevice:
        async def execute_command(self, command):  # noqa: ANN001 - duck-typed deebot Device
            return {}

    def test_send_raises_on_an_empty_reply(self) -> None:
        async def scenario() -> None:
            link = CloudLink(_ecovacs())
            link._device = self._DeadDevice()  # noqa: SLF001 - injection point under test
            with self.assertRaises(RuntimeError) as context:
                await link.send("move", {"act": "forward"})
            self.assertIn("no reply", str(context.exception))

        asyncio.run(scenario())

    def test_send_typed_raises_on_an_empty_reply(self) -> None:
        async def scenario() -> None:
            link = CloudLink(_ecovacs())
            link._device = self._DeadDevice()  # noqa: SLF001
            with self.assertRaises(RuntimeError) as context:
                await link.send_typed("getPos")
            self.assertIn("no reply", str(context.exception))
            self.assertIn("getPos", str(context.exception))

        asyncio.run(scenario())


class RefreshStateTests(StartedDriverTestCase):
    """The motion tracker's live read: typed getPos + getWorkState, error tolerant."""

    def test_refresh_state_reads_pose_and_work_state_through_typed_commands(self) -> None:
        async def scenario(driver: EcovacsDriver, link: FakeRobotLink) -> None:
            await driver.refresh_state()
            self.assertEqual(
                [rcp for rcp, _ in link.sent_typed], ["getPos", "getWorkState"]
            )
            self.assertEqual([body for _, body in link.sent_typed], [None, None])
            self.assertEqual(
                link.sent, [], "a typed read must not go through the raw command path"
            )

        self.run_started(scenario)

    def test_refresh_state_normalizes_explicit_idle_without_sdk_event(self) -> None:
        from server.robot import StateEvent
        async def scenario(driver, link):
            observed = []
            async def receive(event):
                observed.append(event.state)
            driver.events.on(StateEvent, receive)
            await driver.refresh_state()
            self.assertEqual(observed, [], "success without a reading is not evidence")
            for code, data, expected in [
                (0, {"robotState": {"state": "idle"}, "stationState": {"state": "idle"}}, ["idle"]),
                (0, {"robotState": {"state": "idle"}, "stationState": {"state": "goCharging"}}, []),
                (0, {"robotState": {"state": "idle"}, "stationState": {"state": "idle"}, "paused": 1}, []),
                (5, {"robotState": {"state": "idle"}, "stationState": {"state": "idle"}}, []),
                (0, {"stationState": {"state": "idle"}}, []),
            ]:
                observed.clear()
                link.typed_responses["getWorkState"] = {"resp": {"body": {"code": code, "data": data}}}
                await driver.refresh_state()
                self.assertEqual(observed, expected)
        self.run_started(scenario)

    def test_refresh_state_tolerates_a_work_state_failure(self) -> None:
        async def scenario(driver: EcovacsDriver, link: FakeRobotLink) -> None:
            # The work-state read is best effort: the pose still refreshed.
            link.errors["getWorkState"] = TimeoutError("no reply")
            await driver.refresh_state()
            self.assertEqual(
                [rcp for rcp, _ in link.sent_typed], ["getPos", "getWorkState"]
            )

        self.run_started(scenario)

    def test_refresh_state_raises_when_the_pose_read_fails(self) -> None:
        async def scenario(driver: EcovacsDriver, link: FakeRobotLink) -> None:
            # A failing getPos must not be masked by a working getWorkState: the tracker has
            # to see "no pose update", not a successful refresh that settled on a stale pose.
            link.errors["getPos"] = TimeoutError("no reply")
            with self.assertRaises(RobotCommandError) as context:
                await driver.refresh_state()
            self.assertIn("refresh_state failed", str(context.exception))
            self.assertIn("getPos", str(context.exception))

        self.run_started(scenario)

    def test_refresh_state_before_start_is_a_command_error(self) -> None:
        async def scenario() -> None:
            driver = _driver(_link())
            with self.assertRaises(RobotCommandError):
                await driver.refresh_state()

        asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()
