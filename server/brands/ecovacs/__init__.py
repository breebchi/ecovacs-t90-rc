"""Ecovacs vendor adapter: the DEEBOT T90 family through deebot-client.

This package is the *only* place in the gateway that knows about Ecovacs. It implements the
brand-neutral contracts in `server.robot`:

* :class:`.driver.EcovacsDriver` — `RobotDriver`: canonical acts/commands in, wire RCPs out,
  canonical events up.
* :class:`.link.CloudLink` / :class:`.simulated.SimulatedLink` — `RobotLink`: the cloud MQTT
  session and its deterministic fake.
* :class:`.events.EventBus` — `EventSource`: native deebot-client events mapped to
  `server.robot.events`.
* :class:`.map_provider.T90MapProvider` — `MapProvider`: the V2 map RCPs decoded into the
  generic scene shape.
* :class:`.models.EcovacsModel` / :class:`.models.PROFILE_CATALOG` — the model family:
  the measured T90 generation plus the older (UNVERIFIED) `SpinLeft` dialect, matched by
  device class/model or selected with `ROBOT_PROFILE` / `ECOVACS_PROFILE`.

Moving to a new Ecovacs generation is a new :class:`.models.EcovacsModel` and a
`DeviceMatch` entry; moving to a new vendor is a sibling package under `server/brands/`, not
an edit to the hub. Protocol measurements and the traps behind the payload shapes live in
`docs/findings.md` and `docs/protocol.md`.
"""

from __future__ import annotations

from .config import EcovacsSettings
from .driver import EcovacsDriver
from .plugin import EcovacsBrand

__all__ = ["EcovacsBrand", "EcovacsDriver", "EcovacsSettings"]
