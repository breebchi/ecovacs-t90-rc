# Photo Zone Experiments Implementation Plan

> **Superseded product direction:** the approved [photo-to-map prototype plan](2026-11-04-photo-zone-prototype.md) implements geometry and a synthetic demo first. The A–H workflow below remains optional diagnostic history, not a prerequisite. Start with the [prototype runbook](../../experiments/photo-zone/prototype.md).

> **For agentic workers:** Use `superpowers:executing-plans` to continue this experiment plan task by task. This plan authorizes an offline experiment kit; physical cleaning and additional product implementation are separate steps.

**Goal:** Measure whether photo selections can be located accurately enough to justify developing photo-based cleaning zones.

**Architecture:** Start with a single photograph of measured floor points. Fit a perspective transformation with four calibration points and score separate check points. Use this baseline to evaluate physical references, movement tracking, room alignment and optional robot sensors; only then test cleaning coverage.

**Tech Stack:** A standalone local HTML photo annotator, Python/OpenCV in an isolated `uv` script environment, JSON capture records, and a printable SVG marker. No changes to gateway behavior or application dependencies.

**Author:** Mahmoud Kraiem — **Date:** 2026-11-04.

## Scope and assumptions

This is an experiment plan, not approval of the final product design. A temporary printed marker is an experimental control; requiring users to keep one is undecided. Start with one available phone. A second model is necessary before any cross-device claim.

The first measurement is photo-to-local-floor accuracy, not robot-map accuracy. Do not call local millimetres robot-map coordinates. A later experiment must measure the connection to the actual robot map independently.

Use **100 mm maximum check-point error** as a provisional stop/go screen for continued research, not as an approved product tolerance or a coverage guarantee. Record all failures. Final tolerances depend on minimum zone size and acceptable extra cleaning, which remain product decisions.

## Files and responsibilities

| File | Responsibility |
|---|---|
| `tools/photo_zone_experiment.py` | Prepare the local kit and printable marker; validate and score capture JSON using OpenCV. No robot connection or movement. |
| `tools/photo_zone_annotator.html` | Load a local photo, label eight measured points, and export a capture JSON. No upload or network dependency. |
| `tools/photo_zone_lab/test_experiment.py` | Check independent-point scoring, false-pass prevention, invalid geometry/data, and marker validity in the isolated experiment environment. |
| `docs/experiments/photo-zone/README.md` | Physical setup, capture procedure, experiment matrix, commands and interpretation. |
| `.gitignore` | Ignore only private capture/output directory `experiments/photo-zone-runs/`. |
| `experiments/photo-zone-runs/first-session/` | Generated private workspace: marker, annotator, capture template and session ledger. |

Existing production callers, contracts, configs and exports need no changes. Do not edit other pending work in the checkout.

## Task 1: Prepare and verify the offline kit

- [x] Write the experiment tests before the tool; run them and confirm the missing tool is the failure.
- [x] Implement the standalone preparation/scoring commands and local annotator.
- [x] Generate a 100 mm ArUco reference with a separate 100 mm print-check ruler. Confirm the marker decodes to the intended dictionary/ID.
- [x] Score synthetic perspective data with independent check points. A deliberately displaced check must fail the 100 mm screen. Reject reused calibration points, collinear geometry, missing/invalid coordinates and non-finite data.
- [x] Verify annotator logic for scaled coordinates, measured-coordinate edits, undo, export and clearing on photo change using a simulated image/DOM test.
- [ ] Inspect the actual browser layout and perform a phone/browser trial. Automated browser preview was rejected because local-file URLs are blocked by its URL policy; no workaround was attempted.
- [x] Prepare the private workspace with the command documented in the runbook. Confirm an existing workspace is refused and Git ignores private outputs. Report overwrite behavior is verified by the CLI check recorded below.

Setup verification: six Python tests and one Node test pass. The generated marker decodes as DICT_6X6_250 ID 0. A separate synthetic demo photograph/capture/report is stored under `experiments/photo-zone-runs/first-session/synthetic-demo/` for practicing annotation; it contains no physical evidence. No physical experiment has been run.

## Task 2: Establish measured ground truth, E0

- [ ] Gather one phone, a tape measure, removable floor tape, a ruler, and a flat matte floor patch roughly 1 m square. A printer is optional for E0 and required for the printed-reference branch.
- [ ] Mark calibration points A=(0,0), B=(1000,0), C=(1000,1000), D=(0,1000), in millimetres. Measure actual placement rather than assuming the marks match nominal values. Check diagonals and note measurement uncertainty.
- [ ] Mark separate checks E=(250,250), F=(750,250), G=(750,750), H=(250,750). These checks must never be used to fit the transformation. Measure them independently from the same origin/axes.
- [ ] Print the marker at actual size and measure both its black border and print-check ruler before any marker experiment. Record actual dimensions and mounting position. Do not place it across robot sensors or moving parts.
- [ ] Enter actual point coordinates in the annotator before capturing. Keep one unchanged full-resolution JPEG/PNG for each run; do not mix pixel coordinates from different crops, rotations or exports.

## Task 3: Run the single-photo baseline, E1

- [ ] Take 12 independent photographs: distances 1 m, 2 m and 3 m from the grid centre, at two view directions, repeated twice. Record actual lens height and view conditions. Keep A–H visible; a shot where points are not distinguishable is a recorded failure, not a discarded result.
- [ ] Load each original image into the local annotator; click A–H in order and export its capture. The tool uses four corners to fit and four separate points to score.
- [ ] Save each scoring report under a unique name. Record maximum error, RMSE, elapsed setup/capture time and whether extra cleaning of that size would be acceptable.
- [ ] Add six stress shots: low light, glare, low viewing angle, a point outside the calibration quadrilateral, partial reference occlusion, and a non-floor selection. For unsupported/invalid scenes, record rejection explicitly; the baseline annotator does not automatically recognize occlusion or non-floor surfaces.
- [ ] Repeat three representative positions after closing/reopening the capture workflow, then repeat them another day. Log the six repeat runs separately.
- [ ] Continue only if the ordinary supported shots meet the provisional screen and failure modes are understood. Synthetic passes and four perfectly fitted calibration corners cannot substitute for these measurements.

## Task 4: Test automatic alignment and robot-map registration, E2

**Setup now:** printed marker and measurement protocol. **Later implementation:** marker/camera pose estimation and robot-map registration; neither is supplied by E1.

- [ ] Measure a marker's position/orientation relative to the stationary robot body or dock, including height and axis directions. Verify phone camera intrinsics for the exact lens/image pipeline.
- [ ] Obtain fresh robot map identity, position and heading through the owning application, preserving observation time and map frame/revision. Use the dock only if its position and orientation in the map are established.
- [ ] Align from the marker; predict the independent floor checks without using those checks for fitting. Compare with E1 at the same camera positions.
- [ ] Measure at least two well-separated physical reference points in the robot map and validate against a third. Record map-registration error separately from photo error. If the map cannot be registered independently, report the experiment as local-only.
- [ ] Compare markerless robot features and a mapped wall/corner overlay against the same independent references. Record symmetry, incorrect front/back recognition and wrong-room matches as failures.

## Task 5: Test dynamic and repeatable alignment, E3

**Setup now:** paths, observations and criteria. **Later implementation:** AR pose/floor capture on the chosen supported phone; this kit does not claim an AR harness exists.

- [ ] Implement only capture-time camera pose, floor intersection and reference alignment on the selected phone platform. Preserve the pose for the exact frozen frame used for annotation.
- [ ] Test three paths, three times each: 2 m away and back; around a room corner and back; and approximately 60 seconds of ordinary handheld movement before returning. Measure endpoint error against the same stationary references.
- [ ] Deliberately cover the camera, background the app, restart it, change lighting and move the reference. Record whether the session rejects/reacquires alignment or confidently returns an incorrect result.
- [ ] Confirm overlays follow the measured floor geometry after translation and rotation. A stable-looking virtual line alone is not evidence of map alignment.
- [ ] Continue only with bounded measured error and explicit handling of lost tracking; never reuse a stale transform after a restart or remap without revalidation.

## Task 6: Optional sensing branches, E4

- [ ] **Robot-camera branch:** identify supported frame access first; preserve frame timing, camera calibration and mounting transform. Measure near/far floor visibility before implementing selection. If access is unavailable, mark the branch blocked with the exact missing interface.
- [ ] **LiDAR branch:** identify the actual emitter, scan pattern, wavelength and accessible scan phase/timestamps. Establish whether a camera detection can be referenced to robot heading. Without this reference, visible flashes cannot be scored as angular measurements.
- [ ] If optical experiments are feasible, record independent known angles and repeated timestamped observations; measure angular error and timing jitter. Check the emitter's specifications before deliberate direct-beam testing.
- [ ] **Range-circle branch:** use independently measured horizontal range first, then add any available electronic ranging. Keep multiple position hypotheses until room/heading evidence resolves them. Do not label tape-measured range as an available robot feature.
- [ ] Stop a branch when its missing hardware/API prevents measurement; continue the baseline branch. Do not add custom hardware unless the simpler methods fail the intended interaction.

## Task 7: Region commands and physical coverage, E5

- [ ] Establish a typed, supported region-cleaning command, its accepted geometry, minimum dimensions and cleaning-mode behavior. Existing point cleaning is insufficient evidence. Keep this as a separate protocol/hardware task.
- [ ] Agree the smallest selected zone and maximum acceptable expansion. Convert the drawn polygon to a containing supported region with an empirically justified margin; show that expansion.
- [ ] For explicitly authorized physical tests, start with one clear, reachable floor region. Preserve its map context and observe actual robot behavior. Do not automatically replay unknown command outcomes.
- [ ] Measure the physical cleaned footprint against independent boundary marks. A map trace or command acknowledgement is not sufficient. Treat inaccessible floor and no-go intersections as incomplete coverage, never as success.
- [ ] Only after E2/E3/E5 pass, design persistent map-based zones, groups and routines. Exercise remap/reference-movement invalidation and execution without the capturing phone.

## Deliverables and decision

Deliver a session ledger containing every attempted capture, the original photos, exported annotations, independent check errors and a short decision for each branch. Separate local geometry, robot-map registration and physical cleaning results.

The initial working session can complete E0 and E1 without connecting or moving the robot. E2–E5 have concrete protocols but require additional instrumentation, confirmed interfaces or physical measurements. Do not describe those phases as implemented or validated merely because their protocol is ready.

No final product architecture or marker requirement is approved by this experiment plan. Return measured results to the EGM brainstorm before the concept readiness/review gate.
