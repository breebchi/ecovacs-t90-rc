"""The Ecovacs brand plugin: the one object `server/main.py` needs to load by name.

`server.brands.register_builtin_brands()` registers exactly one of these. The plugin is a
factory only — it never connects; `RobotDriver.start()` on the driver it returns does.
"""

from __future__ import annotations

from server.config import Settings
from server.robot.driver import RobotDriver
from server.robot.models import ModelProfile

from .driver import BRAND_NAME, EcovacsDriver
from .models import PROFILE_CATALOG


class EcovacsBrand:
    """Ecovacs DEEBOT family: measured T90 plus the (unverified) older dialect."""

    name = BRAND_NAME
    display_name = "Ecovacs"
    supports_simulation = True

    def known_models(self) -> tuple[ModelProfile, ...]:
        """The family catalogue, in matching order: measured T90 first, legacy last."""
        return PROFILE_CATALOG.known()

    def create_driver(self, settings: Settings) -> RobotDriver:
        """Build (but do not connect) an Ecovacs driver for these gateway settings."""
        return EcovacsDriver(settings)
