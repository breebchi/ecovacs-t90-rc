"""Brand lookup and driver construction - the Open/Closed seam of the gateway.

`RobotHub` calls `create_driver(settings)`, which resolves `settings.brand` in a registry and
asks the plugin for a driver. Adding a brand is therefore:

1. write `server/brands/<name>/` implementing `BrandPlugin` and `RobotDriver`;
2. call `register_brand(...)` from `server/brands/__init__.py`;
3. select it with `ROBOT_BRAND=<name>`.

The plugin's `known_models()` catalogue is exposed through `describe_brands()` (and
`GET /api/brands`), so a developer can see every generation/protocol a brand claims and
whether it was measured. No change to `hub.py` or `main.py` is involved. Tests construct
their own `BrandRegistry` and inject a fake driver straight into `RobotHub`, so the default
registry stays untouched.
"""

from __future__ import annotations

from typing import Any

from .brand import BrandPlugin
from .driver import RobotDriver
from ..config import Settings


class UnknownBrandError(ValueError):
    """`settings.brand` names a brand that is not registered."""


class BrandRegistry:
    """A name -> `BrandPlugin` map with driver construction."""

    def __init__(self) -> None:
        self._plugins: dict[str, BrandPlugin] = {}

    def register(self, plugin: BrandPlugin) -> BrandPlugin:
        name = str(getattr(plugin, "name", "")).strip().lower()
        if not name:
            raise ValueError("a brand plugin needs a non-empty name")
        existing = self._plugins.get(name)
        if existing is not None and existing is not plugin:
            raise ValueError(f"brand {name!r} is already registered")
        self._plugins[name] = plugin
        return plugin

    def __contains__(self, name: object) -> bool:
        return isinstance(name, str) and name.strip().lower() in self._plugins

    def __len__(self) -> int:
        return len(self._plugins)

    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self._plugins))

    def get(self, name: str) -> BrandPlugin:
        key = str(name).strip().lower()
        try:
            return self._plugins[key]
        except KeyError:
            available = ", ".join(self.names()) or "none"
            raise UnknownBrandError(
                f"unknown robot brand {name!r} (registered: {available})"
            ) from None

    def create_driver(self, settings: Settings) -> RobotDriver:
        plugin = self.get(settings.brand)
        if settings.simulate and not bool(getattr(plugin, "supports_simulation", False)):
            raise ValueError(
                f"brand {plugin.name!r} does not support simulation "
                "(unset ROBOT_SIMULATE or pick a brand that does)"
            )
        return plugin.create_driver(settings)

    def describe(self) -> list[dict[str, Any]]:
        """Registered brands with their model catalogues, for /api/brands and docs."""
        described: list[dict[str, Any]] = []
        for name in self.names():
            plugin = self._plugins[name]
            described.append(
                {
                    "name": plugin.name,
                    "display_name": plugin.display_name,
                    "supports_simulation": bool(plugin.supports_simulation),
                    "models": [profile.as_dict() for profile in plugin.known_models()],
                }
            )
        return described


#: The process-wide registry. `server.brands.register_builtin_brands()` fills it.
DEFAULT_REGISTRY = BrandRegistry()


def register_brand(plugin: BrandPlugin) -> BrandPlugin:
    return DEFAULT_REGISTRY.register(plugin)


def available_brands() -> tuple[str, ...]:
    return DEFAULT_REGISTRY.names()


def get_brand(name: str) -> BrandPlugin:
    return DEFAULT_REGISTRY.get(name)


def create_driver(settings: Settings) -> RobotDriver:
    return DEFAULT_REGISTRY.create_driver(settings)


def describe_brands() -> list[dict[str, Any]]:
    """Every registered brand and its model catalogue (no connection needed)."""
    return DEFAULT_REGISTRY.describe()

