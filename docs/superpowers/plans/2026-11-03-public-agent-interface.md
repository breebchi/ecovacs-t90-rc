# Multi-Model Robot Services and Agent Interface Plan

**Status:** Implemented in the local checkout, 4 November 2026. Verification results and limits below; no commit, push or publication.

**Goal:** Expose supported robot vacuums through well-defined application services that people, scripts and agents can use, while adding models and brands without changing transport behavior.

**Architecture:** One application service implementation owns the robot session, capabilities, observations, control policy and actions. HTTP, WebSocket and MCP have distinct endpoints but consume the same service contracts. Brand drivers implement the hardware boundary.

**Stack:** Existing Python, asyncio, FastAPI/Pydantic, official MCP SDK, browser JavaScript, unittest and simulator. Reuse the current brand registry and model catalogue.

## 1. Agreed scope and design rules

- Robot vacuums across models and brands; one physical robot per running application.
- Make a clean break. Replace old contracts, routes, tool names, payloads and configuration conventions wherever the new design needs it. Update all repository callers and tests together. Do not build dual APIs, compatibility wrappers, legacy actors, migration aliases or fallback implementations.
- The application service contract is primary. HTTP routes are transport mappings, not the business interface that other transports must reproduce.
- Endpoints decode shared types, supply caller context, invoke services, and encode shared results/errors. Capability checks, physical validation, ownership, timing, retries and completion rules live in services or drivers.
- Reuse the existing hub as the service implementation where it fits. Extract coherent responsibilities when needed; do not add a second façade that merely delegates every method.
- Keep GitHub work small: a runnable README, the existing brand guide, a small support table, an owner-selected license and one test workflow. No separate release programme.
- Keep the existing one-session boundary. A separately launched MCP process never opens its own vendor session.

The T90 is the first hardware reference. A profile declaration, test adapter or simulator run does not establish that another physical model works.

## 2. Target architecture

```text
Browser / scripts
    |                 |
HTTP endpoints     WebSocket endpoint
    |                 |
    +--------+--------+
             |
       RobotService contract
             |
       RobotHub implementation
       capabilities / observations / actions / control
             |
       RobotDriver contract
             |
       brand + model + native protocol
             |
           robot

Agent host
    |
MCP endpoint
    |
typed remote RobotService client
    |
HTTP / WebSocket endpoints above
```

For the existing separate MCP process, its client implements the relevant RobotService methods by transporting shared requests and results to the application. That client contains serialization and connection/error handling, not another capability policy or motion-completion algorithm. MCP tool handlers consume that typed service interface.

This does not require hosting MCP inside the application. Do not add another hosting mode to complete this plan.

### Service boundaries

| Boundary | Responsibility |
|---|---|
| Shared request/result types | Typed operation arguments, descriptions, observations, action records and application errors; independent of HTTP status codes and MCP result envelopes. |
| RobotService | Discovery, connection lifecycle, observations/subscriptions, maps, control, action submission/status/waits/cancel, previews and stop. |
| RobotHub and extracted service implementations | Actual application behavior: validation, effective capability policy, freshness, ownership, action lifecycle and bounded background work. |
| RobotDriver / brand adapter | Native identity and protocol, telemetry normalization, model calibration, command acknowledgement, read-only refresh and physical stop semantics. |
| Transport endpoints and remote client | Serialization, transport authentication/context where present, error-envelope mapping, subscription cleanup and connection handling. |

Use one import-safe `server/contracts.py` for application request/result models and application error definitions. Pydantic is already installed; its use here must not introduce FastAPI or MCP imports. Keep the low-level `server/robot/` driver contracts stdlib-only.

Define the asynchronous `RobotService` protocol in `server/service.py`. `RobotHub` implements it structurally. Keep action/control execution in the application process; the typed MCP client references only shared contracts and the service protocol.

### Service operations

| Method | Contract |
|---|---|
| `describe` | Return contract revision, application instance, configured brand/profile, policy and declared/effective capabilities. No implicit connection. |
| `connect`, `disconnect` | Explicitly manage the one driver session through common lifecycle/control rules. |
| `observe`, `subscribe` | Return or stream the same observation model from one state source. Subscriptions are read-only and bounded. |
| `get_map` | Return map data with its frame and revision; an explicit refresh is a read, never motion. |
| `take_control`, `release_control`, `heartbeat` | Identify the controller, perform explicit takeover and renew manual-drive ownership. Caller labels provide attribution, not authentication. |
| `preview` | Validate an action against current known capabilities/policy and describe its effect without reserving an action or dispatching commands. |
| `submit`, `get_action`, `wait_action` | Submit exactly one typed operation, inspect its record, or await a state change for a bounded interval. |
| `cancel`, `stop` | Request interruption and expose attempts/confirmation separately. Stop bypasses ordinary ownership and busy admission. |

There is one current contract revision. The revision helps diagnose a mismatched installation; it does not introduce a second supported API or old-version fallback path.

## 3. Model and driver contracts

Reuse `BrandPlugin`, `ModelCatalog`, `RobotDriver`, canonical events and `MapProvider`.

Adding a model with the same protocol should require a model entry, explicit capabilities/calibration and tests. A materially different protocol belongs in a brand-private driver implementation. A new brand adds a package and registration. No model-name branches belong in services, endpoints or MCP tools.

Resolve these existing gaps first:

1. **Exact-angle turns:** pass requested degrees through the driver contract, separately from current heading. A driver that supports exact turns must actually receive the requested angle; held-turn models retain their calibrated timing behavior.
2. **Frames and units:** normalize metric pose, geometry and point commands into an identified millimetre map frame at the brand boundary. Include map ID and revision. Pixel-only maps without a known metric transform cannot enable metric point commands.
3. **Point semantics:** explicitly declare supported point operations, `clean_at_point` and/or `navigate_to`. Map availability alone grants neither. The T90 advertises `clean_at_point`; name its tool accordingly rather than retaining an ambiguous goto wrapper.
4. **Identifiers:** use opaque string room IDs in application and driver contracts. Brand adapters map native IDs at their boundary; update room events, maps, plans, requests, browser callers and fixtures together. Preserve native IDs in vendor diagnostics when useful.
5. **Conservative capabilities:** profiles explicitly declare implemented operations, available observations and calibration. Remove T90-wide defaults from generic contracts. Unknown/borrowed profiles do not silently gain control capabilities.
6. **Acknowledgement:** normalize accepted/rejected/unknown command outcomes at the brand boundary. Vendor numeric codes and wire payloads remain diagnostics, not generic success rules.
7. **Stop:** every motion-capable adapter must provide a usable stop attempt independently of ordinary drive-act availability. Declare whether interrupting cleaning holds position, returns to the station or has another physical effect.

Keep model matching, declared support, runtime availability and hardware verification distinct. A forced profile is an operator selection, not hardware evidence. Use the existing profile metadata and a small support table rather than building an evidence-management subsystem.

Unknown borrowed profiles are observation-only by default. An explicit application setting can allow controlled commissioning of unverified profiles; that rule applies to every transport.

## 4. Observation contract

An observation contains:

- application instance ID, driver connection generation and committed-state sequence;
- connection/device/profile, effective capabilities and control owner;
- activity, battery, pose, station, map reference and current action;
- independent receipt timestamps/source/freshness for readings that update at different rates;
- explicit provenance for inferred mission/room progress.

`generated_at` is snapshot creation time, never telemetry freshness. A successful `refresh_state()` with no new position event must not make a cached pose fresh. Distinguish gateway receipt time from the native measurement time, which may be unavailable through a vendor cloud.

`observe` and `subscribe` use one snapshot builder. A slow subscriber receives the latest complete snapshot rather than an unbounded backlog. Sequence gaps mean intermediate snapshots were skipped. Reconnect sends the current snapshot; an observer attached before driver connection must receive subsequent updates.

Disconnect invalidates freshness. Increment connection generation on driver-session change; sequence is scoped to application instance. Neither a live WebSocket nor an unchanged cached pose proves fresh physical state.

Map-dependent requests carry the frame/revision the caller used. Check it at admission and immediately before dispatch. Map changes invalidate unsent work using the old revision. Every caller, including the browser, must submit this precondition.

## 5. Actions, ownership and outcomes

Use a discriminated `ActionRequest` with typed arguments for move, turn, clean rooms, clean at point, navigate to a point when supported, automatic clean, work mode and return to station.

Example:

```json
{
  "request_id": "unique-client-request",
  "expected_instance_id": "instance-A",
  "expected_connection_generation": 2,
  "operation": "clean_rooms",
  "arguments": {"rooms": ["2", "7"], "count": 1},
  "expected_map_revision": {"mid": "map-A", "revision": 3}
}
```

Service submission validates and admits quickly, returning an action ID. Acceptance by the application does not mean device acknowledgement or physical completion.

Action states are `accepted`, `running`, `stopping`, `succeeded`, `failed`, `canceled` and `unknown`. Store caller/request identity, normalized arguments, instance/connection generation, acknowledgement, timestamps, observed result and terminal reason. `running` means dispatch, not necessarily observed movement.

The same shared error types distinguish malformed input, unsupported operation, forbidden policy, busy/conflict, stale context and unavailable connection. HTTP maps them to status codes, WebSocket to error frames, and MCP to tool errors. Business decisions never depend on those transport encodings.

### Physical outcome rules

- Move and turn report observed displacement/heading separately from observed stillness and requested motion achieved. Calibration determines tolerances; no pose means no invented success.
- Docking needs fresh docking/charging evidence for confirmation. Quietness or estimated proximity remains inferred.
- Cleaning completion requires correlation to the requested run and an appropriate terminal observation when available. Idle state or trace dwell alone cannot prove the requested rooms/count completed.
- Work-mode acceptance and later reported mode are separate evidence levels. A command-only operation can complete on its declared acknowledgement predicate.
- Cancel/stop distinguish local cancellation, native acknowledgement and observed interruption. A request to cancel is not a confirmed stop. T90 stop-and-return is explicit and may cause return movement.
- An uncertain physical outcome retains a busy/unreconciled condition even if its action status is terminal. Release control only after fresh model-appropriate evidence or explicit operator-reviewed recovery; takeover intent alone is insufficient.

### Coordination and bounded work

Keep one physical-action lane and no queue of delayed motion commands. The service owns admission and explicit takeover across every caller. A short lock reserves ownership/generation; do not hold it over network I/O or an action wait.

Fence every pulse, held-turn end command and vendor retry by current action/generation. Old work cannot issue a late stop or retry against its replacement. This includes the existing held-turn-to-drive and return-retry races.

Stop is available to observers and in read-only/preview mode, bypasses stale-context rejection, never implicitly connects, and invalidates pending local work before awaiting native I/O. It may still wait for an in-flight transport operation; no physically instantaneous or hardware-rated stop is promised.

Separate a manual-drive heartbeat/deadman from an autonomous clean. Client loss ends renewable manual control according to the service policy; it does not automatically cancel an autonomous clean. After restart/reconnect, inspect fresh physical state before admitting new work rather than treating an empty action registry as idle.

Keep a maximum of 256 in-memory action records. Retain terminal records for a full 30 minutes; reject new admission under capacity pressure rather than shortening that window. Active/unreconciled records are not evicted. Identical caller/request ID plus normalized payload returns the existing retained action; changed payload conflicts.

Action submissions use the application instance and connection generation observed by the caller. Reject stale values before dispatch; stop remains available independently of that context. Deduplication is bounded by record retention; do not claim restart-safe or robot-level exactly-once execution. After generation change, expired retention, missing action or ambiguous downstream timeout, inspect current state instead of automatically resending.

Arbitrary raw commands are disabled by default. If explicitly enabled for development, they still pass through common policy/ownership; an unknown native acknowledgement cannot establish physical completion or silently free the action lane. No raw-payload classifier is planned.

## 6. Transport mappings

Routes and tool names can be replaced outright. Update the browser, MCP client, scripts, tests and documentation in the same delivery unit; remove replaced paths and code.

| Service | HTTP example | WebSocket / MCP behavior |
|---|---|---|
| `describe`, `observe` | `GET /api/describe`, `GET /api/observation` | Return the same typed description/observation. |
| `subscribe` | WebSocket upgrade at `/ws` | Stream service snapshots; MCP may expose selected observations/resources. |
| `submit` | `POST /api/actions` → 202 | Pass the same ActionRequest to the service and return its action record. |
| `get_action`, `wait_action` | `GET /api/actions/{id}`, `GET /api/actions/{id}/wait` | Inspect or wait through the same service method. Waits are capped at 30 seconds. |
| `cancel`, `stop` | `POST /api/actions/{id}/cancel`, `POST /api/stop` | Same cancellation/stop semantics from every caller. |
| Lifecycle, map, control, preview | Thin endpoints corresponding to service methods | Same shared requests, results and errors. |

Canceling a subscription or wait releases that caller's resources; it does not cancel the robot action.

MCP keeps concise descriptions, optional map geometry, useful error wording and semantic tools. Such tools construct shared action requests and call the typed service client; no local settling, calibration, capability checks or busy-state inference. A bounded wait returning early retains the action ID and never resubmits.

Dry run calls the common preview service; it is not a separate MCP policy implementation. Initialization/tool listing remains free of vendor connection and motion. Stop is an explicitly real operation even when other tools preview.

Transport-level decoding remains at each trust boundary. Validate shared field constraints through the common models and service context checks through the common implementation. Do not independently copy constraints into tool handlers.

MCP subscriptions and its Tasks extension can wrap the service contract if a real host needs them. Portable tools and bounded waits are sufficient initially; no extra transport feature is a release prerequisite.

## 7. Delivery sequence

Each task is a working, reviewable increment. There is no obligation to keep tests for deleted behavior passing: replace them with tests of the new contract, while retaining tests that protect real physical behavior, validation and lifecycle safety.

### Task 1 — Define service and model contracts

**Create:** `server/contracts.py`, `server/service.py`, `tests/test_service_contracts.py`.
**Modify:** `server/robot/{capabilities,driver,commands,models,identity,events,automation}.py`, `server/robot/__init__.py`, `server/brands/ecovacs/{models,driver,map_provider,mapdata,automation,events}.py`, `tests/support.py`, model/driver/map/automation tests.

- [x] Define shared request/result/error models and the asynchronous RobotService protocol, including subscription cleanup and bounded wait semantics.
- [x] Resolve angle forwarding, coordinate frames, explicit point effects, opaque room IDs, conservative capability declarations and normalized acknowledgement.
- [x] Update affected drivers, model catalogues, maps/plans/events and fixtures together; use one representation rather than adding translation solely to preserve previous shapes.
- [x] Test materially different profiles: held versus exact turns, no pose, no map, no station, reduced cleaning modes, point cleaning versus navigation and non-mm native coordinates.
- [x] Test that unknown/borrowed profiles do not grant control and a forced profile does not become verified.

**Done:** Shared types describe actual model differences without T90 assumptions. The service interface has no HTTP/MCP dependencies and drivers receive all data needed to implement their declared capabilities.

### Task 2 — Implement trustworthy observations

**Implementation:** Observation ownership remains in `server/hub.py`; coverage is in `tests/test_service_runtime.py`. No extra forwarding module was needed.
**Modify:** `server/hub.py`, `tests/test_hub_motion.py`, `tests/test_hub_lifecycle.py`, `tests/support.py`.

- [x] Build one observation snapshot with receipt/source/freshness metadata, instance/generation and sequence.
- [x] Make refresh evidence depend on actual new readings rather than a successful no-op refresh.
- [x] Provide bounded service subscriptions with latest-snapshot coalescing and cleanup.
- [x] Cover stale pose, read failure, unrelated updates, reconnect, map change, late subscriber attachment and slow consumers.
- [x] Keep inferred mission progress separate from fresh physical evidence.

**Done:** Polling and subscriptions expose the same state and sequence. No read/discovery/subscription causes physical commands.

### Task 3 — Implement shared control and observable actions

**Implementation:** Actions/control remain on their existing owner, `server/hub.py`, with `tests/test_service_runtime.py`. No additional facades or empty helper modules.
**Modify:** `server/hub.py`, `server/config.py`, `tests/test_hub_commands.py`, `tests/test_hub_motion.py`, `tests/test_hub_lifecycle.py`, `tests/support.py`.

- [x] Implement the service's common admission, ownership, takeover, preview and stop behavior.
- [x] Fix late held-turn stops, replacement races, stale acknowledgements and return retries using action/generation fencing.
- [x] Add bounded action records, request deduplication and expected-generation/map checks before dispatch.
- [x] Attach rejection, acknowledgement, background failure, timeout, cancellation and observations to the responsible action.
- [x] Test ignored movement, quietness away from dock, unavailable evidence, uncorrelated cleaning, unconfirmed cancellation, partial stop failure and unreconciled control.
- [x] Enforce read-only/unverified/raw policy once in the service; retain read-only startup and idle shutdown.

**Done:** Callers cannot interleave conflicting physical actions, a timeout does not resend motion, and an uncertain outcome cannot silently release control.

### Task 4 — Replace endpoint and MCP implementations

**Modify:** `server/main.py`, `server/mcp_server/{server,tools,gateway,config}.py`, `server/config.py` where configuration conventions change, `web/index.html`, `tools/mcp_clients.py`, `tests/test_api_errors.py`, `tests/test_mcp_server.py`, `tests/test_mcp_clients.py`, `tests/smoke_test.py`, `tests/mcp_smoke_test.py`, `tests/test_trace_api.py`.
**Create:** `tests/test_service_transports.py`.

- [x] Make RobotHub fulfill RobotService and inject it into thin HTTP/WS handlers. Keep application setup separate from request handling.
- [x] Make the existing remote gateway client implement the typed service interface used by MCP; remove dictionary-based policy/settling behavior from tool implementations.
- [x] Replace routes, WS messages, tool names and client/config conventions with the chosen contract. Update all in-repository callers/fixtures together and delete superseded handlers, aliases and fallback code.
- [x] Update browser controls to submit current instance/generation/map context and reflect shared ownership/action results.
- [x] Map shared errors to transport envelopes only; test equivalent outcomes through HTTP, WS and the MCP service client.
- [x] Test mixed callers, observer stop, disconnected stop, invalid finite/range inputs, changed maps, canceled waits, dry-run previews and real stdio MCP handshake against simulation.

**Done:** Endpoints contain transport concerns, and all business behavior is exercised through the same service implementation. Adding a model requires no endpoint or MCP policy changes.

### Task 5 — Prove adapter extensibility

**Create:** `tests/adapter_conformance.py`, `tests/test_adapter_conformance.py`.
**Modify:** `tests/support.py`, `tests/test_brand_family.py`, `tests/test_ecovacs_driver.py`, affected model tests and `docs/adding-a-brand.md`.

- [x] Share adapter tests for lifecycle silence, early subscriptions/stable event source, failed-start cleanup, effective capabilities, rejection before native sends, stop, acknowledgement, angle forwarding and coordinate/ID normalization.
- [x] Run conformance against strict test adapters and Ecovacs over a recording native link. Strict fakes reject unknown commands; the permissive demo simulator is not a protocol oracle.
- [x] Exercise an intentionally different test adapter through services and transports without vendor-name branching.
- [x] Update the existing brand guide with model-entry versus different-protocol versus new-brand paths, and a short firmware/calibration evidence checklist.
- [x] Correct its event-source replacement example so selecting a driver does not lose pre-start subscribers.

**Done:** Contributors can add and test a model without editing application behavior or transports. Simulator, conformance and hardware evidence remain distinguishable.

### Task 6 — Minimal GitHub usability

**Modify:** `README.md`, `docs/adding-a-brand.md`, `docs/architecture.md`, `docs/mcp.md`, `docs/mcp-clients.md`.
**Create:** one `.github/workflows/tests.yml`; add `LICENSE` after the owner chooses it.

- [x] Keep README setup short: simulator quick start, attach an agent, test commands, a compact tested-model table and the default local-network boundary.
- [x] Bring existing docs into line with the new service architecture and commands; reconcile contradictory verification/health-check claims. Delete obsolete examples rather than documenting migrations.
- [x] Add one credential-free workflow for the unit/Node suites and isolated simulator smoke tests using the same documented commands.
- [x] Owner chose MIT; `LICENSE` is included. Examples use fake data; local credentials and private maps remain ignored.

**Done:** Another person can clone, run the simulator, attach an agent and test a model contribution without an Ecovacs account. No issue-template collection, separate security/contribution manuals, changelog programme, packaging pipeline or elaborate release process is part of this work.

## 8. Verification

Use the existing unit and Node runners as contracts and callers change:

```bash
.venv/bin/python -m unittest discover -s tests -p 'test_*.py'
node --test tests/viewport.test.js
```

Run each integration suite against its own fresh, explicitly simulated application on a dedicated port. Preserve the scripts' preflight that refuses non-simulated targets before issuing commands.

```bash
# Terminal 1: explicit simulator.
./start.sh --simulate --port 8790

# Terminal 2: HTTP/WS uses the instance above. MCP launches its own fresh simulator.
.venv/bin/python tests/smoke_test.py http://127.0.0.1:8790
.venv/bin/python tests/mcp_smoke_test.py
```

Essential checks: cross-model semantics, fresh versus cached observations, shared service behavior across transports, conflicting callers, stop/fencing, request deduplication, uncertainty, dry run and clean-checkout simulation.

Physical testing remains separate and model-specific. Revalidate changed T90 behavior with explicitly authorized bounded tests before advertising it as hardware verified. If hardware is unavailable, label affected behavior experimental rather than copying historic verification claims.

## 9. Scope limits

No fleet coordinator, general robotics framework, ROS migration, autonomous LLM loop, learning system, broker, action database, event replay service, external plugin marketplace, OpenAPI-to-MCP generator or remote access/authentication project.

Loopback deployment remains the supported baseline. Caller labels are not authentication; publishing code on GitHub does not make an unauthenticated network control service suitable for remote exposure.

Persistence can follow a concrete need for restart-spanning outcomes/deduplication. Additional transport features can follow an actual client requirement. Neither is needed to establish the shared service boundary.

## 10. Research references

Patterns to borrow, not frameworks to install:

- [dimOS skills](https://github.com/dimensionalOS/dimos/blob/main/docs/capabilities/agents/index.md): expose one skill implementation through multiple interfaces.
- [Reachy Mini snapshots/streaming](https://github.com/pollen-robotics/reachy_mini/pull/1296) and [daemon-wide move arbitration](https://github.com/pollen-robotics/reachy_mini/releases/tag/v1.14.0rc1): one state builder and application-owned coordination.
- [ROS 2 Actions](https://design.ros2.org/articles/actions.html): acceptance, feedback, outcome and cancellation are distinct.
- [quackd capabilities](https://github.com/rokbenko/quackd/blob/main/docs/reference/manifest-spec.md): describe what the connected body can actually do.
- [ROSClaw action boundary](https://github.com/ros-claw/rosclaw/blob/main/docs/ROSCLAWD.md): attributable outcomes and explicit uncertainty; experimental, not adopted here.

The first implementation unit is Task 1. Review the service contracts before implementation; subsequent tasks build on those contracts rather than preserving the old surface.


## 11. Implementation evidence — 4 November 2026

- Implemented all six delivery stages on `codex/public-agent-interface` in the original checkout. The approved plan remains a local workspace document; nothing was committed or pushed.
- Shared request/result/error models and `RobotService` are import-safe. `RobotHub` remains the one implementation/robot owner; observation/action/control code stays there rather than adding delegating modules. HTTP/WS and the typed MCP remote client use the same contracts. Replaced command routes/tools/config aliases were removed.
- Final offline suite: 606 Python tests passed; 11 Node viewport tests passed. JavaScript syntax and `git diff --check` passed.
- Fresh owned simulators passed HTTP/WebSocket integration and a real SDK stdio MCP handshake. The HTTP run deliberately expired startup readings before acquisition to verify read-only native-state refresh. MCP owns an ephemeral application/socket/cache and accepts no unknown running gateway URL.
- Browser QA on the isolated simulator verified explicit ownership, mode-action acceptance through terminal action status, observer stop availability, no relevant console errors, and a narrow viewport with content width equal to viewport width (416 px). Fixed missing Take control entry, stale angle label and horizontal overflow. Desktop-specific visual QA was not performed.
- Added strict adapter conformance and recording-link tests for exact/held turns, independent stop, reduced capabilities, centimetre normalization and opaque room IDs. Simulator and recording-fake success is software evidence only.
- Review fixes include held-turn/retry fencing, native versus inferred state separation, same-map revision checks before dispatch, stop-in-progress admission reservation, cleaning stops before telemetry catches up, primary acknowledgement preservation, bounded WS waits that keep stop/heartbeat available, and stop outcomes attached to action records.
- Native idle/idle replies are explicitly normalized at the Ecovacs boundary because the vendor SDK omits a robot-state event for that pair. Success without an actual reading does not renew freshness. No real robot was used to validate that change.
- Mission progress carries explicit inference provenance. T90 catalogue calibration remains historical evidence; its displayed service label is experimental pending hardware revalidation.
- Physical achievement without sufficient calibration/evidence remains `unknown`, retaining the lane until appropriate fresh evidence or explicit operator-reviewed recovery. Cleaning acknowledgement alone never proves a requested run completed. Deduplication/action records remain in-memory and bounded; there is no restart-safe exactly-once guarantee.
- MIT was selected by the owner. README, existing architecture/brand/MCP guides and one credential-free workflow were updated. Hosted GitHub Actions has not run because nothing was published.
