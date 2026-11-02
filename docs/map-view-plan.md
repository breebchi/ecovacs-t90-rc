# Map view — plan and starting point

Goal: a floorplan in the browser — click a spot and the robot goes there, tap a room to clean
it, watch the live pose move. Precise positioning instead of nudge-and-check.

This document exists so the work can start cold: it records what is already measured, the exact
commands to run first, and the one thing that is genuinely unknown.

---

## Already known (measured on a T90 PRO OMNI, firmware 1.103.0)

### Commands, with their real names and arguments

| python class | RCP name | argument |
|---|---|---|
| `GetCachedMapInfo` | `getCachedMapInfo` | — |
| `GetMapInfoV2` | `getMapInfo_V2` | `{"mid": "<map id>"}` |
| `GetMapSetV2` | `getMapSet_V2` | `{"mid": "<map id>", "type": "ar"}` |
| `GetMapTrace` | `getMapTrace` | `{"trace_start": 0}` |
| `GetPos` | `getPos` | `["deebotPos", "chargePos"]` |

The **V1** map endpoints are gone on this generation — `getMajorMap`, `getMapSubSet` and
`getMapImage` all answer `20003 rcp not support`. Anything that renders a map has to go through
the `_V2` family.

### What the robot already told us

```
getCachedMapInfo -> maps = [{id: "1864469219", name: "Map 1", using: true, built: true, angle: DEG_0}]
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

### 1. Where does the floorplan image come from?

No V1 image endpoint works. Candidates to probe, in order:

1. `getMapInfo_V2` — likely carries the bitmap (base64 PNG) and/or the pixel dimensions.
2. `getMapSet_V2` with a type other than `"ar"` — the library only exposes `ar` (rooms), but the
   firmware may accept `"vw"`/`"map"`/`"img"` for a raster or vector layer.
3. `getMapTrace` — the cleaning path, not the floorplan, but it confirms the pixel frame if its
   points come back in pixel space.

First action: dump the raw replies and look.

```bash
.venv/bin/python tools/probe.py raw getCachedMapInfo | tee /tmp/map-info.json
.venv/bin/python tools/probe.py raw getMapInfo_V2 '{"mid":"1864469219"}' | tee /tmp/map-v2.json
.venv/bin/python tools/probe.py raw getMapSet_V2  '{"mid":"1864469219","type":"ar"}' | tee /tmp/map-rooms.json
```

`tools/probe.py raw` writes pure JSON to stdout, so `jq`/`tee` work directly. Look for fields
like `size`, `width`, `height`, `pixelSize`, `resolution`, `origin`, `xMin`/`yMin`, and any long
base64 string.

### 2. What is the pixel ↔ millimetre transform?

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

- **M1 — get the data.** Add `probe.py mapdump` that fetches all map RCPs, writes them to
  `docs/map-format.md` plus raw JSON, and prints the discovered extent/scale. No UI yet.
- **M2 — draw it.** Gateway endpoint serving the floorplan (cache it on disk; it is static per
  map revision) plus a canvas overlay: room polygons from `getMapSet_V2`, live pose from the
  existing state stream.
- **M3 — click to go.** Invert the transform, show the target coordinate on hover, and send
  `mapPoint` behind a confirmation. Dry-run mode prints the coordinate it *would* send.
- **M4 — rooms.** Tap a room polygon → `freeClean` with count and current work mode. Reuses
  `hub.clean_rooms`, which already exists.

## Safety

A click is a motion command across the whole flat, so the transform is the risk. Keep the
existing rules — single driver, unthrottled stop, disconnect cancels — and add one: **show the
computed coordinate before sending**, and make the first version send nothing without a confirm
click. If the transform is wrong, that preview is what stops the robot driving into a wall.

---

## Useful starting points in the code

| file | why |
|---|---|
| `server/hub.py` | `goto(x, y)` already sends `mapPoint`; `_apply("position")` already caches the pose |
| `server/main.py` | add the map endpoints next to `/api/goto`; the WS already streams state |
| `web/app.js` | the pad's state rendering is where a canvas would hang |
| `docs/protocol.md` §3.4 | the map command table with the V1/V2 caveat |
| `docs/findings.md` | measured values, and how to record new ones |

One practical note: run **either** the probe **or** the gateway, not both. They share one MQTT
client id, so the broker evicts one of them (the probe warns about this now).
