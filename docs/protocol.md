# Ecovacs "ngiot" protocol — notes for the DEEBOT T90 family

Everything here was read out of [DeebotUniverse/client.py](https://github.com/DeebotUniverse/client.py)
(`dev` branch, `deebot-client` 18.7.0) and its issue tracker, plus a documented Home Assistant
custom-command recipe. Where a fact comes from a user's captured traffic on real hardware, the
exact model is stated — the T90 family is *not* uniformly covered yet.

Legend: ✅ verified on hardware · 📖 present in library source · ❓ unverified/guess

---

## 1. Device identity

The cloud returns a device record per robot. The two fields that matter are `class` (the
hardware/behaviour profile id) and `model` (the internal project code).

| Marketing name | `class` | `model` | Notes |
|---|---|---|---|
| DEEBOT T90 OMNI | `7fpaed` | `SHAKESPEARE_LITE_EU_WH` | 📖 requested, no profile upstream |
| DEEBOT T90 PRO OMNI | `twunby` | `SHAKESPEARE_AM_BLK` | ✅ tested, fw 1.103.0 (see below) |
| DEEBOT T90 MAX PRO OMNI | `qqp88t` / `u7ytef` / `wtucka` | `PASCAL_INT_HIGH_B_EUH` / `PASCAL_INT_HIGH_W` / `PASCAL_INT_HIGH_B` | ❓ aliased to `twunby` by the community |
| DEEBOT T90 MAX OMNI | `mh5ssi` | `PASCAL_INT_LOW_B` | ❓ |
| DEEBOT T90 Ultra (CN, water-connected) | `gd6d85` | `SHAKESPEARE_PRO_WH_AUTO` | ✅ owner reports 40 entities working |
| DEEBOT T90 PRO (CN, plumbed) | `guaexd` | — | ✅ |

The `UILogicId` reveals two separate product families inside the "T90" name: the **MAX**
variants report `pascal_ww_h_pascalh5`, while the **PRO OMNI / OMNI / Ultra** variants report
`shakespeare_ww_h_shakespeareh5` (their `model` strings start with `SHAKESPEARE_`). Do not
assume a capability profile moves between the two families. All of them are `company: eco-ng`
and — importantly — carry a `service` block:

```json
"service": {
  "jmq": "jmq-ngiot-eu.dc.ww.ecouser.net",
  "mqs": "api-ngiot.dc-eu.ww.ecouser.net"
}
```

So this generation is **Ecovacs' own "ngiot" stack**, not AWS IoT and not Aliyun. The
`sucks`-era AWS SigV4 machinery does not apply.

> The practical consequence: if your robot reports a class this release of `deebot-client`
> doesn't know, the library refuses it before you can send anything. `probe.py --force-class
> twunby` exists to get around that *for measurement only*.

---

## 2. Transport

### 2.1 REST (login + device list)

📖 From `deebot_client/authentication.py`:

- portal: `https://portal{continent}.ecouser.net` — `continent` is `-eu`, `-na`, …
- login: `https://gl-{country}-api.ecovacs.{tld}` where `tld = "com"` except China
- device list: `POST` with `{"userid": …, "todo": "GetDeviceList"}` to
  `…/api/users/user.do`

The password is sent **md5-hashed** (`Authenticator(config, account_id, md5(password))`), and
requests are signed: `authSign = md5(<sign-on text>)` with an RSA public key loaded from the
response metadata. A Java/TS reimplementation needs that signing chain — it is the only
non-trivial crypto in the whole flow.

Credentials come back as `{user_id, token, expires_at}`; `token` is what MQTT uses as password.

### 2.2 MQTT

📖 From `deebot_client/mqtt_client.py`:

| | |
|---|---|
| broker | `mq{continent}.ecouser.net` (e.g. `mq-eu.ecouser.net`) |
| port | `443`, TLS |
| client id | `{user_id}@ecouser/{client_device_id}` |
| username | `{user_id}` |
| password | `{token}` |
| TLS verify | **disabled** in the library (`check_hostname=False`, `CERT_NONE`) |

`client_device_id` is an arbitrary per-installation id. **Do not reuse the phone app's id** —
the broker kicks duplicate client ids, so your tool and the app would fight.

The library's broker host is derived from the country, not from `service.jmq`; both point at
the same fleet.

### 2.3 Topics

```text
downlink (robot -> you)
  iot/atr/<event>/<did>/<class>/<resource>/j
  iot/p2p/<cmd>/<did>/<class>/<resource>/p/<requestId>/j        # response to your request

uplink (you -> robot)
  iot/p2p/<cmd>/<did>/<class>/<resource>/q/<requestId>/j
```

`q` = request, `p` = response. `requestId` is a short random string the library generates and
correlates with a `TTLCache` (60 s). Envelope:

```json
{
  "header": { "pri": "1", "ts": 1762000000.0, "tzm": 480, "ver": "0.0.50" },
  "body":   { "data": { "act": "forward", "a": 0 } }
}
```

Replies come back as `{"body": {"code": 0, "msg": "ok"}}`; non-zero codes seen in the wild:

| code | msg | meaning |
|---|---|---|
| 0 | ok | accepted |
| 20003 | `rcp not support` | firmware does not implement this RCP at all |
| 20004 | `get act fail` | malformed/missing fields for the requested act |
| 20011 | `unknown type` | `content.type` not understood |

---

## 3. Command reference

`header` omitted below; these are the `body.data` payloads. All go through the generic
"custom command" path (`CustomCommand(name, args)` in the library,
`vacuum.send_command` in Home Assistant).

### 3.1 Manual / joystick control — the RC primitive

| RCP | payload | status |
|---|---|---|
| `move` | `{"act": "forward"}` | ✅ **T90 PRO OMNI**, fw 1.103.0 |
| | `{"act": "turnLeft", "a": 178}` | ✅ turns **require** `a`; without it → `20011 format error` |
| | valid `act`: `forward` `backward` `turnLeft` `turnRight` `stop` | ✅ |
| | `SpinLeft` / `SpinRight` / `trunAround` | ❌ `20004 unkown act type` (older generation's names) |
| | `a` — required for turns, ignored as an angle (`a=90` and `a=178` both gave ~205°) | ✅ measured |

Documented by a T80 owner who unpinned the Android app and captured its traffic
([client.py #1357](https://github.com/DeebotUniverse/client.py/issues/1357),
[home-assistant.io #42590](https://github.com/home-assistant/home-assistant.io/pull/42590)).

**Measured on a T90 PRO OMNI (fw 1.103.0).** `{"act":"stop"}` answers `code 0` in 63–93 ms
round trip through the EU broker, and every move is a **discrete pulse of about five seconds**
that ends by itself — no `stop` needed:

| act | displacement | speed | note |
|---|---|---|---|
| `forward` | **974 mm** | ~0.20 m/s | measured with `probe.py step` |
| `backward` | **412 mm** | ~0.09 m/s | same duration, slower gear |
| `turnLeft` | **≈205°** left | ~48°/s | needs `a`; ~4.2 s |
| `turnRight` | **≈195°** right | ~48°/s | needs `a`; ~4.2 s |
| `turnLeft` then `stop` after 565 ms | **28°** | ~50°/s | ✅ **this is how to aim** |

⚠️ **Turns silently require a field.** `{"act":"turnLeft"}` answers `20011 "format error"`;
add `a` and the identical act is accepted. `a` does **not** set the angle — `a=90` and
`a=178` both produced ~205°. Forward/backward do not need it.

**Controlling the angle.** There is no angle parameter. `a` is required but ignored as an
angle, and `speed`, `time`, `angle`, `degree`, `count` were all accepted (`code 0`) and all
ignored — the firmware accepts unknown fields silently, so a `code 0` proves nothing about a
field being understood. The only working method is to **interrupt**: publish the turn, wait
`degrees ÷ 51.4°/s`, publish `move stop`. Three holds (319/565/1065 ms → 17°/28°/55°) fit
`angle ≈ 51.4 × hold` within 1°, with an intercept of ≈0°. Accuracy is roughly ±5°, limited by
publish latency; treat it as nudge-and-check, not dead reckoning.

⚠️ **`SpinLeft`/`SpinRight` are a trap.** They are the older generation's names (they appear in
`ecovacs-deebot.js`'s `MOVE_ACTION`) and this firmware rejects them with
`20004 "unkown act type"`. Two different codes, two different problems: `20011` = wrong
payload shape, `20004` = act not implemented here. Replies arrive in the wrapped `ret`/`resp` envelope and carry
`fwVer: 1.103.0`, `ver: 0.0.1`, `wkVer: 0.1.54`.

### 3.2 Cleaning

The T90 generation rejects the **V1** `clean` command and uses `clean_V2`.

| Goal | RCP | payload | status |
|---|---|---|---|
| start auto | `clean_V2` | `{"act":"start","content":{"type":"auto"}}` | ✅ T90 PRO |
| pause | `clean_V2` | `{"act":"pause","content":{"type":""}}` | ✅ T90 PRO |
| resume | `clean_V2` | `{"act":"resume","content":{}}` | ✅ T90 PRO |
| stop *and dock* | `clean_V2` | `{"act":"stop_and_return"}` | ✅ T90 PRO |
| **return to the charger** | `charge` | `{"act":"go"}` | 📖 T90 profile (`deebot-client` `Charge`); simulator-tested, not motion-tested here |
| stop (in place) | `clean_V2` | `{"act":"stop","content":{"type":""}}` | ❌ **ignored** on T90 PRO |
| **clean these rooms** | `clean_V2` | `{"act":"start","content":{"type":"freeClean","value":"1,3;1,7"}}` | ✅ T90 PRO |
| **clean this point** | `clean_V2` | `{"act":"start","content":{"type":"mapPoint","value":"-2900,-5500"}}` | ✅ T80, ❓ T90 |
| clean a room id (old way) | `clean_V2` | `{"act":"start","content":{"type":"spotArea","value":"4"}}` | ❌ accepted but no motion on T90 PRO |
| custom rectangle | `clean_V2` | `{"act":"start","content":{"type":"customArea","value":…}}` | ❓ format unknown |
| V1 start | `clean` | `{"act":"start","type":"auto"}` | ❌ `20003 rcp not support` |

`freeClean` value grammar (verified by testing all variants on a T90 PRO):

```text
"<count>,<roomId>"                       -> one room
"<count>,<roomId>;<count>,<roomId>"      -> ordered list, both cleaned
"<count>,<roomId>,<count>,<roomId>"      -> only the last room is cleaned  (app's old format)
"1,2;1"                                  -> rejected
```

So: `1,3;1,7` means "room 3 once, then room 7 once".

> `charge` is `deebot-client`'s `Charge` command (`{"act":"go"}`) and is listed by the T90
> `twunby` profile. This repository tested it against `--simulate`, not by driving the real
> robot; a reply of `30007` means the robot is already charging.

### 3.3 Modes and settings (what decides vacuum vs mop)

| Goal | RCP | payload |
|---|---|---|
| work mode | `setWorkMode` | `{"workMode": <enum>}` — enum values include `vacuum`, `mop`, `vacuumAndMop`, `mopAfterVacuum` |
| fan speed | `setFanSpeed` | `{"speed": <level>}` |
| water | `setWaterInfo` | `{"amount": <0..50>}` |
| auto-empty | `setAutoEmpty` | `{"frequency":"smart","enable":1,"intensity":1}` — **all three fields required**, else `20004` |

### 3.4 State and map

| Goal | RCP | payload | note |
|---|---|---|---|
| position + station | `getPos` | `["deebotPos","chargePos"]` | returns `x`, `y`, `a` (heading) — same frame as `mapPoint`; `chargePos` is the charging station, exposed by the hub as `state.station` |
| battery | `getBattery` | — | |
| map list | `getCachedMapInfo` | — | gives `data.info[]` with `mid`, `using`, `angle`; room names are in `getMapSet_V2` |
| map info | `getMapInfo_V2` | `{"mid":"<mid>","type":"0"}` | **V2**; `type` is required (`20011` without it). Base64+zstd JSON of **vector layers in millimetres** — no bitmap |
| room set | `getMapSet_V2` | `{"mid":"<mid>","type":"ar"}` | **V2**; `ar` = rooms, also `vw`/`mw` = virtual walls / no-mop zones. Base64+zstd JSON of room records, no polygons |
| clean trace | `getMapTrace` | `{"pointCount":200,"traceStart":N}` | paginated 5-byte path records; base64+LZMA on the T90 (the decoder also takes zstd); raw x/y are **10 mm units** (×10 = millimetres); `totalCount` is authoritative; empty `traceValue` = no run |
| work state (robot + station) | `getWorkState` | — | ✅ answers on the T90 (read-only probe, docked: `robotState`/`stationState` = `idle`/`idle`); `data.robotState.trigger` = `"schedule"` / `"app"` is the **run source** (M6). 📖 wired in the `twunby` profile. The `onWorkState` **push** is still ❓ (none observed while docked) |
| station state only | `getStationState` | — | ✅ **answers on the T90** (`state`, `content.type`, `content.motionState`, `content.error`, `handEmpty`) even though the `twunby` profile does not wire it; the gateway does not use it |
| clean stats | `getStats` | — | ✅ answers on the T90: `area` in **m²**, `time` in **seconds** (measured 14 m² / 1260 s = 21 min), `type` `""` while docked. The `onStats` push is still ❓ |
| error | `getError` | — | ✅ answers on the T90 (`{"code":[]}` = no error); `ErrorEvent(code, description)` via the library's error-code table |
| schedules | `getSched_V2` | `{"type": 1}` | ✅ read-only (M6): `data` is a JSON **array** of schedule objects; the plan is referenced from `content.jsonStr`; `repeat` is a Sunday-first 7-char bitmap; `hour`/`minute` are robot-local |
| saved plans | `getQuickCommand` | `{"type": "1"}` | ✅ read-only (M6): `data` is an array of map groups (`{"array": [...], "mid"}`); each plan's `content` is a `;`-separated ordered room list |
| robot timezone | `getTimeZone` | — | ✅ read-only (M6): `data.code` is an IANA zone id (`data.tzm` = minutes offset); schedule times are local to it |
| do not disturb | `getBlock` | — | ✅ read-only: `{"enable":0,"start":"20:0","end":"8:0"}` — a **DND window**, not a cleaning schedule |
| old map endpoints | `getMajorMap`, `getMapSubSet`, `getMapImage` | | ❌ `20003` on T90 |
| minor map | `getMinorMap` | `{"mid":"<mid>","type":"ol","pieceIndex":0}` | ❌ `20005 get minor map fail`; no major/minor capability in the T90 profile |

The V1 map endpoints return `rcp not support` on this generation — anything that renders a map
must go through the `_V2` family. The floorplan is vector data; see
[`map-format.md`](map-format.md) for every field and the decoder.

#### Automation and mission reads (M6): schedules, saved plans, cleaned path

Measured read-only on a T90 PRO OMNI, fw 1.103.0, 2026-11-03 (robot idle/docked): 35 `get*`
requests in one MQTT session, all `code 0`. Every call below is a **read**: the gateway only
ever sends it from its two poll loops or a read-only HTTP GET, never as a command. The schedule
screen needs no `getBlock`/`getSched` guesswork — those names do not work on this firmware
(`getSched`, `getSchedule*`, `getCleanInfo*`, `getCleanState*`, `getCleanPlan*` → `20003 rcp not
support`; do not add them).

**`getSched_V2` `{"type": 1}`** — `data` is a JSON array of schedule objects:

```json
{"content": {"jsonStr": "{\"content\":{\"entrust\":0,\"name\":\"<plan name>\",\"type\":\"qcClean\",\"value\":\"<qcid>\"},\"router\":\"plan\"}", "name": "clean"},
 "enable": 1, "hour": 9, "minute": 30, "index": 0, "mid": "<mid>", "mapNickName": "<map>",
 "repeat": "0111110", "sid": "<sid>", "state": 0, "supportBatchDel": 1, "trigger": "app"}
```

- `repeat` is a 7-character bitmap, **index 0 = Sunday** (`"0111110"` = Mon–Fri,
  `"0000000"` = no day selected / one-off); `enable` 0/1 pauses the schedule; `hour`/`minute`
  are wall-clock in the robot timezone (verified: a scheduled run started ~2 m 23 s after its
  schedule's nominal minute).
- `content.jsonStr` is a JSON **string**; `content.type = "qcClean"` + `content.value = <qcid>`
  is the saved plan it runs, and `content.name` repeats the plan name. `trigger` here is the
  source that created/last edited the schedule (not the run source). `state`, `index` and
  `supportBatchDel` have unknown semantics — pass through.

**`getQuickCommand` `{"type": "1"}`** — `data` is an array of map groups
`{"array": [plan, …], "mid": "<mid>", "supportBatchDel": 1, "sort": ""}`. A plan is
`{"qcid", "name", "content", "icon", "mid", "fromAiRecommend", "state", "type"}`, and its
`content` is `;`-separated room entries, each `,`-separated: `f1` is the **room id** (matches
`getMapSet_V2`), `f3` the repeat count, and the entry order is the **plan order**. Fields
`f0`, `f2`, `f4`–`f8` are opaque per-plan settings (values observed, labels not proven);
preserve the raw fields, do not invent meanings.

**`getWorkState`** — `data.robotState.trigger` (`"schedule"` / `"app"`) reports why the
current/last run started; `data.stationState.trigger` is independent and must not be
conflated. No supported RCP returns a plan id for an app-started run, so schedule→plan
attribution comes from the schedule content (see [`findings.md`](findings.md) E15).

**`getTimeZone`** — `data.code` is the robot's IANA zone (e.g. `Europe/Berlin`), `data.tzm`
the UTC offset in minutes; schedule/DND hour-minute values are local to it. Field-name caveat:
the zone id lives in `data.code`, not `data.timezone`.

**`getMapTrace` `{"pointCount": 200, "traceStart": N}`** — one page of the cleaned path:
`{"cleanId", "mid", "tid", "totalCount", "traceStart", "pointCount", "traceValue"}`.
`pointCount` in the reply echoes the **requested** page size (the last page can be shorter);
`totalCount` is authoritative (constant across the pages of one trace). Page with
`traceStart += pageSize` until `traceStart >= totalCount`. `traceValue` is base64 of packed
5-byte little-endian records (`int16 x, int16 y, flags`; `flags & 0x80` = pen-up); on this
firmware it is **LZMA**, not zstd (map info/set are zstd), and the raw `int16` values are
**10 mm units** (centimetres) — multiply by 10 for the millimetre map frame. `cleanId` equals
`getStats.cid`. A non-empty real trace was measured: **4549 points / 23 pages**, still
readable while idle (**the trace outlives the run**), and `totalCount` can keep growing while
a run is in progress, so re-check it after paging. Empty `traceValue` is a valid “no run”
reply.

**`getBlock`** is Do-Not-Disturb (`{"enable", "start": "20:0", "end": "8:0"}`, `H:M` local
time), not a cleaning schedule.

**`getStats` as run identity (M6).** `getStats` already existed as an M5 read; M6 additionally
reads it raw in the mission poller because its `start` (epoch seconds) and `cid` are the only
authoritative run identity available while the robot is idle. That is what lets a gateway
started after the run adopt the finished run as a last-run summary (see
[`mission-view-plan.md`](mission-view-plan.md) §5.5). It remains a read-only `get*` call; its
`area`/`time` fields feed the mission stats and its `start`/`cid` the session identity.

#### Activity events: work state, station, stats, errors

The "current activity" view (M5) reads four more event families. The **refresh commands were
verified read-only on the real robot** (2026-11-02, fw 1.103.0): `getWorkState`, `getStats`,
`getError`, `getChargeState`, `getBattery` and even `getStationState` answer `code 0`; no
state-changing command was sent. The **push** messages (`onWorkState`, `onStats`) and the
station's busy phases during a real clean remain unverified — the robot stayed docked. The
mapping below is from `deebot-client` **18.7.0**, class `twunby`.

The T90 profile (`deebot_client/hardware/twunby.py`) wires these as
`state=CapabilityEvent(StateEvent, [GetChargeState(), GetWorkState()])`,
`station.state=CapabilityEvent(StationEvent, [GetWorkState()])`,
`stats.clean=CapabilityEvent(StatsEvent, [GetStats()])`,
`error=CapabilityEvent(ErrorEvent, [GetError()])` and
`availability=CapabilityEvent(AvailabilityEvent, [GetBattery(is_available_check=True)])`.
Subscribing is enough: deebot-client's `EventBus` issues the profile's refresh commands on the
first subscription, so this repository adds **no polling loop and no new RCP calls** of its own.

The robot pushes `onWorkState` (`deebot_client/messages/json/work_state.py`), whose
`robotState.state` × `stationState.state` pair is mapped to the two event families:

| `stationState.state` | robot event (`StateEvent`) | station event (`StationEvent`) |
|---|---|---|
| `idle` | `robotState.state` `idle` → none; `cleaning` → `CLEANING` | `IDLE` |
| `goCharging` | `RETURNING` | `IDLE` |
| `goEmptying` | `RETURNING` | `IDLE` |
| `emptying` | `DOCKED` | `EMPTYING_DUSTBIN` |
| `washing` | `DOCKED` | `WASHING_MOP` |
| `drying` | `DOCKED` | `DRYING_MOP` |

Only the `robotState.state` values `idle` and `cleaning` are recognised; any other pair is
ignored. When `data.paused == 1` the robot event is overridden to `PAUSED` (the station event is
still emitted). The station enum is `0 IDLE, 1 EMPTYING_DUSTBIN, 2 WASHING_MOP, 3 DRYING_MOP`.

`onStats` (`deebot_client/messages/json/stats.py`) notifies
`StatsEvent(area, time, type)` with the payload fields copied verbatim; the library does not
convert them. **Measured on the T90:** `area` is m² and `time` is **seconds** — `getStats`
returned `area: 14, time: 1260` after a 21-minute clean (deebot-client's HA sensor divides
`time` by 60 for its minutes sensor, which is what the UI here does too). `getStats` is the
refresh command; the `onStats` push itself was not observed while docked.

`getError` answers with a `code` list; the library takes the last code, maps it through its
error table and notifies `ErrorEvent(error, description)` (also `StateEvent(ERROR)` for
non-zero codes). The T90 answered `getError` with `{"code": []}` while docked (no error).

`getStationState` **is supported by the T90** (read-only reply: `state: 0`, `content.type: 0`,
`content.error: [314]`, `content.subContent.handEmpty`) even though the `twunby` profile does
not wire it. `deebot-client`'s `OnStationState` only maps emptying and drying, so the gateway
keeps using `getWorkState` for the station card.

---

## 4. Open questions (the actual research agenda)

These are what `tools/probe.py` is for. Ordered by how much they block the project.

1. **Does `move` work on T90?** Confirmed on T80 OMNI only. If the firmware answers `20003`,
   the cloud-RC idea dies and we go looking for a LAN channel. *Test:* `probe.py move forward --yes`.
2. **What are `move`'s semantics?** Pulse (fixed distance/time then stop) vs. continuous
   (runs until `stop`/obstacle)? Is there a speed or duration field the app also sends?
   *Test:* `probe.py run --steps forward:0,stop:5000` and measure the distance travelled;
   then try with and without a `stop`.
3. **What is `a` in `move`?** Current heading (`getPos.a`), a sequence number, or a speed?
   *Test:* compare with `getPos` before/after; try `a=0` vs `a=<current>`.
4. **Rate limit.** Minimum interval between `move` commands before the robot drops them.
   *Test:* burst 20 commands at 50/100/200 ms and see which replies error.
5. **Coordinate frame.** **Answered for the map:** millimetres, shared by `getPos`,
   `mapPoint` and `getMapInfo_V2`; there is no pixel frame. See
   [`map-format.md`](map-format.md) §6. Still to measure: rotated maps (`angle` 90/180/270)
   and real `mapPoint` placement accuracy.
6. **Mop-only at a point.** Does `mapPoint` honour `setWorkMode`, or does it always run the
   current global clean preference? *Test:* set `mop`, send `mapPoint`, observe.
7. **Local network channel.** Does the robot listen on anything on the LAN? A camera model
   might expose RTSP; if so, is there any control listener? *Test:* `nmap -p- <robot-ip>`.
   This is the only route to *low-latency* RC, so it is worth 20 minutes even if it fails.
8. **Is `move` gated?** Some models want the app's "remote control" screen open first. Watch
   for an RCP like `setRemoteControl` / `enterManualMode` in the APK.

---

## 5. Where to go next with REA

[REA](https://github.com/morluto/rea) is an MCP toolkit for exactly this kind of work; it is
not Ecovacs-specific. Applied here, in order of value:

1. **APK static analysis** (`Android APKs` target: manifest, classes, decompiled methods,
   needs headless JADX + JDK). Pull `Ecovacs Home` (`com.eco.global.app`) and decompile. Hunt
   for: `"move"`, `"clean_V2"`, `"mapPoint"`, `"customArea"`, and the manual-control fragment.
   You want the **command builder** for the joystick — it shows the full payload, including
   any fields the community hasn't discovered.
2. **Network capture analysis** (`HAR`/`SAZ`/pcap targets). The app pins certificates, so the
   proven route is to strip pinning first: `mitmproxy` + `android-unpinner`
   (that is how the T80 owner got `move`). Then feed the HAR to REA and let it enumerate the
   endpoints and payloads.
3. **Firmware** (`binwalk`/`unblob` target). Only if you go for on-robot control. Public dumps
   exist for some models; the T90 family is recent, so expect to acquire the OTA yourself.

What REA is *not* needed for: the bulk of the cloud protocol is already documented in
`deebot-client` source. Use REA for the gaps in §4, not for re-deriving what is already known.
