# Adding a brand — or the next generation of one

There are two ways to extend this gateway:

1. **A new brand** — a package under `server/brands/<name>/` implementing the
   `RobotDriver` / `BrandPlugin` contracts, plus one registration line.
2. **A new robot generation inside an existing brand** — a model profile in that brand's
   catalogue. Usually no driver change; only a genuinely different wire protocol needs a
   brand-internal implementation choice.

A brand is a **family**: Ecovacs alone ships several generations whose move vocabulary, map
support or payload shape differ. The core never learns any of that. Read
[`docs/architecture.md`](architecture.md), especially
[§10 "One brand, many robot generations"](architecture.md#10-one-brand-many-robot-generations),
once before starting; this guide is the practical walkthrough.

You do **not** edit `server/hub.py`, `server/main.py`, `server/map_service.py`,
`server/activity.py` or the browser to add a brand or a generation. If you find yourself
adding an `if brand == ...` or `if model == ...` branch outside the brand package, stop:
the seam is wrong or a capability/model field is missing (the latter is a Lead-owned contract
change).

---

## 1. The extension levels

| What you are adding | Where it lives | Core changes |
|---|---|---|
| A new brand | new `server/brands/<name>/` package + `register_builtin_brands()` entry | none |
| A generation that speaks the **same protocol**, different dialect/features (pattern A) | one `ModelProfile` in that brand's `ModelCatalog` + the brand's dialect entry | none |
| A generation/product line with a **different wire protocol** (pattern B) | brand-internal link/driver implementation selected after model resolution | none — the hub still sees one `RobotDriver` |
| A new capability or canonical vocabulary term | `server/robot/` contracts | Lead-owned contract change |

The brand-neutral `ModelProfile` is what the API, docs and UI see. The vendor *dialect* — wire
act spellings, required fields, timings, payload shapes — stays inside the brand package.

---

## 2. Package layout

```text
server/brands/<name>/
  __init__.py       # exports <Name>Brand; imported by server/brands/__init__.py
  plugin.py         # BrandPlugin: name, display_name, supports_simulation,
                    #   known_models() -> tuple[ModelProfile, ...], create_driver(settings)
  driver.py         # RobotDriver implementation: resolves the model, translates commands,
                    #   builds the effective capabilities, reports identity
  models.py         # the brand family: ModelCatalog/ModelProfile entries + the vendor-private
                    #   dialect objects (Ecovacs: EcovacsModel) and their capabilities()
  config.py         # brand-local settings (credentials, aliases for ROBOT_PROFILE/ROBOT_DEVICE)
  link.py           # RobotLink implementation(s): the real request/event channel(s)
  simulated.py      # optional: RobotLink fake so --simulate exercises the same driver
  events.py         # EventSource: native events -> server.robot.events dataclasses
  map_provider.py   # optional: MapProvider (fetch + decode the floorplan)
  ...               # decoder, payload builders, auth helpers - all brand-local
```

A brand package may import `server.robot`, `server.config`, `server.env`,
`server.activity` and any vendor SDK. It must not be imported by the core; the only importer
is `server/brands/__init__.py` (and tests).

Ecovacs is the worked example for both patterns: `models.py` (the `EcovacsModel` catalogue),
`driver.py` (one driver that resolves the generation and delegates the dialect),
`link.py`/`simulated.py` (protocol implementations), `events.py`, `map_provider.py`,
`plugin.py`.

---

## 3. The model-family contracts

All three types are in `server/robot/models.py` and are Lead-owned.

### DeviceMatch

```python
@dataclass(frozen=True)
class DeviceMatch:
    device_classes: frozenset[str] = frozenset()   # exact, case-insensitive
    model_patterns: tuple[str, ...] = ()           # case-insensitive substrings of the model string
```

* `device_classes` are exact class ids the vendor/library reports (Ecovacs `twunby`).
* `model_patterns` are substrings of the marketing/model string — what a family shares when
  the class id alone is not specific enough (e.g. `"t90"`).
* Either side may be empty. **An empty matcher never matches**: it cannot accidentally capture
  a robot. A profile that should only be reachable by forcing its id declares an empty
  `DeviceMatch` (Ecovacs `legacy` does exactly that).
* A match on either the class **or** the model pattern is enough.

### ModelProfile

```python
@dataclass(frozen=True)
class ModelProfile:
    id: str                       # catalogue key; the value ROBOT_PROFILE accepts
    label: str = ""               # human label (defaults to id)
    match: DeviceMatch = DeviceMatch()
    capabilities: RobotCapabilities | None = None   # declared, settings-independent
    protocol: str = ""            # free-form family label, e.g. "ecovacs-ngiot-v2"
    verified: bool = True         # measured on real hardware?
    note: str = ""                # source and uncertainty
```

`capabilities` is *declared* metadata for `GET /api/brands` and may be `None` when a brand
only knows the effective set after connecting (for Ecovacs it is filled with a default-settings
snapshot so the catalogue is never empty; the connected driver reports the effective set).
`protocol` labels the wire family: two profiles may share a protocol and differ in dialect,
or one brand may have profiles with entirely different implementations (pattern B).
`verified` is the honesty flag — see section 3.

### ModelCatalog and resolution

```python
catalog = ModelCatalog([profile_a, profile_b, fallback], default=fallback, name="acme")

resolution = catalog.resolve(
    device_class="twunby",          # discovered class (or None)
    model="SHAKESPEARE_AM_BLK",     # discovered model string (or None)
    forced_id="",                   # ROBOT_PROFILE / brand alias; wins when non-empty
)
```

Resolution order — **forced → first match → default**:

1. a non-empty `forced_id` is looked up and returned as `ProfileResolution(forced=True)`;
   an unknown id raises `ValueError` listing the known ids;
2. otherwise the first profile (in catalogue insertion order) whose `DeviceMatch` matches is
   returned as `matched=True`;
3. otherwise the catalogue's explicit `default` is returned as borrowed:
   `matched=False, forced=False`, i.e. `resolution.borrowed` is true and
   `resolution.supported` is false.

**Ordering is matching order.** Put specific generations first and the broad fallback last.
The fallback must be an explicit `default` (it is not identified by an empty matcher).

The resolution (`ProfileResolution`) has `.profile`, `.matched`, `.forced`,
`.supported` (matched or forced) and `.borrowed` (neither). A brand's driver turns
`resolution.supported` into `RobotIdentity.profile_supported`. A borrowed profile means the
capabilities may be wrong; the API/UI must say so, not pretend a match.

### BrandPlugin.known_models() and /api/brands

`known_models()` returns the catalogue in matching order. The registry's
`describe_brands()` renders it:

```json
{"brands": [{"name": "acme", "display_name": "Acme", "supports_simulation": true,
             "models": [{"id": "...", "label": "...", "protocol": "...", "verified": true,
                         "note": "...", "match": {"device_classes": [...], "model_patterns": [...]},
                         "capabilities": {...} | null}]}]}
```

`GET /api/brands` is read-only and connection-free. The full field contract is in
[`docs/architecture.md`](architecture.md#5-state-and-api-surface).

---

## 4. Settings and the plugin

Two settings objects exist:

* `server.config.Settings` — gateway policy every brand shares (`brand`, `profile`,
  `device`, `simulate`, `watchdog_s`, `min_move_interval_s`, `pulse_gap_s`,
  `map_cache_dir`). `ROBOT_BRAND` selects the plugin, `ROBOT_PROFILE` forces a model id,
  `ROBOT_DEVICE` selects one physical robot. The legacy `ECOVACS_*` names remain aliases.
* Your brand settings — credentials, region, device matching rules, force-class fallbacks.
  Keep them in `server/brands/<name>/config.py` and read them in `create_driver()` (or in the
  link/driver that needs them). They never leak into the core.

Alias precedence is uniform across the repository: the brand-neutral `ROBOT_*` name wins
when both spellings are set, and the historical brand name keeps working when it is the only
one present (Ecovacs: `ROBOT_PROFILE` > `ECOVACS_PROFILE`, `ROBOT_DEVICE` > `ECOVACS_DEVICE`).
Document your own brand's aliases the same way: generic names are a convenience, the brand name
must keep working for existing users.

`BrandPlugin` is a factory only — it must not connect, log in or do network I/O in
`create_driver()` or `known_models()`. Catalogue data is static.

```python
# server/brands/acme/plugin.py
from server.config import Settings
from server.robot.driver import RobotDriver
from server.robot.models import ModelProfile

from .driver import BRAND_NAME, AcmeDriver
from .models import PROFILE_CATALOG


class AcmeBrand:
    name = BRAND_NAME               # "acme": the value of ROBOT_BRAND
    display_name = "Acme"
    supports_simulation = True      # registry refuses ROBOT_SIMULATE=1 otherwise

    def known_models(self) -> tuple[ModelProfile, ...]:
        return PROFILE_CATALOG.known()

    def create_driver(self, settings: Settings) -> RobotDriver:
        return AcmeDriver(settings)  # build, do not connect
```

Register it once:

```python
# server/brands/__init__.py
from server.robot.registry import BrandRegistry, DEFAULT_REGISTRY

from .acme import AcmeBrand
from .ecovacs import EcovacsBrand

_ACME = AcmeBrand()
_ECOVACS = EcovacsBrand()


def register_builtin_brands(registry: BrandRegistry | None = None) -> BrandRegistry:
    target = DEFAULT_REGISTRY if registry is None else registry
    target.register(_ECOVACS)
    target.register(_ACME)
    return target
```

Rules: the plugin `name` must be non-empty (the registry lower-cases and trims it); registering
a different plugin under an existing name raises `ValueError`; registration is idempotent for
the same object. `main.py` calls `register_builtin_brands()` at import time before any driver
is created, which is also what makes `GET /api/brands` work without a connection.

---

## 5. Pattern A — same protocol, new generation or dialect

This is the common case and the Ecovacs worked example. The transport, link, event adapter and
map provider do not change; only the **data** does. In `server/brands/<name>/models.py` you
keep two things per generation:

* a brand-neutral `ModelProfile` (id, label, matching rules, protocol label, verified, note,
  declared capabilities) — what the core, `/api/brands` and the UI see;
* a brand-private **dialect object** (Ecovacs: `EcovacsModel`) that owns the wire spellings and
  feature flags the driver needs.

```python
# server/brands/ecovacs/models.py (trimmed; the real file is the reference)
def _declare(model: EcovacsModel) -> EcovacsModel:
    """Attach the default-settings capability snapshot for /api/brands."""
    return replace(
        model,
        profile=replace(model.profile, capabilities=model.capabilities(EcovacsSettings())),
    )


T90_MODEL = _declare(
    EcovacsModel(
        profile=ModelProfile(
            id="t90",
            label="Ecovacs T90 (measured)",
            match=DeviceMatch(
                device_classes=frozenset({"twunby"}),
                model_patterns=("t90",),
            ),
            protocol="ecovacs-ngiot-v2",
            verified=True,          # measured on a DEEBOT T90 PRO OMNI, fw 1.103.0
            note="Measured on a DEEBOT T90 PRO OMNI (fw 1.103.0).",
        ),
        drive_acts={act: act for act in CANONICAL_DRIVE_ACTS},
        turn_acts=frozenset({"turnLeft", "turnRight", "turnAround"}),
        turn_needs_angle=True,          # T90 turns require the 'a' filler field
        work_modes={mode: mode for mode in CANONICAL_WORK_MODES},
        clean_types=frozenset({"auto", "spot", "rooms"}),
        motion_style="pulse", pulse_gap_s=5.5, min_interval_s=0.25,
        turn_style="hold", turn_rate_default_deg_s=51.4,
        turn_steps_deg=(15.0, 30.0, 45.0, 90.0, 180.0),
        room_count_max=5, map_supported=True, map_units="mm", map_rooms=True,
        station_supported=True, stop_clean_supported=True, raw_supported=True,
    )
)

MODELS: Mapping[str, EcovacsModel] = {
    T90_MODEL.id: T90_MODEL,
    LEGACY_MODEL.id: LEGACY_MODEL,
}
DEFAULT_MODEL = T90_MODEL                       # documented borrowed fallback
PROFILE_CATALOG = ModelCatalog(
    [model.profile for model in MODELS.values()],
    default=DEFAULT_MODEL.profile,
    name="ecovacs",
)
```

Adding the next generation that speaks the same protocol is then **one entry**:

```python
# 1) the dialect + neutral profile for the new generation
T80_MODEL = _declare(
    EcovacsModel(
        profile=ModelProfile(
            id="t80",
            label="Ecovacs T80 (inferred)",       # do not write "measured" without measuring
            match=DeviceMatch(
                device_classes=frozenset({"t80class"}),
                model_patterns=("t80",),          # substring of the marketing/model string
            ),
            protocol="ecovacs-ngiot-v2",          # same wire family as the T90
            verified=False,                       # inferred, not measured on hardware
            note="Act names inferred from docs/protocol.md; UNVERIFIED on hardware.",
        ),
        drive_acts={act: act for act in CANONICAL_DRIVE_ACTS},
        turn_acts=frozenset({"turnLeft", "turnRight"}),
        turn_needs_angle=False,
        work_modes={mode: mode for mode in CANONICAL_WORK_MODES},
        clean_types=frozenset({"auto", "spot", "rooms"}),
    )
)

# 2) one catalogue entry; order = matching priority (specific generations first)
MODELS: Mapping[str, EcovacsModel] = {
    T90_MODEL.id: T90_MODEL,
    T80_MODEL.id: T80_MODEL,
    LEGACY_MODEL.id: LEGACY_MODEL,
}
```

That is the whole change: `PROFILE_CATALOG` and `known_models()` derive from `MODELS`, the
driver resolves the new `EcovacsModel` through `resolve_model()`, the hub validates the
generation's `capabilities()`, and `GET /api/brands` / `state.device.profile*` list it. No
hub, API, UI or test-double change (add the brand's own tests, section 13).

What may differ per generation (all of these are data):

| Field | Effect |
|---|---|
| `drive_acts` / `turn_acts` / `turn_needs_angle` | wire act spellings and required payload fields (T90: identity map + `a` filler; legacy: `SpinLeft`/`SpinRight`/`trunAround`, no filler) |
| `work_modes` | canonical work mode → `setWorkMode` value |
| `clean_types` / `room_count_max` | which cleaning entry points exist; hub/UI validation follows |
| `motion_style` / `pulse_gap_s` / `min_interval_s` | pulse vs continuous motion and repeat spacing |
| `turn_style` / `turn_rate_default_deg_s` / `turn_steps_deg` / hold limits | how an angle request becomes a hold, and the UI's angle options |
| `map_supported` / `map_units` / `map_rooms` | no floorplan (no map service; UI says so) and coordinate semantics |
| `station_supported` / `stop_clean_supported` / `raw_supported` | return-to-station, clean-stop command (fallback `go_home`) and `/api/raw` |

Two rules keep the family honest:

1. **Never claim `verified=True` without measuring that hardware.** Set it false and write
   the inference into `note`; the API/UI label it. Ecovacs `LEGACY_MODEL` exists exactly for
   this: unverified, distinct `protocol` label, and an empty `DeviceMatch` so it can never
   auto-capture a robot — it is reachable only with `ROBOT_PROFILE=legacy`.
2. **Do not add a device class mapping by guess.** An unknown class should fall back to
   `DEFAULT_MODEL` and be reported `borrowed` (`profile_supported=false`), not be claimed
   as a match. Measure first, then map the class/model pattern.

---

## 6. Pattern B — a different protocol in the same brand

Sometimes the generation is not a dialect variant: the robot speaks a different transport (local
socket/HTTP instead of the vendor cloud, or a new cloud stack). The contracts do not change —
the hub still receives one `RobotDriver` — but the brand selects a different *implementation*
after discovery.

Two viable shapes, both keep the protocol inside the package:

**B1 — one driver facade, protocol chosen after discovery.** The facade resolves the
`ModelProfile` first (through a discovery-capable link, or a forced `ROBOT_PROFILE`), then
builds the link and delegates the dialect:

```python
class AcmeDriver:                       # implements RobotDriver
    async def start(self) -> None:
        link = self._discovery_link()   # must be enough to learn class/model
        await link.start()
        model, resolution = resolve_model(
            device_class=link.device_class,
            model=link.device_info.get("model"),
            forced_id=self._forced_profile_id(),
        )
        self._impl = self._implementation_for(model)   # brand-internal, e.g. cloud vs local
        self._capabilities = model.capabilities(self._settings)
        self._identity = self._build_identity(model, resolution, link)
        self._events = self._impl.events

    async def move(self, act: str, *, heading: int | None = None) -> CommandResult:
        return await self._impl.move(act, heading=heading)   # same result contract
```

**B2 — separate internal classes, one RobotDriver facade chosen by the plugin.** The plugin's
`create_driver()` returns a facade; the facade owns one small implementation object per
protocol, selected by profile id/protocol label after resolution. If discovery itself needs a
protocol-specific link, require a forced `ROBOT_PROFILE` (documented) or start with a small
discovery channel — do not guess.

In both shapes the invariants are the same as pattern A: canonical `CommandResult` (with the
wire `rcp`/`body`), canonical events via `EventSource`, `RobotCapabilities` from the
resolved model, `RobotIdentity.profile*` fields, and an optional `MapProvider`. A brand with
two genuinely different implementations should keep them in separate modules
(`link_cloud.py`, `link_local.py`, …) so the facade stays readable.

Tests treat both patterns the same: inject a fake `RobotLink` for each implementation and
assert payloads against the resolved model.

---

## 7. Implementing `RobotDriver`

`RobotDriver` is the whole of what `RobotHub` knows about your robot. The properties:

| Member | Must return | Notes |
|---|---|---|
| `identity` | `RobotIdentity` | authoritative after `start()`; provisional before. Set the `profile`/`profile_label`/`protocol`/`profile_verified`/`profile_supported` fields from the resolution |
| `capabilities` | `RobotCapabilities` | effective set for the **resolved generation**, built after discovery |
| `events` | object implementing `EventSource` | usable **before** `start()`; the hub subscribes first |
| `map_provider` | `MapProvider` or `None` | `None` when the resolved model has no floorplan (or not connected yet) |
| `start()` / `stop()` | `None` | `start()` resolves the model and must not send motion commands; `stop()` is best effort and idempotent |

The commands, one by one:

| Method | Arguments | What the driver must do | Capability it must gate on |
|---|---|---|---|
| `move` | `act`: canonical act; keyword `heading`: current heading in degrees | send one bounded drive command for the **resolved model's dialect**; return its `CommandResult` | `capabilities.motion.acts` (and the model's `drive_acts`) |
| `stop_motion` | — | stop immediately; **valid even when idle** | none (stopping is never optional) |
| `begin_turn` | `direction`: `"left"`/`"right"`; keyword `heading` | hold-turn model: send the bare turn and return; exact-angle model: send the whole turn and return immediately | turn acts |
| `end_turn` | — | finish a held turn; safe no-op for exact-angle models | turn acts |
| `go_home` | — | send the return-to-station command | `capabilities.station.available` |
| `go_to_point` | `x`, `y` in map units | send the "clean/drive to this point" command | `map.available` + `clean_types` contains `"spot"` |
| `clean_rooms` | `rooms`: sequence of ids, `count`: repeats per room | send the multi-room clean in the model's format | `clean_types` contains `"rooms"`; the hub checks `room_count_max` first |
| `start_clean` | — | start a whole-floor automatic clean | `clean_types` contains `"auto"` |
| `stop_cleaning` | — | stop a clean (and normally return); a model without a clean-stop command may fall back to `go_home()` | clean types present, else the model's fallback |
| `set_work_mode` | `mode`: canonical work mode | select the mode using the model's wire value | `cleaning.work_modes` |
| `send_raw` | `rcp`, `body` | brand-native escape hatch for `/api/raw` | `capabilities.raw_commands` |

Every command returns a `CommandResult` — never a raw SDK object:

```python
from server.robot import CommandResult, RobotCommandError, UnsupportedCommand

async def _send(self, rcp: str, body: Any = None) -> CommandResult:
    link = self._require_link()                 # raises RobotCommandError if not started
    try:
        reply = await link.send(rcp, body)      # link = brand-owned RobotLink
    except Exception as exc:
        # The link failed before the robot answered -> HTTP 502, WS error frame.
        raise RobotCommandError(f"{rcp} failed: {type(exc).__name__}: {exc}") from exc
    return CommandResult(
        rcp=rcp,                                # the wire command name
        body=body,                              # the wire body, kept for the command log
        code=_firmware_code(reply),             # 0/None = ok; your brand decodes this
        message=_firmware_message(reply),
        reply=reply if isinstance(reply, dict) else {},
    )
```

Three failures, kept distinct:

* **non-zero firmware code** — return a `CommandResult` with that code; do not raise. The hub
  logs it, sets `state.error` and the robot stays usable.
* **the model does not implement the action** — raise `UnsupportedCommand` (a `ValueError`);
  the hub checks capabilities first, so this is belt and braces.
* **the link failed before any answer** — raise `RobotCommandError` (a `RuntimeError`); the
  HTTP command routes answer **502** and the WS error frame carries the message.

Lifecycle rules:

* `events` must be usable before `start()`; create the `EventSource` in `__init__` and call
  your adapter's `attach(link)` before `link.start()`.
* `identity`/`capabilities`/`map_provider` are authoritative after start; resolve the
  model there, keep a documented provisional one before.
* `start()` must not send motion commands (connecting may issue read-only state queries; the
  startup-is-read-only test pins it).
* `stop()` must be safe twice and after a failed `start()`.
* The driver's `profile` property (if you expose one) should carry the effective capabilities;
  the brand-neutral profile in `/api/brands` is the declared catalogue entry.

---

## 8. Capabilities: declared vs effective

Two capability sets exist and must not be confused:

* **declared** — `ModelProfile.capabilities`: settings-independent metadata, shown by
  `GET /api/brands`. Ecovacs fills it by calling the model's `capabilities()` with a default
  `EcovacsSettings()` (`_declare`), so the catalogue is never null.
* **effective** — `driver.capabilities` after the model is resolved: built from the resolved
  generation *plus* runtime settings (for Ecovacs, the configured
  `ECOVACS_TURN_RATE_DEG_S`). The hub validates against this, `state.capabilities` publishes
  it, and the UI renders controls from it. For the connected robot this is authoritative; a
  declared profile is documentation.

Build the effective set from the model, not from the device class:

```python
from server.robot import (
    CleaningCapabilities, MapCapabilities, MotionCapabilities,
    RobotCapabilities, StationCapabilities,
)

def capabilities(self, settings: AcmeSettings | None = None) -> RobotCapabilities:
    rate = settings.turn_rate_deg_s if settings else self.turn_rate_default_deg_s
    return RobotCapabilities(
        motion=MotionCapabilities(
            acts=frozenset(self.drive_acts),
            style=self.motion_style,                 # "pulse" | "continuous"
            pulse_gap_s=self.pulse_gap_s,
            min_interval_s=self.min_interval_s,
            turn_style=self.turn_style,             # "hold" | "instant" | "none"
            turn_rate_deg_s=rate,                   # required for "hold"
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
            units=self.map_units,
            rooms=self.map_rooms,
        ),
        raw_commands=self.raw_supported,
    )
```

What each field buys (unchanged from the first refactor):

| Capability | Hub effect | UI effect |
|---|---|---|
| `motion.acts` | `drive(act)` raises `ValueError` (HTTP 400 / WS error) | pad buttons disabled, keyboard shortcuts ignored |
| `motion.style` / `pulse_gap_s` | pulse loop uses `effective_pulse_gap_s` | `pulse_gap_ms` shown if the page has a slot for it |
| `motion.turn.style` | hold: hub waits `turn_hold_s(degrees)` then calls `end_turn`; instant: no wait/no end call; none: `turn_hold_s` raises | turn buttons + A/D disabled; angle label shows a dash |
| `motion.turn.steps_deg` | — | `#turn-step` options rebuilt, default 45 |
| `cleaning.work_modes` | `set_mode(mode)` raises `ValueError` (400) | mode picker rebuilt from the list |
| `cleaning.clean_types` | `start_clean` / `goto` / `clean_rooms` validate | Start auto clean / Go to point / room controls and map Point/Room modes gated |
| `cleaning.room_count_max` | `clean_rooms(count)` range check | `#rooms-count` max + warning text |
| `station.available` | `return_to_station()` raises if false | Return to station disabled with a title |
| `map.available` / `rooms` / `units` | no `MapService` when unavailable; room polygons gated | map panel says "no floorplan"; mode buttons/reload/confirm disabled |
| `raw_commands` | `send()` raises `ValueError` (400) | raw RCP box disabled |

Per-generation differences are expected and honest: Ecovacs `LEGACY_MODEL` declares
`clean_types={"auto"}`, no map, `room_count_max=1`, and no clean-stop command (panic stop
falls back to `go_home`), so the UI offers less for that generation without a single brand
name check. The dataclasses validate themselves — unknown canonical names, negative timings and
bad units raise `ValueError` at construction; capability shape is a Lead-owned contract.

---

## 9. The event adapter and `EventSource`

The hub subscribes to the canonical dataclasses in `server.robot.events`. Your adapter maps
native events (SDK objects) to them; the core never sees the SDK. The event mapping is the
**same for every generation** of a brand that shares a protocol; a pattern-B implementation
brings its own adapter.

| Canonical event | Fields | Meaning / gotcha |
|---|---|---|
| `BatteryEvent` | `battery` | percent, or `None` |
| `StateEvent` | `state` | use `server.activity.robot_state_name()`: idle/cleaning/returning/docked/paused/error/unknown |
| `PositionsEvent` | `positions: tuple[Position, ...]` | `Position(kind=ROBOT_KIND or CHARGER_KIND, x, y, a)` in map units; keep robot and station separate |
| `MapInfoEvent` | `mid, name, angle_deg` | the floorplan in use; invalidates the map cache when the mid changes |
| `RoomsEvent` | `rooms: tuple[int, ...]` | numeric room ids |
| `WorkModeEvent` | `mode` | canonical work-mode name, not the vendor enum |
| `StationStateEvent` | `state` | `server.activity.station_state_name()`: idle/emptying_dustbin/washing_mop/drying_mop/unknown |
| `StatsEvent` | `area, time_s, type` | normalize time to **seconds**; never fabricate values |
| `ErrorEvent` | `code, description` | the last reported error; later events overwrite it |
| `AvailabilityEvent` | `available` | robot reachable; drives the "robot unreachable" badge |

`EventSource` is one method:

```python
def on(self, event_type: type[RobotEvent],
       callback: Callable[[Any], Awaitable[None]]) -> Callable[[], None]:
    """Subscribe; return an unsubscribe function. Safe to call before start()."""
```

Requirements the hub and tests rely on:

* **subscribed before start.** The hub calls `driver.events.on(...)` for every canonical
  type, then `driver.start()`. Accept subscriptions before the native link exists (buffer,
  attach in `start()`), and make the link buffer/replay what it received while connecting.
* **unsubscribe is safe twice** and from inside a callback.
* **a subscriber that raises must not stop the stream**; log and continue.
* **normalize names at the boundary** (`robot_state_name()` / `station_state_name()`) and
  never pass an IntEnum value through.

```python
class AcmeEvents:
    def __init__(self) -> None:
        self._handlers: dict[type[RobotEvent], list] = {}

    def attach(self, link: RobotLink) -> None:
        """Call BEFORE link.start()."""
        link.on(NativeBatteryEvent, self._on_battery)
        link.on(NativeStateEvent, self._on_state)
        # ... one native handler per event family

    def on(self, event_type, callback):
        handlers = self._handlers.setdefault(event_type, [])
        handlers.append(callback)

        def unsubscribe() -> None:
            try:
                handlers.remove(callback)
            except ValueError:
                pass

        return unsubscribe

    async def _publish(self, event: RobotEvent) -> None:
        for callback in tuple(self._handlers.get(type(event), ())):
            try:
                await callback(event)
            except Exception:      # never break the robot stream
                log.warning("subscriber failed for %s", type(event).__name__, exc_info=True)

    async def _on_battery(self, native) -> None:
        await self._publish(BatteryEvent(battery=getattr(native, "battery", None)))
```

---

## 10. `MapProvider` (optional)

Implement it when the generation has a floorplan (`map_supported=True`). Two methods:

```python
class MapProvider(Protocol):
    async def active_map(self) -> MapDescriptor | None: ...
    async def load_scene(self, descriptor: MapDescriptor) -> Mapping[str, Any]: ...
```

* `active_map()` returns `None` when there is no floorplan yet (normal state, not an error);
  raise on a real link failure. `MapDescriptor.revision` is opaque brand data (T90: mid +
  backupId + mts); the generic service compares it for equality and uses it as the cache key.
  It must be JSON-serializable and deterministic.
* `load_scene(descriptor)` fetches and decodes the geometry, returning at least
  `{"units", "bounds", "layers", "rooms"}`; `payload` is optional brand diagnostics. The
  generic `MapService` adds `mid/name/angle_deg/revision/source/counts`, caches under
  `ROBOT_MAP_CACHE_DIR` and serves `GET /api/map`. Full scene schema:
  [`docs/architecture.md`](architecture.md#8-map-flow) and
  [`docs/map-format.md`](map-format.md).
* Coordinates are in the declared `units`; do not scale silently.
* Expose the provider from the driver only for models with `map_supported`; otherwise return
  `None` and the hub publishes "this robot has no floorplan".

---

## 11. Register the brand

1. Import the plugin in `server/brands/__init__.py` and add it to
   `register_builtin_brands()` (see section 4).
2. Add SDK dependencies to `requirements.txt`. The brand package is imported by
   `server/brands/__init__.py` at startup, so its dependencies are gateway dependencies.
3. Update the README repo layout and any brand-specific setup section.
4. Add the brand's model catalogue to the docs/tests (see section 13).

Tests do not need the built-in registration: construct a `BrandRegistry`, register a
`FakeBrandPlugin`, and inject a `FakeDriver` into `RobotHub(settings, driver)`. Model
catalogues can be tested directly (`ModelCatalog`, `DeviceMatch`, `resolve_model`) with no
driver at all.

---

## 12. Select and run

```bash
# run a brand/model without touching a config file
ROBOT_BRAND=acme ROBOT_PROFILE=acme-v2 ROBOT_DEVICE=kitchen ROBOT_SIMULATE=1 ./start.sh --simulate

# what can this gateway drive, and is it measured?
curl -s http://127.0.0.1:8766/api/brands | python3 -m json.tool
curl -s http://127.0.0.1:8766/api/state  | python3 -m json.tool   # device.profile*
```

* `ROBOT_BRAND` selects the plugin name (default: `ecovacs`). Unknown names raise
  `UnknownBrandError` listing what is registered.
* `ROBOT_PROFILE` forces a model id from that brand's catalogue. Unknown ids raise a
  `ValueError` listing the known ids (surfaced when connecting). The brand may keep its
  historical alias (Ecovacs: `ECOVACS_PROFILE`).
* `ROBOT_DEVICE` selects one physical robot; matching is brand-specific (Ecovacs: did or name
  fragment; its historical alias is `ECOVACS_DEVICE`).
* `ROBOT_SIMULATE=1` requires `plugin.supports_simulation == True`; the registry refuses a
  silent real connection.
* The gateway-wide settings keep their legacy `ECOVACS_*` names as fallbacks
  (`ROBOT_SIMULATE` wins over `ECOVACS_SIMULATE`); brand-specific variables are yours to
  define in your brand's `config.py`.
* `main.py` resolves the brand lazily on the first connect (or at startup with
  `ROBOT_AUTOCONNECT=1`); `GET /api/brands` works without connecting and the UI still boots
  if the brand fails to connect.

---

## 13. Tests checklist

What a reviewer expects a brand/model PR to contain (the Ecovacs tests are the worked example):

1. **Contract conformance** — every `RobotDriver` member; `EventSource.on()`; both
   `MapProvider` methods when present. `tests/support.py` has the fakes;
   `tests/test_robot_contracts.py` checks protocol members and payload shapes.
2. **Catalogue conformance** — each advertised profile has a non-empty id, a protocol label, a
   match or is the explicit default/forced-only; `known_models()` order is the matching order;
   unknown forced ids raise and list the known ids.
3. **Resolution semantics** — device-class match, model-pattern match, forced id wins over a
   match, unknown class borrows the default with `supported=False`, an empty `DeviceMatch`
   never auto-selects.
4. **Wire payloads per generation** — with a recording `RobotLink` / fake SDK, assert the
   exact RCP + body for each canonical command for each dialect (act spellings, turn filler,
   work-mode values, clean payloads).
5. **Unsupported capabilities** — a generation missing an act / clean type / station / raw
   command raises `UnsupportedCommand` and the HTTP route answers the documented status.
6. **Event translation** — native event doubles → canonical dataclasses (normalized names,
   robot/station positions separated, stats time unit).
7. **Identity/state** — `state.device` carries `profile/profile_label/protocol/
   profile_verified/profile_supported` for a matched, a forced and a borrowed resolution.
8. **API** — `GET /api/brands` returns the catalogues without a connection; `/api/state`
   keeps its old keys; the disconnected answer stays
   `{connected: false, device: {}, log: []}`.
9. **Hub behaviour over the fake driver** — pulses/hold-turn/watchdog/stop/panic and
   goto/rooms/mode validation, no network.

Commands:

```bash
.venv/bin/python -m unittest discover -s tests -p "test_*.py"
ROBOT_SIMULATE=1 ROBOT_AUTOCONNECT=1 .venv/bin/python -m uvicorn server.main:app --port 8794
curl -s http://127.0.0.1:8794/api/brands | .venv/bin/python -m json.tool
curl -s http://127.0.0.1:8794/api/state  | .venv/bin/python -m json.tool
.venv/bin/python tests/smoke_test.py http://127.0.0.1:8794
node --check web/app.js
```

**Honesty rule:** do not assert unmeasured hardware behaviour as fact. Mark inferred profiles
`verified=False` with a `note`, label them UNVERIFIED in docs, and only add tests for what
the simulator/fake actually pins.

---

## 14. Walkthrough: add the next generation (Ecovacs pattern A)

Concrete steps for a new Ecovacs generation that speaks the same ngiot protocol. The same shape
applies to any brand using pattern A; swap the file names.

**Step 1 — measure, do not guess.** Use the probe against the robot (or the owner's capture):

```bash
.venv/bin/python tools/probe.py devices                 # class, model, profile support
.venv/bin/python tools/probe.py dump                    # live battery/pose/map/rooms
.venv/bin/python tools/probe.py step forward --yes      # pulse vs continuous, distance
.venv/bin/python tools/probe.py step turnLeft --yes     # act spelling, filler field, rate
.venv/bin/python tools/probe.py mapdump --pose          # map support / schema
```

Write the results into [`docs/findings.md`](findings.md) and, if the payloads differ,
[`docs/protocol.md`](protocol.md). If you did not measure it, the profile is
`verified=False` — no exceptions.

**Step 2 — choose the pattern.** Same transport/commands with different spellings or feature
subsets → pattern A (a `ModelProfile` + `EcovacsModel` in `models.py`). Different
transport/protocol → pattern B (section 6); the catalogue entry still describes the model, but
the driver selects a different brand-internal implementation.

**Step 3 — add the profile and dialect in `server/brands/ecovacs/models.py`.**

```python
# after T90_MODEL, before LEGACY_MODEL (specific generations first)
T80_MODEL = _declare(
    EcovacsModel(
        profile=ModelProfile(
            id="t80",
            label="Ecovacs T80 (inferred)",          # honest label
            match=DeviceMatch(
                device_classes=frozenset({"t80class"}),   # measured class id
                model_patterns=("t80",),                  # or a marketing/model substring
            ),
            protocol="ecovacs-ngiot-v2",              # same wire family -> pattern A
            verified=False,                           # until measured on hardware
            note="Act names from docs/protocol.md; UNVERIFIED on hardware.",
        ),
        drive_acts={act: act for act in CANONICAL_DRIVE_ACTS},
        turn_acts=frozenset({"turnLeft", "turnRight", "turnAround"}),
        turn_needs_angle=False,                       # only if the firmware does NOT need 'a'
        work_modes={mode: mode for mode in CANONICAL_WORK_MODES},
        clean_types=frozenset({"auto", "spot", "rooms"}),
        # motion/map/station flags: start from the T90 row and change only what you measured
    )
)

MODELS: Mapping[str, EcovacsModel] = {
    T90_MODEL.id: T90_MODEL,
    T80_MODEL.id: T80_MODEL,
    LEGACY_MODEL.id: LEGACY_MODEL,
}
```

Keep `DEFAULT_MODEL` as the documented fallback unless the *fallback* robot really changed.
Update the module docstring/honesty table if the new generation has a distinct dialect
(e.g. different turn mechanics).

**Step 4 — capability flags follow the measurements.** If the generation has no floorplan, set
`map_supported=False` and `map_rooms=False`; if only automatic cleaning works, narrow
`clean_types`; if `stop_and_return` is unknown, `stop_clean_supported=False` (panic stop
falls back to `go_home`). The driver and UI derive everything from these flags. Do not add a
branch for this model anywhere in the core.

**Step 5 — verify the family plumbing.**

```bash
# catalogue: id, label, protocol, verified, matching rules, declared capabilities
.venv/bin/python - <<'PY'
from server.brands.ecovacs.models import PROFILE_CATALOG, resolve_model
for profile in PROFILE_CATALOG.known():
    print(profile.id, profile.protocol, profile.verified, profile.match.as_dict())
print(resolve_model(device_class="twunby"))   # -> T90_MODEL, matched
print(resolve_model(forced_id="t80"))         # -> T80_MODEL, forced
print(resolve_model(device_class="unknown"))  # -> T90_MODEL (default), borrowed
PY
```

Then run the simulator with the profile forced and check the identity end to end:

```bash
ROBOT_SIMULATE=1 ROBOT_AUTOCONNECT=1 ROBOT_PROFILE=t80 \
  .venv/bin/python -m uvicorn server.main:app --port 8794
curl -s http://127.0.0.1:8794/api/brands | .venv/bin/python -m json.tool   # t80 listed
curl -s http://127.0.0.1:8794/api/state  | .venv/bin/python -m json.tool   # device.profile = t80
```

(The simulated link reports class `twunby`, so only a forced id shows the new profile in
`state.device`; the USB/TCP fake-link test in step 6 covers real matching.)

**Step 6 — add tests.** Extend the brand's model tests with: the new profile's resolution
(device-class match, model-pattern match, forced id), its wire payloads through a recording
`RobotLink` (acts, filler field, work modes, cleaning bodies), its capability differences
(the UI/hub consequences are already covered generically), and that the declared catalogue
capabilities match `model.capabilities()` under default settings.

**Step 7 — docs.** Update `docs/findings.md`/`docs/protocol.md` with the measurements (or
the inference, clearly marked), the README if the new generation changes user-facing setup, and
the honesty note in `models.py`. `GET /api/brands` now lists it automatically.

**Step 8 — verify.** Run the full unit suite, the simulated gateway, the smoke test and the
browser checks from section 13. Then, only with the owner's consent and the robot in a safe
place, measure the advertised capability flags on hardware and switch `verified=True` *only*
for the parts you actually measured.

---

## 15. Common review findings

* **Vendor import in the core.** `server/hub.py` must not import your brand, SDK, wire names
  or model ids. If it needs a new *concept*, that is a contract change.
* **Model logic in the UI.** The browser must use `state.device.profile*` and
  `state.capabilities`; never infer a model from a brand/class string or hard-code profile
  ids.
* **A guessed `verified=True`.** If nobody measured that hardware, it is `verified=False`
  plus a `note`; the API/UI label it.
* **Over-broad matching.** `model_patterns=("acme",)` or a class list copied across models
  captures the wrong robot. Catalogue order is matching order — put specific profiles first
  and leave the broad/default fallback last. An empty `DeviceMatch` is only for
  forced-selection profiles.
* **A dialect branch in the driver.** If a new *model* needs an `if model.id == ...` inside
  the brand driver, the dialect belongs in the model object (pattern A), or the protocol
  belongs to a separate implementation (pattern B).
* **Declared capabilities drifting from effective ones.** Derive both from the same model
  object; the catalogue is documentation, the driver is authoritative.
* **Fake success for unsupported commands.** Return `CommandResult` only for commands the
  robot accepted; raise `UnsupportedCommand` for absent capabilities.
* **Raising on firmware codes.** A firmware error code is a robot answer, not a link failure:
  carry it in `CommandResult`; the hub surfaces it in `state.error`.
* **Losing the wire payload.** `CommandResult.body` / `.rcp` are the command-log contract and
  the smoke test's evidence.
* **Late subscription.** Subscribe canonical events before `driver.start()` and native
  handlers before `link.start()`; buffer what arrives early.
* **Silent scaling.** Map coordinates are in the declared `units`; do not multiply them.
* **Invented state names.** Normalize with `server.activity` helpers at the boundary.
* **Blocking the event loop.** Link and map requests are async; no blocking I/O in callbacks.
* **A "temporary" `if brand == ...`.** It will outlive the refactor. Add a profile/capability
  instead, or ask the Lead for a contract change.

---

## 16. Where the contracts are written down

| File | What |
|---|---|
| `server/robot/__init__.py` | the interface package: contracts, SOLID summary, exports |
| `server/robot/models.py` | `DeviceMatch`, `ModelProfile`, `ProfileResolution`, `ModelCatalog` — matching, forced and borrowed semantics |
| `server/robot/driver.py` | `RobotDriver`, `MapProvider`, `MapDescriptor`, `RobotLink` |
| `server/robot/events.py` | canonical events + `EventSource` |
| `server/robot/capabilities.py` | capability dataclasses + canonical vocabularies |
| `server/robot/commands.py` | `CommandResult`, `UnsupportedCommand`, `RobotCommandError` |
| `server/robot/brand.py` / `registry.py` | `BrandPlugin` (with `known_models()`), `BrandRegistry`, `describe_brands()` |
| `server/brands/ecovacs/models.py` | the reference model family: `EcovacsModel`, `MODELS`, `DEFAULT_MODEL`, `PROFILE_CATALOG`, `resolve_model()` |
| `server/brands/ecovacs/driver.py` | the reference `RobotDriver`: resolves the model, translates the dialect |
| `tests/support.py` | `FakeDriver`/`FakeEventBus`/`FakeMapProvider`/`FakeBrandPlugin`/`FakeRobotLink` |
| `tests/test_robot_contracts.py` | protocol members, capability payloads, model-family contracts |
| `docs/architecture.md` | layers, interfaces, §10 model family, SOLID mapping, state/API contract |
