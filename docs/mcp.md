# Drive the robot from an AI agent (MCP)

The gateway can be driven by an AI client — Claude Desktop, Claude Code, Cursor, or anything
that speaks the **Model Context Protocol (MCP)**. `server/mcp_server/` is a small MCP server
that exposes the robot as 14 tools: read status and the floorplan, connect, step and turn,
stop, go to a point, clean rooms, start a full clean, return to the station, send raw RCP, and
wait for motion to settle.

It is a thin translator, not a second robot driver. The robot broker allows one client session
per device, so the gateway keeps owning that session and the MCP server is **another client of
the gateway's HTTP seam** — exactly like the browser, a script or Home Assistant.

> **Verification status.** The bridge was built and first verified against the **simulator**
> (`./start.sh --simulate`). It has since been verified against a real **DEEBOT T90 PRO OMNI**
> (fw 1.103.0) as well, including the gateway's physical-motion tracker that the motion tools
> wait on: status, a measured move, a turn, a return to the dock and the docked final state
> were exercised through the real stdio MCP server. The robot was commanded only for that
> recorded session and returned to its dock. What was and was not exercised is listed under
> [Verification](#verification).

---

## Why a client, not a driver

```text
AI host (Claude Desktop / Code / Cursor / …)
   │  MCP: stdio (JSON-RPC; stdout is protocol, stderr is logs)
   ▼
server/mcp_server/  ── HTTP ──►  server/main.py  ──►  server/hub.py  ──►  robot
   (this milestone)                (the one session owner)
```

The MCP server contains no brand code, no MQTT session and no robot credentials. Each tool is a
small wrapper around one HTTP route — the same routes the UI uses:

- **one robot session stays in the gateway.** The broker pushes exactly one client per device
  id; a second MQTT/TLS session would fight the first one. The MCP server never opens one.
- **one set of safety rules stays in the hub.** The watchdog, pulse spacing, turn holds,
  capability validation and the command log are inside the gateway. The MCP layer does not
  re-implement them; it can only call the seam.
- **the bridge is disposable.** You can restart, upgrade or kill the AI client without
  disturbing the robot session or the browser. The gateway notices nothing.
- **the seam is already the extension point.** Every route the UI has is available to an agent
  for free; adding a route to the gateway makes it available to the AI host.

The gap that had to be filled for this milestone was one route: `POST /api/charge` (return to
station). It existed only as a WebSocket message and is now an HTTP route too.

### What it is not

- not a second robot driver and not a way to run the gateway without starting it;
- not authenticated — the HTTP seam trusts anyone who can reach `127.0.0.1:8766`, and the MCP
  `--http` transport has no authentication either. Keep both bound to loopback;
- not a replacement for the UI. The two can be connected at the same time; see
  [What is not protected](#what-is-not-protected).

---

## Setup

### 1. Start the gateway first

The MCP server is a client: it needs the gateway running and connected to the robot.

```bash
./start.sh              # real robot
./start.sh --simulate   # fake robot — no account, nothing moves
```

Wait for `▸ serving on http://127.0.0.1:8766`, then leave it running. The MCP server does not
log in and never reads the robot credentials; only the gateway process does.

If you started the gateway on another port (`./start.sh --port 9000`), point the MCP server at
it with `ROBOT_MCP_GATEWAY_URL` (see [Configuration](#configuration)).

### 2. Check that the bridge can see the gateway

From the repo root, in a second terminal:

```bash
.venv/bin/python -m server.mcp_server --check
```

`--check` makes only read-only GET requests and prints the address, connection state, device
name/model/profile, battery, whether the map is loaded, and a capability summary. Exit code
`0` means the gateway is reachable; `1` means it is not, with an actionable message. It sends
nothing to the robot. (Putting the bridge in front of a robot that is not connected yet is
fine too — it prints `connected: false` and `robot_status` will hint at `robot_connect`.)

### 3. Configure the AI client

The MCP server is a **stdio** server: the AI host launches it as a subprocess and talks
JSON-RPC over its stdin/stdout. (stdout carries protocol only; all logs go to stderr.) The host
needs the absolute path to this repo's Python and to the launcher script.

`--print-config` prints a paste-ready JSON object for you:

```bash
.venv/bin/python -m server.mcp_server --print-config
```

```json
{
  "mcpServers": {
    "ecovacs-robot": {
      "command": "/Users/you/ecovacs-t90-rc/.venv/bin/python",
      "args": [
        "/Users/you/ecovacs-t90-rc/tools/mcp_server.py"
      ],
      "env": {
        "ROBOT_MCP_GATEWAY_URL": "http://127.0.0.1:8766"
      }
    }
  }
}
```

Paste the `mcpServers` object into the client's configuration. For **Claude Desktop**, open
*Settings → Developer → Edit Config* and edit the file it opens (on macOS:
`~/Library/Application Support/Claude/claude_desktop_config.json`), then restart Claude
Desktop. A minimal hand-written entry is the same shape:

```json
{
  "mcpServers": {
    "ecovacs-robot": {
      "command": "/absolute/path/to/ecovacs-t90-rc/.venv/bin/python",
      "args": ["/absolute/path/to/ecovacs-t90-rc/tools/mcp_server.py"],
      "env": {"ROBOT_MCP_GATEWAY_URL": "http://127.0.0.1:8766"}
    }
  }
}
```

**Claude Code** has a CLI for the same thing:

```bash
claude mcp add ecovacs-robot -- /absolute/path/to/ecovacs-t90-rc/.venv/bin/python /absolute/path/to/ecovacs-t90-rc/tools/mcp_server.py
```

Add environment variables with `-e` when your gateway is elsewhere or you want a dry-run
session (the `-e` flags go after the server name and before the `--`):

```bash
claude mcp add ecovacs-robot -e ROBOT_MCP_GATEWAY_URL=http://127.0.0.1:9000 -- /absolute/path/to/ecovacs-t90-rc/.venv/bin/python /absolute/path/to/ecovacs-t90-rc/tools/mcp_server.py
```

`--print-config` always prints the absolute interpreter and launcher paths, so copy its
output rather than hand-editing the paths above. Any other stdio MCP client takes the same
`command` + `args` + `env` triple.

For the other hosts — **OpenAI Codex CLI, OpenCode, Cursor, VS Code (GitHub Copilot Chat),
Gemini CLI** — and for a helper that prints/installs/removes these configs and verifies the
handshake, see [`docs/mcp-clients.md`](mcp-clients.md):

```bash
.venv/bin/python tools/mcp_clients.py status                  # gateway + installed clients
.venv/bin/python tools/mcp_clients.py install codex --apply   # or :cursor, :opencode, ...
.venv/bin/python tools/mcp_clients.py verify                  # real stdio handshake, 14 tools
```

### 4. First call

Ask the agent for state first:

> Use `robot_status` and tell me the battery, the robot state, and whether it is docked.

You should get a JSON payload containing `connected`, `simulated`, `battery`, `state`,
`position`, `at_station` and `capabilities` (see [Tools](#tools)). On a real robot, connect
happens when the gateway starts (or with `robot_connect`); nothing moves for a status or map
read.

Then, before handing the agent the motion tools, consider one dry-run session:

```bash
ROBOT_MCP_DRY_RUN=1 .venv/bin/python -m server.mcp_server   # or set it in the client env
```

In dry-run every command tool returns what it *would* send (`would_send`, `sent: false`) and
sends nothing. `robot_stop` is the exception: it always reaches the gateway.

### Optional: streamable-HTTP transport

Some clients prefer a URL over a subprocess. `--http` runs the same tools with the SDK's
streamable-HTTP transport:

```bash
.venv/bin/python -m server.mcp_server --http
```

It binds `127.0.0.1:8767` by default and serves the MCP endpoint at
`http://127.0.0.1:8767/mcp` (`--host` / `--port` change that). Point a URL-speaking client at
it — e.g. `claude mcp add --transport http ecovacs-robot http://127.0.0.1:8767/mcp`. Do not
bind `0.0.0.0`: the endpoint has no authentication and anyone who can reach it can drive.

### Command-line flags

`python -m server.mcp_server --help` lists them; the useful ones are `--check`,
`--print-config`, `--http`, `--host`/`--port` (with `--http`), and two one-off overrides for a
normal run: `--gateway-url URL` (same as `ROBOT_MCP_GATEWAY_URL`) and `--dry-run` (same as
`ROBOT_MCP_DRY_RUN=1`). `tools/mcp_server.py` is the same program launched from a foreign
working directory; use it in client configs.

---

## Tools

All fourteen tools have argument defaults where it makes sense, so most are callable bare;
`robot_goto` needs `x`/`y`, `robot_clean_rooms` needs room ids and `robot_raw` needs an RCP
name. Every command is capability-gated in the tool before the HTTP call, so a robot is never
asked to do something its declared capabilities do not include.

| Tool | Arguments (default) | HTTP request | Side effect | Returns |
|---|---|---|---|---|
| `robot_status` | — | `GET /api/state` | **none** (read) | on success: `connected, gateway{url,reachable}, simulated, device{name,model,class,profile,…}, battery, state, activity, driving, motion, work_mode, position{x,y,a,units}, station, at_station, distance_to_station_mm, map{loaded,mid,name,angle_deg,bounds,rooms}, rooms[], error, limits, capabilities, stats{area_m2,time_s}, availability, recent_activity[last 5], last_command, hint`. `motion` is the gateway's physical-motion tracker: `null` when idle, else `{active, kind, elapsed_s, quiet_s, distance_mm, heading_change_deg, settled, timeout, …}`. If the robot session is not open: `connected:false, gateway, hint` and no capability data. |
| `robot_map` | `refresh=false`, `include_geometry=false` | `GET /api/map[?refresh=1]` | **none** (read) | when loaded: `loaded, map_id, name, angle_deg, units, bounds{…}, rooms[{id,name,center_x_mm,center_y_mm}], room_count, robot{x,y,a}, station, hint` (plus `geometry{outline,rooms}` when asked). Not loaded/not connected: `loaded:false` plus `error` and `hint` — not a tool error. |
| `robot_connect` | — | `POST /api/connect` | opens the robot session; **read-only on the robot** | `ok, connected, device{…}, simulated, note` |
| `robot_move` | `direction="forward"` (`forward`/`backward`), `pulses=1` (1–10) | `POST /api/drive/{act}?pulses=N` | **moves the robot** — one pulse ≈ 1 m forward / ≈ 0.4 m backward on a T90 (≈ 1.6 m measured on a later run); waits for the hop to finish and the pose to settle | `ok, direction, pulses, sent{method,path,body}, position, moved{dx,dy,distance_mm,heading_change_deg}, settled, waited_s, motion, error, note` — `moved.distance_mm: 0` plus a note/error means the command may never have reached the robot (the bridge does not re-send a move by itself) |
| `robot_turn` | `direction="left"` (`left`/`right`), `degrees=45` (1–360) | `POST /api/turn` | **rotates the robot**; a bare turn is a timed hold interrupted by `stop` (~51.4 °/s on a T90) | `ok, direction, degrees, sent{…}, heading_before, heading_after, turned_deg, settled, waited_s, motion, note` |
| `robot_stop` | — | `POST /api/stop` | **stops motion and any clean/return**; always sent, never dry-run-suppressed, never capability-gated | `ok, stopped, driving, state, note` |
| `robot_goto` | `x` (int, mm), `y` (int, mm) — required | `POST /api/goto` | **drives to the point and cleans there** (spot clean, map frame) | `ok, target{x,y}, position, state, sent{…}, note` |
| `robot_clean_rooms` | `rooms` (list of ids, required), `count=1` (1..`room_count_max`) | `POST /api/rooms` | **starts a room clean** with the robot's current work mode | `ok, rooms, count, work_mode, state, sent{…}, note` |
| `robot_set_work_mode` | `mode="vacuum"` (`vacuum`, `mop`, `vacuumAndMop`, `mopAfterVacuum`) | `POST /api/mode` | changes the mode used by **later** cleans; sends no motion itself | `ok, mode, work_mode_before, work_mode, sent{…}, note` |
| `robot_start_clean` | — | `POST /api/clean` | **starts a full automatic clean** | `ok, state, position, sent{…}, note` |
| `robot_return_to_station` | — | `POST /api/charge` | **sends the robot back to its dock**; interrupts a manual sequence first | `ok, at_station_before, position, sent{…}, note` |
| `robot_raw` | `rcp` (string, required), `body` (any, `null`) | `POST /api/raw` | **anything the app can send**, including motion; requires the `raw_commands` capability | `ok, rcp, reply, sent{…}, note` |
| `robot_settle` | `timeout_s=15` (0.1–120) | `GET /api/state` polled | **none** (read) | `settled, waited_s, driving, motion, position, start_position, delta_mm, heading_change_deg, note` |
| `robot_wait_for_idle` | `timeout_s=60` (0.1–600) | `GET /api/state` polled | **none** (read) | `idle, waited_s, state, activity, battery, driving, motion, position` (plus `timeout`/`note` when it times out) |

Which tools can move the robot: `robot_move`, `robot_turn`, `robot_goto`, `robot_clean_rooms`,
`robot_start_clean`, `robot_return_to_station`, and `robot_raw` for any RCP you pass. The rest —
`robot_status`, `robot_map`, `robot_connect`, `robot_settle`, `robot_wait_for_idle` — send no
motion; `robot_set_work_mode` only changes the mode a later clean will use. `robot_connect`
opens the session with the same read-only query set the gateway uses at startup.

On `--simulate`, movement is observable but turning is not: `SimulatedLink` deliberately does
not model the T90 `turnLeft`/`turnRight` acts (see its module docstring), so the fake pose's
heading does not change even though the turn and its stop go out. The real turning numbers
below come from the README's hardware measurements, not from the simulator.

### Reading the results

- `robot_status` on a booted but unconnected gateway is **not an error**: it returns
  `connected: false` and a `hint` to call `robot_connect`. There are no capabilities to gate on
  until the robot is connected.
- `robot_map` when no floorplan is loaded is also not an error: `loaded: false` plus the
  gateway's `error`/`hint`. Map geometry (possibly thousands of points) is only included when
  `include_geometry=true`.
- `robot_settle` and `robot_wait_for_idle` never raise on timeout; they return
  `settled: false` / `idle: false` with what they saw. `robot_settle` waits for the pose to be
  unchanged across two polls (at least 0.5 s of quiet), `driving: null` *and* the gateway's
  `motion.active` to be false, and caps its wait at 120 s; `robot_wait_for_idle` caps at
  600 s. "Idle" means the state is not `cleaning` or `returning`, no manual sequence is
  running and no physical motion is still being tracked — a `paused` robot is reported, not
  waited on.
- `robot_move` and `robot_turn` wait out the pulse/turn themselves, so the returned
  `position`/`moved`/`heading` are the *measured* result. The measured part is real: the
  gateway tracks the live pose after the command (it polls typed `getPos`/`getWorkState`
  reads until the robot is quiet) because the T90 acknowledges a pulse in ~100 ms and then
  drives for ~5 s pushing nothing. A long pulse that reaches `ROBOT_MCP_SETTLE_TIMEOUT_S`
  returns `settled: false` with the measured delta so far rather than hanging. The bridge
  also keeps a command-side grace derived from the robot's `pulse_gap_ms` (half a gap, at
  least 1.5 s) for the case where it is talking to a gateway that does not track motion.
- `robot_move` reports `moved.distance_mm` from the gateway's pose tracker. **Zero is data,
  not success**: if the pose did not change, the robot may be docked/blocked or the command
  never reached it (a dropped cloud relay used to look like a code-less success). `moved`/`note`
  then say so and `error` carries the gateway error; the bridge deliberately never auto-retries
  a move. Verify with `robot_status` and retry as a deliberate decision.
- Command payloads include a `sent` object (`method`, `path`, `body`) — the request that
  actually went out, after validation. In dry-run the same information is in `would_send`, and
  `sent` is `false`.
- Measured T90 facts the docstrings repeat: one `forward` pulse covers **≈974 mm** in the
  first measurement and **≈1561 mm** on a later run on the same floor (floor/firmware/battery
  dependent), one `backward` pulse **≈412 mm**, a bare turn runs **≈200°**, and the measured
  turn rate is `limits.turn_rate_deg_s` (51.4 °/s). A 45° turn is therefore a short hold, not
  an angle field the firmware accepts. Always read the `moved`/`turned_deg` the tool measured
  instead of assuming a distance.
- Tool failures are MCP tool errors with the gateway's own message (`is_error: true` from the
  client): the HTTP 400 detail for a capability violation, the HTTP 502 detail for a link
  failure. They are readable by the agent and are not stack traces.

---

## Safety

The robot drives. The design below keeps the consequences of that at the same level as the UI,
not worse.

### What is guaranteed

- **No motion on startup, on connect, or as a side effect of a read.** Building the server,
  MCP initialization and listing tools make **no HTTP request at all**. The read tools
  (`robot_status`, `robot_map`, `robot_settle`, `robot_wait_for_idle`) only send GETs.
  `robot_connect` sends only the gateway's read-only startup queries.
- **Capability gating happens before the HTTP call.** If the robot does not declare a drive
  act, turn style, clean type, work mode, station or raw commands, the tool fails immediately
  and the robot is never asked. A gateway 400/502 detail is passed through to the agent as a
  tool error.
- **Dry run is a real gate, not a log line.** With `ROBOT_MCP_DRY_RUN=1`, every command tool
  returns `{"dry_run": true, "sent": false, "would_send": {...}, "note": ...}` — where
  `would_send` names the exact HTTP path and JSON body — and sends **no** command request. In
  that mode every other tool issues only GET requests; `robot_stop` still sends its
  `POST /api/stop` (the escape hatch is not gated, in dry-run or otherwise).
- **`robot_stop` is the escape hatch.** It is never dry-run-suppressed, never capability-gated
  and never returns success without the `POST /api/stop` having succeeded. If the gateway is
  unreachable, the tool error says the robot **may still be moving**.
- **One command at a time, by the bridge itself.** An MCP host may issue tool calls
  concurrently (a model can ask for two moves in one turn), and the SDK runs each synchronous
  tool on a worker thread from a pool. The command tools (`robot_connect`, `robot_move`,
  `robot_turn`, `robot_goto`, `robot_clean_rooms`, `robot_set_work_mode`, `robot_start_clean`,
  `robot_return_to_station`, `robot_raw`) take an internal `threading.Lock` and hold it across
  the whole call — including the motion settle wait — so two commands can never overlap.
  `robot_stop` is deliberately **outside** the lock, so a panic stop does not queue behind a
  15 s wait. The hub's single-writer dispatch and watchdog remain the server-side backstop.
  This was verified end-to-end: two concurrent `robot_move` calls produced two wire commands
  4.1 s apart (each call held until its pulse settled), and `robot_stop` reached the gateway in
  0.2 s while the first move tool was still waiting.
- **The hub's watchdog still applies.** The gateway stops a robot that is marked as manually
  driving when input goes quiet for `ROBOT_WATCHDOG_MS` (default 1.5 s) and no bounded
  sequence owns the motion. A pulse train and a held turn are bounded sequences that end with
  their own stop (a `robot_turn` of 90/180 degrees holds longer than the default watchdog and
  completes: the hold is hub work, not client input). An MCP tool that dies mid-sequence does
  not disable the watchdog.
- **Physical motion is tracked, not assumed.** The gateway publishes `state.motion` and keeps
  it `active` until the live pose has been quiet long enough: after a manual move/turn or a
  return it polls typed `getPos`/`getWorkState` reads, because the T90 acknowledges the RCP in
  ~100 ms and then drives for seconds pushing nothing. `robot_move`/`robot_turn`/`robot_settle`
  will not report `settled: true` while that tracker says the robot is still moving, so a
  second command cannot race a hop the robot is still driving. A tracker whose live read keeps
  failing never claims "quiet" — it ends at its timeout with `settled: false`.
- **The gateway stays the single writer.** No tool opens a second session or bypasses the hub;
  every effect appears in the gateway's command log (`state.log`) and in the UI.

### What is not protected

These are the limits of this design, stated plainly:

- **The drive lease is a browser concept.** The UI's read-only tab and its "take control"
  lease gate the *WebSocket* commands. The MCP server calls HTTP routes, which do not check
  the lease. A human in the UI and the agent can both drive; there is no arbitration between
  them — the last accepted command wins at the robot. If two drivers might be active, use
  `robot_stop`, not a sequence of moves.
- **A started clean or return is autonomous.** `robot_start_clean`, `robot_clean_rooms`,
  `robot_goto` and `robot_return_to_station` return when the robot *accepted* the command, not
  when it finishes. A return *is* tracked after the ack (`state.motion` keeps it honest, and
  `robot_wait_for_idle` waits it out), but the tool itself does not block for the dock. Killing
  the MCP server, the AI client or the gateway does not cancel a clean the robot already
  accepted; only `robot_stop` (or the app) does. The gateway's shutdown sends a stop only for
  manual motion that is still running.
- **A client-side timeout is not a cancellation.** If the AI host gives up waiting, the HTTP
  request may already have reached the gateway and the robot. Ask for `robot_stop` if in
  doubt; `robot_settle` afterwards tells you whether the pose is still changing.
- **No authentication.** The gateway HTTP API is unauthenticated loopback, and the optional
  `--http` MCP transport adds none. Binding either to a non-loopback address hands control of
  the robot to the network.
- **The command log is the only audit trail**, and it lives in the gateway process. Dry run
  checks capabilities, not the robot's current state: a dry-run `would_send` can still be a
  command the firmware would reject (e.g. a point clean while docked).
- **Motion truth is only as good as the live read.** If `getPos` keeps failing, the gateway's
  tracker reports `settled: false`/`timeout: true` rather than guessing, and `robot_wait_for_idle`
  is only as truthful as the cached state; `robot_settle` likewise returns `settled: false` when
  no pose is available. A pause longer than the hub's 2.5 s quiet window inside a hop could in
  principle be read as the end of the motion — the move tools then wait on the next command, so
  prefer `robot_settle` if a hop looks interrupted.
- **The agent is an unattended driver.** Any content the model reads — web pages, e-mail,
  documents — can in principle tell it to call a motion tool, and it has the same access a
  browser tab does. Enable the motion tools only when you are prepared for that, and prefer
  `ROBOT_MCP_DRY_RUN=1` plus a narrow set of instructions for the first sessions.

---

## Configuration

The MCP server keeps only `ROBOT_MCP_*` and `LOG_LEVEL`; the robot credentials in the same
`.env` are discarded while loading and are never used or forwarded. It loads `.env` (via the
repo's own reader, cwd first then the repo root) only so these settings can live in the same
file as everything else; real environment variables win. Nothing from `.env` is printed.

| Variable | Default | Meaning |
|---|---|---|
| `ROBOT_MCP_GATEWAY_URL` | `http://127.0.0.1:8766` | The running gateway's HTTP seam. Must match the gateway's `--host`/`--port`; a trailing `/` is stripped. |
| `ROBOT_MCP_DRY_RUN` | off | `1`/`true`/`yes`/`on` makes every command tool return `would_send` and send nothing. `robot_stop` still sends. |
| `ROBOT_MCP_HTTP_TIMEOUT_S` | `10` | Per-request timeout for gateway calls, in seconds. |
| `ROBOT_MCP_SETTLE_TIMEOUT_S` | `15` | How long `robot_move`/`robot_turn` wait for the pose to settle before reporting `settled: false`. |
| `ROBOT_MCP_POLL_INTERVAL_MS` | `250` | State poll interval for `robot_settle` and `robot_wait_for_idle`, in milliseconds. |
| `LOG_LEVEL` | `INFO` | Log level; logs go to stderr, never stdout (stdout is the stdio protocol). |

Gateway-side settings that affect what the agent sees (set them for `./start.sh`, not for the
MCP server): `ROBOT_SIMULATE=1` (fake robot — reported as `simulated: true` in `robot_status`),
`ROBOT_WATCHDOG_MS` (manual-motion dead-man timeout), `ROBOT_PROFILE`/`ROBOT_DEVICE`, and the
Ecovacs credentials. See [`.env.example`](../.env.example) and the
[README](../README.md#setup).

---

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `--check` prints `cannot reach the robot gateway at …` and exits 1 | nothing is listening on the configured URL. Start the gateway with `./start.sh` and leave it running; if it uses `--port`, set `ROBOT_MCP_GATEWAY_URL` to match. |
| `robot_status` returns `connected: false` and a `hint` | the gateway is up but its robot session is not. Call `robot_connect` (or check the UI banner / cached login with `./start.sh --login`). |
| A command fails with `this robot does not support …` / `is not supported by this robot` | capability gate: the robot's `capabilities` do not include that act/mode/clean type. Read `robot_status.capabilities` (or `GET /api/brands`) and use a supported one; a borrowed/unverified profile may declare less. |
| A command fails with `the gateway refused …: …` | the hub rejected it (HTTP 400) or the link failed (HTTP 502); the message carries the gateway's detail. The robot was not asked for an unsupported command. |
| `robot_move` returns `sent: false` / `would_send` | `ROBOT_MCP_DRY_RUN=1` is on. That is the point: unset it (or restart the client) to send for real. |
| `robot_turn` reports `turned_deg: 0` on `--simulate` | expected: `SimulatedLink` deliberately does not model the T90 turn acts, so the fake pose does not rotate. The turn and its stop are still sent; use the real robot or the UI to judge turning. |
| A tool call appears to hang for seconds | long operations wait: `robot_move`/`robot_turn` wait for the pulse/hold to settle, `robot_wait_for_idle` waits up to its timeout. This is not a deadlock; the HTTP requests themselves time out at `ROBOT_MCP_HTTP_TIMEOUT_S`. |
| `robot_map` returns `loaded: false` | the gateway has no floorplan (the robot has not mapped, or the map load failed; the `error`/`hint` says which). A point clean needs a map; a room clean needs room ids from the map. |
| `robot_stop` fails with `gateway unreachable` | stop did **not** reach the gateway: the robot may still be moving. Start the gateway and call `robot_stop` again, or use the UI's panic button / `tools/probe.py stop --yes`. |
| The AI client shows no tools / server failed to start | run `--check` first; then check the client config uses the absolute `.venv/bin/python` and `tools/mcp_server.py` paths. A JSON typo or a relative path are the common causes. Protocol logs go to stderr, so look there, not at stdout. |

---

## Verification

The bridge was first verified against the simulator (no credentials, no robot); it has since
been verified on the real robot as well. What was run, with the real results:

### Simulator milestone

The simulator milestone commanded no real robot, used no credentials and did not modify
`.env`.

<!-- VERIFY-START -->
**Environment.** macOS, Python 3.14, gateway in simulation (`SimulatedLink`) on
`127.0.0.1:8794` — a spare port, not the default 8766. It was started with
`ECOVACS_SIMULATE=1 ECOVACS_AUTOCONNECT=1 ROBOT_MAP_CACHE_DIR=.tmp/maps-docs-ux .venv/bin/python
-m uvicorn server.main:app --host 127.0.0.1 --port 8794`. The simulator needs no account, so no
credentials were used, and `.env` was not modified.

| What | How | Result |
|---|---|---|
| readable gateway summary | `python -m server.mcp_server --check` against `:8794` | exit 0; printed the URL, `tools: 14`, `dry_run: False`, `connected: yes (simulated)`, device `DEEBOT T90 PRO OMNI (simulated) · Ecovacs T90 (measured) · ecovacs-ngiot-v2`, battery 88%, `idle`, pose, `map: loaded True · rooms 2`, the drive-act and clean-type lists |
| actionable failure | same command with `ROBOT_MCP_GATEWAY_URL=http://127.0.0.1:8799` (nothing there) | exit 1; stderr `cannot reach the robot gateway at http://127.0.0.1:8799/api/state ([Errno 61] Connection refused). Start it with ./start.sh in the repository checkout …` |
| gateway up, no robot session | a second simulated gateway without autoconnect on `:8798` | exit 0; `connected: no` plus the "call robot_connect" hint |
| paste-ready client config | `--print-config` | valid JSON; absolute `.venv/bin/python` + `tools/mcp_server.py` and the `ROBOT_MCP_GATEWAY_URL` env entry; with `ROBOT_MCP_DRY_RUN=1` the env also carries `"ROBOT_MCP_DRY_RUN": "1"`. The same command/args/env triple was then run through the SDK client from a foreign cwd and worked |
| stdio MCP handshake | the SDK's `Client` with `StdioServerParameters` against the real server | 14 tools, the documented names, non-empty descriptions, the documented parameter defaults (`direction="forward"`, `pulses=1`, `degrees=45.0`, `count=1`, `timeout_s` 15/60); `initialize` + `list_tools` made **zero** gateway HTTP requests (state and command log identical before/after) |
| the tools | one or more `call_tool` per tool against the simulator, 36 assertions | all passed — see the list below |
| command serialisation | two concurrent `robot_move` calls, then a `robot_stop` while a move tool was waiting, through the SDK client | two forward commands reached the wire **4.1 s apart** (both calls together took 8.2 s: each held the lock through its pulse + settle); `robot_stop` returned in **0.19 s** and its `move stop` entry landed before the first move tool finished — the escape hatch bypasses the lock. In a dry-run server, two concurrent command calls added no wire entries and `robot_stop` added exactly one |
| MCP end-to-end smoke test | `.venv/bin/python tests/mcp_smoke_test.py http://127.0.0.1:8794` | **all 68 checks passed**: starts the real stdio server, lists exactly the 14 tools without touching the robot, runs every tool through the simulated gateway (move changes the pose, turn sends the turn act, rooms/go-to/clean/return/raw work), checks the dry-run server (`robot_move` previews and changes nothing, `robot_stop` still reaches the gateway), checks `--check` exit 0 and 1 and `--print-config`, and leaves the gateway idle |
| existing end-to-end suite (regression) | `.venv/bin/python tests/smoke_test.py http://127.0.0.1:8794` from a freshly started simulator | **all 81 checks passed** — the gateway is unchanged apart from the added route |
| unit suite | `.venv/bin/python -m unittest discover -s tests -p "test_*.py"` | `Ran 457 tests … OK`, including the hermetic MCP tests in `tests/test_mcp_server.py` (dry-run, capability gating before HTTP, quiet startup, `robot_stop` always sent, command serialisation, 400/502 mapping, `POST /api/charge`, in-process protocol round trips) |
| dry-run server | a second server with `ROBOT_MCP_DRY_RUN=1` | `robot_move` returned `dry_run: true, sent: false, would_send: {method: "POST", path: "/api/drive/forward?pulses=1", body: null}`, position unchanged; `robot_stop` still reached the gateway (command log grew) |
| disconnected flow | `robot_status` → command tool → `robot_connect` on `:8798` | `connected:false` + hint; the command tool returned `is_error` with "the robot is not connected … Call robot_connect first"; after `robot_connect`, status said `connected: true` and the map was loaded |
| launcher from a foreign cwd | SDK client ran `.venv/bin/python /<abs>/tools/mcp_server.py` with cwd `/tmp` | 14 tools, `robot_status` connected |
| streamable HTTP | `--http --port 8795` + SDK `Client("http://127.0.0.1:8795/mcp")` | 14 tools, `robot_status` connected |
| Claude Code config | `claude mcp add …` against an isolated `HOME` | added as a stdio server with `ROBOT_MCP_GATEWAY_URL`; `claude mcp get` reported the right command/args/env and `claude mcp list`'s health check said `✔ Connected`; the `--transport http … http://127.0.0.1:8795/mcp` form likewise. Removed afterwards; the real Claude config was not touched |

**What the tool run actually showed** (simulator, not a real robot):

- `robot_move forward` (1 pulse): `settled: true`, measured `moved.distance_mm` **878** — the
  simulator's own modelled pulse, not the 974 mm measured on the real T90.
- `robot_map`: `loaded: true`, map id `1000000001`, 2 rooms (ids 1 and 2); with
  `include_geometry=true` the outline/room polygons were returned.
- `robot_turn right 45`: accepted and logged as `move turnRight` … hold … `move stop`, but
  `turned_deg` was 0.0 — the simulator deliberately does not rotate for the T90 turn acts
  (see above). Turn accuracy is therefore **not** verified by this milestone.
- `robot_goto x=1500 y=2500`: the simulated robot jumped to the point (a `mapPoint` clean);
  `robot_clean_rooms [1, 2]` sent exactly `{"rooms": [1, 2], "count": 1}` and the gateway
  state became `cleaning`; `robot_set_work_mode mop` reported `work_mode_before: vacuum`;
  `robot_start_clean` was accepted; `robot_wait_for_idle timeout_s=2` correctly returned
  `idle: false` while the clean was running; `robot_return_to_station` was accepted;
  `robot_raw getPos ["deebotPos"]` returned a reply; `robot_settle` returned `settled: true`.
- Bad arguments were refused as tool errors before any HTTP command: `robot_move direction="up"`,
  `robot_turn degrees=0`, `robot_clean_rooms rooms=[]`, `robot_set_work_mode mode="polish"`.
- Two read tools (`robot_status`, `robot_settle`) after all the motion sent no command: the
  gateway command log did not grow.
<!-- VERIFY-END -->

### Real robot (DEEBOT T90 PRO OMNI, fw 1.103.0)

2026-11-02/03, the real gateway on the default `127.0.0.1:8766` (`./start.sh`), robot docked at
100%. The run drove the robot only for the duration of the test and finished with it docked.
`.tmp/live_mcp_demo.py` launched the real stdio MCP server (the exact `--print-config`
wiring: `tools/mcp_server.py`, `ROBOT_MCP_GATEWAY_URL`) and called the tools; the gateway's
`GET /api/state` was polled read-only around the calls.

| Call | Result |
|---|---|
| `robot_status` before | connected, real (`simulated: false`), `docked`, battery 100%, pose at the station, `motion: null`, `at_station: true` |
| `robot_move forward 1` | `settled: true` after **8.5 s** in one run and **17.6 s** in a later one (the hop itself lasted longer); measured `moved.distance_mm` **1553** / **1543**; `motion.settled: true`. The tracker saw the pose start changing ~3.5 s after the ack (the robot is undocking) and kept refreshing typed `getPos`/`getWorkState` until it was quiet (2.9 s of quiet at the end of the longer run). |
| `robot_status` after the move | pose `(-1465, 130, -177)`, `at_station: false`, `state: idle` (reconciled from the live pose), `driving: null`, `motion.active: false` — the pre-fix gateway reported the pre-move pose, `docked` and `at_station: true` here |
| `robot_turn left 30` | `settled: true` in 4.3 s / 5.5 s; measured `turned_deg: 42.0` / `33.0` across the two runs (a timed hold is approximate; the pre-fix gateway reported no heading change at all) |
| `robot_return_to_station` | accepted; in one run the first `charge`/`go` was ignored by the robot (code `0`, no movement) and the tracker re-sent it once after 12 s (`motion.retried: true`, two `charge` entries in the wire log); the other run returned on the first charge |
| `robot_wait_for_idle timeout_s=150` | `idle: true` after **16.1 s** / **19.9 s**; `state: docked`, `at_station: true`, `motion.active: false`, `motion.moved: ~1542–1556 mm` |
| `robot_status` final | `docked`, `at_station: true`, `distance_to_station_mm: 0`, battery 100% |
| unit suite after the change | `Ran 483 tests … OK`, including 13 hermetic motion-tracker tests (`tests/test_hub_motion.py`), the `CloudLink` transport-failure tests and the tracked-motion MCP tests |
| MCP end-to-end smoke (simulator regression) | `tests/mcp_smoke_test.py` — **all 68 checks passed** |
| gateway UI end-to-end smoke (simulator regression) | `tests/smoke_test.py` — **all 81 checks passed** |

Not exercised on the real robot in this run: cleaning (`robot_goto`, `robot_clean_rooms`,
`robot_start_clean`), work-mode changes, raw write RCPs, multi-pulse trains, `robot_stop` during
a real motion. Turn accuracy is approximate by design (a timed hold interrupted by `stop`, not
an angle-bearing command); 30° requested → 42° measured here.

### Reproducing it

```bash
# 1. the fake gateway (a spare port; the smoke test refuses a real robot)
ECOVACS_SIMULATE=1 ECOVACS_AUTOCONNECT=1 ROBOT_MAP_CACHE_DIR=.tmp/maps \
  .venv/bin/python -m uvicorn server.main:app --host 127.0.0.1 --port 8790

# 2. the bridge says hello (read-only)
ROBOT_MCP_GATEWAY_URL=http://127.0.0.1:8790 .venv/bin/python -m server.mcp_server --check

# 3. end-to-end over stdio against the simulated gateway
.venv/bin/python tests/mcp_smoke_test.py http://127.0.0.1:8790

# 4. the normal suite (hermetic; fake gateway, no network)
.venv/bin/python -m unittest discover -s tests -p "test_*.py"
```

The MCP smoke test refuses unless `GET /api/state` reports `simulated: true`, exactly like
`tests/smoke_test.py`, so it cannot command the real robot by accident.

### What was not verified

- a real robot (by design; see above — the first real session should start with
  `ROBOT_MCP_DRY_RUN=1` and one read-only `robot_status`);
- the Claude Desktop GUI and other third-party clients. The config formats were checked with
  `claude mcp add`/`claude mcp list` (Claude Code CLI, isolated config) and the SDK's own
  client, not by clicking through each app. The follow-up client-wiring milestone verified
  Claude Code, Codex CLI and OpenCode end-to-end in isolated homes and checked the remaining
  config formats against the vendors' docs — see
  [`docs/mcp-clients.md#verification-record`](mcp-clients.md#8-verification-record);
- the streamable-HTTP transport against a non-local client;
- turning accuracy — the simulator does not model the T90 turn acts, so `robot_turn` was
  verified to send the command and report, not to rotate the robot;
- the T90 cloud path — the gateway and MCP server were exercised with `SimulatedLink`, which
  runs the same driver/translation code with a fake link.
