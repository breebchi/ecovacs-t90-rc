# Robot MCP interface

The MCP process uses the gateway's typed application contracts over HTTP. It never opens a vendor session. HTTP, WebSocket and MCP share the gateway's capability, freshness, ownership, validation and action rules.

Start the gateway separately, then launch MCP:

```sh
./start.sh --simulate
.venv/bin/python tools/mcp_server.py
```

Standard output belongs to the MCP protocol. Logs go to standard error. `--http --port 8767` serves the same tools at `http://127.0.0.1:8767/mcp`. Neither initialization nor tool listing contacts the gateway. `--check` performs a read-only observation; `--print-config` prints a client configuration.

## Tools

| Tools | Effect |
|---|---|
| `robot_describe`, `robot_status`, `robot_map` | Read description, observation/freshness and map. Map geometry is optional. |
| `robot_connect`, `robot_disconnect` | Explicit session lifecycle through the service. Startup reads state without movement. |
| `robot_take_control`, `robot_release_control`, `robot_heartbeat` | Common ownership and manual-drive renewal. Recovery requires operator review. |
| `robot_move`, `robot_turn` | Submit model-specific movement/rotation. |
| `robot_clean_at_point`, `robot_navigate_to` | Distinct cleaning and navigation effects in the observed millimetre frame; unsupported effects are rejected by the service. |
| `robot_clean_rooms` | Clean opaque string room IDs from the map. |
| `robot_set_work_mode`, `robot_start_clean`, `robot_return_to_station` | Submit work mode, automatic cleaning or return. |
| `robot_raw` | Development command through common policy; disabled by default. |
| `robot_action_status`, `robot_wait_action` | Read an action or wait up to 30 seconds for a state change. |
| `robot_cancel_action`, `robot_stop` | Request interruption and return stop evidence. |

Action tools observe current instance, connection generation and map revision, construct one shared request with a unique request ID, and return the admitted action ID immediately. Acceptance and acknowledgement are separate from observed physical completion. Inspect the action's state and evidence; an unfinished bounded wait retains the same ID. Never automatically resubmit after an ambiguous HTTP timeout. Deduplication is bounded and does not survive a gateway restart.

`robot_goto`, `robot_settle` and `robot_wait_for_idle` were removed. There is no MCP-local settling or capability algorithm. Stop remains available to observers and is always real, including dry-run; its declared model effect may include return movement. It never implicitly connects and does not promise an instantaneous physical halt.

## Configuration

The bridge reads process environment only; it does not read `.env` or account files.

| Variable | Default |
|---|---|
| `ROBOT_MCP_GATEWAY_URL` | `http://127.0.0.1:8766` |
| `ROBOT_MCP_HTTP_TIMEOUT_S` | `10` |
| `ROBOT_MCP_DRY_RUN` | `0` |

Dry-run action tools call the common preview service. Lifecycle/control calls remain explicit service operations; stop is always real. Old settle timeout/poll settings are removed. Caller labels provide attribution, not authentication. Keep the gateway and MCP listeners on a trusted local interface.

## Verification

```sh
.venv/bin/python -m unittest tests.test_mcp_server tests.test_mcp_clients
.venv/bin/python tests/mcp_smoke_test.py
```

The smoke test launches its own ephemeral simulator gateway and SDK stdio clients with isolated configuration/cache paths. It accepts no existing gateway URL. It checks quiet startup/listing, action identity across bounded waits, common previews and real stop. Simulator and recording-fake tests do not establish hardware behavior.

See [client configuration](mcp-clients.md).
