# ecovacs-t90-rc

Drive an Ecovacs DEEBOT from a browser: step it around, send it to a point, or clean named
rooms — without the vendor app, using the same cloud API the app uses.

Built and verified against a **DEEBOT T90 PRO OMNI** (`class twunby`, firmware 1.103.0).
The T90 family speaks a newer dialect than the well-known Ecovacs libraries assume, and this
repo documents that dialect in [`docs/protocol.md`](docs/protocol.md).

The gateway is also **brand-neutral, and treats every brand as a family of robot
generations**. The HTTP/WebSocket API, the safety rules, the state cache and the map cache are
a small core (`server/hub.py`, `server/main.py`, `server/map_service.py`) behind the frozen
interfaces in `server/robot/`. A new brand is a package plus one registration line; a new
generation inside an existing brand is a model profile in that brand's catalogue (and, only
when the wire protocol really differs, a brand-internal implementation choice). The resolved
profile, its protocol label and whether it was measured are exposed in `state.device` and
`GET /api/brands`. See [`docs/architecture.md`](docs/architecture.md) and
[`docs/adding-a-brand.md`](docs/adding-a-brand.md).

```bash
./start.sh --login     # first run: installs, logs in, starts serving
open http://127.0.0.1:8766
```

---

## What it does

A small self-hosted gateway plus a single-page UI. The gateway holds the one session the
robot allows, and the browser talks to it over a WebSocket.

The core is brand-neutral: `server/hub.py` owns the safety rules and state, `server/main.py`
the HTTP/WebSocket seam, and every vendor detail sits behind the interfaces in `server/robot/`.
The Ecovacs T90 is the first brand package (`server/brands/ecovacs/`); another brand is a new
package plus one registration line. Inside a brand, each supported generation is a
`ModelProfile` in a model catalogue: `GET /api/brands` lists the known models, their protocol
labels and whether they were measured on hardware.

| Feature | What it actually sends |
|---|---|
| **Step the robot** | `move` with `act` = `forward` / `backward` / `turnLeft` / `turnRight` / `stop` |
| **View the floorplan** | `getMapInfo_V2` vectors + `getMapSet_V2` rooms, served by `GET /api/map`; live pose from the state stream |
| **Click the map to go** | select a point, confirm the exact `mapPoint x,y`, then `clean_V2` with `content.type = mapPoint`; dry-run prints it instead |
| **Tap rooms to clean** | Room mode: tap one or more room polygons (tap again to remove), confirm their names/ids, per-room count and the robot's actual work mode; sends WS `{"type":"rooms","rooms":[id,...],"count":n}`, which becomes `clean_V2` `freeClean` with a `<count>,<id>` pair per room; dry-run prints it instead |
| **Go to a point (manual)** | `clean_V2` with `content.type = mapPoint`, `value = "<x>,<y>"` |
| **Return to station** | `charge` with `{"act":"go"}` — the charging-station pose comes from `chargePos` in `getPos` |
| **Clean rooms (manual)** | `clean_V2` with `content.type = freeClean`, `value = "1,3;1,7"` — one-click escape hatch, no tap confirmation |
| **Vacuum only / mop only / both** | `setWorkMode` |
| **Start a full clean** | `clean_V2` with `content.type = auto` |
| **See what it is doing** | view-only **Current activity** panel: robot + base-station state, live clean stats, timers and recent transitions. It sends nothing and adds no endpoint — the library's T90 profile already fetches `getWorkState`/`getStats`/`getError` and receives the `onWorkState`/`onStats` pushes |
| **See the mission & schedules** | view-only **Current mission** panel (plan, ordered room chips, progress, cleaned-path overlay, area/time curve, session timeline) and **Schedules & plans** panel with computed next runs, plus a read-only `GET /api/trace`. It sends no command; the new reads are `getSched_V2` `{"type":1}`, `getQuickCommand` `{"type":"1"}`, `getTimeZone`, raw `getWorkState`/`getStats` and paginated `getMapTrace` |
| **Anything else** | a raw RCP box — any command the app can send, you can send |

Measured on a T90 PRO OMNI, and used by the UI:

- one `forward` command drives for ~5-15 s, covers **974 mm** in the first measurement
  and **~1.55 m** on a later run on the same floor (a pulse from the dock spends ~4 s
  undocking first), then stops by itself; the gateway measures `state.motion.distance_mm`
- one `backward` command covers **412 mm** in the same time — slower gear;
- a bare `turnLeft` / `turnRight` runs ~4.2 s and covers **≈200°** — far too coarse to aim with;
- so a turn is **interrupted**: send the turn, wait `angle ÷ 51.4°/s`, send `stop`. Three
  measured holds (319/565/1065 ms → 17°/28°/55°) fit a straight line within 1°, and the pad
  offers 15/30/45/90/180° steps;
- there is **no angle field**: `speed`, `time`, `angle`, `degree`, `count` are all accepted and
  silently ignored (the firmware takes unknown fields), so the interrupt is the only lever;
- turns **require an `a` field**; without it the firmware answers `20011 format error`, and
  the value is not an angle (`a=90` and `a=178` both gave ~205°).

Because a command is a discrete pulse rather than a continuous drive, the pad is
**tap-per-pulse**, with an optional repeat count spaced 5.5 s apart — long enough for the
previous pulse to finish.

### Things it refuses to do on your behalf

These exist because a robot that keeps moving after the UI has gone away is the failure mode
that matters:

- **one driver at a time** — a second browser tab is read-only until it takes control; two
  tabs sending `forward` and `stop` fight each other;
- **return-to-station is a deliberate button**, not a side effect — it is disabled in a
  read-only tab and when the robot is already at the station;
- **closing the tab cancels a running pulse sequence** and sends `stop`;
- **`stop` is never throttled**;
- **watchdog** stops motion that is still marked as manually driving when input goes quiet
  and no bounded sequence owns it — a pulse train or a held turn ends with its own stop, so a
  long turn is not mistaken for a dead client;
- **startup is read-only** — connecting sends only the state/map queries the panel needs
  (`getWorkState`, `getStats`, `getError`, `getChargeState`, `getBattery`, `getPos`, map
  reads). No motion command is sent when the gateway starts;
- **crashed process ≠ moving robot, but an idle robot is not nudged** — shutdown sends
  `move stop` only if a manual pulse/turn is still running. The T90 accepts a `move` RCP even
  while docked, so the old unconditional stop on shutdown made a gateway restart look like "the
  robot drove forward by itself"; an idle or docked robot now receives no command at shutdown;
- **motion is tracked to the pose, not to the ack** — after a manual move/turn or a return the
  hub reads the live pose/work state (typed reads, so the replies become normal events) until
  the robot is physically quiet, and publishes `state.motion`. The T90 pushes nothing after a
  manual pulse, so without this the cached pose and `at_station` stayed at their pre-move
  values; a pulse that only starts ~4 s after the ack (it is undocking) is no longer mistaken
  for "did not move", and a `charge` the robot silently ignored is re-sent once.

---

## What you need

- macOS or Linux, Python **3.12+**
- an Ecovacs account with the robot already on your Wi-Fi and mapped (the robot must know its
  map for positions and rooms to be reported)
- network access to Ecovacs' cloud (`portal-eu.ecouser.net`, `gl-<country>-api.ecovacs.com`,
  `mq-eu.ecouser.net`)

No Raspberry Pi, no soldering, no firmware. The robot is only reachable through Ecovacs'
cloud broker, so the robot and this machine can be anywhere.

That list is for the Ecovacs brand. The gateway itself boots without credentials (the UI is
usable with `--simulate` and no account); a different brand supplies its own settings and
link implementation behind the same API.

To drive it from an AI client you also need one that speaks MCP (Claude Desktop, Claude Code,
Cursor, …). No extra gateway setup: the `mcp` SDK is in `requirements.txt`, `./start.sh`
installs it, and the bridge is a client of the gateway you already run.

---

## Setup

### 1. Credentials

```bash
cp .env.example .env
chmod 600 .env
$EDITOR .env          # ECOVACS_EMAIL, ECOVACS_PASSWORD, ECOVACS_COUNTRY
```

`ECOVACS_COUNTRY` is the **alpha-2 country your account was registered in** (e.g. `DE`), not
where you live now. A mismatch is the most common login failure.

The file is gitignored, read by a ~15-line loader with no third-party dependency, no `$`
expansion and no inline-comment stripping — so a password containing `$` or `#` survives
intact. Real environment variables still take precedence over the file.

### 2. Log in once

```bash
./start.sh --login
```

Ecovacs answers the first login from an unfamiliar device with
`1013 "Please update to the latest version to continue."` That is a **risk check**, not a
version problem and not a bad password. This step runs the app's `login2` flow, takes the
verification code Ecovacs e-mails you, and caches the resulting token in
`.ecovacs-account.json` (chmod 600, gitignored). You should not need to do it again until the
token expires.

Skip this and you get a clear error telling you to run it — you will not get a stack trace.

---

## Start it

```bash
./start.sh
```

```
▸ dependencies up to date
▸ serving on http://127.0.0.1:8766   (Ctrl-C to stop)
```

Then open <http://127.0.0.1:8766> — the gateway connects on startup, so battery, position and
rooms are already live. If the cached login has lapsed it starts disconnected and the
**Connect** button reports why.

The script is idempotent: it creates `.venv` once, reinstalls dependencies only when
`requirements.txt` changes, never overwrites `.env`, and refuses to start a second gateway on
a busy port.

| Command | Effect |
|---|---|
| `./start.sh` | set up if needed, then serve against the real robot |
| `./start.sh --simulate` | serve with a fake robot — no account, nothing moves |
| `./start.sh --login` | run the one-time login first, then serve |
| `./start.sh --port 9000` | listen elsewhere |
| `./start.sh --setup-only` | install dependencies and exit |

The script sets `ECOVACS_AUTOCONNECT=1` (the legacy name for `ROBOT_AUTOCONNECT`), so the
robot session opens at boot rather than waiting for a click.

Tuning, if your robot turns at a different speed: `ECOVACS_TURN_RATE_DEG_S` (default 51.4, an
Ecovacs brand setting) is the degrees-per-second used to convert an angle into a hold time; the
rest of the dialect comes from the selected `ModelProfile`. Force one with
`ECOVACS_PROFILE=t90` (measured) or `ECOVACS_PROFILE=legacy` (older dialect, **UNVERIFIED** —
see [`docs/adding-a-brand.md`](docs/adding-a-brand.md#10-adding-a-model-to-an-existing-brand)).
Measure two or three holds with `probe.py turn left --ms 500 --yes` / `--ms 1000 --yes` and fit
`degrees ÷ (rotation ÷ hold_seconds)`.

Prefer to drive it by hand? The script only wraps:

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python -m uvicorn server.main:app --port 8766
```

---

## Using it

### Current activity (M5)

A view-only panel directly under the banner and above the map answers "what is the robot doing
and what is the base station doing?". It never sends anything, adds no endpoint and works in a
read-only tab.

- **Robot card** — `Idle`, `Cleaning`, `Returning to station`, `Charging` (docked, and
  `Fully charged` at 100%), `Docked` (docked but away from the station), `Paused`, `Error`,
  `Manual drive` or `Unknown`, with a state-coloured badge, a detail line and a live
  `for 12s` / `for 3m 05s` timer. The detail names the room under the robot, and shows
  `vacuum · 12.4 m² · 4 min` while cleaning, the distance to the station while returning, the
  battery while docked/idle, and the running act while manual.
- **Base station card** — `Idle`, `Emptying dust bin`, `Washing mop`, `Drying mop` (or
  `Unknown`), a robot-docked/away detail and its own timer.
- **Recent activity** — the last 8 effective-state transitions, newest first, rendered as
  `21:20:06 · Robot started cleaning` / `21:20:13 · Station started drying mop`. The gateway
  keeps the newest 12.
- **Header badge** — `live`, `offline` (the websocket is gone) or `robot unreachable`
  (`AvailabilityEvent` false). In the second and third cases both cards switch to `Offline` /
  `Unreachable` with their timers hidden — a stale "Charging · for 6s" is never shown as if it
  were live. The transition history is kept, because those things did happen.

Data sources, all read-only: `getWorkState` and the robot's `onWorkState` push (robot
`idle`/`cleaning`/`returning`/`docked`/`paused`/`error`, and the base station's
`idle`/`emptying_dustbin`/`washing_mop`/`drying_mop`), `getStats` and the `onStats` push
(`area`, `time`, `type`), `getError`, and the library's availability event. The hub
subscribes to those events and includes an `activity` object in `GET /api/state` and every WS
state frame; the page issues no request of its own — timers are rendered from `since` by one
1 s interval. The exact JSON shape is in
[`docs/activity-view-plan.md`](docs/activity-view-plan.md).

The simulator models it, so the panel is demonstrable with no account and nothing moves: a
clean starts `cleaning` plus a growing `onStats`-like stream (one tick every 2.5 s),
`charge` / `stop_and_return` runs `returning → docked → emptying dust bin (1.5 s) → washing
mop (1.5 s) → drying mop (2.5 s) → idle`, and a raw `stationAction` runs its named state for
~3 s then idles. Manual pulses show as `Manual drive` while `state.driving` is set.

**Read-only verification on the real robot (2026-11-02, fw 1.103.0)** — no state-changing
command was sent: `getWorkState`, `getStats`, `getError`, `getChargeState`, `getBattery` and
`getStationState` all answered `code 0`. Measured facts: `getStats.time` is **seconds**
(1260 s = 21 min) and `area` is m², so the card prints minutes; `getWorkState` returned
`robotState/stationState: idle/idle` while docked; an empty `getError` is `{"code": []}`; and
the T90 answers `getStationState` (`state`, `content.type`, `content.motionState`,
`handEmpty`) even though the `twunby` profile does not wire it. **Still unverified:** the
`onWorkState`/`onStats` *pushes* (the robot stayed docked and no clean was triggered) and the
station's emptying/washing/drying phases during a real clean. The simulator model below is what
the tests cover.

### Current mission and scheduled tasks (M6)

A view-only **Current mission** panel between Current activity and the map, and a **Schedules &
plans** panel after the map. Both work in a read-only tab and send no robot command: the only
new request is a read-only `GET /api/trace`.

- **Current mission** — the plan the robot is executing (or the last completed run), its
  ordered room chips as `done` / `current` / `pending`, a progress bar and `n/m rooms · area ·
  minutes`, the room the robot is in now, a session timeline (started → paused → resumed →
  docked/washing → finished), a small area/time curve, and a **cleaned-path overlay** drawn on
  the map (pen-up breaks preserved, ≤600-point downsample). The source badge says whether the
  plan was attributed from a schedule (`Scheduled · Mon-Fri 09:30`), matched from the executed
  room order (`Matched saved plan`), an app-started run, or not reported.
- **Schedules & plans** — the robot's scheduled tasks sorted by next run (time, weekdays,
  plan, enabled/paused, relative "next in …"), the soonest enabled run, and the saved plans with
  their ordered room names. A disabled schedule is shown greyed as `paused`.
- **Cleaned path** — the toggle fetches `GET /api/trace`; points are millimetres in the map
  frame and `connected: 0` is a pen-up break. The endpoint is served from a hub cache;
  `?refresh=1` forces one read-only re-read.

**Where the data comes from (all read-only `get*`):** `getSched_V2 {"type":1}` (repeat bitmap
is Sunday-first; `content.jsonStr` carries the plan `qcid` and name; `hour`/`minute` are in the
robot timezone from `getTimeZone.data.code`), `getQuickCommand {"type":"1"}` (ordered room
entries; field 1 is the room id; other fields are opaque and preserved raw), raw `getWorkState`
(`robotState.trigger` = `"schedule"` / `"app"`), raw `getStats` (`start`/`cid`/`area`/`time` —
also the mission session identity), and paginated `getMapTrace` (`totalCount` authoritative;
raw int16 coordinates are 10 mm units, multiplied to millimetres; the payload is LZMA on this
firmware — the decoder handles LZMA and zstd; the trace outlives the run).

**How attribution works.** A scheduled run is attributed **exactly**: `trigger:"schedule"` and
`stats.start` inside a `[-2 min, +10 min]` window around a schedule's local occurrence ⇒ that
schedule and the plan referenced in its `content.jsonStr`. An app-started run has **no
robot-reported plan** on this firmware, so the executed room order from the trace is matched as
a **prefix** of a saved plan — only when exactly one plan matches (two observed plans share the
same order, and the trace alone cannot distinguish them); otherwise the executed order is shown
without a plan. The trace is corroboration, not a strict validator: the measured run followed
its 8-room plan in order and then re-cleaned one room afterwards, which is why only the prefix
is trusted.

**Restart while docked.** If the gateway connects after the run ended, `getStats`/`getMapTrace`
still describe the finished run; the mission panel adopts it as a **last-run summary**
(`active: false`) with the same exact attribution, so a restart does not show an empty panel.

The simulator models all of it deterministically (3-room map, 2 plans, 2 schedules, a growing
trace with real base64+zstd frames, `ECOVACS_SIM_MISSION_SOURCE=schedule` to exercise exact
attribution), so the panels are demonstrable without an account and nothing moves. The protocol
evidence is in [`docs/findings.md`](docs/findings.md) E14–E15 and
[`docs/protocol.md`](docs/protocol.md); the trace format correction is in
[`docs/map-format.md`](docs/map-format.md) §5; the full plan/results/open questions are in
[`docs/mission-view-plan.md`](docs/mission-view-plan.md).

The final tree was verified read-only on the real T90 (gateway restarted while the robot sat
docked; no command sent, command log empty): 3 plans (2, 8 and 8 rooms), 3 schedules (2 enabled,
1 disabled one-off) and the robot timezone `Europe/Berlin` were readable with computed next
runs; `GET /api/trace` returned `200` with the real 4,549-point path (`clean_id 474902523`,
millimetre triples, first point `[-480, 190, 0]`); and `state.mission` adopted the finished
scheduled run with exact attribution (`sid 5729`, plan qcid `5092`, `scheduled` trigger),
8/8 rooms done, `executed_rooms [5,7,11,6,8,4,2,10]`, stats 47 m² / 4,380 s and trace total
4,549. The live UI screenshot (gitignored) is `.tmp/m6-live-ui.png`. The 590-test unit suite,
the 112-check smoke suite and the 84-check headless-browser suite all pass (see
[Tests](#tests)).

### The map

The map panel draws the floorplan as soon as the gateway connects. It is **vector data in
millimetres**, not a bitmap: the outline and room polygons come from `getMapInfo_V2`, the
names/centres from `getMapSet_V2`, and the robot marker/heading updates from the state stream.
The viewport transform is a simple fit + y-flip (the map `angle` is applied too); no pixel
calibration is involved.

The gateway serves the scene at `GET /api/map` and caches it under `.cache/maps/` (gitignored)
keyed by `mid` + `backupId` + `mts`. **Reload map** forces a fresh read from the robot. If the
map cannot be loaded, the panel says why and retries in the background.

**Point mode / click-to-go (M3).** Hovering the canvas previews the candidate coordinate
and a crosshair; a click only **selects**. The target is rounded to whole millimetres, drawn with a marker and
a dashed line from the current pose, and the readout shows `x`, `y`, the distance in metres
and the room it falls in. Nothing is sent yet. The confirmation bar shows the exact
`mapPoint x=<x>, y=<y>` value and the `clean_V2` payload; only **Confirm — send robot**
sends it. **Cancel** or <kbd>Esc</kbd> clears the target.

- **Dry run** is a visible, default-off toggle. Confirming with it on prints the exact
  coordinate and payload to the banner and the browser console, says the robot was **not**
  commanded, and keeps the target selected so it can be sent for real after switching dry-run
  off. The confirmation step cannot be skipped.
- Points outside the floorplan bounds are rejected. Points inside the bounds but outside every
  room polygon are selectable with an orange warning (hallways can be outside the room set),
  and sending is not blocked.
- A read-only tab can still hover and select, but **Confirm** is disabled with
  "take control first"; **Take control** claims the drive lease.
- A pending target is cleared on map reload, map-id change, disconnect, Cancel or Escape.
- The manual **Go to point** fields in Spot cleaning are still the exact-coordinate escape
  hatch and send on one click; they do not go through this confirmation flow.

**Room mode (M4).** A **Point / Room** toggle sits in the map header; **Point** is the
default, so the M3 flow above is unchanged. Switching modes clears a pending target or room
selection, and an ordinary map click can only do one thing.

- In Room mode the polygon under the pointer is highlighted and the pointer readout shows
  the room name and `room_id`. A tap only **toggles** selection: tapping a new room adds it,
  tapping a selected room removes it. If a tap lands outside every room the whole selection
  clears and the banner says "no room here". Overlapping polygons resolve to the smallest
  absolute area (ties keep scene order), and boundary points count as inside, so a shared
  wall also has a deterministic answer. Selected rooms are shown and sent in ascending
  `room_id` order.
- The confirmation bar lists every selected room, the per-room count and the robot's
  **actual** `state.work_mode`, followed by the exact `freeClean` value and `clean_V2` body.
  For example, two rooms at count 1 preview
  `Clean 2 rooms: Living room (room 1), Kitchen (room 2) · count 1 each · work mode vacuum`,
  `freeClean "1,1;1,2"` and
  `clean_V2 {"act":"start","content":{"type":"freeClean","value":"1,1;1,2"}}`. Only
  **Confirm — clean 2 rooms** sends. It sends the driver-gated WS message
  `{"type":"rooms","rooms":[1,2],"count":1}`; the server builds the `freeClean` payload with
  one `<count>,<id>` pair per room. The UI does not use `POST /api/rooms`, and no new endpoint
  was added.
- **Count** is the existing `#rooms-count` (1–5) in Spot cleaning — the same single control
  the manual Rooms field uses. It applies to **each** selected room; the preview says
  "count N each" and the payload repeats it. An out-of-range value is shown as invalid and
  blocks the send; it is not silently clamped. **Work mode** is read from `state.work_mode`.
  If it is unknown the bar says "unknown" and warns; changing the mode picker only adds an
  "Apply first" warning, because the robot keeps its current mode until **Apply** is pressed.
- **Dry run** applies here too: confirming prints the exact `freeClean` value and `clean_V2`
  body to the banner and console, says the robot was **not** commanded, and keeps the
  selection intact.
- A read-only tab can switch modes, hover and select one or more rooms, but its clean button
  is disabled with "take control first" and **Take control** claims the lease.
- A pending room selection is cleared on map reload, map-id change, disconnect, mode switch,
  Cancel, Escape and **Return to station**. The room confirm is disabled while a manual
  pulse/turn is running, and the hub stops that sequence before sending `freeClean`.
- The manual **Rooms** field remains a one-click escape hatch for comma-separated ids; it
  does not use the tap confirmation flow.

**Station.** The blue house on the map is the charging station. Its pose comes from
`chargePos` in `getPos` (the robot pose is `deebotPos`); the gateway exposes it as
`state.station` and the marker follows it live. **Return to station** in the map header sends
`charge {"act":"go"}`. It is disabled in read-only tabs and once the robot is within 75 mm of
the station, and it clears any pending click-to-go target or room selection before sending.
The command is the one listed by `deebot-client`'s T90 profile; it was exercised on the real
robot during the motion-tracking work (see [`docs/findings.md`](docs/findings.md), E13).

### The pad

| Control | Sends | Keyboard |
|---|---|---|
| ▲ | `move forward` (≈1.0–1.6 m measured on a T90; `state.motion` reports the real distance) | `W` |
| ▼ | `move backward` (≈0.41 m) | `S` |
| ◀ ▶ | turn by the selected angle (15/30/45/90/180°) = `turnLeft`/`turnRight` then a timed `stop` | `A` / `D` |
| ■ | `move stop` | `space` |
| STOP EVERYTHING | `move stop`, then `clean_V2 stop_and_return` if it was cleaning | — |

Forward and backward are **one command per tap**. "pulses per tap" repeats it 1–10 times with
a 5.5 s gap so each pulse can finish — that is how you cross a room without mashing the arrow. The **last step**
readout in the State panel shows the `Δx/Δy` measured from the robot's own poses, so you can
calibrate what a pulse is worth in your flat.

### Spot cleaning

- **Mode** — `vacuum` / `mop` / `vacuumAndMop` via `setWorkMode`. Set it *before* the point
  clean: the robot applies the current mode, it does not take a mode per command.
- **Go to point** — robot coordinates in **millimetres** (the frame `getPos` reports). Press
  **Current** to seed the fields with where the robot is now. `⟨x,y⟩` is sent as `mapPoint`.
- **Rooms** — comma-separated room ids; the State panel lists the ids the map reports
  (e.g. Bathroom 2, Kitchen 4, Hall 6, Salon 11). The value sent is
  `"<count>,<room>[;<count>,<room>]"`, with the count applying to each room. This is a
  one-click escape hatch and does not use the map's tap confirmation. Its `#rooms-count`
  control is the same one Room mode uses for multi-room selection.
- **Start auto clean** — a normal full clean.

### Raw RCP

The escape hatch the whole project is built on: pick a command name and a JSON body and it
goes out on the wire. Useful for reading state without a UI (`getPos`, `getChargeState`,
`getCachedMapInfo`) and for trying commands this UI does not wrap yet.

### State panel

Battery, robot state, work mode, position (`x`, `y`, heading `a`), last step, rooms, and a
live command log with the reply code and round-trip time. A command that fails shows its code
and message instead of silently doing nothing.

---

## Control it from an AI agent (MCP)

The gateway can also be driven from an AI client through **MCP** (Model Context Protocol): a
small MCP server in `server/mcp_server/` exposes 14 tools that read the robot and command it,
with the same safety rules and the same single robot session. It is a client of the gateway's
HTTP API, not a second driver, so there is nothing new to start: run the gateway as usual, then
point an AI client (Claude Desktop, Claude Code, Cursor, …) at `python -m server.mcp_server`.

```bash
./start.sh                                            # or ./start.sh --simulate
.venv/bin/python -m server.mcp_server --check         # gateway reachable? read-only
.venv/bin/python -m server.mcp_server --print-config  # paste-ready client JSON

# or let the helper do the wiring and the check for a specific client:
.venv/bin/python tools/mcp_clients.py status                  # gateway + installed clients
.venv/bin/python tools/mcp_clients.py print claude-code       # paste-ready, no writes
.venv/bin/python tools/mcp_clients.py install codex --apply   # write the client config
.venv/bin/python tools/mcp_clients.py verify                  # real MCP handshake, 14 tools
```

Add the printed block to the client's MCP config (Claude Desktop: *Settings → Developer → Edit
Config*), or for Claude Code:

```bash
claude mcp add --scope user ecovacs-robot -- /abs/path/.venv/bin/python /abs/path/tools/mcp_server.py
```

Per-client procedures for Claude Code, Claude Desktop, Codex CLI, OpenCode, Cursor, VS Code,
Gemini CLI and other MCP hosts — exact paths, snippets, health checks, troubleshooting — are
in [`docs/mcp-clients.md`](docs/mcp-clients.md).

The tools are `robot_status` / `robot_map` (read-only), `robot_connect`, `robot_move` /
`robot_turn` / `robot_stop`, `robot_goto`, `robot_clean_rooms`, `robot_set_work_mode`,
`robot_start_clean`, `robot_return_to_station`, `robot_raw`, and `robot_settle` /
`robot_wait_for_idle`. Arguments have defaults where it makes sense, so most tools work as a
bare call; the ones that address something (a goto coordinate, room ids, an RCP name) say so.
Motion and cleaning commands are capability-gated before anything is sent; `robot_stop` is the
escape hatch and always sends; `ROBOT_MCP_DRY_RUN=1` makes every command return exactly what it
*would* send, with no command reaching the robot.

The bridge cannot replace the gateway and does not take the UI's drive lease: with the agent
and a browser tab both controlling the robot, the last command wins — `robot_stop` is the
panic path. Startup, connecting and the read tools send no motion command.

**Verified against the simulator first and, later, the real robot.** The bridge was built on
`SimulatedLink` (fake robot); it has since been exercised end-to-end against the DEEBOT T90
PRO OMNI through the gateway's physical-motion tracker — status, a measured move, a turn and
a return to the dock (see [`docs/mcp.md#verification`](docs/mcp.md#verification)). The robot
was commanded only for that recorded session and returned to its dock. The full guide — client
configs, the tool reference with side effects and return shapes, the configuration variables,
the safety model (including what is *not* protected), troubleshooting and the verification
record — is in [`docs/mcp.md`](docs/mcp.md).

---

## Measuring your robot

The probe is the instrument behind the numbers above. It shares the credentials and the MQTT
code with the gateway, so anything it measures applies directly to the UI.

```bash
.venv/bin/python tools/probe.py devices                # class, model, profile support
.venv/bin/python tools/probe.py dump                   # live battery/pose/map/rooms
.venv/bin/python tools/probe.py mapdump --pose         # map replies + decoded JSON (read-only)
.venv/bin/python tools/probe.py step forward --dry-run  # read the pose, send nothing
.venv/bin/python tools/probe.py step forward --yes     # one pulse, sampled pose → distance
.venv/bin/python tools/probe.py step turnLeft --yes    # degrees per turn command
.venv/bin/python tools/probe.py raw getPos '["deebotPos"]'
.venv/bin/python tools/probe.py move forward --yes
.venv/bin/python tools/probe.py stop --yes             # panic
.venv/bin/python tools/probe.py goto -2900 -5500 --yes
.venv/bin/python tools/probe.py rooms 3 7 --yes
```

`step` sends exactly one command, polls `getPos` for ten seconds, and prints the raw delta,
the implied metres under both mm and cm assumptions, when the motion settled, and whether the
pose was *still changing* at the end — which is what distinguishes a self-terminating pulse
from a continuous drive. Anything that moves the robot requires `--yes`; `--dry-run` does only
the read-only part.

`mapdump` is read-only by construction and cannot move the robot. It discovers the active map,
fetches all four V2 map RCPs, and writes raw plus decoded JSON to `docs/map-raw/` — which is
**gitignored** because it is the flat's floor plan. The format and the two map answers are in
[`docs/map-format.md`](docs/map-format.md). The decoder uses Python 3.14's stdlib
`compression.zstd`; on 3.12/3.13 install the optional `zstandard` package.

Write results into [`docs/findings.md`](docs/findings.md). That file is the part other T90
owners will actually use.

---

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `1013 Please update to the latest version` | risk check on a new device. Run `./start.sh --login` (or `tools/login.py`). |
| `login rejected by Ecovacs` | wrong e-mail/password, or `ECOVACS_COUNTRY` ≠ the account's registration country. |
| `connection refused` at `127.0.0.1:8766` | nothing is running. Start it with `./start.sh` and leave the terminal open. |
| `something is already listening on …` | a gateway is already up (that is the one serving). Stop it or pass `--port`. |
| Robot does not move, reply code `0` | it may be docked, or that command has no effect from its current state. After a manual pulse the T90 pushes no pose; the hub's `state.motion` tracker reads the live pose instead, so check `motion`/`position` in `/api/state` rather than the ack. A pulse from the dock can take ~4 s to visibly start (undocking). |
| Command accepted but the robot does not move, and `state.log` shows `code: null` | the command never reached the robot: deebot-client's HTTP relay can reset the connection. It used to look like a success with no firmware code; the link now raises and the hub shows `command failed: …` in `state.error` (and `robot_move` reports `moved: 0` with the error). Retry deliberately — the bridge never re-sends a move by itself. |
| Cached pose / `at_station` stuck at the pre-move value | the old gateway only listened to pushes. With the motion tracker a manual move/turn/return refreshes the pose until the robot is quiet, and rewrites `docked`/`idle` from it; restart the gateway after pulling. |
| `return_to_station` accepted (`charge`/`go`, code `0`) but the robot stays put | the T90 sometimes takes the RCP and ignores it. The tracker re-sends it once if no movement is seen within 12 s **and** the live pose is readable **and** no other command has been issued since (a panic stop always wins); if it still does not start, send the return again (or use the vendor app) and watch `state.motion`. |
| Reply code `20003 rcp not support` | this firmware does not implement that command at all. |
| Reply code `20004 get act fail` | missing fields for the requested `act` — the app usually sends more. |
| Reply code `20011 format error` on a move | wrong payload shape — turns require the `a` field (the UI adds it). |
| Reply code `20004 unkown act type` | `SpinLeft`/`SpinRight` are the older generation's names; this firmware wants `turnLeft`/`turnRight`. |
| Positions are `null` | the robot is not on a map yet, or has not published since the gateway connected. `probe.py dump` shows raw events. |
| Room list empty | the map has no named rooms. Use numeric ids from the app instead. |

---

## How it works

```text
browser (web/)                 AI agent host (Claude Desktop / Code / …)
   │  HTTP + WebSocket            │  MCP stdio (or streamable HTTP)
   │  /api/state, /api/map,       ▼
   │  /api/trace, /ws   python -m server.mcp_server   (a client of the HTTP seam)
   │                              │  the same routes + POST /api/charge
   ▼                              ▼
server/main.py             FastAPI seam: routes, drive lease, WS dispatch
   ▼
server/hub.py              RobotHub: single writer, watchdog, pulse/turn orchestration,
   ▼                       capability validation, command log, state cache, activity model,
   ▼                       read-only automation/mission pollers
server/mission.py          pure current-mission + schedule next-run model
server/robot/              brand-neutral contracts (RobotDriver, events, capabilities, …)
   ▲
   │  implements the contracts
server/brands/ecovacs/     EcovacsDriver, ModelProfile, EventBus adapter, T90MapProvider
   ▼
CloudLink / SimulatedLink  native deebot-client events up, RCP requests down
   ▼
Ecovacs cloud (MQTT/TLS 443)  ──►  robot + charging station
```

The core rectangle knows no brand: the Ecovacs package is one implementation of the contracts,
and the simulated robot runs the same `EcovacsDriver` with `SimulatedLink` injected — so
`--simulate` exercises the production translation path, not a shadow one. A robot with no
floorplan or no station simply declares that in its capability object.

The MCP bridge is outside that rectangle: it holds no robot session and translates MCP tool
calls into HTTP calls on the same seam the browser uses.

**Motion is pull, not push, after a manual command.** The measured T90 acknowledges a `move`
in ~100 ms and then drives for up to ~15 s (a pulse from the dock first spends ~4 s undocking)
without publishing a single pose/state event. `RobotHub` therefore tracks a manual move, a
turn and a return by calling `RobotDriver.refresh_state()` — typed `getPos` + `getWorkState`
reads whose replies are published as the normal canonical events — until the pose has been
quiet for 2.5 s (a measured hop can pause for ~2 s). It exposes `state.motion {active, kind, elapsed_s, quiet_s, distance_mm,
heading_change_deg, …}` while tracking, and only then rewrites the coarse `docked`/`idle` state
from the live pose. A return the robot ignored (accepted with code `0`, then no movement) is
re-sent once and reported as `settled: false` if even that does not start it. MCP's
`robot_move`, `robot_turn`, `robot_settle` and `robot_wait_for_idle` wait on that tracker, so
"settled" now means physically settled.

The Ecovacs protocol, in one paragraph: log in over REST (`gl-<country>-api.ecovacs.com`, md5 +
RSA signed) to get a token, open MQTT over TLS to `mq-<continent>.ecouser.net:443` with
`{user_id}@ecouser/{client_id}` as the client id, subscribe to `iot/atr/…` and `iot/p2p/…`,
and publish JSON envelopes `{"header": {"pri","ts","tzm","ver"}, "body": {"data": …}}`.
Replies carry a firmware version and a `code`: `0` ok, `20003` not supported, `20004` bad act,
`20011` unknown type. Full command reference: [`docs/protocol.md`](docs/protocol.md).

**The HTTP/WebSocket API is deliberately a seam.** `GET /api/state`, `GET /api/brands`,
`GET /api/map`, `GET /api/trace` (read-only cleaned path, M6), `POST /api/connect`,
`/api/stop`, `/api/drive/{act}`, `/api/turn`, `/api/goto`,
`/api/rooms`, `/api/mode`, `/api/clean`, `/api/charge`, `/api/raw`, plus `WS /ws`. The MCP
bridge is a second consumer of that seam and needed only one new route (`/api/charge`) to
cover the same control set as the UI. `GET /api/state` carries
`device.brand`/`device.model`, the resolved `device.profile`/`profile_label`/`protocol`/
`profile_verified`/`profile_supported`, and a `capabilities` object (drive acts, turn style,
clean types, station/map/raw support); the browser disables controls from the capabilities and
shows the profile status, never from a brand name. Since M6 it also carries `automation`
(plans/schedules/timezone/next runs) and `mission` (current or last run, attribution, per-room
progress, stats curve, trace summary), fed by two capped read-only poll loops; the cleaned path
itself is served separately by `GET /api/trace` so the state frames stay small. `GET /api/brands`
is connection-free: it lists every registered brand and its model catalogue (`id`, `label`,
`protocol`, `verified`, `note`, matching rules, declared capabilities). Swapping the Python
gateway for a Java or TypeScript one later should not require touching the UI.

**A brand is a family of robots.** Adding a brand means implementing `RobotDriver` +
`BrandPlugin` (including `known_models()`) and registering the plugin — no edits to the hub,
the API or the UI. A new generation inside an existing brand is a `ModelProfile`/catalogue
entry; when its wire protocol differs, the brand selects a different underlying implementation
internally and the core still only sees the same `RobotDriver` contract. Start at
[`docs/adding-a-brand.md`](docs/adding-a-brand.md) (the "add the next generation" walkthrough);
the layering, interface table and SOLID mapping are in
[`docs/architecture.md`](docs/architecture.md).

---

## Why not modify the vendor app?

|  | patch the APK | this gateway |
|---|---|---|
| gets you the feature | yes | yes |
| repackage, re-sign, strip pinning | required | no |
| survives app updates / Play Integrity | no | n/a |
| publishable on GitHub | no (redistributing their code) | yes |
| effort | high, brittle | low, reusable by Home Assistant or a script |

[REA](https://github.com/morluto/rea) is still the right tool — for *research*, to read the
joystick's command builder out of the APK — not for shipping a modded app.

---

## Tests

```bash
.venv/bin/python -m unittest discover -s tests -p "test_*.py"   # unit suite
./start.sh --simulate --port 8790 &                              # then:
.venv/bin/python tests/smoke_test.py http://127.0.0.1:8790       # end-to-end suite
.venv/bin/python tests/mcp_smoke_test.py http://127.0.0.1:8790   # end-to-end MCP suite
```

Start a fresh `--simulate` gateway for each end-to-end suite (or restart between them): each
expects the fake robot's initial pose and leaves it docked when it finishes.

On the final tree (2026-11-03): **590 unit tests pass**, the simulator smoke suite passes
**112/112 checks**, the M6 headless-Chrome suite passes **84/84 checks**, and the Node viewport
tests pass **11/11**. The same suites are the verification record for the M6 milestone below.

The smoke test refuses to run unless the server reports `simulated: true` (a read-only GET
first, before any command is sent), so it cannot command the real robot by accident. The MCP
smoke test does the same, then launches the real stdio MCP server with the SDK client and
exercises every tool against the simulator, including a second dry-run server that must send
no command (while `robot_stop` still reaches the gateway).

Unit tests cover the credential-file guarantees, the `login2`/risk-verify state machine, the
map-payload decoder, the generic map loader/disk cache (a fake `MapProvider` and synthetic zstd
payloads, so no real floor plan is committed), the simulator's room centres and multi-room
`freeClean` parser, the brand-neutral contracts (capability payload shape, the turn-hold model,
`CommandResult` wire shape, registry behaviour and protocol conformance of the test doubles),
the model-family contracts (`DeviceMatch`/`ModelProfile`/`ModelCatalog` matching order, forced
and borrowed resolution, `/api/brands` description without a connection) together with a fake
two-generation brand driven through the same hub and API, the pure activity model
(state-name normalization from the library's IntEnums, ints
and strings; the manual-driving overlay and exactly which transitions history records; history
order and the 12-entry cap; `since` restarts; stats/error/availability; reset), the gateway
lifecycle over an injected fake driver (startup sends only read-only commands; an idle shutdown
sends no `move` — a running manual sequence still gets `stop`), the hub command and safety rules
over that fake driver (pulses, hold turns, watchdog, panic stop, capability validation, the
live motion tracker: pose polling, settle, docked/idle reconciliation, return re-send), the
Ecovacs driver's typed live read (`getPos`/`getWorkState` through `RobotLink.send_typed`)), the
HTTP 400/502 mapping for unsupported commands and link failures, the Ecovacs per-generation
model profiles and canonical event adapter (through a recording `RobotLink`) and the browser
viewport transform. The M6 additions cover the Ecovacs automation parsers (`getSched_V2`
weekday bitmap, `content.jsonStr` plan reference, plan content order/count/raw params, trace
pages/breaks/units, the run trigger and the raw `getStats` run identity), the pure mission
model (exact schedule window, inferred-prefix attribution with its ambiguity rule, dwell-filtered
executed rooms, point-in-polygon incl. boundary/degenerate cases, sample cap/reset, last-run
adoption, schedule next-run arithmetic incl. Sunday/disabled/one-off/DST), capability gating
for a profile without automation, the trace endpoint's cache/refresh/status semantics, hub
integration (failed reads surfaced not raised, loops cancelled on close), a wire-level test
proving every startup/monitor RCP is a `get*`, and a direct wire test of the trace/`getStats`
reads.
The MCP bridge has its own hermetic tests (`tests/test_mcp_server.py`): a fake gateway client
and a fake HTTP gateway pin the tool payloads, argument validation and clamping, dry-run,
capability gating before the HTTP call, `robot_stop` always reaching the gateway, quiet
startup/tool listing, 400/502 detail mapping, the new `POST /api/charge` route, and an
in-process MCP client round trip for the 14 tools and their schemas.
The transform tests run the same `web/viewport.js` the UI loads, through
Node (`node --test tests/viewport.test.js`, also invoked by `tests/test_viewport.py`; skipped
without Node 18+), and check the forward/inverse pair for map angles 0/90/180/270 plus
point-in-bounds and room hit testing: gap/outside points, boundary-inclusive edges, and
smallest-area resolution for overlapping polygons. The end-to-end suite runs against the
simulator and covers connecting, the map endpoint, the drive lease, a pulse round trip, stop
halting motion, a `mapPoint` round trip, a return-to-station round trip, single- and
multi-room `freeClean` cleans (exact bodies with one pair per room, room-centre end pose,
pulse interruption), a driver disconnect cancelling a sequence, read-only rejection, lease
takeover and panic stop — plus the activity view: initial robot/station states and
availability, the manual overlay during a pulse and its removal afterwards, live stats after a
room clean, the charge / `stop_and_return` station cycle (docked, a busy station state, then
idle, with `at_station` true), raw `stationAction`, history ordering/cap and unchanged
connected/simulated flags. It also pins the model-family contract: `GET /api/brands` lists the
Ecovacs catalogue (T90 measured, legacy UNVERIFIED), `device.brand`, `device.profile`,
`device.profile_verified`, `device.profile_supported`, the capability object and `limits` are
present in `/api/state`, and the simulated T90 declares every drive act, every clean type, a
map, a station and raw commands. Since M6 it also covers the automation snapshot (2 plans,
2 schedules, `next_run`), the `/api/trace` shape and cache, a simulated room clean evolving the
mission (plan attribution, progress, growing trace points), the last-run summary after the
stop, and the read-only command log staying clean.

There is also a headless-Chrome check of the *rendered* panel (needs Google Chrome):
`.tmp/m5_activity_check.py <url>`. It asserts the panel sits between the banner and the map, the
robot label is `Idle` at the start and `Cleaning` after a clean started through Room mode, the
timers match `for Ns` and tick, the history rows carry `HH:MM:SS` timestamps (including
`Robot started cleaning`), the station label goes `Emptying dust bin` / `Washing mop` /
`Drying mop` on charge and back to `Idle`, a second read-only tab renders the same panel, and
closing the socket shows `offline` with both cards switched to `Offline`, their timers hidden
and the history still visible. Screenshots are written to `.tmp/m5-activity-*.png`. The harness
and its screenshots live in `.tmp/` and are gitignored. **This M5 harness is stale, not
failing:** M6 inserts the mission panel between the activity panel and the map and adds a third
simulator room, so its panel-order/room-count assertions no longer apply; the M6 harness below
supersedes it.

The M6 headless-Chrome check is `.tmp/m6_browser_check.py <url>` (fresh `--simulate` server):
it asserts the panel order banner → activity → mission → map → schedules → controls and every
pinned id, the schedules/plans rows (enabled/disabled, next-run text), a UI-driven room clean
with done/current/pending chips, a progress bar that advances, a drawn cleaned-path overlay
(pixels change; pen-up breaks and ≤600-point downsample), the session timeline, the summary
after the run, a read-only tab that renders identically and sends nothing, graceful degradation
with missing keys, and no console errors — **84/84 checks**, screenshots
`.tmp/m6-mission-active.png`, `.tmp/m6-mission-trace.png`, `.tmp/m6-mission-summary.png`,
`.tmp/m6-schedules.png`. The harness and screenshots are gitignored.

---

## Roadmap

- **done** — MCP server (`python -m server.mcp_server`): 14 MCP tools over stdio, with an
  optional streamable-HTTP transport, covering status/map, connect, move/turn/stop, point
  clean, room clean, work mode, full clean, return to station, raw RCP and settle/idle waits.
  It is a client of the gateway's HTTP seam, not a second robot driver; the one new route it
  needed was `POST /api/charge`. Safety: no motion on start/list/connect, capability gating
  before the HTTP call, dry-run for every command, `robot_stop` always sent. **Verified
  against the simulator first and later on the real T90** (status, a measured move, a turn and
  a return to the dock; recorded in [`docs/mcp.md#verification`](docs/mcp.md#verification)).
  Guide: [`docs/mcp.md`](docs/mcp.md); client wiring: [`docs/mcp-clients.md`](docs/mcp-clients.md).
- **done** — brand/model-pluggable architecture: the core depends on the interfaces in
  `server/robot/` (`RobotDriver`, `EventSource`, `MapProvider`, `RobotLink`, `BrandPlugin`);
  all Ecovacs code is in `server/brands/ecovacs/`. A brand is a *family*: its model catalogue
  (`ModelProfile` + `DeviceMatch` + `ModelCatalog`, with protocol label and verification
  status) is exposed through `GET /api/brands` and the resolved generation through
  `state.device.profile*`. A new brand is a package plus plugin registration; a new generation
  is a catalogue entry (plus a brand-internal implementation only if the protocol differs).
  Contract and layering: [`docs/architecture.md`](docs/architecture.md); the generation
  walkthrough: [`docs/adding-a-brand.md`](docs/adding-a-brand.md).
- **next** — finish the activity verification on the real robot. The read-only queries are done
  (see the activity section: `time` is seconds, `getStationState` is supported), but the
  `onWorkState`/`onStats` *pushes* and the emptying → washing → drying phases during a real
  clean are still unobserved, because no clean was triggered in the read-only session.
- **done** — startup/shutdown no longer nudges the robot: startup is provably read-only (a unit
  test records every command the hub sends while starting), and shutdown sends `move stop` only
  when a manual pulse/turn is still running.
- **next** — find out whether a rotation smaller than ~200° is reachable (a speed or duration
  field the app may send); a ~200° step is coarse for manual positioning.
- **done** — current activity view (M5): view-only robot/base-station cards, live stats,
  timers, recent-transition history, read-only and offline states, a deterministic simulator
  model and a headless-browser check. The read-only queries were verified on the real robot;
  the push messages and the station's busy phases during a real clean are still open. The plan
  and open questions are in [`docs/activity-view-plan.md`](docs/activity-view-plan.md).
- **done** — current mission & scheduled tasks (M6): view-only plan/room progress, cleaned-path
  map overlay, stats curve, session timeline and schedules/plans panel with computed next runs.
  Read-only `getSched_V2`/`getQuickCommand`/`getTimeZone`/`getWorkState`/`getStats`/`getMapTrace`
  reads, a pure attribution model (exact schedule content + start window; inferred prefix match
  for app runs, which stays ambiguous when plans share an order), last-run adoption after a
  restart while docked, a deterministic simulator and headless-browser checks. Protocol
  evidence: [`docs/findings.md`](docs/findings.md) E14–E15; trace format:
  [`docs/map-format.md`](docs/map-format.md) §5; plan/results/open questions:
  [`docs/mission-view-plan.md`](docs/mission-view-plan.md).
- **done** — map view M4 (room taps): Point/Room mode, multi-room tap selection with a
  per-room count and the robot's actual work mode, dry-run/read-only, and an observable
  simulator. M1–M4 results are in [`docs/map-view-plan.md`](docs/map-view-plan.md); the
  measured map schema is in [`docs/map-format.md`](docs/map-format.md).
- room presets ("mop under the table": room + mode + count).
- battery guard for long pulse sequences.
- webhook / Telegram / Home Assistant hooks.
- upstream a `Move` command and `CleanMode.MAP_POINT` to
  [client.py](https://github.com/DeebotUniverse/client.py) — both are currently only reachable
  through the generic custom-command path.

---

## Safety and legal

- The robot **drives**. Clear the floor, keep pets and cables out of the way, and keep
  `probe.py stop --yes` or the panic button within reach the first time you use a new command.
- Reverse engineering for interoperability is expressly permitted in the EU/Germany
  (§ 69d/69e UrhG). Circumventing effective technical protection measures is a separate,
  restricted question (§ 95a UrhG): pin-stripping and traffic capture **on your own device for
  your own interoperability research**, yes; redistributing their app, keys or certificates,
  no. Not legal advice.
- `.env` and `.ecovacs-account.json` hold account credentials and an access token. Both are
  gitignored and chmod 600. Check `git check-ignore -v .env .ecovacs-account.json` before your
  first push.
- Ecovacs' cloud endpoints can change or rate-limit without notice; their ToS may forbid things
  local law permits.

---

## Repo layout

```text
start.sh              prepare + start (idempotent; --simulate, --login, --port)
server/robot/         brand-neutral contracts: identity, capabilities, canonical events,
                      CommandResult, RobotDriver/EventSource/MapProvider/RobotLink,
                      BrandPlugin/BrandRegistry, model family (DeviceMatch/ModelProfile/
                      ModelCatalog) and describe_brands()
server/config.py      gateway-wide Settings (ROBOT_* names, legacy ECOVACS_* fallbacks)
server/hub.py         the brain: single writer, pulse/turn queue, watchdog, capability
                      validation, command log, state cache, activity integration,
                      read-only automation/mission pollers
server/activity.py    pure "what is it doing?" model: state names, manual overlay, history
server/mission.py     pure "what is it supposed to be doing?" model: session identity,
                      exact/inferred plan attribution, dwell-filtered room progress,
                      stats curve, schedule next-run arithmetic
server/main.py        FastAPI HTTP + WebSocket seam; registers the built-in brands once;
                      GET /api/brands exposes the model catalogues, GET /api/trace the
                      cleaned path
server/env.py         tiny `.env` reader for local credentials (no dependencies)
server/mcp_server/    MCP bridge: stdio (and optional streamable HTTP) MCP server; an HTTP
                      client of the seam with 14 tools, no robot session of its own
server/map_service.py generic map cache/scene service (consumes a brand MapProvider)
server/brands/ecovacs/ the Ecovacs brand family: EcovacsDriver, CloudLink/SimulatedLink,
                      EventBus adapter, T90MapProvider, models.py catalogue (EcovacsModel,
                      T90 measured / legacy UNVERIFIED, per-generation protocols), auth +
                      map decoder + simulator map
web/                  dependency-free UI: capability-driven pad, map canvas, point/room modes,
                      spot cleaning, raw RCP, current activity, current mission,
                      schedules & plans, cleaned-path overlay
web/viewport.js       forward/inverse map viewport transform (also unit-tested under Node)
tools/login.py        one-time interactive login
tools/probe.py        protocol probe: devices, dump, mapdump, step, move, goto, rooms, raw, stop
tools/mcp_server.py   launcher for `python -m server.mcp_server` used by AI-client configs
tools/mcp_clients.py  print/install/uninstall/verify MCP client configs (Claude Code/Desktop,
                      Codex, OpenCode, Cursor, VS Code, Gemini CLI) and the stdio handshake
tests/                unit tests + end-to-end suite (tests/support.py: brand-neutral fakes)
docs/architecture.md  layers, interfaces, flows, canonical vocabulary, SOLID mapping
docs/mcp.md           MCP guide: AI-client setup, the 14 tools, safety model, verification
docs/mcp-clients.md   wiring the MCP bridge into AI hosts: per-client configs, helper script,
                      health checks, troubleshooting, verification record
docs/adding-a-brand.md brand-family guide: catalogue, protocol patterns, next-generation walkthrough
docs/protocol.md      protocol reference: transport, topics, commands, error codes
docs/findings.md      measurements on real hardware, and how to take more
docs/map-format.md    measured V2 map payload schema + the two map answers (M1)
docs/map-view-plan.md milestones: M1 data, M2 map view, M3 click-to-go, M4 room taps
docs/activity-view-plan.md  current-activity view (M5): contract, simulator, open questions
docs/mission-view-plan.md   current mission & scheduled tasks (M6): contract, attribution,
                      simulator, verification results, open questions
```
