"""Tests for the gateway's generic map loader and disk cache.

Two layers are covered:

* the generic MapService cache policy, driven by a FakeMapProvider (memory/disk by opaque
  revision, refresh, unreadable/incomplete cache ignored, provider error wrapping, scene
  envelope shape);
* the T90 brand provider over the synthetic simmaps replies, so the base64+zstd decode path
  and the scene counts the UI already renders stay pinned without committing a floor plan.
"""

from __future__ import annotations

import asyncio
import copy
import json
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from server.brands.ecovacs import simmaps  # noqa: E402
from server.brands.ecovacs.map_provider import T90MapProvider  # noqa: E402
from server.map_service import MapService, MapServiceError  # noqa: E402
from support import FakeMapProvider, FakeRobotLink, simple_scene  # noqa: E402

#: The T90 scene revision for the synthetic map (mid + backupId + mts).
SIM_REVISION = {
    "mid": simmaps.SIM_MID,
    "backup_id": "42",
    "mts": simmaps.SIM_MTS,
}


def _cached(**changes: object) -> dict:
    reply = copy.deepcopy(simmaps.cached_map_info_reply())
    reply["body"]["data"]["info"][0].update(changes)
    return reply


def _t90_link(cached: dict | None = None) -> FakeRobotLink:
    link = FakeRobotLink()
    link.typed_responses = {
        "getCachedMapInfo": cached
        if cached is not None
        else simmaps.cached_map_info_reply(),
        "getMapInfo_V2": simmaps.map_info_reply(),
        "getMapSet_V2": lambda body: simmaps.map_set_reply(
            str((body or {}).get("type", "ar"))
        ),
    }
    return link


def _t90_service(directory: str | Path, cached: dict | None = None) -> tuple[MapService, FakeRobotLink]:
    link = _t90_link(cached)
    return MapService(Path(directory), T90MapProvider(link)), link


class T90MapServiceTests(unittest.TestCase):
    """The brand provider + generic service reproduce the pre-refactor scene exactly."""

    def test_builds_scene_from_the_two_payloads(self) -> None:
        async def run() -> None:
            with tempfile.TemporaryDirectory() as directory:
                service, link = _t90_service(directory)
                scene = await service.ensure()
                self.assertEqual(scene["mid"], simmaps.SIM_MID)
                self.assertEqual(scene["name"], simmaps.SIM_NAME)
                self.assertEqual(scene["angle_deg"], simmaps.SIM_ANGLE)
                self.assertEqual(scene["units"], "mm")
                self.assertEqual(scene["revision"], SIM_REVISION)
                self.assertEqual(scene["bounds"]["width"], 8000)
                self.assertEqual(
                    scene["counts"],
                    {
                        "outline_entries": 1,
                        "room_polygons": 3,
                        "blockline_polygons": 2,
                        "rooms": 3,
                    },
                )
                self.assertEqual(
                    [(room["id"], room["name"]) for room in scene["rooms"]],
                    [("1", "Living room"), ("2", "Kitchen"), ("3", "Bedroom")],
                )
                self.assertEqual(len(scene["layers"]["outline"][0]["points"]), 5)
                self.assertTrue(scene["layers"]["room"][0]["closed"])
                self.assertEqual(scene["payload"]["info_compression"], "zstd")
                self.assertEqual(scene["source"], "live")
                self.assertEqual(
                    link.sent_typed,
                    [
                        ("getCachedMapInfo", None),
                        ("getMapInfo_V2", {"mid": simmaps.SIM_MID, "type": "0"}),
                        ("getMapSet_V2", {"mid": simmaps.SIM_MID, "type": "ar"}),
                    ],
                )

        asyncio.run(run())

    def test_memory_cache_avoids_refetching_geometry(self) -> None:
        async def run() -> None:
            with tempfile.TemporaryDirectory() as directory:
                service, link = _t90_service(directory)
                first = await service.ensure()
                second = await service.ensure()
                self.assertEqual(first["mid"], second["mid"])
                self.assertEqual(second["source"], "memory")
                # getCachedMapInfo is re-read to check the revision; geometry is not.
                rcps = [rcp for rcp, _ in link.sent_typed]
                self.assertEqual(rcps.count("getCachedMapInfo"), 2)
                self.assertEqual(rcps.count("getMapInfo_V2"), 1)
                self.assertEqual(rcps.count("getMapSet_V2"), 1)

        asyncio.run(run())

    def test_disk_cache_survives_a_new_service(self) -> None:
        async def run() -> None:
            with tempfile.TemporaryDirectory() as directory:
                await _t90_service(directory)[0].ensure()
                service, fresh_link = _t90_service(directory)
                scene = await service.ensure()
                self.assertEqual(scene["source"], "disk")
                rcps = [rcp for rcp, _ in fresh_link.sent_typed]
                self.assertNotIn("getMapInfo_V2", rcps)
                self.assertNotIn("getMapSet_V2", rcps)

        asyncio.run(run())

    def test_revision_change_invalidates_the_cache(self) -> None:
        async def run() -> None:
            with tempfile.TemporaryDirectory() as directory:
                service, link = _t90_service(directory)
                await service.ensure()
                link.typed_responses["getCachedMapInfo"] = _cached(
                    mts=simmaps.SIM_MTS + 1
                )
                scene = await service.ensure()
                self.assertEqual(scene["source"], "live")
                self.assertEqual(scene["revision"]["mts"], simmaps.SIM_MTS + 1)
                rcps = [rcp for rcp, _ in link.sent_typed]
                self.assertEqual(rcps.count("getMapInfo_V2"), 2)

        asyncio.run(run())

    def test_refresh_bypasses_both_caches(self) -> None:
        async def run() -> None:
            with tempfile.TemporaryDirectory() as directory:
                service, link = _t90_service(directory)
                await service.ensure()
                scene = await service.ensure(refresh=True)
                self.assertEqual(scene["source"], "live")
                rcps = [rcp for rcp, _ in link.sent_typed]
                self.assertEqual(rcps.count("getMapInfo_V2"), 2)

        asyncio.run(run())

    def test_no_active_map_is_an_error(self) -> None:
        async def run() -> None:
            with tempfile.TemporaryDirectory() as directory:
                reply = copy.deepcopy(simmaps.cached_map_info_reply())
                for entry in reply["body"]["data"]["info"]:
                    entry.update(mid="0", using=0, userUsing=0)
                service, _ = _t90_service(directory, reply)
                with self.assertRaises(MapServiceError) as context:
                    await service.ensure()
                self.assertIn("no floorplan", str(context.exception))

        asyncio.run(run())

    def test_failed_rcp_is_an_error(self) -> None:
        async def run() -> None:
            with tempfile.TemporaryDirectory() as directory:
                service, link = _t90_service(directory)
                link.typed_responses["getCachedMapInfo"] = {
                    "body": {"code": 20003, "msg": "rcp not support"}
                }
                with self.assertRaises(MapServiceError) as context:
                    await service.ensure()
                self.assertIn("20003", str(context.exception))

        asyncio.run(run())

    def test_unreadable_cache_is_ignored(self) -> None:
        async def run() -> None:
            with tempfile.TemporaryDirectory() as directory:
                service, _ = _t90_service(directory)
                await service.ensure()
                cache_files = list(Path(directory).glob("*.json"))
                self.assertEqual(len(cache_files), 1)
                cache_files[0].write_text("{not json", encoding="utf-8")
                fresh, link = _t90_service(directory)
                scene = await fresh.ensure()
                self.assertEqual(scene["source"], "live")
                self.assertIn(
                    "getMapInfo_V2", [rcp for rcp, _ in link.sent_typed]
                )

        asyncio.run(run())

    def test_incomplete_cache_is_ignored(self) -> None:
        async def run() -> None:
            with tempfile.TemporaryDirectory() as directory:
                service, _ = _t90_service(directory)
                await service.ensure()
                cache_files = list(Path(directory).glob("*.json"))
                payload = {
                    "cache_version": 1,
                    "scene": {"mid": simmaps.SIM_MID, "revision": SIM_REVISION},
                }
                cache_files[0].write_text(json.dumps(payload), encoding="utf-8")
                fresh, link = _t90_service(directory)
                scene = await fresh.ensure()
                self.assertEqual(scene["source"], "live")
                self.assertIn(
                    "getMapInfo_V2", [rcp for rcp, _ in link.sent_typed]
                )

        asyncio.run(run())

    def test_non_object_cache_payload_is_ignored(self) -> None:
        # Lead fix: a cache file holding valid JSON that is not an object must not crash.
        async def run() -> None:
            with tempfile.TemporaryDirectory() as directory:
                service, _ = _t90_service(directory)
                await service.ensure()
                cache_files = list(Path(directory).glob("*.json"))
                cache_files[0].write_text("[]", encoding="utf-8")
                fresh, link = _t90_service(directory)
                scene = await fresh.ensure()
                self.assertEqual(scene["source"], "live")
                self.assertIn(
                    "getMapInfo_V2", [rcp for rcp, _ in link.sent_typed]
                )

        asyncio.run(run())


class GenericMapServiceTests(unittest.TestCase):
    """Cache policy and scene envelope, with no brand involved."""

    def test_merges_provider_scene_and_adds_envelope(self) -> None:
        async def run() -> None:
            with tempfile.TemporaryDirectory() as directory:
                provider = FakeMapProvider()
                service = MapService(Path(directory), provider)
                scene = await service.ensure()
                self.assertEqual(scene["mid"], "fake-map")
                self.assertEqual(scene["name"], "Fake map")
                self.assertEqual(scene["angle_deg"], 0)
                self.assertEqual(scene["units"], "mm")
                self.assertEqual(scene["revision"], {"mid": "fake-map", "backup_id": "1", "mts": 1700000000})
                self.assertEqual(scene["bounds"], provider.scene["bounds"])
                self.assertEqual(scene["layers"], provider.scene["layers"])
                self.assertEqual(scene["rooms"], provider.scene["rooms"])
                self.assertEqual(
                    scene["counts"],
                    {
                        "outline_entries": 1,
                        "room_polygons": 2,
                        "blockline_polygons": 0,
                        "rooms": 2,
                    },
                )
                self.assertEqual(scene["source"], "live")
                self.assertEqual(provider.active_map_calls, 1)
                self.assertEqual(provider.load_scene_calls, 1)
                self.assertEqual(provider.loaded_descriptors[0], provider.descriptor)

        asyncio.run(run())

    def test_memory_cache_by_revision_and_metadata_refresh(self) -> None:
        async def run() -> None:
            with tempfile.TemporaryDirectory() as directory:
                provider = FakeMapProvider()
                service = MapService(Path(directory), provider)
                await service.ensure()
                second = await service.ensure()
                self.assertEqual(second["source"], "memory")
                self.assertEqual(provider.load_scene_calls, 1)
                # Renaming the active map does not change the geometry: no refetch, but the
                # new name is published.
                provider.descriptor = replace(provider.descriptor, name="Renamed map")
                third = await service.ensure()
                self.assertEqual(third["source"], "memory")
                self.assertEqual(third["name"], "Renamed map")
                self.assertEqual(provider.load_scene_calls, 1)

        asyncio.run(run())

    def test_revision_bump_refetches(self) -> None:
        async def run() -> None:
            with tempfile.TemporaryDirectory() as directory:
                provider = FakeMapProvider()
                service = MapService(Path(directory), provider)
                await service.ensure()
                provider.bump_revision(mts=1700000001)
                scene = await service.ensure()
                self.assertEqual(scene["source"], "live")
                self.assertEqual(provider.load_scene_calls, 2)
                # The old revision's cache file stays; the new revision is another key.
                self.assertEqual(
                    sorted(path.name for path in Path(directory).glob("*.json")),
                    [
                        "fake-map-1-1700000000.json",
                        "fake-map-1-1700000001.json",
                    ],
                )

        asyncio.run(run())

    def test_invalidate_drops_the_memory_scene(self) -> None:
        async def run() -> None:
            with tempfile.TemporaryDirectory() as directory:
                provider = FakeMapProvider()
                service = MapService(Path(directory), provider)
                await service.ensure()
                service.invalidate()
                # The disk cache still answers for an unchanged revision; a refresh is what
                # forces the provider again.
                self.assertEqual((await service.ensure())["source"], "disk")
                self.assertEqual(provider.load_scene_calls, 1)
                self.assertEqual((await service.ensure(refresh=True))["source"], "live")
                self.assertEqual(provider.load_scene_calls, 2)

        asyncio.run(run())

    def test_disk_cache_roundtrip(self) -> None:
        async def run() -> None:
            with tempfile.TemporaryDirectory() as directory:
                first = MapService(Path(directory), FakeMapProvider())
                await first.ensure()
                fresh_provider = FakeMapProvider()
                scene = await MapService(Path(directory), fresh_provider).ensure()
                self.assertEqual(scene["source"], "disk")
                self.assertEqual(fresh_provider.load_scene_calls, 0)
                self.assertEqual(fresh_provider.active_map_calls, 1)

        asyncio.run(run())

    def test_cache_path_uses_mid_and_revision(self) -> None:
        async def run() -> None:
            with tempfile.TemporaryDirectory() as directory:
                await MapService(Path(directory), FakeMapProvider()).ensure()
                files = [path.name for path in Path(directory).glob("*.json")]
                self.assertEqual(files, ["fake-map-1-1700000000.json"])

        asyncio.run(run())

    def test_no_active_map_is_an_error(self) -> None:
        async def run() -> None:
            with tempfile.TemporaryDirectory() as directory:
                provider = FakeMapProvider()
                provider.descriptor = None
                with self.assertRaises(MapServiceError) as context:
                    await MapService(Path(directory), provider).ensure()
                self.assertIn("no floorplan", str(context.exception))

        asyncio.run(run())

    def test_active_map_failure_is_wrapped(self) -> None:
        async def run() -> None:
            with tempfile.TemporaryDirectory() as directory:
                provider = FakeMapProvider()
                provider.fail_active_map = RuntimeError("link down")
                with self.assertRaises(MapServiceError) as context:
                    await MapService(Path(directory), provider).ensure()
                message = str(context.exception)
                self.assertIn("map discovery failed", message)
                self.assertIn("link down", message)

        asyncio.run(run())

    def test_load_scene_failure_is_wrapped(self) -> None:
        async def run() -> None:
            with tempfile.TemporaryDirectory() as directory:
                provider = FakeMapProvider()
                provider.fail_load_scene = RuntimeError("decode boom")
                with self.assertRaises(MapServiceError) as context:
                    await MapService(Path(directory), provider).ensure()
                message = str(context.exception)
                self.assertIn("map scene load failed", message)
                self.assertIn("decode boom", message)

        asyncio.run(run())

    def test_scene_missing_required_keys_is_rejected(self) -> None:
        async def run() -> None:
            with tempfile.TemporaryDirectory() as directory:
                provider = FakeMapProvider(scene={"units": "mm", "frame_id": "fake:fake-map", "bounds": {}, "layers": {}})
                with self.assertRaises(MapServiceError) as context:
                    await MapService(Path(directory), provider).ensure()
                self.assertIn("missing rooms", str(context.exception))

        asyncio.run(run())

    def test_native_centimetres_are_normalized_by_provider(self) -> None:
        class CentimetreProvider(FakeMapProvider):
            async def load_scene(self, descriptor):
                scene = await super().load_scene(descriptor)
                native_cm = {"x": 12.5, "y": 8.0}
                scene["rooms"] = [{"id": "kitchen-west", "name": "Kitchen",
                    "center_x_mm": native_cm["x"] * 10, "center_y_mm": native_cm["y"] * 10}]
                return scene
        async def run() -> None:
            with tempfile.TemporaryDirectory() as directory:
                scene = await MapService(Path(directory), CentimetreProvider()).ensure()
                self.assertEqual(scene["frame_id"], "fake:fake-map")
                self.assertEqual(scene["units"], "mm")
                self.assertEqual(scene["rooms"][0]["id"], "kitchen-west")
                self.assertEqual(scene["rooms"][0]["center_x_mm"], 125)
        asyncio.run(run())

    def test_noncanonical_units_or_wrong_frame_are_rejected(self) -> None:
        async def run() -> None:
            for key, value in (("units", "cm"), ("frame_id", "another-floor")):
                with tempfile.TemporaryDirectory() as directory:
                    scene = simple_scene()
                    scene[key] = value
                    with self.assertRaises(MapServiceError):
                        await MapService(Path(directory), FakeMapProvider(scene=scene)).ensure()
        asyncio.run(run())

    def test_map_frame_change_refetches_even_with_same_revision(self) -> None:
        async def run() -> None:
            with tempfile.TemporaryDirectory() as directory:
                provider = FakeMapProvider()
                service = MapService(Path(directory), provider)
                await service.ensure()
                provider.descriptor = replace(provider.descriptor, frame_id="new-floor")
                provider.scene["frame_id"] = "new-floor"
                scene = await service.ensure()
                self.assertEqual(provider.load_scene_calls, 2)
                self.assertEqual(scene["frame_id"], "new-floor")
        asyncio.run(run())

    def test_scene_layers_must_be_a_mapping(self) -> None:
        async def run() -> None:
            with tempfile.TemporaryDirectory() as directory:
                scene = simple_scene()
                scene["layers"] = []
                provider = FakeMapProvider(scene=scene)
                with self.assertRaises(MapServiceError) as context:
                    await MapService(Path(directory), provider).ensure()
                self.assertIn("layers must be a mapping", str(context.exception))

        asyncio.run(run())

    def test_scene_rooms_must_be_a_list(self) -> None:
        async def run() -> None:
            with tempfile.TemporaryDirectory() as directory:
                scene = simple_scene()
                scene["rooms"] = {}
                provider = FakeMapProvider(scene=scene)
                with self.assertRaises(MapServiceError) as context:
                    await MapService(Path(directory), provider).ensure()
                self.assertIn("rooms must be a list", str(context.exception))

        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
