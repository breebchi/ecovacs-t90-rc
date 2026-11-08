"""Tests for the map payload decoder.

Run: .venv/bin/python -m unittest discover -s tests -p "test_*.py"

These are deliberately synthetic: the real payloads are a floor plan and are not committed.
The points here are small made-up shapes, enough to pin down the grammar (outline break
markers, closed room polygons, packed trace records, base64+zstd) without copying a home.
"""

from __future__ import annotations

import base64
import json
import struct
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from server.brands.ecovacs import mapdata  # noqa: E402


def _compress_zstd(raw: bytes) -> bytes:
    """Compress for a test fixture, or skip on a Python without a zstd implementation."""
    try:
        from compression import zstd  # Python 3.14+
    except ImportError:
        try:
            import zstandard  # type: ignore[import-not-found]
        except ImportError as exc:
            raise unittest.SkipTest(
                "these fixtures need Python 3.14+ or the optional `zstandard` package"
            ) from exc
        return zstandard.ZstdCompressor().compress(raw)
    return zstd.compress(raw)


def _payload(value: object) -> str:
    raw = json.dumps(value).encode("utf-8")
    return base64.b64encode(_compress_zstd(raw)).decode("ascii")


def _reply(data: object) -> dict[str, object]:
    return {
        "ret": "ok",
        "resp": {
            "body": {"code": 0, "data": data, "msg": "ok"},
            "header": {"fwVer": "1.103.0"},
        },
    }


def _entry(mid: str, **overrides: object) -> dict[str, object]:
    entry: dict[str, object] = {
        "mid": mid,
        "name": f"Map {mid}",
        "using": 0,
        "userUsing": 0,
        "built": 0,
        "index": 0,
        "angle": 0,
    }
    entry.update(overrides)
    return entry


class ActiveMapTests(unittest.TestCase):
    def test_picks_the_entry_the_user_is_using(self) -> None:
        reply = _reply(
            {
                "enable": 0,
                "info": [
                    _entry("0", index=3),
                    _entry("111", using=1, userUsing=1, built=1),
                    _entry("222", using=1, userUsing=0, built=1, index=1),
                ],
            }
        )
        active = mapdata.select_active_map(reply)
        self.assertEqual(mapdata.map_id(active), "111")

    def test_ignores_empty_mid_slots(self) -> None:
        reply = _reply({"info": [_entry("0"), _entry("")]})
        with self.assertRaises(mapdata.MapDataError):
            mapdata.select_active_map(reply)

    def test_override_can_name_an_unlisted_mid(self) -> None:
        reply = _reply({"info": [_entry("111", using=1, userUsing=1)]})
        active = mapdata.select_active_map(reply, "999")
        self.assertEqual(mapdata.map_id(active), "999")

    def test_override_prefers_the_listed_entry(self) -> None:
        reply = _reply({"info": [_entry("111", name="Kitchen map", angle=90)]})
        active = mapdata.select_active_map(reply, "111")
        self.assertEqual(active["name"], "Kitchen map")
        self.assertEqual(active["angle"], 90)

    def test_missing_info_is_an_error(self) -> None:
        with self.assertRaises(mapdata.MapDataError):
            mapdata.cached_map_entries(_reply({"maps": []}))


class MapInfoTests(unittest.TestCase):
    def test_parses_layers_outline_breaks_and_closed_rooms(self) -> None:
        decoded = mapdata.decode_map_info(
            _payload(
                [
                    ["1", "0;0,0,1;100,0,1;100,100,3-1-0;200,100,1"],
                    ["2", "2;0,0;10,0;10,10"],
                    ["6", "2;0,0;5,0;5,5;0,5"],
                    ["5"],
                ]
            )
        )
        self.assertEqual(decoded["compression"], "zstd")
        self.assertEqual(decoded["layer_count"], 4)
        self.assertEqual(decoded["units"], "mm")

        outline, room, blockline, unknown = decoded["layers"]
        self.assertEqual(outline["meaning"], "outline")
        self.assertFalse(outline["entries"][0]["closed"])
        self.assertEqual(outline["entries"][0]["break_at"], [2])
        self.assertEqual(outline["entries"][0]["point_count"], 4)

        self.assertEqual(room["meaning"], "room")
        self.assertTrue(room["entries"][0]["closed"])
        self.assertEqual(room["entries"][0]["id"], "2")
        self.assertEqual(blockline["meaning"], "blockline")
        self.assertEqual(unknown["entry_count"], 0)

        self.assertEqual(decoded["bounds_source"], "outline")
        self.assertEqual(decoded["bounds"]["width"], 200)
        self.assertEqual(decoded["bounds"]["height"], 100)

    def test_rejects_a_layer_that_is_not_a_list(self) -> None:
        with self.assertRaises(mapdata.MapDataError):
            mapdata.decode_map_info(_payload(["1", "0;0,0"]))

    def test_rejects_non_json_payload(self) -> None:
        value = base64.b64encode(_compress_zstd(b"not json")).decode("ascii")
        with self.assertRaises(mapdata.MapDataError):
            mapdata.decode_map_info(value)


class MapSetTests(unittest.TestCase):
    def test_parses_the_twelve_field_t90_room(self) -> None:
        decoded = mapdata.decode_map_set(
            _payload(
                [
                    [
                        "2",
                        "Bathroom",
                        "0",
                        "6",
                        "7",
                        "1825",
                        "-1725",
                        "1-0-2",
                        " ",
                        "1",
                        "0",
                        "0",
                    ]
                ]
            )
        )
        self.assertEqual(decoded["room_count"], 1)
        room = decoded["rooms"][0]
        self.assertEqual(room["id"], "2")
        self.assertEqual(room["name"], "Bathroom")
        self.assertEqual(room["connected_rooms"], ["6"])
        self.assertEqual(room["clean_order"], 7)
        self.assertEqual((room["center_x_mm"], room["center_y_mm"]), (1825, -1725))
        self.assertEqual(room["clean_config"], "1-0-2")
        self.assertEqual(room["clean_config_parts"], [1, 0, 2])
        self.assertEqual(room["floor_type"], "1")
        self.assertEqual(room["raw"][1], "Bathroom")

    def test_splits_a_multi_room_adjacency_list(self) -> None:
        room = mapdata.parse_room_row(
            ["6", "Hall", "0", "2-5-7-8-10", "6", "2625", "275", "1-0-2", " ", "1", "0", "0"]
        )
        self.assertEqual(room["connected_rooms"], ["2", "5", "7", "8", "10"])


class TraceTests(unittest.TestCase):
    def test_unpacks_five_byte_records_and_the_pen_up_bit(self) -> None:
        packed = struct.pack("<hhB", 10, 20, 0) + struct.pack("<hhB", 30, 40, 0x80)
        value = base64.b64encode(_compress_zstd(packed)).decode("ascii")
        decoded = mapdata.decode_trace(value, start=0, total=2)
        self.assertEqual(decoded["point_count"], 2)
        self.assertEqual(decoded["total_count"], 2)
        self.assertEqual(decoded["points"], [
            {"x": 10, "y": 20, "connected": True},
            {"x": 30, "y": 40, "connected": False},
        ])

    def test_empty_trace_is_valid(self) -> None:
        decoded = mapdata.decode_trace("", start=0, total=0)
        self.assertEqual(decoded["point_count"], 0)
        self.assertEqual(decoded["points"], [])
        self.assertIsNone(decoded["compression"])

    def test_rejects_a_partial_record(self) -> None:
        value = base64.b64encode(_compress_zstd(b"\x01\x02\x03")).decode("ascii")
        with self.assertRaises(mapdata.MapDataError):
            mapdata.decode_trace(value)


class PayloadTests(unittest.TestCase):
    def test_rejects_invalid_base64(self) -> None:
        with self.assertRaises(mapdata.MapDataError):
            mapdata.decompress_payload("not base64 !!")

    def test_rejects_unknown_compression(self) -> None:
        value = base64.b64encode(b"\xde\xad\xbe\xef" * 4).decode("ascii")
        with self.assertRaises(mapdata.MapDataError):
            mapdata.decompress_payload(value)

    def test_bounds_text_includes_millimetres_and_metres(self) -> None:
        text = mapdata.bounds_text(
            {"min_x": -1000, "max_x": 9000, "min_y": -2000, "max_y": 8000,
             "width": 10000, "height": 10000}
        )
        self.assertIn("x -1000..9000", text)
        self.assertIn("10.00 × 10.00 m", text)


if __name__ == "__main__":
    unittest.main()
