"""End-to-end proof of the model-family seam with a fake brand of two generations.

One BrandPlugin, one ModelCatalog, two profiles with different protocols and capabilities.
The registry describes both before any connection, the same RobotHub/Main contracts drive
either generation from an injected driver, and the core files contain no knowledge of the
fake family members - adding the second generation needed only catalogue data + a factory
branch inside the brand.
"""

from __future__ import annotations

import asyncio
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from server.config import Settings  # noqa: E402
from server.hub import RobotHub  # noqa: E402
from server.robot import (  # noqa: E402
    CleaningCapabilities,
    DeviceMatch,
    MapCapabilities,
    ModelCatalog,
    ModelProfile,
    MotionCapabilities,
    RobotCapabilities,
    RobotIdentity,
    StationCapabilities,
    UnsupportedCommand,
)
from server.robot.registry import BrandRegistry  # noqa: E402
from support import FakeBrandPlugin, FakeDriver, FakeMapProvider  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parent.parent

#: Generation A: full drive vocabulary, maps/rooms/station, its own protocol.
GEN_A_CAPS = RobotCapabilities(
    motion=MotionCapabilities(pulse_gap_s=0.05),
    cleaning=CleaningCapabilities(),
    station=StationCapabilities(available=True),
    map=MapCapabilities(available=True),
    raw_commands=True,
)

#: Generation B: a narrower continuous-motion dialect; no station, no maps, no raw.
GEN_B_CAPS = RobotCapabilities(
    motion=MotionCapabilities(
        acts=frozenset({"forward", "stop"}),
        style="continuous",
        pulse_gap_s=0.0,
    ),
    cleaning=CleaningCapabilities(
        work_modes=frozenset({"vacuum"}),
        clean_types=frozenset({"auto"}),
        room_count_max=1,
    ),
    station=StationCapabilities(available=False),
    map=MapCapabilities(available=False, rooms=False),
    raw_commands=False,
)

GEN_A = ModelProfile(
    id="gen-a",
    label="Fake generation A",
    match=DeviceMatch(device_classes=frozenset({"fake-a"})),
    capabilities=GEN_A_CAPS,
    protocol="fake-proto-a",
    verified=True,
)
GEN_B = ModelProfile(
    id="gen-b",
    label="Fake generation B",
    match=DeviceMatch(model_patterns=("gen-b",)),
    capabilities=GEN_B_CAPS,
    protocol="fake-proto-b",
    verified=False,
    note="UNVERIFIED: inferred from protocol notes.",
)
CATALOG = ModelCatalog([GEN_A, GEN_B], default=GEN_A, name="fake")


def _factory(settings: Settings) -> FakeDriver:
    """The brand-internal implementation choice: resolve the generation, build the driver."""
    forced = str(settings.profile or "").strip().lower()
    resolution = CATALOG.resolve(
        device_class="fake-a", model="FAKE GEN-B MK2", forced_id=forced
    )
    profile = resolution.profile
    simulator = bool(settings.simulate)
    return FakeDriver(
        identity=RobotIdentity(
            brand="fake",
            name=f"Fake robot {profile.id}",
            model=f"Fake {profile.id}",
            device_class="fake-a",
            device_id="fake-did",
            simulated=simulator,
            profile_supported=resolution.supported,
            profile=profile.id,
            profile_label=profile.label,
            protocol=profile.protocol or None,
            profile_verified=profile.verified,
        ),
        capabilities=profile.capabilities or RobotCapabilities(),
        map_provider=FakeMapProvider() if profile.capabilities and profile.capabilities.map.available else None,
    )


def _plugin() -> FakeBrandPlugin:
    return FakeBrandPlugin(
        "fake",
        display_name="Fake brand",
        models=CATALOG.known(),
        driver_factory=_factory,
    )


def _registry() -> BrandRegistry:
    registry = BrandRegistry()
    registry.register(_plugin())
    return registry


class CatalogDescriptionTests(unittest.TestCase):
    def test_describe_lists_both_generations_and_their_metadata(self) -> None:
        described = _registry().describe()
        self.assertEqual(len(described), 1)
        entry = described[0]
        self.assertEqual(entry["name"], "fake")
        self.assertEqual(entry["display_name"], "Fake brand")
        self.assertIs(entry["supports_simulation"], True)
        models = entry["models"]
        self.assertEqual([model["id"] for model in models], ["gen-a", "gen-b"])
        self.assertEqual(
            [model["protocol"] for model in models],
            ["fake-proto-a", "fake-proto-b"],
        )
        self.assertEqual([model["verified"] for model in models], [True, False])
        self.assertEqual(models[0]["match"]["device_classes"], ["fake-a"])
        self.assertEqual(models[1]["match"]["model_patterns"], ["gen-b"])
        self.assertEqual(models[0]["capabilities"], GEN_A_CAPS.as_dict())
        self.assertEqual(models[1]["capabilities"], GEN_B_CAPS.as_dict())
        self.assertIn("UNVERIFIED", models[1]["note"])

    def test_generations_declare_genuinely_different_capabilities(self) -> None:
        self.assertNotEqual(GEN_A_CAPS.as_dict(), GEN_B_CAPS.as_dict())
        self.assertEqual(GEN_A_CAPS.motion.acts, frozenset({"forward", "backward", "turnLeft", "turnRight", "turnAround", "stop"}))
        self.assertEqual(GEN_B_CAPS.motion.acts, frozenset({"forward", "stop"}))
        self.assertTrue(GEN_A_CAPS.map.available)
        self.assertFalse(GEN_B_CAPS.map.available)


class HubOverEitherGenerationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def _settings(self, profile: str = "") -> Settings:
        return Settings(
            brand="fake",
            simulate=True,
            profile=profile,
            map_cache_dir=Path(self.tmp.name),
        )

    def _start_hub(self, settings: Settings) -> tuple[RobotHub, FakeDriver]:
        registry = _registry()
        driver = registry.create_driver(settings)
        self.assertIsInstance(driver, FakeDriver)
        hub = RobotHub(settings, driver=driver)
        asyncio.run(hub.start())
        self.addCleanup(lambda: asyncio.run(hub.close()))
        return hub, driver

    def test_generation_a_state_and_capabilities(self) -> None:
        settings = self._settings()
        hub, driver = self._start_hub(settings)
        state = hub.state
        self.assertEqual(state["device"]["brand"], "fake")
        self.assertEqual(state["device"]["profile"], "gen-a")
        self.assertEqual(state["device"]["profile_label"], "Fake generation A")
        self.assertEqual(state["device"]["protocol"], "fake-proto-a")
        self.assertIs(state["device"]["profile_verified"], True)
        self.assertIs(state["device"]["profile_supported"], True)
        self.assertIs(state["simulated"], True)
        self.assertEqual(state["capabilities"], GEN_A_CAPS.as_dict())
        self.assertEqual(driver.capabilities, GEN_A_CAPS)

    def test_generation_b_state_and_capabilities(self) -> None:
        settings = self._settings(profile="gen-b")
        hub, driver = self._start_hub(settings)
        state = hub.state
        self.assertEqual(state["device"]["profile"], "gen-b")
        self.assertEqual(state["device"]["profile_label"], "Fake generation B")
        self.assertEqual(state["device"]["protocol"], "fake-proto-b")
        self.assertIs(state["device"]["profile_verified"], False)
        # Forced selection counts as supported even though the profile is unverified.
        self.assertIs(state["device"]["profile_supported"], True)
        self.assertEqual(state["capabilities"], GEN_B_CAPS.as_dict())
        self.assertEqual(driver.capabilities, GEN_B_CAPS)

    def test_the_same_hub_enforces_each_generations_capabilities(self) -> None:
        hub_a, driver_a = self._start_hub(self._settings())
        hub_b, driver_b = self._start_hub(self._settings(profile="gen-b"))

        async def scenario() -> None:
            try:
                await hub_a.drive("backward", 1)
                await hub_a.return_to_station()
                self.assertIn("go_home", driver_a.method_names())
                with self.assertRaises(ValueError):
                    await hub_b.drive("backward", 1)
                with self.assertRaises(UnsupportedCommand):
                    await hub_b.return_to_station()
                with self.assertRaises(ValueError):
                    await hub_b.send("getPos")
                self.assertEqual(driver_b.commands, [])
            finally:
                await hub_a.close()
                await hub_b.close()

        asyncio.run(scenario())

    def test_second_generation_is_only_catalogue_data_and_a_factory_branch(self) -> None:
        # The plugin class is identical for both generations; only the resolved profile
        # changes, and the registry exposes both through the same BrandPlugin contract.
        registry = _registry()
        driver_a = registry.create_driver(self._settings())
        driver_b = registry.create_driver(self._settings(profile="gen-b"))
        self.assertIs(type(driver_a), type(driver_b))
        self.assertEqual(driver_a.identity.profile, "gen-a")
        self.assertEqual(driver_b.identity.profile, "gen-b")
        self.assertEqual(
            [profile.id for profile in registry.get("fake").known_models()],
            ["gen-a", "gen-b"],
        )

    def test_core_sources_have_no_knowledge_of_the_fake_family(self) -> None:
        # The extension story: hub/main/map_service are generic. If they mentioned a model
        # id, adding generation B would have required editing the core.
        needles = ("gen-a", "gen-b", "Fake generation", "fake-proto", "fake-a")
        for relative in ("server/hub.py", "server/main.py", "server/map_service.py"):
            source = (REPO_ROOT / relative).read_text(encoding="utf-8")
            for needle in needles:
                with self.subTest(file=relative, needle=needle):
                    self.assertNotIn(needle, source)
        # The hub depends only on the brand-neutral contracts, never on a brand package.
        hub_source = (REPO_ROOT / "server/hub.py").read_text(encoding="utf-8")
        self.assertNotIn("server.brands", hub_source)
        self.assertNotIn("from .brands", hub_source)


if __name__ == "__main__":
    unittest.main()
