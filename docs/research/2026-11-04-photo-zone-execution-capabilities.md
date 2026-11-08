# Photo-zone execution feasibility — 2026-11-04

This is a source inspection, not a hardware experiment. No robot command was issued. The prototype produces map geometry and a **proposed cleaning envelope**; neither its polygon nor rectangle is an executable robot instruction.

## Current contract

| Question | Evidence and conclusion |
|---|---|
| Arbitrary polygon or rectangle action? | None in the discriminated `ActionRequest` union in [contracts.py](../../server/contracts.py). Canonical cleaning types in [capabilities.py](../../server/robot/capabilities.py) are `auto`, `spot`, `rooms`; point cleaning is separately advertised. |
| Vendor rectangle support? | [Protocol notes](../protocol.md#32-cleaning) list `clean_V2` / `customArea` with **unknown format**. This is a lead for later investigation, not confirmation of size, shape, winding, coordinates, or T90 execution. |
| Existing point operation? | `EcovacsDriver.clean_at_point` in [driver.py](../../server/brands/ecovacs/driver.py) sends `mapPoint` with `"x,y"`. The notes distinguish a T80 observation from unverified T90 behavior. A point supplies no requested polygon or rectangle dimensions. Never substitute it for a zone. |
| Minimum dimensions / uncertainty margin? | No established zone contract or hardware limit. A zero-margin axis-aligned rectangle is geometric containment only. Polygon area, envelope area and extra area describe geometry, not measured cleaning coverage. |
| Repeated passes? | `clean_rooms` sends `freeClean` as `count,room;count,room`. The T90 profile declares room count maximum 5; this does not establish repetition support for point/rectangle/polygon cleaning. |
| Work modes? | Models declare `vacuum`, `mop`, `vacuumAndMop`, `mopAfterVacuum`; `set_work_mode` maps them to `setWorkMode`. No zone-specific work-mode behavior follows from that declaration. Current effective capabilities and policy still govern execution. |
| Freshness and context? | [RobotHub._validate_action](../../server/hub.py) checks instance and connection generation. Rooms/points require exact `MapContext(mid, frame_id, revision)`, valid current room IDs or in-bounds point. Motion requires fresh position. The prototype imposes its own stationary photo association because ordinary map-action admission is not a capture-time guarantee. |
| Completion? | Native acknowledgement establishes acceptance only. `_execute_action` records `unknown` when physical completion lacks evidence; even observed stillness does not prove requested displacement. Neither a successful export nor a command acknowledgement would prove area coverage. |

## Observation and coordinate adapter

Current read routes are GET `/api/describe`, `/api/observation`, `/api/map`, defined in [main.py](../../server/main.py). The local prototype has no connect, control, action or raw-command path. An unavailable or disconnected gateway is recoverable; it must not trigger connection automatically.

`Observation.readings["position"]`, **not `"pose"`**, holds a `Reading` whose value is `{"x": ..., "y": ..., "a": ...}`. The separate `readings["state"].value` is a canonical state string. Readings carry `received_at`, optional `measured_at`, `source` and `fresh`; the current hub populates receipt time and freshness, leaving measurement time absent and source at its `driver_event` default. Do not claim receipt time is exposure time. Preserve observation `instance_id`, `connection_generation`, `sequence` and `generated_at` as provenance.

Fresh `idle`, `docked` or `charging` is supporting evidence, not a universal stationary guarantee. The hub can retain coarse state while a manual movement is in progress; `state.motion.active`, `current_action` and uncertainty must also be checked. [test_service_runtime.py](../../tests/test_service_runtime.py) explicitly tests that fresh idle during manual stop does not confirm stillness. A capture needs contemporaneous evidence or an explicitly confirmed stationary interval spanning photo exposure and the matched snapshot; an arbitrary old photograph cannot silently use today's pose.

Scene coordinates are millimetres. The owning [MapService](../../server/map_service.py) retains `mid`, `frame_id`, opaque `revision`, `bounds`, `layers` and display `angle_deg`. Match all map-context fields exactly. Display rotation belongs only in the viewport and must never rotate exported map coordinates.

The repository heading convention is `a=0` toward +map x and positive angles toward +map y (mathematical counterclockwise). [web/app.js](../../web/app.js) renders the heading tip using `(x + r*cos(a), y + r*sin(a))`; [simulated.py](../../server/brands/ecovacs/simulated.py) advances position the same way and increases heading for left turns. [events.py](../../server/brands/ecovacs/events.py) forwards native `a` unchanged. These establish the repository convention; they are **not an independent physical validation of native zero/sign** on the user's robot.

## Remaining physical inputs

The vendor pose origin's location on the physical chassis is not established by these sources. It must not be assumed to be the shell centre, lidar centre, marker centre or charger position. Docked robot coordinates have also historically been flagged invalid in [map-format.md](../map-format.md); station coordinates are a separate observation, not a replacement robot pose.

The prototype therefore blocks docked/charging snapshots: the current canonical position reading omits that vendor validity flag, so it cannot distinguish a valid docked pose from the historical sentinel. Use an already stationary undocked observation. It also rejects active, timed-out or explicitly unsettled motion, and requires the confirmed stationary interval to span photo exposure, snapshot generation and reading receipts when they are not contemporaneous.

A real trial needs:

1. A camera profile for the actual lens, original image size, distortion and unchanged orientation/crop; derive it from automatically detected checkerboard photos if no trustworthy profile exists.
2. The printed marker's measured black-square side length and a repeatable rigid mounting transform `T_robot_marker`, including height above the floor, horizontal offset from the **actual robot pose origin**, and orientation. A simple ruler check can establish marker size; one distance does not determine the whole transform or camera pose.
3. A matched map/robot snapshot and confirmed stationary capture interval. Verify native heading convention and physical pose-origin relationship before treating resulting coordinates as hardware calibrated.

Synthetic profiles can make all those quantities explicit and test the complete geometry now. Unknown or assumed physical offsets must stay drafts and must not be described as verified alignment. Later real-photo trials should measure error independently; low marker reprojection residual alone is not a floor-position accuracy bound.
