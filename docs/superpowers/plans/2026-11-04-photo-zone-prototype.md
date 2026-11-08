# Photo-to-map prototype implementation plan

> Execute with `superpowers:executing-plans`, in the existing checkout. The user approved implementation in a new chat with **gpt-6.1-sol, medium effort**. This replaces the manual-grid-first sequence in `2026-11-04-photo-zone-experiments.md`. Do not restart design approval or send the user back to the measurement kit.

**Goal:** Deliver a runnable photo → drawn polygon → robot-map preview → reusable zone JSON prototype, using established camera geometry and a temporary automatically detected reference.

**Architecture:** A small local prototype under `tools/photo_zone_lab/`, with pure Python/OpenCV geometry and a browser UI. Keep OpenCV isolated from the robot service. Read the existing map/observation interfaces; never dispatch robot actions. First prove the whole pipeline on generated scenes, then accept real photographs and a camera/reference profile through the same pipeline.

**Tech stack:** Existing isolated `uv` OpenCV environment, NumPy already supplied with OpenCV, Python standard-library local HTTP server, plain HTML/JavaScript, existing `web/viewport.js`. No new frontend framework, database, cloud service or production dependency.

## User intent and boundaries

The user rejected surveying floor points, marking A–H, measuring diagonals, and completing a research matrix before implementation. They can take photographs and measure a simple distance. Build first, test, iterate. Existing calibration-point software remains optional diagnostic tooling, not the entry point or prerequisite.

Approved first approach: temporary visual marker in a repeatable relationship to the stationary robot, camera geometry, map-pose composition, frozen-image polygon selection. Continuous AR, markerless recognition, sensor experiments, grouping, schedules, and actual cleaning are later increments. Investigate region-command support now, but do not invent an executable command or claim a bounding rectangle is supported.

Do not claim a single distance determines a full camera pose. Do not silently assume camera intrinsics, marker height, robot heading convention, or the location of the robot map-pose origin. A marker on the robot is above the floor: projecting through its plane as if it were the floor is incorrect.

No physical commands, raw commands, control acquisition, automatic connection, LAN exposure, commits, or pushes are required. Read-only access to an already running gateway is within scope. Preserve all unrelated working-tree changes; many gateway files and the experiment kit were already modified/untracked before this task. Do not use git reset, stash, clean, or broad git add.

## Read first and record current contracts

- `docs/research/2026-11-04-photo-zone-localization.md` for theoretical background; the old experiment ordering is superseded.
- `server/main.py`: current reads are GET `/api/describe`, `/api/observation`, `/api/map`; historical `/api/state` references are obsolete here.
- `server/contracts.py`: `Observation`, freshness-bearing `Reading`, and `MapContext(mid, frame_id, revision)`.
- `server/map_service.py`: scene has `units: mm`, `bounds`, `layers`, `mid`, `frame_id`, opaque `revision`, and display `angle_deg`.
- `docs/map-format.md`, `server/brands/ecovacs/events.py`, and pose tests: establish source heading direction, units, and pose origin before converting into a mathematical rotation.
- `web/viewport.js` and `tests/viewport.test.js`: reuse `fitMap` and `projectPoint`; display rotation must never alter stored map coordinates.
- `server/robot/capabilities.py`, `server/contracts.py`, `docs/protocol.md`, Ecovacs command code: currently inspected contract has point cleaning but no typed arbitrary-zone action. Recheck current source.
- `tools/photo_zone_experiment.py`, `tools/photo_zone_lab/annotator.test.js`: reuse environment and photo invalidation patterns, not manual-point UX.

## File ownership

Create these files unless an equivalent appears during inspection:

| File | Purpose |
|---|---|
| `tools/photo_zone_lab/geometry.py` | Camera validation, marker pose, transforms, floor projection, polygon validation/envelope |
| `tools/photo_zone_lab/prototype.py` | Script dependency header, local server, explicit read-only gateway adapter, demo/calibration CLI |
| `tools/photo_zone_lab/prototype.html` | Simple photo and map panes, camera/reference setup, polygon controls, status/export |
| `tools/photo_zone_lab/prototype.js` | UI state, async invalidation, selection/rendering/export |
| `tools/photo_zone_lab/test_geometry.py` | Synthetic analytic and perspective regression tests |
| `tools/photo_zone_lab/test_prototype.py` | HTTP validation, read-only snapshot, export/context tests |
| `tools/photo_zone_lab/prototype.test.js` | UI state and async regression tests |
| `docs/experiments/photo-zone/prototype.md` | Launch, short setup, demo, limitations, real-photo trial |
| `docs/research/2026-11-04-photo-zone-execution-capabilities.md` | Source-backed zone support and remaining hardware questions |

Generated photos/profiles/demo exports belong under ignored `experiments/photo-zone-runs/`. Generate deterministic test scenes in temporary directories; do not commit private maps/photos. Add a short supersession notice to the old plan and link the prototype from the old runbook. Do not rewrite the old research history.

## Coordinate contract: implement this explicitly

Use column vectors and homogeneous transforms. `T_A_B` maps a point in frame B into frame A. All translations are millimetres. OpenCV camera axes are x right, y down, z forward. Robot-body convention for this prototype: x forward, y left, z up. Map floor is z=0; normalize vendor heading into mathematical counterclockwise yaw about +z in the adapter, based on owning code evidence.

Camera profile fields: original width/height, 3x3 K, OpenCV distortion coefficients, lens/profile identity and calibration provenance. Reject nonfinite numbers, nonpositive focal lengths, singular matrices, image/profile dimension mismatch, and unaccounted cropping/rotation. Normalize EXIF orientation consistently or reject it with a helpful recapture/export instruction; do not combine transformed image pixels with untransformed intrinsics.

Reference profile: dictionary `DICT_6X6_250`, expected marker ID (existing generated marker is 0), actual black-square side length, rigid `T_robot_marker`, profile identity/provenance. Use explicit marker axes and the object-corner ordering required by OpenCV's selected solver. Validate rotation orthonormality/determinant and homogeneous last row. A flat top-mounted marker needs its height and yaw/offset relative to the pose origin. Provide a simple centered/aligned mounting guide, but mark unknown offsets as unverified rather than silently setting them to zero.

Mathematical core:

```python
# solvePnP returns marker -> camera, not camera -> marker.
T_map_camera = T_map_robot @ T_robot_marker @ np.linalg.inv(T_camera_marker)
# Undistort original pixel with cv2.undistortPoints to normalized camera coordinates.
d_camera = np.array([u_normalized, v_normalized, 1.0])
origin = T_map_camera[:3, 3]
direction = T_map_camera[:3, :3] @ d_camera
# Reject near-parallel rays, nonfinite results, camera below floor, and t <= 0.
t = -origin[2] / direction[2]
floor_point = origin + t * direction
```

Do not encode viewport y-flips in these transforms. Reject missing/duplicate expected markers. Use planar pose candidate handling (e.g. `solvePnPGeneric` with IPPE square and correct corner order), positive depth, reprojection residual, and physically valid camera/floor orientation. If competing candidates remain materially different, report ambiguous alignment rather than silently accepting one. Reprojection error is a diagnostic, never a claimed physical error bound.

Output a versioned zone record with map identity/frame/revision, polygon in map millimetres, proposed envelope, source image digest/dimensions, camera/reference profile identifiers, robot observation provenance and alignment status. Keep demo/assumed-input records explicitly marked as drafts. A zone is reusable without the original phone session but only in its recorded map context; changed context invalidates the preview/export until re-aligned.

## Task 1 — Establish the core with analytic tests

- [x] Read current source and capture `git status --short`; note only task-owned paths. Do not audit unrelated work.
- [x] Implement tests first for transform direction and ray/floor intersection. This independent fixture catches inversion and axis errors:

```python
T = np.eye(4)
T[:3, :3] = np.diag([1., -1., -1.])
T[:3, 3] = [100., 200., 1000.]
# For K fx=fy=1000, cx=cy=500, no distortion:
# pixel (500,500) -> floor (100,200)
# pixel (600,500) -> floor (200,200)
# pixel (500,600) -> floor (100,100)
```

- [x] Add known 90-degree robot-yaw and nonzero marker-height/offset fixtures. Assert expected numbers from explicit geometry, not by invoking the implementation twice.
- [x] Add rejection tests for NaN/Infinity/boolean numeric inputs, singular K, wrong image dimensions, malformed transforms, horizon/upward rays, and invalid floor intersections.
- [x] Run failing tests, implement the minimal pure functions, rerun. Keep functions independent of HTTP and robot I/O.

## Task 2 — Automatic reference detection and camera setup

- [x] Generate the existing ArUco marker, warp it into synthetic photos with known camera/marker pose using `cv2.projectPoints` and perspective warping. Use asymmetric scene placement and multiple nonzero rotations.
- [x] Test detection, corner ordering, pose inversion, selected target floor coordinates, missing/wrong/duplicate ID, severe occlusion and ambiguous pose handling. Use realistic tolerances for rasterized corner detection; do not relax analytic tolerances to make a sign error pass.
- [x] Implement detector and pose estimator. Keep no-marker and ambiguous-marker states actionable in UI; no manual floor clicks as a fallback.
- [x] Accept a camera profile when supplied. If there is no trustworthy profile, provide a one-time photo-based calibration command using a printed checkerboard: generate board with dimensions, detect corners automatically in several varied photos, run `cv2.calibrateCamera`, save K/distortion/image size and residuals. Require sufficient varied valid views and reject mixed dimensions. No user transcription of floor points. A printed board is optional when a valid profile exists.
- [x] A one-distance check is optional debugging input, not a substitute for full pose. Keep real-camera profile acquisition separate from synthetic demo availability; do not block all implementation awaiting a phone model.

## Task 3 — Polygon and map adapter

- [x] Validate a simple non-self-intersecting polygon with at least three distinct vertices, finite coordinates and nonzero area. Project each original-image vertex through the same camera pose.
- [x] Compute the axis-aligned bounding rectangle from min/max map x/y. Initially use zero added uncertainty margin and label it a proposed envelope with unmeasured physical accuracy. Do not invent a 100 mm guarantee or arbitrary minimum robot-zone size.
- [x] Test concave simple polygons, reversed winding, degenerate/repeated/self-crossing inputs, rectangle containment and area accounting. Calculate polygon and envelope areas and extra area; call this geometric containment, not cleaning coverage.
- [x] Implement a small adapter for existing scene/observation responses. Reuse exact map context, check units/fresh pose and stationary state, and preserve observation time/source. For photo capture, require contemporaneous stationary pose or an explicitly confirmed stationary interval; an arbitrary old upload cannot be paired silently with today's robot pose.
- [x] Read-only gateway requests use a fixed user-configured loopback base URL and bounded timeouts. Do not let HTTP request bodies choose arbitrary fetch destinations. Allow imported matched snapshot JSON for offline testing. Never call connect, control, actions or raw endpoints.
- [x] Reject scene/observation context mismatch. Treat unavailable gateway as a recoverable UI state, while keeping demo usable.

## Task 4 — Usable local prototype

- [x] Serve a small allowlist of prototype assets plus the existing viewport script from loopback only. Use the standard library; avoid serving the repository or private capture directory wholesale. Accept bounded JSON/image payloads, enforce decoded image-size limits, and return useful validation errors. No external upload/CDN.
- [x] Provide a deterministic demo command producing a synthetic reference photo, camera/reference profiles, robot snapshot and map scene. The demo must run through actual detection/projection, not return canned polygons. Clearly display “Synthetic demo”.
- [x] Build two panes: original photo with detected reference and user polygon; map with projected polygon and distinct proposed envelope. Controls: load photo, load/setup profiles, read/import map snapshot, undo, clear, finish polygon, export zone. Support pointer/touch and keyboard-accessible controls with visible status and labels.
- [x] Reuse `MapViewport.fitMap/projectPoint`. Original image dimensions, CSS scaling and device pixel ratio must stay distinct. Test map display rotation independently of stored polygon coordinates.
- [x] Invalidate photo, polygon, alignment, map preview and export immediately when dependent input changes. Guard every asynchronous response with a selection/request generation. Failed/outdated images or HTTP results must never restore old exportable data. Reuse the lesson from the repaired annotator.
- [x] Export only the current completed polygon with matching provenance. Disable export on invalid/loading inputs. Allow clearly marked synthetic/draft export but never label unknown calibration as verified.
- [x] Add Node tests for delayed/failed/out-of-order loads, changed profiles/map snapshots, undo/clear, original-pixel coordinates and export correspondence. Add HTTP tests for valid requests and each trust-boundary rejection.

## Task 5 — Region feasibility and practical instructions

- [x] Inspect typed clean operations and Ecovacs payload generation and protocol notes. Report evidence separately for shape support, minimum dimensions, repeated passes, work modes, freshness/context checks, and completion semantics. Unknown stays unknown. Do not experimentally issue commands.
- [x] Keep proposed rectangle preview available even when executable zone support is unknown, clearly labeled as a proposal. Do not convert to point cleaning as a hidden substitute.
- [x] Write a short runbook: one launch command, one demo action, camera-profile path, simple marker placement guide, photograph reference plus target, draw, inspect/export. Do not require E0/E1 grid tasks or a multi-day measurement matrix.
- [x] Explain that a real trial needs a reference profile tied to the robot pose origin and actual camera inputs. If exact hardware offsets remain unavailable, give the precise minimal setup needed and finish the runnable software/demo rather than leaving only scaffolding.
- [x] Preserve the earlier kit and tests. Mark the old plan as superseded for product direction; do not remove historical measurements or change unrelated gateway functionality.

## Task 6 — Verify and hand over

Use the installed isolated environment; equivalent commands are acceptable if the new script declares the same dependencies:

```sh
uv run --with opencv-python-headless==5.0.0.93 python -m unittest tools.photo_zone_lab.test_geometry tools.photo_zone_lab.test_prototype tools.photo_zone_lab.test_experiment -v
node --test tools/photo_zone_lab/prototype.test.js tools/photo_zone_lab/annotator.test.js tests/viewport.test.js
git diff --check
```

- [x] Execute the synthetic end-to-end demo through the local HTTP service and verify exported map coordinates against independent known fixture geometry.
- [ ] Test actual browser rendering and interaction using approved available browser tools. Start a loopback HTTP page rather than relying on file URLs. If the tool rejects access, report the exact limitation; do not claim DOM mocks establish visual correctness.
- [ ] Check photo switching during processing, error recovery, map rotation, narrow viewport, and matching export provenance. (State/rotation/provenance covered by Node tests; actual narrow browser viewport remains unverified.)
- [x] Review task-owned diffs only; confirm no robot action route was invoked and no private photos/maps entered version control.
- [x] Final response: runnable URL/command, files changed, verified behavior, exact remaining physical inputs, tests run. Distinguish synthetic validation from real-world accuracy and actual robot zone execution. Do not say complete if only a plan or disconnected math functions exist.

## Execution guidance

Work sequentially through the six tasks and update checkboxes. User already approved this direction and execution; make routine implementation choices autonomously. If a contract differs from this plan, follow the actual owning source and document the adjustment. Ask only for hardware/user-specific information that truly blocks a dependent real-world step, while continuing synthetic and software integration. Avoid extra frameworks, abstraction layers, optional sensing branches and research detours. The outcome is a working small prototype, ready for photos and iteration.

## Implementation verification — 2026-11-04

Implemented the six tasks in the existing checkout without staging, committing, pushing or changing robot-service behavior. Prototype runs on `http://127.0.0.1:8767` (8766 was occupied). The synthetic HTTP workflow runs actual ArUco detection and ray projection; independent target vertex errors were 2.721, 2.009, 2.088 and 1.084 mm in the generated fixture only. All output remains draft; no physical accuracy or cleaning coverage claim follows.

Final automated verification: 31 Python tests (geometry, calibration, HTTP/snapshot/export boundaries, prior experiment) and 27 Node tests (prototype async state/capture evidence, preserved annotator and viewport), plus `git diff --check`. Printable marker/checkerboard and offline demo CLI ran successfully. Generated demo files are Git-ignored. The calibration CLI was exercised with generated checkerboard photographs. No gateway actions/connect/control/raw requests were made.

Browser validation was attempted twice. First, the origin approval gate declined `http://127.0.0.1:8766`; after renewed user authorization, it reported a saved user permission or managed policy denial. No alternate browser workaround was attempted. Actual rendering, mobile viewport and touch behavior remain unverified; DOM mocks do not establish visual correctness.

Contract adjustment: canonical pose is `readings.position.value={x,y,a}`. Heading convention follows repository renderer/simulator evidence; physical sign/origin remain unvalidated. Docked/charging capture is rejected because canonical observations discard native pose validity; stationary undocked snapshots are required. Timed-out/unsettled motion is rejected. JPEG EXIF and PNG eXIf are rejected consistently by calibration and photo processing; use upright metadata-free original images matching intrinsics.

Remaining physical inputs: actual camera/lens calibration or profile, measured black marker size and rigid transform relative to the real robot pose origin (including height/yaw/xy offset), physical heading confirmation, and matched stationary photo/map evidence. No floor survey or A–H grid is required. See `docs/experiments/photo-zone/prototype.md`.
