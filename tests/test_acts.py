"""Tests for the act vocabulary and the angle model.

Run: .venv/bin/python -m unittest discover -s tests -p "test_*.py"

The interesting logic here is the conversion from an angle to a hold duration, because that is
what turns a useless ~200° pulse into aimable movement. It also has to be clamped: a 0° or a
900° request must not produce a zero or an absurd hold.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from server import acts  # noqa: E402


class TurnHoldTests(unittest.TestCase):
    def test_known_angles(self) -> None:
        # Explicit rate: the arithmetic must be degrees / rate.
        self.assertEqual(acts.turn_hold_ms(45, 50), 900)
        self.assertEqual(acts.turn_hold_ms(90, 50), 1800)
        self.assertEqual(acts.turn_hold_ms(180, 50), 3600)
        self.assertEqual(acts.turn_hold_ms(15, 50), 300)

    def test_default_rate_is_the_measured_one(self) -> None:
        rate = acts.DEFAULT_TURN_RATE_DEG_S
        expected = round(1000 * 45 / rate)
        self.assertEqual(acts.turn_hold_ms(45), expected)

    def test_scales_with_rate(self) -> None:
        self.assertEqual(acts.turn_hold_ms(45, 45), 1000)
        self.assertEqual(acts.turn_hold_ms(45, 90), 500)

    def test_never_zero(self) -> None:
        self.assertGreaterEqual(acts.turn_hold_ms(0, 50), acts.MIN_TURN_HOLD_MS)
        self.assertGreaterEqual(acts.turn_hold_ms(0.01, 50), acts.MIN_TURN_HOLD_MS)

    def test_clamped_to_one_revolution(self) -> None:
        self.assertEqual(acts.turn_hold_ms(360, 50), 7200)
        self.assertEqual(acts.turn_hold_ms(900, 50), 7200)

    def test_negative_angle_is_a_magnitude(self) -> None:
        self.assertEqual(acts.turn_hold_ms(-45, 50), 900)

    def test_rejects_non_positive_rate(self) -> None:
        with self.assertRaises(ValueError):
            acts.turn_hold_ms(45, 0)


class TurnActTests(unittest.TestCase):
    def test_direction_mapping(self) -> None:
        self.assertEqual(acts.turn_act("left"), "turnLeft")
        self.assertEqual(acts.turn_act("right"), "turnRight")

    def test_rejects_unknown_direction(self) -> None:
        with self.assertRaises(ValueError):
            acts.turn_act("sideways")


class PayloadTests(unittest.TestCase):
    def test_forward_needs_no_a(self) -> None:
        self.assertEqual(acts.move_payload("forward"), {"act": "forward"})

    def test_turn_requires_a(self) -> None:
        # measured: {"act":"turnLeft"} alone is refused with 20011
        self.assertEqual(acts.move_payload("turnLeft", 178), {"act": "turnLeft", "a": 178})

    def test_turn_defaults_a_to_zero_without_a_pose(self) -> None:
        self.assertEqual(acts.move_payload("turnRight", None), {"act": "turnRight", "a": 0})

    def test_explicit_angle_wins(self) -> None:
        body = acts.move_payload("turnLeft", 178, angle=90)
        self.assertEqual(body["a"], 90)

    def test_stop_is_bare(self) -> None:
        self.assertEqual(acts.move_payload("stop"), {"act": "stop"})


class ErrorHintTests(unittest.TestCase):
    def test_20004_explains_legacy_names(self) -> None:
        hint = acts.explain_code(20004, "SpinLeft")
        self.assertIn("turnLeft", hint or "")

    def test_20011_explains_missing_a(self) -> None:
        self.assertIn("'a' field", acts.explain_code(20011, "turnLeft") or "")

    def test_success_has_no_hint(self) -> None:
        self.assertIsNone(acts.explain_code(0, "turnLeft"))


if __name__ == "__main__":
    unittest.main()
