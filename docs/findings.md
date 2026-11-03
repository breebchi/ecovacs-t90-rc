# Findings

Fill this in with what *your* robot actually does. This file is the reason the repo is useful to
anyone else: vendor firmware differs per class and per version, and the T90 family is not
uniformly mapped yet.

Record the device facts first, then one row per experiment.

## Device

| field | value |
|---|---|
| marketing name | DEEBOT T90 PRO OMNI |
| `did` (first 8 chars) | `7f2dd89f` |
| `class` | `twunby` |
| `model` | `SHAKESPEARE_AM_BLK` |
| `UILogicId` | `shakespeare_ww_h_shakespeareh5` |
| `service.jmq` | `jmq-ngiot-eu.dc.ww.ecouser.net` |
| firmware version (`fwVer` in any reply header) | `1.103.0` (protocol `ver` 0.0.1, `wkVer` 0.1.54) |
| `deebot-client` version | 18.7.0 |
| date | 2026-11-02 |

Login note: this account is gated by Ecovacs error 1013 (risk check) and needs the
`tools/login.py` flow once. After that the cached token works and 1013 never reappears.

### Map and rooms (map id from `getCachedMapInfo`; names from `getMapSet_V2`)

| room | id |
|---|---|
| Bathroom | 2 |
| Kitchen | 4 |
| Rita | 5 |
| Hall | 6 |
| Rita Mama and Papa | 7 |
| Eating Area | 8 |
| Toilet | 10 |
| Salon | 11 |

Map id `1864469219` ("Map 1", `DEG_0`). Robot docked at `x=92 y=186 a=-179`, charger
reported at the same coordinates — so the `mapPoint` frame is the same one `getPos` returns.

## Experiments

### E1 — is `move` supported?

✅ **yes.** `move {"act":"stop"}` → `code 0`, 63–93 ms RTT, fw 1.103.0. Run while docked,
so no motion was involved. Still to confirm: a motion command (`move forward --yes`).

| result | |
|---|---|
| reply `code` | 0 |
| robot moved? | n/a (`stop` only; robot was docked) |

### E2 — pulse or continuous?  ✅ answered

`probe.py step <act> --yes`, sampling `getPos` every 400 ms for 10 s:

| command | raw delta | distance | settled at | mean speed | verdict |
|---|---|---|---|---|---|
| `forward` | dx=-974 dy=4 | **0.97 m** | t+4.9 s | ~0.20 m/s | self-terminating pulse |
| `backward` | dx=+412 dy=-9 | **0.41 m** | t+4.7 s | ~0.09 m/s | self-terminating pulse |
| `turnLeft` | — | **≈205°** | t+4.2 s | ~48°/s | needs `a`; see E2b |

Conclusions:

1. **A `move` is a discrete pulse**, roughly five seconds of driving, then the robot stops by
   itself. No `stop` is required. This is why the UI is tap-per-pulse and why the pulse gap
   must exceed ~5 s.
2. **Forward and backward run for the same duration at different speeds** (~0.20 vs ~0.09 m/s).
   The asymmetry is speed, not an obstacle behind the dock, as first suspected.
3. **The coordinate frame is millimetres.** 974 units for a pulse the tape measure also put at
   "about a metre" settles mm over cm (cm would be a 9.7 m step).
4. **`turnLeft` is not a valid act.** The firmware rejects it with `20011 "format error"` while
   the RCP itself is fine. The real names are `SpinLeft` / `SpinRight` (and `trunAround`, their
   typo). Taken from `ecovacs-deebot.js` `MOVE_ACTION`, wired up in `server/brands/ecovacs/motion.py` (wire names now come from a `ModelProfile`).

### E2b — turning  ✅ answered (after three wrong guesses)

| command payload | reply | result |
|---|---|---|
| `{"act":"turnLeft"}` | `20011 format error` | rejected — **`a` is required for turns** |
| `{"act":"SpinLeft"}` | `20004 unkown act type` | rejected — that is the older generation's name |
| `{"act":"turnLeft","a":178}` | `0 ok` | rotated **≈205°** left in ~4.2 s |
| `{"act":"turnLeft","a":90}` | `0 ok` | rotated **≈207°** left in ~4.2 s |
| `{"act":"turnRight","a":-130}` | `0 ok` | rotated **≈195°** right in ~4.2 s |

Conclusions:

1. **`turnLeft` / `turnRight` are the right act names** on this firmware. `SpinLeft` /
   `SpinRight` (from `ecovacs-deebot.js`'s `MOVE_ACTION`, correct for older models) are
   rejected with `20004`.
2. **The `a` field is mandatory for turns** and *does not control the angle*: `a=178` and
   `a=90` produced the same ~205° rotation. It is required filler.
3. **A bare turn is ~200°** (left ≈205°, right ≈195°) over ~4.2 s, i.e. ~48°/s — far too coarse
   to aim with. But **`move stop` interrupts it**, which is the usable primitive (E2c).
4. The two error codes are diagnostics, not noise: `20011` = the payload shape is wrong
   (missing field), `20004` = the act is not implemented on this firmware.

### E2c — interrupting a turn  ✅ answered

| hold before `stop` | measured rotation |
|---|---|
| 500 ms (stop dispatched at 565 ms) | **28°** |

Interrupting works, at ~50°/s. So the angle model is `hold = degrees ÷ 50°/s`, implemented in
`server/brands/ecovacs/motion.py::turn_hold_ms` and used by the hub for every turn the UI sends. The pad offers
15/30/45/90/180° steps; accuracy is roughly ±5° because the stop command itself has publish
latency.

Recalibrate on other firmware with `probe.py turn left --ms 1000 --yes` and set
`ECOVACS_TURN_RATE_DEG_S` to `degrees ÷ hold_seconds`.

### E2d — is there an angle parameter?  ❌ no

Five candidate fields were sent with `turnLeft`, all answered `code 0` (so the firmware accepts
unknown fields) and **all produced the same ~205° rotation**, i.e. every one was ignored:

| extra field | reply | measured rotation |
|---|---|---|
| `"speed": 1` | `0 ok` | +204° |
| `"time": 500` | `0 ok` | +208° |
| `"angle": 30` | `0 ok` | +206° |
| `"degree": 30` | `0 ok` | +205° |
| `"count": 1` | `0 ok` | +207° |

Two useful conclusions:

1. **There is no angle parameter.** `a` is required (E2c) but not an angle, and no other field
   influences the rotation. The interrupt technique is the *only* way to turn by a chosen amount.
2. **The schema is lenient.** Unknown fields are accepted silently, which means a `code 0` does
   not prove a field was understood. Never trust acceptance as evidence of effect.

### E2e — turn rate calibration

Fitting the three interrupt measurements (319 ms → 17°, 565 ms → 28°, 1065 ms → 55°):

```
angle ≈ 51.4 °/s × hold,   intercept ≈ 0°
```

The three points sit within 1° of that line, so the model is trustworthy in this range and the
default `ECOVACS_TURN_RATE_DEG_S=51.4` comes from it rather than from a single sample.

Still open: whether a much longer hold stays linear (the firmware caps a turn at ~200° anyway).

### E3 — what is `a`?

Compare `getPos` before/after, and try `a=0` vs `a=<heading>`.

| `a` sent | reply code | moved? | heading change |
|---|---|---|---|
| omitted | | | |
| 0 | | | |
| current heading | | | |

### E4 — rate limit

Burst `move` commands, find where they start failing.

| interval | accepted | first error code |
|---|---|---|
| 50 ms | | |
| 100 ms | | |
| 200 ms | | |
| 500 ms | | |

### E5 — latency

```bash
tools/probe.py run --yes --steps forward:200,stop:200,forward:200
```

| metric | value |
|---|---|
| p50 RTT | |
| max RTT | |
| commander→motion delay (eyeballed/camera) | |

### E6 — coordinate frame

`getPos` before → `goto` a point offset by (+500, +500) → `getPos` after. Units inferred from
the delta.

| `getPos` before | `mapPoint` sent | `getPos` after | inferred unit |
|---|---|---|---|
| | | | |

### E7 — `mapPoint` accuracy

Send the robot to three known spots; note where it actually stopped.

| target | landed | error |
|---|---|---|
| | | |

### E8 — mop/vacuum at a point

```bash
tools/probe.py mode mop
tools/probe.py goto <x> <y> --yes
```

| precondition | observed behaviour |
|---|---|
| mode=mop, mop attached | |
| mode=vacuum | |
| mode=mop, mop NOT attached | |

### E9 — local network

```bash
nmap -p- -T4 <robot-ip>
```

| port | service | notes |
|---|---|---|
| | | |

### E10 — command discovery from the APK

REA/JADX hits worth recording (class name, method, the payload it builds):

| APK artifact | what it revealed |
|---|---|
| | |

### E11 — map payloads (M1)  ✅ answered

`probe.py mapdump --pose` on the docked robot, fw 1.103.0. Full schema in
[`map-format.md`](map-format.md); raw dumps stay in gitignored `docs/map-raw/`.

| payload | result |
|---|---|
| `getCachedMapInfo` | `data.info[]` (4 slots); active `mid=1864469219`, `name="Map 1"`, `angle=0`, `using=1`, `userUsing=1`; empty slots `mid="0"` |
| `getMapInfo_V2` | `type:"0"` required. `data.info` = base64+zstd → 6,666 B JSON: **vector layers in mm** — outline (8 entries/78 pts), room polygons (8/121), block lines (8/427) |
| `getMapSet_V2` | `type:"ar"`; `subsets` = base64+zstd → 562 B JSON: 8 room records × 12 string fields (id, name, centre mm, settings); no polygons |
| `getMapTrace` | `pointCount/traceStart` accepted; `totalCount=0`, `traceValue=""` while docked (valid empty trace) |
| `getMinorMap` | `20005 get minor map fail`; T90 profile has no major/minor capability |
| `getMapSet_V2` `vw`/`mw` | accepted; virtual walls return data, no-mop zones return `[]` |

Answers: **no bitmap is discoverable** and **there is no pixel frame** — geometry is already
millimetres in the `getPos`/`mapPoint` frame. Outline bounds 10.90 × 9.25 m; every
`getMapSet_V2` room centre falls inside its `getMapInfo_V2` polygon. No transform is needed
for map↔robot; only viewport scale/offset + y-flip (+ map `angle`).

### E12 — activity events (M5)  ✅ read-only answers; pushes ❓

2026-11-02, fw 1.103.0, robot docked, battery 99%. After the M5 activity view was built the
owner allowed **read-only** access: the queries below went through the already-running gateway's
`POST /api/raw` (read-only `get*` RCPs). No motion, clean, charge, mode or station command was
sent.

| RCP | reply `data` (abridged) | conclusion |
|---|---|---|
| `getWorkState` | `{"paused":0,"robotState":{"state":"idle","trigger":"app"},"stationState":{"state":"idle","trigger":"app"}}` | answers ✅; idle/idle maps to station `IDLE` and no robot event |
| `getStats` | `{"area":14,"time":1260,"type":"","start":"1793648946","cid":"1283796515","stopReason":"0-0-0",…}` | `area` is m²; `time` is **seconds** (1260 s = 21 min) — this corrected the UI, which had assumed minutes |
| `getError` | `{"code":[]}` | no error |
| `getChargeState` | `{"isCharging":1,"mode":"autoEmpty","chargeRate":0}` | maps to `DOCKED` |
| `getStationState` | `{"state":0,"content":{"type":0,"motionState":0,"error":[314],"subContent":{"handEmpty":{"charging":0,"connect":0,"emptying":0,"powerFull":0}}}}` | supported ✅ even though the `twunby` profile does not wire it; `content.error:[314]` meaning unknown (no motion involved) |
| `getBattery` | `{"value":99,"chargingVol":16450,"voltage":16390,"current":1804,"temperature":31}` | reachability confirmed |

The gateway's derived panel state from the same session: robot `docked` at the station
(`at_station` true — robot 99,183 vs station 101,181 ≈ 2.8 mm), station `idle`,
stats `14 m² / 1260 s`, availability true.

Not observed (the read-only session stayed docked): `onWorkState`/`onStats` pushes, station
emptying/washing/drying phases, and any non-idle work-state pairs. Observe those by starting a
clean from the vendor app while the gateway is connected; no command from this repo is needed.

### E13 — manual motion pushes nothing; the pose must be pulled (MCP bridge)  ✅ measured

2026-11-02/03, fw 1.103.0, an owner-approved session that drove the robot through the gateway's
MCP bridge and returned it to the dock. These are the measurements behind the hub's
`state.motion` tracker (`RobotDriver.refresh_state()` → typed `getPos` + `getWorkState`).

| observation | result |
|---|---|
| `move forward` ack | RCP `move` `{"act":"forward"}`, reply code `0` in **74–122 ms** |
| when the pose starts changing | **~3.5 s after the ack** from the dock: the robot is still undocking while the reply has long been sent. A first 3 s grace was too short and made a real hop look like "the robot did not move". |
| hop duration / distance | motion visible for ~11–15 s; one pulse covered **1548–1559 mm** on this floor (the earlier measurement was 1561 mm). One shortened run stopped at 553 mm — do not assume a fixed distance, read the measured `moved`. |
| pushes during/after the hop | **none.** No `onPos`/`onWorkState` publish arrives after a manual pulse, so a push-only cache keeps the pre-move pose, `at_station: true` and `docked` indefinitely. |
| typed `getPos` during the hop | answers and emits `PositionsEvent` (robot + `chargePos`); typed `getWorkState` emits `StationEvent`/`StateEvent` (`stationState: goCharging` maps to robot `returning`) |
| generic `CustomCommand("getPos")` | returns the raw reply but does **not** publish a pose event — the reason `RobotLink.send_typed` exists |
| turn `left 30°` | `turnLeft` + `stop`; heading moved **36–42°** in the typed pose (pre-fix cache reported no change). A timed hold is approximate by design. |
| return `charge {"act":"go"}` | sometimes accepted with code `0` and then **ignored** (no movement for 12 s); a second identical RCP started the drive home. Return took 16–37 s over ~1.55 m. |
| dock detection | there is no "docked" sensor event on this path; the typed `getPos` `chargePos` is the charger pose, so `at_station`/`docked` are derived from the two poses (75 mm tolerance) once the pose is quiet |
| transport drop | `deebot_client` can log `Could not execute command move` with a `ConnectionResetError` on its HTTP relay and return `raw_response: {}`; the old wrapper logged that as `code: None` (i.e. accepted). One such dropped `move` was observed during the live run (the pose never changed) and a delayed/queued pulse was seen executing later — the reason an empty reply is now treated as a link failure. |

Consequences implemented in the gateway: `RobotDriver.refresh_state()`, `RobotLink.send_typed`,
`state.motion` (pulse/turn/return tracker), pose-derived `docked`/`idle` reconciliation, one
automatic re-send of an ignored return, an empty-reply check in `CloudLink` so a dropped
command is an error rather than a code-less success, and MCP waits that treat
`state.motion.active` as busy.

### E14 — schedules, saved plans and the robot timezone (M6)  ✅ read-only measured

2026-11-03, fw 1.103.0, robot idle/docked. One MQTT session, **35 read-only `get*` requests,
all `code 0`**, ~7 s; the gateway on `127.0.0.1:8766` was confirmed **not listening before and
after** the capture, so nothing was started. Full field-level evidence in the M6 protocol
notes (gitignored; abridged here). The dashboard reads, and never writes, the following:

| RCP + payload | reply | conclusion |
|---|---|---|
| `getSched_V2` `{"type":1}` | `data` = **array** of 3 schedule objects | 2 enabled (one weekday-repeat schedule with a Monday–Friday bitmap, one single-weekend-day schedule), 1 disabled; each carries `sid`, `hour`/`minute`, `mid`, `mapNickName`, `state`, `trigger`, `supportBatchDel` and a `content` object |
| `getQuickCommand` `{"type":"1"}` | `data` = array of 1 map group with an `array` of 3 plans | plans carry `qcid`, `name`, `content`, `icon`, `mid`, `fromAiRecommend`, `state`, `type`; `{"type":"1,2"}` returned byte-identical data, i.e. only type 1 is populated here |
| `getTimeZone` (no body) | `{"code":"Europe/Berlin","isReset":0,"tzm":60}` | `data.code` is the IANA zone (`data.tzm` = **minutes** UTC offset, 60 = CET); schedule `hour`/`minute` are wall-clock in this zone. Field-name trap: the zone id is `data.code`, not `data.timezone` |
| `getWorkState` (no body) | `{"paused":0,"robotState":{"state":"idle","trigger":"schedule"},"stationState":{"state":"drying","trigger":"app"}}` | `robotState.trigger` = why the current/last **run** started; `stationState.trigger` is independent. A schedule entry’s own `trigger` field is the **creator** source (all `"app"`), not the run source |
| `getBlock` (no body) | `{"enable":0,"start":"20:0","end":"8:0"}` | this is **Do-Not-Disturb**, not a cleaning schedule; `H:M` local time, not zero-padded |

Schedule/plan grammar (certain vs unknown):

- `repeat` is a 7-char bitmap, **index 0 = Sunday**: `"0111110"` = Mon–Fri, `"0000001"` = the
  last day of the week (Saturday under the Sunday-first mapping the reference client uses),
  `"0000000"` = no day selected / one-off. The all-zero schedule was also `enable:0`.
- A schedule’s plan reference is a **JSON string** in `content.jsonStr`:
  `{"content":{"entrust":0,"name":…,"type":"qcClean","value":"<qcid>"},"router":"plan"}`;
  `value` is the saved-plan `qcid` and is the only reliable schedule→plan join key.
- A plan’s `content` is `;`-separated **ordered** room entries, each 9 `,`-separated fields,
  split **keeping empty fields** (field 2 is legitimately `""`). Field 1 is the **room id**
  (matches `getMapSet_V2` and the map polygons), field 3 was the repeat count in all observed
  entries, and the entry order is the **plan order** (confirmed by the executed trace, E15).
  Fields 0, 2, 4–8 are per-plan/per-room settings whose labels are **not proven** (two plans
  shared a room order but differed in these fields). Preserve them raw; do not print guessed
  meanings in the UI.
- There is **no supported RCP that reports a running plan id**: `getCleanInfo*`,
  `getCleanState*`, `getCleanPlan*` and V1 `getSched` all answer `20003 rcp not support`; the
  REST clean-log API returned an empty log for this account; `getStats.type` was `""`. See E15
  for what can be attributed without one.

### E15 — mission attribution for a scheduled clean (M6)  ✅ schedule-content exact, trace prefix-only

Same read-only capture as E14 (2026-11-03). The last completed clean was started by a schedule:

| evidence | value |
|---|---|
| run trigger | `getWorkState.data.robotState.trigger == "schedule"` (persisted while idle) |
| run start | `getStats.start = 1793694743` → **09:32:23 local**, i.e. **2 m 23 s** after the nominal schedule minute (09:30 local, Mon–Fri schedule, robot local time) |
| run identity | `getStats.cid 474902523` == `getMapTrace.cleanId` → one run’s trace |
| run stats | `area 47` m², `time 4380` s (73 min), `stopReason "0-0-0"`, `type ""` |
| trace | **4,549 points / 23 pages**, 5 pen-up strokes, ≈421 m path; still readable while idle (outlives the run) |
| executed room order | 8 planned rooms cleaned in the saved plan’s room **order**, then an extra full re-clean of the room that was only transited at plan position 3 |
| plan identification | schedule `content.jsonStr` → `qcClean` qcid → saved plan with the same `qcid` (name and room order) |

Attribution rules that follow (implemented in `server/mission.py`):

1. **exact** — `robotState.trigger == "schedule"` **and** `stats.start` within a start window of
   `[-2 min, +10 min]` around a schedule’s local occurrence ⇒ that schedule and the plan its
   `content.jsonStr` references. The observed 2 m 23 s lateness is why a tolerance (not minute
   equality) is required.
2. **inferred** — for an app-started run (`trigger != "schedule"`) there is no plan id; if the
   executed room order from the trace is a **non-empty prefix** of a saved plan’s room order
   **and only one plan matches**, that plan is attributed with confidence `inferred`.
   The trace order alone **cannot** identify the plan when several plans share a room order —
   two of the three observed plans had the identical 8-room order — so an ambiguous match
   attributes nothing (show the executed order only) rather than guessing.
3. **trace is corroboration, not a validator** — a strict “all rooms once, in execution order,
   exactly equal to the plan” check **fails** on the measured run because of the trailing
   re-clean; the contract therefore uses the prefix test only. Why the robot re-cleaned that
   room after the plan’s last room is **open** (mop-pass/edge re-clean, completion of a
   partially cleaned room, or AI re-clean are candidates; one cleanId means one run).
4. `getMapTrace` may grow while a run is in progress and is re-read on a 5 s poll while
   cleaning; the run identity (`cleanId == stats.cid`) is what resets the mission.
5. A run started **from the app** (not scheduled) still cannot be named exactly; observe one
   read-only app-started run with `getWorkState` to see whether any push/field identifies it —
   otherwise the inferred-prefix rule above (with its ambiguity limit) is the ceiling.

Real-robot trace page details are in [`map-format.md`](map-format.md) §5. The M6 dashboard
(`docs/mission-view-plan.md`) implements exactly the reads and rules above; every one of them
is a `get*` read.
