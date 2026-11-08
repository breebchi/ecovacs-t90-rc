"""Contract tests for the brand-neutral interfaces in `server/robot/` + `server/config.py`.

These are the frozen seams every brand implements, so they are pinned independently of any
brand or of the hub: capability validation and serialized shape, the turn-hold model, the
command result/log shape, identity/state keys, the brand registry and the `Settings` env
precedence. All pass against the contracts alone (no network, no robot).

Run: .venv/bin/python -m unittest tests.test_robot_contracts -v
"""

from __future__ import annotations

import json
import os
import sys
import unittest
from dataclasses import FrozenInstanceError
from pathlib import Path
from typing import Any, get_protocol_members
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from server.config import Settings  # noqa: E402
from server.robot import (  # noqa: E402
    CANONICAL_CLEAN_TYPES,
    CANONICAL_DRIVE_ACTS,
    CANONICAL_WORK_MODES,
    CHARGER_KIND,
    EVENT_TYPES,
    ROBOT_KIND,
    ModelProfile,
    AutomationCapabilities,
    BrandPlugin,
    BrandRegistry,
    CleaningCapabilities,
    CommandResult,
    DEFAULT_REGISTRY,
    ErrorEvent,
    EventSource,
    MapCapabilities,
    MapProvider,
    MotionCapabilities,
    RobotCapabilities,
    RobotCommandError,
    RobotDriver,
    RobotEvent,
    RobotIdentity,
    RobotLink,
    StateEvent,
    UnknownBrandError,
    UnsupportedCommand,
    WorkModeEvent,
    available_brands,
    create_driver,
    describe_brands,
    get_brand,
    register_brand,
)
from support import (  # noqa: E402
    FakeBrandPlugin,
    FakeDriver,
    FakeEventBus,
    FakeMapProvider,
    FakeRobotLink,
)


# --------------------------------------------------------------------------------------
# capabilities: validation
# --------------------------------------------------------------------------------------
class MotionCapabilityValidationTests(unittest.TestCase):
    def test_defaults_grant_no_motion_or_calibration(self) -> None:
        motion = MotionCapabilities()
        self.assertEqual(motion.acts, frozenset())
        self.assertEqual(motion.turn_style, "none")
        self.assertIsNone(motion.turn_rate_deg_s)
        self.assertEqual(motion.turn_steps_deg, ())
        self.assertEqual(motion.pulse_gap_s, 0)

    def test_calibration_must_be_finite(self) -> None:
        for value in (float("nan"), float("inf")):
            with self.assertRaises(ValueError):
                MotionCapabilities(pulse_gap_s=value)
            with self.assertRaises(ValueError):
                MotionCapabilities(turn_style="hold", turn_rate_deg_s=value)

    def test_unknown_act_is_rejected(self) -> None:
        with self.assertRaises(ValueError) as context:
            MotionCapabilities(acts=frozenset({"forward", "warp"}))
        self.assertIn("warp", str(context.exception))

    def test_unknown_motion_style_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            MotionCapabilities(style="teleport")

    def test_unknown_turn_style_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            MotionCapabilities(turn_style="gyro")

    def test_negative_timings_are_rejected(self) -> None:
        with self.assertRaises(ValueError):
            MotionCapabilities(pulse_gap_s=-1.0)
        with self.assertRaises(ValueError):
            MotionCapabilities(min_interval_s=-0.5)

    def test_hold_turn_needs_a_positive_rate(self) -> None:
        with self.assertRaises(ValueError):
            MotionCapabilities(turn_style="hold", turn_rate_deg_s=None)
        with self.assertRaises(ValueError):
            MotionCapabilities(turn_style="hold", turn_rate_deg_s=0)

    def test_instant_turn_needs_no_rate(self) -> None:
        motion = MotionCapabilities(turn_style="instant", turn_rate_deg_s=None)
        self.assertEqual(motion.turn_hold_s(90), 0.0)

    def test_turn_limits_must_be_positive(self) -> None:
        with self.assertRaises(ValueError):
            MotionCapabilities(turn_min_hold_s=-0.1)
        with self.assertRaises(ValueError):
            MotionCapabilities(turn_max_degrees=0)
        with self.assertRaises(ValueError):
            MotionCapabilities(turn_steps_deg=(0.0,))

    def test_supports_uses_the_declared_set(self) -> None:
        motion = MotionCapabilities(acts=frozenset({"forward", "stop"}))
        self.assertTrue(motion.supports("forward"))
        self.assertFalse(motion.supports("turnLeft"))


class CleaningCapabilityValidationTests(unittest.TestCase):
    def test_defaults(self) -> None:
        cleaning = CleaningCapabilities()
        self.assertEqual(cleaning.work_modes, frozenset())
        self.assertEqual(cleaning.clean_types, frozenset())
        self.assertEqual(cleaning.room_count_max, 1)

    def test_unknown_work_mode_is_rejected(self) -> None:
        with self.assertRaises(ValueError) as context:
            CleaningCapabilities(work_modes=frozenset({"turbo"}))
        self.assertIn("turbo", str(context.exception))

    def test_unknown_clean_type_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            CleaningCapabilities(clean_types=frozenset({"mopping"}))

    def test_room_count_max_must_be_positive(self) -> None:
        with self.assertRaises(ValueError):
            CleaningCapabilities(room_count_max=0)

    def test_supports_helpers(self) -> None:
        cleaning = CleaningCapabilities(
            work_modes=frozenset({"mop"}), clean_types=frozenset({"rooms"})
        )
        self.assertTrue(cleaning.supports_work_mode("mop"))
        self.assertFalse(cleaning.supports_work_mode("vacuum"))
        self.assertTrue(cleaning.supports_clean_type("rooms"))
        self.assertFalse(cleaning.supports_clean_type("auto"))


class MapCapabilityValidationTests(unittest.TestCase):
    def test_defaults(self) -> None:
        caps = MapCapabilities()
        self.assertFalse(caps.available)
        self.assertEqual(caps.units, "mm")
        self.assertFalse(caps.rooms)

    def test_unknown_unit_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            MapCapabilities(units="furlong")


# --------------------------------------------------------------------------------------
# capabilities: serialized shape
# --------------------------------------------------------------------------------------
class CapabilityDictShapeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.payload = RobotCapabilities().as_dict()

    def test_top_level_keys_are_stable(self) -> None:
        self.assertEqual(
            set(self.payload),
            {"drive", "cleaning", "station", "map", "automation", "raw_commands", "pose", "point_cleaning", "point_navigation", "stop_motion", "stop_cleaning_effect"},
        )
        self.assertIs(self.payload["raw_commands"], False)

    def test_automation_shape_defaults_to_absent(self) -> None:
        # A brand must opt in to the read-only automation features explicitly.
        self.assertEqual(
            self.payload["automation"],
            {"schedules": False, "plans": False, "trace": False},
        )
        caps = RobotCapabilities(
            automation=AutomationCapabilities(schedules=True, plans=True, trace=True)
        )
        self.assertEqual(
            caps.as_dict()["automation"],
            {"schedules": True, "plans": True, "trace": True},
        )

    def test_drive_shape_and_sorted_acts(self) -> None:
        drive = self.payload["drive"]
        self.assertEqual(
            set(drive), {"acts", "style", "pulse_gap_ms", "min_interval_ms", "turn"}
        )
        self.assertEqual(drive["acts"], [])
        self.assertEqual(drive["acts"], sorted(drive["acts"]))  # explicitly ordered
        self.assertEqual(drive["pulse_gap_ms"], 0)
        self.assertEqual(drive["min_interval_ms"], 0)
        self.assertEqual(
            set(drive["turn"]), {"style", "rate_deg_s", "steps_deg"}
        )
        self.assertEqual(drive["turn"]["style"], "none")
        self.assertEqual(drive["turn"]["rate_deg_s"], None)
        self.assertEqual(drive["turn"]["steps_deg"], [])

    def test_cleaning_shape_follows_canonical_order(self) -> None:
        cleaning = self.payload["cleaning"]
        self.assertEqual(set(cleaning), {"work_modes", "clean_types", "room_count_max"})
        self.assertEqual(cleaning["work_modes"], [])
        self.assertEqual(cleaning["clean_types"], [])
        self.assertEqual(cleaning["room_count_max"], 1)

    def test_cleaning_subset_keeps_canonical_order(self) -> None:
        payload = CleaningCapabilities(
            work_modes=frozenset({"mop", "vacuum"}),
            clean_types=frozenset({"rooms", "auto"}),
        ).as_dict()
        self.assertEqual(payload["work_modes"], ["vacuum", "mop"])
        self.assertEqual(payload["clean_types"], ["auto", "rooms"])

    def test_station_and_map_shape(self) -> None:
        self.assertEqual(self.payload["station"], {"available": False})
        self.assertEqual(
            self.payload["map"], {"available": False, "units": "mm", "rooms": False}
        )

    def test_payload_is_json_serializable_and_stable(self) -> None:
        json.dumps(self.payload)
        self.assertEqual(self.payload, RobotCapabilities().as_dict())

    def test_reduced_profile_has_no_assumed_sensors_or_point_effects(self) -> None:
        caps = RobotCapabilities(cleaning=CleaningCapabilities(clean_types=frozenset({"auto"})))
        self.assertFalse(caps.pose)
        self.assertFalse(caps.map.available)
        self.assertFalse(caps.station.available)
        self.assertFalse(caps.point_cleaning)
        self.assertFalse(caps.point_navigation)
        self.assertFalse(caps.stop_motion)
        self.assertEqual(caps.stop_cleaning_effect, "none")

    def test_point_navigation_and_cleaning_are_independent(self) -> None:
        caps = RobotCapabilities(map=MapCapabilities(available=True), point_navigation=True)
        self.assertTrue(caps.point_navigation)
        self.assertFalse(caps.point_cleaning)
        with self.assertRaises(ValueError):
            RobotCapabilities(point_cleaning=True)

    def test_supports_helpers_delegate(self) -> None:
        caps = RobotCapabilities(
            motion=MotionCapabilities(acts=frozenset({"forward"})),
            cleaning=CleaningCapabilities(clean_types=frozenset({"auto"})),
        )
        self.assertTrue(caps.supports_drive("forward"))
        self.assertFalse(caps.supports_drive("backward"))
        self.assertTrue(caps.supports_clean_type("auto"))
        self.assertFalse(caps.supports_clean_type("rooms"))


# --------------------------------------------------------------------------------------
# turn hold model
# --------------------------------------------------------------------------------------
class TurnHoldTests(unittest.TestCase):
    def test_known_angles_at_an_explicit_rate(self) -> None:
        motion = MotionCapabilities(turn_style="hold", turn_min_hold_s=0.06, turn_rate_deg_s=50.0)
        self.assertAlmostEqual(motion.turn_hold_s(45), 0.9)
        self.assertAlmostEqual(motion.turn_hold_s(90), 1.8)
        self.assertAlmostEqual(motion.turn_hold_s(180), 3.6)

    def test_default_rate(self) -> None:
        motion = MotionCapabilities(turn_style="hold", turn_rate_deg_s=51.4)
        self.assertAlmostEqual(motion.turn_hold_s(45), 45 / 51.4)

    def test_zero_degrees_becomes_the_minimum_hold(self) -> None:
        motion = MotionCapabilities(turn_style="hold", turn_min_hold_s=0.06, turn_rate_deg_s=50.0)
        self.assertEqual(motion.turn_hold_s(0), 0.06)
        self.assertEqual(motion.turn_hold_s(0.01), 0.06)

    def test_clamped_to_one_revolution(self) -> None:
        motion = MotionCapabilities(turn_style="hold", turn_min_hold_s=0.06, turn_rate_deg_s=50.0)
        self.assertAlmostEqual(motion.turn_hold_s(900), 360 / 50)
        self.assertAlmostEqual(motion.turn_hold_s(360), 360 / 50)

    def test_negative_angle_is_a_magnitude(self) -> None:
        motion = MotionCapabilities(turn_style="hold", turn_min_hold_s=0.06, turn_rate_deg_s=50.0)
        self.assertAlmostEqual(motion.turn_hold_s(-45), 0.9)

    def test_custom_clamps(self) -> None:
        motion = MotionCapabilities(turn_style="hold", turn_rate_deg_s=50.0, turn_min_hold_s=0.2)
        self.assertEqual(motion.turn_hold_s(1), 0.2)
        narrow = MotionCapabilities(turn_style="hold", turn_min_hold_s=0.06, turn_rate_deg_s=50.0, turn_max_degrees=90.0)
        self.assertAlmostEqual(narrow.turn_hold_s(900), 90 / 50)

    def test_instant_always_returns_zero(self) -> None:
        motion = MotionCapabilities(turn_style="instant", turn_rate_deg_s=None)
        for degrees in (0, 0.01, 45, 90, 900, -45):
            with self.subTest(degrees=degrees):
                self.assertEqual(motion.turn_hold_s(degrees), 0.0)

    def test_no_turn_support_raises_unsupported(self) -> None:
        motion = MotionCapabilities(turn_style="none")
        with self.assertRaises(UnsupportedCommand):
            motion.turn_hold_s(45)
        self.assertIsInstance(UnsupportedCommand("x"), ValueError)


# --------------------------------------------------------------------------------------
# command results
# --------------------------------------------------------------------------------------
class CommandResultTests(unittest.TestCase):
    def test_normalized_acknowledgement_is_independent_of_native_code(self) -> None:
        self.assertTrue(CommandResult("move", acknowledgement="accepted", code=200).ok)
        self.assertFalse(CommandResult("move", acknowledgement="rejected", code=0).ok)
        self.assertFalse(CommandResult("move", code=0).ok)
        self.assertFalse(CommandResult("move").ok)

    def test_log_entry_keeps_the_wire_shape(self) -> None:
        body = {"act": "turnLeft", "a": 178}
        result = CommandResult(
            rcp="move", body=body, code=0, message="ok", reply={"body": {"code": 0}}
        )
        entry = result.as_log_entry()
        self.assertEqual(entry, {"rcp": "move", "body": body, "code": 0})
        self.assertEqual(set(entry), {"rcp", "body", "code"})
        self.assertNotIn("message", entry)
        self.assertNotIn("reply", entry)

    def test_log_entry_preserves_none_fields(self) -> None:
        entry = CommandResult("getPos").as_log_entry()
        self.assertEqual(entry, {"rcp": "getPos", "body": None, "code": None})

    def test_failure_classes_are_distinct(self) -> None:
        self.assertTrue(issubclass(UnsupportedCommand, ValueError))
        self.assertTrue(issubclass(RobotCommandError, RuntimeError))
        self.assertFalse(issubclass(UnsupportedCommand, RobotCommandError))


# --------------------------------------------------------------------------------------
# identity
# --------------------------------------------------------------------------------------
class RobotIdentityTests(unittest.TestCase):
    def test_as_dict_has_exactly_the_state_device_keys(self) -> None:
        payload = RobotIdentity(brand="ecovacs").as_dict()
        self.assertEqual(
            set(payload),
            {
                "brand",
                "did",
                "name",
                "class",
                "model",
                "ui_logic",
                "simulated",
                "profile_supported",
                "profile",
                "profile_label",
                "protocol",
                "profile_verified",
            },
        )
        self.assertEqual(payload["brand"], "ecovacs")
        self.assertIsNone(payload["did"])
        self.assertEqual(payload["name"], "")
        self.assertIsNone(payload["class"])
        self.assertIsNone(payload["model"])
        self.assertIsNone(payload["ui_logic"])
        self.assertFalse(payload["simulated"])
        self.assertTrue(payload["profile_supported"])
        # The resolved-model metadata is unknown until a brand resolves it.
        self.assertIsNone(payload["profile"])
        self.assertIsNone(payload["profile_label"])
        self.assertIsNone(payload["protocol"])
        self.assertIsNone(payload["profile_verified"])

    def test_profile_fields_roundtrip(self) -> None:
        identity = RobotIdentity(
            brand="ecovacs",
            profile="t90",
            profile_label="Ecovacs T90 (measured)",
            protocol="ecovacs-ngiot-v2",
            profile_verified=True,
        )
        payload = identity.as_dict()
        self.assertEqual(payload["profile"], "t90")
        self.assertEqual(payload["profile_label"], "Ecovacs T90 (measured)")
        self.assertEqual(payload["protocol"], "ecovacs-ngiot-v2")
        self.assertIs(payload["profile_verified"], True)
        unverified = RobotIdentity(brand="ecovacs", profile="legacy", profile_verified=False)
        self.assertIs(unverified.as_dict()["profile_verified"], False)

    def test_values_roundtrip(self) -> None:
        identity = RobotIdentity(
            brand="ecovacs",
            name="Kitchen robot",
            model="T90",
            device_class="twunby",
            device_id="did-1",
            ui_logic="pascal_ww_h_pascalh5",
            simulated=True,
            profile_supported=False,
        )
        payload = identity.as_dict()
        self.assertEqual(payload["did"], "did-1")
        self.assertEqual(payload["class"], "twunby")
        self.assertEqual(payload["name"], "Kitchen robot")
        self.assertEqual(payload["model"], "T90")
        self.assertEqual(payload["ui_logic"], "pascal_ww_h_pascalh5")
        self.assertIs(payload["simulated"], True)
        self.assertIs(payload["profile_supported"], False)

    def test_extra_fields_are_merged(self) -> None:
        identity = RobotIdentity(brand="ecovacs", extra={"fw_ver": "1.103.0"})
        payload = identity.as_dict()
        self.assertEqual(payload["fw_ver"], "1.103.0")
        self.assertEqual(payload["brand"], "ecovacs")

    def test_identity_is_frozen(self) -> None:
        identity = RobotIdentity(brand="ecovacs")
        with self.assertRaises(FrozenInstanceError):
            identity.brand = "other"  # type: ignore[misc]


# --------------------------------------------------------------------------------------
# events
# --------------------------------------------------------------------------------------
class CanonicalEventTests(unittest.TestCase):
    def test_event_types_are_robot_events(self) -> None:
        for event_type in EVENT_TYPES:
            with self.subTest(event_type=event_type.__name__):
                self.assertTrue(issubclass(event_type, RobotEvent))

    def test_events_are_frozen_dataclasses(self) -> None:
        event = StateEvent(state="cleaning")
        self.assertEqual(event.state, "cleaning")
        with self.assertRaises(FrozenInstanceError):
            event.state = "idle"  # type: ignore[misc]

    def test_kind_constants_and_event_payloads(self) -> None:
        self.assertEqual(ROBOT_KIND, "robot")
        self.assertEqual(CHARGER_KIND, "charger")
        self.assertEqual(WorkModeEvent(mode="vacuum").mode, "vacuum")
        self.assertEqual(ErrorEvent(code=7, description="wheel").code, 7)


# --------------------------------------------------------------------------------------
# registry
# --------------------------------------------------------------------------------------
class BrandRegistryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.registry = BrandRegistry()
        self.plugin = FakeBrandPlugin("fake")
        self.driver = FakeDriver()

    def test_empty_registry(self) -> None:
        self.assertEqual(len(self.registry), 0)
        self.assertEqual(self.registry.names(), ())
        self.assertNotIn("fake", self.registry)
        with self.assertRaises(UnknownBrandError) as context:
            self.registry.get("fake")
        self.assertIn("unknown robot brand", str(context.exception))
        self.assertIn("none", str(context.exception))

    def test_register_get_and_names(self) -> None:
        returned = self.registry.register(self.plugin)
        self.assertIs(returned, self.plugin)
        self.assertEqual(len(self.registry), 1)
        self.assertEqual(self.registry.names(), ("fake",))
        self.assertIn("fake", self.registry)
        self.assertIs(self.registry.get("fake"), self.plugin)
        # lookup is normalized: case and surrounding whitespace do not matter
        self.assertIs(self.registry.get(" FAKE "), self.plugin)
        self.assertIn("Fake", self.registry)

    def test_registering_the_same_plugin_twice_is_idempotent(self) -> None:
        self.registry.register(self.plugin)
        self.registry.register(self.plugin)
        self.assertEqual(len(self.registry), 1)

    def test_duplicate_name_with_a_different_plugin_is_rejected(self) -> None:
        self.registry.register(self.plugin)
        with self.assertRaises(ValueError):
            self.registry.register(FakeBrandPlugin("fake"))

    def test_plugin_needs_a_non_empty_name(self) -> None:
        with self.assertRaises(ValueError):
            self.registry.register(FakeBrandPlugin(""))
        with self.assertRaises(ValueError):
            self.registry.register(FakeBrandPlugin("   "))

    def test_names_are_sorted(self) -> None:
        self.registry.register(FakeBrandPlugin("zeta"))
        self.registry.register(FakeBrandPlugin("alpha"))
        self.assertEqual(self.registry.names(), ("alpha", "zeta"))

    def test_unknown_brand_lists_registered_names(self) -> None:
        self.registry.register(self.plugin)
        with self.assertRaises(UnknownBrandError) as context:
            self.registry.get("nope")
        message = str(context.exception)
        self.assertIn("nope", message)
        self.assertIn("fake", message)

    def test_create_driver_passes_settings_to_the_plugin(self) -> None:
        self.registry.register(self.plugin)
        settings = Settings(brand="fake", simulate=False)
        driver = self.registry.create_driver(settings)
        self.assertEqual(self.plugin.created_with, [settings])
        self.assertTrue(hasattr(driver, "move"))

    def test_create_driver_unknown_brand(self) -> None:
        with self.assertRaises(UnknownBrandError):
            self.registry.create_driver(Settings(brand="missing"))

    def test_plugin_errors_propagate(self) -> None:
        self.plugin.create_error = RuntimeError("no credentials")
        self.registry.register(self.plugin)
        with self.assertRaises(RuntimeError):
            self.registry.create_driver(Settings(brand="fake"))

    def test_describe_lists_each_model_in_catalogue_order(self) -> None:
        measured = ModelProfile(
            id="gen1",
            label="Generation 1",
            protocol="proto-a",
            verified=True,
            note="measured",
        )
        inferred = ModelProfile(
            id="gen2",
            label="Generation 2",
            protocol="proto-b",
            verified=False,
        )
        self.registry.register(
            FakeBrandPlugin("fake", display_name="Fake brand", models=[measured, inferred])
        )
        described = self.registry.describe()
        self.assertEqual(len(described), 1)
        entry = described[0]
        self.assertEqual(entry["name"], "fake")
        self.assertEqual(entry["display_name"], "Fake brand")
        self.assertIs(entry["supports_simulation"], True)
        self.assertEqual(
            [model["id"] for model in entry["models"]], ["gen1", "gen2"]
        )
        self.assertEqual(
            [model["verified"] for model in entry["models"]], [True, False]
        )
        self.assertEqual(entry["models"][0]["protocol"], "proto-a")
        self.assertEqual(
            entry["models"][0]["match"],
            {"device_classes": [], "model_patterns": []},
        )
        self.assertIsNone(entry["models"][0]["capabilities"])

    def test_describe_is_sorted_by_brand_name(self) -> None:
        self.registry.register(FakeBrandPlugin("zeta"))
        self.registry.register(FakeBrandPlugin("alpha"))
        self.assertEqual(
            [entry["name"] for entry in self.registry.describe()], ["alpha", "zeta"]
        )

    def test_simulated_driver_requires_plugin_support(self) -> None:
        self.registry.register(FakeBrandPlugin("fake", supports_simulation=False))
        with self.assertRaises(ValueError) as context:
            self.registry.create_driver(Settings(brand="fake", simulate=True))
        self.assertIn("simulation", str(context.exception))
        # A real (non-simulated) driver is still constructible.
        driver = self.registry.create_driver(Settings(brand="fake", simulate=False))
        self.assertTrue(hasattr(driver, "move"))


class ModuleLevelRegistryTests(unittest.TestCase):
    """The process-wide helpers wrap `DEFAULT_REGISTRY`; restore it afterwards."""

    def setUp(self) -> None:
        self._snapshot = dict(DEFAULT_REGISTRY._plugins)  # noqa: SLF001 - test isolation

    def tearDown(self) -> None:
        DEFAULT_REGISTRY._plugins.clear()  # noqa: SLF001
        DEFAULT_REGISTRY._plugins.update(self._snapshot)  # noqa: SLF001

    def test_register_brand_and_lookup_helpers(self) -> None:
        plugin = FakeBrandPlugin("fake-contract")
        self.assertIs(register_brand(plugin), plugin)
        self.assertIn("fake-contract", available_brands())
        self.assertIs(get_brand("FAKE-CONTRACT"), plugin)
        driver = create_driver(Settings(brand="fake-contract"))
        self.assertEqual(plugin.created_with[-1].brand, "fake-contract")
        self.assertTrue(hasattr(driver, "start"))

    def test_unknown_brand_raises(self) -> None:
        with self.assertRaises(UnknownBrandError):
            get_brand("definitely-not-registered")

    def test_describe_brands_helper(self) -> None:
        model = ModelProfile(id="test-model", label="Test model", verified=False)
        register_brand(FakeBrandPlugin("fake-contract", models=[model]))
        described = describe_brands()
        entry = next(
            item for item in described if item["name"] == "fake-contract"
        )
        self.assertEqual([item["id"] for item in entry["models"]], ["test-model"])
        self.assertIs(entry["models"][0]["verified"], False)


# --------------------------------------------------------------------------------------
# protocol conformance of the shared test doubles
# --------------------------------------------------------------------------------------
class ProtocolConformanceTests(unittest.TestCase):
    def test_robot_driver_protocol_members(self) -> None:
        expected = {
            "identity",
            "capabilities",
            "events",
            "map_provider",
            "start",
            "stop",
            "refresh_state",
            "read_automation",
            "read_mission",
            "move",
            "stop_motion",
            "begin_turn",
            "end_turn",
            "go_home",
            "clean_at_point",
            "navigate_to_point",
            "clean_rooms",
            "start_clean",
            "stop_cleaning",
            "set_work_mode",
            "send_raw",
        }
        self.assertEqual(get_protocol_members(RobotDriver), frozenset(expected))
        driver = FakeDriver()
        for member in expected:
            with self.subTest(member=member):
                self.assertTrue(hasattr(driver, member), f"FakeDriver lacks {member}")
        for method in expected - {
            "identity",
            "capabilities",
            "events",
            "map_provider",
        }:
            self.assertTrue(callable(getattr(driver, method)), f"{method} is not callable")
        self.assertIsInstance(driver.events, FakeEventBus)

    def test_event_source(self) -> None:
        self.assertEqual(get_protocol_members(EventSource), frozenset({"on"}))
        bus = FakeEventBus()
        unsubscribe = bus.on(StateEvent, lambda event: None)  # type: ignore[arg-type]
        self.assertTrue(callable(unsubscribe))
        unsubscribe()
        self.assertEqual(bus.handler_count(StateEvent), 0)

    def test_map_provider(self) -> None:
        self.assertEqual(
            get_protocol_members(MapProvider), frozenset({"active_map", "load_scene"})
        )
        provider = FakeMapProvider()
        self.assertTrue(callable(provider.active_map))
        self.assertTrue(callable(provider.load_scene))

    def test_brand_plugin(self) -> None:
        expected = {
            "name",
            "display_name",
            "supports_simulation",
            "known_models",
            "create_driver",
        }
        self.assertEqual(get_protocol_members(BrandPlugin), frozenset(expected))
        plugin = FakeBrandPlugin("fake")
        for member in expected:
            with self.subTest(member=member):
                self.assertTrue(hasattr(plugin, member))
        self.assertTrue(callable(plugin.create_driver))
        self.assertEqual(plugin.known_models(), ())
        model = ModelProfile(id="generation-1", label="Generation 1")
        plugin_with_models = FakeBrandPlugin("fake", models=[model])
        self.assertEqual(plugin_with_models.known_models(), (model,))
        self.assertIsInstance(plugin_with_models.known_models(), tuple)

    def test_robot_link(self) -> None:
        expected = {
            "simulated",
            "device_class",
            "device_info",
            "start",
            "stop",
            "send",
            "send_typed",
            "on",
        }
        self.assertEqual(get_protocol_members(RobotLink), frozenset(expected))
        link = FakeRobotLink()
        for member in expected:
            with self.subTest(member=member):
                self.assertTrue(hasattr(link, member))


# --------------------------------------------------------------------------------------
# settings / environment
# --------------------------------------------------------------------------------------
class SettingsEnvTests(unittest.TestCase):
    def settings(self, env: dict[str, str] | None = None) -> Settings:
        with patch.dict(os.environ, env or {}, clear=True):
            return Settings()

    def test_defaults(self) -> None:
        settings = self.settings()
        self.assertEqual(settings.brand, "ecovacs")
        self.assertEqual(settings.watchdog_s, 1.5)
        self.assertEqual(settings.min_move_interval_s, 0.25)
        self.assertEqual(settings.map_cache_dir, Path(".cache/maps"))
        self.assertFalse(settings.simulate)
        self.assertIsNone(settings.pulse_gap_s)

    def test_only_robot_gateway_configuration_is_used(self) -> None:
        settings = self.settings({"ECOVACS_BRAND": "other", "ECOVACS_WATCHDOG_MS": "9000",
            "ECOVACS_MIN_MOVE_INTERVAL_MS": "100", "ECOVACS_SIMULATE": "1",
            "ECOVACS_PULSE_GAP_MS": "5500", "ECOVACS_MAP_CACHE_DIR": "/tmp/legacy",
            "ECOVACS_PROFILE": "legacy", "ECOVACS_DEVICE": "old-device"})
        self.assertEqual(settings, self.settings())

    def test_brand_profile_and_device_selectors(self) -> None:
        settings = self.settings({"ROBOT_BRAND": "  Hub  ", "ROBOT_PROFILE": " T90 ",
                                  "ROBOT_DEVICE": "did-1"})
        self.assertEqual((settings.brand, settings.profile, settings.device), ("hub", "T90", "did-1"))
        self.assertIsNone(self.settings({"ROBOT_DEVICE": ""}).device)

    def test_timing_environment_units(self) -> None:
        settings = self.settings({"ROBOT_WATCHDOG_MS": "2000", "ROBOT_MIN_MOVE_INTERVAL_MS": "500",
                                  "ROBOT_PULSE_GAP_MS": "7000"})
        self.assertEqual(settings.watchdog_s, 2)
        self.assertEqual(settings.min_move_interval_s, 0.5)
        self.assertEqual(settings.pulse_gap_s, 7)
        self.assertEqual(settings.effective_pulse_gap_s(5.5), 7)
        self.assertEqual(self.settings().effective_pulse_gap_s(5.5), 5.5)
        self.assertEqual(self.settings({"ROBOT_PULSE_GAP_MS": "0"}).effective_pulse_gap_s(5.5), 0)

    def test_malformed_and_nonfinite_timings_raise(self) -> None:
        for name in ("ROBOT_WATCHDOG_MS", "ROBOT_MIN_MOVE_INTERVAL_MS", "ROBOT_PULSE_GAP_MS"):
            for value in ("soon", "nan", "inf", "-1"):
                with self.subTest(name=name, value=value), self.assertRaises(ValueError):
                    self.settings({name: value})
        with self.assertRaises(ValueError):
            self.settings({"ROBOT_WATCHDOG_MS": "0"})

    def test_constructor_timing_validation(self) -> None:
        for name in ("watchdog_s", "freshness_s", "min_move_interval_s", "pulse_gap_s"):
            for value in (float("nan"), float("inf"), -1):
                with self.subTest(name=name, value=value), self.assertRaises(ValueError):
                    Settings(**{name: value})
        for name in ("watchdog_s", "freshness_s"):
            with self.assertRaises(ValueError):
                Settings(**{name: 0})

    def test_boolean_configuration(self) -> None:
        for name, attribute in (("ROBOT_SIMULATE", "simulate"), ("ROBOT_READ_ONLY", "read_only"),
                                ("ROBOT_ALLOW_UNVERIFIED", "allow_unverified"), ("ROBOT_ALLOW_RAW", "allow_raw")):
            for value in ("1", "true", "TRUE", "yes", "on"):
                with self.subTest(name=name, value=value):
                    self.assertTrue(getattr(self.settings({name: value}), attribute))
            for value in ("0", "false", "no", "off"):
                with self.subTest(name=name, value=value):
                    self.assertFalse(getattr(self.settings({name: value}), attribute))
            with self.assertRaises(ValueError):
                self.settings({name: "junk"})

    def test_map_cache_directory(self) -> None:
        self.assertEqual(self.settings({"ROBOT_MAP_CACHE_DIR": "/tmp/maps"}).map_cache_dir, Path("/tmp/maps"))

    def test_settings_are_frozen(self) -> None:
        settings = self.settings()
        with self.assertRaises(FrozenInstanceError):
            settings.brand = "other"  # type: ignore[misc]


if __name__ == "__main__":
    unittest.main()
