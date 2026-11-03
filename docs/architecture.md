# Architecture

How the gateway is put together after the brand-neutral refactor, and why. If you are adding
a brand or a model, read this once and then follow
[`adding-a-brand.md`](adding-a-brand.md).

The short version: the core (HTTP/WebSocket, safety rules, state, map cache) depends only on
the interfaces in `server/robot/` and the gateway settings in `server/config.py`. Every
vendor detail — the Ecovacs cloud login, the `move` payload, the floorplan decoder, the model
catalogue — lives in `server/brands/ecovacs/`. A brand is a *family* of generations, so the
contracts also describe model matching, per-generation dialects, protocol labels and
verification status; a second brand is a new package plus one registration line. Sections 2
and 10 are the map of that seam.

---

## 1. One picture

```text
 browser (web/)                        AI agent host (Claude Desktop / Code / …)
     │  HTTP + WebSocket                   │  MCP: stdio, or streamable HTTP
     │  one stable JSON contract           ▼
     │                              server/mcp_server/   outside the core: an HTTP client
     │                                  │                of the seam, it owns no robot session
     │                                  │  the same HTTP routes the browser uses
     ▼                                  ▼
 FastAPI seam (server/main.py)
     │  routes, drive lease, WS dispatch, static files
     ▼
 RobotHub (server/hub.py)
     │  single writer, watchdog, pulse/turn orchestration, command log,
     │  state cache, activity model, map cache
     │  depends on server/robot contracts + server/config.Settings only
     ▼
 server/robot/  (the frozen interfaces)
     │   RobotIdentity · RobotCapabilities · canonical events · CommandResult
     │   RobotDriver · EventSource · MapProvider · RobotLink · BrandPlugin · BrandRegistry
     │   model family: DeviceMatch · ModelProfile · ModelCatalog · ProfileResolution
     ▼
 server/brands/ecovacs/  (one brand family)
     │   EcovacsDriver · per-generation model catalogue (EcovacsModel) · EventBus adapter
     │   T90MapProvider · EcovacsSettings
     ▼
 RobotLink  (CloudLink | SimulatedLink)
     │   native deebot-client events up, RCP requests down
     ▼
 Ecovacs cloud (REST + ngiot MQTT/TLS)  ──►  robot / charging station
```

Three arrows matter most:

* **down to a brand:** the hub never imports `deebot_client` or anything under
  `server.brands`.
* **up to the browser:** `/api/state` and the WS frames are the same shapes for every brand.
  The UI decides what to offer from `state.capabilities`, never from brand/model names.
* **sideways to the MCP bridge:** `server/mcp_server/` sits *outside* the core and is a plain
  HTTP client of the seam, like a script or Home Assistant. It holds no robot session and is
  not imported by `server/main.py`; the robot broker allows exactly one session per device, so
  the gateway must keep owning it. The bridge exists to put the same routes in front of an AI
  agent, not to add a second driver.

The simulated robot is still a real `RobotDriver`: `SimulatedLink` sits where `CloudLink`
does, so the same `EcovacsDriver`, `EventBus` and `MapService` code path runs in
simulation. `--simulate` exercises the production translation layer, not a shadow one.

---

## 2. Layers and the dependency rule

| Layer | Files | May import | Owns |
|---|---|---|---|
| UI | `web/` | nothing (plain browser JS) | rendering, capability-driven controls, drive lease display |
| API seam | `server/main.py` | `server.config`, `server.env`, `server.hub`, `server.robot`; imports `server.brands` **once** to register plugins | routes, WS messages, lease, static files |
| Core | `server/hub.py`, `server/map_service.py`, `server/activity.py`, `server/mission.py` | `server.config`, `server.robot`, `server.env` (main only) | safety, orchestration, state cache, activity model, current-mission/attribution and schedule next-run model |
| Contracts | `server/robot/` | stdlib only (and `server.config` in `brand.py`/`registry.py`) | interfaces, canonical vocabulary, dataclasses, the model-family types (`DeviceMatch`/`ModelProfile`/`ModelCatalog`) |
| Brand package | `server/brands/ecovacs/` | `server.robot`, `server.config`, `server.env`, `server.activity`, `deebot-client` | vendor translation, link, model catalogue (generations/dialects), map decoding |
| Link | brand-local | vendor SDK / sockets / fake | one request/event channel |
| MCP bridge | `server/mcp_server/` | stdlib + the MCP SDK; `server.env` only to load `.env` | no robot session: translates MCP tool calls into HTTP calls on the seam |

The rule, enforced by review rather than an import hook:

> `server/hub.py`, `server/main.py`, `server/map_service.py`, `server/activity.py` and
> `server/mission.py` may import `server.robot` and `server.config` — never
> `server.brands.*`.

`server/brands/__init__.py` is the only module that imports a brand package, and
`server/main.py` calls it once before constructing the hub:

```python
from .brands import register_builtin_brands
from .hub import RobotHub

register_builtin_brands()          # fills server.robot.registry.DEFAULT_REGISTRY
hub = RobotHub(settings)           # resolves settings.brand through the registry
```

That is the whole price of adding a brand to the running gateway. `RobotHub` never learns the
name "ecovacs"; it only sees a `RobotDriver` and its `RobotCapabilities`. The same one-time
registration also feeds `describe_brands()` / `GET /api/brands`, which is why the brand and
model catalogue can be inspected without connecting a robot.

---

## 3. The interfaces

All of these are `typing.Protocol` types or frozen dataclasses in `server/robot/`. They are the
contract a brand implements and the hub consumes; changing one is a contract change and is
reviewed as such.

| Name | File | Implemented by | Consumed by | Purpose |
|---|---|---|---|---|
| `RobotDriver` | `server/robot/driver.py` | `EcovacsDriver`, test `FakeDriver` | `RobotHub` | the whole of what the hub knows about a robot: identity, capabilities, events, map provider, lifecycle, every command, the best-effort `refresh_state()` live read the motion tracker uses, and the two read-only observation reads `read_automation()`/`read_mission()` the M6 pollers use |
| `EventSource` | `server/robot/events.py` | `EventBus` (Ecovacs), `FakeEventBus` | `RobotHub` | canonical events; `on()` returns an unsubscribe function and is safe before `start()` |
| `MapProvider` | `server/robot/driver.py` | `T90MapProvider`, `FakeMapProvider` | generic `MapService` (injected via the hub) | `active_map()` returns a `MapDescriptor` or `None`; `load_scene(descriptor)` returns the scene mapping |
| `MapDescriptor` | `server/robot/driver.py` | returned by a `MapProvider` | `MapService` | which floorplan is active and an opaque, JSON-serializable `revision` used as the cache key |
| `RobotLink` | `server/robot/driver.py` | `CloudLink`, `SimulatedLink`, `FakeRobotLink` | a brand driver only | brand-internal request/event seam: `start`/`stop`, `send`, `send_typed` (a read whose reply must be parsed into events), `on`, `simulated`, `device_class`, `device_info` |
| `BrandPlugin` | `server/robot/brand.py` | `EcovacsBrand`, `FakeBrandPlugin` | `BrandRegistry` | factory: `name`, `display_name`, `supports_simulation`, `known_models()`, `create_driver(settings)` |
| `BrandRegistry` | `server/robot/registry.py` | provided | `main.py`, `/api/brands` | name → plugin lookup; rejects a simulated run on a brand that cannot simulate; `describe()`/`describe_brands()` render the model catalogues |
| `DeviceMatch` | `server/robot/models.py` | brand model catalogues | `ModelProfile`/`ModelCatalog` | how a discovered robot is recognised: exact `device_classes` and/or case-insensitive `model_patterns`; an empty matcher never matches |
| `ModelProfile` | `server/robot/models.py` | brand model catalogues | `ModelCatalog`, `/api/brands`, `RobotIdentity` | one model/generation: `id`, `label`, `match`, declared `capabilities` (may be null), `protocol` label, `verified`, `note` |
| `ModelCatalog` | `server/robot/models.py` | a brand (e.g. Ecovacs `PROFILE_CATALOG`) | brand driver, `known_models()`, `/api/brands` | ordered catalogue; `resolve(device_class, model, forced_id)` returns a `ProfileResolution` (matched / forced / borrowed) |
| `ProfileResolution` | `server/robot/models.py` | returned by `ModelCatalog.resolve` | brand driver → `RobotIdentity` | the chosen profile plus `matched`/`forced`; `supported` = matched or forced, otherwise the profile was borrowed |
| `RobotIdentity` | `server/robot/identity.py` | returned by a driver | hub → `state.device` | brand, name, model, device class/id, ui logic, simulated, plus `profile`, `profile_label`, `protocol`, `profile_verified`, `profile_supported` |
| `RobotCapabilities` | `server/robot/capabilities.py` | built by a brand (often from its model profile) | hub (`state.capabilities`, command validation) and the UI | what the robot can do, as data |
| automation vocabulary | `server/robot/automation.py` | returned by a brand's `read_automation()`/`read_mission()` | hub, `server/mission.py`, `/api/state`, `/api/trace` | read-only observation dataclasses: `Schedule`, `CleanPlan`, `PlanRoom`, `AutomationSnapshot`, `CleanTrace`, `TracePoint`, `MissionReadout`. No command is expressed here; a brand fills them from its own `get*` RCPs |
| `MissionTracker` | `server/mission.py` | pure model, no asyncio/clock of its own | hub (fed with the activity snapshot, pose, map polygons and `now`) | current-mission state: session identity, exact/inferred plan attribution, per-room done/current/pending, progress, stats samples (capped), executed room order, schedule next-run arithmetic |
| `CommandResult` | `server/robot/commands.py` | returned by every driver command | hub command log / `/api/raw` | decoded reply **plus** the wire `rcp`/`body` that actually went out |
| canonical events | `server/robot/events.py` | produced by an adapter (`EventBus`) | hub → state, activity, WS | vendor-free dataclasses: battery, state, positions, map info, rooms, work mode, station state, stats, error, availability |

Small but load-bearing details:

* `CommandResult.ok` is `code in (0, None)` — a link that carries no firmware code at all is
  not a failure; a non-zero code is.
* `UnsupportedCommand(ValueError)` means "this robot does not implement the action"; the
  command routes translate it to HTTP **400**. `RobotCommandError(RuntimeError)` means "the
  link failed before the robot could answer": HTTP command routes translate it to **502**
  (like `/api/connect` and `/api/map` do for their link failures), and the WS error frame
  carries its message. They are never interchangeable.
* A driver may raise `UnsupportedCommand` even though the hub validates first. That is
  deliberate belt and braces: capabilities are data and a brand may know a firmware quirk the
  capability object cannot express.

---

## 4. Canonical vocabulary

The API, the WebSocket, the activity model and the UI share one set of names. A brand
translates at its own boundary; nothing above `server.robot` sees a vendor enum, a numeric
state, `SpinLeft`, or an IntEnum value.

| Domain | Canonical values | Declared/validated in | Why the name differs from a vendor |
|---|---|---|---|
| drive acts | `forward`, `backward`, `turnLeft`, `turnRight`, `turnAround`, `stop` | `CANONICAL_DRIVE_ACTS` | older Ecovacs generations call the turns `SpinLeft`/`SpinRight`/`trunAround`; the T90 requires `turnLeft`/`turnRight` plus an `a` field. The API spelling is the stable one |
| work modes | `vacuum`, `mop`, `vacuumAndMop`, `mopAfterVacuum` | `CANONICAL_WORK_MODES` | `deebot-client` exposes a `WorkMode` IntEnum; the wire can take a name or a number depending on firmware |
| clean types | `auto`, `spot`, `rooms` | `CANONICAL_CLEAN_TYPES` | the wire spells them `auto` / `mapPoint` / `freeClean` inside a `clean_V2` body |
| robot states | `idle`, `cleaning`, `returning`, `docked`, `paused`, `error`, `manual`, `unknown` | `server/activity.py` | vendor state IntEnums are opaque numbers; the adapter normalizes them once, here |
| station states | `idle`, `emptying_dustbin`, `washing_mop`, `drying_mop`, `unknown` | `server/activity.py` | same reason; `unknown` is a display value, never invented data |
| map units | `mm` (canonical for vector floorplans), also `cm`, `m`, `px` | `MapCapabilities.units` / `MAP_UNITS` | vendors disagree; the current measured T90 map is millimetres |
| motion styles | `pulse`, `continuous` | `MotionCapabilities.style` | a T90 `move` is a self-terminating hop; other robots run until stopped |
| turn styles | `hold`, `instant`, `none` | `MotionCapabilities.turn_style` | the T90 has no angle field, so "turn by N degrees" is a timed hold interrupted by `stop`; a robot with exact-angle commands is `instant`; one with no turn primitive is `none` |

`server/activity.py` also normalizes a vendor value that arrived as an `IntEnum` member, its
integer value or its string name, so a simulator emitting `"cleaning"` and a real driver
emitting `State.CLEANING` produce the same snapshot. The brand adapter is expected to call
`robot_state_name()` / `station_state_name()` rather than inventing aliases.

The reason normalization happens at the brand boundary, not in the UI: every consumer above
the boundary then compares plain strings, and a new brand cannot accidentally introduce a new
state name into history rows, tests or the activity model. `CANONICAL_WORK_MODES` is also the
order the UI renders the picker in, so a capability subset stays in a deterministic order.

---

## 5. State and API surface

`GET /api/state` (and every WS state frame) keeps the pre-refactor keys:

```text
connected, simulated, device, battery, state, work_mode, position, station, rooms,
map, driving, motion, error, limits, activity, automation, mission, log
```

The additions (M5/M6):
* **`device`** is `RobotIdentity.as_dict()`:
  `{brand, did, name, class, model, ui_logic, simulated, profile_supported, profile,
  profile_label, protocol, profile_verified}`. The key names `did` and `class` are kept
  because the old UI and external scripts read them. `profile` is the resolved catalogue id
  (e.g. `t90`), `profile_label` its human label, `protocol` the free-form protocol family
  label (`ecovacs-ngiot-v2`), and `profile_verified` is false when that generation was
  inferred rather than measured on hardware. `profile_supported` is false when the brand had
  to borrow the catalogue default for an unknown device class; the UI then suffixes the
  profile row with `(borrowed)` / `(unverified)` and explains why in its tooltip.
* **`capabilities`** is `RobotCapabilities.as_dict()`:

  ```json
  {
    "drive": {
      "acts": ["backward", "forward", "stop", "turnAround", "turnLeft", "turnRight"],
      "style": "pulse",
      "pulse_gap_ms": 5500,
      "min_interval_ms": 250,
      "turn": {"style": "hold", "rate_deg_s": 51.4,
               "steps_deg": [15.0, 30.0, 45.0, 90.0, 180.0]}
    },
    "cleaning": {
      "work_modes": ["vacuum", "mop", "vacuumAndMop", "mopAfterVacuum"],
      "clean_types": ["auto", "spot", "rooms"],
      "room_count_max": 5
    },
    "station": {"available": true},
    "map": {"available": true, "units": "mm", "rooms": true},
    "automation": {"schedules": true, "plans": true, "trace": true},
    "raw_commands": true
  }
  ```

  `drive.acts` is sorted; the cleaning lists keep canonical order (the UI relies on it).
  `limits` is unchanged in shape and is derived from the capability set plus the settings:
  `{watchdog_ms, min_move_interval_ms, pulse_gap_ms, turn_rate_deg_s, turn_step_deg}`. The
  JavaScript only ever *reads* state; the server is the single writer.
* **`motion`** is the hub's physical-motion tracker (see §6): `null` until the first tracked
  command, then `{active, kind, started, elapsed_s, quiet_s, refresh_errors, start_position,
  settled, timeout, retried, moved, reconciled_state, distance_mm, heading_change_deg}`.
  While a track runs `active` is the truthful answer to "is it still moving?"; when it ends
  the final summary stays in `state.motion` (`active: false`) until the next command replaces
  or clears it. `distance_mm`/`heading_change_deg` are measured from the pose at tracking
  start to the final pose; `retried` says the ignored `charge` was re-sent; `reconciled_state`
  says docked/idle was rewritten from the live pose. It is tracking data, not a command log:
  live reads are not appended to `state.log`.

* **`automation`** is the read-only schedules/plans payload: the plans and schedules a brand
  reported, their room names resolved against the active map, `timezone`, `fetched`, and an
  `error` string instead of an exception (`"not supported by this robot"` when the profile has
  no automation capability). `next_run`/`next_run_text` are recomputed from the caller's clock
  on every state read, so the panel's "next in …" never goes stale.
* **`mission`** is the pure `MissionTracker` snapshot (`server/mission.py`): `active`, `phase`,
  session `clean_id`/`started`, robot-reported `trigger`, `source`,
  `attribution {kind, sid|qcid, confidence}` (exact schedule or inferred plan), the attributed
  `plan` with per-room `done|current|pending`, `executed_rooms`, `current_room`,
  `progress {rooms_total, rooms_done, fraction}`, `stats`, the capped `samples` curve and a
  `trace` summary. No new WS message and no send: the hub feeds it from the same read-only
  reads the pollers use.
* **`GET /api/trace`** (read-only, GET only) returns the cached decoded cleaned path
  (`{clean_id, mid, total, points: [[x, y, connected], …], updated, error}`, millimetres and
  pen-up flags); `?refresh=1` forces one fresh `getMapTrace` read. It is deliberately outside
  the WS frames so the mission state stays small, and it is capability-gated (409 when the
  profile has no trace, 503 when disconnected).

A disconnected gateway still answers exactly `{"connected": false, "device": {}, "log": []}`
— no capabilities, because there is no robot to describe. The browser treats "absent" as "no
capability information" and keeps its pre-capability behaviour rather than hiding every control.

WebSocket frames are `{"type": "state", "is_driver": bool, ...state}`; the drive lease is
unchanged (one driver connection, everyone else read-only, `{"type":"claim"}` takes it).
Messages are unchanged: `drive`, `turn`, `stop`, `goto`, `charge`, `rooms`, `mode`,
`clean`, `raw`, `claim`. The same commands exist as HTTP routes for scripts — `POST
/api/drive/{act}`, `/api/turn`, `/api/stop`, `/api/goto`, `/api/rooms`, `/api/mode`,
`/api/clean`, `/api/raw`, and, added with the MCP milestone, `/api/charge` (return to
station; previously WS-only). The read-only views added their own GETs rather than a WS
message: `GET /api/map`, `GET /api/brands` and, since M6, `GET /api/trace`. The UI uses the
WS except for `POST /api/disconnect`, the read-only GETs and the initial `GET /api/state`.

The command routes now answer **400** when a drive act, work mode, clean type or raw escape
hatch is not in the robot's capabilities, instead of passing the command to a firmware that
would reject it, and **502** when the link failed before the robot answered.

### `GET /api/brands`

Read-only and connection-free: registration happens once at import, so it describes what
this build *can* drive, not what is connected. The `models[].id` values are the ids
`ROBOT_PROFILE` accepts (brand aliases such as `ECOVACS_PROFILE` still work):

```json
{
  "brands": [{
    "name": "ecovacs",
    "display_name": "Ecovacs",
    "supports_simulation": true,
    "models": [{
      "id": "t90",
      "label": "Ecovacs T90 (measured)",
      "protocol": "ecovacs-ngiot-v2",
      "verified": true,
      "note": "Measured on a DEEBOT T90 PRO OMNI (fw 1.103.0); see docs/findings.md.",
      "match": {"device_classes": ["twunby"], "model_patterns": ["t90"]},
      "capabilities": {"drive": {"acts": ["backward", "forward", "..."], "...": "..."}}
    }, {
      "id": "legacy", "protocol": "ecovacs-legacy", "verified": false,
      "match": {"device_classes": [], "model_patterns": []}
    }]
  }]
}
```

`models` is in matching order (specific generations first, the fallback last). A profile
with an empty `match` never auto-selects: it is reachable only by forcing its id.
`capabilities` is the profile's *declared*, settings-independent set and may be `null` when
a brand builds the effective set at connection time — `state.capabilities` stays authoritative
for the connected robot.

---

## 6. Event flow

Native vendor events are pulled out of the brand at one point and never seen again.

```text
CloudLink (MQTT)  ──native event──►  EventBus adapter  ──canonical event──►  RobotHub._apply
SimulatedLink                         (brand)                                 │
                                                                              ├─► state (battery,
                                                                              │    pose, station,
                                                                              │    work_mode, rooms,
                                                                              │    state, map meta)
                                                                              ├─► ActivityTracker
                                                                              │    (activity object:
                                                                              │     robot/station cards,
                                                                              │     history, available)
                                                                              └─► subscribers (WS
                                                                                   queues) -> browser
```

Ordering is the contract, not an accident:

1. `RobotHub.start()` subscribes to every canonical event type on `driver.events` **before**
   it calls `driver.start()`.
2. The driver starts the link; the Ecovacs `EventBus` has already attached its native handlers
   to the link before `link.start()`, and `CloudLink` buffers listeners registered before the
   MQTT device exists and attaches them once it does. `deebot-client`'s event bus replays the
   last value per event type to a new subscriber, so a battery/pose publish that races the
   connection is not lost.
3. Connecting stays read-only. When the Ecovacs link attaches the adapter native listeners,
   `deebot-client`'s model profile subscribes its own refresh commands (work state, stats,
   battery, pose, map); the gateway adds no polling loop at connect time and sends no motion
   command. The hub then loads the map through `MapService`. If the link cannot start, the
   driver detaches its adapter and tears the link down so a failed `/api/connect` can be
   retried cleanly. The one polling loop the gateway owns is the *motion tracker*: after a
   manual move/turn or a return command it calls `driver.refresh_state()` (typed `getPos` +
   `getWorkState` reads, so the replies become canonical events) until the pose is quiet.

Every canonical event is applied to the cached state and the activity tracker, then the hub
broadcasts the whole state object to every WS queue. A slow or dead browser cannot block a
robot event: each queue has a bounded size and a full queue drops frames, not safety.

Manual driving is an **overlay**, not a robot state: the hub sets `driving` while a pulse or
turn sequence runs, and `ActivityTracker` reports `manual` (+ the act as detail) without
recording that as a robot transition. Robot state events received meanwhile update the
reported state underneath; clearing the overlay restores it and records exactly one history
entry. `state.driving` is still the field the UI disables room confirmation with.

`state.driving` is command-level and clears when the RCP is acknowledged; `state.motion` is
physical and clears when the pose has been quiet for long enough. They exist separately
because on the measured T90 a manual pulse is acknowledged in ~100 ms and then drives for
~5 s without pushing anything: the hub polls typed `getPos`/`getWorkState` reads
(`RobotDriver.refresh_state()`), keeps `state.position`/`at_station` truthful while the robot
moves, and only then rewrites the coarse `docked`/`idle` state from the live pose. A
pulse train or held turn is one tracked motion even across its internal gap; a return uses
the same tracker with a longer bound. A tracker that cannot read the pose never claims
"quiet": it stops at its timeout with `settled: false`.

---

## 7. Command flow

```text
browser / script
   │ POST /api/... or WS {"type": "...", ...}
   ▼
server/main.py
   │ validate request shape and drive lease; ValueError/UnsupportedCommand -> 400
   ▼
RobotHub
   │ validate act / work mode / clean type against driver.capabilities
   │ apply safety rules (pulse gap, turn hold, stop never throttled, watchdog,
   │ interrupt motion before an autonomous command)
   ▼
RobotDriver (EcovacsDriver)
   │ capability gate -> UnsupportedCommand if absent
   │ translate canonical names to the profile's wire names (ModelProfile)
   ▼
RobotLink.send / send_typed
   │ RCP + body (typed reads become events)
   ▼
cloud / simulated robot
   │ reply
   ▼
CommandResult(rcp=..., body=..., code=..., message=..., reply=...)
   │
   ├─► hub command log: {ts, rcp, body, code, rtt_ms}
   │     (CommandResult.as_log_entry() keeps the wire-level {rcp, body, code};
   │      the hub adds ts and the measured round-trip time)
   ├─► non-zero code -> state.error = "<rcp>: code <n> <message>"
   └─► /api/raw returns the raw reply to the caller
```

The log matters for two reasons. It is how the smoke test proves which payload went out
(`rcp`, `body`) and that it succeeded (`code`); and it is how a firmware quirk gets
diagnosed without attaching a debugger. That is why `CommandResult` carries the wire payload
even though the hub never needs to read it.

Turn orchestration is the clearest example of the split: the hub owns "hold this turn for
`capabilities.motion.turn_hold_s(degrees)` then stop", while the driver owns "what bytes does
a turn look like". A brand with exact-angle commands declares `turn.style = "instant"`, the
computed hold is zero, and `end_turn()` is a safe no-op.

The safety rules in the hub are unchanged by the refactor and stay brand-independent:

* **one writer:** one MQTT/robot session per process; one browser tab holds the drive lease,
  everyone else is read-only;
* **watchdog:** a moving robot with no input for `watchdog_ms` gets a stop from the hub;
* **stop is never throttled;**
* **pulse gap:** a repeated discrete `move` waits `effective_pulse_gap_s` (the settings
  override, else the capability) between pulses;
* **physical settle:** after a manual move/turn or a return, the hub tracks the live pose
  until it is quiet (`state.motion`) instead of trusting the ack, so a second command cannot
  race a hop the robot is still driving;
* **startup is read-only:** connecting sends only the profile's state/map queries;
* **shutdown sends a stop only if a manual sequence is actually running** — an idle robot is
  not nudged;
* **autonomous commands interrupt queued manual motion first.**

---

## 8. Map flow

The generic `MapService` knows how to cache and how to build the scene wrapper; the brand
knows how to talk to its robot and decode its floorplan.

```text
MapService.ensure(refresh)
   │
   ├─ provider.active_map() ──► MapDescriptor(mid, name, angle_deg, revision)
   │      None  = no floorplan yet (not an error)
   │
   ├─ memory scene?         revision equal  ──► return it (source="memory")
   ├─ disk cache?           revision equal  ──► return it (source="disk")
   │
   └─ provider.load_scene(descriptor) ──► {units, bounds, layers, rooms, payload}
          │  generic wrapper adds: mid, name, angle_deg, revision, source, counts
          ▼
      disk cache (<mid>-<backup_id>-<mts>.json, owner-only)
   ▼
RobotHub.ensure_map()  ──►  state.map summary {mid, name, angle_deg, loaded, rooms,
                                                bounds, source, revision, error}
   ▼
GET /api/map  ──►  {"connected": true, "map": scene}   (or 502 with {"error": ...})
```

The scene contract is the point of the seam. `MapProvider.load_scene()` returns a mapping with
at least:

| Key | Meaning |
|---|---|
| `units` | coordinate unit; `mm` for the measured T90 map |
| `bounds` | `{min_x, min_y, max_x, max_y, width, height}` in those units |
| `layers` | `{outline: [...], room: [...], blockline: [...]}`; entries carry `points` (`[{x, y}, ...]`), `closed`, and for room/blockline `room_id`/`name` where known |
| `rooms` | `[{id, name, center_x_mm, center_y_mm}]` — what the UI labels and what room cleaning addresses |
| `payload` | brand diagnostic metadata (compression, byte counts, ...); opaque to the core |

The wrapper `MapService` adds `mid`, `name`, `angle_deg`, `revision`, `source` and
`counts`, and never interprets the geometry. The browser only needs the documented keys, so a
new brand's map provider can return a different geometry (another decoder, `cm`, no room
polygons) without touching `map_service.py` or `main.py`. When `MapCapabilities.available`
is false, the hub never constructs a map service and the UI says the robot has no floorplan
instead of showing an empty map and a retrying spinner.

The cache key is the **opaque revision** the provider supplied (for the T90: `mid` +
`backupId` + `mts` from `getCachedMapInfo`). A rebuilt or edited map gets a new key, so a
stale floorplan is never drawn silently. The cache directory is `ROBOT_MAP_CACHE_DIR`
(`.cache/maps` by default, gitignored) and each file is chmod 600 — the scene is a home.

---

## 9. SOLID mapping

SOLID is often asserted in architecture documents and then contradicted by one 1000-line
module. These are the concrete places where each principle lives in this repository.

**Single responsibility (SRP).** Three objects, three jobs, no overlap:

* `RobotHub` — orchestration and safety: when to send, how many pulses, when to stop, the
  lease, the state cache. It does not know what an Ecovacs RCP is.
* `EcovacsDriver` — translation only: canonical command → wire payload, native event →
  canonical event, capability gate. It does not decide when to pulse.
* `T90MapProvider` / generic `MapService` — fetch+decode is the provider's job; cache,
  revision comparison and scene assembly is the service's job.

**Open/closed (OCP).** There are three extension levels, none of which edits `hub.py`,
`main.py`, `map_service.py` or the UI:

1. a new **brand** is `server/brands/<name>/` implementing `BrandPlugin` (with
   `known_models()`) registered in `server/brands/__init__.py`;
2. a new **generation that speaks the same protocol** is a `ModelProfile` (+ `DeviceMatch`)
   in that brand's `ModelCatalog` — the Ecovacs worked example;
3. a generation or product line with a **different wire protocol** is a brand-internal
   link/driver implementation selected after catalogue resolution — the core still sees only
   the same `RobotDriver` contract.

`BrandRegistry.describe()` exposes 1; `known_models()`/`GET /api/brands` expose 2; the brand
driver exposes 3 only to itself. The classes that would otherwise grow an `if brand == ...`
or `if model == ...` branch contain neither name.

**Liskov substitution (LSP).** Every `RobotDriver` answers the same methods with the same
`CommandResult` shape, declares the same `RobotCapabilities` shapes and raises the same two
exception classes. The hub and its tests treat the real Ecovacs driver, the simulated one and
`FakeDriver` interchangeably — `tests/support.py` exercises the hub with no network at all.
A brand that cannot do something must declare the capability absent and raise
`UnsupportedCommand`; it must not silently return a fake success, which would break every
caller's assumptions.

**Interface segregation (ISP).** The contract is split so no implementer has to carry a
method it cannot support and no consumer depends on more than it uses:

* `RobotDriver` is what the hub injects; it is composed of `EventSource`, `MapProvider`
  and (brand-internally) `RobotLink`.
* `EventSource` is one `on()` method; a test fake is 20 lines.
* `MapProvider` is two methods; the generic map service is useful with no robot at all.
* `RobotLink` is the low-level seam a brand composes its driver from. The hub never sees it —
  a brand can implement a driver over MQTT, a local socket, or nothing (a fake).

**Dependency inversion (DIP).** `RobotHub` receives its `RobotDriver` by construction
(`RobotHub(settings, driver=None)`; `None` means "resolve `settings.brand` through the
registry") and depends only on the interfaces. `main.py` imports `server.brands` once for
registration and never constructs a vendor type. Dependency direction is core → abstractions
← brand; the vendor detail points *up* at the contract, not the other way round.

The refactor deliberately stops short of a plugin-discovery mechanism: there is one built-in
registry and one `register_builtin_brands()` call. Entry points or dynamic imports can be
added later without changing the interfaces; right now they would be unmeasured machinery.

---

## 10. One brand, many robot generations

A brand is a product family, not one robot. Ecovacs alone ships several generations whose
move vocabulary, map support or transport differ. The types in `server/robot/models.py`
describe that family without teaching the core a single vendor detail:

```text
link.start(): discovered device class + model string (+ did/name)
   │
   ▼
brand catalog: ModelCatalog.resolve(device_class=..., model=..., forced_id=...)
   │  1. forced_id (ROBOT_PROFILE / brand alias)   -> forced,   supported
   │  2. first ModelProfile whose DeviceMatch hits -> matched,  supported
   │  3. catalog default                           -> borrowed, unsupported
   ▼
ProfileResolution(profile, matched, forced)  ·  .supported / .borrowed
   │
   ▼
brand-internal model object (Ecovacs: EcovacsModel): dialect data (its ModelProfile carries the declared capabilities)
   │  picks wire spellings, filler fields, timings, map/clean/station support
   ▼
driver.capabilities = effective RobotCapabilities (runtime settings win)
driver.identity    = RobotIdentity(…, profile=…, profile_label=…, protocol=…,
                                    profile_verified=…, profile_supported=resolution.supported)
   ▼
state.device.profile* / GET /api/brands / the UI profile row
```

**Discovery and matching.** A brand learns the device class and/or model string from its
link (`RobotLink.device_class`, `device_info`), or statically when the robot is simulated or
the link is injected. `DeviceMatch` matches exact, case-insensitive `device_classes` **or**
case-insensitive `model_patterns` substrings. Catalogue order is matching order: specific
generations first, the broad fallback last. An empty `DeviceMatch` never matches, so the
fallback is the catalogue default and is only reached when nothing else matched. Forced ids
are validated against the catalogue and win over matching.

| Resolution | Meaning | `profile_supported` |
|---|---|---|
| matched | a `DeviceMatch` identified the robot | true |
| forced | operator set `ROBOT_PROFILE` (or e.g. `ECOVACS_PROFILE`) | true — the operator asked for it |
| borrowed | no match and no forced id → catalogue default | false — capabilities may be wrong |

**Brand internals.** The neutral `ModelProfile` is public (`/api/brands`, `state.device`);
the dialect behind it stays in the brand. Ecovacs pairs `ModelProfile` with `EcovacsModel`
(wire act mapping, `a` filler, work-mode values, motion timings, map/clean/station flags)
and resolves both through `PROFILE_CATALOG`/`resolve_model()`. A generation that needs a
genuinely different protocol is a different brand-internal implementation, selected after
resolution, behind the same `RobotDriver`; the hub cannot tell the difference. See
[`adding-a-brand.md`](adding-a-brand.md) patterns A and B.

**Capabilities.** `ModelProfile.capabilities` is the *declared*, settings-independent set
shown by `/api/brands` (it may be null when a brand only knows the effective set after
connecting). The driver builds the effective `RobotCapabilities` for the live settings (for
Ecovacs the configured turn rate); that is what the hub validates against, what the UI reads
from `state.capabilities`, and it is the only capability source for control decisions.

**Protocol labels.** `profile.protocol` is a free-form family label (`ecovacs-ngiot-v2`,
`ecovacs-legacy`, …) reported in `/api/brands` and `state.device.protocol`. Two profiles may
share a protocol but differ in dialect; two protocols mean genuinely different wire stacks.
The core never branches on it — it exists for diagnostics, docs and the UI tooltip.

**Verification status.** `verified` is true only for a profile that was measured against real
hardware. Inferred profiles are `verified=False` with a `note` naming the source and the
uncertainty; `/api/brands` exposes it, `state.device.profile_verified` exposes the resolved
one, and the UI suffixes the State panel profile row with `(unverified)` (and `(borrowed)`
when `profile_supported` is false) and colours it as a warning. There is no third state: a
profile is measured or it is not.

The `/api/brands` JSON shape and the `state.device` fields are in
[§5](#5-state-and-api-surface).

---

## 11. Adding a model inside an existing brand

Adding a generation usually needs no driver change. In Ecovacs it is one `EcovacsModel`
(neutral `ModelProfile` + dialect data) plus one `MODELS` entry in
`server/brands/ecovacs/models.py`; `PROFILE_CATALOG` and `known_models()` pick it up, and
`GET /api/brands` lists it. The rule is: add the most specific generations first and keep
`DEFAULT_MODEL` as the documented fallback. If the new generation speaks the same protocol,
that is the whole change; if it does not, implement the alternative link/driver inside the
brand and select it from the resolved model (pattern B).

Two honesty rules, both enforced in review and covered by tests:

* do not claim `verified=True` without measurements on that hardware — use
  `verified=False` plus a `note` describing what is inferred;
* a profile with an empty `DeviceMatch` must only be reachable by forcing its id, so it can
  never silently capture a different generation.

The worked walkthrough (measure, add the profile/dialect, matching rules, per-generation
capabilities, tests) is in [`adding-a-brand.md`](adding-a-brand.md).

---

## 12. Where to read next

| Document / file | What it covers |
|---|---|
| [`adding-a-brand.md`](adding-a-brand.md) | brand-family guide: catalogue, patterns A and B, matching rules, next-generation walkthrough |
| `server/robot/models.py` | `DeviceMatch`/`ModelProfile`/`ModelCatalog`/`ProfileResolution` and the matching/borrowing rules |
| [`protocol.md`](protocol.md) | the measured Ecovacs ngiot protocol: transport, topics, RCP payloads, error codes |
| [`map-format.md`](map-format.md) | the measured `getMapInfo_V2`/`getMapSet_V2` schema and the decoder |
| [`activity-view-plan.md`](activity-view-plan.md) | the current-activity contract and simulator model |
| [`mcp.md`](mcp.md) | the MCP bridge: AI-client setup, the 14 tools, and its safety model |
| [`mcp-clients.md`](mcp-clients.md) | wiring the bridge into AI hosts: per-client configs, the helper script, health checks, troubleshooting |
| `server/robot/__init__.py` | the interface package docstring: contracts, SOLID summary, what to import |
| `tests/support.py` | `FakeDriver`, `FakeEventBus`, `FakeMapProvider`, `FakeBrandPlugin`, `FakeRobotLink` — the executable version of these contracts |
