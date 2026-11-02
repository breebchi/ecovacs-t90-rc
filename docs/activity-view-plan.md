# Current activity view (M5) — plan, contract and results

At-a-glance view of **what the robot is doing** and **what the base station is doing**, plus
live clean stats, timers and recent transitions.

**Status: complete.** The panel and its model are verified against the simulator (unit, smoke
and headless-browser suites). The read-only queries behind it were then verified on the real
T90 PRO OMNI (fw 1.103.0) without sending a state-changing command: `getWorkState`, `getStats`,
`getError`, `getChargeState`, `getBattery` and `getStationState` all answer `code 0`. The
push messages and the station's busy phases during a real clean are still unobserved — see
[Open questions](#open-questions-for-the-next-real-robot-session).

The agreed interface is in [`.tmp/activity-contract.md`](../.tmp/activity-contract.md)
(gitignored); this document is the durable record.

---

## 1. Goal

An at-a-glance panel showing what the robot is doing and what its base station is doing, plus
recent transitions and timers. **View-only**: no new commands, no new endpoint, works in a
read-only tab, and renders identically from `GET /api/state` and the WS state frames.

Acceptance criteria used for the milestone:

- the robot card is correct for idle / cleaning / returning / docked / paused / error / manual;
- the station card distinguishes idle / emptying dust bin / washing mop / drying mop;
- the panel shows a live timer and a newest-first history of transitions;
- the page makes **no extra network request** and sends no command;
- the simulator makes all of it observable and deterministic;
- the panel itself is read-only: no robot command, no new gateway/daemon, no dependencies.

---

## 2. Data sources (library-derived; read-only checks against the robot)

From `deebot-client` **18.7.0**, class `twunby` (the T90 PRO OMNI profile):

| Capability | Events | Notes |
|---|---|---|
| `getWorkState` + push `onWorkState` | `StateEvent` (robot), `StationEvent` (station) | the T90 profile wires **both** the robot state and the station state to `GetWorkState`. `onWorkState` carries `robotState.state` × `stationState.state` and the `paused` flag |
| `getStats` + push `onStats` | `StatsEvent(area, time, type)` | `area`/time/type copied verbatim from the payload (the library does no unit conversion). **Measured on the T90:** `area` is m², `time` is **seconds** (1260 s = 21 min); the UI prints minutes |
| `getError` | `ErrorEvent(code, description)` | last code from the payload's `code` list, mapped through the library's error table |
| `getBattery(is_available_check=True)` | `AvailabilityEvent(available)` | robot reachable / unreachable |
| `getPos` | `PositionsEvent` | `deebotPos` + `chargePos`; the hub derives `at_station` from the two poses |
| hub-level | — | `state.driving` (a manual pulse/turn sequence is running) is the only non-robot input |

Subscribing is enough: deebot-client's `EventBus` issues the capability table's refresh
commands (`getWorkState`, `getStats`, `getError`, …) on first subscription. **This repository
adds no polling loop and no new RCP calls.**

### Work-state mapping (`deebot_client/messages/json/work_state.py`)

| `stationState.state` | robot event | station event |
|---|---|---|
| `idle` | robot `idle` → none; robot `cleaning` → `CLEANING` | `IDLE` |
| `goCharging` | `RETURNING` | `IDLE` |
| `goEmptying` | `RETURNING` | `IDLE` |
| `emptying` | `DOCKED` | `EMPTYING_DUSTBIN` |
| `washing` | `DOCKED` | `WASHING_MOP` |
| `drying` | `DOCKED` | `DRYING_MOP` |

`paused == 1` overrides the robot state to `PAUSED`. Only `robotState.state` values `idle`
and `cleaning` are recognised; other pairs are ignored.

---

## 3. The `activity` JSON contract

Added to `GET /api/state` and to **every** WS `state` frame (the hub merges it in
`RobotHub.state`). All keys are always present; unknown values are `null` or `"unknown"`.

```json
"activity": {
  "robot": {
    "state": "cleaning",
    "detail": null,
    "since": 1762112345.25,
    "at_station": false,
    "stats": {"area": 12.5, "time": 240, "type": "freeClean"},
    "error": null
  },
  "station": {"state": "idle", "since": 1762112340.0},
  "available": true,
  "history": [
    {"ts": 1762112345.25, "who": "robot", "state": "cleaning", "detail": null},
    {"ts": 1762112340.0, "who": "station", "state": "idle", "detail": null}
  ],
  "updated": 1762112345.25
}
```

Semantics:

- `robot.state` ∈ `idle | cleaning | returning | docked | paused | error | manual | unknown`.
  The library's `State` IntEnum (`1 IDLE … 6 PAUSED`) is normalized to names; `state.state`
  keeps the name too (history and `stop_everything()` compare names). The simulator already
  emits names, so hardware and simulation produce the same API.
- `robot.detail` is `null` except for manual driving, where it is the running act
  (`forward`, `backward`, `turnLeft`, `turnRight`, `turnAround`).
- `since` is epoch seconds when the current **effective** state began (null when unknown).
  It restarts when the manual overlay clears.
- `at_station` is `true` when both live poses are known and ≤ 75 mm apart, `null` when either
  is unknown. It is recomputed on every `PositionsEvent`, never assumed from a command.
- `stats` is the last `StatsEvent` exactly as reported (never fabricated), else `null`;
  `time` is in seconds (the card prints minutes — measured on the real robot).
- `error` is `{"code": int|null, "description": str|null}`; the last error is kept.
- `available` is a bool, `null` until a `AvailabilityEvent` arrives.
- `history` is newest first, **max 12**, effective-state transitions only (reported robot
  state, manual-driving start/end, station state); each entry is
  `{ts, who, state, detail}` with `who` ∈ `robot | station`.
- `updated` is epoch seconds of the last tracker mutation, `null` initially.

Manual driving is an **overlay, not a state**: while `state.driving` is set the effective
robot state is `manual` with the act as detail; robot state events that arrive meanwhile update
the *reported* state underneath without a history entry; clearing the overlay restores the
latest reported state and records exactly one transition. This is why a manual pulse never
masquerades as a clean.

### UI contract (implemented in `web/`)

- Full-width `<section class="panel activity-panel">` directly after `#banner`, before the map,
  with `<h2>Current activity</h2>` and `#activity-updated` ("live" / "offline" /
  "robot unreachable").
- Required ids: `#activity-robot-badge/main/detail/timer`,
  `#activity-station-badge/main/detail/timer`, `#activity-history`.
- Robot labels: idle→Idle, cleaning→Cleaning, returning→Returning to station, docked→Charging
  (docked at the station; "Fully charged" at 100%) / Docked (away), paused→Paused, error→Error,
  manual→Manual drive, unknown→Unknown. Station labels: idle→Idle,
  emptying_dustbin→Emptying dust bin, washing_mop→Washing mop, drying_mop→Drying mop,
  unknown→Unknown.
- History rows are "HH:MM:SS · Robot started cleaning" / "Station started drying mop", newest
  first, max 8; empty state "No activity yet". Timers are "for 12s" / "for 3m 05s", ticked by
  **one** `setInterval(renderActivityClocks, 1000)`, hidden when `since` is null.
- Offline (the websocket closed) and unreachable (`available === false`) override both cards
  with `Offline` / `Unreachable`, hide their timers and keep the history: stale data is never
  rendered as if it were live.
- Defensive: missing `s.activity` renders "-" instead of throwing; existing map/pad behaviour
  and ids are untouched; no controls, no sends, no new requests.

---

## 4. Simulator model (`--simulate`)

`SimulatedTransport` in `server/hub.py` makes the panel observable and deterministic:

| Action | Emitted activity |
|---|---|
| start | battery 88, `StateEvent("idle")`, WorkMode vacuum, Positions, `AvailabilityEvent(True)`, `StationEvent(IDLE)` |
| clean start (`clean_V2 start`, auto/freeClean/mapPoint) | `StateEvent("cleaning")` + a stats ticker emitting `StatsEvent(area, time)` every **2.5 s** (area +2.5 m², time +60 s) |
| manual pulse (`move forward` …) | **no** robot state event — the hub overlay shows `manual` + act; `move stop` clears it |
| `charge` (`{"act":"go"}`) or `clean_V2 stop_and_return` | `returning` → (1 s) dock at the station + Positions → `docked` → station cycle: **emptying_dustbin 1.5 s → washing_mop 1.5 s → drying_mop 2.5 s → idle** |
| raw `stationAction` `{"act":1,"type":N}` | N=1 emptying_dustbin, N=2 drying_mop, N=4 washing_mop; runs ~**3 s** then idle (cancels any prior cycle) |
| stop | all simulator tasks are cancelled |

---

## 5. Verification

Run the automated suites with a simulator you start yourself; the smoke/browser suites send
commands, so they must never point at the real gateway:

```bash
.venv/bin/python -m unittest discover -s tests -p "test_*.py"          # 105 unit tests
./start.sh --simulate --port 8790 &                                     # background job
.venv/bin/python tests/smoke_test.py http://127.0.0.1:8790              # 66 end-to-end checks
.venv/bin/python .tmp/m5_activity_check.py http://127.0.0.1:8790        # 43 browser checks
```

| Suite | Result |
|---|---|
| Unit (`python -m unittest discover`) | **105/105 pass** — 67 pre-existing + 35 activity tests in `tests/test_activity.py` (state-name normalization, snapshot shape, transitions/`since`, history order/cap, manual-overlay semantics, `at_station`/stats/error/availability, reset, snapshot isolation, hub integration) + 3 gateway-lifecycle tests in `tests/test_hub_lifecycle.py` (startup sends only read-only commands; idle shutdown sends nothing; a running manual sequence still gets `move stop`) |
| End-to-end (`tests/smoke_test.py` against `--simulate`) | **66/66 checks pass** — the 39 pre-existing checks stay green; 27 new activity checks: initial robot/station names + availability, `state.state` is a name, manual overlay during a pulse and gone afterwards, live stats after a room clean, charge docks + station busy state + eventually idle + `at_station`, raw `stationAction` + history, history newest-first/capped, unchanged connected/simulated flags |
| Browser (headless Chrome, `.tmp/m5_activity_check.py`) | **43/43 checks pass** — panel between banner and map, all required ids, idle → cleaning via Room-mode UI, ticking `for Ns` timers, `Robot started cleaning` + timestamped station rows, station busy → idle on charge, identical read-only tab, and after socket close the header says `offline`, both cards switch to `Offline`, the timers hide and the history remains |
| Screenshots | `.tmp/m5-activity-idle.png`, `.tmp/m5-activity-cleaning.png`, `.tmp/m5-activity-station.png`, `.tmp/m5-activity-offline.png` — visually inspected |

The smoke and browser suites start with a read-only `GET /api/state` and **refuse to run**
unless the server reports `simulated: true`, so they cannot command the real robot by
accident. The browser harness also restarts the *simulated* hub for a deterministic baseline.

### Real-robot read-only checks (2026-11-02, fw 1.103.0)

After the simulator work the owner allowed **read-only** access to the robot. No command that
changes robot or station state was sent — every query below is a `get*` RCP, and the shutdown
path that could send `move stop` was not exercised.

| Query | Reply (abridged) | Conclusion |
|---|---|---|
| `getWorkState` | `{"paused":0,"robotState":{"state":"idle","trigger":"app"},"stationState":{"state":"idle","trigger":"app"}}` | answers `code 0`; idle/idle maps to station `IDLE` and no robot event |
| `getStats` | `{"area":14,"time":1260,"type":"","start":"1793648946"}` | area in **m²**, time in **seconds** (21 min) — this corrected the UI, which had printed `time` as minutes |
| `getError` | `{"code":[]}` | no error |
| `getChargeState` | `{"isCharging":1,"mode":"autoEmpty","chargeRate":0}` | maps to robot `DOCKED` |
| `getStationState` | `{"state":0,"content":{"type":0,"motionState":0,"error":[314],"subContent":{"handEmpty":{...}}}}` | **supported by the T90** even though the `twunby` profile does not wire it |
| `getBattery` | `{"value":99,...}` | reachability confirmed |

The live gateway derived the expected panel state from those events: robot `docked` at the
station (`at_station` true), station `idle`, stats `14 m² / 1260 s`, availability true.

**Still not verified:** the `onWorkState`/`onStats` *pushes*, the emptying/washing/drying
phases during a real clean, and the remaining questions in §6. No state-changing command was
sent in any session.

---

## 6. Open questions for the next real-robot session

Remaining M5 items that need a real clean observed (read-only). The units and `getStationState`
questions are now answered in §5; the rest are still open:

1. **Does the T90 push `onWorkState` at all?** ✅ the `getWorkState` refresh answers on
   hardware; whether the robot *pushes* `onWorkState` while cleaning/docking is still
   unverified (none was observed while docked). If it only answers the request, the cards will
   freeze between refreshes — watch the state panel/log during a clean started from the app.
2. **`onStats` push and `type` strings.** ✅ units answered: `area` is m² and `time` is
   **seconds** (the UI converts to minutes). Still open: does the robot *push* `onStats` while
   cleaning, and which `type` strings appear (`""` was observed while docked)?
3. **Station cycle after `charge` / `stop_and_return`.** The simulator models
   emptying → washing → drying → idle. On hardware: does `charge` trigger a station cycle at
   all, in what order, and how long is each phase? The panel should still be correct even if it
   does not, but the browser check's timings are simulator-based.
4. **`getStationState` ✅ answered** — the T90 answers it with `content.type`,
   `content.motionState`, `content.error` and `handEmpty`, even though the `twunby` profile does
   not wire it. Still open: what the `type` values mean for every station phase, and whether it
   is a better source than `getWorkState` during a real clean.
5. **`onWorkState` pairs on this firmware.** The library mapping only handles robot
   `idle`/`cleaning` × station `idle`/`goCharging`/`goEmptying`/`emptying`/`washing`/`drying`
   and the `paused` flag. Does the T90 emit these exact strings, and are there extra values the
   library ignores (which would show as `unknown`)?
6. **Availability semantics.** How quickly does `AvailabilityEvent` flip when the robot is
   unreachable, and does `getBattery(is_available_check=True)` behave as expected on this
   device/battery level? The "robot unreachable" badge is only as good as that event.
7. **Errors.** Does an error arrive as a push or only via the `getError` refresh, and does the
   library's `ERROR_CODES` table cover the T90's codes (otherwise the description is `null`)?
8. **Room names in the robot detail.** The UI resolves the room under the robot from the
   decoded map scene. Check that the pose frame of a real clean lines up with the polygons
   (same millimetre frame as `getPos`, per `docs/map-format.md`) — if not, the "in Kitchen"
   part will be wrong even though the state is right.
9. **Battery-dependent "Fully charged".** The label assumes battery 100 means fully charged
   while docked; check what the robot reports at the end of a charge.

The safest way to finish these is observation only — which is already allowed: keep the
gateway connected, start a clean from the *vendor app*, and watch the activity panel/log. No
command from this repo is needed to answer them.
