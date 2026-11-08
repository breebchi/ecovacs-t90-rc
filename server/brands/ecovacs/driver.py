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

import asyncio
import logging
import math
from dataclasses import replace
from typing import Any, Sequence

from server.config import Settings
from server.robot.automation import (
    AutomationSnapshot,
    CleanTrace,
    MissionReadout,
    RunStats,
)
from server.robot.capabilities import CANONICAL_DRIVE_ACTS, RobotCapabilities
from server.robot.commands import CommandResult, RobotCommandError, UnsupportedCommand
from server.robot.driver import MapProvider, RobotLink
from server.robot.events import EventSource
from server.robot.identity import RobotIdentity
from server.robot.models import ModelProfile, ProfileResolution

from .automation import (
    MAX_TRACE_PAGES,
    TRACE_PAGE_SIZE,
    build_trace,
    can_append,
    parse_plans,
    parse_run_stats,
    parse_schedules,
    parse_timezone,
    parse_trace_page,
    parse_trigger,
)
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
            self._apply_connection(link)
        except (Exception, asyncio.CancelledError):
            # A half-open MQTT session (bad credentials, verification required) must not
            # leak; the hub retries /api/connect on the next user action.
            self._events.detach()
            self._map_provider = None
            try:
                await link.stop()
            except Exception:  # noqa: BLE001 - the original start error is the useful one
                _LOGGER.debug("link teardown after failed start failed", exc_info=True)
            raise
        self._started = True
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

    # -- live state ------------------------------------------------------------------
    async def refresh_state(self) -> None:
        """Read pose + work state through typed commands so both become canonical events.

        The T90 does not push anything after a manual pulse: the RCP is acknowledged at once
        and the robot then drives for several seconds without a `getPos`/`onWorkState`
        publish. Reading the pose through `CustomCommand` is not enough either — that path
        returns the raw reply without notifying the event bus. `send_typed` runs the
        deebot-client command classes, so the reply is published as `PositionsEvent` (pose +
        charger) and `StateEvent`/`StationEvent` exactly like a push would be.

        The pose read is the one the motion tracker cannot do without: if `getPos` fails the
        whole call raises, so the tracker counts a failed refresh instead of "settling" on a
        stale pose. The work-state read is best effort (it only refines the displayed state),
        so a failure of `getWorkState` alone is logged and does not hide a valid pose.
        """
        link = self._require_link()
        pose_reply, state_reply = await asyncio.gather(
            link.send_typed("getPos"),
            link.send_typed("getWorkState"),
            return_exceptions=True,
        )
        if isinstance(pose_reply, BaseException):
            raise RobotCommandError(
                "refresh_state failed (getPos): "
                f"{type(pose_reply).__name__}: {pose_reply}"
            )
        if isinstance(state_reply, BaseException):
            _LOGGER.debug("refresh_state getWorkState failed: %s", state_reply)
        else:
            await self._events.apply_work_state_reply(state_reply)

    # -- read-only automation / mission reads ----------------------------------------
    async def read_automation(self) -> AutomationSnapshot:
        """Read the saved plans and scheduled runs (no state-changing command is sent).

        `getQuickCommand` (plans) and `getSched_V2` (schedules) are the read-only RCPs
        measured on the T90; each is fetched only when its capability is declared.
        `getTimeZone` reports the robot/account timezone (`data.code` is an IANA id) which is
        the zone schedule hour/minute are expressed in. It is best effort: an older firmware
        that rejects it leaves `timezone=None` and the hub falls back to the server timezone.

        Raises `UnsupportedCommand` when the profile declares no automation capability and
        `RobotCommandError` when the link or the firmware refuses a plans/schedules read.
        """
        capabilities = self._capabilities.automation
        if not capabilities.plans and not capabilities.schedules:
            raise UnsupportedCommand(
                f"{self._model.profile.label} does not support reading schedules and plans"
            )
        schedules = ()
        plans = ()
        if capabilities.schedules:
            schedules = parse_schedules(await self._read("getSched_V2", {"type": 1}))
        if capabilities.plans:
            plans = parse_plans(await self._read("getQuickCommand", {"type": "1"}))
        timezone = await self._read_timezone()
        return AutomationSnapshot(plans=plans, schedules=schedules, timezone=timezone)

    async def _read_timezone(self) -> str | None:
        """`getTimeZone` -> IANA zone; optional, so a firmware rejection is not fatal."""
        try:
            reply = await self._read("getTimeZone")
        except RobotCommandError:
            _LOGGER.debug("getTimeZone is not supported by this firmware", exc_info=True)
            return None
        return parse_timezone(reply)

    async def read_mission(self, previous_trace: CleanTrace | None = None) -> MissionReadout:
        """Read the robot-reported run trigger and the cleaned path (view-only).

        The trace is read **incrementally**: page 1 always tells us `clean_id` and
        `totalCount`; when `previous_trace` is the same run (same clean id, growing or
        unchanged total) only the pages after its last point are fetched and appended, so a
        5 s poll of a long trace costs one page instead of ~23. A changed clean id or a
        shrunken total forces a full re-read from point 0.

        `getWorkState` is read *raw* (not through a typed command) so this poll publishes no
        canonical events; the hub caches the snapshot instead.
        """
        if not self._capabilities.automation.trace:
            raise UnsupportedCommand(
                f"{self._model.profile.label} does not support reading the clean trace"
            )
        trigger_reply = await self._read("getWorkState")
        trigger = parse_trigger(trigger_reply)
        stats = await self._read_run_stats()
        trace = await self._read_trace(previous_trace)
        return MissionReadout(trigger=trigger, trace=trace, stats=stats)

    async def _read_run_stats(self) -> RunStats | None:
        """Raw `getStats` (run start/cid/area/time); best effort, read-only `get*` only.

        Needed to adopt the previous run when the gateway starts while the robot is idle: the
        canonical `StatsEvent` the vendor SDK pushes has no run identity, while the raw reply
        still carries `start`/`cid` for the last completed run.
        """
        try:
            reply = await self._read("getStats")
        except RobotCommandError:
            _LOGGER.debug("getStats is not supported by this firmware", exc_info=True)
            return None
        return parse_run_stats(reply)

    async def _read_trace(self, previous: CleanTrace | None) -> CleanTrace:
        """Page `getMapTrace` into one merged `CleanTrace` (see `read_mission`)."""
        first = parse_trace_page(await self._read("getMapTrace", self._trace_body(0)))
        total = int(first["total_count"])
        page_size = int(first["page_size"]) or TRACE_PAGE_SIZE
        if can_append(previous, first):
            if total <= len(previous.points or ()):
                # Nothing new: keep the decoded points, refresh the metadata. (A cached
                # trace from an older build could have more points than its total; trim so
                # `total_count` is always >= len(points).)
                return CleanTrace(
                    mid=first["mid"],
                    clean_id=first["clean_id"],
                    trace_id=first["trace_id"],
                    total_count=total,
                    points=tuple(previous.points[:total]),
                )
            points = list(previous.points)
            start = int(previous.total_count)
            pages: list[dict[str, Any]] = []
            # The robot can grow the trace while we page it: a fetched page may report a
            # larger totalCount than page 1 did. Use the largest total seen so the merged
            # trace never has more points than its reported total.
            while start < total and len(pages) < MAX_TRACE_PAGES:
                page = parse_trace_page(
                    await self._read("getMapTrace", self._trace_body(start))
                )
                pages.append(page)
                total = max(total, int(page["total_count"]))
                start += page_size
            for page in pages:
                points.extend(page["points"])
            return CleanTrace(
                mid=first["mid"],
                clean_id=first["clean_id"],
                trace_id=first["trace_id"],
                total_count=total,
                points=tuple(points),
            )
        pages = []
        start = int(first["trace_start"]) + page_size
        while start < total and len(pages) < MAX_TRACE_PAGES:
            page = parse_trace_page(
                await self._read("getMapTrace", self._trace_body(start))
            )
            pages.append(page)
            total = max(total, int(page["total_count"]))
            start += page_size
        if len(pages) >= MAX_TRACE_PAGES:
            _LOGGER.warning(
                "getMapTrace has %d points; stopped paginating after %d pages",
                total,
                MAX_TRACE_PAGES,
            )
        return build_trace(first, pages, total_count=total)

    @staticmethod
    def _trace_body(start: int) -> dict[str, Any]:
        return {"pointCount": TRACE_PAGE_SIZE, "traceStart": int(start)}

    async def _read(self, rcp: str, body: Any = None) -> dict[str, Any]:
        """Send one read-only RCP and reject a firmware error with `RobotCommandError`."""
        link = self._require_link()
        try:
            reply = await link.send(rcp, body)
        except Exception as exc:
            raise RobotCommandError(
                f"{rcp} failed: {type(exc).__name__}: {exc}"
            ) from exc
        code = reply_code(reply)
        if code not in (0, None):
            raise RobotCommandError(
                f"{rcp}: code {code} {reply_message(reply)}".strip()
            )
        return dict(reply) if isinstance(reply, dict) else {}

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
        self._require_capability(self._capabilities.stop_motion, "stopping motion")
        return await self._send("move", move_payload(self._model, "stop"))

    async def begin_turn(self, direction: str, *, degrees: float, heading: int | None = None) -> CommandResult:
        if not math.isfinite(degrees) or not 0 < degrees <= self._capabilities.motion.turn_max_degrees:
            raise ValueError("turn angle must be finite and within the declared limit")
        self._require_capability(self._capabilities.motion.turn_style != "none", "angle turns")
        # turn_act validates the direction and answers in canonical spelling.
        act = turn_act(direction)
        self._require_capability(
            act in self._model.drive_acts and self._capabilities.supports_drive(act),
            f"turning {direction}",
        )
        payload = move_payload(self._model, act, heading)
        if self._capabilities.motion.turn_style == "instant":
            payload["a"] = degrees
        return await self._send("move", payload)

    async def end_turn(self) -> CommandResult:
        if self._capabilities.motion.turn_style == "instant":
            return CommandResult(rcp="", message="exact-angle turns need no end command")
        return await self.stop_motion()

    # -- navigation ------------------------------------------------------------------
    async def go_home(self) -> CommandResult:
        self._require_capability(
            self._capabilities.station.available and self._model.station_supported,
            "returning to the charging station",
        )
        return await self._send("charge", {"act": "go"})

    async def clean_at_point(self, x: int, y: int) -> CommandResult:
        self._require_capability(
            self._capabilities.point_cleaning,
            "cleaning at a map point",
        )
        body = {"act": "start", "content": {"type": "mapPoint", "value": f"{x},{y}"}}
        return await self._send("clean_V2", body)

    async def navigate_to_point(self, x: int, y: int) -> CommandResult:
        raise UnsupportedCommand("this Ecovacs profile cannot navigate without cleaning")

    # -- cleaning --------------------------------------------------------------------
    async def clean_rooms(self, rooms: Sequence[str], count: int = 1) -> CommandResult:
        self._require_capability(
            self._capabilities.supports_clean_type("rooms"), "cleaning selected rooms"
        )
        if not rooms or any(not isinstance(room, str) or not room or any(char in room for char in ",;") for room in rooms):
            raise ValueError("room IDs must be non-empty strings without wire delimiters")
        if isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= self._capabilities.cleaning.room_count_max:
            raise ValueError("room count exceeds the declared limit")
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
        """Operator-selected model id from ROBOT_PROFILE or explicitly injected settings."""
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
        code = reply_code(reply)
        acknowledgement = "unknown" if code is None else "accepted" if code == 0 else "rejected"
        return CommandResult(
            rcp=rcp,
            body=body,
            acknowledgement=acknowledgement,
            code=code,
            message=reply_message(reply),
            reply=reply if isinstance(reply, dict) else {},
        )


__all__ = ["BRAND_NAME", "EcovacsDriver"]
