# Map view — plan and starting point

Goal: a floorplan in the browser — click a spot and the robot goes there, tap one or more
rooms to clean them, watch the live pose move. Precise positioning instead of
nudge-and-check.

This document exists so the work can start cold: it records what is already measured, the exact
commands to run first, and the one thing that is genuinely unknown.

## M1 result (2026-11-02) — done

`tools/probe.py mapdump --pose` now discovers the active map from `getCachedMapInfo`, fetches
all four V2 map replies, and writes raw + decoded JSON to `docs/map-raw/` (gitignored). The
answers are in [`map-format.md`](map-format.md):

- the floorplan is **vector geometry inside `getMapInfo_V2`**, in **millimetres** — there is no
  bitmap in any of the four replies, and the V1 image endpoints plus `getMinorMap` fail;
- there is therefore **no pixel→mm transform to derive**. `getMapInfo_V2` room polygons,
  `getMapSet_V2` room centres, `getPos` and `mapPoint` all share the same mm frame; the UI only
  needs a viewport scale/offset and a y-flip (plus the map `angle`, which is 0 here).

The two "open questions" below are kept as the history of why the work was done. M1 does not
add UI, gateway endpoints or motion; those are M2–M4.

## M2 result (2026-11-02) — done

- `GET /api/map` serves the decoded scene: outline, room polygons, block lines, room names and
  centres, bounds and revision. `?refresh=1` bypasses the cache.
- `server/map_service.py` fetches `getCachedMapInfo` + `getMapInfo_V2` + `getMapSet_V2` through
  the library's **typed** map commands (so `CustomCommand`'s re-dispatch bug no longer logs a
  spurious `getMapSet` parse error), decodes with `server/brands/ecovacs/mapdata.py`, and caches the scene in
  `.cache/maps/<mid>-<backupId>-<mts>.json` (gitignored).
- The browser renders it on a canvas: outline, room fills/names, dashed block lines, live robot
  position/heading, scale bar, and a Reload button. The viewport transform is fit + y-flip plus
  the map `angle`.
- `--simulate` serves a synthetic two-room map (`server/brands/ecovacs/simmaps.py`), so the overlay works
  without an account and smoke tests cover `/api/map`.
- Still read-only: no click-to-go and no room taps (M3/M4).

## M3 result (2026-11-02) — done

- The viewport math moved into `web/viewport.js`, with the forward transform
  (`fitMap`/`projectPoint`) and its inverse (`unprojectPoint`/`unrotateMapPoint`) next to
  each other. It is a classic script in the browser and a CommonJS module under Node, so
  `tests/test_viewport.py` runs `tests/viewport.test.js` against the same code for map angles
  0/90/180/270.
- Hover previews the candidate millimetre coordinate and draws a subtle crosshair. A click
  only **selects**: it rounds to integer mm, checks the outline bounds, draws a target marker
  and a dashed line from the live pose, and fills the target readout (x, y, distance in
  metres, containing room). Nothing is sent on pointerdown/up, on the click itself, or on a
  drag.
- The confirmation bar shows `mapPoint x=<x>, y=<y>` and the exact
  `clean_V2 {"act":"start","content":{"type":"mapPoint","value":"<x>,<y>"}}` payload. Only
  its **Confirm — send robot** button calls the WS `goto` message. **Cancel**/Escape clears
  the target.
- **Dry run** is a visible, default-off toggle: confirming logs the coordinate and payload,
  prints a warning banner saying the robot was not commanded, and sends nothing; the target
  stays selected so it can be sent for real afterwards. The confirmation step is still
  mandatory.
- A non-driver tab can hover/select, but its confirm button is disabled with a
  "take control first" explanation and a **Take control** button (`claim`). A target is
  cleared on map reload, map-id change, disconnect, Cancel and Escape.
- Validation: whole-mm rounding; out-of-bounds clicks are rejected; in-bounds/out-of-room
  points are selectable with a warning; clicks without a map or pose are ignored.
- Verified in the simulator only: hover/select/confirm/dry-run/read-only, the exact payload,
  and the resulting pose change. The real robot was deliberately not driven in this session.

## Station indicator + return (2026-11-02) — done

- `getPos` already returns both poses (`deebotPos` and `chargePos`). `PositionsEvent` carries
  both, and the hub now keeps them apart: `state.position` is the robot, `state.station` is the
  charger. The map draws a labelled blue house at the station and follows it live.
- **Return to station** in the map header sends `charge {"act":"go"}` through the driver-gated
  WS message `{"type":"charge"}`. It is disabled for read-only tabs and when the robot is
  within 75 mm of the station, and it clears any pending point target or room selection
  before sending.
- `--simulate` emits a charger pose at `(700, 5100)` and models `charge` by moving the robot
  there, so the smoke test checks the exact payload and the end pose.
- The command is `deebot-client`'s `Charge` (`{"act":"go"}`), listed by the T90 `twunby`
  profile. It was tested against the simulator only; the real robot was not driven.

## M4 result (2026-11-02) — done

- A visible **Point / Room** toggle sits in the map header. **Point** is the default, so the
  M3 flow is unchanged. Switching modes clears any point target or room selection and its
  confirmation bar; an ordinary map tap can only mean one of the two.
- **Room mode** highlights the room polygon under the pointer and shows its name and
  `room_id` in the pointer readout. A tap uses the existing inverse viewport transform and
  `roomAtPoint(scene, x_mm, y_mm)`; it only toggles selection. Tapping another room adds it;
  tapping a selected room removes it. A tap outside every room clears the whole selection and
  says "no room here". If polygons overlap, the **smallest absolute area wins**; ties keep
  scene order. Boundary points count as inside, so a shared wall has a deterministic answer
  too. Selected rooms are displayed and sent in ascending `room_id` order.
- The confirmation bar is the preview. One room keeps the single-room line and button:
  `Clean Kitchen (room 2) · count 1 · work mode vacuum`, then `freeClean "1,2"` and the
  exact `clean_V2` body, with **Confirm — clean room**. Multiple rooms list every name/id:
  `Clean 2 rooms: Living room (room 1), Kitchen (room 2) · count 1 each · work mode vacuum`,
  `freeClean "1,1;1,2"`, and **Confirm — clean 2 rooms**. Only that button sends. Cancel and
  Escape clear the selection. Every selected polygon is filled brighter; Room mode never
  draws the M3 point marker/line.
- The send is the driver-gated WS message
  `{"type":"rooms","rooms":[1,2],"count":1}`. The server builds the `freeClean` payload with
  one `<count>,<room>` pair per room. The UI does not call `POST /api/rooms` and no endpoint
  was added.
- **Count** comes from the existing `#rooms-count` (1–5) — one control shared with the manual
  Rooms field. It applies to **each** selected room; the preview says "count N each". An
  out-of-range value is shown as invalid, blocks confirm, and is not silently clamped.
  **Work mode** is read from `lastState.work_mode`; the hub now exposes the `WorkMode` enum
  by name (`vacuum`) instead of its integer, and `--simulate` reports vacuum. Unknown mode is
  shown as "unknown" with a warning, never guessed. Changing `#mode-select` only produces an
  "Apply first" warning; it does not change what the confirmation claims the robot will use.
- **Dry run** is the same visible toggle. Confirming prints the exact `freeClean` value and
  `clean_V2` body to the banner and console, says the robot was **not** commanded, and keeps
  the selection intact.
- A read-only tab can switch modes, hover and select one or more rooms; its clean button is
  disabled with "take control first" and a **Take control** button. Verified with two tabs.
- A pending room selection is cleared on map reload, map-id change, socket close/disconnect,
  mode switch, Cancel, Escape and **Return to station** (the station button clears both a
  point target and a room selection). The room confirm is disabled while `lastState.driving`
  is set, and the hub also stops a running pulse/turn before `freeClean`, so a stale tab
  cannot race.
- The simulator's `freeClean` parses every `<count>,<room>` pair, sets
  `StateEvent("cleaning")` and moves to the **first** selected room's centre
  (`SIM_ROOM_CENTRES`: room 1 at `(2000, 3000)`, room 2 at `(5800, 3000)`). It is an
  observable model, not a cleaning-path oracle.
- Validation: **67 unit tests** (room hit testing across map angles, smallest-area overlap,
  inclusive boundaries, single/multi simulator parsing) and **39 simulator end-to-end
  checks** (exact single- and multi-room `freeClean` bodies, room-centre end pose, pulse
  interruption) are green. The gitignored browser harnesses cover **52** M3 checks
  (unchanged) and **162** M4 checks, including multi-select toggling, per-room count, the
  picker→Apply path, and two-tab read-only. The real robot was deliberately **not** driven.

---

## Already known (measured on a T90 PRO OMNI, firmware 1.103.0)

### Commands, with their real names and arguments

| python class | RCP name | argument |
|---|---|---|
| `GetCachedMapInfo` | `getCachedMapInfo` | — |
| `GetMapInfoV2` | `getMapInfo_V2` | `{"mid": "<map id>", "type": "0"}` — `type` required |
| `GetMapSetV2` | `getMapSet_V2` | `{"mid": "<map id>", "type": "ar"}` |
| `GetMapTrace` | `getMapTrace` | `{"pointCount": 200, "traceStart": 0}` |
| `GetPos` | `getPos` | `["deebotPos", "chargePos"]` |

The **V1** map endpoints are gone on this generation — `getMajorMap`, `getMapSubSet` and
`getMapImage` all answer `20003 rcp not support`. Anything that renders a map has to go through
the `_V2` family.

### What the robot already told us

```
getCachedMapInfo -> data.info = [{mid: "1864469219", name: "Map 1", using: 1,
                                  userUsing: 1, built: 1, angle: 0}, ...empty slots...]
rooms            -> Bathroom 2, Kitchen 4, Rita 5, Hall 6, Rita Mama and Papa 7,
                    Eating Area 8, Toilet 10, Salon 11
getPos           -> x, y in millimetres, a in degrees, range (-180, 180]
```

- `getPos` and `clean_V2`/`mapPoint` share one coordinate frame: a `forward` pulse showed up as
  a 974-unit delta and measured ~0.97 m on the floor, so 1 unit = 1 mm.
- The dock sits at roughly `(92, 186)`; a full room-to-room walk spans a few thousand units.
- `mapPoint` payload that works: `{"act":"start","content":{"type":"mapPoint","value":"<x>,<y>"}}`.
- Rooms are cleaned with `{"act":"start","content":{"type":"freeClean","value":"1,<room>"}}`;
  several rooms are `"1,3;1,7"` (count,room pairs). `spotArea` is silently ignored on this model.

---

## The two genuinely open questions

> **Answered by M1 — see [`map-format.md`](map-format.md).** There is no floorplan image and
> no pixel frame: `getMapInfo_V2` is vector JSON in millimetres. The text below is the
> original plan, kept as history; its probe commands are corrected to the payload shapes that
> actually work.

### 1. Where does the floorplan image come from?

No V1 image endpoint works. Candidates to probe, in order:

1. `getMapInfo_V2` — **result: vector JSON in mm; no bitmap, no pixel dimensions.**
2. `getMapSet_V2` with a type other than `"ar"` — **result: `vw`/`mw` work, but they are
   virtual walls / no-mop zones, not a raster layer.**
3. `getMapTrace` — the cleaning path, not the floorplan; **result: empty while docked.**

First action: dump the raw replies and look.

```bash
.venv/bin/python tools/probe.py mapdump --pose   # the supported way; does all four
.venv/bin/python tools/probe.py raw getCachedMapInfo | tee /tmp/map-info.json
.venv/bin/python tools/probe.py raw getMapInfo_V2 '{"mid":"1864469219","type":"0"}' | tee /tmp/map-v2.json
.venv/bin/python tools/probe.py raw getMapSet_V2  '{"mid":"1864469219","type":"ar"}' | tee /tmp/map-rooms.json
```

`tools/probe.py raw` writes pure JSON to stdout, so `jq`/`tee` work directly. Look for fields
like `size`, `width`, `height`, `pixelSize`, `resolution`, `origin`, `xMin`/`yMin`, and any long
base64 string.

### 2. What is the pixel ↔ millimetre transform?

**Answered: there is no pixel frame, so there is no pixel→mm transform.** The geometry is
already millimetres in the `getPos`/`mapPoint` frame; only a viewport scale/offset and y-flip
are needed for the screen (see `map-format.md` §6). The approaches below were the fallback if
the data had turned out to be a raster.

Once the image is in hand, the transform has to be derived, not guessed — a wrong sign sends the
robot into the opposite room. Two approaches, in order of confidence:

1. **Read it from the map metadata** if `getMapInfo_V2` carries an extent (`xMin`, `yMin`,
   `resolution`, or a width/height in pixels plus a scale). Then
   `x_mm = xMin + px * resolution`, and `mapPoint` uses the same numbers.
2. **Calibrate it empirically** if it doesn't: take three poses with `getPos`, mark the same
   three spots on the rendered image, and fit an affine transform. That is a 10-minute job with
   the probe and settles rotation and handedness at the same time.

Watch out for: the map `angle` (`DEG_0` here, but `getCachedMapInfo` reports 90/180/270 for
rotated maps), the y-axis direction, and multi-map homes (pick the entry with `using: true`).

---

## Milestones

- **M1 — get the data.** ✅ Done. `probe.py mapdump` fetches all map RCPs, writes raw JSON to
  `docs/map-raw/` (gitignored) and documents them in [`map-format.md`](map-format.md). No UI.
  Result: vector millimetres, no bitmap, no pixel scale.
- **M2 — draw it.** ✅ Done. `/api/map` serves the cached vector scene; the canvas draws room
  polygons/names from `getMapInfo_V2` + `getMapSet_V2`, block lines, and the live pose. The
  viewport transform (fit, y-flip, map `angle`) is in `web/app.js`.
- **M3 — click to go.** ✅ Done. The viewport inverse (screen→mm) lives in
  `web/viewport.js`; hover/click select a target, the confirmation bar sends `mapPoint`, and
  dry-run prints the payload without sending. See the M3 result above.
- **M4 — rooms.** ✅ Done. Point/Room mode; tap one or more room polygons → confirmation with
  names, `room_id`s, per-room count and the robot's current work mode → WS `rooms` →
  `freeClean` pairs. Reuses `hub.clean_rooms`; no new endpoint. See the M4 result above.

## Safety

A click is a motion command across the whole flat, so the transform is the risk. Keep the
existing rules — single driver, unthrottled stop, disconnect cancels — and add one: **show the
computed coordinate before sending**, and make the first version send nothing without a confirm
click. If the transform is wrong, that preview is what stops the robot driving into a wall.

M3 implements exactly that: the canvas click only selects, the confirmation bar repeats the
computed `mapPoint` value and the wire payload, and the **Confirm** button is the only path
that sends. Dry-run is a visible switch, not a hidden flag, so a printed target can never be
mistaken for a send.

M4 applies the same rule to rooms: the tap only toggles selected polygons, the bar repeats
every room name/`room_id`, the per-room count, the **actual** work mode and the exact
`freeClean` payload, and the room confirm is the only path that sends. The manual **Go to
point** and **Rooms** fields remain explicit one-click escape hatches; they do not use the
tap confirmation flow.

---

## Useful starting points in the code

| file | why |
|---|---|
| `server/hub.py` | `goto(x, y)` sends `mapPoint`, `clean_rooms()` sends `freeClean`, `return_to_station()` sends `charge`; `_interrupt_motion()` guards autonomous commands; `_apply("position")` caches the robot and station poses; `WORK_MODE_NAMES` exposes the work-mode enum by name |
| `server/main.py` | `/api/map` and `/api/goto`; the WS streams state and gates `goto`/`rooms`/`charge` by the drive lease |
| `server/map_service.py` | fetch/decode/cache the scene; `?refresh=1` bypasses the cache |
| `server/brands/ecovacs/simmaps.py` | synthetic two-room map, `SIM_ROOM_CENTRES`, and the `freeClean` pair parser used by `--simulate` |
| `web/app.js` | canvas drawing, station marker, Point/Room modes, multi-room/point selection, confirmation bar, dry-run, pad |
| `web/viewport.js` | forward/inverse map transform and smallest-area room hit testing, shared with the Node tests |
| `server/brands/ecovacs/mapdata.py` | pure decoder for the four map payloads |
| `docs/map-format.md` | measured schema, extent, and the viewport transform |
| `docs/protocol.md` §3.4 | the map command table with the V1/V2 caveat |
| `docs/findings.md` | measured values, and how to record new ones |

One practical note: run **either** the probe **or** the gateway, not both. They share one MQTT
client id, so the broker evicts one of them (the probe warns about this now).
