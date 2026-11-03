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
    def test_defaults_are_the_measured_t90_model(self) -> None:
        motion = MotionCapabilities()
        self.assertEqual(motion.acts, frozenset(CANONICAL_DRIVE_ACTS))
        self.assertEqual(motion.style, "pulse")
        self.assertEqual(motion.pulse_gap_s, 5.5)
        self.assertEqual(motion.min_interval_s, 0.25)
        self.assertEqual(motion.turn_style, "hold")
        self.assertEqual(motion.turn_rate_deg_s, 51.4)
        self.assertEqual(motion.turn_steps_deg, (15.0, 30.0, 45.0, 90.0, 180.0))
        self.assertEqual(motion.turn_min_hold_s, 0.06)
        self.assertEqual(motion.turn_max_degrees, 360.0)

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
        self.assertEqual(cleaning.work_modes, frozenset(CANONICAL_WORK_MODES))
        self.assertEqual(cleaning.clean_types, frozenset(CANONICAL_CLEAN_TYPES))
        self.assertEqual(cleaning.room_count_max, 5)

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
        self.assertTrue(caps.available)
        self.assertEqual(caps.units, "mm")
        self.assertTrue(caps.rooms)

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
            {"drive", "cleaning", "station", "map", "automation", "raw_commands"},
        )
        self.assertIs(self.payload["raw_commands"], True)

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
        self.assertEqual(drive["acts"], sorted(CANONICAL_DRIVE_ACTS))
        self.assertEqual(drive["acts"], sorted(drive["acts"]))  # explicitly ordered
        self.assertEqual(drive["pulse_gap_ms"], 5500)
        self.assertEqual(drive["min_interval_ms"], 250)
        self.assertEqual(
            set(drive["turn"]), {"style", "rate_deg_s", "steps_deg"}
        )
        self.assertEqual(drive["turn"]["style"], "hold")
        self.assertEqual(drive["turn"]["rate_deg_s"], 51.4)
        self.assertEqual(drive["turn"]["steps_deg"], [15.0, 30.0, 45.0, 90.0, 180.0])

    def test_cleaning_shape_follows_canonical_order(self) -> None:
        cleaning = self.payload["cleaning"]
        self.assertEqual(set(cleaning), {"work_modes", "clean_types", "room_count_max"})
        self.assertEqual(cleaning["work_modes"], list(CANONICAL_WORK_MODES))
        self.assertEqual(cleaning["clean_types"], list(CANONICAL_CLEAN_TYPES))
        self.assertEqual(cleaning["room_count_max"], 5)

    def test_cleaning_subset_keeps_canonical_order(self) -> None:
        payload = CleaningCapabilities(
            work_modes=frozenset({"mop", "vacuum"}),
            clean_types=frozenset({"rooms", "auto"}),
        ).as_dict()
        self.assertEqual(payload["work_modes"], ["vacuum", "mop"])
        self.assertEqual(payload["clean_types"], ["auto", "rooms"])

    def test_station_and_map_shape(self) -> None:
        self.assertEqual(self.payload["station"], {"available": True})
        self.assertEqual(
            self.payload["map"], {"available": True, "units": "mm", "rooms": True}
        )

    def test_payload_is_json_serializable_and_stable(self) -> None:
        json.dumps(self.payload)
        self.assertEqual(self.payload, RobotCapabilities().as_dict())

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
        motion = MotionCapabilities(turn_rate_deg_s=50.0)
        self.assertAlmostEqual(motion.turn_hold_s(45), 0.9)
        self.assertAlmostEqual(motion.turn_hold_s(90), 1.8)
        self.assertAlmostEqual(motion.turn_hold_s(180), 3.6)

    def test_default_rate(self) -> None:
        motion = MotionCapabilities()
        self.assertAlmostEqual(motion.turn_hold_s(45), 45 / 51.4)

    def test_zero_degrees_becomes_the_minimum_hold(self) -> None:
        motion = MotionCapabilities(turn_rate_deg_s=50.0)
        self.assertEqual(motion.turn_hold_s(0), 0.06)
        self.assertEqual(motion.turn_hold_s(0.01), 0.06)

    def test_clamped_to_one_revolution(self) -> None:
        motion = MotionCapabilities(turn_rate_deg_s=50.0)
        self.assertAlmostEqual(motion.turn_hold_s(900), 360 / 50)
        self.assertAlmostEqual(motion.turn_hold_s(360), 360 / 50)

    def test_negative_angle_is_a_magnitude(self) -> None:
        motion = MotionCapabilities(turn_rate_deg_s=50.0)
        self.assertAlmostEqual(motion.turn_hold_s(-45), 0.9)

    def test_custom_clamps(self) -> None:
        motion = MotionCapabilities(turn_rate_deg_s=50.0, turn_min_hold_s=0.2)
        self.assertEqual(motion.turn_hold_s(1), 0.2)
        narrow = MotionCapabilities(turn_rate_deg_s=50.0, turn_max_degrees=90.0)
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
    def test_ok_codes(self) -> None:
        self.assertTrue(CommandResult("move", code=0).ok)
        self.assertTrue(CommandResult("move", code=None).ok)
        self.assertFalse(CommandResult("move", code=20004).ok)
        self.assertFalse(CommandResult("move", code=1).ok)
        self.assertTrue(CommandResult("move").ok)  # no code at all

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
            "go_to_point",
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

    def test_brand_defaults_to_ecovacs(self) -> None:
        self.assertEqual(self.settings().brand, "ecovacs")
        self.assertEqual(self.settings({"ECOVACS_BRAND": "Other"}).brand, "other")
        self.assertEqual(self.settings({"ROBOT_BRAND": "  Hub  "}).brand, "hub")

    def test_robot_brand_wins_over_legacy(self) -> None:
        settings = self.settings(
            {"ROBOT_BRAND": "modern", "ECOVACS_BRAND": "legacy"}
        )
        self.assertEqual(settings.brand, "modern")

    def test_watchdog_robot_wins_over_legacy(self) -> None:
        settings = self.settings(
            {"ROBOT_WATCHDOG_MS": "2000", "ECOVACS_WATCHDOG_MS": "9000"}
        )
        self.assertEqual(settings.watchdog_s, 2.0)

    def test_watchdog_legacy_fallback_and_default(self) -> None:
        self.assertEqual(self.settings({"ECOVACS_WATCHDOG_MS": "3000"}).watchdog_s, 3.0)
        self.assertEqual(self.settings().watchdog_s, 1.5)
        # an empty primary variable falls back to the legacy name
        self.assertEqual(
            self.settings(
                {"ROBOT_WATCHDOG_MS": "", "ECOVACS_WATCHDOG_MS": "4000"}
            ).watchdog_s,
            4.0,
        )

    def test_watchdog_malformed_primary_uses_the_default(self) -> None:
        settings = self.settings(
            {"ROBOT_WATCHDOG_MS": "not-a-number", "ECOVACS_WATCHDOG_MS": "9000"}
        )
        self.assertEqual(settings.watchdog_s, 1.5)

    def test_min_move_interval(self) -> None:
        self.assertEqual(self.settings().min_move_interval_s, 0.25)
        self.assertEqual(
            self.settings({"ROBOT_MIN_MOVE_INTERVAL_MS": "500"}).min_move_interval_s, 0.5
        )
        self.assertEqual(
            self.settings({"ECOVACS_MIN_MOVE_INTERVAL_MS": "100"}).min_move_interval_s, 0.1
        )

    def test_simulate_flag_precedence_and_parsing(self) -> None:
        self.assertFalse(self.settings().simulate)
        for value in ("1", "true", "TRUE", "yes", "on"):
            with self.subTest(value=value):
                self.assertTrue(self.settings({"ROBOT_SIMULATE": value}).simulate)
        for value in ("0", "false", "no", "off", "junk"):
            with self.subTest(value=value):
                self.assertFalse(self.settings({"ROBOT_SIMULATE": value}).simulate)
        self.assertTrue(
            self.settings({"ECOVACS_SIMULATE": "true"}).simulate,
            "the legacy name is still honoured",
        )
        self.assertFalse(
            self.settings(
                {"ROBOT_SIMULATE": "0", "ECOVACS_SIMULATE": "1"}
            ).simulate,
            "an explicit ROBOT_SIMULATE=0 must win over the legacy 1",
        )
        self.assertTrue(
            self.settings(
                {"ROBOT_SIMULATE": "", "ECOVACS_SIMULATE": "1"}
            ).simulate
        )

    def test_pulse_gap_override_vs_fallback(self) -> None:
        self.assertIsNone(self.settings().pulse_gap_s)
        self.assertEqual(self.settings().effective_pulse_gap_s(5.5), 5.5)
        self.assertEqual(self.settings().effective_pulse_gap_s(2.0), 2.0)

        override = self.settings({"ROBOT_PULSE_GAP_MS": "7000"})
        self.assertEqual(override.pulse_gap_s, 7.0)
        self.assertEqual(override.effective_pulse_gap_s(5.5), 7.0)

        legacy = self.settings({"ECOVACS_PULSE_GAP_MS": "5500"})
        self.assertEqual(legacy.pulse_gap_s, 5.5)
        self.assertEqual(
            self.settings(
                {"ROBOT_PULSE_GAP_MS": "3000", "ECOVACS_PULSE_GAP_MS": "7000"}
            ).pulse_gap_s,
            3.0,
        )

    def test_zero_pulse_gap_is_an_explicit_override(self) -> None:
        settings = self.settings({"ROBOT_PULSE_GAP_MS": "0"})
        self.assertEqual(settings.pulse_gap_s, 0.0)
        self.assertEqual(settings.effective_pulse_gap_s(5.5), 0.0)

    def test_malformed_pulse_gap_falls_back_to_the_capability(self) -> None:
        settings = self.settings({"ROBOT_PULSE_GAP_MS": "soon"})
        self.assertIsNone(settings.pulse_gap_s)
        self.assertEqual(settings.effective_pulse_gap_s(5.5), 5.5)

    def test_map_cache_dir(self) -> None:
        self.assertEqual(self.settings().map_cache_dir, Path(".cache/maps"))
        self.assertEqual(
            self.settings({"ROBOT_MAP_CACHE_DIR": "/tmp/maps"}).map_cache_dir,
            Path("/tmp/maps"),
        )
        self.assertEqual(
            self.settings({"ECOVACS_MAP_CACHE_DIR": "/tmp/legacy"}).map_cache_dir,
            Path("/tmp/legacy"),
        )

    def test_profile_selection_env(self) -> None:
        self.assertEqual(self.settings().profile, "")
        # The value is stripped but its case is kept: ids are defined by the brand catalog.
        self.assertEqual(self.settings({"ROBOT_PROFILE": " T90 "}).profile, "T90")
        # Settings is brand-neutral: the legacy ECOVACS_PROFILE alias belongs to the brand.
        self.assertEqual(self.settings({"ECOVACS_PROFILE": "legacy"}).profile, "")

    def test_device_selection_env(self) -> None:
        self.assertIsNone(self.settings().device)
        self.assertEqual(self.settings({"ROBOT_DEVICE": "did-1"}).device, "did-1")
        self.assertIsNone(self.settings({"ROBOT_DEVICE": ""}).device)
        self.assertIsNone(self.settings({"ECOVACS_DEVICE": "did-2"}).device)

    def test_settings_are_frozen(self) -> None:
        settings = self.settings()
        with self.assertRaises(FrozenInstanceError):
            settings.brand = "other"  # type: ignore[misc]


if __name__ == "__main__":
    unittest.main()
