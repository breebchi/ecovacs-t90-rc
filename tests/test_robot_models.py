"""Contract tests for the brand-neutral model-family seam (server/robot/models.py).

A brand is a family: DeviceMatch recognises a discovered robot, ModelProfile declares one
generation (protocol label, capabilities, verification status) and ModelCatalog resolves the
active profile in matching order, with an operator-forced path and a documented borrowed
fallback. These tests pin the matching/normalization edge cases and the resolution
semantics - no brand and no hub involved.
"""

from __future__ import annotations

import json
import sys
import unittest
from dataclasses import FrozenInstanceError
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from server.robot import (  # noqa: E402
    CleaningCapabilities,
    DeviceMatch,
    ModelCatalog,
    ModelProfile,
    MotionCapabilities,
    ProfileResolution,
    RobotCapabilities,
)
from server.robot.registry import BrandRegistry  # noqa: E402
from support import FakeBrandPlugin  # noqa: E402


# --------------------------------------------------------------------------------------
# DeviceMatch
# --------------------------------------------------------------------------------------
class DeviceMatchTests(unittest.TestCase):
    def test_an_empty_matcher_never_matches(self) -> None:
        matcher = DeviceMatch()
        self.assertFalse(matcher.matches())
        self.assertFalse(matcher.matches(device_class="twunby"))
        self.assertFalse(matcher.matches(model="DEEBOT T90 PRO OMNI"))
        self.assertFalse(
            matcher.matches(device_class="twunby", model="DEEBOT T90 PRO OMNI")
        )
        self.assertEqual(
            matcher.as_dict(), {"device_classes": [], "model_patterns": []}
        )

    def test_class_match_is_exact_and_case_insensitive(self) -> None:
        matcher = DeviceMatch(device_classes=frozenset({"twunby"}))
        self.assertTrue(matcher.matches(device_class="twunby"))
        self.assertTrue(matcher.matches(device_class="TWUNBY"))
        self.assertTrue(matcher.matches(device_class="  TwUnBy  "))
        self.assertFalse(matcher.matches(device_class="twunby2"))
        self.assertFalse(matcher.matches(device_class="twun"))
        # The model string does not stand in for the class unless a pattern says so.
        self.assertFalse(matcher.matches(model="twunby"))

    def test_classes_are_normalized_and_sorted_on_construction(self) -> None:
        matcher = DeviceMatch(device_classes=[" TWUNBY ", "", "  ", "Old"])
        self.assertEqual(
            matcher.as_dict()["device_classes"], ["old", "twunby"]
        )
        self.assertTrue(matcher.matches(device_class="OLD"))
        self.assertFalse(matcher.matches(device_class=""))

    def test_model_patterns_are_case_insensitive_substrings(self) -> None:
        matcher = DeviceMatch(model_patterns=("t90",))
        for model in (
            "DEEBOT T90 PRO OMNI",
            "deebot t90",
            "T90",
            "  DEEBOT t90  ",
            "t90x",
        ):
            with self.subTest(model=model):
                self.assertTrue(matcher.matches(model=model))
        for model in ("DEEBOT X1", "", "  ", None):
            with self.subTest(model=model):
                self.assertFalse(matcher.matches(model=model))

    def test_patterns_are_normalized_and_empties_dropped(self) -> None:
        matcher = DeviceMatch(model_patterns=(" T90 ", "", "   ", "PRO"))
        self.assertEqual(
            matcher.as_dict()["model_patterns"], ["t90", "pro"]
        )
        self.assertTrue(matcher.matches(model="deebot t90 pro"))
        self.assertTrue(matcher.matches(model="pro omni"))
        self.assertFalse(matcher.matches(model="deebot omni"))

    def test_either_side_is_enough(self) -> None:
        class_only = DeviceMatch(device_classes=frozenset({"class-a"}))
        model_only = DeviceMatch(model_patterns=("family-b",))
        both = DeviceMatch(
            device_classes=frozenset({"class-a"}), model_patterns=("family-b",)
        )
        self.assertTrue(class_only.matches(device_class="class-a", model="other"))
        self.assertFalse(class_only.matches(device_class="class-c", model="family-b"))
        self.assertTrue(model_only.matches(device_class="class-c", model="family-b"))
        self.assertFalse(model_only.matches(device_class="class-a", model="none"))
        self.assertTrue(both.matches(device_class="class-a", model="none"))
        self.assertTrue(both.matches(device_class="none", model="family-b"))
        self.assertFalse(both.matches(device_class="none", model="none"))

    def test_as_dict_shape_and_json(self) -> None:
        matcher = DeviceMatch(
            device_classes=frozenset({"b", "a"}), model_patterns=("two", "one")
        )
        payload = matcher.as_dict()
        self.assertEqual(set(payload), {"device_classes", "model_patterns"})
        self.assertEqual(payload["device_classes"], ["a", "b"])
        self.assertEqual(payload["model_patterns"], ["two", "one"])  # insertion order
        json.dumps(payload)

    def test_match_is_frozen(self) -> None:
        matcher = DeviceMatch(device_classes=frozenset({"a"}))
        with self.assertRaises(FrozenInstanceError):
            matcher.device_classes = frozenset({"b"})  # type: ignore[misc]


# --------------------------------------------------------------------------------------
# ModelProfile
# --------------------------------------------------------------------------------------
class ModelProfileTests(unittest.TestCase):
    def test_id_is_required_and_must_not_contain_whitespace(self) -> None:
        with self.assertRaises(ValueError):
            ModelProfile(id="")
        with self.assertRaises(ValueError):
            ModelProfile(id="   ")
        with self.assertRaises(ValueError):
            ModelProfile(id="gen 1")
        with self.assertRaises(ValueError):
            ModelProfile(id="gen\t1")

    def test_id_is_normalized_and_label_defaults_to_it(self) -> None:
        profile = ModelProfile(id=" t90 ")
        self.assertEqual(profile.id, "t90")
        self.assertEqual(profile.label, "t90")
        no_labels = ModelProfile(id=" gen1 ", label="")
        self.assertEqual(no_labels.id, "gen1")
        self.assertEqual(no_labels.label, "gen1")
        labelled = ModelProfile(id="t90", label="T90 (measured)")
        self.assertEqual(labelled.label, "T90 (measured)")

    def test_defaults(self) -> None:
        profile = ModelProfile(id="gen1")
        self.assertEqual(profile.label, "gen1")
        self.assertEqual(profile.match, DeviceMatch())
        self.assertIsNone(profile.capabilities)
        self.assertEqual(profile.protocol, "")
        self.assertFalse(profile.verified)
        self.assertEqual(profile.note, "")

    def test_as_dict_shape(self) -> None:
        capabilities = RobotCapabilities(
            motion=MotionCapabilities(acts=frozenset({"forward", "stop"})),
            cleaning=CleaningCapabilities(clean_types=frozenset({"auto"})),
        )
        profile = ModelProfile(
            id="gen1",
            label="Generation 1",
            match=DeviceMatch(
                device_classes=frozenset({"class1"}),
                model_patterns=("gen1",),
            ),
            capabilities=capabilities,
            protocol="fake-proto-v1",
            verified=False,
            note="UNVERIFIED",
        )
        payload = profile.as_dict()
        self.assertEqual(
            set(payload),
            {
                "id",
                "label",
                "protocol",
                "verified",
                "note",
                "match",
                "capabilities",
            },
        )
        self.assertEqual(payload["id"], "gen1")
        self.assertEqual(payload["label"], "Generation 1")
        self.assertEqual(payload["protocol"], "fake-proto-v1")
        self.assertIs(payload["verified"], False)
        self.assertEqual(payload["note"], "UNVERIFIED")
        self.assertEqual(
            payload["match"],
            {"device_classes": ["class1"], "model_patterns": ["gen1"]},
        )
        self.assertEqual(payload["capabilities"], capabilities.as_dict())
        json.dumps(payload)

    def test_capabilities_are_nullable_for_runtime_driven_brands(self) -> None:
        payload = ModelProfile(id="runtime").as_dict()
        self.assertIsNone(payload["capabilities"])

    def test_matches_delegates_to_the_device_match(self) -> None:
        profile = ModelProfile(
            id="gen1",
            match=DeviceMatch(
                device_classes=frozenset({"class1"}), model_patterns=("gen1",)
            ),
        )
        self.assertTrue(profile.matches(device_class="CLASS1"))
        self.assertTrue(profile.matches(model="deebot gen1 plus"))
        self.assertFalse(profile.matches(device_class="other", model="other"))

    def test_profile_is_frozen(self) -> None:
        profile = ModelProfile(id="gen1")
        with self.assertRaises(FrozenInstanceError):
            profile.id = "gen2"  # type: ignore[misc]


# --------------------------------------------------------------------------------------
# ModelCatalog
# --------------------------------------------------------------------------------------
def _family() -> tuple[ModelProfile, ModelProfile, ModelProfile, ModelCatalog]:
    gen1 = ModelProfile(
        id="gen1",
        label="Generation 1",
        match=DeviceMatch(device_classes=frozenset({"class1"})),
        protocol="proto-a",
        verified=True,
    )
    gen2 = ModelProfile(
        id="gen2",
        label="Generation 2",
        match=DeviceMatch(model_patterns=("gen2",)),
        protocol="proto-b",
        verified=False,
    )
    fallback = ModelProfile(id="fallback", label="Fallback", verified=False)
    catalog = ModelCatalog([gen1, gen2, fallback], default=fallback, name="fake")
    return gen1, gen2, fallback, catalog


class ModelCatalogTests(unittest.TestCase):
    def test_introspection(self) -> None:
        gen1, gen2, fallback, catalog = _family()
        self.assertEqual(catalog.name, "fake")
        self.assertEqual(len(catalog), 3)
        self.assertEqual(catalog.ids(), ("gen1", "gen2", "fallback"))
        self.assertEqual(catalog.known(), (gen1, gen2, fallback))
        self.assertIs(catalog.default, fallback)
        self.assertIn("gen1", catalog)
        self.assertIn(" gen2 ", catalog)
        self.assertNotIn("missing", catalog)
        self.assertNotIn(123, catalog)

    def test_default_is_the_first_profile_when_omitted(self) -> None:
        gen1, gen2, _, _ = _family()
        catalog = ModelCatalog([gen1, gen2])
        self.assertIs(catalog.default, gen1)

    def test_catalog_needs_a_profile_and_a_registered_default(self) -> None:
        with self.assertRaises(ValueError):
            ModelCatalog([])
        gen1, _, fallback, _ = _family()
        with self.assertRaises(ValueError):
            ModelCatalog([gen1], default=fallback)

    def test_as_dicts_preserve_catalogue_order(self) -> None:
        _, _, _, catalog = _family()
        payloads = catalog.as_dicts()
        self.assertEqual([payload["id"] for payload in payloads], ["gen1", "gen2", "fallback"])
        self.assertEqual([payload["verified"] for payload in payloads], [True, False, False])
        self.assertEqual(payloads[0]["protocol"], "proto-a")
        json.dumps(payloads)

    def test_get_normalizes_whitespace_only(self) -> None:
        gen1, _, _, catalog = _family()
        self.assertIs(catalog.get("gen1"), gen1)
        self.assertIs(catalog.get(" gen1 "), gen1)
        with self.assertRaises(ValueError) as context:
            catalog.get("GEN1")
        message = str(context.exception)
        self.assertIn("unknown fake model profile", message)
        self.assertIn("gen1", message)
        self.assertIn("fallback", message)

    def test_register_is_idempotent_for_the_same_profile(self) -> None:
        _, _, _, catalog = _family()
        gen1 = catalog.get("gen1")
        self.assertIs(catalog.register(gen1), gen1)
        self.assertEqual(len(catalog), 3)

    def test_duplicate_id_with_a_different_profile_is_rejected(self) -> None:
        gen1, _, _, catalog = _family()
        clone = ModelProfile(id=gen1.id, label="Clone")
        with self.assertRaises(ValueError):
            catalog.register(clone)

    def test_whitespace_in_ids_is_normalized_consistently(self) -> None:
        # Regression: __post_init__ strips the id, so the catalog key, 'in', get() and
        # forced lookups must all agree (they disagreed while the raw id was stored).
        profile = ModelProfile(
            id="  gen1  ", match=DeviceMatch(device_classes=frozenset({"class1"}))
        )
        catalog = ModelCatalog([profile], name="fake")
        self.assertEqual(profile.id, "gen1")
        self.assertEqual(catalog.ids(), ("gen1",))
        self.assertIn("gen1", catalog)
        self.assertIn("  gen1  ", catalog)
        self.assertIs(catalog.get("gen1"), profile)
        self.assertIs(catalog.get(" gen1 "), profile)
        self.assertIs(catalog.resolve(forced_id=" gen1 ").profile, profile)
        self.assertEqual(catalog.as_dicts()[0]["id"], "gen1")
        # Duplicate detection sees the normalized id too.
        with self.assertRaises(ValueError):
            catalog.register(ModelProfile(id=" gen1 "))

    def test_register_appends_and_is_visible_to_resolution(self) -> None:
        _, _, _, catalog = _family()
        late = ModelProfile(
            id="late",
            match=DeviceMatch(model_patterns=("late-model",)),
            verified=False,
        )
        self.assertIs(catalog.register(late), late)
        self.assertEqual(catalog.ids(), ("gen1", "gen2", "fallback", "late"))
        resolution = catalog.resolve(model="late-model plus")
        self.assertIs(resolution.profile, late)
        self.assertTrue(resolution.matched)

    # -- resolution ------------------------------------------------------------------
    def test_resolution_by_device_class(self) -> None:
        gen1, _, _, catalog = _family()
        resolution = catalog.resolve(device_class=" CLASS1 ")
        self.assertIs(resolution.profile, gen1)
        self.assertTrue(resolution.matched)
        self.assertFalse(resolution.forced)
        self.assertTrue(resolution.supported)
        self.assertFalse(resolution.borrowed)

    def test_resolution_by_model_pattern(self) -> None:
        _, gen2, _, catalog = _family()
        resolution = catalog.resolve(model="DEEBOT GEN2 PRO")
        self.assertIs(resolution.profile, gen2)
        self.assertTrue(resolution.matched)

    def test_resolution_matches_in_insertion_order(self) -> None:
        first = ModelProfile(id="first", match=DeviceMatch(model_patterns=("shared",)))
        second = ModelProfile(id="second", match=DeviceMatch(model_patterns=("shared",)))
        forward = ModelCatalog([first, second])
        backward = ModelCatalog([second, first])
        self.assertIs(forward.resolve(model="shared-model").profile, first)
        self.assertIs(backward.resolve(model="shared-model").profile, second)

    def test_resolution_unknown_borrows_the_default(self) -> None:
        _, _, fallback, catalog = _family()
        resolution = catalog.resolve(device_class="mystery", model="mystery")
        self.assertIs(resolution.profile, fallback)
        self.assertFalse(resolution.matched)
        self.assertFalse(resolution.forced)
        self.assertFalse(resolution.supported)
        self.assertTrue(resolution.borrowed)
        # No discovery hints at all is also a borrow, not an error.
        self.assertIs(catalog.resolve().profile, fallback)
        self.assertIs(catalog.resolve(device_class=None, model=None).profile, fallback)

    def test_forced_id_wins_over_a_match(self) -> None:
        _, gen2, fallback, catalog = _family()
        resolution = catalog.resolve(
            device_class="class1", model="gen2 model", forced_id="fallback"
        )
        self.assertIs(resolution.profile, fallback)
        self.assertFalse(resolution.matched)
        self.assertTrue(resolution.forced)
        self.assertTrue(resolution.supported)
        self.assertFalse(resolution.borrowed)
        self.assertIs(
            catalog.resolve(device_class="class1", forced_id=" gen2 ").profile, gen2
        )

    def test_empty_forced_id_resolves_normally(self) -> None:
        gen1, _, _, catalog = _family()
        self.assertIs(catalog.resolve(device_class="class1", forced_id="").profile, gen1)
        self.assertIs(
            catalog.resolve(device_class="class1", forced_id="   ").profile, gen1
        )

    def test_unknown_forced_id_is_an_error_listing_ids(self) -> None:
        _, _, _, catalog = _family()
        with self.assertRaises(ValueError) as context:
            catalog.resolve(forced_id="GEN1")  # ids are exact/case-sensitive
        message = str(context.exception)
        self.assertIn("GEN1", message)
        for profile_id in ("gen1", "gen2", "fallback"):
            self.assertIn(profile_id, message)


# --------------------------------------------------------------------------------------
# ProfileResolution
# --------------------------------------------------------------------------------------
class ProfileResolutionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.profile = ModelProfile(id="gen1")

    def test_supported_follows_matched_or_forced(self) -> None:
        cases = [
            (dict(matched=True, forced=False), True, False),
            (dict(matched=False, forced=True), True, False),
            (dict(matched=True, forced=True), True, False),
            (dict(matched=False, forced=False), False, True),
        ]
        for kwargs, supported, borrowed in cases:
            with self.subTest(kwargs=kwargs):
                resolution = ProfileResolution(self.profile, **kwargs)
                self.assertEqual(resolution.supported, supported)
                self.assertEqual(resolution.borrowed, borrowed)

    def test_defaults_are_a_borrowed_resolution(self) -> None:
        resolution = ProfileResolution(self.profile)
        self.assertFalse(resolution.matched)
        self.assertFalse(resolution.forced)
        self.assertFalse(resolution.supported)
        self.assertTrue(resolution.borrowed)


# --------------------------------------------------------------------------------------
# catalogue -> registry.describe()
# --------------------------------------------------------------------------------------
class CatalogDescribeTests(unittest.TestCase):
    def test_describe_reports_the_catalogues_model_metadata(self) -> None:
        _, _, _, catalog = _family()
        registry = BrandRegistry()
        registry.register(FakeBrandPlugin("fake", models=catalog.known()))
        described = registry.describe()
        self.assertEqual(len(described), 1)
        self.assertEqual(
            described[0]["models"], catalog.as_dicts()
        )


if __name__ == "__main__":
    unittest.main()
