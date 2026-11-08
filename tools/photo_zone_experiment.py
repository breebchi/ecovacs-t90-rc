#!/usr/bin/env python3
# /// script
# requires-python = ">=3.12"
# dependencies = ["opencv-python-headless==5.0.0.93"]
# ///
"""Offline photo/floor experiment. Never connects to or commands a robot."""

import argparse
import csv
import json
import math
from pathlib import Path
import shutil
import sys

import cv2
import numpy as np


def pair(value, label):
    if (not isinstance(value, list) or len(value) != 2
            or any(type(v) not in (int, float) or not math.isfinite(v) for v in value)):
        raise ValueError(f"{label} must contain two finite numbers")
    return value


def score_capture(data):
    if (not isinstance(data, dict) or data.get("schema_version") != 1
            or data.get("floor_frame") != "local-floor-mm"):
        raise ValueError("expected schema_version 1 and local-floor-mm frame")
    if not isinstance(data.get("run_id"), str) or not data["run_id"].strip():
        raise ValueError("run_id must be nonempty")
    limit = data.get("max_error_mm")
    if type(limit) not in (float, int) or not math.isfinite(limit) or limit <= 0:
        raise ValueError("max_error_mm must be finite and positive")
    image = data.get("image")
    if not isinstance(image, dict) or any(
        type(image.get(key)) is not int or image[key] <= 0 for key in ("width", "height")
    ):
        raise ValueError("image width and height must be positive integers")
    points = data.get("points")
    if not isinstance(points, list) or len(points) < 8:
        raise ValueError("need four calibration points and at least four independent checks")
    ids, pixels, floor = set(), set(), set()
    for point in points:
        if not isinstance(point, dict):
            raise ValueError("each point must be an object")
        label = point.get("id")
        if not isinstance(label, str) or not label.strip() or label in ids:
            raise ValueError("point IDs must be nonempty and distinct")
        if point.get("role") not in ("calibration", "check"):
            raise ValueError(f"{label}: role must be calibration or check")
        pixel = pair(point.get("pixel"), f"{label} pixel")
        xy = pair(point.get("floor_mm"), f"{label} floor_mm")
        if not (0 <= pixel[0] < image["width"] and 0 <= pixel[1] < image["height"]):
            raise ValueError(f"{label}: pixel is outside the original image")
        if tuple(pixel) in pixels or tuple(xy) in floor:
            raise ValueError("pixel and floor coordinates must be distinct, including checks")
        ids.add(label)
        pixels.add(tuple(pixel))
        floor.add(tuple(xy))
    calibration = [p for p in points if p["role"] == "calibration"]
    checks = [p for p in points if p["role"] == "check"]
    if len(calibration) != 4 or len(checks) < 4:
        raise ValueError("need exactly four calibration points and at least four checks")
    source = np.array([p["pixel"] for p in calibration], dtype=np.float32)
    target = np.array([p["floor_mm"] for p in calibration], dtype=np.float32)
    if any(not np.isfinite(a).all() or not cv2.isContourConvex(a)
           or abs(cv2.contourArea(a)) < 1 for a in (source, target)):
        raise ValueError("calibration must be a convex quadrilateral in matching perimeter order")
    # shortcut: one planar transform without lens correction; use calibrated rays for later pose experiments.
    transform = cv2.getPerspectiveTransform(source, target)
    if not np.isfinite(transform).all() or np.linalg.matrix_rank(transform) < 3:
        raise ValueError("calibration is singular")
    reference_sign = float(transform[2] @ [*source[0], 1])
    results = []
    for point in checks:
        projected = transform @ [*point["pixel"], 1]
        if abs(projected[2]) < 1e-9 or projected[2] * reference_sign <= 0:
            raise ValueError(f"{point['id']}: projection reaches or crosses the horizon")
        predicted = projected[:2] / projected[2]
        error = math.dist(predicted, point["floor_mm"])
        if not np.isfinite(predicted).all() or not math.isfinite(error):
            raise ValueError(f"{point['id']}: projection is not finite")
        results.append({"id": point["id"], "predicted_mm": predicted.tolist(),
                        "measured_mm": point["floor_mm"], "error_mm": error,
                        "outside_calibration": cv2.pointPolygonTest(
                            source, tuple(map(float, point["pixel"])), False) < 0})
    maximum = max(p["error_mm"] for p in results)
    return {"schema_version": 1, "run_id": data["run_id"],
            "floor_frame": data["floor_frame"], "image": image,
            "metadata": data.get("metadata", {}), "opencv_version": cv2.__version__,
            "numpy_version": np.__version__,
            "homography_pixel_to_local_mm": transform.tolist(), "checks": results,
            "max_error_mm": maximum,
            "rmse_mm": math.sqrt(sum(p["error_mm"] ** 2 for p in results) / len(results)),
            "screen_limit_mm": limit, "sample_screen_pass": maximum <= limit,
            "scope": "Independent point errors in this local floor frame only; not robot-map accuracy or cleaning coverage."}


def prepare(destination):
    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=False)
    shutil.copyfile(Path(__file__).with_name("photo_zone_annotator.html"),
                    destination / "annotator.html")
    locations = [(0, 0), (1000, 0), (1000, 1000), (0, 1000),
                 (250, 250), (750, 250), (750, 750), (250, 750)]
    template = {
        "schema_version": 1, "run_id": "", "floor_frame": "local-floor-mm",
        "max_error_mm": 100, "image": {"name": "", "width": 0, "height": 0},
        "metadata": {"device": "", "notes": "Record actual measured coordinates, lens height, distance, light and failures."},
        "points": [{"id": chr(65 + i), "role": "calibration" if i < 4 else "check",
                    "pixel": None, "floor_mm": list(xy)} for i, xy in enumerate(locations)],
    }
    (destination / "capture-template.json").write_text(json.dumps(template, indent=2) + "\n")
    with (destination / "session.csv").open("w", newline="") as handle:
        csv.writer(handle).writerow(["run_id", "experiment", "attempted_at", "device",
                                   "distance_mm", "lens_height_mm", "view", "lighting",
                                   "setup_seconds", "status", "failure_reason",
                                   "capture_file", "report_file", "notes"])
    dictionary = cv2.aruco.getPredefinedDictionary(cv2.aruco.DICT_6X6_250)
    marker = cv2.aruco.generateImageMarker(dictionary, 0, 8)
    preview = cv2.copyMakeBorder(cv2.resize(marker, (800, 800), interpolation=cv2.INTER_NEAREST),
                                100, 100, 100, 100, cv2.BORDER_CONSTANT, value=255)
    if not cv2.imwrite(str(destination / "reference-marker.png"), preview):
        raise OSError("could not save marker preview")
    cells = "".join(f'<rect x="{55 + x * 12.5}" y="{40 + y * 12.5}" width="12.5" height="12.5"/>'
                    for y in range(8) for x in range(8) if marker[y, x] == 0)
    svg = f'''<svg xmlns="http://www.w3.org/2000/svg" width="210mm" height="297mm" viewBox="0 0 210 297">
<rect width="210" height="297" fill="white"/>
<g font-family="sans-serif" font-size="5"><text x="15" y="18">Photo zone experiment reference</text>
<text x="15" y="27">ArUco DICT_6X6_250 / ID 0 / black square 100 mm</text></g>
<g fill="black">{cells}</g>
<path d="M55 160h100 M55 156v8 M155 156v8" fill="none" stroke="black" stroke-width="0.5"/>
<g font-family="sans-serif" font-size="4"><text x="55" y="173">Print-check ruler: 100 mm</text>
<text x="15" y="193">Print at 100% / actual size. Disable fit-to-page.</text>
<text x="15" y="202">Measure both ruler and black square before use.</text>
<text x="15" y="211">PNG is a preview, not a physical-size print target.</text>
<text x="15" y="220">Marker pose and robot-map registration are not implemented.</text></g></svg>'''
    (destination / "reference-marker.svg").write_text(svg + "\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    setup = commands.add_parser("prepare", help="create a new private experiment workspace")
    setup.add_argument("directory", type=Path)
    score = commands.add_parser("score", help="score independent checks in an annotated photo")
    score.add_argument("capture", type=Path)
    score.add_argument("--output", type=Path, help="create a new report; never overwrite")
    args = parser.parse_args()
    try:
        if args.command == "prepare":
            prepare(args.directory)
            print(f"Prepared {args.directory.resolve()}")
            return 0
        report = score_capture(json.loads(args.capture.read_text()))
        result = json.dumps(report, indent=2, allow_nan=False) + "\n"
        if args.output:
            with args.output.open("x") as handle:
                handle.write(result)
        else:
            print(result, end="")
        return 0 if report["sample_screen_pass"] else 1
    except (ValueError, OSError, cv2.error) as exc:
        print(f"Experiment error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
