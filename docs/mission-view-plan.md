# Current mission & scheduled tasks (M6) — plan, contract and results

At-a-glance view of **the cleaning task the robot is executing** — its saved plan, room order,
per-room evolution, cleaned path, stats curve and phase timeline — plus the robot's
**scheduled cleaning tasks** and **saved plans**.

**Status: complete (2026-11-03).** Data sources were measured read-only on the real T90 PRO
OMNI (fw 1.103.0); the server, UI, simulator and the two poll loops are implemented and
verified. The frozen implementation contract was `.tmp/m6-contract.md` (gitignored, local to
the authoring workspace; no link — it is not part of the repository). Its as-built deltas are
summarised in §6 below. Field-level protocol evidence is in [`protocol.md`](protocol.md) (§3.4
and the M6 automation section), [`findings.md`](findings.md) E14–E15 and
[`map-format.md`](map-format.md) §5.

---

## 1. Goal

The M5 "Current activity" panel answers *what the robot is doing right now*. This milestone
answers two bigger questions:

1. **What is it supposed to be doing, and how far along is it?** — the *planned task*: which
   saved plan or schedule it is executing, the ordered rooms, which rooms are done/current/
   pending, the cleaned-path overlay on the map, the area/time curve and the phase timeline.
   Works for runs started by a **schedule** (exact plan) and for runs started **from the app**
   (saved plan matched from the executed room order when unambiguous, else the executed order
   shown as-is).
2. **What is scheduled next?** — the robot's scheduled tasks (local time, weekdays, plan,
   enabled) with computed next runs, and the saved plans they reference.

**View-only**: no new control endpoint and no new motion/clean/charge/set/station command. The
only additions are read-only `get*` RCPs (`getSched_V2`, `getQuickCommand`, `getTimeZone`,
`getWorkState`, `getStats`, `getMapTrace`), one read-only `GET /api/trace`, and two capped poll
loops. A read-only browser tab renders everything and sends nothing.

---

## 2. Data sources (verified read-only on the T90, 2026-11-03, fw 1.103.0)

One MQTT session, 35 read-only `get*` requests, all `code 0`; the gateway on port 8766 was
confirmed not listening before and after the capture. Values below are abridged (counts,
units and shapes; real room/plan names stay in the gitignored protocol notes).

| What | RCP + payload | Notes |
|---|---|---|
| Scheduled tasks | `getSched_V2` `{"type":1}` | 3 schedules observed: 2 enabled (one weekday-repeat, one single-weekend-day) and 1 disabled. `repeat` is a 7-char bitmap, **index 0 = Sunday**; `content.jsonStr` carries the plan `qcid` + name; `hour`/`minute` are robot-local. |
| Saved plans ("quick commands") | `getQuickCommand` `{"type":"1"}` | 3 plans. `content` is `;`-separated **ordered** room entries (`1,<roomId>,,<count>,…`); field 1 is the room id, field 3 the repeat count, fields 0/2/4–8 are opaque settings. Room order **is** the plan order (confirmed by execution). Two plans shared an 8-room order; a third had 2 rooms. |
| Mission trigger | raw `getWorkState` | `robotState.trigger` = `"schedule"` / `"app"` (why the current/last run started); `stationState.trigger` is independent. A schedule entry's own `trigger` is its creator, not the run source. |
| Run identity + stats | raw `getStats` | `start` (Unix seconds), `cid` (clean id), `area` (m²), `time` (**seconds**), `type` (`""`), `stopReason`. `cid` equals `getMapTrace.cleanId`. Existing M5 reads; M6 also uses `start`/`cid` as the mission session identity. |
| Cleaned path | `getMapTrace` `{"pointCount":200,"traceStart":N}` | paginated; `totalCount` authoritative; last run: **4549 points / 23 pages**, `cleanId == getStats.cid`. 5-byte records (int16 x, int16 y, flags; bit 7 = pen-up). Raw int16 are **10 mm units** (×10 = mm); payload is **LZMA** on this firmware (map payloads are zstd) — the decoder handles both. The trace **outlives the run** (readable while idle). |
| Robot timezone | `getTimeZone` | `data.code` = IANA zone id (`Europe/Berlin` here; `data.tzm` = UTC offset in **minutes**); schedule times are local to it. |
| Do not disturb | `getBlock` | answers `{"enable":0,"start":"20:0","end":"8:0"}` — **DND**, not a cleaning schedule; not used by M6. |

Rejected on this firmware (do not add): `getSched`, `getSchedule*`, `getCleanInfo*`,
`getCleanState*`, `getCleanPlan*` → `20003 rcp not support`. There is no supported RCP that
reports a running plan id for an app-started run, and the REST clean-log API was empty for this
account.

### Attribution model

- **exact**: `trigger == "schedule"` and `stats.start` within `[-2 min, +10 min]` of a
  schedule's local occurrence ⇒ that schedule → its `content.jsonStr` plan `qcid` → ordered
  rooms. (Observed start delay: 2 m 23 s.)
- **inferred**: `trigger != "schedule"` and the executed room order (dwell-filtered trace
  visits) is a **non-empty prefix** of exactly **one** saved plan's room order ⇒ that plan,
  confidence `inferred`. If several plans match (two observed plans share a room order), the
  plan is `null` — the trace cannot identify it, so the UI shows only the executed order.
- otherwise `plan: null`; the executed room order from the path is shown instead.

The trace is **corroboration only**, never a strict validator: the measured run followed its
plan's 8 rooms as a prefix and then re-cleaned one room after the plan's last room (one
`cleanId`, so still one run). Why is an open question (§7).

---

## 3. Contract summary

`GET /api/state` and every WS `state` frame gain two keys (full shapes in the contract):

```json
"automation": {
  "plans": [{"qcid": "<qcid>", "name": "<plan>", "mid": "<mid>",
             "rooms": [{"id": 5, "name": "<room>", "count": 1, "params": ["", "1", "0", "15", "0", "0", "0"]}]}],
  "schedules": [{"sid": "<sid>", "enabled": true, "hour": 9, "minute": 30,
                 "weekdays": [false,true,true,true,true,true,false],
                 "plan_qcid": "<qcid>", "plan_name": "<plan>",
                 "next_run": 1793697000.0, "next_run_text": "Mon-Fri 09:30"}],
  "timezone": "Europe/Berlin", "fetched": 1793709000.0, "error": null
},
"mission": {
  "active": true, "phase": "cleaning", "clean_id": "<clean id>",
  "started": 1793694743.0, "trigger": "schedule", "source": "schedule",
  "attribution": {"kind": "schedule", "sid": "<sid>", "confidence": "exact"},
  "plan": {"qcid": "<qcid>", "name": "<plan>",
           "rooms": [{"id": 5, "name": "<room>", "state": "done"}, …]},
  "executed_rooms": [5, 7], "current_room": {"id": 7, "name": "<room>"},
  "progress": {"rooms_total": 8, "rooms_done": 1, "fraction": 0.125},
  "stats": {"area": 47, "time_s": 4380},
  "samples": [{"ts": 1793694743.0, "area": 1.5, "time_s": 60}],
  "trace": {"mid": "<mid>", "clean_id": "<clean id>", "total": 4549, "updated": 1793709000.0}
}
```

New read-only endpoint `GET /api/trace` returns the decoded path
`{"clean_id", "mid", "total", "points": [[x, y, connected], …], "updated", "error"}` — points
are **millimetres** in the map frame and `connected=0` is a pen-up break. It is served from a
hub cache; `?refresh=1` forces one read; `409` when the profile has no trace capability, `503`
when disconnected; a failed refresh keeps the cached points and adds an `error`. It stays out
of the WS frames so they stay small.

Refresh policy (all read-only): automation on connect (awaited once) + every 60 s + shortly
after a transition into `cleaning`; mission readout (`trigger` + raw `getStats` + trace) every
5 s while cleaning/paused, 20 s otherwise. Both loops are cancelled and awaited on hub close; a
failed read is logged and surfaced as a string, never raised. The mission model is pure
(`server/mission.py`): the hub injects pose, map polygons and clock, so attribution, per-room
progress, the dwell filter, sample capping, last-run adoption and next-run arithmetic are
unit-testable without a robot.

### UI

A **Current mission** panel between Current activity and the map, a **Schedules & plans** panel
after the map, and a **trace overlay** toggle that draws the cleaned path over the existing
floorplan (breaks at pen-up, ≤600-point downsample). Mission room chips show
`done`/`current`/`pending` in plan order; the panel shows source badge, started/elapsed, rooms
done/total, area/time, a progress bar, the session timeline (started → paused → resumed →
docked/washing → error → finished) and a small area/time curve. The schedules panel sorts
enabled schedules by next run, shows the next run relative ("in 20h"), marks disabled rows
`paused`, and lists the saved plans with their ordered room names. Missing keys/capabilities
degrade to `-`/a note and never throw. No new UI path sends a robot command; the only new
request is `GET /api/trace`.

---

## 4. Simulator (`--simulate`)

Deterministic M6 fixtures: 2 saved plans and 2 schedules on the (now 3-room) simulated map —
enabled Mon–Fri 09:30 → plan 9001 (rooms in plan order), disabled Sat 13:00 → plan 9002.
A simulated clean starts `cleaning`, grows a deterministic trace through the ordered room
centres (**48 points per stats tick**, capped at 8,000), advances `getStats` and the pose, and
ends at an out-of-room park point so a completed plan shows 3/3 done with no current room while
the clean still runs; the trace freezes on stop/return. The production parsers run against the
simulator unchanged (including the real trace decode), and `ECOVACS_SIM_MISSION_SOURCE=schedule`
makes the first simulated run report `trigger:"schedule"` to demonstrate the exact attribution
path. The simulator trace is encoded zstd (the real firmware uses LZMA); both decode.

---

## 5. Verification (final tree, 2026-11-03)

All commands below were run by the verifier from a clean shell on the final tree; servers were
started only with `--simulate` on ports 8798/8799 and killed afterwards. The real robot was
never commanded.

### 5.1 Unit suite

```bash
.venv/bin/python -m unittest discover -s tests -p "test_*.py"
# Ran 590 tests in 21.7s — OK
```

590 tests (the M6 feature added 95 while the milestone was open, plus 12 regression tests after
the live restart defect below). The M6 additions cover: Ecovacs parsers (weekday bitmap incl.
Sunday, `content.jsonStr` plan reference, plan content order/count/raw params, multi-map groups,
trace pages/breaks/units, trigger, timezone, run stats), the pure mission tracker (exact
schedule window, inferred prefix match with ambiguity, point-in-polygon incl. boundary and
degenerate polygons, dwell filter, chip states, executed order, sample cap/reset, last-run
adoption, next-run arithmetic incl. Sunday/disabled/one-off and DST arithmetic), capability
gating (legacy profile → unsupported and no read at all), hub integration (state keys, trace
endpoint cache/refresh/status, poll cadence, failed reads surfaced not raised, close cancels
the loops) and a wire-level lifecycle test proving **every startup/monitor RCP is a `get*`**.
The shared `web/viewport.js` is also exercised under Node (`node --test tests/viewport.test.js`
→ 11/11 pass), inside the same suite.

### 5.2 Smoke (fresh simulator)

```bash
./start.sh --simulate --port 8798
.venv/bin/python tests/smoke_test.py http://127.0.0.1:8798
# all 112 checks passed
```

Covers the existing M1–M5 flows plus the M6 additions: automation snapshot (plans/schedules and
`next_run`), `/api/trace` shape, a simulated room clean → mission active with growing trace,
progress and last-run summary after the stop, and a read-only state that gains no command.
Startup state showed an **empty command log** with automation present (proving connect only
reads).

### 5.3 Browser check (fresh simulator, headless Chrome)

```bash
./start.sh --simulate --port 8799
.venv/bin/python .tmp/m6_browser_check.py http://127.0.0.1:8799
# all 84 browser checks passed
```

Panel order/ids, schedules incl. disabled row and relative next run, plans in room order, a
UI-driven room clean whose chips evolve `done/current/pending` and whose progress bar advances,
a drawn trace overlay (canvas pixels change; pen-up breaks and ≤600-point downsample asserted),
the session timeline, the last-run summary, a second read-only tab rendering identically and
sending nothing, graceful degradation with missing keys/capabilities, and zero console errors.
Screenshots (gitignored): `.tmp/m6-mission-active.png`, `.tmp/m6-mission-trace.png`,
`.tmp/m6-mission-summary.png`, `.tmp/m6-schedules.png`.

> The M5 headless-Chrome harness (`.tmp/m5_activity_check.py`) is **stale, not failing**: it
> asserts the activity panel is directly before the map and assumes the old two-room simulator
> geometry. M6 deliberately inserts the mission panel between them and adds a third room; the
> M6 harness supersedes it.

### 5.4 Live read-only verification on the real T90 (Lead-run)

The Lead ran the final tree against the real robot, read-only, after restarting the gateway
while the robot sat docked (no command sent; the UI command log showed `no commands yet`,
`state.log` 0 entries). Confirmed payload:

| area | live result |
|---|---|
| device | T90 PRO OMNI, `simulated: false`; state `docked`, battery 100 |
| automation | `timezone "Europe/Berlin"`; **3 plans** (2, 8 and 8 rooms); **3 schedules** (2 enabled — a Mon–Fri weekday run and a weekend-day run — and 1 disabled one-off); `next_run` computed correctly (next weekday occurrence and next weekend occurrence); `error: null` |
| `GET /api/trace` | `200`, `clean_id 474902523`, `total 4549`, millimetre triples; first point `[-480, 190, 0]` (pen-up flag set on the first sampled point) |
| `state.mission` | `active: false`, `phase "docked"`, `clean_id "474902523"`, `started 1793694743.0` (09:32:23 local), `trigger/source "schedule"`, attribution `{"kind":"schedule","sid":"5729","confidence":"exact"}` → plan qcid `5092`, **8/8 rooms `done`**, `executed_rooms [5,7,11,6,8,4,2,10]`, `progress {8, 8, 1.0}`, `stats {area 47, time_s 4380}`, one seeded `sample`, `trace {total 4549}`, `error: null` |

This is the real-life counterpart of the simulator's last-run summary, including the
restart-while-docked path below. The live UI screenshot (gitignored) is
`.tmp/m6-live-ui.png`: activity, mission ("Scheduled · Mon-Fri 09:30", 8/8 rooms, 47 m² ·
73 min), the 8-room map with the cleaned-path overlay available, and the schedules/plans panel.

### 5.5 Restart-while-docked regression (live-found defect)

The simulator/unit suites could not catch a real-life case: a gateway that **connects while the
robot is already idle/docked after a completed run**. The first live check showed an empty
`mission` even though `getStats` (area/time/cid/start), `getWorkState.trigger` and the 4,549-point
trace were all readable. The tracker only started a session on an *active* run. Fix:
`MissionTracker` adopts a **last-run session** (`active: false`) on first sync when idle
evidence exists, using the authoritative `getStats.start`/`cid` (a read-only addition:
`MissionReadout.stats: RunStats` parsed from the raw `getStats` read) and the trace. A later
real clean still starts a new session (new clean id / newer start). Regression coverage:
`LastRunAdoptionTests` (5 tests in `tests/test_mission.py`), the run-stats parser/driver tests
(`tests/test_ecovacs_automation.py`) and three hub-level adoption tests
(`tests/test_m6_hub.py`) — 12 new tests total (578 → 590).

### 5.6 Read-only / safety invariants re-checked

- Code review of the whole diff: no non-`get*` RCP is added to any new startup or poll path;
  the only new wire calls are `getSched_V2`, `getQuickCommand`, `getTimeZone`, `getWorkState`,
  `getStats` and `getMapTrace`.
- Independent adversarial probe (verifier, fake driver): a disconnected hub answers `/api/trace`
  `503`; a profile without the automation capability performs **no read at all**, says "not
  supported by this robot" and answers `/api/trace` `409`; a driver whose reads raise
  `RobotCommandError`/`UnsupportedCommand` only produces `error` strings (hub alive, no
  commands sent) and `/api/trace` falls back to a descriptive error; `close()` leaves **zero**
  asyncio tasks behind for both healthy and failing drivers.
- Startup with an automation-capable profile: `state.log` empty; a wire-level test asserts
  every recorded RCP starts with `get`.
- Shutdown: the two new tasks are cancelled and awaited; an idle shutdown sends no command.
- Capability gating: the legacy profile declares no automation/trace capability, so the hub
  never reads and answers "not supported by this robot"; the driver raises
  `UnsupportedCommand` without touching the link.
- Failure handling: a failed automation/mission read is caught, surfaces an `error` string and
  keeps the last data — the hub cannot crash from it; `/api/trace` keeps cached points.
- A read-only tab is asserted (WebSocket instrumentation) to send nothing, and the gateway
  command log gains no command while the mission/schedules panels render.

---

## 6. As-built deviations from the frozen contract

Full list in `.tmp/m6-contract.md` §10; the ones a future reader needs:

1. **Trace units:** canonical millimetres everywhere; the Ecovacs parser converts the raw
   10 mm units (×10), and `/api/trace` returns mm. The simulator encodes mm/10.
2. **Trace compression:** LZMA on the real firmware (zstd for map payloads); the decoder
   accepts both; the simulator writes zstd.
3. **Dwell filter:** `executed_rooms`/`done` use dwell-visit clustering (≥60 points per visit,
   gaps >60 indices = new visit) to drop doorway transits — measured on the real trace.
4. **Done vs current:** while active, the room the robot is in is `current` even if an earlier
   visit qualified it as done; the completed summary shows it `done`.
5. **Ambiguous inference never guesses:** a prefix match attributes a plan only when exactly
   one saved plan matches; two observed plans share a room order.
6. **Last-run adoption** (§5.5) is an addition the contract did not anticipate; it needed the
   raw `getStats`/`RunStats` read to establish run identity on an idle connect.
7. **Simulator:** 3 rooms, 48 points/tick, 8,000-point trace cap, out-of-room park point at the
   end of the plan.

---

## 7. Open questions (next real-robot observation; none block M6)

1. **App-started saved-plan marker.** Does a saved plan started *from the app* report anything
   identifying it beyond `trigger:"app"` (a `stats.type` value, a pushed
   `QuickCommand`/`Clean` message, a plan state change)? Until observed, such runs are matched
   by executed-room-prefix (`inferred`), and an ambiguous order stays unattributed.
2. **Trailing extra room re-clean.** After the 8 planned rooms, the run re-cleaned the room at
   plan position 3 with 958 points (its earlier visit was an 87-point transit). Why (mop/edge
   pass, completion of a partial room, AI re-clean)? The trace has no timestamps.
3. **Does `getSched_V2.state` change while a schedule executes?** Unknown; passed through.
4. **Does `getMapTrace.totalCount` grow live on the real robot**, and is the trace buffer reset
   by the next run? Only a completed run's trace has been observed; the simulator assumes
   growth and the poller pages incrementally.
5. **Repeat-bitmap residual ambiguity:** index 0 = Sunday is per the reference client and
   matches the weekday intent; the one observed single-day schedule is the last index, which
   is Saturday under Sunday-first (Sunday under the alternative). A weekend run or a glance at
   the app settles it.
6. **Plan field semantics:** `f4`/`f5`/`f6` (and constants `f0`, `f2`, `f3`, `f7`, `f8`) are
   preserved raw but their labels are unproven — do not print guessed per-room settings.
7. **Other opaque fields:** `getSched_V2.index`/`state`, `getStats.stopReason`/`res`,
   `tid` vs `cleanId` — preserved raw, semantics unknown.
