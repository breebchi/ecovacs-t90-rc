"""Decode the T90's V2 map payloads into plain, JSON-serialisable values.

Everything in this module is pure: no network, no MQTT, no robot state. It exists so the
probe can turn the compressed map replies into files a human (and the M2 renderer) can
read, and so the format claims in `docs/map-format.md` are executable rather than prose.

The short version, measured on a T90 PRO OMNI (fw 1.103.0):

* ``getMapInfo_V2`` -> base64 + zstd of a JSON list of vector layers, coordinates in mm;
* ``getMapSet_V2``  -> base64 + zstd of a JSON list of room records (no polygons);
* ``getMapTrace``   -> base64 + LZMA (7z variant) of packed 5-byte records, not a floorplan;
* none of the three is a bitmap, and none carries a pixel size or resolution.

The compression scheme is the one deebot-client calls "7z or zstd": a zstd frame when the
first four bytes are ``28 b5 2f fd``, otherwise LZMA/7z. Measured on the T90 (fw 1.103.0):
the map payloads (``getMapInfo_V2`` / ``getMapSet_V2``) are zstd, while ``getMapTrace``
pages are LZMA (7z). The decoder sniffs the frame, so both paths work; the LZMA path is also
what the measured trace uses, and it explains older models instead of failing obscurely.
"""

from __future__ import annotations

import base64
import binascii
import json
import lzma
import struct
from typing import Any, Sequence

from .replies import reply_body

ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
XZ_MAGIC = b"\xfd7zXZ\x00"
TRACE_RECORD_BYTES = 5

# Mapping from the first element of each getMapInfo_V2 layer. Names are deebot-client's
# (`src/map/map_info.rs`); the firmware itself sends only the number.
MAP_INFO_TYPE_NAMES = {
    "1": "outline",
    "2": "room",
    "5": "unknown5",
    "6": "blockline",
}

# A point in an outline segment is a corner unless its third field is this marker, which
# means "pen up": the next point starts a new sub-path instead of connecting to this one.
OUTLINE_BREAK_MARKER = "3-1-0"


class MapDataError(ValueError):
    """A map payload that does not match the documented shape."""


# --------------------------------------------------------------------------------------
# compression / base64
# --------------------------------------------------------------------------------------
def _decode_base64(value: str) -> bytes:
    if not isinstance(value, str) or not value:
        raise MapDataError("payload is empty or not a string")
    try:
        return base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise MapDataError(f"payload is not valid base64: {exc}") from exc


def _decompress_zstd(data: bytes) -> bytes:
    try:
        from compression import zstd  # Python 3.14+
    except ImportError:  # pragma: no cover - the repo's venv is 3.14
        try:
            import zstandard  # type: ignore[import-not-found]
        except ImportError as exc:
            raise MapDataError(
                "zstd payload needs Python 3.14+ (stdlib compression.zstd) "
                "or the optional `zstandard` package"
            ) from exc
        try:
            return zstandard.ZstdDecompressor().decompress(data)
        except Exception as exc:  # noqa: BLE001 - optional dependency's error type
            raise MapDataError(f"zstd decompression failed: {exc}") from exc

    try:
        return zstd.decompress(data)
    except zstd.ZstdError as exc:
        raise MapDataError(f"zstd decompression failed: {exc}") from exc


def _compress_zstd(data: bytes) -> bytes:
    """Inverse of `_decompress_zstd`, only used by the simulator and tests."""
    try:
        from compression import zstd  # Python 3.14+
    except ImportError:  # pragma: no cover - the repo's venv is 3.14
        try:
            import zstandard  # type: ignore[import-not-found]
        except ImportError as exc:
            raise MapDataError(
                "zstd payload needs Python 3.14+ (stdlib compression.zstd) "
                "or the optional `zstandard` package"
            ) from exc
        return zstandard.ZstdCompressor().compress(data)
    return zstd.compress(data)


def encode_payload(value: Any) -> str:
    """Encode JSON-shaped payloads in the robot's base64+zstd wire format.

    This is for the simulator and tests only; the gateway never writes to the robot's
    compressed fields.
    """
    raw = json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return base64.b64encode(_compress_zstd(raw)).decode("ascii")


def _decompress_lzma(data: bytes) -> bytes:
    # Try an lzma-alone header, then the 7z variant. deebot-client inserts four zero bytes
    # after the first eight to turn the firmware's variant into an lzma-alone stream.
    candidates = [data]
    if len(data) > 8:
        candidates.append(data[:8] + b"\x00\x00\x00\x00" + data[8:])
    errors: list[str] = []
    for candidate in candidates:
        try:
            return lzma.decompress(candidate, format=lzma.FORMAT_ALONE)
        except lzma.LZMAError as exc:
            errors.append(str(exc))
    raise MapDataError("LZMA decompression failed: " + "; ".join(errors))


def decompress_payload(value: str) -> tuple[bytes, dict[str, Any]]:
    """Base64-decode and decompress one payload.

    Returns ``(decompressed_bytes, metadata)`` where metadata records the scheme and the
    on-the-wire size, so a dump can explain how each blob was stored.
    """
    raw = _decode_base64(value)
    if raw.startswith(ZSTD_MAGIC):
        return _decompress_zstd(raw), {"compression": "zstd", "compressed_bytes": len(raw)}
    if raw.startswith(XZ_MAGIC):
        try:
            return lzma.decompress(raw, format=lzma.FORMAT_XZ), {
                "compression": "xz",
                "compressed_bytes": len(raw),
            }
        except lzma.LZMAError as exc:
            raise MapDataError(f"xz decompression failed: {exc}") from exc
    return _decompress_lzma(raw), {"compression": "lzma", "compressed_bytes": len(raw)}


def _decode_json(value: str) -> tuple[Any, dict[str, Any]]:
    data, meta = decompress_payload(value)
    try:
        parsed = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise MapDataError(f"decompressed payload is not UTF-8 JSON: {exc}") from exc
    meta = {**meta, "decompressed_bytes": len(data)}
    return parsed, meta


# --------------------------------------------------------------------------------------
# getCachedMapInfo
# --------------------------------------------------------------------------------------
def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def cached_map_entries(reply: Any) -> list[dict[str, Any]]:
    """The non-dict noise filtered out of ``data.info[]`` (not ``data.maps``)."""
    data = reply_body(reply).get("data")
    if not isinstance(data, dict):
        raise MapDataError("getCachedMapInfo reply has no data object")
    entries = data.get("info")
    if not isinstance(entries, list):
        raise MapDataError("getCachedMapInfo reply has no data.info[] list")
    return [entry for entry in entries if isinstance(entry, dict)]


def select_active_map(reply: Any, mid: str | None = None) -> dict[str, Any]:
    """Pick the active map, or the entry named by ``mid``.

    Selection is deliberately not a hardcoded id: the robot's map id changes when the map
    is rebuilt or the account moves to another robot. With several populated slots, prefer
    the one the user is actually using, then the one in use, then a built map, then index 0.
    """
    entries = cached_map_entries(reply)
    if mid is not None and str(mid).strip():
        wanted = str(mid).strip()
        for entry in entries:
            if str(entry.get("mid", "")).strip() == wanted:
                return entry
        # An override is allowed to name an entry this reply does not list; the fetch can
        # still work, and the summary will say the map was overridden.
        return {"mid": wanted, "name": "", "using": None, "userUsing": None, "angle": 0}

    candidates = [entry for entry in entries if str(entry.get("mid", "")).strip() not in ("", "0")]
    if not candidates:
        raise MapDataError("getCachedMapInfo lists no built map (every mid is empty or '0')")

    def rank(entry: dict[str, Any]) -> tuple[int, int, int, int]:
        return (
            _as_int(entry.get("userUsing")),
            _as_int(entry.get("using")),
            _as_int(entry.get("built")),
            -_as_int(entry.get("index")),
        )

    return max(candidates, key=rank)


def map_id(entry: dict[str, Any]) -> str:
    mid = str(entry.get("mid", "")).strip()
    if not mid or mid == "0":
        raise MapDataError("the selected map has no usable mid")
    return mid


# --------------------------------------------------------------------------------------
# getMapInfo_V2
# --------------------------------------------------------------------------------------
def _number(text: str) -> int | float:
    try:
        value = float(text)
    except ValueError as exc:
        raise MapDataError(f"coordinate {text!r} is not a number") from exc
    return int(value) if value.is_integer() else value


def _bounds(points: list[list[int | float]]) -> dict[str, Any] | None:
    if not points:
        return None
    xs = [point[0] for point in points]
    ys = [point[1] for point in points]
    return {
        "min_x": min(xs),
        "min_y": min(ys),
        "max_x": max(xs),
        "max_y": max(ys),
        "width": max(xs) - min(xs),
        "height": max(ys) - min(ys),
        "units": "mm",
    }


def _parse_map_info_segment(layer_type: str, segment: str) -> dict[str, Any]:
    """One ``id;x,y,marker;x,y,marker;...`` entry from an outline/room/blockline layer."""
    parts = segment.split(";")
    entry_id = parts[0].strip()
    points: list[list[int | float]] = []
    breaks: list[int] = []
    for spec in parts[1:]:
        if not spec.strip():
            continue
        fields = spec.split(",", 2)
        if len(fields) < 2:
            raise MapDataError(f"map info point {spec!r} has no y coordinate")
        marker = fields[2].strip() if len(fields) > 2 else ""
        connected = not (layer_type == "1" and marker == OUTLINE_BREAK_MARKER)
        if not connected:
            breaks.append(len(points))
        points.append([_number(fields[0]), _number(fields[1])])

    # Outlines are open polylines that may contain several sub-paths; rooms and block
    # lines are closed polygons. This mirrors deebot-client's parser.
    closed = layer_type in {"2", "6"}
    return {
        "id": entry_id,
        "closed": closed,
        "point_count": len(points),
        "break_count": len(breaks),
        "break_at": breaks,
        "points": points,
    }


def decode_map_info(value: str) -> dict[str, Any]:
    """Decode ``getMapInfo_V2.data.info`` into layers, entries and a bounding box."""
    parsed, meta = _decode_json(value)
    if not isinstance(parsed, list):
        raise MapDataError("map info JSON is not a list of layers")

    layers: list[dict[str, Any]] = []
    all_points: list[list[int | float]] = []
    outline_points: list[list[int | float]] = []
    for raw_layer in parsed:
        if not isinstance(raw_layer, list) or not raw_layer:
            raise MapDataError("map info layer is not a non-empty list")
        layer_type = str(raw_layer[0])
        entries: list[dict[str, Any]] = []
        if layer_type != "5":  # deebot-client ignores type 5 entirely
            for segment in raw_layer[1:]:
                if not isinstance(segment, str) or not segment.strip():
                    continue
                entry = _parse_map_info_segment(layer_type, segment)
                entries.append(entry)
                all_points.extend(entry["points"])
                if layer_type == "1":
                    outline_points.extend(entry["points"])
        layers.append(
            {
                "type": layer_type,
                "meaning": MAP_INFO_TYPE_NAMES.get(layer_type, "unknown"),
                "entry_count": len(entries),
                "point_count": sum(entry["point_count"] for entry in entries),
                "entries": entries,
            }
        )

    bounds = _bounds(outline_points or all_points)
    return {
        "format": "getMapInfo_V2.data.info",
        "units": "mm",
        **meta,
        "layer_count": len(layers),
        "layers": layers,
        "bounds": bounds,
        "bounds_source": "outline" if outline_points else "all layers",
    }


# --------------------------------------------------------------------------------------
# getMapSet_V2
# --------------------------------------------------------------------------------------
def _split_ids(text: str) -> list[int]:
    ids: list[int] = []
    for chunk in text.replace(",", "-").split("-"):
        chunk = chunk.strip()
        if chunk:
            try:
                ids.append(int(float(chunk)))
            except ValueError:
                continue
    return ids


def parse_room_row(row: list[Any]) -> dict[str, Any]:
    """Map one 12-field T90 room record onto names.

    Fields 1-3, 6-8 and 10 are documented by deebot-client. Fields 4, 5, 11 and 12 are
    labelled as hypotheses/unknown here on purpose: see docs/map-format.md.
    """
    def field(index: int) -> str:
        value = row[index] if index < len(row) else ""
        return str(value).strip()

    clean_config = field(7)
    clean_parts: list[int] | None = None
    if clean_config:
        try:
            clean_parts = [int(part) for part in clean_config.split("-")]
        except ValueError:
            clean_parts = None

    return {
        "id": _as_int(field(0)),
        "name": field(1),
        "icon": field(2),
        # Hypothesis: ids of rooms sharing a boundary. Hall lists Bathroom 2, Rita 5,
        # Rita Mama 7, Eating Area 8, Toilet 10 — every adjoining room.
        "connected_rooms": _split_ids(field(3)),
        # Hypothesis: 1-based room clean order (Rita 1, Rita Mama 2, Salon 3, ...).
        "clean_order": _as_int(field(4)),
        "center_x_mm": _as_int(field(5)),
        "center_y_mm": _as_int(field(6)),
        "clean_config": clean_config,
        "clean_config_parts": clean_parts,
        "floor_type": field(9),
        "unknown_11": field(10),
        "unknown_12": field(11),
        "raw": [str(value) for value in row],
    }


def decode_map_set(value: str) -> dict[str, Any]:
    """Decode ``getMapSet_V2.data.subsets`` into room records."""
    parsed, meta = _decode_json(value)
    if not isinstance(parsed, list):
        raise MapDataError("map set JSON is not a list of rooms")
    rooms: list[dict[str, Any]] = []
    for row in parsed:
        if isinstance(row, list) and len(row) >= 2:
            rooms.append(parse_room_row(row))
    return {
        "format": "getMapSet_V2.data.subsets",
        **meta,
        "room_count": len(rooms),
        "rooms": rooms,
    }


# --------------------------------------------------------------------------------------
# getMapTrace
# --------------------------------------------------------------------------------------
def decode_trace(value: str | None, *, start: int = 0, total: int | None = None) -> dict[str, Any]:
    """Decode a trace page: base64+zstd of 5-byte little-endian records.

    Each record is ``int16 x, int16 y, flags``. Bit 7 of the flags byte means "pen up"
    (the next point starts a new sub-path); the other seven bits are unknown. An empty
    ``traceValue`` is valid and common when the robot has no current run.
    """
    if not value:
        return {
            "format": "getMapTrace.data.traceValue",
            "start": start,
            "total_count": total,
            "point_count": 0,
            "compression": None,
            "compressed_bytes": 0,
            "decompressed_bytes": 0,
            "points": [],
        }

    data, meta = decompress_payload(value)
    if len(data) % TRACE_RECORD_BYTES:
        raise MapDataError(
            f"trace payload is {len(data)} bytes, not a multiple of {TRACE_RECORD_BYTES}"
        )
    points: list[dict[str, Any]] = []
    for offset in range(0, len(data), TRACE_RECORD_BYTES):
        x, y = struct.unpack_from("<hh", data, offset)
        flags = data[offset + 4]
        points.append({"x": x, "y": y, "connected": not bool(flags & 0x80)})
    return {
        "format": "getMapTrace.data.traceValue",
        "start": start,
        "total_count": total,
        "point_count": len(points),
        **meta,
        "decompressed_bytes": len(data),
        "points": points,
    }


def encode_trace_points(points: Sequence[Sequence[Any]]) -> str:
    """Encode trace points as a raw 5-byte-record page the decoder reads back.

    This is the simulator/test encoder (the gateway never writes to a robot). It wraps the
    records in a zstd frame; the measured T90 trace pages are LZMA, and
    :func:`decode_trace` accepts either because the frame is sniffed. Each point is
    ``(x, y, connected)`` (two values means connected); `connected=False` sets the pen-up bit.
    """
    records = bytearray()
    for point in points:
        x = int(point[0])
        y = int(point[1])
        connected = True if len(point) < 3 else bool(point[2])
        records += struct.pack("<hhB", x, y, 0 if connected else 0x80)
    return base64.b64encode(_compress_zstd(bytes(records))).decode("ascii")


# --------------------------------------------------------------------------------------
# presentation helpers
# --------------------------------------------------------------------------------------
def bounds_text(bounds: dict[str, Any] | None) -> str:
    """Human line for a bounds dict, with metres in brackets."""
    if not bounds:
        return "no coordinates"
    return (
        f"x {bounds['min_x']}..{bounds['max_x']}, y {bounds['min_y']}..{bounds['max_y']} mm "
        f"({bounds['width'] / 1000:.2f} × {bounds['height'] / 1000:.2f} m)"
    )
