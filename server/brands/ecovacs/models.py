"""The Ecovacs model family: which generation a robot is, and how each one speaks.

A brand is a family, not one robot. Ecovacs ships several generations whose move vocabulary,
map support or payload shape differ, so the brand owns both halves of the seam:

* the brand-neutral :class:`server.robot.models.ModelProfile` - id, label, protocol label,
  :class:`DeviceMatch`, declared capabilities, measured-vs-inferred honesty - which is what
  the core, `GET /api/brands` and the UI see; and
* :class:`EcovacsModel` here - the vendor-private *dialect* behind that profile: drive act
  spellings, the turn `a` filler, work-mode wire values, cleaning/map/station support and the
  measured motion timings. Only this package ever sees it.

`PROFILE_CATALOG` is the family catalogue and `resolve_model()` maps a discovered robot
(device class and/or model string, or an operator-forced id) back to the `EcovacsModel` the
driver commands. Ordering is matching order: specific generations first, and the catalog's
documented default is the fallback when nothing matches.

Honesty policy
--------------
`T90_MODEL` is *measured* on a DEEBOT T90 PRO OMNI (firmware 1.103.0): the act spelling,
the required `a` filler, pulse motion, the ~51.4 deg/s held turn, work modes, room cleaning
and the V2 floorplan are all observed facts (see docs/findings.md and docs/protocol.md).
`LEGACY_MODEL` is the older SpinLeft/SpinRight/trunAround generation; **it is UNVERIFIED** -
no older-generation robot was available. Its act names come from the older protocol notes;
its clean/map/work-mode support is inferred. It is kept selectable with `ROBOT_PROFILE=legacy` precisely so somebody can measure it, and it must never be presented
as measured until they do.

Adding a generation is one `EcovacsModel` plus one `MODELS` entry (and tests); the gateway
core, hub and UI are untouched. Adding a genuinely different protocol family is a different
brand-internal implementation behind the same `ModelProfile` seam.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Mapping

from server.robot.capabilities import (
    CANONICAL_CLEAN_TYPES,
    CANONICAL_DRIVE_ACTS,
    CANONICAL_WORK_MODES,
    MAP_UNITS,
    MOTION_STYLES,
    TURN_STYLES,
    AutomationCapabilities,
    CleaningCapabilities,
    MapCapabilities,
    MotionCapabilities,
    RobotCapabilities,
    StationCapabilities,
)
from server.robot.models import DeviceMatch, ModelCatalog, ModelProfile, ProfileResolution

from .config import EcovacsSettings

#: Device class that maps to the measured T90 profile (T90 PRO OMNI, fw 1.103.0).
T90_DEVICE_CLASS = "twunby"


@dataclass(frozen=True)
class EcovacsModel:
    """One Ecovacs generation: a brand-neutral profile plus its private wire dialect."""

    #: What the core/API/UI know: identity, matching rules, declared caps, protocol, honesty.
    profile: ModelProfile
    #: canonical act -> act on the wire
    drive_acts: Mapping[str, str]
    #: canonical turns: payloads that are turns (their wire act comes from drive_acts)
    turn_acts: frozenset[str]
    #: True when a turn payload must also carry the `a` filler field (measured on the T90)
    turn_needs_angle: bool
    #: canonical work mode -> the value sent in `setWorkMode`
    work_modes: Mapping[str, str]
    clean_types: frozenset[str]
    # -- motion capability tuning (defaults are the measured T90 values) --------------
    motion_style: str = "pulse"
    pulse_gap_s: float = 5.5
    min_interval_s: float = 0.25
    turn_style: str = "hold"
    turn_rate_default_deg_s: float = 51.4
    turn_steps_deg: tuple[float, ...] = (15.0, 30.0, 45.0, 90.0, 180.0)
    turn_min_hold_s: float = 0.06
    turn_max_degrees: float = 360.0
    # -- cleaning / maps / station ----------------------------------------------------
    room_count_max: int = 5
    map_supported: bool = True
    map_units: str = "mm"
    map_rooms: bool = True
    station_supported: bool = True
    #: Whether `clean_V2` with `stop_and_return` exists; else stop falls back to go_home.
    stop_clean_supported: bool = True
    raw_supported: bool = True
    # -- read-only automation observation (schedules/plans/trace) ---------------------
    #: `getSched_V2` is answered and parsed.
    automation_schedules: bool = False
    #: `getQuickCommand` is answered and parsed.
    automation_plans: bool = False
    #: `getMapTrace` is answered and decoded.
    automation_trace: bool = False

    def __post_init__(self) -> None:
        unknown = set(self.drive_acts) - set(CANONICAL_DRIVE_ACTS)
        if unknown:
            raise ValueError(f"unknown canonical drive acts: {sorted(unknown)}")
        if not self.turn_acts <= frozenset(self.drive_acts):
            raise ValueError("turn_acts must be a subset of drive_acts")
        unknown = set(self.work_modes) - set(CANONICAL_WORK_MODES)
        if unknown:
            raise ValueError(f"unknown canonical work modes: {sorted(unknown)}")
        unknown = set(self.clean_types) - set(CANONICAL_CLEAN_TYPES)
        if unknown:
            raise ValueError(f"unknown clean types: {sorted(unknown)}")
        if self.motion_style not in MOTION_STYLES:
            raise ValueError(f"unknown motion style {self.motion_style!r}")
        if self.turn_style not in TURN_STYLES:
            raise ValueError(f"unknown turn style {self.turn_style!r}")
        if self.map_units not in MAP_UNITS:
            raise ValueError(f"unknown map unit {self.map_units!r}")
        if self.room_count_max < 1:
            raise ValueError("room_count_max must be at least 1")

    # -- convenient identity ---------------------------------------------------------
    @property
    def id(self) -> str:
        """The profile id (the catalog key)."""
        return self.profile.id

    # -- dialect translation ---------------------------------------------------------
    def wire_act(self, act: str) -> str:
        """The wire act for a canonical act. Unknown values pass through (probe use)."""
        return self.drive_acts.get(act, act)

    def wire_work_mode(self, mode: str) -> str:
        """The `setWorkMode` value for a canonical work mode."""
        try:
            return self.work_modes[mode]
        except KeyError:
            raise ValueError(f"unknown work mode {mode!r}") from None

    # -- capabilities ----------------------------------------------------------------
    def capabilities(self, settings: EcovacsSettings | None = None) -> RobotCapabilities:
        """Build this generation's effective brand-neutral capability set.

        The one runtime tunable is the measured turn rate (`ECOVACS_TURN_RATE_DEG_S`): it is
        a property of the firmware/floor, not of the model catalogue.
        """
        rate = (
            settings.turn_rate_deg_s
            if settings is not None
            else self.turn_rate_default_deg_s
        )
        return RobotCapabilities(
            motion=MotionCapabilities(
                acts=frozenset(self.drive_acts),
                style=self.motion_style,
                pulse_gap_s=self.pulse_gap_s,
                min_interval_s=self.min_interval_s,
                turn_style=self.turn_style,
                turn_rate_deg_s=rate,
                turn_steps_deg=self.turn_steps_deg,
                turn_min_hold_s=self.turn_min_hold_s,
                turn_max_degrees=self.turn_max_degrees,
            ),
            cleaning=CleaningCapabilities(
                work_modes=frozenset(self.work_modes),
                clean_types=frozenset(self.clean_types),
                room_count_max=self.room_count_max,
            ),
            station=StationCapabilities(available=self.station_supported),
            map=MapCapabilities(
                available=self.map_supported,
                units="mm",
                rooms=self.map_rooms,
            ),
            automation=AutomationCapabilities(
                schedules=self.automation_schedules,
                plans=self.automation_plans,
                trace=self.automation_trace,
            ),
            pose=True,
            point_cleaning=self.map_supported and "spot" in self.clean_types,
            point_navigation=False,
            stop_motion="stop" in self.drive_acts,
            stop_cleaning_effect="return" if self.stop_clean_supported or self.station_supported else "none",
            raw_commands=self.raw_supported,
        )


_ALL_CANONICAL_ACTS: Mapping[str, str] = {act: act for act in CANONICAL_DRIVE_ACTS}
_ALL_CANONICAL_MODES: Mapping[str, str] = {mode: mode for mode in CANONICAL_WORK_MODES}


def _declare(model: EcovacsModel) -> EcovacsModel:
    """Attach the default-settings capability set to the profile (`/api/brands` view).

    The neutral `ModelProfile.capabilities` field is *declared*, settings-independent
    metadata; the connected driver replaces it with the effective set built from the live
    `EcovacsSettings` (e.g. the configured turn rate). Building it here with a default
    `EcovacsSettings()` means the catalogue is never null and docs/tests can read it.
    """
    return replace(
        model,
        profile=replace(model.profile, capabilities=model.capabilities(EcovacsSettings())),
    )


#: Measured on a DEEBOT T90 PRO OMNI, firmware 1.103.0:
#: - friendly act names as-is (`turnLeft`); turns REQUIRE the `a` field (else error 20011);
#: - pulse motion: one command covers ~1 m and self-terminates, so pulses need a 5.5 s gap;
#: - a held turn rotates ~51.4 deg/s and `move stop` interrupts it;
#: - every work mode, room cleaning and the V2 floorplan are supported.
T90_MODEL = _declare(
    EcovacsModel(
        profile=ModelProfile(
            id="t90",
            label="Ecovacs T90 (experimental service)",
            match=DeviceMatch(
                device_classes=frozenset({T90_DEVICE_CLASS}),
                # A renamed class still identifies itself in the marketing model string.
                model_patterns=("t90",),
            ),
            protocol="ecovacs-ngiot-v2",
            verified=True,
            note="Historical calibration on DEEBOT T90 PRO OMNI fw 1.103.0; current service behavior is experimental pending hardware revalidation. See docs/findings.md.",
        ),
        drive_acts=_ALL_CANONICAL_ACTS,
        turn_acts=frozenset({"turnLeft", "turnRight", "turnAround"}),
        turn_needs_angle=True,
        work_modes=_ALL_CANONICAL_MODES,
        clean_types=frozenset({"auto", "spot", "rooms"}),
        motion_style="pulse",
        pulse_gap_s=5.5,
        min_interval_s=0.25,
        turn_style="hold",
        turn_rate_default_deg_s=51.4,
        turn_steps_deg=(15.0, 30.0, 45.0, 90.0, 180.0),
        room_count_max=5,
        map_supported=True,
        map_units="mm",
        map_rooms=True,
        station_supported=True,
        stop_clean_supported=True,
        raw_supported=True,
        # Measured read-only on the T90 (fw 1.103.0): getSched_V2, getQuickCommand and
        # getMapTrace all answer; the gateway only ever reads them.
        automation_schedules=True,
        automation_plans=True,
        automation_trace=True,
    )
)

#: The older Ecovacs dialect: `SpinLeft` / `SpinRight` / `trunAround` (their typo) and no
#: `a` filler on turns. **UNVERIFIED**: no older-generation robot was available while this
#: was written, so act names come from the older protocol notes and everything else
#: (clean types, work modes, timings, map support) is inferred. No device class or model
#: pattern for that generation is known, so it never matches automatically - select it
#: explicitly with `ROBOT_PROFILE=legacy` to drive it, and measure
#: it (`tools/probe.py step SpinLeft --angle <n> --yes`) before trusting it on hardware.
LEGACY_MODEL = _declare(
    EcovacsModel(
        profile=ModelProfile(
            id="legacy",
            label="Older Ecovacs dialect (UNVERIFIED)",
            # Empty matcher: never auto-selects; forced id only.
            match=DeviceMatch(),
            protocol="ecovacs-legacy",
            verified=False,
            note=(
                "UNVERIFIED. Act names and the missing 'a' filler come from the older "
                "protocol (ecovacs-deebot.js protocol notes); clean/map/work-mode support is "
                "inferred. Verify with tools/probe.py before trusting any value on hardware."
            ),
        ),
        drive_acts={
            "forward": "forward",
            "backward": "backward",
            "turnLeft": "SpinLeft",
            "turnRight": "SpinRight",
            "turnAround": "trunAround",
            "stop": "stop",
        },
        turn_acts=frozenset({"turnLeft", "turnRight", "turnAround"}),
        turn_needs_angle=False,
        work_modes=_ALL_CANONICAL_MODES,
        clean_types=frozenset({"auto"}),
        motion_style="pulse",
        pulse_gap_s=5.5,
        min_interval_s=0.25,
        turn_style="hold",
        turn_rate_default_deg_s=51.4,
        turn_steps_deg=(15.0, 30.0, 45.0, 90.0, 180.0),
        room_count_max=1,
        map_supported=False,
        map_units="mm",
        map_rooms=False,
        station_supported=True,
        # The older dialect's clean stop was never measured; a panic stop falls back to
        # go_home.
        stop_clean_supported=False,
        raw_supported=True,
        # The older dialect's schedules/plans/trace RCPs were never measured: declare the
        # read-only automation capability absent rather than guessing a payload that would
        # answer 20003 (the driver refuses before sending).
        automation_schedules=False,
        automation_plans=False,
        automation_trace=False,
    )
)

#: Every generation this package can drive, keyed by profile id (matching order).
MODELS: Mapping[str, EcovacsModel] = {
    T90_MODEL.id: T90_MODEL,
    LEGACY_MODEL.id: LEGACY_MODEL,
}

#: The documented fallback when a discovered robot matches no profile (borrowed T90).
DEFAULT_MODEL: EcovacsModel = T90_MODEL

#: The brand family catalogue the plugin publishes via `known_models()`.
PROFILE_CATALOG = ModelCatalog(
    [model.profile for model in MODELS.values()],
    default=DEFAULT_MODEL.profile,
    name="ecovacs",
)


def resolve_model(
    *,
    device_class: str | None = None,
    model: str | None = None,
    forced_id: str = "",
) -> tuple[EcovacsModel, ProfileResolution]:
    """Resolve a discovered robot to its generation and the neutral resolution.

    Order is the catalog's: an operator-forced id wins (and is validated against the known
    ids), then the first matching :class:`DeviceMatch`, then the documented T90 fallback
    with `resolution.borrowed` true. A genuinely unknown forced id raises `ValueError`
    listing the selectable ids.
    """
    # Profile ids are lower-case; be forgiving about "  LEGACY " from a shell/env file
    # (the pre-refactor resolve_profile normalized the same way).
    resolution = PROFILE_CATALOG.resolve(
        device_class=device_class,
        model=model,
        forced_id=str(forced_id or "").strip().lower(),
    )
    return MODELS[resolution.profile.id], resolution


__all__ = [
    "DEFAULT_MODEL",
    "LEGACY_MODEL",
    "MODELS",
    "EcovacsModel",
    "PROFILE_CATALOG",
    "T90_DEVICE_CLASS",
    "T90_MODEL",
    "resolve_model",
]
