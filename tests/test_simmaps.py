"""Tests for the synthetic simulator map's room helpers.

The simulator is not a protocol oracle; these tests pin the small pieces M4 relies on:
the room centres used after a `freeClean`, and parsing the per-room
`"<count>,<room>[;<count>,<room>]"` value.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from server.brands.ecovacs import mapdata, simmaps  # noqa: E402


class SimulatedRoomTests(unittest.TestCase):
    def test_room_rows_report_the_centres_the_simulator_uses(self) -> None:
        rooms = mapdata.decode_map_set(simmaps.map_set_reply()["body"]["data"]["subsets"])["rooms"]
        centres = {room["id"]: (room["center_x_mm"], room["center_y_mm"]) for room in rooms}
        self.assertEqual(centres, {str(room): point for room, point in simmaps.SIM_ROOM_CENTRES.items()})
        self.assertEqual(simmaps.SIM_ROOM_CENTRES[1], (2000, 3000))
        self.assertEqual(simmaps.SIM_ROOM_CENTRES[2], (5800, 1700))
        self.assertEqual(simmaps.SIM_ROOM_CENTRES[3], (5800, 4400))

    def test_free_clean_parser_finds_the_first_known_room(self) -> None:
        self.assertEqual(simmaps.parse_free_clean_room("1,2"), 2)
        self.assertEqual(simmaps.parse_free_clean_room("3,2;1,1"), 2)
        self.assertEqual(simmaps.parse_free_clean_room("2, 1"), 1)  # spaces tolerated
        self.assertEqual(simmaps.parse_free_clean_room("1,3"), 3)
        self.assertIsNone(simmaps.parse_free_clean_room("1,99"))
        self.assertIsNone(simmaps.parse_free_clean_room("junk"))
        self.assertIsNone(simmaps.parse_free_clean_room("1"))
        self.assertIsNone(simmaps.parse_free_clean_room(""))

    def test_free_clean_parser_preserves_every_known_room(self) -> None:
        self.assertEqual(simmaps.parse_free_clean_rooms("1,2"), [2])
        self.assertEqual(simmaps.parse_free_clean_rooms("1,1;1,2;1,3"), [1, 2, 3])
        self.assertEqual(simmaps.parse_free_clean_rooms("2,2;1,1"), [2, 1])
        self.assertEqual(simmaps.parse_free_clean_rooms("1,1;1,1"), [1])  # duplicates
        self.assertEqual(simmaps.parse_free_clean_rooms("1,99;1,2"), [2])  # unknown skipped
        self.assertEqual(simmaps.parse_free_clean_rooms("junk;1,1"), [1])
        self.assertEqual(simmaps.parse_free_clean_rooms(""), [])


if __name__ == "__main__":
    unittest.main()
