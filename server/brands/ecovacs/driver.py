"""The Ecovacs implementation of the brand-neutral `RobotDriver` contract.

Everything vendor-specific that the hub used to do inline — act translation, required payload
fields, command-result decoding, map-provider wiring — happens here. The hub only sees
canonical acts, `CommandResult` objects and canonical events.

A brand is a family, so the driver resolves *which* Ecovacs generation it is talking to after
the link starts: the :mod:`.models` catalogue matches the discovered device class/model (or
an operator-forced profile id), and the resulting :class:`.models.EcovacsModel` supplies the
dialect used for every payload. `driver.model` is that generation; `driver.profile` is its
brand-neutral `ModelProfile` with the effective capabilities attached; `driver.capabilities`
is what the hub validates against. Wire payloads are byte-for-byte the ones the pre-refactor
hub sent, so the smoke test, the command log and docs/protocol.md stay true. The one addition
is capability gating: a generation that declares no room/point cleaning raises
`UnsupportedCommand` instead of sending a command the robot would reject with 20003.

Lifecycle: `events` is usable before `start()` (the hub subscribes first); the canonical
event adapter is attached to the link before `link.start()`, so the robot's first publish is
not lost. A provisional model is picked from `Settings.profile`/the injected link's static
class; `identity`/`capabilities`/`map_provider` are authoritative after `start()`.
"""

from __future__ import annotations

import logging
from dataclasses import replace
from typing import Any, Sequence

from server.config import Settings
from server.robot.capabilities import CANONICAL_DRIVE_ACTS, RobotCapabilities
from server.robot.commands import CommandResult, RobotCommandError, UnsupportedCommand
from server.robot.driver import MapProvider, RobotLink
from server.robot.events import EventSource
from server.robot.identity import RobotIdentity
from server.robot.models import ModelProfile, ProfileResolution

from .config import EcovacsSettings
from .events import EventBus
from .link import CloudLink
from .map_provider import T90MapProvider
from .models import DEFAULT_MODEL, EcovacsModel, resolve_model
from .motion import move_payload, turn_act
from .replies import reply_code, reply_message
from .simulated import SimulatedLink

_LOGGER = logging.getLogger("ecovacs.driver")

#: Stable brand id; must match `EcovacsBrand.name` and `settings.brand`.
BRAND_NAME = "ecovacs"


class EcovacsDriver:
    """One Ecovacs robot, driven through deebot-client, behind the gateway contract."""

    def __init__(
        self,
        settings: Settings,
        ecovacs_settings: EcovacsSettings | None = None,
        link: RobotLink | None = None,
    ) -> None:
        self._settings = settings
        self._ecovacs = ecovacs_settings if ecovacs_settings is not None else EcovacsSettings()
        self._link = link
        self._started = False
        self._events = EventBus()
        self._map_provider: MapProvider | None = None

        # Provisional generation/capabilities until the link says which robot it is. A forced
        # id is validated immediately; an injected simulator knows its static class; otherwise
        # assume the documented fallback and replace it on start().
        initial_model, initial_resolution = self._initial_resolution()
        self._apply_model(initial_model, initial_resolution)
        self._identity = self._build_identity(
            link, initial_resolution, initial_model, simulated=self._simulated(link)
        )

    # -- composition -----------------------------------------------------------------
    @property
    def identity(self) -> RobotIdentity:
        return self._identity

    @property
    def capabilities(self) -> RobotCapabilities:
        return self._capabilities

    @property
    def events(self) -> EventSource:
        return self._events

    @property
    def map_provider(self) -> MapProvider | None:
        return self._map_provider

    @property
    def model(self) -> EcovacsModel:
        """The resolved Ecovacs generation (its vendor dialect)."""
        return self._model

    @property
    def profile(self) -> ModelProfile:
        """The resolved brand-neutral profile, with effective capabilities attached."""
        return self._profile

    # -- lifecycle -------------------------------------------------------------------
    async def start(self) -> None:
        if self._started:
            return
        link = self._link
        if link is None:
            link = SimulatedLink() if self._settings.simulate else CloudLink(self._ecovacs)
            self._link = link
        # Attach BEFORE start: the first battery/pose/work-mode publish must not be lost.
        self._events.attach(link)
        try:
            await link.start()
        except Exception:
            # A half-open MQTT session (bad credentials, verification required) must not
            # leak; the hub retries /api/connect on the next user action.
            self._events.detach()
            try:
                await link.stop()
            except Exception:  # noqa: BLE001 - the original start error is the useful one
                _LOGGER.debug("link teardown after failed start failed", exc_info=True)
            raise
        self._started = True
        self._apply_connection(link)
        _LOGGER.info(
            "ecovacs driver started (%s, model %s/%s%s%s)",
            "simulated" if link.simulated else "cloud",
            self._model.id,
            self._model.profile.protocol or "unknown-protocol",
            "" if self._model.profile.verified else ", UNVERIFIED",
            "" if self._resolution.supported else ", borrowed for an unknown class",
        )

    async def stop(self) -> None:
        if not self._started:
            return
        self._started = False
        self._map_provider = None
        self._events.detach()
        if self._link is not None:
            await self._link.stop()

    # -- drive -----------------------------------------------------------------------
    async def move(self, act: str, *, heading: int | None = None) -> CommandResult:
        if act not in CANONICAL_DRIVE_ACTS:
            raise ValueError(
                f"unknown act {act!r} (expected one of {sorted(CANONICAL_DRIVE_ACTS)})"
            )
        self._require_capability(
            act in self._model.drive_acts and self._capabilities.supports_drive(act),
            f"drive act {act!r}",
        )
        return await self._send("move", move_payload(self._model, act, heading))

    async def stop_motion(self) -> CommandResult:
        return await self.move("stop")

    async def begin_turn(self, direction: str, *, heading: int | None = None) -> CommandResult:
        # turn_act validates the direction and answers in canonical spelling.
        act = turn_act(direction)
        self._require_capability(
            act in self._model.drive_acts and self._capabilities.supports_drive(act),
            f"turning {direction}",
        )
        return await self._send("move", move_payload(self._model, act, heading))

    async def end_turn(self) -> CommandResult:
        return await self._send("move", move_payload(self._model, "stop"))

    # -- navigation ------------------------------------------------------------------
    async def go_home(self) -> CommandResult:
        self._require_capability(
            self._capabilities.station.available and self._model.station_supported,
            "returning to the charging station",
        )
        return await self._send("charge", {"act": "go"})

    async def go_to_point(self, x: int, y: int) -> CommandResult:
        self._require_capability(
            self._capabilities.map.available and self._capabilities.supports_clean_type("spot"),
            "driving to a map point (goto)",
        )
        body = {"act": "start", "content": {"type": "mapPoint", "value": f"{x},{y}"}}
        return await self._send("clean_V2", body)

    # -- cleaning --------------------------------------------------------------------
    async def clean_rooms(self, rooms: Sequence[int], count: int = 1) -> CommandResult:
        self._require_capability(
            self._capabilities.supports_clean_type("rooms"), "cleaning selected rooms"
        )
        # One count,room pair per room, exactly as the old hub sent it.
        value = ";".join(f"{count},{room}" for room in rooms)
        body = {"act": "start", "content": {"type": "freeClean", "value": value}}
        return await self._send("clean_V2", body)

    async def start_clean(self) -> CommandResult:
        self._require_capability(
            self._capabilities.supports_clean_type("auto"), "starting an automatic clean"
        )
        body = {"act": "start", "content": {"type": "auto"}}
        return await self._send("clean_V2", body)

    async def stop_cleaning(self) -> CommandResult:
        if self._model.stop_clean_supported:
            self._require_capability(
                bool(self._capabilities.cleaning.clean_types), "stopping a clean"
            )
            # The old hub's panic-stop branch, unchanged.
            body = {"act": "stop_and_return", "content": {"type": ""}}
            return await self._send("clean_V2", body)
        # A generation whose clean-stop command is unknown must still be stoppable: dock it.
        return await self.go_home()

    async def set_work_mode(self, mode: str) -> CommandResult:
        self._require_capability(
            mode in self._capabilities.cleaning.work_modes and mode in self._model.work_modes,
            f"work mode {mode!r}",
        )
        return await self._send(
            "setWorkMode", {"workMode": self._model.wire_work_mode(mode)}
        )

    # -- escape hatch ----------------------------------------------------------------
    async def send_raw(self, rcp: str, body: Any = None) -> CommandResult:
        self._require_capability(self._capabilities.raw_commands, "raw RCP commands")
        return await self._send(rcp, body)

    # -- internals -------------------------------------------------------------------
    def _simulated(self, link: RobotLink | None) -> bool:
        if link is not None:
            return bool(link.simulated)
        return bool(self._settings.simulate)

    def _forced_profile_id(self) -> str:
        """Operator-selected model id: ROBOT_PROFILE wins, ECOVACS_PROFILE is the alias."""
        return str(getattr(self._settings, "profile", "") or "").strip() or str(
            self._ecovacs.profile or ""
        ).strip()

    def _initial_resolution(self) -> tuple[EcovacsModel, ProfileResolution]:
        """A provisional generation before the link reports its device class/model."""
        forced = self._forced_profile_id()
        if forced:
            # Fail fast on a typo, even before connecting.
            return resolve_model(forced_id=forced)
        if self._link is not None:
            info = dict(self._link.device_info or {})
            return resolve_model(
                device_class=self._link.device_class or info.get("class"),
                model=info.get("model"),
            )
        # Nothing discovered yet: claim the documented fallback provisionally. identity is
        # only authoritative after start(), which replaces this with the real resolution.
        return DEFAULT_MODEL, ProfileResolution(DEFAULT_MODEL.profile, matched=True)

    def _build_identity(
        self,
        link: RobotLink | None,
        resolution: ProfileResolution,
        model: EcovacsModel,
        *,
        simulated: bool,
    ) -> RobotIdentity:
        info = dict(link.device_info or {}) if link is not None else {}
        device_class = None
        if link is not None:
            device_class = link.device_class or info.get("class")
        return RobotIdentity(
            brand=BRAND_NAME,
            name=str(info.get("name") or ""),
            model=info.get("model"),
            device_class=device_class,
            device_id=info.get("did"),
            ui_logic=info.get("ui_logic"),
            simulated=simulated,
            # A real match (or an operator-forced profile) counts as supported; the borrowed
            # fallback for an unknown class is reported false, exactly as before the refactor.
            profile_supported=resolution.supported,
            # Brand-neutral model metadata, surfaced by /api/state and the UI.
            profile=model.profile.id,
            profile_label=model.profile.label,
            protocol=model.profile.protocol or None,
            profile_verified=model.profile.verified,
        )

    def _apply_model(self, model: EcovacsModel, resolution: ProfileResolution) -> None:
        self._model = model
        self._resolution = resolution
        self._capabilities: RobotCapabilities = model.capabilities(self._ecovacs)
        # The neutral profile's declared caps are settings-independent; the driver reports
        # the effective set (configured turn rate included) in its own profile view.
        self._profile: ModelProfile = replace(
            model.profile, capabilities=self._capabilities
        )

    def _apply_connection(self, link: RobotLink) -> None:
        info = dict(link.device_info or {})
        model, resolution = resolve_model(
            device_class=link.device_class or info.get("class"),
            model=info.get("model"),
            forced_id=self._forced_profile_id(),
        )
        self._apply_model(model, resolution)
        self._identity = self._build_identity(
            link, resolution, model, simulated=bool(link.simulated)
        )
        self._map_provider = T90MapProvider(link) if model.map_supported else None

    def _require_capability(self, condition: bool, what: str) -> None:
        if not condition:
            raise UnsupportedCommand(f"{self._model.profile.label} does not support {what}")

    def _require_link(self) -> RobotLink:
        if not self._started or self._link is None:
            raise RobotCommandError("Ecovacs robot is not connected")
        return self._link

    async def _send(self, rcp: str, body: Any = None) -> CommandResult:
        """Send one RCP and wrap the reply in the canonical result.

        A link failure is a 502-shaped RobotCommandError; a firmware error code is carried
        in the result (and logged by the hub), never raised.
        """
        link = self._require_link()
        try:
            reply = await link.send(rcp, body)
        except Exception as exc:
            raise RobotCommandError(f"{rcp} failed: {type(exc).__name__}: {exc}") from exc
        return CommandResult(
            rcp=rcp,
            body=body,
            code=reply_code(reply),
            message=reply_message(reply),
            reply=reply if isinstance(reply, dict) else {},
        )


__all__ = ["BRAND_NAME", "EcovacsDriver"]
