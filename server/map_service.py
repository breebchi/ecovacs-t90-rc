"""Fetch and cache the floorplan scene used by the browser.

A brand implements server.robot.MapProvider instead of this module knowing any vendor RCPs:
active_map() names the floorplan the robot is using plus the opaque revision that makes a
decoded scene stale, and load_scene() returns the canonical scene data (units, bounds,
layers, rooms, payload). Everything that is the same for every robot stays here: the
memory/disk cache keyed by revision, the scene envelope and the lightweight summary the hub
publishes in /api/state.

The cache key is deliberately the *map revision*, not just the map id. A brand decides what
a revision is made of (for the T90: mid + backupId + mts), so a rebuilt or edited map gets a
new key and a stale floorplan is never drawn silently. The cache directory is gitignored
because the scene is a home.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .robot import MapDescriptor, MapProvider

_LOGGER = logging.getLogger("map")

CACHE_VERSION = 2


class MapServiceError(RuntimeError):
    """The robot did not return a usable map."""


class MapService:
    """One decoded floorplan, refreshed only when its map revision changes."""

    def __init__(self, cache_dir: Path, provider: MapProvider) -> None:
        self.cache_dir = cache_dir
        self._provider = provider
        self._scene: dict[str, Any] | None = None
        self._lock = asyncio.Lock()

    @property
    def scene(self) -> dict[str, Any] | None:
        return self._scene

    def invalidate(self) -> None:
        self._scene = None

    async def ensure(self, *, refresh: bool = False) -> dict[str, Any]:
        """Return the current scene, from memory, disk or the provider in that order."""
        async with self._lock:
            descriptor = await self._active_map()
            revision = dict(descriptor.revision)

            if not refresh and self._scene is not None:
                if self._scene.get("revision") == revision and self._scene.get("frame_id") == descriptor.frame_id:
                    return self._remember(self._scene, descriptor, source="memory")

            if not refresh:
                cached = self._read_cache(descriptor, revision)
                if cached is not None:
                    _LOGGER.info("map %s loaded from cache", descriptor.mid)
                    return self._remember(cached, descriptor, source="disk")

            payload = await self._load_scene(descriptor)
            scene = self._build_scene(descriptor, revision, payload, source="live")
            self._write_cache(descriptor, revision, scene)
            _LOGGER.info(
                "map %s loaded: %d rooms, %s",
                descriptor.mid,
                len(scene["rooms"]),
                scene["bounds"],
            )
            return self._remember(scene, descriptor, source="live")

    # -- provider boundary -----------------------------------------------------------
    async def _active_map(self) -> MapDescriptor:
        try:
            descriptor = await self._provider.active_map()
        except MapServiceError:
            raise
        except Exception as exc:  # noqa: BLE001 - surface a usable map error to the API
            raise MapServiceError(
                f"map discovery failed: {type(exc).__name__}: {exc}"
            ) from exc
        if descriptor is None:
            raise MapServiceError("this robot has no floorplan")
        return descriptor

    async def _load_scene(self, descriptor: MapDescriptor) -> Mapping[str, Any]:
        try:
            scene = await self._provider.load_scene(descriptor)
        except MapServiceError:
            raise
        except Exception as exc:  # noqa: BLE001 - surface a usable map error to the API
            raise MapServiceError(
                f"map scene load failed: {type(exc).__name__}: {exc}"
            ) from exc
        if not isinstance(scene, Mapping):
            raise MapServiceError("map provider returned no scene")
        missing = [
            key for key in ("units", "frame_id", "bounds", "layers", "rooms") if key not in scene
        ]
        if missing:
            raise MapServiceError(f"map scene is missing {', '.join(missing)}")
        if scene["units"] != "mm" or scene["frame_id"] != descriptor.frame_id:
            raise MapServiceError("map scene must use the descriptor frame and canonical millimetres")
        if not isinstance(scene["layers"], Mapping):
            raise MapServiceError("map scene layers must be a mapping")
        if not isinstance(scene["rooms"], (list, tuple)):
            raise MapServiceError("map scene rooms must be a list")
        if any(not isinstance(room, Mapping) or not isinstance(room.get("id"), str) or not room["id"] for room in scene["rooms"]):
            raise MapServiceError("map room IDs must be non-empty opaque strings")
        return scene

    # -- scene -----------------------------------------------------------------------
    @staticmethod
    def _build_scene(
        descriptor: MapDescriptor,
        revision: dict[str, Any],
        payload: Mapping[str, Any],
        *,
        source: str,
    ) -> dict[str, Any]:
        layers = dict(payload["layers"])
        rooms = [dict(room) for room in payload["rooms"]]
        return {
            "mid": descriptor.mid,
            "name": descriptor.name,
            "angle_deg": descriptor.angle_deg,
            "units": "mm",
            "frame_id": descriptor.frame_id,
            "revision": revision,
            "bounds": payload["bounds"],
            "layers": layers,
            "rooms": rooms,
            "counts": {
                "outline_entries": len(layers.get("outline") or ()),
                "room_polygons": len(layers.get("room") or ()),
                "blockline_polygons": len(layers.get("blockline") or ()),
                "rooms": len(rooms),
            },
            "payload": dict(payload.get("payload") or {}),
            "source": source,
        }

    def _remember(
        self, scene: dict[str, Any], descriptor: MapDescriptor, *, source: str
    ) -> dict[str, Any]:
        """Refresh metadata that can change without changing the geometry."""
        scene = {**scene, "source": source}
        scene["name"] = str(descriptor.name or scene.get("name", ""))
        scene["angle_deg"] = int(descriptor.angle_deg or 0)
        self._scene = scene
        return scene

    # -- disk cache ------------------------------------------------------------------
    def _cache_path(self, descriptor: MapDescriptor, revision: Mapping[str, Any]) -> Path:
        """Cache file name from the map id and every revision value, in order."""
        parts = [str(descriptor.mid)]
        for key, value in revision.items():
            if key == "mid":
                continue  # already the first component
            parts.append("" if value is None else str(value))
        raw = "-".join(parts)
        safe = re.sub(r"[^0-9A-Za-z_.-]+", "_", raw)[:120]
        return self.cache_dir / f"{safe}.json"

    def _read_cache(
        self, descriptor: MapDescriptor, revision: dict[str, Any]
    ) -> dict[str, Any] | None:
        path = self._cache_path(descriptor, revision)
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, json.JSONDecodeError) as exc:
            _LOGGER.warning("ignoring unreadable map cache %s: %s", path, exc)
            return None
        if not isinstance(payload, dict):
            _LOGGER.warning("ignoring map cache %s with a non-object payload", path)
            return None
        if payload.get("cache_version") != CACHE_VERSION:
            return None
        scene = payload.get("scene")
        if not isinstance(scene, dict) or scene.get("revision") != revision or scene.get("frame_id") != descriptor.frame_id or scene.get("units") != "mm":
            return None
        if not all(key in scene for key in ("mid", "bounds", "layers", "rooms")):
            _LOGGER.warning("ignoring incomplete map cache %s", path)
            return None
        return scene

    def _write_cache(
        self,
        descriptor: MapDescriptor,
        revision: dict[str, Any],
        scene: dict[str, Any],
    ) -> None:
        path = self._cache_path(descriptor, revision)
        payload = {"cache_version": CACHE_VERSION, "scene": scene}
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(
                json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                encoding="utf-8",
            )
            try:
                tmp.chmod(0o600)  # the scene is a home; keep it owner-only
            except OSError:
                pass
            tmp.replace(path)
        except OSError as exc:
            _LOGGER.warning("could not write map cache %s: %s", path, exc)
