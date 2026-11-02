"""Ecovacs account/device settings, kept inside the brand package.

The generic :class:`server.config.Settings` holds policy every brand shares (simulate,
watchdog, map cache). Everything that only makes sense for an Ecovacs cloud account lives
here, together with the two things only this brand knows how to do: pick the client device
id and (in :mod:`.models`) choose a model profile.

All names are still the historical `ECOVACS_*` environment variables, so existing `.env`
files and `start.sh` keep working unchanged. The two brand-neutral selectors from
`server.config.Settings` are accepted as aliases (`ROBOT_PROFILE`, `ROBOT_DEVICE`) and win
when both spellings are set, so a gateway can select a generation or a physical robot without
brand-specific variable names. Real environment variables win over the file;
`server.env.load_env_file` fills the gaps before this dataclass is constructed.
"""

from __future__ import annotations

import logging
import os
import uuid
from dataclasses import dataclass, field
from pathlib import Path

_LOGGER = logging.getLogger("ecovacs.config")

#: Device class borrowed when deebot-client has no capability profile for the real class.
FALLBACK_DEVICE_CLASS = "twunby"


def _text(name: str, default: str = "") -> str:
    value = os.environ.get(name)
    return default if value in (None, "") else value


def _first(*names: str) -> str:
    """First non-empty environment value among `names` (brand name wins over alias)."""
    for name in names:
        value = os.environ.get(name)
        if value not in (None, ""):
            return value
    return ""


def _number(name: str, default: float) -> float:
    raw = _text(name, "")
    if raw == "":
        return default
    try:
        return float(raw)
    except ValueError:
        _LOGGER.warning("ignoring invalid %s=%r; using %s", name, raw, default)
        return default


@dataclass(frozen=True)
class EcovacsSettings:
    """Brand-local configuration: who to log in as and which robot to control."""

    email: str = field(default_factory=lambda: _text("ECOVACS_EMAIL"))
    password: str = field(default_factory=lambda: _text("ECOVACS_PASSWORD"))
    country: str = field(default_factory=lambda: _text("ECOVACS_COUNTRY", "DE").upper())
    #: Substring of a did/deviceName; empty selects the only robot on the account.
    #: ROBOT_DEVICE (the brand-neutral selector) wins; ECOVACS_DEVICE is the alias.
    device: str | None = field(
        default_factory=lambda: _first("ROBOT_DEVICE", "ECOVACS_DEVICE") or None
    )
    #: deebot-client hardware profile to borrow when the real device class is unknown.
    force_class: str = field(
        default_factory=lambda: os.environ.get("ECOVACS_FORCE_CLASS") or FALLBACK_DEVICE_CLASS
    )
    #: Force a :mod:`.models` profile id ("t90", "legacy") instead of detecting one.
    #: ROBOT_PROFILE (the brand-neutral selector) wins; ECOVACS_PROFILE is the alias.
    profile: str = field(
        default_factory=lambda: _first("ROBOT_PROFILE", "ECOVACS_PROFILE")
    )
    #: Stable per-installation client id, distinct from the phone app's.
    client_id_file: Path = field(
        default_factory=lambda: Path(
            os.environ.get("ECOVACS_CLIENT_ID_FILE", ".ecovacs-client-id")
        )
    )
    #: Measured degrees per second a held turn achieves (configurable per firmware).
    turn_rate_deg_s: float = field(
        default_factory=lambda: _number("ECOVACS_TURN_RATE_DEG_S", 51.4)
    )


def client_device_id(path: Path) -> str:
    """Stable id for this installation, distinct from the phone app's.

    Two MQTT clients sharing an id get kicked off the broker, so this must persist. If the
    file cannot be written (e.g. a read-only checkout) a random id is still used for this
    process; it just will not be stable across restarts.
    """
    if path.exists():
        value = path.read_text(encoding="utf-8").strip()
        if value:
            return value
    value = uuid.uuid4().hex[:16]
    try:
        path.write_text(value, encoding="utf-8")
    except OSError:
        _LOGGER.warning("could not persist client id to %s", path)
    return value
