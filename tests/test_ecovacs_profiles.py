"""Tests for the Ecovacs model family: profile metadata, dialects and resolution.

The T90 generation is the measured one (fw 1.103.0); the legacy dialect is explicitly
UNVERIFIED and only selectable by id. The brand-neutral ModelProfile half (id/label/protocol/
match/verified/capabilities) is what /api/brands and the driver identity expose; the
EcovacsModel half is the vendor-private dialect. Resolution paths pinned here: device class,
model substring, borrowed unknown-class fallback, forced id and unknown-forced-id error.
"""

from __future__ import annotations

import os
import sys
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from server.brands import register_builtin_brands  # noqa: E402
from server.brands.ecovacs import motion  # noqa: E402
from server.brands.ecovacs.config import EcovacsSettings  # noqa: E402
from server.brands.ecovacs.driver import BRAND_NAME, EcovacsDriver  # noqa: E402
from server.brands.ecovacs.models import (  # noqa: E402
    DEFAULT_MODEL,
    LEGACY_MODEL,
    MODELS,
    PROFILE_CATALOG,
    T90_DEVICE_CLASS,
    T90_MODEL,
    EcovacsModel,
    resolve_model,
)
from server.brands.ecovacs.plugin import EcovacsBrand  # noqa: E402
from server.config import Settings  # noqa: E402
from server.robot.capabilities import (  # noqa: E402
    CANONICAL_CLEAN_TYPES,
    CANONICAL_DRIVE_ACTS,
    CANONICAL_WORK_MODES,
)
from server.robot.models import DeviceMatch, ModelProfile  # noqa: E402
from server.robot.registry import BrandRegistry  # noqa: E402


def _ecovacs(**overrides: object) -> EcovacsSettings:
    """Brand settings built explicitly, so the process environment cannot leak in."""
    values: dict[str, object] = {
        "email": "me@example.com",
        "password": "secret",
        "country": "DE",
        "device": None,
        "force_class": "twunby",
        "profile": "",
        "client_id_file": Path("/tmp/ecovacs-test-client-id"),
        "turn_rate_deg_s": 51.4,
    }
    values.update(overrides)
    return EcovacsSettings(**values)  # type: ignore[arg-type]


class T90ModelTests(unittest.TestCase):
    def setUp(self) -> None:
        self.caps = T90_MODEL.capabilities(_ecovacs())

    def test_motion_capabilities(self) -> None:
        motion_caps = self.caps.motion
        self.assertEqual(motion_caps.acts, frozenset(CANONICAL_DRIVE_ACTS))
        self.assertEqual(motion_caps.style, "pulse")
        self.assertEqual(motion_caps.pulse_gap_s, 5.5)
        self.assertEqual(motion_caps.min_interval_s, 0.25)
        self.assertEqual(motion_caps.turn_style, "hold")
        self.assertEqual(motion_caps.turn_rate_deg_s, 51.4)
        self.assertEqual(motion_caps.turn_steps_deg, (15.0, 30.0, 45.0, 90.0, 180.0))
        self.assertAlmostEqual(motion_caps.turn_hold_s(90), 90 / 51.4)

    def test_cleaning_capabilities(self) -> None:
        cleaning = self.caps.cleaning
        self.assertEqual(cleaning.work_modes, frozenset(CANONICAL_WORK_MODES))
        self.assertEqual(cleaning.clean_types, frozenset(CANONICAL_CLEAN_TYPES))
        self.assertEqual(cleaning.room_count_max, 5)

    def test_station_map_and_raw(self) -> None:
        self.assertTrue(self.caps.station.available)
        self.assertTrue(self.caps.map.available)
        self.assertEqual(self.caps.map.units, "mm")
        self.assertTrue(self.caps.map.rooms)
        self.assertTrue(self.caps.raw_commands)

    def test_neutral_profile_metadata(self) -> None:
        profile = T90_MODEL.profile
        self.assertEqual(T90_MODEL.id, "t90")
        self.assertEqual(profile.id, "t90")
        self.assertEqual(profile.label, "Ecovacs T90 (measured)")
        self.assertTrue(profile.verified)
        self.assertEqual(profile.protocol, "ecovacs-ngiot-v2")
        self.assertTrue(profile.note)
        self.assertEqual(profile.match.device_classes, frozenset({T90_DEVICE_CLASS}))
        self.assertIn("t90", profile.match.model_patterns)
        self.assertIsNotNone(profile.capabilities)

    def test_declared_capabilities_match_the_model(self) -> None:
        # The catalog declares a settings-independent capability set so /api/brands is never
        # null; the connected driver rebuilds it from EcovacsSettings (turn rate included).
        declared = T90_MODEL.profile.capabilities
        self.assertIsNotNone(declared)
        self.assertEqual(declared.as_dict(), self.caps.as_dict())

    def test_profile_as_dict(self) -> None:
        payload = T90_MODEL.profile.as_dict()
        self.assertEqual(
            set(payload),
            {"id", "label", "protocol", "verified", "note", "match", "capabilities"},
        )
        self.assertEqual(payload["id"], "t90")
        self.assertEqual(payload["protocol"], "ecovacs-ngiot-v2")
        self.assertIs(payload["verified"], True)
        self.assertEqual(
            payload["match"],
            {"device_classes": [T90_DEVICE_CLASS], "model_patterns": ["t90"]},
        )
        self.assertEqual(payload["capabilities"], self.caps.as_dict())

    def test_matches_device_class_and_model_pattern(self) -> None:
        profile = T90_MODEL.profile
        self.assertTrue(profile.matches(device_class="TWUNBY"))
        self.assertTrue(profile.matches(model="DEEBOT T90 PRO OMNI"))
        self.assertTrue(profile.matches(device_class="unknown", model="deebot t90"))
        self.assertFalse(profile.matches(device_class="other", model="other"))

    def test_wire_act_mapping_is_identity(self) -> None:
        for act in motion.DRIVE_ACTS:
            with self.subTest(act=act):
                self.assertEqual(T90_MODEL.wire_act(act), act)
                self.assertEqual(motion.wire_act(T90_MODEL, act), act)

    def test_wire_work_mode_mapping_is_identity(self) -> None:
        for mode in CANONICAL_WORK_MODES:
            with self.subTest(mode=mode):
                self.assertEqual(T90_MODEL.wire_work_mode(mode), mode)
        with self.assertRaises(ValueError):
            T90_MODEL.wire_work_mode("turbo")

    def test_turn_payload_requires_the_a_field(self) -> None:
        self.assertEqual(
            motion.move_payload(T90_MODEL, "turnLeft", 178),
            {"act": "turnLeft", "a": 178},
        )
        self.assertEqual(
            motion.move_payload(T90_MODEL, "forward"), {"act": "forward"}
        )

    def test_capability_dict_uses_the_canonical_vocabulary(self) -> None:
        payload = self.caps.as_dict()
        self.assertEqual(payload["drive"]["acts"], sorted(CANONICAL_DRIVE_ACTS))
        self.assertEqual(payload["drive"]["pulse_gap_ms"], 5500)
        self.assertEqual(payload["cleaning"]["work_modes"], list(CANONICAL_WORK_MODES))
        self.assertEqual(payload["cleaning"]["clean_types"], list(CANONICAL_CLEAN_TYPES))
        self.assertTrue(payload["map"]["available"])

    def test_turn_rate_is_configurable_per_firmware(self) -> None:
        caps = T90_MODEL.capabilities(_ecovacs(turn_rate_deg_s=60.0))
        self.assertEqual(caps.motion.turn_rate_deg_s, 60.0)
        self.assertAlmostEqual(caps.motion.turn_hold_s(90), 1.5)


class LegacyModelTests(unittest.TestCase):
    """UNVERIFIED older dialect: payload shape is pinned, capabilities are conservative."""

    def setUp(self) -> None:
        self.caps = LEGACY_MODEL.capabilities(_ecovacs(profile="legacy"))

    def test_wire_act_spellings(self) -> None:
        self.assertEqual(LEGACY_MODEL.wire_act("turnLeft"), "SpinLeft")
        self.assertEqual(LEGACY_MODEL.wire_act("turnRight"), "SpinRight")
        self.assertEqual(LEGACY_MODEL.wire_act("turnAround"), "trunAround")
        self.assertEqual(LEGACY_MODEL.wire_act("forward"), "forward")
        self.assertEqual(LEGACY_MODEL.wire_act("backward"), "backward")
        self.assertEqual(LEGACY_MODEL.wire_act("stop"), "stop")

    def test_turn_payload_has_no_a_filler(self) -> None:
        self.assertFalse(LEGACY_MODEL.turn_needs_angle)
        for heading in (None, 0, 178):
            with self.subTest(heading=heading):
                body = motion.move_payload(LEGACY_MODEL, "turnLeft", heading)
                self.assertEqual(body, {"act": "SpinLeft"})
        self.assertEqual(
            motion.move_payload(LEGACY_MODEL, "turnAround", None, angle=90),
            {"act": "trunAround"},
        )

    def test_only_auto_cleaning_is_declared(self) -> None:
        self.assertEqual(self.caps.cleaning.clean_types, frozenset({"auto"}))
        self.assertTrue(self.caps.supports_clean_type("auto"))
        self.assertFalse(self.caps.supports_clean_type("spot"))
        self.assertFalse(self.caps.supports_clean_type("rooms"))
        self.assertEqual(self.caps.cleaning.room_count_max, 1)

    def test_map_is_unavailable(self) -> None:
        self.assertFalse(self.caps.map.available)
        self.assertFalse(self.caps.map.rooms)
        self.assertFalse(LEGACY_MODEL.map_supported)

    def test_profile_is_marked_unverified(self) -> None:
        profile = LEGACY_MODEL.profile
        self.assertEqual(profile.id, "legacy")
        self.assertFalse(profile.verified)
        self.assertEqual(profile.protocol, "ecovacs-legacy")
        self.assertIn("UNVERIFIED", profile.label)
        self.assertIn("UNVERIFIED", profile.note)
        payload = profile.as_dict()
        self.assertIs(payload["verified"], False)
        self.assertIsNotNone(payload["capabilities"])

    def test_never_matches_automatically(self) -> None:
        # No class/model for the older generation is known: empty matcher, forced id only.
        self.assertEqual(LEGACY_MODEL.profile.match, DeviceMatch())
        self.assertFalse(LEGACY_MODEL.profile.matches(device_class="anything"))
        self.assertFalse(LEGACY_MODEL.profile.matches(model="legacy model"))
        resolution = PROFILE_CATALOG.resolve(model="legacy")
        self.assertIs(resolution.profile, T90_MODEL.profile)
        self.assertTrue(resolution.borrowed)

    def test_stop_cleaning_falls_back_to_go_home(self) -> None:
        self.assertFalse(LEGACY_MODEL.stop_clean_supported)
        self.assertTrue(self.caps.station.available)
        self.assertTrue(self.caps.raw_commands)

    def test_work_modes_are_still_declared(self) -> None:
        # Inferred, not measured: the canonical names are accepted and translated as-is.
        self.assertEqual(self.caps.cleaning.work_modes, frozenset(CANONICAL_WORK_MODES))
        for mode in CANONICAL_WORK_MODES:
            self.assertEqual(LEGACY_MODEL.wire_work_mode(mode), mode)


class ResolutionTests(unittest.TestCase):
    def test_device_class_match(self) -> None:
        model, resolution = resolve_model(device_class=T90_DEVICE_CLASS)
        self.assertIs(model, T90_MODEL)
        self.assertTrue(resolution.matched)
        self.assertFalse(resolution.forced)
        self.assertTrue(resolution.supported)
        self.assertFalse(resolution.borrowed)

    def test_model_pattern_match(self) -> None:
        for model_string in ("DEEBOT T90 PRO OMNI", "deebot t90", " T90 "):
            with self.subTest(model=model_string):
                model, resolution = resolve_model(
                    device_class="unknown-class", model=model_string
                )
                self.assertIs(model, T90_MODEL)
                self.assertTrue(resolution.matched)
        # A marketing model string alone (unknown class) still resolves.
        model, resolution = resolve_model(model="DEEBOT T90 PRO OMNI")
        self.assertIs(model, T90_MODEL)
        self.assertTrue(resolution.matched)

    def test_unknown_class_borrows_the_documented_default(self) -> None:
        model, resolution = resolve_model(device_class="mystery", model="mysterybot")
        self.assertIs(model, DEFAULT_MODEL)
        self.assertIs(DEFAULT_MODEL, T90_MODEL)
        self.assertFalse(resolution.matched)
        self.assertFalse(resolution.forced)
        self.assertFalse(resolution.supported)
        self.assertTrue(resolution.borrowed)
        self.assertEqual(resolution.profile.id, "t90")

    def test_no_discovery_hints_is_a_borrow(self) -> None:
        model, resolution = resolve_model()
        self.assertIs(model, DEFAULT_MODEL)
        self.assertTrue(resolution.borrowed)

    def test_forced_id_wins_over_a_match(self) -> None:
        model, resolution = resolve_model(
            device_class=T90_DEVICE_CLASS, forced_id="legacy"
        )
        self.assertIs(model, LEGACY_MODEL)
        self.assertFalse(resolution.matched)
        self.assertTrue(resolution.forced)
        self.assertTrue(resolution.supported)
        self.assertFalse(resolution.borrowed)
        model, resolution = resolve_model(forced_id="t90")
        self.assertIs(model, T90_MODEL)
        self.assertTrue(resolution.forced)

    def test_forced_id_normalization_is_brand_level(self) -> None:
        # The brand resolver forgives shell/env casing and whitespace...
        model, resolution = resolve_model(forced_id="  LEGACY  ")
        self.assertIs(model, LEGACY_MODEL)
        self.assertTrue(resolution.forced)
        # ...while the brand-neutral catalog stays exact: the brand owns the normalization.
        with self.assertRaises(ValueError):
            PROFILE_CATALOG.resolve(forced_id="LEGACY")

    def test_unknown_forced_id_is_an_error_listing_ids(self) -> None:
        with self.assertRaises(ValueError) as context:
            resolve_model(forced_id="t900")
        message = str(context.exception)
        self.assertIn("t900", message)
        self.assertIn("t90", message)
        self.assertIn("legacy", message)

    def test_catalog_and_maps(self) -> None:
        self.assertEqual(tuple(MODELS), ("t90", "legacy"))
        self.assertEqual(MODELS["t90"], T90_MODEL)
        self.assertEqual(MODELS["legacy"], LEGACY_MODEL)
        self.assertIs(DEFAULT_MODEL, T90_MODEL)
        self.assertEqual(PROFILE_CATALOG.ids(), ("t90", "legacy"))
        self.assertIs(PROFILE_CATALOG.default, T90_MODEL.profile)
        self.assertEqual(
            PROFILE_CATALOG.known(), (T90_MODEL.profile, LEGACY_MODEL.profile)
        )
        payloads = PROFILE_CATALOG.as_dicts()
        self.assertEqual([payload["id"] for payload in payloads], ["t90", "legacy"])
        self.assertEqual(
            [payload["verified"] for payload in payloads], [True, False]
        )
        self.assertEqual(
            [payload["protocol"] for payload in payloads],
            ["ecovacs-ngiot-v2", "ecovacs-legacy"],
        )


class EcovacsSettingsAliasTests(unittest.TestCase):
    def settings(self, env: dict[str, str] | None = None) -> EcovacsSettings:
        with patch.dict(os.environ, env or {}, clear=True):
            return EcovacsSettings()

    def test_profile_env_names(self) -> None:
        self.assertEqual(self.settings().profile, "")
        self.assertEqual(
            self.settings({"ECOVACS_PROFILE": "legacy"}).profile, "legacy"
        )
        self.assertEqual(self.settings({"ROBOT_PROFILE": "t90"}).profile, "t90")
        # The brand-neutral selector wins when both spellings are set (uniform with
        # every other ROBOT_* / ECOVACS_* pair).
        self.assertEqual(
            self.settings(
                {"ECOVACS_PROFILE": "legacy", "ROBOT_PROFILE": "t90"}
            ).profile,
            "t90",
        )

    def test_device_env_names(self) -> None:
        self.assertIsNone(self.settings().device)
        self.assertEqual(self.settings({"ECOVACS_DEVICE": "did-a"}).device, "did-a")
        self.assertEqual(self.settings({"ROBOT_DEVICE": "did-b"}).device, "did-b")
        self.assertEqual(
            self.settings(
                {"ECOVACS_DEVICE": "did-a", "ROBOT_DEVICE": "did-b"}
            ).device,
            "did-b",
        )

    def test_turn_rate_env(self) -> None:
        self.assertEqual(self.settings().turn_rate_deg_s, 51.4)
        self.assertEqual(
            self.settings({"ECOVACS_TURN_RATE_DEG_S": "60"}).turn_rate_deg_s, 60.0
        )
        self.assertEqual(
            self.settings({"ECOVACS_TURN_RATE_DEG_S": "soon"}).turn_rate_deg_s, 51.4
        )


class EcovacsModelValidationTests(unittest.TestCase):
    def test_unknown_canonical_acts_are_rejected(self) -> None:
        with self.assertRaises(ValueError):
            replace(T90_MODEL, drive_acts={"warp": "warp"})

    def test_turn_acts_must_be_drive_acts(self) -> None:
        with self.assertRaises(ValueError):
            replace(
                T90_MODEL,
                turn_acts=frozenset({"turnLeft"}),
                drive_acts={"forward": "forward"},
            )

    def test_unknown_work_modes_and_clean_types_are_rejected(self) -> None:
        with self.assertRaises(ValueError):
            replace(T90_MODEL, work_modes={"turbo": "turbo"})
        with self.assertRaises(ValueError):
            replace(T90_MODEL, clean_types=frozenset({"mopping"}))

    def test_unknown_styles_units_and_room_count_are_rejected(self) -> None:
        with self.assertRaises(ValueError):
            replace(T90_MODEL, motion_style="teleport")
        with self.assertRaises(ValueError):
            replace(T90_MODEL, turn_style="gyro")
        with self.assertRaises(ValueError):
            replace(T90_MODEL, map_units="furlong")
        with self.assertRaises(ValueError):
            replace(T90_MODEL, room_count_max=0)

    def test_a_minimal_generation_is_valid(self) -> None:
        model = EcovacsModel(
            profile=ModelProfile(id="mini", label="Mini"),
            drive_acts={"forward": "forward"},
            turn_acts=frozenset(),
            turn_needs_angle=False,
            work_modes={},
            clean_types=frozenset(),
            map_supported=False,
            station_supported=False,
        )
        self.assertEqual(model.id, "mini")
        caps = model.capabilities(_ecovacs())
        self.assertEqual(caps.motion.acts, frozenset({"forward"}))
        self.assertFalse(caps.map.available)
        self.assertFalse(caps.station.available)
        self.assertFalse(caps.cleaning.clean_types)


class BrandPluginTests(unittest.TestCase):
    def test_brand_identity(self) -> None:
        plugin = EcovacsBrand()
        self.assertEqual(plugin.name, "ecovacs")
        self.assertEqual(plugin.name, BRAND_NAME)
        self.assertEqual(plugin.display_name, "Ecovacs")
        self.assertTrue(plugin.supports_simulation)

    def test_known_models_is_the_catalog_in_matching_order(self) -> None:
        plugin = EcovacsBrand()
        models = plugin.known_models()
        self.assertIsInstance(models, tuple)
        self.assertEqual([model.id for model in models], ["t90", "legacy"])
        self.assertEqual([model.verified for model in models], [True, False])
        self.assertEqual(models, PROFILE_CATALOG.known())

    def test_creates_a_provisional_t90_driver(self) -> None:
        plugin = EcovacsBrand()
        simulated = plugin.create_driver(Settings(brand="ecovacs", simulate=True))
        self.assertIsInstance(simulated, EcovacsDriver)
        self.assertTrue(simulated.identity.simulated)
        self.assertEqual(simulated.identity.brand, "ecovacs")
        self.assertEqual(simulated.identity.profile, "t90")
        self.assertEqual(simulated.identity.profile_label, "Ecovacs T90 (measured)")
        self.assertEqual(simulated.identity.protocol, "ecovacs-ngiot-v2")
        self.assertIs(simulated.identity.profile_verified, True)
        self.assertTrue(simulated.identity.profile_supported)
        cloud = plugin.create_driver(Settings(brand="ecovacs", simulate=False))
        self.assertFalse(cloud.identity.simulated)

    def test_forced_generation_through_settings(self) -> None:
        plugin = EcovacsBrand()
        driver = plugin.create_driver(
            Settings(brand="ecovacs", simulate=True, profile="legacy")
        )
        self.assertIsInstance(driver, EcovacsDriver)
        self.assertEqual(driver.identity.profile, "legacy")
        self.assertIs(driver.identity.profile_verified, False)
        self.assertTrue(driver.identity.profile_supported)

    def test_plugin_registers_in_a_fresh_registry_and_describes_its_family(self) -> None:
        registry = register_builtin_brands(BrandRegistry())
        self.assertEqual(registry.names(), ("ecovacs",))
        described = registry.describe()
        self.assertEqual(len(described), 1)
        entry = described[0]
        self.assertEqual(entry["name"], "ecovacs")
        self.assertEqual(entry["display_name"], "Ecovacs")
        self.assertIs(entry["supports_simulation"], True)
        self.assertEqual(
            [model["id"] for model in entry["models"]], ["t90", "legacy"]
        )
        self.assertEqual(
            [model["verified"] for model in entry["models"]], [True, False]
        )
        self.assertEqual(
            [model["protocol"] for model in entry["models"]],
            ["ecovacs-ngiot-v2", "ecovacs-legacy"],
        )
        self.assertIsNotNone(entry["models"][0]["capabilities"])
        self.assertIsNotNone(entry["models"][1]["capabilities"])
        driver = registry.create_driver(Settings(brand="ecovacs", simulate=True))
        self.assertIsInstance(driver, EcovacsDriver)

    def test_registering_twice_is_idempotent(self) -> None:
        registry = BrandRegistry()
        register_builtin_brands(registry)
        register_builtin_brands(registry)
        self.assertEqual(registry.names(), ("ecovacs",))


if __name__ == "__main__":
    unittest.main()
