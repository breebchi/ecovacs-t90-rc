# Photo → robot-map zone prototype

Run from the repository root:

```sh
uv run tools/photo_zone_lab/prototype.py serve --port 8767
```

Open [http://127.0.0.1:8767](http://127.0.0.1:8767) and select **Load synthetic demo**. It generates a reference photo and explicit profiles/snapshot, then uses the same marker detection and projection path as real photos. Select **Detect marker and align**, draw at least three floor-polygon corners in perimeter order, select **Finish and project polygon**, inspect the map, then **Export zone JSON**. The UI labels this a synthetic draft. Port 8767 avoids an unrelated local process on 8766; choose another free port if needed.

For an end-to-end demo without browser interaction:

```sh
uv run tools/photo_zone_lab/prototype.py demo --output experiments/photo-zone-runs/prototype-demo
```

This writes the generated photo, profiles, snapshot, capture information and exported `zone.json` after actual marker detection/projection. Choose a new output directory for another run; existing outputs are preserved.

Blue is the selected polygon; orange is its proposed axis-aligned rectangular envelope, with zero added uncertainty margin. Map rotation changes only the display. Areas and extra area describe geometric containment, not physical cleaning coverage. The prototype never sends robot commands.

## Real-photo setup

You need a calibrated camera/lens profile, a temporary printed marker with a known rigid relationship to the stationary robot, and a matched robot-map snapshot. No floor-point survey or A–H calibration grid is required.

If a trustworthy camera profile is available, import its JSON. Fields are `id`, `provenance`, original `width`, `height`, 3×3 `K`, and OpenCV `distortion` coefficients. Use the same lens, resolution, orientation and crop as the calibrated photos; do not resize or edit their pixels. Both calibration and photo processing reject JPEG/PNG EXIF metadata, including orientation metadata, to prevent a disagreement between browser and server pixels. Export an upright metadata-free image without resizing/cropping and use a matching camera profile; a previously rotated export needs correspondingly calibrated intrinsics. Inputs are limited to 16 megapixels and 10,000 pixels per side.

Otherwise generate a checkerboard and take several varied photos of it for one-time camera calibration:

```sh
uv run tools/photo_zone_lab/prototype.py board --output experiments/photo-zone-runs/checkerboard.png --square-mm 25
uv run tools/photo_zone_lab/prototype.py calibrate --photos experiments/photo-zone-runs/calibration/*.jpg --square-mm 25 --output experiments/photo-zone-runs/camera.json
uv run tools/photo_zone_lab/prototype.py marker --output experiments/photo-zone-runs/marker.png
```

The checkerboard has 9×6 inner corners. Print at a known scale and measure the actual square size; pass that value as `--square-mm`. Supply at least six complete, sufficiently different views, with at least three distinct board tilts, at varied positions and distances using the intended lens/resolution. Export metadata-free photos as described above before calibration. Calibration detects corners automatically and rejects insufficient/similar views, mixed dimensions and excessive residual; a low residual alone does not prove real-floor accuracy. The marker uses `DICT_6X6_250`, ID 0. Measure its printed **black square** side; image pixels do not establish physical print size.

Create a reference JSON with `id`, `provenance`, `dictionary: "DICT_6X6_250"`, `marker_id: 0`, measured `side_mm`, and homogeneous 4×4 `T_robot_marker`. That matrix maps marker coordinates into robot-body coordinates, in millimetres. Robot axes are x forward, y left, z up. Viewed from the marker's printed face, marker axes are x right, y up, z out.

A simple repeatable mount is a flat, rigid top marker with its printed top edge pointing forward. In that arrangement marker x points robot-right (−robot y), marker y points robot-forward (+robot x), and marker z points up. Its translation still needs the actual height and horizontal offset from the robot's reported pose origin. Mark the mount so it can be reproduced. **Do not assume a centred sticker is centred on the pose origin.** The origin and native heading convention need physical validation; guessed transforms remain draft inputs. See [source evidence and remaining inputs](../../research/2026-11-04-photo-zone-execution-capabilities.md).

## Capture, draw, export

1. Use an **already stationary, undocked** robot. Docked/charging snapshots are blocked because the gateway does not expose the vendor robot-pose validity flag; station coordinates must not substitute for robot pose. Photograph the visible complete marker plus the target floor, using the calibrated original image dimensions and lens.
2. Load the photo and both profiles. Import a matched snapshot JSON, or start the server with `--gateway http://127.0.0.1:8000` and select **Read gateway snapshot** for an already connected gateway. Reads use observation/map only and never connect automatically.
3. Enter photo capture time with explicit timezone, or Unix seconds. Confirm the robot stayed stationary. If associated photo, snapshot-generation and reading times span more than five seconds, enter a stationary interval covering all of them; do this only if the robot truly stayed in the same pose throughout. Position/state readings must be fresh at snapshot time, and active, timed-out or explicitly unsettled motion is rejected.
4. Select **Detect marker and align**. Missing/ambiguous markers, incompatible profiles and stale/mismatched snapshots need correction before selecting floor geometry. There is no manual floor-grid fallback.
5. Tap/click floor corners in order, or use arrow keys and Enter on the focused photo canvas. Undo/clear are available. Finish, inspect the proposed map polygon/envelope, then export.

Changing photo, profiles, snapshot or capture evidence invalidates alignment/export; wait for current inputs to finish. An old upload must not silently inherit today's robot pose. A changed map ID/frame/revision requires realignment. The exported zone records map context, map millimetres, image/profile identity, observation provenance and draft/alignment status, so it can be retained beyond the phone session.

An imported snapshot wraps `scene` (the `/api/map` JSON), `observation` (the `/api/observation` JSON), and `heading: {"convention": "math_ccw_degrees", "provenance": "describe the source of this convention"}`. This explicitly declares the heading assumption; it does not turn that assumption into measured hardware evidence. The repository renderer/simulator use that convention, while native physical zero/sign still needs validation.

Private images, profiles, snapshots and exports belong under ignored `experiments/photo-zone-runs/`. The server binds loopback and serves only prototype assets. It does not publish a directory of photos/maps.

## What is established

The synthetic workflow exercises marker detection, camera-to-map composition, floor-ray intersections and export through the same pipeline as real photos. It does not establish physical accuracy. A real calibrated trial still needs the actual camera inputs, measured reference transform tied to the robot's pose origin, and matched stationary evidence. Arbitrary-zone execution and minimum dimensions remain unsupported/unknown in the current gateway; the exported rectangle is a proposal, not a cleaning command.

On 2026-11-04, the prototype's 10 Python HTTP/snapshot tests and 12 Node UI/state tests passed, including synthetic HTTP alignment/export, docked/uncertain-motion rejection, PNG EXIF rejection and stale-photo capture invalidation. Node UI tests use browser mocks. Actual browser visual checks were blocked by the available browser tool's access gate; no visual correctness or real-camera accuracy is claimed.
