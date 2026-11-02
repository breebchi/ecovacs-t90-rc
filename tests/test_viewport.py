"""Run the browser viewport-transform tests under Node.

`web/viewport.js` is shared by the UI and these tests, so the forward/inverse pair that
turns a canvas click into a millimetre target is exercised directly. Node is not a runtime
dependency of the gateway; the test is skipped when it is not installed.
"""

from __future__ import annotations

import shutil
import subprocess
import unittest
from pathlib import Path

NODE = shutil.which("node")
TEST_FILE = Path(__file__).with_name("viewport.test.js")


def node_major(node: str) -> int:
    """The node:test runner used by viewport.test.js needs Node 18+."""
    try:
        result = subprocess.run(
            [node, "--version"], capture_output=True, text=True, timeout=10
        )
    except (OSError, subprocess.TimeoutExpired):
        return 0
    value = result.stdout.strip().lstrip("v").split(".", 1)[0]
    return int(value) if value.isdigit() else 0


class ViewportTransformTests(unittest.TestCase):
    @unittest.skipIf(NODE is None, "Node.js is not installed; the viewport module is browser code")
    def test_viewport_module_under_node(self) -> None:
        if node_major(NODE) < 18:
            self.skipTest(f"Node at {NODE} is older than 18 (no node:test runner)")
        result = subprocess.run(
            [NODE, "--test", str(TEST_FILE)],
            capture_output=True,
            text=True,
            timeout=60,
            cwd=TEST_FILE.parent,
        )
        self.assertEqual(result.returncode, 0, f"{result.stdout}\n{result.stderr}")
