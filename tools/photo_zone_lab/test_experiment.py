"""Run with the OpenCV environment specified in ../photo_zone_experiment.py."""

import copy
import importlib
import json
from pathlib import Path
import tempfile
import unittest

import cv2


def capture():
    def pixel(x, y):
        scale = 1 + 0.0002 * x + 0.0001 * y
        return [(1.2 * x + 0.1 * y + 100) / scale,
                (0.1 * x + 0.9 * y + 200) / scale]

    locations = [(0, 0), (1000, 0), (1000, 1000), (0, 1000),
                 (250, 250), (750, 250), (750, 750), (250, 750)]
    return {
        "schema_version": 1, "run_id": "synthetic-perspective",
        "floor_frame": "local-floor-mm", "max_error_mm": 100,
        "image": {"name": "synthetic.png", "width": 1600, "height": 1400},
        "metadata": {"device": "synthetic", "notes": "No physical evidence"},
        "points": [{"id": chr(65 + i),
                    "role": "calibration" if i < 4 else "check",
                    "pixel": pixel(x, y), "floor_mm": [x, y]}
                   for i, (x, y) in enumerate(locations)],
    }


class PhotoZoneExperimentTests(unittest.TestCase):
    def tool(self):
        self.assertTrue(Path("tools/photo_zone_experiment.py").is_file(),
                        "offline photo experiment tool is missing")
        return importlib.import_module("tools.photo_zone_experiment")

    def test_scores_independent_perspective_checks(self):
        result = self.tool().score_capture(capture())
        self.assertLess(result["max_error_mm"], 0.01)
        self.assertTrue(result["sample_screen_pass"])
        self.assertEqual(len(result["checks"]), 4)
        self.assertEqual(result["floor_frame"], "local-floor-mm")

    def test_bad_check_is_not_refitted_away(self):
        data = capture()
        data["points"][4]["pixel"][0] += 200
        result = self.tool().score_capture(data)
        self.assertFalse(result["sample_screen_pass"])
        self.assertGreater(result["max_error_mm"], 100)

    def test_calibration_cannot_be_reused_as_check(self):
        data = capture()
        data["points"][4]["floor_mm"] = data["points"][0]["floor_mm"]
        with self.assertRaisesRegex(ValueError, "distinct"):
            self.tool().score_capture(data)

    def test_rejects_collinear_or_crossed_calibration(self):
        for crossed in (False, True):
            with self.subTest(crossed=crossed):
                data = capture()
                if crossed:
                    data["points"][1], data["points"][2] = data["points"][2], data["points"][1]
                else:
                    for i in range(4):
                        data["points"][i]["pixel"] = [100 + 100 * i, 200]
                with self.assertRaisesRegex(ValueError, "convex"):
                    self.tool().score_capture(data)

    def test_rejects_incomplete_or_invalid_measurements(self):
        for path, value in [(("points", 4, "pixel"), None),
                            (("points", 4, "pixel"), [float("nan"), 20]),
                            (("points", 4, "pixel"), [-1, 20]),
                            (("points", 4, "floor_mm"), [True, 20]),
                            (("max_error_mm",), -1),
                            (("floor_frame",), "robot-map"),
                            (("run_id",), "")]:
            with self.subTest(path=path, value=value):
                data = copy.deepcopy(capture())
                target = data
                for key in path[:-1]:
                    target = target[key]
                target[path[-1]] = value
                with self.assertRaises(ValueError):
                    self.tool().score_capture(data)

    def test_prepare_marker_decodes_and_never_overwrites(self):
        with tempfile.TemporaryDirectory() as tmp:
            destination = Path(tmp) / "session"
            self.tool().prepare(destination)
            image = cv2.imread(str(destination / "reference-marker.png"))
            dictionary = cv2.aruco.getPredefinedDictionary(cv2.aruco.DICT_6X6_250)
            _, ids, _ = cv2.aruco.ArucoDetector(dictionary).detectMarkers(image)
            self.assertEqual(ids.reshape(-1).tolist(), [0])
            template = json.loads((destination / "capture-template.json").read_text())
            self.assertTrue(all(p["pixel"] is None for p in template["points"]))
            self.assertIn('width="210mm"', (destination / "reference-marker.svg").read_text())
            with self.assertRaises(FileExistsError):
                self.tool().prepare(destination)


if __name__ == "__main__":
    unittest.main()
