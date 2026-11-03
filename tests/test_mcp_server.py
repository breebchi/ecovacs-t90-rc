"""Unit and in-process protocol tests for the MCP bridge (`server.mcp_server`).

The MCP server is a second client of the gateway's HTTP seam, so this suite installs a
recording fake gateway client and never opens a network connection. (`GatewayClientTests`
does speak real HTTP, but only to a stdlib `ThreadingHTTPServer` bound to 127.0.0.1:0.)

What is pinned here, in the order the classes appear:

* `GatewayClient` - verbs, paths, query strings, JSON bodies, the 400/502/unreachable
  message shapes, and non-JSON answers, against a local recording HTTP server.
* `McpSettings` - the documented defaults and `ROBOT_MCP_*` parsing.
* `RobotTools` - every safety invariant: no HTTP on construction, dry-run sends nothing
  (and says exactly what it would send), `stop` always reaches the gateway, capability
  checks run before the command, motion waits are bounded and use the injected clock,
  validation messages are agent-readable, status/map payload shapes.
* MCP protocol over the real SDK client in-process: exactly the 14 tools, non-empty
  descriptions, documented parameter defaults, one `call_tool` round trip per tool, dry-run
  payloads, ToolError surfaces, and zero gateway calls during initialize/list.
* `POST /api/charge` - the new route maps to `hub.return_to_station()` and to 400/502.

SAFETY: nothing in this module contacts a robot or the real gateway. The `POST /api/charge`
tests drive the FastAPI route function against a `RobotHub` built on the repo's
`FakeDriver`.
"""

from __future__ import annotations

import asyncio
import copy
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fastapi import HTTPException  # noqa: E402

# Importing the API module runs load_env_file(), which fills os.environ from the repo .env.
# The unit suite must stay hermetic (test_env asserts on a clean environment), so snapshot
# the real process environment and restore it immediately after the import side effect.
_ENV_SNAPSHOT = dict(os.environ)
from server import main  # noqa: E402

os.environ.clear()
os.environ.update(_ENV_SNAPSHOT)

# server.main configures app logging at import time; the unit suite stays quiet.
import logging  # noqa: E402

logging.getLogger().setLevel(logging.WARNING)

from mcp import Client  # noqa: E402

from server.config import Settings  # noqa: E402
from server.hub import RobotHub  # noqa: E402
from server.mcp_server.config import McpSettings  # noqa: E402
from server.mcp_server.gateway import (  # noqa: E402
    GatewayClient,
    GatewayError,
    GatewayUnreachable,
)
from server.mcp_server.server import build_server  # noqa: E402
from server.mcp_server.tools import RobotToolError, RobotTools  # noqa: E402
from server.robot import (  # noqa: E402
    CleaningCapabilities,
    MotionCapabilities,
    RobotCapabilities,
    StationCapabilities,
)
from support import FakeDriver  # noqa: E402

#: The tool names the contract fixes; any rename breaks every MCP host's allow-list.
EXPECTED_TOOLS = frozenset(
    {
        "robot_status",
        "robot_map",
        "robot_connect",
        "robot_move",
        "robot_turn",
        "robot_stop",
        "robot_goto",
        "robot_clean_rooms",
        "robot_set_work_mode",
        "robot_start_clean",
        "robot_return_to_station",
        "robot_raw",
        "robot_settle",
        "robot_wait_for_idle",
    }
)

#: Every command tool except `robot_stop` must be dry-run gated. `robot_connect` is included
#: because it is a POST; the safety invariant says *every* command tool.
DRY_RUN_GATED = ("robot_move", "robot_turn", "robot_goto", "robot_clean_rooms",
                 "robot_set_work_mode", "robot_start_clean", "robot_return_to_station",
                 "robot_raw", "robot_connect")


# ======================================================================================
# canned gateway payloads (captured from a simulated gateway, trimmed to what tools read)
# ======================================================================================
def connected_state() -> dict[str, Any]:
    """`GET /api/state` for a connected, simulated T90-like robot, idle and mapped."""
    return {
        "connected": True,
        "simulated": True,
        "device": {
            "brand": "ecovacs",
            "did": "sim-00000000",
            "name": "DEEBOT T90 PRO OMNI (simulated)",
            "class": "twunby",
            "model": "SIMULATED",
            "profile": "t90",
            "profile_label": "Ecovacs T90 (measured)",
            "protocol": "ecovacs-ngiot-v2",
            "profile_supported": True,
            "profile_verified": True,
        },
        "battery": 88,
        "state": "idle",
        "activity": {
            "available": True,
            "robot": {
                "state": "idle",
                "detail": None,
                "since": 1793656698.748329,
                "at_station": False,
                "stats": None,
                "error": None,
            },
            "station": {"state": "idle", "since": 1793656698.74839},
            "history": [
                {"ts": 1793656698.0, "who": "robot", "state": "idle", "detail": None},
                {"ts": 1793656600.0, "who": "robot", "state": "cleaning", "detail": "auto"},
                {"ts": 1793656500.0, "who": "robot", "state": "returning", "detail": None},
            ],
            "updated": 1793656698.74839,
        },
        "work_mode": "vacuum",
        "position": {"x": 2000, "y": 3000, "a": 90},
        "station": {"x": 700, "y": 5100, "a": 0},
        "rooms": [1, 2],
        "map": {
            "mid": "1000000001",
            "name": "Simulated map",
            "angle_deg": 0,
            "loaded": True,
            "rooms": 2,
            "bounds": {
                "min_x": 0,
                "min_y": 0,
                "max_x": 8000,
                "max_y": 6000,
                "width": 8000,
                "height": 6000,
                "units": "mm",
            },
            "error": None,
        },
        "driving": None,
        "error": None,
        "limits": {
            "watchdog_ms": 1500,
            "min_move_interval_ms": 250,
            "pulse_gap_ms": 5500,
            "turn_rate_deg_s": 51.4,
            "turn_step_deg": 45.0,
        },
        "capabilities": {
            "drive": {
                "acts": ["backward", "forward", "stop", "turnAround", "turnLeft", "turnRight"],
                "style": "pulse",
                "pulse_gap_ms": 5500,
                "min_interval_ms": 250,
                "turn": {
                    "style": "hold",
                    "rate_deg_s": 51.4,
                    "steps_deg": [15.0, 30.0, 45.0, 90.0, 180.0],
                },
            },
            "cleaning": {
                "work_modes": ["vacuum", "mop", "vacuumAndMop", "mopAfterVacuum"],
                "clean_types": ["auto", "spot", "rooms"],
                "room_count_max": 5,
            },
            "station": {"available": True},
            "map": {"available": True, "units": "mm", "rooms": True},
            "raw_commands": True,
        },
        "log": [],
    }


def disconnected_state() -> dict[str, Any]:
    """The minimal `GET /api/state` body while the gateway is up without a robot session."""
    return {"connected": False, "simulated": False, "device": {}, "log": []}


def map_payload() -> dict[str, Any]:
    """`GET /api/map` for a loaded floorplan with two rooms."""
    return {
        "connected": True,
        "map": {
            "mid": "1000000001",
            "name": "Simulated map",
            "angle_deg": 0,
            "units": "mm",
            "revision": {"mid": "1000000001", "backup_id": "42", "mts": 1700000000},
            "bounds": {
                "min_x": 0,
                "min_y": 0,
                "max_x": 8000,
                "max_y": 6000,
                "width": 8000,
                "height": 6000,
                "units": "mm",
            },
            "rooms": [
                {"id": 1, "name": "Living room", "center_x_mm": 2000, "center_y_mm": 3000},
                {"id": 2, "name": "Kitchen", "center_x_mm": 5800, "center_y_mm": 3000},
            ],
            "layers": {
                "outline": [
                    {
                        "id": "0",
                        "closed": False,
                        "points": [
                            {"x": 0, "y": 0},
                            {"x": 8000, "y": 6000},
                        ],
                    }
                ],
                "room": [
                    {
                        "id": "1",
                        "room_id": 1,
                        "closed": True,
                        "points": [{"x": 400, "y": 400}],
                    }
                ],
                "blockline": [],
            },
        },
    }


def not_loaded_map_payload(error: str = "this robot has no floorplan") -> dict[str, Any]:
    """`GET /api/map` while no floorplan is available: data, not an error."""
    return {"connected": True, "map": None, "error": error}


def state_with(**changes: Any) -> dict[str, Any]:
    """A connected state with capability fields overridden, for gating tests.

    Keyword names are the capability fields: ``drive_acts``, ``turn_style``,
    ``turn_acts``, ``clean_types``, ``work_modes``, ``room_count_max``,
    ``station_available``, ``raw_commands``. Values are copied so tests cannot leak state.
    """
    state = connected_state()
    caps = state["capabilities"]
    if "drive_acts" in changes:
        caps["drive"]["acts"] = list(changes["drive_acts"])
    if "turn_style" in changes:
        caps["drive"]["turn"]["style"] = changes["turn_style"]
    if "clean_types" in changes:
        caps["cleaning"]["clean_types"] = list(changes["clean_types"])
    if "work_modes" in changes:
        caps["cleaning"]["work_modes"] = list(changes["work_modes"])
    if "room_count_max" in changes:
        caps["cleaning"]["room_count_max"] = int(changes["room_count_max"])
    if "station_available" in changes:
        caps["station"]["available"] = bool(changes["station_available"])
    if "raw_commands" in changes:
        caps["raw_commands"] = bool(changes["raw_commands"])
    return state


# ======================================================================================
# fake clock / fake gateway client
# ======================================================================================
class FakeClock:
    """Injectable time for settle/wait tests: sleeping advances the clock instantly.

    The settle logic uses >= 0.5 s of quiet and a 1.5 s motion grace window, so a real
    clock would make every motion test slow; this fake keeps the same assertions fast.
    """

    def __init__(self, start: float = 100.0) -> None:
        self.now = start
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class FakeGatewayClient:
    """A duck-typed `GatewayClient` that records calls and serves canned payloads.

    Production code only ever calls the methods below; this fake reacts like the gateway
    would (a drive changes the pose, a clean sets the state, and so on), so the tools can
    be tested end-to-end without HTTP. `fail` maps a method name to an exception instance
    that the next call raises. `frames` makes `get_state()` replay a list of states (last
    one repeats) for polling tests; `state_factory` takes the read index instead.
    """

    COMMANDS = frozenset(
        {
            "connect",
            "disconnect",
            "stop",
            "drive",
            "turn",
            "goto",
            "rooms",
            "set_mode",
            "start_clean",
            "return_to_station",
            "raw",
        }
    )
    READS = frozenset({"get_state", "get_map", "get_brands"})

    def __init__(
        self,
        *,
        state: dict[str, Any] | None = None,
        map_body: dict[str, Any] | None = None,
    ) -> None:
        self.state: dict[str, Any] = copy.deepcopy(
            state if state is not None else connected_state()
        )
        self.map_body: dict[str, Any] = copy.deepcopy(
            map_body if map_body is not None else map_payload()
        )
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
        self.fail: dict[str, Exception] = {}
        self.frames: list[dict[str, Any]] | None = None
        self.state_factory: Any = None
        self.frame_index = 0
        self.state_reads = 0
        #: When true, a drive leaves `driving` set forever (simulates a never-settling robot).
        self.sticky_driving = False

    # -- plumbing ------------------------------------------------------------------
    def _record(self, name: str, args: tuple[Any, ...], kwargs: dict[str, Any]) -> None:
        self.calls.append((name, args, kwargs))
        failure = self.fail.get(name)
        if failure is not None:
            raise failure

    def names(self) -> list[str]:
        return [name for name, _, _ in self.calls]

    def command_names(self) -> list[str]:
        return [name for name in self.names() if name in self.COMMANDS]

    def kwargs_of(self, name: str) -> list[dict[str, Any]]:
        return [kwargs for called, _, kwargs in self.calls if called == name]

    def args_of(self, name: str) -> list[tuple[Any, ...]]:
        return [args for called, args, _ in self.calls if called == name]

    def clear(self) -> None:
        self.calls.clear()

    # -- reads ---------------------------------------------------------------------
    def get_state(self) -> dict[str, Any]:
        self._record("get_state", (), {})
        self.state_reads += 1
        if self.state_factory is not None:
            return copy.deepcopy(self.state_factory(self.state_reads - 1))
        if self.frames is not None:
            index = min(self.frame_index, len(self.frames) - 1)
            self.frame_index += 1
            return copy.deepcopy(self.frames[index])
        return copy.deepcopy(self.state)

    def get_map(self, *, refresh: bool = False) -> dict[str, Any]:
        self._record("get_map", (), {"refresh": refresh})
        return copy.deepcopy(self.map_body)

    def get_brands(self) -> dict[str, Any]:
        self._record("get_brands", (), {})
        return {"brands": []}

    # -- commands (mirror the gateway's effect on state) ---------------------------
    def connect(self) -> dict[str, Any]:
        self._record("connect", (), {})
        if not self.state.get("connected"):
            self.state = connected_state()
        return {"ok": True, "device": self.state.get("device", {})}

    def disconnect(self) -> dict[str, Any]:
        self._record("disconnect", (), {})
        return {"ok": True}

    def stop(self) -> dict[str, Any]:
        self._record("stop", (), {})
        self.state["driving"] = None
        return {"ok": True, "stopped": True}

    def drive(self, act: str, pulses: int = 1) -> dict[str, Any]:
        self._record("drive", (act, pulses), {})
        if self.sticky_driving:
            self.state["driving"] = act
        else:
            position = dict(self.state.get("position") or {"x": 0, "y": 0, "a": 0})
            position["y"] = position.get("y", 0) + (1000 if act == "forward" else -400)
            self.state["position"] = position
            self.state["driving"] = None
        return {"ok": True, "pulses": pulses}

    def turn(self, direction: str, degrees: float = 45.0) -> dict[str, Any]:
        self._record("turn", (direction, degrees), {})
        position = dict(self.state.get("position") or {"x": 0, "y": 0, "a": 0})
        delta = float(degrees) if direction == "left" else -float(degrees)
        position["a"] = (position.get("a") or 0) + delta
        self.state["position"] = position
        return {"ok": True, "direction": direction, "degrees": degrees}

    def goto(self, x: int, y: int) -> dict[str, Any]:
        self._record("goto", (x, y), {})
        position = dict(self.state.get("position") or {"x": 0, "y": 0, "a": 0})
        position.update({"x": int(x), "y": int(y)})
        self.state["position"] = position
        return {"ok": True}

    def rooms(self, rooms: list[int], count: int = 1) -> dict[str, Any]:
        self._record("rooms", (list(rooms), count), {})
        self.state["state"] = "cleaning"
        self.state["activity"]["robot"]["state"] = "cleaning"
        return {"ok": True}

    def set_mode(self, mode: str) -> dict[str, Any]:
        self._record("set_mode", (mode,), {})
        self.state["work_mode"] = mode
        return {"ok": True}

    def start_clean(self) -> dict[str, Any]:
        self._record("start_clean", (), {})
        self.state["state"] = "cleaning"
        self.state["activity"]["robot"]["state"] = "cleaning"
        return {"ok": True, "state": "cleaning"}

    def return_to_station(self) -> dict[str, Any]:
        self._record("return_to_station", (), {})
        station = self.state.get("station") or {"x": 0, "y": 0, "a": 0}
        self.state["position"] = dict(station)
        self.state["activity"]["robot"]["at_station"] = True
        return {"ok": True}

    def raw(self, rcp: str, body: Any = None) -> dict[str, Any]:
        self._record("raw", (rcp, body), {})
        return {"ok": True, "reply": {"ret": "ok", "body": {"code": 0}}}


# ======================================================================================
# GatewayClient: real HTTP against a local recording server
# ======================================================================================
class RecordingHandler(BaseHTTPRequestHandler):
    """Serve the plan stored on the server and record every request verbatim."""

    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return  # keep the unit output clean

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        self._serve()

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        self._serve()

    def _serve(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        raw_body = self.rfile.read(length) if length else b""
        try:
            parsed_body: Any = json.loads(raw_body) if raw_body else None
        except json.JSONDecodeError:
            parsed_body = raw_body.decode("utf-8", "replace")
        self.server.requests.append(  # type: ignore[attr-defined]
            {
                "method": self.command,
                "path": self.path,
                "headers": dict(self.headers),
                "body": parsed_body,
                "raw": raw_body,
            }
        )
        status, payload, delay = self.server.resolve(  # type: ignore[attr-defined]
            self.command, self.path
        )
        if delay:
            time.sleep(delay)
        if isinstance(payload, bytes):
            data = payload
        elif isinstance(payload, str):
            data = payload.encode("utf-8")
        else:
            data = json.dumps(payload).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass  # the client timed out on purpose


class GatewayHTTPFixture:
    """A real stdlib HTTP server on 127.0.0.1:0 with a per-(method, path) response plan."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.plan: dict[tuple[str, str], tuple[int, Any, float]] = {}
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), RecordingHandler)
        self._server.daemon_threads = True
        self._server.requests = self.requests  # type: ignore[attr-defined]
        self._server.resolve = self._resolve  # type: ignore[attr-defined]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def _resolve(self, method: str, path: str) -> tuple[int, Any, float]:
        return self.plan.get((method, path), (200, {"ok": True}, 0.0))

    @property
    def url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    def reply(self, method: str, path: str, status: int, payload: Any, *, delay: float = 0.0) -> None:
        self.plan[(method, path)] = (status, payload, delay)

    def last(self) -> dict[str, Any]:
        self.assert_had_requests()
        return self.requests[-1]

    def assert_had_requests(self) -> None:
        if not self.requests:
            raise AssertionError("the fake gateway did not receive any request")

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


class GatewayClientTests(unittest.TestCase):
    """The HTTP seam: verbs, paths/bodies, and the error-message contract."""

    def setUp(self) -> None:
        self.http = GatewayHTTPFixture()
        self.addCleanup(self.http.close)
        self.client = GatewayClient(self.http.url, timeout_s=2.0)

    @staticmethod
    def close_http_cause(context: Any) -> None:
        """Close the stdlib `HTTPError` the client chained, so unittest output is clean.

        `urllib.error.HTTPError` is a file-like response object; if the raised gateway error
        keeps it as `__cause__` and nothing closes it, garbage collection emits a
        ResourceWarning ("Implicitly cleaning up <HTTPError ...>"). The production code does
        not need the body after reading it; the test closes it explicitly.
        """
        cause = context.exception.__cause__
        while cause is not None:
            close = getattr(cause, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:  # noqa: BLE001 - cleanup must never mask the assertion
                    pass
            cause = cause.__cause__

    def test_get_state_decodes_json(self) -> None:
        body = connected_state()
        self.http.reply("GET", "/api/state", 200, body)
        self.assertEqual(self.client.get_state(), body)
        request = self.http.last()
        self.assertEqual((request["method"], request["path"]), ("GET", "/api/state"))

    def test_get_map_without_and_with_refresh(self) -> None:
        self.http.reply("GET", "/api/map", 200, map_payload())
        self.assertEqual(self.client.get_map(), map_payload())
        self.assertEqual(self.http.last()["path"], "/api/map")

        self.client.get_map(refresh=True)
        self.assertEqual(self.http.last()["path"], "/api/map?refresh=1")

    def test_get_brands(self) -> None:
        self.http.reply("GET", "/api/brands", 200, {"brands": [{"name": "ecovacs"}]})
        payload = self.client.get_brands()
        self.assertIn("ecovacs", json.dumps(payload))
        self.assertEqual(self.http.last()["path"], "/api/brands")

    def test_command_verbs_paths_and_bodies(self) -> None:
        cases = [
            ("connect", lambda: self.client.connect(), "POST", "/api/connect", None),
            ("disconnect", lambda: self.client.disconnect(), "POST", "/api/disconnect", None),
            ("stop", lambda: self.client.stop(), "POST", "/api/stop", None),
            ("start_clean", lambda: self.client.start_clean(), "POST", "/api/clean", None),
            (
                "return_to_station",
                lambda: self.client.return_to_station(),
                "POST",
                "/api/charge",
                None,
            ),
            ("drive", lambda: self.client.drive("forward", 3), "POST",
             "/api/drive/forward?pulses=3", None),
            ("turn", lambda: self.client.turn("left", 90.0), "POST", "/api/turn",
             {"direction": "left", "degrees": 90.0}),
            ("goto", lambda: self.client.goto(1500, -2500), "POST", "/api/goto",
             {"x": 1500, "y": -2500}),
            ("rooms", lambda: self.client.rooms([3, 7], 2), "POST", "/api/rooms",
             {"rooms": [3, 7], "count": 2}),
            ("set_mode", lambda: self.client.set_mode("mop"), "POST", "/api/mode",
             {"mode": "mop"}),
            ("raw", lambda: self.client.raw("getPos", ["deebotPos"]), "POST", "/api/raw",
             {"rcp": "getPos", "body": ["deebotPos"]}),
        ]
        for name, call, expected_method, expected_path, expected_body in cases:
            with self.subTest(command=name):
                self.http.requests.clear()
                payload = call()
                self.assertTrue(payload.get("ok", True))
                request = self.http.last()
                self.assertEqual(request["method"], expected_method)
                self.assertEqual(request["path"], expected_path)
                self.assertEqual(request["body"], expected_body)
                if expected_body is not None:
                    self.assertIn(
                        "application/json",
                        request["headers"].get("Content-Type", ""),
                        "a JSON command must declare Content-Type",
                    )

    def test_drive_path_quotes_the_act(self) -> None:
        self.client.drive("turnLeft", 1)
        self.assertEqual(self.http.last()["path"], "/api/drive/turnLeft?pulses=1")

    def test_get_state_on_a_booted_but_unconnected_gateway_is_not_an_error(self) -> None:
        body = disconnected_state()
        self.http.reply("GET", "/api/state", 200, body)
        self.assertEqual(self.client.get_state(), body)

    def test_base_url_trailing_slash_is_normalised(self) -> None:
        client = GatewayClient(self.http.url + "/", timeout_s=2.0)
        client.get_state()
        self.assertEqual(self.http.last()["path"], "/api/state")

    def test_400_maps_to_gateway_error_with_server_detail(self) -> None:
        detail = "work mode 'mop' is not supported by this robot (supported: ['vacuum'])"
        self.http.reply("POST", "/api/mode", 400, {"detail": detail})
        with self.assertRaises(GatewayError) as context:
            self.client.set_mode("mop")
        message = str(context.exception)
        self.assertIn("the gateway refused POST /api/mode", message)
        self.assertIn(detail, message)
        self.assertNotIsInstance(context.exception, GatewayUnreachable)
        self.close_http_cause(context)

    def test_502_maps_to_the_robot_link_failure_message(self) -> None:
        self.http.reply(
            "POST", "/api/drive/forward?pulses=1", 502, {"detail": "mqtt connection lost"}
        )
        with self.assertRaises(GatewayError) as context:
            self.client.drive("forward", 1)
        message = str(context.exception)
        self.assertIn("the robot link failed (HTTP 502) for POST /api/drive/forward", message)
        self.assertIn("mqtt connection lost", message)
        self.assertNotIsInstance(context.exception, GatewayUnreachable)
        self.close_http_cause(context)

    def test_other_status_maps_to_a_gateway_error(self) -> None:
        self.http.reply("GET", "/api/state", 500, {"detail": "boom"})
        with self.assertRaises(GatewayError) as context:
            self.client.get_state()
        self.assertIn("HTTP 500", str(context.exception))
        self.assertIn("boom", str(context.exception))
        self.close_http_cause(context)

    def test_error_body_without_detail_is_preserved(self) -> None:
        self.http.reply("POST", "/api/stop", 400, {"error": "no session"})
        with self.assertRaises(GatewayError) as context:
            self.client.stop()
        self.assertIn("no session", str(context.exception))
        self.close_http_cause(context)

    def test_non_json_error_body_is_reported(self) -> None:
        self.http.reply("POST", "/api/stop", 400, b"plain failure")
        with self.assertRaises(GatewayError) as context:
            self.client.stop()
        self.assertIn("plain failure", str(context.exception))
        self.close_http_cause(context)

    def test_malformed_json_200_is_unreachable(self) -> None:
        self.http.reply("GET", "/api/state", 200, b"this is not json")
        with self.assertRaises(GatewayUnreachable) as context:
            self.client.get_state()
        self.assertIn("not JSON", str(context.exception))

    def test_non_dict_json_is_wrapped_in_value(self) -> None:
        self.http.reply("GET", "/api/state", 200, [1, 2, 3])
        self.assertEqual(self.client.get_state(), {"value": [1, 2, 3]})

    def test_connection_refused_is_actionable(self) -> None:
        http = GatewayHTTPFixture()
        url = http.url
        http.close()
        client = GatewayClient(url, timeout_s=1.0)
        with self.assertRaises(GatewayUnreachable) as context:
            client.get_state()
        message = str(context.exception)
        self.assertIn(url, message)
        self.assertIn("Start it with ./start.sh", message)
        self.assertIn("ROBOT_MCP_GATEWAY_URL", message)
        self.assertIn("cannot reach the robot gateway", message)

    def test_timeout_is_unreachable(self) -> None:
        self.http.reply("GET", "/api/state", 200, {"connected": False}, delay=0.5)
        client = GatewayClient(self.http.url, timeout_s=0.15)
        with self.assertRaises(GatewayUnreachable) as context:
            client.get_state()
        self.assertIn("cannot reach", str(context.exception))


# === MORE TESTS BELOW ===


# ======================================================================================
# McpSettings: documented defaults and ROBOT_MCP_* parsing
# ======================================================================================
class McpSettingsTests(unittest.TestCase):
    """The bridge wiring must have working defaults and never mangle a URL."""

    ENV_KEYS = (
        "ROBOT_MCP_GATEWAY_URL",
        "ROBOT_MCP_DRY_RUN",
        "ROBOT_MCP_HTTP_TIMEOUT_S",
        "ROBOT_MCP_SETTLE_TIMEOUT_S",
        "ROBOT_MCP_POLL_INTERVAL_MS",
    )

    def _clean_env(self, **values: str):
        """Blank every ROBOT_MCP_* variable (blank means "use the default"), then set some."""
        blanked = {key: "" for key in self.ENV_KEYS}
        return mock.patch.dict(os.environ, {**blanked, **values})

    def test_documented_defaults(self) -> None:
        with self._clean_env():
            settings = McpSettings()
        self.assertEqual(settings.gateway_url, "http://127.0.0.1:8766")
        self.assertIs(settings.dry_run, False)
        self.assertEqual(settings.http_timeout_s, 10.0)
        self.assertEqual(settings.settle_timeout_s, 15.0)
        self.assertEqual(settings.poll_interval_s, 0.25)
        self.assertEqual(settings.gateway_port, 8766)

    def test_robot_mcp_env_parsing(self) -> None:
        with self._clean_env(
            ROBOT_MCP_GATEWAY_URL="http://127.0.0.1:9001/",
            ROBOT_MCP_DRY_RUN="yes",
            ROBOT_MCP_HTTP_TIMEOUT_S="2.5",
            ROBOT_MCP_SETTLE_TIMEOUT_S="3.5",
            ROBOT_MCP_POLL_INTERVAL_MS="100",
        ):
            settings = McpSettings()
        self.assertEqual(settings.gateway_url, "http://127.0.0.1:9001")  # trailing / stripped
        self.assertIs(settings.dry_run, True)
        self.assertEqual(settings.http_timeout_s, 2.5)
        self.assertEqual(settings.settle_timeout_s, 3.5)
        self.assertEqual(settings.poll_interval_s, 0.1)
        self.assertEqual(settings.gateway_port, 9001)

    def test_gateway_port_defaults_follow_the_scheme(self) -> None:
        self.assertEqual(McpSettings(gateway_url="http://robot.example").gateway_port, 80)
        self.assertEqual(McpSettings(gateway_url="https://robot.example").gateway_port, 443)

    def test_invalid_url_and_non_positive_timings_are_rejected(self) -> None:
        with self.assertRaises(ValueError):
            McpSettings(gateway_url="127.0.0.1:8766")
        with self.assertRaises(ValueError):
            McpSettings(http_timeout_s=0)
        with self.assertRaises(ValueError):
            McpSettings(settle_timeout_s=-1)
        with self.assertRaises(ValueError):
            McpSettings(poll_interval_s=0)

    def test_settings_are_frozen(self) -> None:
        with self.assertRaises(AttributeError):
            McpSettings().dry_run = True  # type: ignore[misc]


# ======================================================================================
# RobotTools: safety invariants, validation, motion waits, payload shapes
# ======================================================================================
#: The real unreachable message (pinned substrings below). Copied from GatewayClient so the
#: tests document the exact actionable wording an agent sees.
UNREACHABLE_MESSAGE = (
    "cannot reach the robot gateway at http://127.0.0.1:8766 (Connection refused). "
    "Start it with ./start.sh in the repository checkout (./start.sh --simulate for a fake "
    "robot), then check ROBOT_MCP_GATEWAY_URL."
)


class RobotToolsTestCase(unittest.TestCase):
    """Fixture helpers shared by the RobotTools test classes."""

    def make(
        self,
        *,
        state: dict[str, Any] | None = None,
        map_body: dict[str, Any] | None = None,
        dry_run: bool = False,
        settle_timeout_s: float = 5.0,
        poll_interval_s: float = 0.25,
    ) -> tuple[RobotTools, FakeGatewayClient]:
        fake = FakeGatewayClient(state=state, map_body=map_body)
        self.clock = FakeClock()
        settings = McpSettings(
            gateway_url="http://127.0.0.1:8766",
            dry_run=dry_run,
            http_timeout_s=1.0,
            settle_timeout_s=settle_timeout_s,
            poll_interval_s=poll_interval_s,
        )
        tools = RobotTools(
            fake, settings, sleep=self.clock.sleep, monotonic=self.clock.monotonic
        )
        return tools, fake

    def assert_no_command(self, fake: FakeGatewayClient) -> None:
        self.assertEqual(
            fake.command_names(),
            [],
            "a refused/previewed command must not reach the gateway",
        )


class RobotToolsSafetyTests(RobotToolsTestCase):
    """The non-negotiable rules: no surprise HTTP, dry-run sends nothing, stop always sends."""

    def test_construction_sends_no_http_request(self) -> None:
        _, fake = self.make()
        self.assertEqual(fake.calls, [])

    def test_read_tools_send_only_gets(self) -> None:
        tools, fake = self.make()
        tools.status()
        tools.map()
        self.assert_no_command(fake)
        self.assertTrue(set(fake.names()) <= {"get_state", "get_map"})

    def test_dry_run_never_sends_a_command(self) -> None:
        tools, fake = self.make(dry_run=True)
        tools.move("forward", 2)
        tools.turn("left", 45.0)
        tools.goto(100, 200)
        tools.clean_rooms([1], 1)
        tools.set_work_mode("mop")
        tools.start_clean()
        tools.return_to_station()
        tools.raw("getPos", ["deebotPos"])
        self.assert_no_command(fake)
        # Invariant: with every command dry-run, the bridge is read-only (GETs only).
        self.assertTrue(set(fake.names()) <= {"get_state"}, fake.names())

    def test_dry_run_payload_names_the_exact_request(self) -> None:
        cases = [
            (
                "robot_move",
                lambda tools: tools.move("forward", 2),
                "/api/drive/forward?pulses=2",
                None,
                {"direction": "forward", "pulses": 2},
            ),
            (
                "robot_turn",
                lambda tools: tools.turn("left", 45.0),
                "/api/turn",
                {"direction": "left", "degrees": 45.0},
                {"direction": "left", "degrees": 45.0},
            ),
            (
                "robot_goto",
                lambda tools: tools.goto(100, 200),
                "/api/goto",
                {"x": 100, "y": 200},
                {"target": {"x": 100, "y": 200}},
            ),
            (
                "robot_clean_rooms",
                lambda tools: tools.clean_rooms([1, 2], 2),
                "/api/rooms",
                {"rooms": [1, 2], "count": 2},
                {"rooms": [1, 2], "count": 2},
            ),
            (
                "robot_set_work_mode",
                lambda tools: tools.set_work_mode("mop"),
                "/api/mode",
                {"mode": "mop"},
                {"mode": "mop"},
            ),
            (
                "robot_start_clean",
                lambda tools: tools.start_clean(),
                "/api/clean",
                None,
                {},
            ),
            (
                "robot_return_to_station",
                lambda tools: tools.return_to_station(),
                "/api/charge",
                None,
                {"at_station_before": False},
            ),
            (
                "robot_raw",
                lambda tools: tools.raw("getPos", ["deebotPos"]),
                "/api/raw",
                {"rcp": "getPos", "body": ["deebotPos"]},
                {},
            ),
        ]
        for name, call, expected_path, expected_body, extra_keys in cases:
            with self.subTest(tool=name):
                tools, fake = self.make(dry_run=True)
                result = call(tools)
                self.assertIs(result["dry_run"], True)
                self.assertIs(result["sent"], False)
                request = result["would_send"]
                self.assertEqual(request["method"], "POST")
                self.assertEqual(request["path"], expected_path)
                self.assertEqual(request["body"], expected_body)
                self.assertIn("ROBOT_MCP_DRY_RUN", result["note"])
                self.assert_no_command(fake)
                for key, value in extra_keys.items():
                    self.assertEqual(result.get(key), value)

    def test_connect_is_dry_run_gated_too(self) -> None:
        tools, fake = self.make(dry_run=True)
        result = tools.connect()
        self.assertIs(result["dry_run"], True)
        self.assertEqual(result["would_send"]["path"], "/api/connect")
        self.assert_no_command(fake)

    def test_stop_always_sends_even_in_dry_run(self) -> None:
        tools, fake = self.make(dry_run=True)
        result = tools.stop()
        self.assertIs(result["stopped"], True)
        self.assertIs(result["ok"], True)
        self.assertEqual(fake.command_names(), ["stop"])

    def test_stop_is_not_capability_gated(self) -> None:
        # A robot that declares no capabilities at all must still be stoppable.
        state = state_with(
            drive_acts=[],
            clean_types=[],
            work_modes=[],
            station_available=False,
            raw_commands=False,
        )
        tools, fake = self.make(state=state)
        result = tools.stop()
        self.assertIs(result["stopped"], True)
        self.assertEqual(fake.command_names(), ["stop"])

    def test_stop_failure_says_the_robot_may_still_be_moving(self) -> None:
        tools, fake = self.make()
        fake.fail["stop"] = GatewayUnreachable(UNREACHABLE_MESSAGE)
        with self.assertRaises(RobotToolError) as context:
            tools.stop()
        message = str(context.exception)
        self.assertIn("may still be moving", message)
        self.assertIn("cannot reach the robot gateway", message)

    def test_stop_is_reported_sent_even_if_the_follow_up_read_fails(self) -> None:
        # The POST went out; a failed status read must not turn that into an error.
        tools, fake = self.make()
        fake.fail["get_state"] = GatewayError("state read failed")
        result = tools.stop()
        self.assertIs(result["stopped"], True)
        self.assertEqual(fake.command_names(), ["stop"])

    def test_status_unreachable_error_is_actionable(self) -> None:
        tools, fake = self.make()
        fake.fail["get_state"] = GatewayUnreachable(UNREACHABLE_MESSAGE)
        with self.assertRaises(GatewayError) as context:
            tools.status()
        self.assertIn("http://127.0.0.1:8766", str(context.exception))
        self.assertIn("./start.sh", str(context.exception))

    def test_gateway_error_detail_is_preserved(self) -> None:
        tools, fake = self.make()
        fake.fail["drive"] = GatewayError(
            "the gateway refused POST /api/drive/backward: this robot does not support "
            "'backward'"
        )
        with self.assertRaises(GatewayError) as context:
            tools.move("forward")
        self.assertIn("the gateway refused POST /api/drive/backward", str(context.exception))

    def test_disconnected_gateway_is_a_hint_not_an_error(self) -> None:
        tools, fake = self.make(state=disconnected_state())
        result = tools.status()
        self.assertIs(result["connected"], False)
        self.assertIn("robot_connect", result["hint"])
        self.assertEqual(result["gateway"]["url"], "http://127.0.0.1:8766")
        self.assertIs(result["gateway"]["reachable"], True)
        # No capability-gating data without a robot session.
        self.assertNotIn("capabilities", result)

    def test_status_never_echoes_credentials(self) -> None:
        # The bridge only reads ROBOT_MCP_*/LOG_LEVEL, but pin that a credential in the
        # environment cannot leak into an agent-facing payload.
        with mock.patch.dict(os.environ, {"ECOVACS_PASSWORD": "hunter2-secret"}):
            tools, _ = self.make()
            payload = json.dumps(tools.status())
        self.assertNotIn("hunter2-secret", payload)

    def test_command_requires_a_connected_session(self) -> None:
        tools, fake = self.make(state=disconnected_state())
        with self.assertRaises(RobotToolError) as context:
            tools.move("forward")
        self.assertIn("not connected", str(context.exception))
        self.assertIn("robot_connect", str(context.exception))
        self.assert_no_command(fake)


class RobotToolsValidationTests(RobotToolsTestCase):
    """Bad arguments fail locally with an agent-readable message, before any command."""

    def test_argument_validation(self) -> None:
        cases = [
            ("move_direction", lambda tools: tools.move("sideways"), "direction"),
            ("move_pulses_low", lambda tools: tools.move("forward", 0), "pulses"),
            ("move_pulses_high", lambda tools: tools.move("forward", 11), "pulses"),
            ("turn_direction", lambda tools: tools.turn("up"), "direction"),
            ("turn_degrees_low", lambda tools: tools.turn("left", 0), "degrees"),
            ("turn_degrees_high", lambda tools: tools.turn("left", 361), "degrees"),
            ("goto_x", lambda tools: tools.goto("abc", 0), "x"),  # type: ignore[arg-type]
            ("goto_y", lambda tools: tools.goto(0, None), "y"),  # type: ignore[arg-type]
            ("rooms_empty", lambda tools: tools.clean_rooms([]), "at least one"),
            ("rooms_negative", lambda tools: tools.clean_rooms([-1]), "negative"),
            ("rooms_count_low", lambda tools: tools.clean_rooms([1], 0), "count"),
            ("rooms_count_high", lambda tools: tools.clean_rooms([1], 6), "count"),
            ("raw_empty", lambda tools: tools.raw(""), "rcp"),
            ("settle_timeout_low", lambda tools: tools.settle(0), "timeout_s"),
            ("wait_timeout_low", lambda tools: tools.wait_for_idle(0), "timeout_s"),
        ]
        for name, call, needle in cases:
            with self.subTest(case=name):
                tools, fake = self.make()
                with self.assertRaises(RobotToolError) as context:
                    call(tools)
                self.assertIn(needle, str(context.exception))
                self.assert_no_command(fake)

    def test_capability_violations_fail_before_the_http_call(self) -> None:
        cases = [
            (
                "move_backward_unsupported",
                state_with(drive_acts=["forward", "stop"]),
                lambda tools: tools.move("backward"),
                "backward",
            ),
            (
                "turn_left_unsupported",
                state_with(drive_acts=["forward", "stop"]),
                lambda tools: tools.turn("left"),
                "turn left",
            ),
            (
                "turn_style_none",
                state_with(turn_style="none"),
                lambda tools: tools.turn("left"),
                "cannot turn",
            ),
            (
                "goto_without_spot_clean",
                state_with(clean_types=["auto"]),
                lambda tools: tools.goto(0, 0),
                "point",
            ),
            (
                "rooms_without_room_clean",
                state_with(clean_types=["auto"]),
                lambda tools: tools.clean_rooms([1]),
                "rooms",
            ),
            (
                "mode_not_declared",
                state_with(work_modes=["vacuum"]),
                lambda tools: tools.set_work_mode("mop"),
                "mop",
            ),
            (
                "start_clean_without_auto",
                state_with(clean_types=["rooms"]),
                lambda tools: tools.start_clean(),
                "automatic",
            ),
            (
                "station_unavailable",
                state_with(station_available=False),
                lambda tools: tools.return_to_station(),
                "station",
            ),
            (
                "raw_without_capability",
                state_with(raw_commands=False),
                lambda tools: tools.raw("getPos"),
                "raw",
            ),
        ]
        for name, state, call, needle in cases:
            with self.subTest(case=name):
                tools, fake = self.make(state=state)
                with self.assertRaises(RobotToolError) as context:
                    call(tools)
                self.assertIn(needle, str(context.exception).lower())
                self.assert_no_command(fake)


class RobotToolsMotionTests(RobotToolsTestCase):
    """Motion tools wait out the pulse/hold and report what actually happened."""

    def test_move_reports_the_measured_movement(self) -> None:
        tools, fake = self.make(settle_timeout_s=3.0)
        result = tools.move("forward", 2)
        self.assertIs(result["ok"], True)
        self.assertEqual(result["direction"], "forward")
        self.assertEqual(result["pulses"], 2)
        self.assertIs(result["settled"], True)
        self.assertEqual(result["position"]["y"], 4000)
        self.assertEqual(result["moved"]["dx"], 0)
        self.assertEqual(result["moved"]["dy"], 1000)
        self.assertEqual(result["moved"]["distance_mm"], 1000)
        self.assertGreater(len(self.clock.sleeps), 0, "the wait must poll with the injected sleep")
        self.assertEqual(fake.command_names(), ["drive"])
        self.assertEqual(fake.args_of("drive")[0][:2], ("forward", 2))
        self.assertIn("pulse", result["note"].lower())

    def test_move_never_double_sends_when_the_robot_keeps_moving(self) -> None:
        tools, fake = self.make(settle_timeout_s=2.0)
        fake.sticky_driving = True
        result = tools.move("forward", 1)
        self.assertIs(result["settled"], False)
        self.assertEqual(fake.command_names(), ["drive"], "exactly one pulse command")
        self.assertIn("still moving", result["note"].lower())

    def test_turn_reports_heading_before_and_after(self) -> None:
        tools, fake = self.make(settle_timeout_s=3.0)
        result = tools.turn("left", 45.0)
        self.assertIs(result["ok"], True)
        self.assertEqual(result["heading_before"], 90)
        self.assertEqual(result["heading_after"], 135)
        self.assertEqual(result["turned_deg"], 45.0)
        self.assertIs(result["settled"], True)
        self.assertEqual(fake.command_names(), ["turn"])
        self.assertEqual(fake.args_of("turn")[0], ("left", 45.0))

    def test_heading_delta_wraps_around_north(self) -> None:
        state = connected_state()
        state["position"]["a"] = 350
        tools, fake = self.make(state=state)
        # Simulate the robot reporting 10 degrees after a +20 degree turn.
        original = fake.turn

        def turn_wrap(direction: str, degrees: float = 45.0) -> dict[str, Any]:
            result = original(direction, degrees)
            fake.state["position"]["a"] = 10
            return result

        fake.turn = turn_wrap  # type: ignore[method-assign]
        result = tools.turn("left", 20.0)
        self.assertEqual(result["turned_deg"], 20.0)


class RobotToolsWaitTests(RobotToolsTestCase):
    """Settle/wait poll with the injected clock, never raise on timeout, cap the wait."""

    def test_settle_returns_at_once_when_the_pose_is_stable(self) -> None:
        state = connected_state()
        tools, fake = self.make()
        fake.frames = [state]
        result = tools.settle(timeout_s=2.0)
        self.assertIs(result["settled"], True)
        self.assertGreaterEqual(result["waited_s"], 0.5)
        self.assertEqual(result["driving"], None)
        self.assertEqual(result["position"], {"x": 2000, "y": 3000, "a": 90})
        self.assertEqual(result["start_position"], {"x": 2000, "y": 3000, "a": 90})
        self.assertEqual(result["delta_mm"], 0)
        self.assertEqual(result["heading_change_deg"], 0)
        self.assertGreater(len(self.clock.sleeps), 0)
        self.assert_no_command(fake)

    def test_settle_measures_a_movement_that_finishes(self) -> None:
        before = connected_state()
        after = connected_state()
        after["position"] = {"x": 3000, "y": 3000, "a": 135}
        tools, fake = self.make()
        fake.frames = [before, after]
        result = tools.settle(timeout_s=2.0)
        self.assertIs(result["settled"], True)
        self.assertEqual(result["delta_mm"], 1000)
        self.assertEqual(result["heading_change_deg"], 45.0)

    def test_settle_timeout_returns_false_instead_of_raising(self) -> None:
        state = connected_state()
        state["driving"] = "forward"
        tools, fake = self.make()
        fake.frames = [state]
        result = tools.settle(timeout_s=2.0)
        self.assertIs(result["settled"], False)
        self.assertGreaterEqual(result["waited_s"], 2.0)
        self.assertEqual(result["driving"], "forward")

    def test_settle_timeout_while_the_pose_keeps_changing(self) -> None:
        def moving(index: int) -> dict[str, Any]:
            state = connected_state()
            state["position"] = {"x": 2000 + index * 100, "y": 3000, "a": 90}
            return state

        tools, fake = self.make()
        fake.state_factory = moving
        result = tools.settle(timeout_s=2.0)
        self.assertIs(result["settled"], False)
        self.assertGreater(result["waited_s"], 0)
        self.assertLessEqual(result["waited_s"], 2.1)

    def test_settle_timeout_accepts_the_documented_maximum(self) -> None:
        # 120 s is the hard maximum for settle; with a fake clock the 480 polls are instant.
        def moving(index: int) -> dict[str, Any]:
            state = connected_state()
            state["position"] = {"x": 2000 + index * 100, "y": 3000, "a": 90}
            return state

        tools, fake = self.make()
        fake.state_factory = moving
        result = tools.settle(timeout_s=120)
        self.assertIs(result["settled"], False)
        self.assertLessEqual(result["waited_s"], 120.5)
        self.assertGreaterEqual(result["waited_s"], 119.0)

    def test_settle_without_a_pose_is_not_called_settled(self) -> None:
        state = connected_state()
        state.pop("position")
        tools, fake = self.make()
        fake.frames = [state]
        result = tools.settle(timeout_s=2.0)
        self.assertIs(result["settled"], False)
        self.assertIsNone(result["position"])
        self.assertGreaterEqual(result["waited_s"], 2.0)
        self.assertIn("still", result["note"].lower())

    def test_wait_for_idle_returns_immediately_when_idle(self) -> None:
        tools, fake = self.make()
        result = tools.wait_for_idle(timeout_s=2.0)
        self.assertIs(result["idle"], True)
        self.assertEqual(result["state"], "idle")
        self.assertEqual(fake.command_names(), [])
        self.assertNotIn("timeout", result)

    def test_wait_for_idle_polls_until_the_clean_finishes(self) -> None:
        cleaning = connected_state()
        cleaning["state"] = "cleaning"
        tools, fake = self.make()
        fake.frames = [cleaning, cleaning, copy.deepcopy(connected_state())]
        result = tools.wait_for_idle(timeout_s=5.0)
        self.assertIs(result["idle"], True)
        self.assertGreaterEqual(result["waited_s"], 0.5)
        self.assertGreaterEqual(len(self.clock.sleeps), 2)

    def test_wait_for_idle_timeout_reports_state(self) -> None:
        cleaning = connected_state()
        cleaning["state"] = "cleaning"
        tools, fake = self.make()
        fake.frames = [cleaning]
        result = tools.wait_for_idle(timeout_s=1.0)
        self.assertIs(result["idle"], False)
        self.assertIs(result["timeout"], True)
        self.assertEqual(result["state"], "cleaning")
        self.assertGreaterEqual(result["waited_s"], 1.0)

    def test_wait_for_idle_waits_out_the_manual_driving_overlay(self) -> None:
        driving = connected_state()
        driving["driving"] = "forward"
        tools, fake = self.make()
        fake.frames = [driving]
        result = tools.wait_for_idle(timeout_s=1.0)
        self.assertIs(result["idle"], False)
        self.assertEqual(result["driving"], "forward")

    def test_wait_for_idle_accepts_the_documented_maximum(self) -> None:
        # 600 s is the hard maximum for the idle wait; the fake clock makes this instant.
        cleaning = connected_state()
        cleaning["state"] = "cleaning"
        tools, fake = self.make()
        fake.frames = [cleaning]
        result = tools.wait_for_idle(timeout_s=600)
        self.assertIs(result["idle"], False)
        self.assertIs(result["timeout"], True)
        self.assertLessEqual(result["waited_s"], 600.5)
        self.assertGreaterEqual(result["waited_s"], 599.0)


class ZeroMovementGateway(FakeGatewayClient):
    """A gateway whose drive is accepted but changes nothing (swallowed by the robot)."""

    def drive(self, act: str, pulses: int = 1) -> dict[str, Any]:
        self._record("drive", (act, pulses), {})
        self.state["error"] = "move: no reply from the robot (transport failure)"
        return {"ok": True, "pulses": pulses}


class RobotToolsTrackedMotionTests(RobotToolsTestCase):
    """The gateway's `state.motion` tracker keeps a command from being called settled early.

    On the measured T90 a move is acknowledged in ~100 ms and then drives for ~5 s with no
    state push. `robot_move`/`robot_settle`/`robot_wait_for_idle` must not trust a quiet
    cached pose while the gateway says a physical motion is still active.
    """

    @staticmethod
    def motion_state(
        *, active: bool, settled: bool = False, pose: tuple[int, int, int] = (2000, 3000, 90)
    ) -> dict[str, Any]:
        state = connected_state()
        state["position"] = {"x": pose[0], "y": pose[1], "a": pose[2]}
        state["motion"] = {
            "active": active,
            "kind": "move",
            "started": 1793656700.0,
            "elapsed_s": 0.5,
            "quiet_s": 0.0,
            "refresh_errors": 0,
            "start_position": {"x": 2000, "y": 3000, "a": 90},
            "settled": settled,
            "timeout": False,
        }
        return state

    def test_move_waits_while_the_gateway_reports_physical_motion(self) -> None:
        moving = self.motion_state(active=True)
        stopped = self.motion_state(active=False, settled=True, pose=(2000, 4000, 90))
        tools, fake = self.make(settle_timeout_s=5.0)
        fake.frames = [connected_state(), moving, moving, stopped, stopped]
        result = tools.move("forward", 1)
        self.assertIs(result["settled"], True)
        self.assertEqual(result["moved"]["distance_mm"], 1000)
        self.assertIs(result["motion"]["settled"], True)
        self.assertGreaterEqual(result["waited_s"], 2.75)

    def test_move_that_measured_no_movement_says_so(self) -> None:
        fake = ZeroMovementGateway()
        self.clock = FakeClock()
        settings = McpSettings(
            gateway_url="http://127.0.0.1:8766",
            settle_timeout_s=5.0,
            poll_interval_s=0.25,
        )
        tools = RobotTools(
            fake, settings, sleep=self.clock.sleep, monotonic=self.clock.monotonic
        )
        result = tools.move("forward", 1)
        self.assertIs(result["settled"], True)
        self.assertEqual(result["moved"]["distance_mm"], 0)
        self.assertIn("did not change", result["note"])
        self.assertIn("transport failure", result["error"])

    def test_move_times_out_instead_of_settling_while_motion_stays_active(self) -> None:
        moving = self.motion_state(active=True)
        tools, fake = self.make(settle_timeout_s=1.0)
        fake.frames = [connected_state(), moving, moving]
        result = tools.move("forward", 1)
        self.assertIs(result["settled"], False)
        self.assertIs(result["motion"]["active"], True)
        self.assertIn("still moving", result["note"].lower())

    def test_wait_for_idle_waits_out_a_tracked_motion(self) -> None:
        moving = self.motion_state(active=True)
        idle = self.motion_state(active=False, settled=True)
        tools, fake = self.make()
        fake.frames = [moving, moving, idle, idle]
        result = tools.wait_for_idle(timeout_s=5.0)
        self.assertIs(result["idle"], True)
        self.assertGreaterEqual(result["waited_s"], 0.5)
        self.assertIs(result["motion"]["active"], False)

    def test_status_reports_motion_and_how_to_wait_for_it(self) -> None:
        tools, fake = self.make(state=self.motion_state(active=True))
        result = tools.status()
        self.assertIs(result["motion"]["active"], True)
        self.assertIn("motion", result["hint"].lower())
        self.assertIn("wait", result["hint"].lower())

    def test_motion_grace_is_derived_from_the_pulse_gap(self) -> None:
        # The T90 gap is 5.5 s -> half of it (2.75 s), which is longer than the fixed 1.5 s.
        self.assertEqual(RobotTools._motion_grace_s(connected_state()), 2.75)
        no_limits = connected_state()
        no_limits.pop("limits")
        self.assertEqual(RobotTools._motion_grace_s(no_limits), 1.5)


class RobotToolsPayloadTests(RobotToolsTestCase):
    """The read payloads an agent plans from: status and map."""

    def test_status_payload_shape(self) -> None:
        tools, _ = self.make()
        result = tools.status()
        self.assertIs(result["connected"], True)
        self.assertIs(result["simulated"], True)
        self.assertEqual(result["battery"], 88)
        self.assertEqual(result["state"], "idle")
        self.assertEqual(result["work_mode"], "vacuum")
        self.assertIsNone(result["driving"])
        self.assertIsNone(result["error"])
        self.assertEqual(result["gateway"]["url"], "http://127.0.0.1:8766")
        self.assertEqual(result["gateway"]["reachable"], True)
        self.assertEqual(
            result["device"]["name"], "DEEBOT T90 PRO OMNI (simulated)"
        )
        self.assertEqual(result["device"]["profile"], "t90")
        self.assertEqual(result["device"]["protocol"], "ecovacs-ngiot-v2")
        self.assertIs(result["device"]["profile_verified"], True)
        self.assertEqual(result["position"], {"x": 2000, "y": 3000, "a": 90, "units": "mm"})
        self.assertEqual(result["station"], {"x": 700, "y": 5100, "a": 0})
        self.assertEqual(result["distance_to_station_mm"], 2470)
        self.assertIs(result["at_station"], False)
        self.assertEqual(result["rooms"], [1, 2])
        self.assertEqual(result["map"]["mid"], "1000000001")
        self.assertIs(result["map"]["loaded"], True)
        self.assertEqual(result["limits"]["pulse_gap_ms"], 5500)
        self.assertIn("drive", result["capabilities"])
        self.assertIn("cleaning", result["capabilities"])
        self.assertIs(result["activity"], "idle")
        self.assertIs(result["availability"], True)
        self.assertIsNone(result["stats"])
        self.assertIsInstance(result["recent_activity"], list)

    def test_status_reports_recent_activity_and_last_command(self) -> None:
        state = connected_state()
        state["activity"]["history"] = [
            {"ts": float(index), "who": "robot", "state": "idle", "detail": None}
            for index in range(6)
        ]
        state["log"] = [{"ts": float(index), "rcp": "getPos", "code": 0} for index in range(3)]
        tools, _ = self.make(state=state)
        result = tools.status()
        self.assertLessEqual(len(result["recent_activity"]), 5)
        for entry in result["recent_activity"]:
            self.assertEqual(set(entry), {"ts", "who", "state", "detail"})
        self.assertEqual(result["last_command"], state["log"][-1])

    def test_status_hint_when_connected_is_null_without_a_problem(self) -> None:
        tools, _ = self.make()
        self.assertIsNone(tools.status()["hint"])

    def test_map_payload_shape(self) -> None:
        tools, fake = self.make()
        result = tools.map()
        self.assertIs(result["loaded"], True)
        self.assertEqual(result["map_id"], "1000000001")
        self.assertEqual(result["name"], "Simulated map")
        self.assertEqual(result["angle_deg"], 0)
        self.assertEqual(result["units"], "mm")
        self.assertEqual(result["room_count"], 2)
        self.assertEqual(
            [room["id"] for room in result["rooms"]], [1, 2]
        )
        self.assertEqual(result["rooms"][0]["name"], "Living room")
        self.assertEqual(result["rooms"][0]["center_x_mm"], 2000)
        self.assertEqual(result["bounds"]["width"], 8000)
        self.assertEqual(result["robot"], {"x": 2000, "y": 3000, "a": 90})
        self.assertEqual(result["station"], {"x": 700, "y": 5100, "a": 0})
        self.assertIn("millimetres", result["hint"])
        self.assertNotIn("geometry", result)
        self.assertEqual(fake.kwargs_of("get_map"), [{"refresh": False}])

    def test_map_refresh_and_geometry_flags(self) -> None:
        tools, fake = self.make()
        tools.map(refresh=True)
        self.assertEqual(fake.kwargs_of("get_map"), [{"refresh": True}])
        result = tools.map(include_geometry=True)
        geometry = result["geometry"]
        self.assertEqual(set(geometry), {"outline", "rooms"})
        self.assertEqual(geometry["outline"][0]["id"], "0")
        self.assertEqual(geometry["outline"][0]["points"][0], {"x": 0, "y": 0})
        self.assertEqual(geometry["rooms"][0]["room_id"], 1)

    def test_map_not_loaded_is_data_not_an_error(self) -> None:
        tools, fake = self.make(map_body=not_loaded_map_payload())
        result = tools.map()
        self.assertIs(result["loaded"], False)
        self.assertIn("no floorplan", result["error"])
        self.assertIn("hint", result)
        self.assert_no_command(fake)

    def test_map_gateway_502_is_data_not_an_error(self) -> None:
        tools, fake = self.make()
        fake.fail["get_map"] = GatewayError(
            "the robot link failed (HTTP 502) for GET /api/map: map link down"
        )
        result = tools.map()
        self.assertIs(result["loaded"], False)
        self.assertIn("map link down", result["error"])

    def test_map_unreachable_gateway_still_raises(self) -> None:
        tools, fake = self.make()
        fake.fail["get_map"] = GatewayUnreachable(UNREACHABLE_MESSAGE)
        with self.assertRaises(GatewayUnreachable):
            tools.map()

    def test_map_when_gateway_has_no_session(self) -> None:
        tools, _ = self.make(map_body={"connected": False, "map": None})
        result = tools.map()
        self.assertIs(result["loaded"], False)
        self.assertIn("not connected", result["error"])


class RobotToolsCommandPayloadTests(RobotToolsTestCase):
    """Command results carry the fields the contract promises to an agent."""

    def test_connect_payload(self) -> None:
        tools, fake = self.make(state=disconnected_state())
        result = tools.connect()
        self.assertIs(result["ok"], True)
        self.assertIs(result["connected"], True)
        self.assertEqual(result["device"]["profile"], "t90")
        self.assertIn("session is open", result["note"])
        self.assertEqual(fake.command_names(), ["connect"])

    def test_connect_is_idempotent_when_already_connected(self) -> None:
        tools, fake = self.make()
        first = tools.connect()
        second = tools.connect()
        self.assertIs(first["connected"], True)
        self.assertIs(second["connected"], True)
        self.assertEqual(fake.command_names(), ["connect", "connect"])

    def test_goto_payload(self) -> None:
        tools, fake = self.make()
        result = tools.goto(1500, 2500)
        self.assertIs(result["ok"], True)
        self.assertEqual(result["target"], {"x": 1500, "y": 2500})
        self.assertEqual(result["position"], {"x": 1500, "y": 2500, "a": 90})
        self.assertEqual(fake.command_names(), ["goto"])
        self.assertEqual(fake.args_of("goto"), [(1500, 2500)])

    def test_clean_rooms_payload(self) -> None:
        tools, fake = self.make()
        result = tools.clean_rooms([1, 2], 2)
        self.assertIs(result["ok"], True)
        self.assertEqual(result["rooms"], [1, 2])
        self.assertEqual(result["count"], 2)
        self.assertEqual(result["work_mode"], "vacuum")
        self.assertEqual(fake.args_of("rooms"), [([1, 2], 2)])

    def test_set_work_mode_reports_the_previous_mode(self) -> None:
        tools, fake = self.make()
        result = tools.set_work_mode("mop")
        self.assertIs(result["ok"], True)
        self.assertEqual(result["mode"], "mop")
        self.assertEqual(result["work_mode_before"], "vacuum")
        self.assertEqual(fake.command_names(), ["set_mode"])

    def test_start_clean_payload(self) -> None:
        tools, fake = self.make()
        result = tools.start_clean()
        self.assertIs(result["ok"], True)
        self.assertEqual(result["state"], "cleaning")
        self.assertEqual(fake.command_names(), ["start_clean"])

    def test_return_to_station_payload(self) -> None:
        tools, fake = self.make()
        result = tools.return_to_station()
        self.assertIs(result["ok"], True)
        self.assertIs(result["at_station_before"], False)
        self.assertIn("charging station", result["note"])
        self.assertEqual(fake.command_names(), ["return_to_station"])

    def test_raw_payload_warns_that_it_can_move_the_robot(self) -> None:
        tools, fake = self.make()
        result = tools.raw("getPos", ["deebotPos"])
        self.assertIs(result["ok"], True)
        self.assertEqual(result["rcp"], "getPos")
        self.assertIn("reply", result)
        self.assertIn("move the robot", result["note"])
        self.assertEqual(fake.command_names(), ["raw"])


# ======================================================================================
# RobotTools concurrency: one command at a time, but robot_stop never queues
# ======================================================================================
class ThreadRecordingGatewayClient(FakeGatewayClient):
    """Fake client that records drive() windows so overlapping sends are detectable."""

    def __init__(self) -> None:
        super().__init__()
        self.drive_sleep_s = 0.05  # a slow gateway/MQTT round trip
        self.drive_windows: list[tuple[float, float, int]] = []
        self._window_lock = threading.Lock()
        self._inside_drive = 0
        self.max_inside_drive = 0

    def drive(self, act: str, pulses: int = 1) -> dict[str, Any]:
        started = time.monotonic()
        with self._window_lock:
            self._inside_drive += 1
            self.max_inside_drive = max(self.max_inside_drive, self._inside_drive)
        try:
            time.sleep(self.drive_sleep_s)
            return super().drive(act, pulses)
        finally:
            with self._window_lock:
                self._inside_drive -= 1
                self.drive_windows.append(
                    (started, time.monotonic(), threading.get_ident())
                )


class BlockingSettleGatewayClient(FakeGatewayClient):
    """Fake client whose first settle poll blocks the move thread until the test releases it.

    A real pulse keeps `robot_move` inside its settle wait for seconds; blocking the state
    read models that deterministically so the test can run `stop()` in the middle.
    """

    def __init__(self) -> None:
        super().__init__()
        self.drive_called = threading.Event()
        self.settle_poll_blocked = threading.Event()
        self.release = threading.Event()
        self._move_thread: int | None = None

    def drive(self, act: str, pulses: int = 1) -> dict[str, Any]:
        result = super().drive(act, pulses)
        self._move_thread = threading.get_ident()
        self.drive_called.set()
        return result

    def get_state(self) -> dict[str, Any]:
        if self._move_thread == threading.get_ident():
            self._move_thread = None
            self.settle_poll_blocked.set()
            if not self.release.wait(timeout=10):
                raise AssertionError("the test never released the settle poll")
        return super().get_state()


class RobotToolsConcurrencyTests(unittest.TestCase):
    """Invariant 6: the bridge never fires two commands at once; stop is never queued."""

    @staticmethod
    def make_settings(**overrides: Any) -> McpSettings:
        values: dict[str, Any] = {
            "gateway_url": "http://127.0.0.1:8766",
            "dry_run": False,
            "http_timeout_s": 1.0,
            "settle_timeout_s": 5.0,
            "poll_interval_s": 0.01,
        }
        values.update(overrides)
        return McpSettings(**values)

    def test_two_move_calls_never_overlap_on_the_wire(self) -> None:
        fake = ThreadRecordingGatewayClient()
        clock = FakeClock()
        tools = RobotTools(
            fake,
            self.make_settings(),
            sleep=clock.sleep,
            monotonic=clock.monotonic,
        )
        barrier = threading.Barrier(2)
        results: list[dict[str, Any]] = []
        errors: list[BaseException] = []

        def worker(direction: str) -> None:
            try:
                barrier.wait(timeout=5)
                results.append(tools.move(direction, 1))
            except BaseException as exc:  # noqa: BLE001 - re-raised as a test failure below
                errors.append(exc)

        threads = [
            threading.Thread(target=worker, args=(direction,), name=f"move-{direction}")
            for direction in ("forward", "backward")
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)

        self.assertEqual(errors, [])
        self.assertEqual(len(results), 2)
        self.assertEqual(fake.max_inside_drive, 1, "two drive() calls overlapped")
        windows = sorted(fake.drive_windows)
        self.assertEqual(len(windows), 2)
        self.assertGreaterEqual(
            windows[1][0],
            windows[0][1],
            "the second pulse started before the first one finished",
        )
        self.assertEqual(
            len({window[2] for window in windows}),
            2,
            "the two moves should have run on two different threads",
        )

    def test_stop_bypasses_the_lock_while_a_move_is_still_waiting(self) -> None:
        fake = BlockingSettleGatewayClient()
        tools = RobotTools(fake, self.make_settings(settle_timeout_s=2.0))
        move_result: dict[str, dict[str, Any]] = {}

        def run_move() -> None:
            move_result["value"] = tools.move("forward", 1)

        thread = threading.Thread(target=run_move, name="move-worker")
        thread.start()
        try:
            self.assertTrue(fake.drive_called.wait(timeout=5), "the move never sent its pulse")
            self.assertTrue(
                fake.settle_poll_blocked.wait(timeout=5),
                "the move never entered its settle wait",
            )
            self.assertTrue(thread.is_alive())
            started = time.monotonic()
            stop = tools.stop()
            elapsed = time.monotonic() - started
            self.assertLess(elapsed, 1.0, "robot_stop waited on the command lock")
            self.assertIs(stop["stopped"], True)
            self.assertEqual(fake.command_names().count("stop"), 1)
            self.assertTrue(
                thread.is_alive(), "the move must still be waiting when stop runs"
            )
        finally:
            fake.release.set()
            thread.join(timeout=20)
        self.assertFalse(thread.is_alive())
        self.assertIs(move_result["value"]["ok"], True)


# ======================================================================================
# MCP protocol: the real SDK client, in-process against the fake gateway
# ======================================================================================
class McpProtocolTests(unittest.TestCase):
    """Speak MCP to `build_server()` exactly like an AI host would, but in-process."""

    def setUp(self) -> None:
        self.fake = FakeGatewayClient()
        self.settings = self.make_settings()

    def make_settings(self, *, dry_run: bool = False) -> McpSettings:
        # poll_interval_s is tiny so motion waits finish quickly; the 1.5 s motion grace is
        # the implementation's design, so a protocol-level move/turn costs about 1.5 s.
        return McpSettings(
            gateway_url="http://127.0.0.1:8766",
            dry_run=dry_run,
            http_timeout_s=1.0,
            settle_timeout_s=1.6,
            poll_interval_s=0.01,
        )

    def build(self, *, fake: FakeGatewayClient | None = None, dry_run: bool = False):
        return build_server(
            self.make_settings(dry_run=dry_run), client=fake or self.fake
        )

    @staticmethod
    def payload(result: Any) -> dict[str, Any]:
        if result.is_error:
            raise AssertionError(
                f"tool call failed: {result.content[0].text if result.content else result}"
            )
        return json.loads(result.content[0].text)

    def test_tool_names_constant_matches_the_contract(self) -> None:
        self.assertEqual(len(EXPECTED_TOOLS), 14)
        self.assertEqual(set(EXPECTED_TOOLS), EXPECTED_TOOLS)
        from server.mcp_server.server import TOOL_NAMES

        self.assertEqual(set(TOOL_NAMES), EXPECTED_TOOLS)
        self.assertEqual(len(TOOL_NAMES), 14)
        self.assertEqual(len(set(TOOL_NAMES)), 14, "tool names must be unique")

    def test_package_exports_the_documented_interface(self) -> None:
        import server.mcp_server as mcp_package

        for name in (
            "McpSettings",
            "GatewayClient",
            "GatewayError",
            "GatewayUnreachable",
            "RobotTools",
            "RobotToolError",
            "build_server",
            "main",
        ):
            self.assertTrue(hasattr(mcp_package, name), f"missing export {name}")

    def test_initialize_and_list_tools_touch_no_gateway(self) -> None:
        server = self.build()

        async def scenario() -> list[Any]:
            async with Client(server) as client:
                result = await client.list_tools()
                return list(result.tools)

        tools = asyncio.run(scenario())
        self.assertEqual(len(tools), 14)
        self.assertEqual(self.fake.calls, [], "initialize/list must not call the gateway")

    def test_every_tool_has_a_description_and_documented_schema(self) -> None:
        async def scenario() -> dict[str, Any]:
            async with Client(self.build()) as client:
                result = await client.list_tools()
                return {tool.name: tool for tool in result.tools}

        tools = asyncio.run(scenario())
        self.assertEqual(set(tools), EXPECTED_TOOLS)
        for name, tool in tools.items():
            self.assertTrue((tool.description or "").strip(), f"{name} has no description")

        def properties(name: str) -> dict[str, Any]:
            schema = tools[name].input_schema or {}
            return schema.get("properties", {})

        self.assertEqual(properties("robot_status"), {})
        self.assertIs(properties("robot_map")["refresh"]["default"], False)
        self.assertIs(properties("robot_map")["include_geometry"]["default"], False)
        self.assertEqual(properties("robot_move")["direction"]["default"], "forward")
        self.assertEqual(properties("robot_move")["pulses"]["default"], 1)
        self.assertEqual(properties("robot_turn")["direction"]["default"], "left")
        self.assertEqual(properties("robot_turn")["degrees"]["default"], 45.0)
        clean_rooms_schema = tools["robot_clean_rooms"].input_schema or {}
        self.assertIn("rooms", clean_rooms_schema.get("required", []))
        self.assertEqual(properties("robot_clean_rooms")["count"]["default"], 1)
        self.assertEqual(properties("robot_set_work_mode")["mode"]["default"], "vacuum")
        raw_schema = tools["robot_raw"].input_schema or {}
        self.assertIn("rcp", raw_schema.get("required", []))
        self.assertEqual(properties("robot_raw")["body"]["default"], None)
        self.assertEqual(properties("robot_settle")["timeout_s"]["default"], 15.0)
        self.assertEqual(properties("robot_wait_for_idle")["timeout_s"]["default"], 60.0)

    def test_call_tool_round_trip_for_every_tool(self) -> None:
        calls = [
            ("robot_status", {}, {"connected": True, "device": True, "capabilities": True}),
            ("robot_map", {}, {"loaded": True, "room_count": 2, "hint": True}),
            ("robot_connect", {}, {"connected": True, "device": True}),
            # The idle wait runs while the fake robot is still idle, before any clean starts.
            ("robot_wait_for_idle", {"timeout_s": 2.0}, {"idle": True, "state": True}),
            ("robot_settle", {"timeout_s": 2.0},
             {"settled": True, "start_position": True, "delta_mm": True}),
            ("robot_move", {"direction": "forward", "pulses": 1},
             {"position": True, "moved": True, "settled": True}),
            ("robot_turn", {"direction": "left", "degrees": 45.0},
             {"heading_before": True, "heading_after": True, "turned_deg": True,
              "settled": True}),
            ("robot_stop", {}, {"ok": True, "stopped": True}),
            ("robot_goto", {"x": 1000, "y": 2000}, {"ok": True, "target": True}),
            ("robot_clean_rooms", {"rooms": [1, 2], "count": 1},
             {"ok": True, "rooms": True, "count": True, "work_mode": True}),
            ("robot_set_work_mode", {"mode": "mop"},
             {"ok": True, "mode": True, "work_mode_before": True}),
            ("robot_start_clean", {}, {"ok": True, "state": True}),
            ("robot_return_to_station", {}, {"ok": True, "at_station_before": True}),
            ("robot_raw", {"rcp": "getPos"}, {"ok": True, "reply": True}),
        ]
        self.assertEqual({name for name, _, _ in calls}, EXPECTED_TOOLS)

        async def scenario() -> dict[str, dict[str, Any]]:
            payloads: dict[str, dict[str, Any]] = {}
            async with Client(self.build()) as client:
                for name, arguments, _ in calls:
                    result = await client.call_tool(name, arguments)
                    self.assertFalse(
                        result.is_error,
                        f"{name} failed: "
                        f"{result.content[0].text if result.content else ''}",
                    )
                    payloads[name] = json.loads(result.content[0].text)
            return payloads

        payloads = asyncio.run(scenario())
        for name, _, expected_keys in calls:
            payload = payloads[name]
            self.assertIsInstance(payload, dict, name)
            self.assertTrue(payload, f"{name} returned an empty payload")
            for key in expected_keys:
                self.assertIn(key, payload, f"{name} payload is missing {key!r}")
        # The motion tools report measured values, not just echoes.
        self.assertEqual(payloads["robot_move"]["moved"]["dy"], 1000)
        self.assertEqual(payloads["robot_turn"]["heading_before"], 90)
        self.assertEqual(payloads["robot_turn"]["heading_after"], 135)
        self.assertEqual(payloads["robot_settle"]["delta_mm"], 0)
        self.assertEqual(payloads["robot_clean_rooms"]["rooms"], [1, 2])
        self.assertIs(payloads["robot_wait_for_idle"]["idle"], True)
        self.assertIs(payloads["robot_return_to_station"]["at_station_before"], False)

    def test_dry_run_payload_and_stop_bypass_over_mcp(self) -> None:
        server = self.build(dry_run=True)

        async def scenario() -> tuple[dict[str, Any], dict[str, Any]]:
            async with Client(server) as client:
                move = await client.call_tool("robot_move", {"direction": "forward", "pulses": 2})
                stop = await client.call_tool("robot_stop", {})
                return (
                    json.loads(move.content[0].text),
                    json.loads(stop.content[0].text),
                )

        move_payload, stop_payload = asyncio.run(scenario())
        self.assertIs(move_payload["dry_run"], True)
        self.assertIs(move_payload["sent"], False)
        self.assertEqual(
            move_payload["would_send"]["path"], "/api/drive/forward?pulses=2"
        )
        self.assertIn("ROBOT_MCP_DRY_RUN", move_payload["note"])
        self.assertIs(stop_payload["stopped"], True)
        self.assertEqual(self.fake.command_names(), ["stop"],
                         "dry-run must send nothing but the stop escape hatch")

    def test_capability_failure_is_a_tool_error_over_mcp(self) -> None:
        fake = FakeGatewayClient(state=state_with(station_available=False))
        server = self.build(fake=fake)

        async def scenario() -> Any:
            async with Client(server) as client:
                return await client.call_tool("robot_return_to_station", {})

        result = asyncio.run(scenario())
        self.assertIs(result.is_error, True)
        self.assertIn("station", result.content[0].text.lower())
        self.assertEqual(fake.command_names(), [])

    def test_gateway_error_detail_surfaces_as_a_tool_error(self) -> None:
        # The gateway's own 400/502 detail is what the agent must see, not a traceback.
        self.fake.fail["drive"] = GatewayError(
            "the robot link failed (HTTP 502) for POST /api/drive/forward: mqtt link down"
        )
        server = self.build()

        async def scenario() -> Any:
            async with Client(server) as client:
                return await client.call_tool("robot_move", {"direction": "forward"})

        result = asyncio.run(scenario())
        self.assertIs(result.is_error, True)
        self.assertIn("mqtt link down", result.content[0].text)

    def test_unreachable_gateway_is_an_actionable_tool_error(self) -> None:
        self.fake.fail["get_state"] = GatewayUnreachable(UNREACHABLE_MESSAGE)
        server = self.build()

        async def scenario() -> Any:
            async with Client(server) as client:
                return await client.call_tool("robot_status", {})

        result = asyncio.run(scenario())
        self.assertIs(result.is_error, True)
        text = result.content[0].text
        self.assertIn("cannot reach the robot gateway", text)
        self.assertIn("./start.sh", text)


# ======================================================================================
# POST /api/charge: the new gateway route in front of hub.return_to_station()
# ======================================================================================
class BridgeEnvTests(unittest.TestCase):
    """`.env` also holds robot-account credentials; the bridge must keep only its own keys."""

    def test_only_the_bridge_keys_survive_env_loading(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env_file = Path(tmp.name) / "bridge-test.env"
        env_file.write_text(
            "ROBOT_MCP_GATEWAY_URL=http://127.0.0.1:9100\n"
            "ROBOT_MCP_DRY_RUN=1\n"
            "LOG_LEVEL=DEBUG\n"
            "ECOVACS_EMAIL=should-not-leak@example.com\n"
            "ECOVACS_PASSWORD=should-not-leak\n",
            encoding="utf-8",
        )
        env_file.chmod(0o600)  # keep the repo reader's loose-permissions warning out of the output
        snapshot = dict(os.environ)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(snapshot)))
        for key in (
            "ROBOT_MCP_GATEWAY_URL",
            "ROBOT_MCP_DRY_RUN",
            "LOG_LEVEL",
            "ECOVACS_EMAIL",
            "ECOVACS_PASSWORD",
            "ECOVACS_ENV_FILE",
        ):
            os.environ.pop(key, None)
        os.environ["ECOVACS_ENV_FILE"] = str(env_file)

        from server.mcp_server.config import load_bridge_env

        self.assertEqual(load_bridge_env(), env_file)
        self.assertEqual(os.environ.get("ROBOT_MCP_GATEWAY_URL"), "http://127.0.0.1:9100")
        self.assertEqual(os.environ.get("ROBOT_MCP_DRY_RUN"), "1")
        self.assertEqual(os.environ.get("LOG_LEVEL"), "DEBUG")
        self.assertNotIn("ECOVACS_EMAIL", os.environ)
        self.assertNotIn("ECOVACS_PASSWORD", os.environ)


class ApiChargeRouteTests(unittest.TestCase):
    """The bridge's `robot_return_to_station` needs this HTTP route.

    Driven directly like tests/test_api_errors.py: a real `RobotHub` over the repo's
    `FakeDriver`, no server process and no network.
    """

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self._previous_hub = main.holder.hub

    def tearDown(self) -> None:
        main.holder.hub = self._previous_hub

    def _run(self, action, *, capabilities: RobotCapabilities | None = None,
             fail_methods: set[str] | None = None) -> Any:
        async def scenario() -> Any:
            settings = Settings(simulate=False, map_cache_dir=Path(self.tmp.name))
            driver = FakeDriver(
                capabilities=capabilities or RobotCapabilities(),
            )
            if fail_methods:
                driver.fail_methods.update(fail_methods)
            hub = RobotHub(settings, driver=driver)
            await hub.start()
            main.holder.hub = hub
            try:
                return await action(hub, driver)
            finally:
                main.holder.hub = self._previous_hub
                await hub.close()

        return asyncio.run(scenario())

    def test_charge_route_is_registered_for_post(self) -> None:
        routes = {
            getattr(route, "path", None): getattr(route, "methods", set())
            for route in main.app.routes
        }
        self.assertIn("/api/charge", routes)
        self.assertIn("POST", routes["/api/charge"])

    def test_charge_returns_ok(self) -> None:
        async def action(hub: RobotHub, driver: FakeDriver) -> Any:
            return await main.api_charge()

        response = self._run(action)
        self.assertEqual(response, {"ok": True})

    def test_charge_calls_the_hub_go_home(self) -> None:
        async def action(hub: RobotHub, driver: FakeDriver) -> Any:
            await main.api_charge()
            return driver.calls("go_home")

        calls = self._run(action)
        self.assertEqual(len(calls), 1, "POST /api/charge must reach hub.return_to_station()")

    def test_charge_without_a_station_is_400(self) -> None:
        capabilities = RobotCapabilities(station=StationCapabilities(available=False))

        async def action(hub: RobotHub, driver: FakeDriver) -> None:
            with self.assertRaises(HTTPException) as context:
                await main.api_charge()
            self.assertEqual(context.exception.status_code, 400)
            self.assertIn("station", context.exception.detail)
            self.assertEqual(driver.calls("go_home"), [])

        self._run(action, capabilities=capabilities)

    def test_charge_driver_failure_is_502(self) -> None:
        async def action(hub: RobotHub, driver: FakeDriver) -> None:
            with self.assertRaises(HTTPException) as context:
                await main.api_charge()
            self.assertEqual(context.exception.status_code, 502)

        self._run(action, fail_methods={"go_home"})


if __name__ == "__main__":
    unittest.main()
