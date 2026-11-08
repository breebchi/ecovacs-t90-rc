# Robot vacuum service

Control and observe one robot vacuum through a browser, HTTP, WebSocket or MCP. The application owns one physical session; agents use a thin remote client. Models and brands declare capabilities through `BrandPlugin`, `ModelCatalog` and `RobotDriver`.

## Run the simulator

Requires Python 3.12+ and Node.js for the browser tests.

```sh
./start.sh --simulate --port 8790
```

Open [the local browser UI](http://127.0.0.1:8790). Simulation requires no account and skips the local credential file. The Connect button opens a session; startup reads state and maps without movement. An idle shutdown sends no physical command.

For hardware, copy `.env.example` to `.env`, fill in the Ecovacs account fields, and run `./start.sh --login`. This changes real robot behavior: use bounded, explicitly authorized testing before relying on a model's calibration.

## Attach an agent

Start the application separately, then configure an MCP host to launch:

```sh
ROBOT_MCP_GATEWAY_URL=http://127.0.0.1:8790 .venv/bin/python tools/mcp_server.py
```

See [MCP tools](docs/mcp.md) and [host configuration](docs/mcp-clients.md). Discovery does not connect a robot. Preview uses the application's validation; stop is always a real stop attempt. The MCP process never opens a vendor session.

## Application interface

`GET /api/describe` explains capabilities and policy. `GET /api/observation` returns state, per-reading receipt freshness, instance ID and connection generation. `GET /api/map` returns millimetre geometry with explicit frame and revision. WebSocket `/ws` streams the same observation.

Use `X-Robot-Caller` to attribute HTTP requests. Take control through `POST /api/control/take`; submit typed actions to `POST /api/actions`. Include the observed instance/generation, a unique request ID, and map context for mapped actions. Inspect `/api/actions/{id}` or wait up to 30 seconds at `/api/actions/{id}/wait`. Acknowledgement is separate from physical completion. Unknown outcomes retain the busy condition; do not resend an uncertain physical command.

Stop at `POST /api/stop` bypasses ownership and never implicitly connects. The T90 cleaning stop can return the robot to its station, causing movement. A stop acknowledgement is not proof of interruption.

Loopback is the supported deployment boundary. Caller labels are attribution, not authentication. This unauthenticated control service is unsuitable for remote exposure.

## Model support

| Profile | Protocol | Evidence |
|---|---|---|
| Ecovacs T90 | ngiot v2 | Historical calibration on T90; changed service behavior tested offline and in simulation, hardware revalidation pending |
| Ecovacs legacy | legacy dialect | Unverified; observation-only unless commissioning is explicitly enabled |
| Strict test adapters | test only | Different capability/coordinate/room-ID shapes; no hardware support claim |

Unknown borrowed profiles are observation-only. A forced profile is an operator choice and does not establish hardware support. See [adding a brand or model](docs/adding-a-brand.md).

## Verify without credentials

```sh
.venv/bin/python -m unittest discover -s tests -p 'test_*.py'
node --test tests/viewport.test.js
```

The HTTP/WebSocket suite needs a fresh explicitly simulated application:

```sh
./start.sh --simulate --port 8790
# In another terminal:
.venv/bin/python tests/smoke_test.py http://127.0.0.1:8790
```

Stop that simulator afterward. The MCP suite launches and cleans up its own isolated simulator and accepts no target URL:

```sh
.venv/bin/python tests/mcp_smoke_test.py
```

The HTTP suite refuses non-simulated targets before sending commands; MCP tests own their simulator process. Recording fakes and the demo simulator do not prove physical outcomes. [Architecture](docs/architecture.md) describes state, ownership and action uncertainty. Protocol research in `docs/protocol.md`, `docs/findings.md` and map-format notes is historical evidence, not verification of this revision.

[MIT licensed](LICENSE). Do not publish local credentials, captured account data or private maps; they are ignored by Git.
