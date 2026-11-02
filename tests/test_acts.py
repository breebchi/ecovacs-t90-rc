"""Tests for the Ecovacs motion dialect, now model-profile data.

Run: .venv/bin/python -m unittest discover -s tests -p "test_*.py"

The measured T90 facts stay pinned here:

* turns need the 'a' filler field (else firmware error 20011) and use the friendly act
  names as-is;
* the older Ecovacs dialect spells turns SpinLeft / SpinRight / trunAround and must NOT get
  the 'a' filler (it is UNVERIFIED, from the protocol notes);
* the angle -> hold conversion (turn_hold_ms) and the brand-neutral
  MotionCapabilities.turn_hold_s mirror each other, including the clamps: a 0 degree request
  becomes a minimum nudge and anything past one revolution is clamped.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from server.brands.ecovacs import motion  # noqa: E402
from server.brands.ecovacs.models import LEGACY_MODEL, T90_MODEL  # noqa: E402


class TurnHoldTests(unittest.TestCase):
    def test_known_angles(self) -> None:
        # Explicit rate: the arithmetic must be degrees / rate.
        self.assertEqual(motion.turn_hold_ms(45, 50), 900)
        self.assertEqual(motion.turn_hold_ms(90, 50), 1800)
        self.assertEqual(motion.turn_hold_ms(180, 50), 3600)
        self.assertEqual(motion.turn_hold_ms(15, 50), 300)

    def test_default_rate_is_the_measured_one(self) -> None:
        rate = motion.DEFAULT_TURN_RATE_DEG_S
        expected = round(1000 * 45 / rate)
        self.assertEqual(motion.turn_hold_ms(45), expected)

    def test_scales_with_rate(self) -> None:
        self.assertEqual(motion.turn_hold_ms(45, 45), 1000)
        self.assertEqual(motion.turn_hold_ms(45, 90), 500)

    def test_never_zero(self) -> None:
        self.assertGreaterEqual(motion.turn_hold_ms(0, 50), motion.MIN_TURN_HOLD_MS)
        self.assertGreaterEqual(motion.turn_hold_ms(0.01, 50), motion.MIN_TURN_HOLD_MS)

    def test_clamped_to_one_revolution(self) -> None:
        self.assertEqual(motion.turn_hold_ms(360, 50), 7200)
        self.assertEqual(motion.turn_hold_ms(900, 50), 7200)

    def test_negative_angle_is_a_magnitude(self) -> None:
        self.assertEqual(motion.turn_hold_ms(-45, 50), 900)

    def test_rejects_non_positive_rate(self) -> None:
        with self.assertRaises(ValueError):
            motion.turn_hold_ms(45, 0)


class CapabilityTurnHoldTests(unittest.TestCase):
    """The hub drives turns through MotionCapabilities.turn_hold_s (seconds)."""

    def setUp(self) -> None:
        self.motion = T90_MODEL.capabilities().motion

    def test_matches_the_measured_definition(self) -> None:
        for degrees in (15, 30, 45, 90, 180):
            with self.subTest(degrees=degrees):
                expected = min(float(degrees), motion.MAX_TURN_DEGREES) / 51.4
                self.assertAlmostEqual(self.motion.turn_hold_s(degrees), expected)
                self.assertAlmostEqual(
                    self.motion.turn_hold_s(degrees),
                    motion.turn_hold_ms(degrees) / 1000,
                    delta=0.001,  # turn_hold_ms rounds to whole milliseconds
                )

    def test_minimum_hold(self) -> None:
        self.assertEqual(self.motion.turn_min_hold_s, motion.MIN_TURN_HOLD_MS / 1000)
        self.assertEqual(self.motion.turn_hold_s(0), motion.MIN_TURN_HOLD_MS / 1000)
        self.assertEqual(self.motion.turn_hold_s(0.01), motion.MIN_TURN_HOLD_MS / 1000)

    def test_clamped_to_one_revolution(self) -> None:
        self.assertAlmostEqual(
            self.motion.turn_hold_s(900), motion.MAX_TURN_DEGREES / 51.4
        )

    def test_negative_angle_is_a_magnitude(self) -> None:
        self.assertAlmostEqual(self.motion.turn_hold_s(-45), 45 / 51.4)


class TurnActTests(unittest.TestCase):
    def test_direction_mapping(self) -> None:
        self.assertEqual(motion.turn_act("left"), "turnLeft")
        self.assertEqual(motion.turn_act("right"), "turnRight")

    def test_rejects_unknown_direction(self) -> None:
        with self.assertRaises(ValueError):
            motion.turn_act("sideways")


class WireActTests(unittest.TestCase):
    def test_t90_uses_the_friendly_names_as_is(self) -> None:
        for act in motion.DRIVE_ACTS:
            with self.subTest(act=act):
                self.assertEqual(T90_MODEL.wire_act(act), act)
                self.assertEqual(motion.wire_act(T90_MODEL, act), act)

    def test_legacy_uses_the_old_spellings(self) -> None:
        self.assertEqual(LEGACY_MODEL.wire_act("turnLeft"), "SpinLeft")
        self.assertEqual(LEGACY_MODEL.wire_act("turnRight"), "SpinRight")
        self.assertEqual(LEGACY_MODEL.wire_act("turnAround"), "trunAround")
        self.assertEqual(LEGACY_MODEL.wire_act("forward"), "forward")
        self.assertEqual(LEGACY_MODEL.wire_act("stop"), "stop")

    def test_unknown_act_passes_through_for_raw_probing(self) -> None:
        self.assertEqual(T90_MODEL.wire_act("warp"), "warp")
        self.assertEqual(LEGACY_MODEL.wire_act("warp"), "warp")


class PayloadTests(unittest.TestCase):
    def test_forward_needs_no_a(self) -> None:
        self.assertEqual(
            motion.move_payload(T90_MODEL, "forward"), {"act": "forward"}
        )

    def test_t90_turn_requires_a(self) -> None:
        # measured: {"act":"turnLeft"} alone is refused with 20011
        self.assertEqual(
            motion.move_payload(T90_MODEL, "turnLeft", 178),
            {"act": "turnLeft", "a": 178},
        )
        self.assertEqual(
            motion.move_payload(T90_MODEL, "turnAround", 178),
            {"act": "turnAround", "a": 178},
        )

    def test_t90_turn_defaults_a_to_zero_without_a_pose(self) -> None:
        self.assertEqual(
            motion.move_payload(T90_MODEL, "turnRight", None),
            {"act": "turnRight", "a": 0},
        )

    def test_explicit_angle_wins(self) -> None:
        body = motion.move_payload(T90_MODEL, "turnLeft", 178, angle=90)
        self.assertEqual(body["a"], 90)

    def test_stop_is_bare(self) -> None:
        self.assertEqual(motion.move_payload(T90_MODEL, "stop"), {"act": "stop"})

    def test_legacy_turns_never_carry_a(self) -> None:
        self.assertEqual(
            motion.move_payload(LEGACY_MODEL, "turnLeft", 178), {"act": "SpinLeft"}
        )
        self.assertEqual(
            motion.move_payload(LEGACY_MODEL, "turnRight", None), {"act": "SpinRight"}
        )
        self.assertEqual(
            motion.move_payload(LEGACY_MODEL, "turnAround", 178, angle=90),
            {"act": "trunAround"},
        )

    def test_legacy_forward_and_stop_are_bare(self) -> None:
        self.assertEqual(
            motion.move_payload(LEGACY_MODEL, "forward"), {"act": "forward"}
        )
        self.assertEqual(motion.move_payload(LEGACY_MODEL, "stop"), {"act": "stop"})


class ErrorHintTests(unittest.TestCase):
    def test_20004_explains_legacy_names(self) -> None:
        hint = motion.explain_code(20004, "SpinLeft")
        self.assertIn("turnLeft", hint or "")

    def test_20011_explains_missing_a(self) -> None:
        self.assertIn("'a' field", motion.explain_code(20011, "turnLeft") or "")

    def test_success_has_no_hint(self) -> None:
        self.assertIsNone(motion.explain_code(0, "turnLeft"))
        self.assertIsNone(motion.explain_code(None, "turnLeft"))

    def test_other_codes(self) -> None:
        self.assertIn(
            "does not implement that RCP", motion.explain_code(20003, "move") or ""
        )
        self.assertIsNone(motion.explain_code(99999, "move"))


class VocabularyTests(unittest.TestCase):
    def test_canonical_drive_acts_are_stable(self) -> None:
        self.assertEqual(
            motion.DRIVE_ACTS,
            frozenset(
                {"forward", "backward", "turnLeft", "turnRight", "turnAround", "stop"}
            ),
        )
        self.assertEqual(
            motion.TURN_ACTS, frozenset({"turnLeft", "turnRight", "turnAround"})
        )

    def test_describe_acts_mentions_the_a_field(self) -> None:
        self.assertIn("turnLeft", motion.describe_acts())
        self.assertIn("'a'", motion.describe_acts())


if __name__ == "__main__":
    unittest.main()
