"""Who the robot is, in one brand-neutral shape.

`RobotIdentity` is what the gateway puts under `state.device` and what the UI shows in the
header. Brand adapters may carry extra raw fields in `extra` (they are merged into the
serialized dict) but the core only ever reads the named attributes.

The identity also names the *model profile* the driver resolved: `profile`, `profile_label`,
`protocol`, `profile_verified` and the pre-existing `profile_supported` (a real match, not a
borrowed fallback). That is what lets the API and the UI say "you are driving a legacy/
unverified generation" instead of pretending every robot in a brand family is the same.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping


@dataclass(frozen=True)
class RobotIdentity:
    """A connected (or simulated) robot, as reported by its brand adapter."""

    brand: str
    name: str = ""
    model: str | None = None
    device_class: str | None = None
    device_id: str | None = None
    ui_logic: str | None = None
    simulated: bool = False
    # False when the brand had to borrow a capability profile for an unknown device class.
    profile_supported: bool = True
    # The model/generation the brand resolved (server.robot.models.ModelProfile).
    profile: str | None = None
    profile_label: str | None = None
    protocol: str | None = None
    #: Whether the resolved profile was measured on hardware; None when unknown.
    profile_verified: bool | None = None
    extra: Mapping[str, Any] = field(default_factory=dict, repr=False)

    def as_dict(self) -> dict[str, Any]:
        """The `state.device` payload. `did`/`class` keep the original key names."""
        payload: dict[str, Any] = {
            "brand": self.brand,
            "did": self.device_id,
            "name": self.name,
            "class": self.device_class,
            "model": self.model,
            "ui_logic": self.ui_logic,
            "simulated": self.simulated,
            "profile_supported": self.profile_supported,
            "profile": self.profile,
            "profile_label": self.profile_label,
            "protocol": self.protocol,
            "profile_verified": self.profile_verified,
        }
        payload.update(dict(self.extra))
        return payload

