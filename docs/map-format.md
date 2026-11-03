# Map payload format — measured on a T90 PRO OMNI (M1)

Measured **2026-11-02**, firmware **1.103.0**, class `twunby`, `deebot-client` 18.7.0.
This is the M1 answer to the map questions: what the four V2 map RCPs actually return, what
is compressed, and what a renderer can and cannot get from them.

> **Update 2026-11-03 (M6):** §5 now documents a **non-empty** trace measured on the robot
> (4,549 points, paginated, decoded). That capture corrected two claims in §5: the trace
> payload is LZMA (not zstd) on this firmware and its raw int16 coordinates are **10 mm units**
> (not millimetres). The map payloads themselves are unchanged (still zstd, still mm).

Reproduce it with:

```bash
.venv/bin/python tools/probe.py mapdump --pose
```

`mapdump` discovers the active map from `getCachedMapInfo` itself (override with `--mid`),
fetches `getCachedMapInfo`, `getMapInfo_V2`, `getMapSet_V2` and `getMapTrace`, and writes the
raw envelopes plus decoded JSON to `docs/map-raw/`. It is read-only by construction: those
four RCPs (plus a read-only `getPos` when `--pose` is given) are the only commands it can
send. There is no `--yes` path and no motion helper call.

> **Privacy:** a map dump is the floor plan of the flat plus the user's room names.
> `docs/map-raw/` is gitignored on purpose. Do not commit a dump, paste one into an issue, or
> attach one to a bug report. This document uses synthetic coordinates in its grammar
> examples and does not reproduce the room names or polygons; the measured aggregate numbers
> (sizes, counts, bounding box) are included because they answer the extent question.

## Short answers

| Question | Answer |
|---|---|
| Is a floorplan bitmap discoverable? | **No.** The floorplan is **vector geometry** inside `getMapInfo_V2`. There is no base64 PNG/JPEG, no width/height, no palette, no raster anywhere in these four replies. |
| Is the pixel → millimetre extent discoverable? | **The premise does not apply.** There is no pixel frame to convert. Coordinates are already **signed millimetres** in the same frame as `getPos` and `mapPoint`. A renderer needs a viewport scale/offset (and a y-flip because screen y grows downward), not a calibrated pixel→mm transform. |

Measured volume for this map:

| payload | compressed | decompressed | content |
|---|---:|---:|---|
| `getMapInfo_V2.data.info` | 1,853 B (base64+zstd) | 6,666 B | 3 vector layers: outline, room polygons, block lines |
| `getMapSet_V2.data.subsets` | 242 B (base64+zstd) | 562 B | 8 room records (names, centres, settings; **no polygons**) |
| `getMapTrace.data.traceValue` | 0 B | 0 B | empty trace (`totalCount: 0`; robot had no current run) |

---

## 1. The reply envelope

All four replies arrive in the same wrapped `iot/p2p` envelope. `server/brands/ecovacs/replies.py` already
unwraps it; the fields that matter here are `resp.body.code`, `resp.body.data` and
`resp.header`:

```json
{
  "ret": "ok",
  "resp": {
    "body": {
      "code": 0,
      "msg": "ok",
      "data": { }
    },
    "header": {
      "fwVer": "1.103.0",
      "hwVer": "0.1.1",
      "pri": 1,
      "ts": "1793625577544",
      "tzm": 60,
      "ver": "0.0.1",
      "wkVer": "0.1.54"
    }
  },
  "id": "ifbmja",
  "payloadType": "j"
}
```

| field | type | meaning |
|---|---|---|
| `ret` | string | transport result, `"ok"` here |
| `resp.body.code` | int | RCP result; `0` = success. `20011` = payload shape, `20003` = RCP not supported, `20005` = minor-map request failed |
| `resp.body.msg` | string | human message, `"ok"` on success |
| `resp.body.data` | object | command-specific payload; the four sections below |
| `resp.header.fwVer` | string | firmware version; `1.103.0` |
| `resp.header.hwVer` | string | hardware revision; `0.1.1` |
| `resp.header.pri` | int | transport priority; `1` |
| `resp.header.ts` | string | reply time in Unix **milliseconds** |
| `resp.header.tzm` | int | time-zone value, `60`; exact unit unconfirmed (minutes is plausible) |
| `resp.header.ver` | string | protocol version, `0.0.1` |
| `resp.header.wkVer` | string | working/companion version, `0.1.54` |
| `id` | string | MQTT message id; changes per request |
| `payloadType` | string | `"j"` (JSON) |

No field in these envelopes is `null` for this robot. Empty slots use `"0"`, `0` or `""`
depending on the field, not `null`.

---

## 2. `getCachedMapInfo` — the map list

Request: no argument (`None`). This is the discovery command: it is where the active `mid`
comes from. The list is **`data.info[]`**, not `data.maps`.

```json
{
  "data": {
    "enable": 0,
    "info": [ { }, { }, { }, { } ]
  }
}
```

`data.enable` is an int (`0` observed; meaning unknown). `data.info` is always four slots on
this robot, including empty ones. Every slot carries the full field set:

| field | type | observed active value | meaning / confidence |
|---|---|---|---|
| `angle` | int | `0` | map rotation in degrees, one of `0`, `90`, `180`, `270`; deebot-client models it as `RotationAngle`. Meaning of the rotation (display vs. stored coordinates) needs a rotated map to confirm |
| `backupId` | string | `"707234657"` | id of a backup map; `"0"` on empty slots |
| `built` | int | `1` | `1` = map has been built; `0` on empty slots |
| `index` | int | `0` | slot index, `0`–`3` |
| `isFastBuilding` | int | `4` | unknown enum; `0` on empty slots |
| `lock` | int | `0` | unknown; `0` on all slots |
| `mid` | string | `"1864469219"` | map id; `"0"` means the slot is empty |
| `mts` | int | `1793613734` | Unix **seconds** (`2026-11-02T10:02:14Z`); most likely last map modification. `0` on empty slots |
| `name` | string | `"Map 1"` | user-visible map name; `""` on empty slots |
| `show` | int | `1` | unknown; `0` on empty slots |
| `status` | int | `0` | unknown enum; empty slots are `1` |
| `userOprated` | int | `1` | firmware spelling of "user operated"; unknown; `0` on empty slots |
| `userSetting` | object | `{"blockFallDetection": 0}` | the only key observed; `blockFallDetection` is `0`/`1` |
| `userUsing` | int | `1` | `1` = this is the user's selected map |
| `using` | int | `1` | `1` = this is the map the robot is currently using |

All empty slots in this reply had `mid: "0"`, `built: 0`, `using: 0`, `userUsing: 0`,
`backupId: "0"`, `mts: 0`, `name: ""`, `angle: 0`. Selection rule used by `mapdump`:

1. `--mid` if given (even if it is not listed);
2. otherwise the entry with the highest `(userUsing, using, built, -index)` — i.e. prefer the
   user's selection, then the robot's current map, then a built map, then slot 0.

Do not hardcode `1864469219`; it is this flat's id and will change when the map is rebuilt or
the account moves to another robot.

---

## 3. `getMapInfo_V2` — the floorplan, as vectors

### Request

```json
{"mid": "1864469219", "type": "0"}
```

**`type` is required.** `{"mid": "1864469219"}` alone answers `20011 format error` on this
firmware. `type` is the string `"0"`, not the number `0`.

### Reply fields

```json
{
  "data": {
    "batid": "ifbmja",
    "index": "1",
    "info": "<base64 zstd frame>",
    "infoSize": 6666,
    "mid": "1864469219",
    "msgid": "",
    "outlineComplete": 0,
    "outlineVer": "1",
    "serial": "1",
    "type": "0",
    "using": 0
  }
}
```

| field | type | observed | meaning / confidence |
|---|---|---|---|
| `batid` | string | `"ifbmja"` | opaque session/correlation token; same for the map-info and map-set replies in one session, different across sessions. Do not persist it |
| `index` | string | `"1"` | unknown; possibly map slot index, but it is a string and does not match `getCachedMapInfo.index` (`0`) |
| `info` | string | 2,472 chars | base64 of a **zstd frame** (`28 b5 2f fd`); see below |
| `infoSize` | int | `6666` | **decompressed** byte length of `info`; it matched exactly |
| `mid` | string | `"1864469219"` | map id |
| `msgid` | string | `""` | unknown; empty |
| `outlineComplete` | int | `0` | unknown; probably `1` when the outline is complete, but a complete-looking map reports `0`, so do not rely on it |
| `outlineVer` | string | `"1"` | inner schema version. deebot-client skips `"0"` (non-active map) and only understands `"1"` |
| `serial` | string | `"1"` | unknown; likely a revision/serial |
| `type` | string | `"0"` | echoes the requested type |
| `using` | int | `0` | **not** a reliable active-map flag here: cached info says `using: 1`, this reply says `0`. Use `getCachedMapInfo` for discovery |

### Compression

`data.info` is standard base64. Decoded, it starts with the zstd magic `28 b5 2f fd` and
decompresses to exactly `infoSize` bytes of UTF-8 JSON. Python 3.14's stdlib
`compression.zstd` does this in one call; on older Pythons the optional `zstandard` package
works. deebot-client's helper treats "not zstd" as LZMA/7z, so some older models may use that
instead; the T90 uses zstd.

### Decompressed JSON — layer list

The decompressed payload is a JSON **array of layers**. Each layer is an array whose first
element is the layer type (a string), followed by entries (also strings):

```json
[
  ["1", "<outline entry>", "<outline entry>", "..."],
  ["2", "<room polygon>", "<room polygon>", "..."],
  ["6", "<block-line polygon>", "<block-line polygon>", "..."]
]
```

Layer type mapping (from deebot-client `src/map/map_info.rs`, confirmed present here):

| type | name | observed | points | grammar |
|---|---|---|---:|---|
| `"1"` | outline | 8 entries, ids `0`–`7` | 78 | `<entry-id>;x,y,<marker>;x,y,<marker>;...` |
| `"2"` | room | 8 entries, ids matching room ids | 121 | `<room-id>;x,y;x,y;...` |
| `"5"` | unknown5 | absent | 0 | not understood; deebot-client ignores it |
| `"6"` | block line | 8 entries, ids matching room ids | 427 | same grammar as room: `<room-id>;x,y;x,y;...` |
| `"3"`, `"4"` | reserved/unknown | absent | 0 | deebot-client rejects these types |

All observed entry ids for the room and block-line layers are exactly the eight room ids
from `getMapSet_V2` (`2, 4, 5, 6, 7, 8, 10, 11`). The room polygons therefore join to the
room names/centres by id; the room set itself carries no polygons.

#### Outline entries (type `1`)

The entry id is skipped. Each point is `x,y` plus an optional third field:

```text
0;0,0,1;1000,0,1;1000,1000,3-1-0;2000,1000,1
```

* the third field `3-1-0` is a **pen-up marker**: the point is a break, and the next point
  starts a new sub-path rather than connecting to it. This is how one outline entry can
  describe several disjoint wall runs;
* any other marker (usually `1`, or missing) means the point is connected to the previous
  one;
* outlines are **open** polylines (`closed: false`), so a renderer must not close them;
* this map has 14 pen-up markers across the 78 outline points.

deebot-client parses `x,y,type` with `splitn(3, ',')` and only tests for the exact marker
`"3-1-0"`.

#### Room and block-line entries (types `2` and `6`)

```text
2;0,0;1000,0;1000,1000;0,1000
```

* the first field is the **room id** (it links to `getMapSet_V2`), then `x,y` pairs;
* these are **closed** polygons (`closed: true`), so the renderer closes the path back to the
  first point itself; the first point is not repeated in the payload;
* the room layer (`2`) is the cleanable room shape; the block-line layer (`6`) is a more
  detailed set of polygons keyed by the same room ids (8 entries, 427 points vs. 121 for the
  room layer). deebot-client calls type `6` "BlockLine" and draws it, but **its exact meaning
  is not known** — likely walls/furniture/obstacles inside a room. Do not treat it as the
  room boundary until it has been visually checked against the app.

### Coordinates and extent

* all coordinates are **signed numbers in millimetres**;
* they are in the **same frame** as `getPos` (`x`, `y`, `a`) and `mapPoint` — the frame whose
  unit was measured as 1 unit = 1 mm in `docs/findings.md` E2;
* the payload carries **no** origin, resolution, width/height, `xMin`/`yMin`, or pixel scale.
  The only extent available is derived from the geometry itself:

  | | x | y |
  |---|---:|---:|
  | minimum | −5,125 mm | −3,325 mm |
  | maximum | +5,775 mm | +5,925 mm |
  | span | 10,900 mm (10.90 m) | 9,250 mm (9.25 m) |

Evidence that map and robot share one frame (measured 2026-11-02):

* the map spans 10.90 × 9.25 m, a plausible flat, not a 10,900 m one;
* the charger pose `(92, 186)` falls inside the room-8 polygon;
* each room centre reported by `getMapSet_V2` falls inside the corresponding room polygon;
* `getPos` reports millimetres (E2), and `mapPoint` uses the same values.

The `deebotPos` in the same dump had `invalid: 1` at `(-5109, 193)`: inside the overall
outline bounds but outside every room polygon (on the left wall/unknown area). The charger pose
(`invalid: 0`, `(92, 186)`) is the reliable one while docked. This is a pose-validity flag, not
a frame mismatch.

### What is *not* in the payload

* no bitmap, PNG/JPEG magic, palette, or base64 image;
* no pixel width/height, no `resolution`, no `origin`, no `pixelSize`;
* no room names (those are in `getMapSet_V2`);
* no live pose (that is `getPos`);
* no cleaning path (that is `getMapTrace`).

The decompressed bytes are pure JSON: they start `[[` and end `]]`, not `\x89PNG`.

---

## 4. `getMapSet_V2` — rooms, names and settings

### Request

```json
{"mid": "1864469219", "type": "ar"}
```

`type` is required. The firmware also accepts `"vw"` (virtual walls) and `"mw"` (no-mop
zones) on this map; those return the same envelope with their own compressed subset lists.
`"ar"` is the room list and is what `mapdump` fetches. For completeness, `"vw"` decoded to
four records shaped `[id, "1", x1, y1, x2, y2, ...]` (virtual-wall segments), and `"mw"`
decoded to `[]`; neither is a raster layer.

### Reply fields

```json
{
  "data": {
    "batid": "ifbmja",
    "infoSize": 562,
    "mid": "1864469219",
    "msid": "84265922",
    "subsets": "<base64 zstd frame>",
    "type": "ar"
  }
}
```

| field | type | observed | meaning / confidence |
|---|---|---|---|
| `batid` | string | `"ifbmja"` | opaque session token, same as the map-info reply in this session |
| `infoSize` | int | `562` | decompressed length of `subsets`; matched exactly |
| `mid` | string | `"1864469219"` | map id |
| `msid` | string | `"84265922"` | map-set id; unconfirmed whether it changes with the room set |
| `subsets` | string | 324 chars | base64 of a **zstd frame** decompressing to a JSON array |
| `type` | string | `"ar"` | echoes the requested type |

decompressed JSON: an array of **8 arrays of 12 strings**. Every value is a string, including
numeric ones; field 9 is a single space (`" "`), not an empty string. No polygons here — the
polygons are the room layer in `getMapInfo_V2`, joined by the id in field 1.

### The 12 fields per room

The first, second, sixth, seventh, eighth and tenth fields are documented by deebot-client;
the rest are labelled honestly rather than guessed silently.

| # | observed | meaning / confidence |
|---:|---|---|
| 1 | `"2"` | room id (string integer). Joins to `getMapInfo_V2` layer 2/6 entry ids |
| 2 | `"<user label>"` | room name; user-assigned, may contain spaces and non-ASCII |
| 3 | `"0"` | icon number (deebot-client); all rooms use `"0"` here |
| 4 | `"6"`, `"2-5-7-8-10"` | **hypothesis:** ids of adjoining rooms, hyphen-separated. The Hall's list is exactly the rooms around it; not documented by the library |
| 5 | `"1"` … `"8"` | **hypothesis:** 1-based room clean order. The eight values are unique 1–8; not documented by the library |
| 6 | `"1825"` | room centre **x**, millimetres |
| 7 | `"-1725"` | room centre **y**, millimetres |
| 8 | `"1-0-2"` | clean config `<count>-<fan speed>-<water>` per deebot-client. All eight rooms report `1-0-2` |
| 9 | `" "` | blank/placeholder; unknown |
| 10 | `"1"` or `"2"` | floor type (deebot-client). Mapping to material (hard floor/carpet) not measured |
| 11 | `"0"` or `"2-0"` | unknown; deebot-client suggests a heavy-soil flag on newer X11 models, but this value format is not a 0/1 flag |
| 12 | `"0"` | T90-only extra field (deebot-client notes 11/12-field variants); unknown |

The room centres are in millimetres and match the room polygons: each centre lies inside its
polygon. That is the strongest confirmation that `getMapInfo_V2` and `getMapSet_V2` share
the robot's `getPos` frame.

### Note on the client-side warning

`deebot-client` 18.7.0 logs `Could not parse getMapSet: ... TypeError: string indices must be
integers` for this reply. That is **the library's V1-shaped handler** expecting dict entries
with `mssid`; it is not a firmware error. The raw reply has `code: 0` and the compressed
`subsets` string is valid. `mapdump` writes and decodes the raw reply directly, so the warning
is noise.

---

## 5. `getMapTrace` — the cleaning path (not the floorplan)

### Request

```json
{"pointCount": 200, "traceStart": 0}
```

`pointCount` is the page size (deebot-client uses 200); `traceStart` is the offset. The
`{"trace_start": 0}` spelling in the earlier plan is not what the client sends; the payload
above was accepted. The reply is a page, and `totalCount` says how many points exist.

### Reply fields

```json
{
  "data": {
    "cleanId": "210338859",
    "mid": "1864469219",
    "pointCount": 200,
    "tid": "1659912408",
    "totalCount": 0,
    "traceStart": 0,
    "traceValue": ""
  }
}
```

| field | type | observed | meaning / confidence |
|---|---|---|---|
| `cleanId` | string | `"210338859"` | id of the clean/run; unknown exact scope |
| `mid` | string | `"1864469219"` | map id |
| `pointCount` | int | `200` | **page size echoed from the request**, not the number of points returned |
| `tid` | string | `"1659912408"` | trace/run id; unknown exact scope |
| `totalCount` | int | `0` | total points in the trace. **Use this, not `pointCount`** |
| `traceStart` | int | `0` | offset of this page |
| `traceValue` | string | `""` | base64 of a compressed page — **LZMA** on the measured real trace, zstd for the map payloads; empty when there is no trace |

The empty trace is valid and expected while the robot is docked with no current/recent run:
`totalCount: 0`, `traceValue: ""` (not `null`).

### Non-empty trace encoding

> Updated **2026-11-03** (M6) with the first non-empty real trace. The layout below was
> originally checked synthetically because the live trace was empty; the real trace now
> confirms it **and corrects two earlier claims** — the raw coordinates are 10 mm units (not
> millimetres), and this firmware compresses the trace with LZMA (not zstd).

From deebot-client `src/map/points.rs`: `traceValue` is base64 of packed 5-byte records,
little-endian:

| offset | type | meaning |
|---:|---|---|
| 0–1 | `int16` LE | `x`, **10 mm units** (centimetres); ×10 = millimetres |
| 2–3 | `int16` LE | `y`, **10 mm units** (centimetres); ×10 = millimetres |
| 4 | `uint8` | flags. Bit 7 (`0x80`) set = **pen up** / disconnected; the other seven bits are unknown |

So a trace point is `struct.pack("<hhB", x, y, flags)` (or `flags | 0x80` for a break), and a
page is `base64(compress(records))`. The library's Rust parser calls the compression zstd, but
the measured T90 trace (fw 1.103.0) decodes as **LZMA** — the raw frame has no zstd magic
(`28 b5 2f fd`) and `mapdata.decompress_payload` identifies it as `lzma`; map info/set remain
zstd. `server.brands.ecovacs.mapdata.decode_trace` handles both containers and returns raw
`{x, y, connected}`; the production parser multiplies x/y by **10** to reach millimetres.

Measured real trace (2026-11-03, one completed scheduled run):

| property | value |
|---|---|
| points / pages | **4,549** points over **23** pages of 200 (last page 149); every page reported the same `totalCount: 4549` |
| pagination integrity | page 0 re-read returned identical `traceValue` bytes; concatenated decoded points = 4,549 |
| clean id | `cleanId` `474902523` = `getStats.cid` |
| compression | per page 506–834 B compressed → 1,000 B decompressed (745 B last) = 5 bytes/point, LZMA |
| break flag | 5 pen-up strokes (indices 0, 1969, 2055, 3819, 4515); two are returns to the dock point |
| path length | ≈421 m (sum of same-stroke steps) |
| units check | ×10 bbox 10.52 × 8.87 m sits inside the 10.90 × 9.25 m outline with a symmetric ~185–195 mm inset (robot radius), step ≈100 mm |
| lifetime | still readable while the robot is idle/docked — **the trace outlives the run**, and `totalCount` may keep growing while one runs |

Pagination: request the next page with `traceStart += pageSize` while
`traceStart < totalCount`. `pointCount` in the reply is the requested page size (echo), not the
number of points returned; trust `totalCount` and the decoded count. This was first documented
from the empty trace and has since been exercised on all 23 real pages. If a run is in
progress, re-read page 0 after paging and continue if `totalCount` grew.

The trace is **not** floorplan data: it describes where the robot has cleaned, not the walls
or rooms. Do not use it to discover the map extent.

---

## 6. Answers, explicitly

### Is a floorplan bitmap discoverable?

**No, not through the commands available on this robot.**

Evidence:

1. `getMapInfo_V2.data.info` decompresses to JSON vector layers — outline, room polygons and
   block lines — not to PNG/JPEG bytes. There is no image field anywhere in the reply.
2. `getMapInfo_V2` has no width, height, resolution, palette, origin or pixel-size field.
3. `getMapSet_V2` contains rooms, centres and settings — no polygons, no image.
4. `getMapTrace` is a path, and it is empty here.
5. The V1 image endpoints (`getMajorMap`, `getMapSubSet`, `getMapImage`) answer `20003 rcp not
   support` on this generation (`docs/protocol.md` §3.4).
6. A read-only `getMinorMap` request (the other raster path in deebot-client) answered
   `20005 get minor map fail` on this map, and the T90 profile in `deebot-client` 18.7.0 has
   no major/minor-map capability at all.

If a raster is wanted for M2, it has to be **rendered from the vectors** (SVG/canvas), not
downloaded. That is also better for click-to-go: the polygons are the exact shapes the robot
uses, and the cursor position can be converted to millimetres directly.

### Is the pixel → millimetre extent discoverable?

**There is no pixel extent to discover.** The geometry is already in millimetres in the same
frame as `getPos`/`mapPoint`, so there is no `x_mm = xMin + px * resolution` step and no
empirical affine fit needed for the map data itself.

What a renderer still needs is a **viewport transform**, not a data transform:

```text
screen_x = (x_mm - viewport.x_min) * scale
screen_y = (viewport.y_max - y_mm) * scale     # y flip: screen y grows downward
```

* `scale` is chosen to fit the outline bounds (`width 10,900 mm`, `height 9,250 mm`) into the
  canvas; it is a UI decision, not a protocol value;
* the y-flip is required because map y increases upward while canvas y increases downward.
  deebot-client's SVG renderer does the same (`calc_point` returns `(x / 50, -y / 50)`);
* if `getCachedMapInfo.angle` is not 0, apply the map rotation before drawing. deebot-client
  handles the four cases (`0/90/180/270`) in `src/map/mod.rs`; this flat is `0`, so the
  rotated cases are **not measured here**;
* the robot pose (`getPos.x/y`) uses the same millimetres and can be drawn with the same
  viewport transform (and the heading `a` in degrees).

The safety point from `docs/map-view-plan.md` still stands: even with a correct data frame,
the first click-to-go version must show the computed `mapPoint` coordinate and require a
confirm click. The transform is simple; the consequence of a sign error is still a robot
driving into the wrong room.

---

## 7. What remains unknown

| unknown | why it matters | how to settle it |
|---|---|---|
| exact meaning of layer type `6` ("BlockLine") | it may be walls/furniture; drawing it as room floor would be wrong | render it over the room layer and compare with the app, or move furniture and re-dump |
| `outlineComplete` (`0` on a complete-looking map) | could gate "map still building" in the UI | dump while a map is being built, or compare with the app's map state |
| `using: 0` inside `getMapInfo_V2` while cached info says `using: 1` | do not use it for discovery; unclear what it means | compare on a multi-map account, or during a map switch |
| `index`, `serial`, `msgid`, `isFastBuilding`, `lock`, `show`, `status`, `userOprated` | unknown metadata; not needed for M2 | correlate with app behaviour / map backup operations |
| map-set fields 4, 5, 11, 12 | field 4/5 hypotheses fit this flat; 11/12 are unknown | rename/reorder rooms and re-dump; compare with the app's room settings |
| floor type mapping (`1`/`2`) | might select carpet vs. hard-floor styling | compare with app, or move the robot to a carpeted room |
| map rotation (`angle` 90/180/270) | the display transform for rotated maps is untested | rotate/rebuild a map, or test on a second map |
| trace pagination and non-empty record flags | trace rendering is M2/M4, not floorplan | dump during/after a real clean |
| multi-map homes | only one built map here | add a second map; `mapdump --mid` already supports fetching a named map |
| map caching key | M2 wants to cache the static floorplan | use `mid` + `backupId`/`mts`; confirm what changes on a re-map |

---

## 8. Raw artifacts and code

`tools/probe.py mapdump --pose` writes to `docs/map-raw/` (gitignored):

| file | content |
|---|---|
| `getCachedMapInfo.json` | untouched reply envelope |
| `getMapInfo_V2.json` | untouched reply envelope, including the compressed `info` |
| `getMapSet_V2.json` | untouched reply envelope, including the compressed `subsets` |
| `getMapTrace.json` | untouched reply envelope |
| `getPos.json` | only with `--pose`; charger/deebot pose for the frame check |
| `map-info.decoded.json` | layers, every point, per-entry breaks, bounding box |
| `map-set.decoded.json` | 12-field room records, parsed plus raw strings |
| `map-trace.decoded.json` | `{x, y, connected}` points (empty here) |
| `summary.json` | active map, request codes/latencies, compressed sizes, counts, bounds |

Decoder: [`server/brands/ecovacs/mapdata.py`](../server/brands/ecovacs/mapdata.py). It is pure and unit-tested in
[`tests/test_mapdata.py`](../tests/test_mapdata.py) with synthetic payloads, so the repository
does not need to contain a real floor plan to test the format. `mapdump` itself is the only
network-touching part.

Cross-checked against `deebot-client` 18.7.0: [`src/map/map_info.rs`](https://github.com/DeebotUniverse/client.py/blob/dev/src/map/map_info.rs)
(layer types, entry grammar, outline break marker), [`src/map/points.rs`](https://github.com/DeebotUniverse/client.py/blob/dev/src/map/points.rs)
(trace records), [`src/util.rs`](https://github.com/DeebotUniverse/client.py/blob/dev/src/util.rs)
(zstd/LZMA), and the installed `deebot_client/commands/json/map/__init__.py` (room-set field
comments, including the 12-field T90 variant).

M1 was data and documentation only. **M2 is now implemented** separately: `/api/map` serves
the decoded scene (cached in `.cache/maps/`) and the browser draws it on a canvas — see
[`docs/map-view-plan.md`](map-view-plan.md). **M3 is implemented** on top of this schema: the
browser inverts the viewport transform in `web/viewport.js`, shows the computed coordinate,
and sends `{"act":"start","content":{"type":"mapPoint","value":"<x>,<y>"}}` only behind a
confirmation (with a visible dry-run mode). Room taps (M4) are still open; the payload schema
above does not change for them.
