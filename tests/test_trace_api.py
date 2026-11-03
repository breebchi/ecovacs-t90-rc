"""HTTP-level tests for `GET /api/trace` (read-only, GET only).

Drives the real route function against a real `RobotHub` with a `FakeDriver`, like
`tests/test_api_errors.py`: no server process, no robot, no network. Only the response shape
and status mapping are pinned here; the hub-level cache/incremental behaviour is covered by
`tests/test_m6_hub.py`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

# Importing the API module runs load_env_file(); keep the unit suite hermetic, like
# test_api_errors.py does.
_ENV_SNAPSHOT = dict(os.environ)
from server import main  # noqa: E402

os.environ.clear()
os.environ.update(_ENV_SNAPSHOT)
logging.getLogger().setLevel(logging.WARNING)

from server.config import Settings  # noqa: E402
from server.hub import RobotHub  # noqa: E402
from server.robot import (  # noqa: E402
    AutomationCapabilities,
    CleanTrace,
    MissionReadout,
    RobotCapabilities,
    TracePoint,
)
from support import FakeDriver  # noqa: E402


def _body(response) -> dict:  # noqa: ANN001 - fastapi JSONResponse
    return json.loads(response.body)


def _trace(total: int, *, clean_id: str = "c1") -> CleanTrace:
    return CleanTrace(
        mid="fake-map",
        clean_id=clean_id,
        total_count=total,
        points=tuple(TracePoint(x=index, y=index, connected=index % 3 != 0) for index in range(total)),
    )


class TraceRouteTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self._previous_hub = main.holder.hub
        main.holder.hub = None

    def tearDown(self) -> None:
        main.holder.hub = self._previous_hub

    def test_disconnected_gateway_answers_503_with_empty_points(self) -> None:
        response = asyncio.run(main.api_trace(refresh=False))
        self.assertEqual(response.status_code, 503)
        body = _body(response)
        self.assertEqual(body["points"], [])
        self.assertEqual(body["total"], 0)
        self.assertIn("not connected", body["error"])

    def test_supported_robot_serves_the_cached_trace(self) -> None:
        async def scenario() -> None:
            capabilities = RobotCapabilities(
                automation=AutomationCapabilities(schedules=True, plans=True, trace=True)
            )
            driver = FakeDriver(capabilities=capabilities)
            driver.mission = MissionReadout(trigger="app", trace=_trace(3))
            hub = RobotHub(Settings(simulate=False), driver=driver)
            await hub.start()
            main.holder.hub = hub
            try:
                response = await main.api_trace(refresh=False)
                self.assertEqual(response.status_code, 200)
                body = _body(response)
                self.assertEqual(body["clean_id"], "c1")
                self.assertEqual(body["mid"], "fake-map")
                self.assertEqual(body["total"], 3)
                self.assertEqual(body["points"], [[0, 0, 0], [1, 1, 1], [2, 2, 1]])
                self.assertIsNone(body["error"])
                self.assertIsInstance(body["updated"], (int, float))
                reads = driver.mission_reads
                await main.api_trace(refresh=False)
                self.assertEqual(driver.mission_reads, reads, "GET must be cache-only")
            finally:
                main.holder.hub = self._previous_hub
                await hub.close()

        asyncio.run(scenario())

    def test_refresh_forces_one_read(self) -> None:
        async def scenario() -> None:
            capabilities = RobotCapabilities(
                automation=AutomationCapabilities(schedules=True, plans=True, trace=True)
            )
            driver = FakeDriver(capabilities=capabilities)
            driver.mission = MissionReadout(trigger="app", trace=_trace(2))
            hub = RobotHub(Settings(simulate=False), driver=driver)
            await hub.start()
            main.holder.hub = hub
            try:
                first = _body(await main.api_trace(refresh=False))
                self.assertEqual(first["total"], 2)
                driver.mission = MissionReadout(trigger="app", trace=_trace(4, clean_id="c2"))
                cached = _body(await main.api_trace(refresh=False))
                self.assertEqual(cached["total"], 2, "a plain GET must not read the robot")
                refreshed = _body(await main.api_trace(refresh=True))
                self.assertEqual(refreshed["total"], 4)
                self.assertEqual(refreshed["clean_id"], "c2")
                self.assertIsNone(driver.mission_previous_traces[-1])
            finally:
                main.holder.hub = self._previous_hub
                await hub.close()

        asyncio.run(scenario())

    def test_profile_without_the_trace_capability_answers_409(self) -> None:
        async def scenario() -> None:
            driver = FakeDriver(capabilities=RobotCapabilities(), map_provider=None)
            hub = RobotHub(Settings(simulate=False), driver=driver)
            await hub.start()
            main.holder.hub = hub
            try:
                response = await main.api_trace(refresh=False)
                self.assertEqual(response.status_code, 409)
                body = _body(response)
                self.assertEqual(body["points"], [])
                self.assertEqual(body["error"], "not supported by this robot")
            finally:
                main.holder.hub = self._previous_hub
                await hub.close()

        asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()
