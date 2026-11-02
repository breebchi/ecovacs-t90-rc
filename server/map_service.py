"""Fetch, decode and cache the floorplan scene used by the browser.

M1 established that `getMapInfo_V2` is vector geometry in millimetres and `getMapSet_V2`
adds room names/centres. This module turns those payloads into one JSON scene, caches it on
disk (the floorplan is static per map revision), and keeps the network/cache concerns out of
the UI seam.

The cache key is deliberately the *map revision*, not just the map id: `mid` + `backupId`
+ `mts` from `getCachedMapInfo`. A rebuilt or edited map gets a new key, so a stale floorplan
is never drawn silently. The cache directory is gitignored because the scene is a home.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from pathlib import Path
from typing import Any, Awaitable, Callable

from . import mapdata
from .replies import reply_body, reply_code, reply_message

_LOGGER = logging.getLogger("map")

CACHE_VERSION = 1
SendMap = Callable[[str, Any], Awaitable[dict[str, Any]]]


class MapServiceError(RuntimeError):
    """The robot did not return a usable map."""


class MapService:
    """One decoded floorplan, refreshed only when its revision changes."""

    def __init__(self, cache_dir: Path, send_map: SendMap) -> None:
        self.cache_dir = cache_dir
        self._send_map = send_map
        self._scene: dict[str, Any] | None = None
        self._lock = asyncio.Lock()

    @property
    def scene(self) -> dict[str, Any] | None:
        return self._scene

    def invalidate(self) -> None:
        self._scene = None

    async def ensure(self, *, refresh: bool = False) -> dict[str, Any]:
        """Return the current scene, from memory, disk or the robot in that order."""
        async with self._lock:
            cached_reply = await self._request("getCachedMapInfo", None)
            try:
                entry = mapdata.select_active_map(cached_reply)
                mid = mapdata.map_id(entry)
            except mapdata.MapDataError as exc:
                raise MapServiceError(str(exc)) from exc

            revision = self._revision(entry)
            if not refresh and self._scene is not None:
                if self._scene.get("revision") == revision:
                    return self._remember(self._scene, entry, source="memory")

            if not refresh:
                cached = self._read_cache(mid, revision)
                if cached is not None:
                    _LOGGER.info("map %s loaded from cache", mid)
                    return self._remember(cached, entry, source="disk")

            info_reply = await self._request("getMapInfo_V2", {"mid": mid, "type": "0"})
            set_reply = await self._request("getMapSet_V2", {"mid": mid, "type": "ar"})
            info_data = self._data(info_reply)
            set_data = self._data(set_reply)
            info_blob = info_data.get("info")
            set_blob = set_data.get("subsets")
            if not isinstance(info_blob, str) or not isinstance(set_blob, str):
                raise MapServiceError("map replies did not contain compressed info/subsets")

            try:
                decoded_info = mapdata.decode_map_info(info_blob)
                decoded_set = mapdata.decode_map_set(set_blob)
            except mapdata.MapDataError as exc:
                raise MapServiceError(f"map payload could not be decoded: {exc}") from exc

            scene = self._build_scene(entry, revision, decoded_info, decoded_set, source="live")
            self._write_cache(mid, revision, scene)
            _LOGGER.info(
                "map %s loaded: %d rooms, %s",
                mid,
                len(scene["rooms"]),
                scene["bounds"],
            )
            return self._remember(scene, entry, source="live")

    # -- payload helpers -------------------------------------------------------------
    async def _request(self, rcp: str, body: Any) -> dict[str, Any]:
        try:
            reply = await self._send_map(rcp, body)
        except Exception as exc:  # noqa: BLE001 - surface a usable map error to the API
            raise MapServiceError(f"{rcp} failed: {type(exc).__name__}: {exc}") from exc
        code = reply_code(reply)
        if code != 0:
            raise MapServiceError(f"{rcp}: code {code} {reply_message(reply)}".strip())
        return reply

    @staticmethod
    def _data(reply: dict[str, Any]) -> dict[str, Any]:
        data = reply_body(reply).get("data")
        return data if isinstance(data, dict) else {}

    @staticmethod
    def _revision(entry: dict[str, Any]) -> dict[str, Any]:
        return {
            "mid": str(entry.get("mid", "")),
            "backup_id": str(entry.get("backupId", "") or ""),
            "mts": int(entry.get("mts") or 0),
        }

    def _remember(
        self, scene: dict[str, Any], entry: dict[str, Any], *, source: str
    ) -> dict[str, Any]:
        """Refresh metadata that can change without changing the geometry."""
        scene = {**scene, "source": source}
        scene["name"] = str(entry.get("name", "") or scene.get("name", ""))
        scene["angle_deg"] = int(entry.get("angle") or 0)
        self._scene = scene
        return scene

    # -- scene -----------------------------------------------------------------------
    @staticmethod
    def _build_scene(
        entry: dict[str, Any],
        revision: dict[str, Any],
        decoded_info: dict[str, Any],
        decoded_set: dict[str, Any],
        *,
        source: str,
    ) -> dict[str, Any]:
        rooms = [
            {key: value for key, value in room.items() if key != "raw"}
            for room in decoded_set["rooms"]
        ]
        room_by_id = {room["id"]: room for room in rooms}
        layers: dict[str, list[dict[str, Any]]] = {
            "outline": [],
            "room": [],
            "blockline": [],
        }
        for layer in decoded_info["layers"]:
            key = mapdata.MAP_INFO_TYPE_NAMES.get(layer["type"])
            if key not in layers:
                continue
            for raw_entry in layer["entries"]:
                shaped = dict(raw_entry)
                if key in {"room", "blockline"}:
                    try:
                        room_id = int(shaped["id"])
                    except (KeyError, TypeError, ValueError):
                        room_id = None
                    shaped["room_id"] = room_id
                    if room_id in room_by_id:
                        shaped["name"] = room_by_id[room_id].get("name", "")
                layers[key].append(shaped)

        return {
            "mid": revision["mid"],
            "name": str(entry.get("name", "")),
            "angle_deg": int(entry.get("angle") or 0),
            "units": "mm",
            "revision": revision,
            "bounds": decoded_info["bounds"],
            "layers": layers,
            "rooms": rooms,
            "counts": {
                "outline_entries": len(layers["outline"]),
                "room_polygons": len(layers["room"]),
                "blockline_polygons": len(layers["blockline"]),
                "rooms": len(rooms),
            },
            "payload": {
                "info_compression": decoded_info["compression"],
                "info_compressed_bytes": decoded_info["compressed_bytes"],
                "info_decompressed_bytes": decoded_info["decompressed_bytes"],
                "set_compression": decoded_set["compression"],
                "set_compressed_bytes": decoded_set["compressed_bytes"],
                "set_decompressed_bytes": decoded_set["decompressed_bytes"],
            },
            "source": source,
        }

    # -- disk cache ------------------------------------------------------------------
    def _cache_path(self, mid: str, revision: dict[str, Any]) -> Path:
        raw = f"{mid}-{revision.get('backup_id') or 'nobackup'}-{revision.get('mts') or 0}"
        safe = re.sub(r"[^0-9A-Za-z_.-]+", "_", raw)[:120]
        return self.cache_dir / f"{safe}.json"

    def _read_cache(self, mid: str, revision: dict[str, Any]) -> dict[str, Any] | None:
        path = self._cache_path(mid, revision)
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, json.JSONDecodeError) as exc:
            _LOGGER.warning("ignoring unreadable map cache %s: %s", path, exc)
            return None
        if payload.get("cache_version") != CACHE_VERSION:
            return None
        scene = payload.get("scene")
        if not isinstance(scene, dict) or scene.get("revision") != revision:
            return None
        if not all(key in scene for key in ("mid", "bounds", "layers", "rooms")):
            _LOGGER.warning("ignoring incomplete map cache %s", path)
            return None
        return scene

    def _write_cache(self, mid: str, revision: dict[str, Any], scene: dict[str, Any]) -> None:
        path = self._cache_path(mid, revision)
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
