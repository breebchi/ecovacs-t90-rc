# Architecture

The running application owns exactly one robot session. HTTP and WebSocket decode shared requests and call `RobotService`; MCP tools use the same types through a remote client. Transports do not decide capability, ownership, settling or physical success.

```text
browser / scripts -> HTTP or WebSocket -> RobotHub -> RobotDriver -> robot
agent host -> MCP -> typed remote service client -> HTTP -> same RobotHub
```

`server/contracts.py` contains Pydantic requests, observations, action records and application errors, with no FastAPI or MCP imports. `server/service.py` defines the async protocol. `RobotHub` implements it; observations, actions and control helpers contain application policy. The stdlib-only `server/robot/` interfaces define the brand boundary. Vendor code lives in `server/brands/`.

## State and reads

`describe` never connects. Explicit `connect` owns driver lifecycle and subscribes before driver startup. Reads and subscriptions never cause motion. `observe` and `subscribe` share one snapshot builder. Each subscriber has a bounded latest-snapshot queue; sequence gaps mean intermediate snapshots were skipped. Closing a subscription or bounded wait only releases that caller's resources.

An observation identifies the application instance, connection generation and committed sequence. Readings carry independent receipt time, optional native measurement time, source and freshness. Snapshot `generated_at` is not measurement time. A no-op refresh cannot renew cached pose evidence. Disconnect invalidates readings; reconnect increments generation. Mission/room progress inferred from geometry remains inference.

Maps, poses and point commands use canonical millimetres. Maps have explicit frame IDs and opaque revision dictionaries; room IDs are opaque strings. Brand adapters normalize native units and IDs. Point cleaning and navigation are separate capabilities. A map alone enables neither. Mapped actions must carry the caller's exact map context, checked at admission and before dispatch.

## Control and actions

Caller IDs identify controllers for attribution across transports; they are not credentials. One application-owned lane admits physical actions, without a delayed command queue. Control takeover is explicit. An uncertain action keeps the lane unreconciled until appropriate fresh evidence or explicit operator-reviewed recovery. Renewable manual heartbeat expiry stops manual control; autonomous cleaning is not canceled merely because an observer disconnects.

Requests include an observed instance/generation and caller-scoped request ID. Repeated identical requests return the retained record; a changed payload conflicts. Retention is at most 256 records, terminal records for 30 minutes, with admission rejected under pressure. Active/unreconciled records are not evicted. Deduplication is in memory, not restart-safe or robot-level exactly-once delivery.

Action acceptance, native acknowledgement and physical completion are separate. States are `accepted`, `running`, `stopping`, `succeeded`, `failed`, `canceled`, `unknown`. Physical outcomes require fresh relevant evidence. Quietness alone cannot prove requested motion, docking or correlated room completion. An ambiguous timeout never triggers a client-side resend. Work-mode acknowledgement may satisfy a declared command-only operation while reported mode remains separate evidence.

Stop bypasses ordinary ownership, stale context and preview/read-only policy. It invalidates local work before awaiting native I/O and never connects implicitly. In-flight transport I/O can delay a stop. Cancel records attempts and acknowledgement separately from observed interruption. T90 cleaning stop-and-return can cause return movement. This is not a hardware-rated emergency stop.

Pulse, held-turn end/fallback and retry work is fenced by generation/action ownership. Startup and idle shutdown remain physically silent. After a fresh session, observed state must be reconciled before motion admission.

## Models and policy

Generic capabilities default to absent. Profiles declare calibration, observations, implemented operations and stop effects. Borrowed/unverified profiles are observation-only unless `ROBOT_ALLOW_UNVERIFIED=1` is explicitly configured for commissioning. `ROBOT_READ_ONLY=1` prevents ordinary dispatch; `ROBOT_ALLOW_RAW=1` enables the development escape hatch subject to common policy and ownership. Unknown raw acknowledgement never proves physical completion.

The Ecovacs simulator exercises the vendor adapter but accepts more than strict recording links; it is not a protocol oracle. Conformance tests cover distinct capability sets and normalized coordinate/ID contracts. Historical hardware calibration is separate from verification of current service behavior. See [the adapter guide](adding-a-brand.md).

The supported deployment is loopback. There is no fleet coordinator, action database, remote authentication service, replay log or second robot session in the MCP bridge.
