"""The T90 floorplan: fetch the robot's map RCP replies and decode them into a scene.

`MapProvider` is the brand-neutral seam the generic `server.map_service` consumes; this
module is the Ecovacs implementation. It owns the two measured wire facts:

* `getCachedMapInfo` names the map the robot is using, and a revision (`mid` + `backupId` +
  `mts`) that changes whenever the floorplan is rebuilt — that revision is the cache key;
* the geometry comes from `getMapInfo_V2` (vector layers in millimetres) and the room
  names/centres from `getMapSet_V2`, both compressed payloads decoded by `.mapdata`.

The request/response plumbing is the same code the old `MapService` used, moved behind the
provider interface: the generic service owns caching and HTTP concerns, the brand owns the
protocol and the decode. No floorplan yet is a normal state (`active_map() -> None`), not a
failure; a failed RCP or an undecodable payload raises.
"""

from __future__ import annotations

import logging
from typing import Any, Mapping

from server.robot.driver import MapDescriptor, RobotLink

from . import mapdata
from .replies import reply_body, reply_code, reply_message

_LOGGER = logging.getLogger("ecovacs.map")


class MapProviderError(RuntimeError):
    """The robot did not return a usable map reply."""


class T90MapProvider:
    """Fetch and decode one T90 floorplan per call (cache policy lives in the core)."""

    def __init__(self, link: RobotLink) -> None:
        self._link = link

    async def active_map(self) -> MapDescriptor | None:
        """Which floorplan the robot is using, or None when it has none yet."""
        reply = await self._request("getCachedMapInfo", None)
        try:
            entry = mapdata.select_active_map(reply)
            mid = mapdata.map_id(entry)
        except mapdata.MapDataError as exc:
            # "every mid is empty or 0" is the documented no-floorplan answer, not a fault.
            _LOGGER.debug("no active map: %s", exc)
            return None
        return MapDescriptor(
            mid=mid,
            frame_id=f"ecovacs:{mid}",
            name=str(entry.get("name", "") or ""),
            angle_deg=_as_int(entry.get("angle")),
            revision=self._revision(entry),
        )

    async def load_scene(self, descriptor: MapDescriptor) -> Mapping[str, Any]:
        """Fetch both map payloads for `descriptor` and build the canonical scene."""
        mid = str(descriptor.mid or "").strip()
        if not mid:
            raise MapProviderError("map descriptor has no mid")
        info_reply = await self._request("getMapInfo_V2", {"mid": mid, "type": "0"})
        set_reply = await self._request("getMapSet_V2", {"mid": mid, "type": "ar"})
        info_blob = self._data(info_reply).get("info")
        set_blob = self._data(set_reply).get("subsets")
        if not isinstance(info_blob, str) or not isinstance(set_blob, str):
            raise MapProviderError("map replies did not contain compressed info/subsets")
        try:
            decoded_info = mapdata.decode_map_info(info_blob)
            decoded_set = mapdata.decode_map_set(set_blob)
        except mapdata.MapDataError as exc:
            raise MapProviderError(f"map payload could not be decoded: {exc}") from exc
        return self._build_scene(descriptor, decoded_info, decoded_set)

    # -- payload helpers -------------------------------------------------------------
    async def _request(self, rcp: str, body: Any) -> dict[str, Any]:
        try:
            reply = await self._link.send_typed(rcp, body)
        except Exception as exc:  # noqa: BLE001 - surface a usable map error to the API
            raise MapProviderError(f"{rcp} failed: {type(exc).__name__}: {exc}") from exc
        code = reply_code(reply)
        if code != 0:
            raise MapProviderError(f"{rcp}: code {code} {reply_message(reply)}".strip())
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
            "mts": _as_int(entry.get("mts")),
        }

    @staticmethod
    def _scene_revision(descriptor: MapDescriptor) -> dict[str, Any]:
        """The descriptor's revision, normalized to the JSON shape the scene ships."""
        revision = descriptor.revision or {}
        return {
            "mid": str(revision.get("mid", descriptor.mid)),
            "backup_id": str(revision.get("backup_id", "") or ""),
            "mts": _as_int(revision.get("mts")),
        }

    @classmethod
    def _build_scene(
        cls,
        descriptor: MapDescriptor,
        decoded_info: dict[str, Any],
        decoded_set: dict[str, Any],
    ) -> dict[str, Any]:
        """The room enrichment the old `MapService._build_scene` did, unchanged."""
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
                    room_id = str(shaped["id"]) if shaped.get("id") is not None else None
                    shaped["room_id"] = room_id
                    if room_id in room_by_id:
                        shaped["name"] = room_by_id[room_id].get("name", "")
                layers[key].append(shaped)

        revision = cls._scene_revision(descriptor)
        return {
            "mid": revision["mid"],
            "name": descriptor.name,
            "angle_deg": int(descriptor.angle_deg or 0),
            "units": descriptor.units,
            "frame_id": descriptor.frame_id,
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
            # This provider always fetched live; the core may prefer disk/memory and label
            # the source itself, in which case it overwrites this key.
            "source": "live",
        }


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


__all__ = ["MapProviderError", "T90MapProvider"]
