# Adding a model or brand

The application controls one robot vacuum at a time. HTTP, WebSocket and MCP callers use
one application service; adapters implement the existing `server.robot.RobotDriver` contract.
Keep model and vendor decisions inside `server/brands/`. Adding a model does not require
vendor-name branches in the hub, endpoints, browser or MCP tools.

| Change | Implementation |
|---|---|
| Same protocol, different model/features | Add a `ModelProfile` and brand dialect entry to the existing `ModelCatalog`. |
| Different protocol within one brand | Select a brand-internal driver/link implementation after discovery. |
| Different brand | Add a package under `server/brands/<name>/`, implement `BrandPlugin`, register it in `server/brands/__init__.py`. |

Ecovacs is the worked example: `models.py` owns matching and dialects, `driver.py` translates
canonical operations, `events.py` normalizes telemetry and `map_provider.py` decodes maps.
Reuse those boundaries; a new adapter need not have the same internal file layout.

## Profile and capability declarations

`ModelProfile(id=..., verified=False)` is the default. Declare a `DeviceMatch` using known
class IDs or model-name patterns. A catalogue resolves an explicit forced ID first, then
the first matching profile, then its documented default. An empty matcher never matches.

Distinguish a match, operator-forced selection and a borrowed fallback through
`ProfileResolution` and `RobotIdentity`. Forcing an inferred profile does not verify it.
Unknown borrowed profiles are observation-only unless commissioning is explicitly enabled
in application policy. That decision belongs to the shared service, not individual transports.

Generic capability defaults grant no motion, cleaning, map, station or raw support.
Declare the actual model:

- Motion acts, pulse/continuous behavior, held/exact/no turns and measured timing limits.
  `begin_turn(direction, degrees=..., heading=...)` receives the requested angle even for
  exact-angle devices. Heading is a separate current-pose reference.
- Pose availability; supported cleaning types, repeat limits and work modes.
- Map and station availability. `point_cleaning` and `point_navigation` describe different
  physical effects. T90 map-point commands start cleaning; they are not navigation-only.
- `stop_motion` independently of ordinary drive acts. `stop_cleaning_effect` explicitly
  declares `hold`, `return`, `unknown` or `none`. T90 cleaning interruption returns toward
  the station and can therefore cause movement.

`CommandResult.acknowledgement` is `accepted`, `rejected` or `unknown`. Normalize it in the
adapter from documented native evidence; a missing code is not acceptance. The native
code/reply remain diagnostic data. Acknowledgement never proves physical completion.

## Lifecycle and stable events

Factories and model listings perform no network I/O. `start()` may discover/connect and
read state, but must not move, clean or select a work mode. Idle shutdown only tears down
the connection. Clean up partially opened links and subscriptions on start failure,
including cancellation and failures during model initialization.

Consumers subscribe before `start()`. Keep the public event source stable when selecting a
protocol-specific driver; replacing it loses those subscriptions. Forward selected-driver
events through the facade's existing bus:

```python
class FamilyDriver:
    def __init__(self):
        self.events = EventBus()  # created once; supports on() before connection
        self._unsubscribers = []

    async def start(self):
        selected = await self.discover_driver()  # discovery is read-only
        self._selected = selected
        for event_type in EVENT_TYPES:
            self._unsubscribers.append(
                selected.events.on(event_type, self.events.emit)
            )
        try:
            await selected.start()
        except BaseException:
            for unsubscribe in self._unsubscribers:
                unsubscribe()
            self._unsubscribers.clear()
            await selected.stop()
            raise
```

This is a forwarding pattern, not a requirement to introduce a facade. `EventBus.emit`
stands for the brand's canonical publisher. Teardown must also unsubscribe on normal stop.
Ecovacs keeps one event bus and attaches/detaches its native link instead.

## Coordinates, telemetry and room IDs

All canonical map geometry, poses, traces and point arguments use **millimetres**.
Convert native centimetres, metres or pixels inside the adapter using the model's actual
scale; do not expose ambiguous units or assume all models use T90 coordinates.

A `MapDescriptor` supplies `mid`, an explicit `frame_id`, canonical `units="mm"` and opaque
revision data. Scene output must use the same frame and contain `units`, `frame_id`,
`bounds`, `layers` and `rooms`. Change revision/frame when geometry becomes incompatible.
Map-dependent actions submit the map context they used; the service checks it before dispatch.

Room IDs are non-empty **opaque strings** in scene rooms, polygon `room_id`, `RoomsEvent`,
`PlanRoom` and `clean_rooms`. Preserve values such as `"west/01"`; do not cast them to integers.
Encode or reject vendor delimiters at the native boundary.

Publish actual received readings through canonical events. A successful refresh with no
new pose event must not make cached position fresh. Receipt time is not a vendor measurement
time. Disconnect invalidates freshness. Mission/room progress derived from traces is
inferred evidence, not confirmation that a requested cleaning run completed.

## Tests and hardware evidence

Run the offline suite:

```sh
.venv/bin/python -m unittest discover -s tests -p 'test_*.py'
node --test tests/viewport.test.js
```

`tests/adapter_conformance.py` contains shared adapter assertions, a strict alternate protocol
adapter and a recording Ecovacs link. `tests/test_adapter_conformance.py` exercises silent
lifecycle, stable early subscriptions, failed-start cleanup, rejection before sends,
independent stop, acknowledgement, exact angles, coordinate conversion and opaque IDs.
Extend those checks for a new adapter. Unknown native commands must fail in recording tests;
the permissive demo simulator is not a protocol oracle. See `tests/test_brand_family.py`
for catalogue selection through the same application implementation.

Before describing a new model as hardware verified, record:

- Exact model/class, firmware, protocol source and whether matching was forced.
- Bounded movement/turn measurements and calibration on the actual firmware and floor.
- Native stop behavior, including whether cleaning interruption holds or returns.
- Coordinate scale/frame, map revision changes and room-ID round trips.
- Actual acknowledgement and physical observations for the tested operations.

Simulator and recording-fake results establish software behavior only. Changed T90 service
behavior remains experimental until separately authorized hardware tests validate it. Do not
commit account data, private maps or captured device identifiers as fixtures.
