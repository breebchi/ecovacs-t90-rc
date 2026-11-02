"""Tests for the gateway's map loader and disk cache.

The robot replies are the synthetic `simmaps` fixtures, so these tests exercise the same
base64+zstd path as the T90 without committing a real floor plan.
"""

from __future__ import annotations

import asyncio
import copy
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from server import simmaps  # noqa: E402
from server.map_service import MapService, MapServiceError  # noqa: E402


def _cached(**changes: object) -> dict:
    reply = copy.deepcopy(simmaps.cached_map_info_reply())
    reply["body"]["data"]["info"][0].update(changes)
    return reply


class FakeRobot:
    def __init__(self, cached: dict | None = None) -> None:
        self.cached = cached or simmaps.cached_map_info_reply()
        self.calls: list[str] = []
        self.fail = False

    async def send_map(self, rcp: str, body: object = None) -> dict:
        self.calls.append(rcp)
        if self.fail:
            return {"body": {"code": 20003, "msg": "rcp not support"}}
        if rcp == "getCachedMapInfo":
            return self.cached
        if rcp == "getMapInfo_V2":
            return simmaps.map_info_reply()
        if rcp == "getMapSet_V2":
            set_type = (body or {}).get("type", "ar") if isinstance(body, dict) else "ar"
            return simmaps.map_set_reply(set_type)
        raise AssertionError(f"unexpected RCP {rcp}")


class MapServiceTests(unittest.TestCase):
    def test_builds_scene_from_the_two_payloads(self) -> None:
        async def run() -> None:
            with tempfile.TemporaryDirectory() as directory:
                robot = FakeRobot()
                service = MapService(Path(directory), robot.send_map)
                scene = await service.ensure()
                self.assertEqual(scene["mid"], simmaps.SIM_MID)
                self.assertEqual(scene["name"], simmaps.SIM_NAME)
                self.assertEqual(scene["bounds"]["width"], 8000)
                self.assertEqual(scene["counts"], {
                    "outline_entries": 1,
                    "room_polygons": 2,
                    "blockline_polygons": 2,
                    "rooms": 2,
                })
                self.assertEqual(
                    [(room["id"], room["name"]) for room in scene["rooms"]],
                    [(1, "Living room"), (2, "Kitchen")],
                )
                self.assertEqual(len(scene["layers"]["outline"][0]["points"]), 5)
                self.assertTrue(scene["layers"]["room"][0]["closed"])
                self.assertEqual(scene["source"], "live")
                self.assertEqual(
                    robot.calls,
                    ["getCachedMapInfo", "getMapInfo_V2", "getMapSet_V2"],
                )

        asyncio.run(run())

    def test_memory_cache_avoids_refetching_geometry(self) -> None:
        async def run() -> None:
            with tempfile.TemporaryDirectory() as directory:
                robot = FakeRobot()
                service = MapService(Path(directory), robot.send_map)
                first = await service.ensure()
                second = await service.ensure()
                self.assertEqual(first["mid"], second["mid"])
                self.assertEqual(second["source"], "memory")
                # getCachedMapInfo is re-read to check the revision; geometry is not.
                self.assertEqual(robot.calls.count("getMapInfo_V2"), 1)
                self.assertEqual(robot.calls.count("getMapSet_V2"), 1)

        asyncio.run(run())

    def test_disk_cache_survives_a_new_service(self) -> None:
        async def run() -> None:
            with tempfile.TemporaryDirectory() as directory:
                robot = FakeRobot()
                await MapService(Path(directory), robot.send_map).ensure()
                fresh_robot = FakeRobot()
                service = MapService(Path(directory), fresh_robot.send_map)
                scene = await service.ensure()
                self.assertEqual(scene["source"], "disk")
                self.assertNotIn("getMapInfo_V2", fresh_robot.calls)
                self.assertNotIn("getMapSet_V2", fresh_robot.calls)

        asyncio.run(run())

    def test_revision_change_invalidates_the_cache(self) -> None:
        async def run() -> None:
            with tempfile.TemporaryDirectory() as directory:
                robot = FakeRobot()
                service = MapService(Path(directory), robot.send_map)
                await service.ensure()
                robot.cached = _cached(mts=simmaps.SIM_MTS + 1)
                scene = await service.ensure()
                self.assertEqual(scene["source"], "live")
                self.assertEqual(robot.calls.count("getMapInfo_V2"), 2)

        asyncio.run(run())

    def test_refresh_bypasses_both_caches(self) -> None:
        async def run() -> None:
            with tempfile.TemporaryDirectory() as directory:
                robot = FakeRobot()
                service = MapService(Path(directory), robot.send_map)
                await service.ensure()
                scene = await service.ensure(refresh=True)
                self.assertEqual(scene["source"], "live")
                self.assertEqual(robot.calls.count("getMapInfo_V2"), 2)

        asyncio.run(run())

    def test_no_active_map_is_an_error(self) -> None:
        async def run() -> None:
            with tempfile.TemporaryDirectory() as directory:
                reply = copy.deepcopy(simmaps.cached_map_info_reply())
                for entry in reply["body"]["data"]["info"]:
                    entry.update(mid="0", using=0, userUsing=0)
                service = MapService(Path(directory), FakeRobot(reply).send_map)
                with self.assertRaises(MapServiceError):
                    await service.ensure()

        asyncio.run(run())

    def test_failed_rcp_is_an_error(self) -> None:
        async def run() -> None:
            with tempfile.TemporaryDirectory() as directory:
                robot = FakeRobot()
                robot.fail = True
                service = MapService(Path(directory), robot.send_map)
                with self.assertRaises(MapServiceError) as context:
                    await service.ensure()
                self.assertIn("20003", str(context.exception))

        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
