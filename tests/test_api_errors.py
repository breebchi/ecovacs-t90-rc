"""HTTP status mapping for unsupported commands.

The API must answer 400 (not 500) when a robot does not support a request: the hub raises
UnsupportedCommand / ValueError for a missing capability or an out-of-range count, and every
command route translates that. These tests drive the real route functions against a real
RobotHub with a FakeDriver, so no server process or network is involved.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fastapi import HTTPException  # noqa: E402

# Importing the API module runs load_env_file(), which fills os.environ from the repo .env.
# The unit suite must stay hermetic (test_env asserts on a clean environment), so snapshot
# the real process environment and restore it immediately after the import side effect.
_ENV_SNAPSHOT = dict(os.environ)
from server import main  # noqa: E402
os.environ.clear()
os.environ.update(_ENV_SNAPSHOT)

# server.main configures app logging at import time; the unit suite stays quiet.
import logging  # noqa: E402

logging.getLogger().setLevel(logging.WARNING)
from server.config import Settings  # noqa: E402
from server.hub import RobotHub  # noqa: E402
from server.robot import (  # noqa: E402
    CleaningCapabilities,
    MotionCapabilities,
    RobotCapabilities,
)
from support import FakeDriver  # noqa: E402


class ApiErrorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self._previous_hub = main.holder.hub

    def tearDown(self) -> None:
        main.holder.hub = self._previous_hub

    def _run(self, capabilities: RobotCapabilities, action) -> object:  # noqa: ANN001
        async def scenario() -> object:
            settings = Settings(
                simulate=False, map_cache_dir=Path(self.tmp.name)
            )
            driver = FakeDriver(capabilities=capabilities)
            hub = RobotHub(settings, driver=driver)
            await hub.start()
            main.holder.hub = hub
            try:
                return await action(hub, driver)
            finally:
                main.holder.hub = self._previous_hub
                await hub.close()

        return asyncio.run(scenario())

    def test_goto_without_spot_cleaning_is_400(self) -> None:
        capabilities = RobotCapabilities(
            cleaning=CleaningCapabilities(clean_types=frozenset({"auto"}))
        )

        async def action(hub: RobotHub, driver: FakeDriver) -> None:
            with self.assertRaises(HTTPException) as context:
                await main.api_goto(main.GotoRequest(x=10, y=20))
            self.assertEqual(context.exception.status_code, 400)
            self.assertIn("point", context.exception.detail)
            self.assertEqual(driver.calls("go_to_point"), [])

        self._run(capabilities, action)

    def test_rooms_without_room_cleaning_is_400(self) -> None:
        capabilities = RobotCapabilities(
            cleaning=CleaningCapabilities(clean_types=frozenset({"auto"}))
        )

        async def action(hub: RobotHub, driver: FakeDriver) -> None:
            with self.assertRaises(HTTPException) as context:
                await main.api_rooms(main.RoomsRequest(rooms=[1], count=1))
            self.assertEqual(context.exception.status_code, 400)
            self.assertIn("rooms", context.exception.detail)

        self._run(capabilities, action)

    def test_rooms_count_above_the_capability_is_400(self) -> None:
        capabilities = RobotCapabilities(
            cleaning=CleaningCapabilities(room_count_max=1)
        )

        async def action(hub: RobotHub, driver: FakeDriver) -> None:
            with self.assertRaises(HTTPException) as context:
                await main.api_rooms(main.RoomsRequest(rooms=[1], count=3))
            self.assertEqual(context.exception.status_code, 400)
            self.assertIn("between 1 and 1", context.exception.detail)

        self._run(capabilities, action)

    def test_clean_without_auto_cleaning_is_400(self) -> None:
        capabilities = RobotCapabilities(
            cleaning=CleaningCapabilities(clean_types=frozenset({"rooms"}))
        )

        async def action(hub: RobotHub, driver: FakeDriver) -> None:
            with self.assertRaises(HTTPException) as context:
                await main.api_clean()
            self.assertEqual(context.exception.status_code, 400)

        self._run(capabilities, action)

    def test_drive_act_not_in_the_capabilities_is_400(self) -> None:
        capabilities = RobotCapabilities(
            motion=MotionCapabilities(acts=frozenset({"forward", "stop"}))
        )

        async def action(hub: RobotHub, driver: FakeDriver) -> None:
            with self.assertRaises(HTTPException) as context:
                await main.api_drive("backward")
            self.assertEqual(context.exception.status_code, 400)
            self.assertIn("backward", context.exception.detail)
            # stop is always supported by this robot and goes through.
            response = await main.api_drive("stop")
            self.assertTrue(response["ok"])
            self.assertEqual(driver.method_names(), ["stop_motion"])

        self._run(capabilities, action)

    def test_raw_without_the_raw_capability_is_400(self) -> None:
        capabilities = RobotCapabilities(raw_commands=False)

        async def action(hub: RobotHub, driver: FakeDriver) -> None:
            with self.assertRaises(HTTPException) as context:
                await main.api_raw(main.RawRequest(rcp="getPos"))
            self.assertEqual(context.exception.status_code, 400)
            self.assertIn("raw commands", context.exception.detail)

        self._run(capabilities, action)

    # -- model-family API contract ---------------------------------------------------
    def test_api_brands_lists_the_ecovacs_family(self) -> None:
        async def scenario() -> tuple[int, dict]:
            response = await main.api_brands()
            return response.status_code, json.loads(response.body)

        status_code, payload = asyncio.run(scenario())
        self.assertEqual(status_code, 200)
        brands = {entry["name"]: entry for entry in payload["brands"]}
        self.assertIn("ecovacs", brands)
        ecovacs = brands["ecovacs"]
        self.assertEqual(ecovacs["display_name"], "Ecovacs")
        self.assertIs(ecovacs["supports_simulation"], True)
        models = {model["id"]: model for model in ecovacs["models"]}
        self.assertEqual(list(models), ["t90", "legacy"])  # matching order
        for model in models.values():
            self.assertEqual(
                set(model),
                {"id", "label", "protocol", "verified", "note", "match", "capabilities"},
            )
            self.assertIsInstance(model["capabilities"], dict)
            self.assertTrue(model["capabilities"])
            self.assertIn("drive", model["capabilities"])
        self.assertIs(models["t90"]["verified"], True)
        self.assertEqual(models["t90"]["protocol"], "ecovacs-ngiot-v2")
        self.assertIn("twunby", models["t90"]["match"]["device_classes"])
        self.assertIn("t90", models["t90"]["match"]["model_patterns"])
        self.assertIs(models["legacy"]["verified"], False)
        self.assertEqual(models["legacy"]["protocol"], "ecovacs-legacy")
        self.assertIn("UNVERIFIED", models["legacy"]["label"])
        self.assertEqual(
            models["legacy"]["match"],
            {"device_classes": [], "model_patterns": []},
        )

    def _state_from_simulated_ecovacs(self, settings: Settings) -> dict:
        from server.brands.ecovacs.driver import EcovacsDriver

        async def scenario() -> dict:
            driver = EcovacsDriver(settings)
            hub = RobotHub(settings, driver=driver)
            await hub.start()
            main.holder.hub = hub
            try:
                response = await main.api_state()
                return json.loads(response.body)
            finally:
                main.holder.hub = self._previous_hub
                await hub.close()

        return asyncio.run(scenario())

    def test_state_reports_the_simulated_model_profile(self) -> None:
        settings = Settings(simulate=True, map_cache_dir=Path(self.tmp.name))
        state = self._state_from_simulated_ecovacs(settings)
        self.assertIs(state["simulated"], True)
        device = state["device"]
        self.assertEqual(device["brand"], "ecovacs")
        self.assertEqual(device["profile"], "t90")
        self.assertEqual(device["profile_label"], "Ecovacs T90 (measured)")
        self.assertEqual(device["protocol"], "ecovacs-ngiot-v2")
        self.assertIs(device["profile_verified"], True)
        self.assertIs(device["profile_supported"], True)
        self.assertTrue(state["capabilities"]["map"]["available"])

    def test_state_reports_the_forced_legacy_profile(self) -> None:
        settings = Settings(
            simulate=True, profile="legacy", map_cache_dir=Path(self.tmp.name)
        )
        state = self._state_from_simulated_ecovacs(settings)
        device = state["device"]
        self.assertEqual(device["profile"], "legacy")
        self.assertIn("UNVERIFIED", device["profile_label"])
        self.assertEqual(device["protocol"], "ecovacs-legacy")
        self.assertIs(device["profile_verified"], False)
        self.assertIs(device["profile_supported"], True)  # forced selection
        self.assertFalse(state["capabilities"]["map"]["available"])
        self.assertEqual(
            state["capabilities"]["cleaning"]["clean_types"], ["auto"]
        )

    def test_mode_not_in_the_capabilities_is_400(self) -> None:
        capabilities = RobotCapabilities(
            cleaning=CleaningCapabilities(work_modes=frozenset({"vacuum"}))
        )

        async def action(hub: RobotHub, driver: FakeDriver) -> None:
            with self.assertRaises(HTTPException) as context:
                await main.api_mode(main.ModeRequest(mode="mop"))
            self.assertEqual(context.exception.status_code, 400)
            self.assertIn("mop", context.exception.detail)

        self._run(capabilities, action)


if __name__ == "__main__":
    unittest.main()
