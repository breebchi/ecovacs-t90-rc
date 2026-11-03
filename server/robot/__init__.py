"""Brand-neutral contracts between the gateway core and a robot implementation.

The core (`server.hub`, `server.main`, `server.map_service`) may import from this package
and from `server.config` only. Everything vendor-specific lives under `server.brands`.
That dependency direction is the point of this refactor: a new brand is a new package
that implements these interfaces, not an edit to the hub.

Contents:

* ``identity``     - who the robot is; what `/api/state` calls ``device``.
* ``capabilities`` - what it can do, as data the hub validates against and the UI renders.
* ``automation``   - schedules, saved plans and clean traces: the read-only observation
                     vocabulary behind the current-mission and schedules/plans panels.
* ``events``       - the canonical event vocabulary a brand adapter feeds the hub.
* ``commands``     - canonical command results, including the wire payload for the log.
* ``driver``       - ``RobotDriver`` (the whole contract) plus the smaller ``RobotLink``,
                     ``MapProvider`` and ``MapDescriptor`` interfaces it is composed of.
* ``models``       - ``DeviceMatch``/``ModelProfile``/``ModelCatalog``: a brand is a
                     *family* of robot generations, each with matching rules, declared
                     capabilities, a protocol label and a verification status.
* ``brand``        - ``BrandPlugin``: the factory a brand registers with the gateway;
                     ``known_models()`` publishes the family catalogue.
* ``registry``     - name -> plugin lookup, ``create_driver(settings)`` and
                     ``describe_brands()`` for the /api/brands introspection endpoint.

SOLID at a glance:

* **Single responsibility** - identity, capabilities, events, commands and the driver are
  separate types. The hub owns safety/orchestration; a brand owns translation.
* **Open/closed** - a new brand is a package plus one registration line; a new model,
  generation or protocol inside a brand is a ``ModelProfile`` in that brand's catalogue
  (plus a brand-internal implementation choice when the protocol really differs). Neither
  changes ``RobotHub`` or ``main.py``.
* **Liskov** - every brand answers the same commands with the same ``CommandResult`` and
  declares the same capability shapes, so the hub treats them interchangeably.
* **Interface segregation** - brands implement ``RobotDriver``; the hub composes it from
  ``EventSource``, ``MapProvider`` and (inside a brand) ``RobotLink``, not one god-object.
* **Dependency inversion** - the hub depends on these abstractions and receives a driver
  by construction (tests inject fakes); the Ecovacs package is the low-level detail.
"""

from __future__ import annotations

from .automation import (
    AutomationSnapshot,
    CleanPlan,
    CleanTrace,
    MissionReadout,
    PlanRoom,
    RunStats,
    Schedule,
    TracePoint,
)
from .brand import BrandPlugin
from .capabilities import (
    CANONICAL_CLEAN_TYPES,
    CANONICAL_DRIVE_ACTS,
    CANONICAL_WORK_MODES,
    AutomationCapabilities,
    CleaningCapabilities,
    MapCapabilities,
    MotionCapabilities,
    RobotCapabilities,
    StationCapabilities,
)
from .commands import CommandResult, RobotCommandError, UnsupportedCommand
from .driver import MapDescriptor, MapProvider, RobotDriver, RobotLink
from .events import (
    CHARGER_KIND,
    EVENT_TYPES,
    ROBOT_KIND,
    AvailabilityEvent,
    BatteryEvent,
    ErrorEvent,
    EventSource,
    MapInfoEvent,
    Position,
    PositionsEvent,
    RobotEvent,
    RoomsEvent,
    StateEvent,
    StationStateEvent,
    StatsEvent,
    WorkModeEvent,
)
from .identity import RobotIdentity
from .models import DeviceMatch, ModelCatalog, ModelProfile, ProfileResolution
from .registry import (
    DEFAULT_REGISTRY,
    BrandRegistry,
    UnknownBrandError,
    available_brands,
    create_driver,
    describe_brands,
    get_brand,
    register_brand,
)

__all__ = [
    "AutomationCapabilities",
    "AutomationSnapshot",
    "BrandPlugin",
    "BrandRegistry",
    "CANONICAL_CLEAN_TYPES",
    "CANONICAL_DRIVE_ACTS",
    "CANONICAL_WORK_MODES",
    "CHARGER_KIND",
    "CleanPlan",
    "CleanTrace",
    "CleaningCapabilities",
    "CommandResult",
    "DEFAULT_REGISTRY",
    "DeviceMatch",
    "EVENT_TYPES",
    "ErrorEvent",
    "EventSource",
    "MapCapabilities",
    "MapDescriptor",
    "MapInfoEvent",
    "MissionReadout",
    "MapProvider",
    "ModelCatalog",
    "ModelProfile",
    "MotionCapabilities",
    "PlanRoom",
    "Position",
    "PositionsEvent",
    "ProfileResolution",
    "ROBOT_KIND",
    "RobotCapabilities",
    "RobotCommandError",
    "RobotDriver",
    "RobotEvent",
    "RobotIdentity",
    "RobotLink",
    "RoomsEvent",
    "RunStats",
    "Schedule",
    "StateEvent",
    "StationCapabilities",
    "StationStateEvent",
    "StatsEvent",
    "TracePoint",
    "UnknownBrandError",
    "UnsupportedCommand",
    "WorkModeEvent",
    "available_brands",
    "create_driver",
    "describe_brands",
    "get_brand",
    "register_brand",
]
