"""Offline conformance for two deliberately different adapter implementations."""
import asyncio
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from deebot_client.events import BatteryEvent as NativeBatteryEvent
from server.brands.ecovacs.driver import EcovacsDriver
from server.config import Settings
from server.contracts import Caller, ControlRequest
from server.hub import RobotHub
from support import wait_until
from server.robot import PositionsEvent, UnsupportedCommand
from adapter_conformance import RecordingEcovacsLink, StrictAdapter, check_adapter


class AdapterConformanceTests(unittest.IsolatedAsyncioTestCase):
    async def test_different_protocol_adapter(self):
        driver = StrictAdapter()
        async def early():
            pass  # StrictAdapter emits from start, after pre-start subscription.
        await check_adapter(self, driver, lambda: driver.native, early)

    async def test_ecovacs_over_strict_recording_link(self):
        link = RecordingEcovacsLink()
        driver = EcovacsDriver(Settings(simulate=True), link=link)
        async def early():
            await link.emit(NativeBatteryEvent(61))
        await check_adapter(self, driver, lambda: link.sent, early)

    async def test_exact_angle_and_native_coordinate_conversion(self):
        driver = StrictAdapter()
        await driver.start()
        try:
            await driver.begin_turn("left", degrees=37.5, heading=178)
            self.assertEqual(driver.native[-1][1], {"direction": "left", "degrees": 37.5})
            received = []
            async def pose(event):
                received.append(event.positions[0])
            unsubscribe = driver.events.on(PositionsEvent, pose)
            await driver.publish_native_pose(12.5, -8, 45)
            unsubscribe()
            self.assertEqual((received[0].x, received[0].y, received[0].a), (125, -80, 45))
            await driver.navigate_to_point(125, -80)
            self.assertEqual(driver.native[-1][1], {"x_cm": 12.5, "y_cm": -8})
            await driver.clean_rooms(["west/01"])
            self.assertEqual(driver.commands[-1][1], (["west/01"],))
            self.assertEqual(driver.map_provider.scene["rooms"][0]["id"], "west/01")
            before = list(driver.native)
            with self.assertRaises(UnsupportedCommand):
                await driver.clean_at_point(1, 2)
            self.assertEqual(driver.native, before)
        finally:
            await driver.stop()

    async def test_failed_start_releases_native_link_and_subscriptions(self):
        for failure in (RuntimeError("start failed"), asyncio.CancelledError()):
            link = RecordingEcovacsLink()
            link.start_error = failure
            driver = EcovacsDriver(Settings(simulate=True), link=link)
            with self.assertRaises(type(failure)):
                await driver.start()
            self.assertTrue(link.stopped)
            self.assertEqual(link.sent, [])
            self.assertTrue(all(not handlers for handlers in link._handlers.values()))

    async def test_strict_adapter_failed_start_releases_resources(self):
        driver = StrictAdapter()
        driver.start_error = RuntimeError("initialization failed")
        source = driver.events
        with self.assertRaises(RuntimeError):
            await driver.start()
        self.assertTrue(driver.stopped)
        self.assertIs(driver.events, source)
        self.assertEqual(driver.native, [])

    async def test_failed_post_connect_initialization_also_closes_link(self):
        link = RecordingEcovacsLink()
        driver = EcovacsDriver(Settings(simulate=True), link=link)
        with patch.object(driver, "_apply_connection", side_effect=ValueError("invalid identity")):
            with self.assertRaises(ValueError):
                await driver.start()
        self.assertTrue(link.stopped)
        self.assertIsNone(driver.map_provider)
        self.assertTrue(all(not handlers for handlers in link._handlers.values()))

    async def test_missing_native_code_is_unknown_and_rejection_is_explicit(self):
        link = RecordingEcovacsLink()
        driver = EcovacsDriver(Settings(simulate=True), link=link)
        await driver.start()
        try:
            for reply, expected in (({}, "unknown"), ({"body": {"code": 20004}}, "rejected")):
                link.responses["move"] = reply
                result = await driver.move("forward")
                self.assertEqual(result.acknowledgement, expected)
                self.assertFalse(result.ok)
        finally:
            await driver.stop()

    async def test_different_adapter_through_shared_service_and_http(self):
        from asgi_client import ASGIClient
        from server.main import app, holder
        driver = StrictAdapter()
        with tempfile.TemporaryDirectory() as directory:
            hub = RobotHub(Settings(brand="conformance", simulate=True, allow_unverified=True, map_cache_dir=Path(directory)), driver=driver)
            try:
                caller = Caller(id="adapter-test")
                await hub.connect(caller)
                await hub.get_map()
                observation = await hub.observe()
                payload = dict(request_id="native-cm-navigation", operation="navigate_to",
                    arguments={"x": 125, "y": 80}, expected_instance_id=observation.instance_id,
                    expected_connection_generation=observation.connection_generation,
                    expected_map_revision=observation.map.model_dump())
                with patch.object(holder, "hub", hub):
                    client = ASGIClient(app)
                    response = await client.post("/api/preview", json=payload,
                                                 headers={"X-Robot-Caller": caller.id})
                    self.assertEqual(response.status_code, 200, response.body)
                    self.assertFalse(response.json()["dispatches"])
                    self.assertEqual(driver.native, [])
                    await hub.take_control(caller, ControlRequest())
                    response = await client.post("/api/actions", json=payload,
                                                 headers={"X-Robot-Caller": caller.id})
                    self.assertEqual(response.status_code, 202, response.body)
                    self.assertTrue(await wait_until(lambda: bool(driver.native)))
                    self.assertEqual(driver.native[0], ("navigate_to_point", {"x_cm": 12.5, "y_cm": 8}))
                    wrong_effect = {**payload, "request_id": "wrong-effect", "operation": "clean_at_point"}
                    response = await client.post("/api/preview", json=wrong_effect,
                                                 headers={"X-Robot-Caller": caller.id})
                    self.assertEqual(response.status_code, 400, response.body)
                    self.assertEqual(response.json()["error"]["code"], "unsupported")
            finally:
                await hub.close()

    async def test_recording_links_reject_unrecognized_commands(self):
        link = RecordingEcovacsLink()
        with self.assertRaises(AssertionError):
            await link.send("invented-command")
        driver = StrictAdapter()
        with self.assertRaises(UnsupportedCommand):
            await driver._command("invented-command", (), {}, {})
        self.assertEqual(link.sent, [])
        self.assertEqual(driver.native, [])
