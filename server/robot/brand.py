"""What a brand has to provide once, so the gateway can load it by name.

A brand plugin is a factory, not a driver: it reads the gateway settings (and its own
brand-specific settings) and returns a `RobotDriver`. Registering the plugin in the global
`BrandRegistry` is the only step `main.py` needs to see a new brand.

A brand is a *family*, not a single robot. `known_models()` returns that family's model
catalogue (`ModelProfile` list, in matching order) so the API, the docs and a developer can
see which generations the implementation covers, which protocol each speaks and which ones
were actually measured. `create_driver` then returns a driver that resolves the active
profile from the discovered device info and reports it in `RobotIdentity`.

Multiple robots, generations or protocols inside one brand are therefore a catalog plus
(when the wire protocol really differs) a brand-internal implementation choice - never a
change to the gateway core. See docs/adding-a-brand.md.
"""

from __future__ import annotations

from typing import Protocol

from ..config import Settings
from .driver import RobotDriver
from .models import ModelProfile


class BrandPlugin(Protocol):
    """A vendor integration point. Implementations live under `server.brands.<name>`."""

    #: Stable lower-case id used by `settings.brand` / `ROBOT_BRAND` (e.g. "ecovacs").
    name: str
    #: Human label for diagnostics and the UI.
    display_name: str
    #: Whether this plugin can produce a driver with `settings.simulate` true.
    supports_simulation: bool

    def known_models(self) -> tuple[ModelProfile, ...]:
        """The model/generation catalogue this brand can drive, in matching order.

        Most specific generations first; the profile used as a fallback last. The list is
        brand-neutral metadata only - protocol/dialect data stays inside the brand package
        and is derived from the profile id.
        """
        ...

    def create_driver(self, settings: Settings) -> RobotDriver:
        """Build a driver for this brand. Never connects; `RobotDriver.start()` does."""
        ...

