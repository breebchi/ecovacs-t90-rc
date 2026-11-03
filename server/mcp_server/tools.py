"""Robot-control tools for the MCP bridge — pure logic, no MCP SDK import.

This is where an agent's intent becomes a gateway request. Keeping it free of the MCP SDK
means the safety rules below are testable as plain functions, and `server.py` stays a thin,
explicit registration layer (its docstrings are the model-facing documentation).

Rules that are not obvious:

* **Capabilities first.** A command the robot did not declare is refused *before* the HTTP
  call. The gateway would answer 400 anyway; failing locally gives the agent the supported
  list in the same breath.
* **Dry run is a real mode.** With `ROBOT_MCP_DRY_RUN=1` every command reports the exact
  HTTP request it would make and sends nothing, so an agent can be evaluated before it is
  trusted with a robot. `stop` is the exception: the escape hatch must always work.
* **Motion waits are bounded and honest.** A pulse/hold command returns before the robot has
  finished moving, so the motion tools poll the cached state until the pose is stable and
  report what actually happened (`settled`, measured `moved`); a timeout is reported, not
  hidden, and `robot_settle` hands the wait back to the agent.
* **Commands are serialised, stop is not.** An MCP host may issue tool calls concurrently
  (a model can ask for two moves in one turn). Command tools take an internal lock and hold
  it through the motion wait, so a second command cannot race the first; `robot_stop` is
  deliberately outside the lock, because a panic stop must never queue behind a 15 s wait.
  The hub's single-writer dispatch and watchdog remain the server-side backstop.
* **The stop path never raises on a best-effort read.** A POST that succeeds is reported as
  success even if the follow-up status read fails; only a failed stop is an error, and then
  the message says the robot may still be moving.

Everything expected is a `RobotToolError` (or a `GatewayError` from the client); the MCP
wrapper turns both into `is_error=True` tool results with the message intact.
"""

from __future__ import annotations

import functools
import math
import threading
import time
from collections.abc import Mapping, Sequence
from typing import Any, Callable

from .config import McpSettings
from .gateway import GatewayClient, GatewayError, GatewayUnreachable

#: Robot states that mean "a job is running"; `pause` is deliberately not one: a paused robot
#: is not going to finish on its own, so an agent should look at it, not block on it.
_BUSY_ROBOT_STATES: frozenset[str] = frozenset({"cleaning", "returning"})

#: How long the pose must stay identical before a motion is called settled. One 250 ms poll
#: is too easy to fool (poses arrive on an event stream); 0.5 s is two polls at the default
#: interval and comfortably shorter than the T90's ~5 s pulse.
_SETTLE_QUIET_S = 0.5

#: The gateway answers a move/turn command before the robot has started moving (the hub
#: schedules the pulse). A poll loop that only looks for a quiet pose would then report
#: "settled" during the command's own latency, before the motion began. The motion tools
#: therefore ignore quiescence for this long; `robot_settle` (a pure wait, no command to
#: hand off) deliberately does not.
_MOTION_GRACE_S = 1.5
#: A self-terminating hop can take nearly one pulse gap to start and finish (the measured T90
#: gap is 5.5 s), so `_motion_grace_s` lengthens the fixed grace up to this. The gateway's
#: `state.motion` tracker is the primary signal; this is the fallback for a gateway that does
#: not track motion, so the bridge still cannot call a pulse settled mid-hop.
_MOTION_GRACE_MAX_S = 4.0

#: Hard caps, so an agent cannot block a tool call for an unbounded time.
_MAX_SETTLE_TIMEOUT_S = 120.0
_MAX_IDLE_TIMEOUT_S = 600.0

__all__ = ["RobotToolError", "RobotTools"]


class RobotToolError(RuntimeError):
    """An expected tool failure with a message written for the model to read."""


def _serialised(method: Callable[..., dict[str, Any]]) -> Callable[..., dict[str, Any]]:
    """Run a command method under the tool's command lock (stop is intentionally not one).

    An MCP host may issue several tool calls concurrently. Holding the lock across the whole
    call (including the motion wait) makes "one command at a time" true for the agent as
    well; the lock is released when the tool returns, so a panic stop still goes out at once.
    """

    @functools.wraps(method)
    def wrapper(self: RobotTools, *args: Any, **kwargs: Any) -> dict[str, Any]:
        with self._command_lock:
            return method(self, *args, **kwargs)

    return wrapper


class RobotTools:
    """One synchronous method per MCP tool; the client is duck-typed for tests."""

    def __init__(
        self,
        client: GatewayClient,
        settings: McpSettings,
        *,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._client = client
        self._settings = settings
        self._sleep = sleep
        self._monotonic = monotonic
        #: Serialises command tools (not the read tools and not stop); see the module docstring.
        self._command_lock = threading.Lock()

    # ==================================================================================
    # reads
    # ==================================================================================
    def status(self) -> dict[str, Any]:
        """Everything the agent needs before deciding to move: state, pose, capabilities."""
        state = self._state()
        gateway = {"url": self._settings.gateway_url, "reachable": True}
        if not state.get("connected"):
            return {
                "connected": False,
                "gateway": gateway,
                "hint": (
                    "the gateway is running but no robot session is connected: call "
                    "robot_connect to log in and open it. No command tool works until then."
                ),
            }

        activity = state.get("activity") if isinstance(state.get("activity"), Mapping) else {}
        robot_activity = (
            activity.get("robot") if isinstance(activity.get("robot"), Mapping) else {}
        )
        position = self._pose_from(state)
        station = self._pose_from({"position": state.get("station")})
        distance_to_station = None
        if position is not None and station is not None:
            distance_to_station = round(
                math.hypot(position["x"] - station["x"], position["y"] - station["y"])
            )
        stats = robot_activity.get("stats")
        history = activity.get("history") or []
        recent = [
            {
                "ts": entry.get("ts"),
                "who": entry.get("who"),
                "state": entry.get("state"),
                "detail": entry.get("detail"),
            }
            for entry in list(history)[-5:]
            if isinstance(entry, Mapping)
        ]
        log = state.get("log") or []
        last_command = log[-1] if isinstance(log, list) and log else None

        motion = state.get("motion")
        motion_active = bool(isinstance(motion, Mapping) and motion.get("active"))
        hint = None
        if state.get("driving"):
            hint = (
                f"a manual {state.get('driving')} sequence is running; robot_stop aborts it "
                "and sends move stop"
            )
        elif motion_active:
            kind = motion.get("kind") if isinstance(motion, Mapping) else "?"
            hint = (
                f"the gateway is still tracking a physical {kind} motion; wait for it "
                "(robot_settle, or robot_wait_for_idle for a clean/return) before the next "
                "command"
            )
        elif state.get("error"):
            hint = f"the last robot command failed: {state.get('error')}"
        elif robot_activity.get("state") in _BUSY_ROBOT_STATES:
            hint = (
                "the robot is busy; robot_status is cheap to poll, robot_wait_for_idle "
                "blocks until it is done"
            )

        return {
            "connected": True,
            "gateway": gateway,
            "simulated": bool(state.get("simulated")),
            "device": self._device(state),
            "battery": state.get("battery"),
            "state": state.get("state"),
            "activity": robot_activity.get("state"),
            "driving": state.get("driving"),
            "motion": motion,
            "work_mode": state.get("work_mode"),
            "position": self._with_units(position),
            "station": station,
            "at_station": robot_activity.get("at_station"),
            "distance_to_station_mm": distance_to_station,
            "map": state.get("map"),
            "rooms": state.get("rooms") or [],
            "error": state.get("error"),
            "limits": state.get("limits"),
            "capabilities": state.get("capabilities"),
            "stats": (
                {"area_m2": stats.get("area"), "time_s": stats.get("time")}
                if isinstance(stats, Mapping)
                else None
            ),
            "availability": activity.get("available"),
            "recent_activity": recent,
            "last_command": last_command,
            "hint": hint,
        }

    def map(
        self, refresh: bool = False, include_geometry: bool = False
    ) -> dict[str, Any]:
        """The floorplan summary an agent needs to choose a point or a room."""
        try:
            payload = self._client.get_map(refresh=bool(refresh))
        except GatewayUnreachable:
            raise
        except GatewayError as exc:
            # The gateway maps "map could not be loaded" to 502 with a reason. For this
            # read-only tool that is data, not a tool failure: the agent can still report it
            # and use robot_status.
            return {
                "loaded": False,
                "error": str(exc),
                "hint": (
                    "the gateway could not load the floorplan (see error). Retry "
                    "robot_map(refresh=true) once the robot is on its map; robot_status "
                    "still works."
                ),
            }

        scene = payload.get("map")
        if not payload.get("connected"):
            return {
                "loaded": False,
                "error": "the gateway is not connected to the robot",
                "hint": "call robot_connect (or start the gateway with autoconnect), then retry.",
            }
        if not isinstance(scene, Mapping):
            return {
                "loaded": False,
                "error": payload.get("error") or "this robot has no floorplan",
                "hint": "room and point commands need a mapped robot; robot_status still works.",
            }

        rooms = [
            {
                "id": room.get("id"),
                "name": room.get("name"),
                "center_x_mm": room.get("center_x_mm"),
                "center_y_mm": room.get("center_y_mm"),
            }
            for room in scene.get("rooms") or []
            if isinstance(room, Mapping)
        ]
        state = self._state()
        result: dict[str, Any] = {
            "loaded": True,
            "map_id": scene.get("mid"),
            "name": scene.get("name"),
            "angle_deg": scene.get("angle_deg"),
            "units": scene.get("units") or "mm",
            "bounds": scene.get("bounds"),
            "rooms": rooms,
            "room_count": len(rooms),
            "robot": self._pose_from(state),
            "station": self._pose_from({"position": state.get("station")}),
            "hint": (
                "coordinates are millimetres in this map frame: pass a room id to "
                "robot_clean_rooms, or an x,y pair to robot_goto. The robot pose and the "
                "station pose are in the same frame."
            ),
        }
        if include_geometry:
            result["geometry"] = _geometry(scene)
        return result

    # ==================================================================================
    # commands
    # ==================================================================================
    @_serialised
    def connect(self) -> dict[str, Any]:
        """Open the robot session (the gateway's startup is read-only; no motion)."""
        before = self._state()
        sent = self._command(
            description="open the robot session",
            method="POST",
            path="/api/connect",
            body=None,
            call=self._client.connect,
        )
        if sent.get("dry_run"):
            return sent
        state = self._state() if not before.get("connected") else before
        return {
            "ok": True,
            "connected": bool(state.get("connected", True)),
            "device": self._device(state) or sent.get("device"),
            "simulated": bool(state.get("simulated")),
            "note": "the robot session is open; connecting sends only state/map queries, never motion.",
        }

    @_serialised
    def move(self, direction: str = "forward", pulses: int = 1) -> dict[str, Any]:
        """Send one or more self-terminating move pulses and report the measured movement."""
        direction = str(direction).strip()
        if direction not in {"forward", "backward"}:
            raise RobotToolError(
                "direction must be 'forward' or 'backward' (use robot_turn to rotate), "
                f"got {direction!r}"
            )
        pulses = _int_in_range("pulses", pulses, 1, 10)
        state = self._connected_state()
        acts = list((self._section(state, "drive").get("acts") or []))
        if direction not in acts:
            raise RobotToolError(
                f"this robot cannot drive {direction!r} (supported drive acts: {sorted(acts)})"
            )
        start = self._pose_from(state)
        path = f"/api/drive/{direction}?pulses={pulses}"
        sent = self._command(
            description=f"{direction} pulse x{pulses}",
            method="POST",
            path=path,
            body=None,
            call=lambda: self._client.drive(direction, pulses),
        )
        if sent.get("dry_run"):
            return {**sent, "direction": direction, "pulses": pulses}

        report = self._settle_report(
            start,
            timeout_s=self._settings.settle_timeout_s,
            grace_s=self._motion_grace_s(state),
        )
        note = (
            "one pulse is a discrete, self-terminating hop (measured T90: forward about 1.0 m, "
            "about 1.6 m on a later run on the same floor; backward about 0.4 m, roughly 5 s "
            "each). The gateway tracks the live pose until the robot is physically quiet, so "
            "`moved`/`settled` describe the hop, not just the command ack. Speed and distance "
            "differ per robot, so check the measured movement before chaining pulses."
        )
        after = self._state()
        gateway_error = after.get("error")
        moved = report["moved"] or {}
        no_movement = moved.get("distance_mm") == 0
        if not report["settled"]:
            note += " the robot was still moving when the wait expired; call robot_settle before the next motion."
        elif no_movement:
            note += (
                " the pose did not change: the robot may be docked/blocked, or the command "
                "did not reach it. Check robot_status and the gateway error before retrying "
                "(the bridge deliberately does not re-send a move command)."
            )
            if gateway_error:
                note += f" Gateway error: {gateway_error}"
        return {
            "ok": True,
            "direction": direction,
            "pulses": pulses,
            "sent": {"method": "POST", "path": path, "body": None},
            "position": report["position"],
            "moved": report["moved"],
            "settled": report["settled"],
            "waited_s": report["waited_s"],
            "motion": report["motion"],
            "error": gateway_error,
            "note": note,
        }

    @_serialised
    def turn(self, direction: str = "left", degrees: float = 45.0) -> dict[str, Any]:
        """Rotate by an angle using the gateway's hold-turn mechanism."""
        direction = str(direction).strip()
        if direction not in {"left", "right"}:
            raise RobotToolError(
                f"direction must be 'left' or 'right', got {direction!r}"
            )
        degrees = _float_in_range("degrees", degrees, 1.0, 360.0)
        state = self._connected_state()
        drive = self._section(state, "drive")
        turn_caps = drive.get("turn") if isinstance(drive.get("turn"), Mapping) else {}
        if turn_caps.get("style") == "none":
            raise RobotToolError("this robot cannot turn by a given angle")
        acts = list(drive.get("acts") or [])
        act = "turnLeft" if direction == "left" else "turnRight"
        if act not in acts:
            raise RobotToolError(
                f"this robot cannot turn {direction} (supported drive acts: {sorted(acts)})"
            )
        heading_before = (self._pose_from(state) or {}).get("a")
        sent = self._command(
            description=f"turn {direction} {degrees:g} degrees",
            method="POST",
            path="/api/turn",
            body={"direction": direction, "degrees": degrees},
            call=lambda: self._client.turn(direction, degrees),
        )
        if sent.get("dry_run"):
            return {**sent, "direction": direction, "degrees": degrees}

        report = self._settle_report(
            self._pose_from(state),
            timeout_s=self._settings.settle_timeout_s,
            grace_s=_MOTION_GRACE_S,
        )
        heading_after = (report["position"] or {}).get("a")
        turned = _heading_delta(heading_before, heading_after)
        rate = turn_caps.get("rate_deg_s")
        steps = turn_caps.get("steps_deg")
        note = (
            "a turn is a held pulse: the robot rotates while the command is held and is "
            f"stopped at the angle (gateway rate {rate} deg/s; known steps {steps}). "
            "Accuracy is approximate and the robot may not report the new heading "
            "immediately, so verify with robot_status after a short wait."
        )
        if not report["settled"]:
            note += " the robot was still turning when the wait expired; call robot_settle."
        return {
            "ok": True,
            "direction": direction,
            "degrees": degrees,
            "sent": {"method": "POST", "path": "/api/turn", "body": {"direction": direction, "degrees": degrees}},
            "heading_before": heading_before,
            "heading_after": heading_after,
            "turned_deg": turned,
            "settled": report["settled"],
            "waited_s": report["waited_s"],
            "motion": report["motion"],
            "note": note,
        }

    def stop(self) -> dict[str, Any]:
        """Panic stop. Never dry-run gated: the escape hatch must reach the gateway."""
        try:
            self._client.stop()
        except GatewayUnreachable as exc:
            raise RobotToolError(
                f"{exc} The robot may still be moving — use the vendor app's stop or "
                "return-to-charge control if the gateway cannot be reached."
            ) from exc
        state: dict[str, Any] | None = None
        try:
            state = self._state()
        except GatewayError:
            state = None  # the stop went out; a follow-up read is a nicety
        return {
            "ok": True,
            "stopped": True,
            "driving": state.get("driving") if state else None,
            "state": state.get("state") if state else None,
            "note": (
                "move stop was sent immediately (never throttled); if the robot was "
                "cleaning or returning, the gateway also sent stop_and_return. Verify with "
                "robot_status."
            ),
        }

    @_serialised
    def goto(self, x: int, y: int) -> dict[str, Any]:
        """Drive to a map point and clean it (a clean command, not a joystick move)."""
        x = _int_in_range("x", x, -1_000_000, 1_000_000)
        y = _int_in_range("y", y, -1_000_000, 1_000_000)
        state = self._connected_state()
        self._require_clean_type(state, "spot", "cleaning a point on the map")
        sent = self._command(
            description=f"go to point ({x}, {y})",
            method="POST",
            path="/api/goto",
            body={"x": x, "y": y},
            call=lambda: self._client.goto(x, y),
        )
        if sent.get("dry_run"):
            return {**sent, "target": {"x": x, "y": y}}
        after = self._state()
        return {
            "ok": True,
            "target": {"x": x, "y": y},
            "position": self._pose_from(after),
            "state": after.get("state"),
            "sent": {"method": "POST", "path": "/api/goto", "body": {"x": x, "y": y}},
            "note": (
                "this is a clean command: the robot drives to the map point and cleans it "
                "with its CURRENT work mode, then carries on (it is not a manual move). "
                "robot_status shows progress; robot_stop cancels."
            ),
        }

    @_serialised
    def clean_rooms(self, rooms: Sequence[int], count: int = 1) -> dict[str, Any]:
        """Clean one or more room ids, `count` times each, with the current work mode."""
        room_ids = self._room_ids(rooms)
        state = self._connected_state()
        cleaning = self._section(state, "cleaning")
        self._require_clean_type(state, "rooms", "cleaning specific rooms")
        maximum = int(cleaning.get("room_count_max") or 5)
        count = _int_in_range("count", count, 1, maximum)
        sent = self._command(
            description=f"clean rooms {room_ids} x{count}",
            method="POST",
            path="/api/rooms",
            body={"rooms": room_ids, "count": count},
            call=lambda: self._client.rooms(room_ids, count),
        )
        if sent.get("dry_run"):
            return {**sent, "rooms": room_ids, "count": count}
        after = self._state()
        return {
            "ok": True,
            "rooms": room_ids,
            "count": count,
            "work_mode": after.get("work_mode") or state.get("work_mode"),
            "state": after.get("state"),
            "sent": {"method": "POST", "path": "/api/rooms", "body": {"rooms": room_ids, "count": count}},
            "note": (
                "the robot cleans these room ids with its CURRENT work mode "
                f"({after.get('work_mode') or state.get('work_mode') or 'unknown'}); set it "
                "with robot_set_work_mode first if needed. robot_wait_for_idle waits for the "
                "clean to finish; robot_stop cancels."
            ),
        }

    @_serialised
    def set_work_mode(self, mode: str = "vacuum") -> dict[str, Any]:
        """Set the work mode the robot applies to its next clean."""
        mode = str(mode).strip()
        state = self._connected_state()
        modes = list((self._section(state, "cleaning").get("work_modes") or []))
        if mode not in modes:
            raise RobotToolError(
                f"work mode {mode!r} is not supported by this robot (supported: {modes})"
            )
        before = state.get("work_mode")
        sent = self._command(
            description=f"set work mode {mode}",
            method="POST",
            path="/api/mode",
            body={"mode": mode},
            call=lambda: self._client.set_mode(mode),
        )
        if sent.get("dry_run"):
            return {**sent, "mode": mode, "work_mode_before": before}
        after = self._state()
        return {
            "ok": True,
            "mode": mode,
            "work_mode_before": before,
            "work_mode": after.get("work_mode"),
            "sent": {"method": "POST", "path": "/api/mode", "body": {"mode": mode}},
            "note": "the robot applies this mode to later cleans; it does not change a running one.",
        }

    @_serialised
    def start_clean(self) -> dict[str, Any]:
        """Start an automatic full clean."""
        state = self._connected_state()
        self._require_clean_type(state, "auto", "automatic cleaning")
        sent = self._command(
            description="start an automatic clean",
            method="POST",
            path="/api/clean",
            body=None,
            call=self._client.start_clean,
        )
        if sent.get("dry_run"):
            return sent
        after = self._state()
        return {
            "ok": True,
            "state": after.get("state"),
            "position": self._pose_from(after),
            "sent": {"method": "POST", "path": "/api/clean", "body": None},
            "note": (
                "an automatic full clean started; it is long (minutes), so poll robot_status "
                "or use robot_wait_for_idle. robot_stop cancels and sends the robot back."
            ),
        }

    @_serialised
    def return_to_station(self) -> dict[str, Any]:
        """Send the robot back to its charging station."""
        state = self._connected_state()
        if not self._section(state, "station").get("available"):
            raise RobotToolError("this robot has no charging station to return to")
        activity = state.get("activity") if isinstance(state.get("activity"), Mapping) else {}
        robot_activity = activity.get("robot") if isinstance(activity.get("robot"), Mapping) else {}
        at_station_before = robot_activity.get("at_station")
        sent = self._command(
            description="return to the charging station",
            method="POST",
            path="/api/charge",
            body=None,
            call=self._client.return_to_station,
        )
        if sent.get("dry_run"):
            return {**sent, "at_station_before": at_station_before}
        note = (
            "the robot is returning to its charging station (a long autonomous command); "
            "check progress with robot_status. The gateway will also stop an active manual "
            "pulse sequence first."
        )
        if at_station_before:
            note = (
                "the robot already appeared to be at the station; the command was sent "
                "anyway — if it is docked the robot may ignore it. " + note
            )
        return {
            "ok": True,
            "at_station_before": at_station_before,
            "position": self._pose_from(self._state()),
            "sent": {"method": "POST", "path": "/api/charge", "body": None},
            "note": note,
        }

    @_serialised
    def raw(self, rcp: str, body: Any = None) -> dict[str, Any]:
        """Send one arbitrary RCP — the escape hatch, and it can move the robot."""
        rcp = str(rcp).strip()
        if not rcp:
            raise RobotToolError("rcp must be a non-empty command name, e.g. 'getPos'")
        state = self._connected_state()
        capabilities = state.get("capabilities")
        raw_supported = (
            capabilities.get("raw_commands")
            if isinstance(capabilities, Mapping)
            else False
        )
        if not raw_supported:
            raise RobotToolError("raw RCP commands are not supported by this robot")
        sent = self._command(
            description=f"raw RCP {rcp}",
            method="POST",
            path="/api/raw",
            body={"rcp": rcp, "body": body},
            call=lambda: self._client.raw(rcp, body),
        )
        if sent.get("dry_run"):
            return sent
        return {
            "ok": True,
            "rcp": rcp,
            "reply": sent.get("reply"),
            "sent": {"method": "POST", "path": "/api/raw", "body": {"rcp": rcp, "body": body}},
            "note": (
                "raw RCP bypasses the bridge's capability and safety checks: it can move the "
                "robot. Only send commands the user asked for; robot_stop is the panic path."
            ),
        }

    # ==================================================================================
    # waits
    # ==================================================================================
    def settle(self, timeout_s: float = 15.0) -> dict[str, Any]:
        """Wait until the robot pose stops changing (e.g. after a pulse from elsewhere)."""
        timeout = _float_in_range(
            "timeout_s", timeout_s, 0.1, _MAX_SETTLE_TIMEOUT_S
        )
        start = self._pose_from(self._state())
        report = self._settle_report(start, timeout_s=timeout)
        moved = report["moved"]
        note = (
            "the pose has been stable for at least 0.5 s and the gateway reports no tracked "
            "motion; the robot is not moving."
            if report["settled"]
            else "the pose was still changing (or a tracked motion is still running) when the "
            "wait expired; the robot may still be moving — robot_stop can halt it."
        )
        return {
            "settled": report["settled"],
            "waited_s": report["waited_s"],
            "driving": report["driving"],
            "motion": report["motion"],
            "position": report["position"],
            "start_position": start,
            "delta_mm": moved["distance_mm"] if moved else 0,
            "heading_change_deg": moved["heading_change_deg"] if moved else None,
            "note": note,
        }

    def wait_for_idle(self, timeout_s: float = 60.0) -> dict[str, Any]:
        """Wait until the robot stops cleaning/returning and no manual sequence is running."""
        timeout = _float_in_range("timeout_s", timeout_s, 0.1, _MAX_IDLE_TIMEOUT_S)
        started = self._monotonic()
        deadline = started + timeout
        while True:
            state = self._state()
            driving = state.get("driving")
            robot_state = state.get("state")
            motion = state.get("motion")
            motion_active = bool(isinstance(motion, Mapping) and motion.get("active"))
            if (
                driving is None
                and not motion_active
                and robot_state not in _BUSY_ROBOT_STATES
            ):
                return self._idle_payload(
                    True, started, state, timeout=timeout, timed_out=False
                )
            now = self._monotonic()
            if now >= deadline:
                return self._idle_payload(
                    False, started, state, timeout=timeout, timed_out=True
                )
            self._sleep(min(self._settings.poll_interval_s, max(0.0, deadline - now)))

    # ==================================================================================
    # plumbing
    # ==================================================================================
    def _state(self) -> dict[str, Any]:
        state = self._client.get_state()
        if not isinstance(state, dict):
            raise RobotToolError("the gateway returned an unexpected /api/state payload")
        return state

    def _connected_state(self) -> dict[str, Any]:
        state = self._state()
        if not state.get("connected"):
            raise RobotToolError(
                "the robot is not connected: the gateway at "
                f"{self._settings.gateway_url} is reachable but has no robot session. "
                "Call robot_connect first — no command tool works until the session is open."
            )
        return state

    def _command(
        self,
        *,
        description: str,
        method: str,
        path: str,
        body: Any,
        call: Callable[[], dict[str, Any]],
    ) -> dict[str, Any]:
        """Run a command, or in dry-run report exactly what would be sent and send nothing."""
        if self._settings.dry_run:
            return {
                "dry_run": True,
                "sent": False,
                "would_send": {"method": method, "path": path, "body": body},
                "note": (
                    "ROBOT_MCP_DRY_RUN is on: nothing was sent to the robot "
                    f"({description}). Unset ROBOT_MCP_DRY_RUN to let the agent control it."
                ),
            }
        result = call()
        return result if isinstance(result, dict) else {}

    def _settle_report(
        self, start: dict[str, Any] | None, *, timeout_s: float, grace_s: float = 0.0
    ) -> dict[str, Any]:
        """Poll until pose stable for `_SETTLE_QUIET_S` and no manual sequence is running."""
        started = self._monotonic()
        deadline = started + max(0.0, float(timeout_s))
        grace_s = max(0.0, float(grace_s))
        previous: tuple[Any, Any, Any] | None = None
        stable_since: float | None = None
        position = start
        driving: Any = None
        motion: Any = None
        while True:
            state = self._state()
            driving = state.get("driving")
            motion = state.get("motion")
            motion_active = bool(
                isinstance(motion, Mapping) and motion.get("active")
            )
            current = self._pose_from(state)
            now = self._monotonic()
            if current is not None:
                key = (current.get("x"), current.get("y"), current.get("a"))
                if key == previous:
                    if stable_since is None:
                        stable_since = now
                else:
                    stable_since = None
                previous = key
                position = current
            quiet_enough = stable_since is not None and (
                now - stable_since >= _SETTLE_QUIET_S
            )
            # No pose at all is not "settled": the bridge cannot confirm stillness without a
            # pose, so the wait runs to its deadline and reports settled: false. A tracked
            # physical motion (state.motion.active) is the gateway's own answer to "is the
            # robot still moving?" — a pulse/turn/return is not settled while it runs.
            settled = (
                driving is None
                and not motion_active
                and current is not None
                and quiet_enough
                and (now - started) >= grace_s
            )
            if settled or now >= deadline:
                return self._settle_payload(
                    settled, started, start, position, driving, motion
                )
            self._sleep(min(self._settings.poll_interval_s, max(0.0, deadline - now)))

    def _settle_payload(
        self,
        settled: bool,
        started: float,
        start: dict[str, Any] | None,
        position: dict[str, Any] | None,
        driving: Any,
        motion: Any = None,
    ) -> dict[str, Any]:
        moved = None
        if start is not None and position is not None:
            dx = position["x"] - start["x"]
            dy = position["y"] - start["y"]
            moved = {
                "dx": dx,
                "dy": dy,
                "distance_mm": round(math.hypot(dx, dy)),
                "heading_change_deg": _heading_delta(start.get("a"), position.get("a")),
            }
        return {
            "settled": bool(settled),
            "waited_s": round(self._monotonic() - started, 2),
            "driving": driving,
            "motion": motion,
            "start_position": start,
            "position": position,
            "moved": moved,
        }

    def _idle_payload(
        self,
        idle: bool,
        started: float,
        state: dict[str, Any],
        *,
        timeout: float,
        timed_out: bool,
    ) -> dict[str, Any]:
        activity = state.get("activity") if isinstance(state.get("activity"), Mapping) else {}
        robot_activity = (
            activity.get("robot") if isinstance(activity.get("robot"), Mapping) else {}
        )
        payload: dict[str, Any] = {
            "idle": idle,
            "waited_s": round(self._monotonic() - started, 2),
            "state": state.get("state"),
            "activity": robot_activity.get("state"),
            "battery": state.get("battery"),
            "driving": state.get("driving"),
            "motion": state.get("motion"),
            "position": self._pose_from(state),
        }
        if timed_out:
            payload["timeout"] = True
            payload["note"] = (
                f"still {state.get('state')} after {timeout:g}s; the job may take longer. "
                "Call robot_wait_for_idle again with a larger timeout, or robot_status to "
                "poll; robot_stop cancels."
            )
        return payload

    # -- small helpers ---------------------------------------------------------------
    @staticmethod
    def _motion_grace_s(state: Mapping[str, Any]) -> float:
        """Grace before a pulse may be reported settled, from the robot's own pulse gap.

        A self-terminating hop takes roughly one gap from send to stop (the measured T90 gap
        is 5.5 s), so a fixed 1.5 s grace can expire before the hop has visibly started. The
        gateway's `state.motion` tracker is authoritative when present; this keeps the wait
        honest against a gateway that predates it. Clamped so an ignored pulse still settles.
        """
        limits = state.get("limits") if isinstance(state.get("limits"), Mapping) else {}
        try:
            gap_s = float(limits.get("pulse_gap_ms") or 0) / 1000.0
        except (TypeError, ValueError):
            gap_s = 0.0
        return max(_MOTION_GRACE_S, min(gap_s * 0.5, _MOTION_GRACE_MAX_S))

    @staticmethod
    def _pose_from(payload: Any) -> dict[str, Any] | None:
        if not isinstance(payload, Mapping):
            return None
        position = payload.get("position") if "position" in payload else payload
        if not isinstance(position, Mapping):
            return None
        if position.get("x") is None or position.get("y") is None:
            return None
        return {
            "x": position.get("x"),
            "y": position.get("y"),
            "a": position.get("a"),
        }

    @staticmethod
    def _with_units(position: dict[str, Any] | None) -> dict[str, Any] | None:
        if position is None:
            return None
        return {**position, "units": "mm"}

    @staticmethod
    def _section(state: Mapping[str, Any], name: str) -> Mapping[str, Any]:
        capabilities = state.get("capabilities")
        if not isinstance(capabilities, Mapping):
            return {}
        section = capabilities.get(name)
        return section if isinstance(section, Mapping) else {}

    @staticmethod
    def _device(state: Mapping[str, Any]) -> dict[str, Any]:
        device = state.get("device")
        if not isinstance(device, Mapping):
            return {}
        keys = (
            "brand",
            "did",
            "name",
            "class",
            "model",
            "profile",
            "profile_label",
            "protocol",
            "profile_verified",
            "profile_supported",
        )
        return {key: device.get(key) for key in keys}

    @staticmethod
    def _require_clean_type(
        state: Mapping[str, Any], clean_type: str, what: str
    ) -> None:
        cleaning = RobotTools._section(state, "cleaning")
        supported = list(cleaning.get("clean_types") or [])
        if clean_type not in supported:
            raise RobotToolError(
                f"this robot does not support {what} (supported clean types: {supported})"
            )

    @staticmethod
    def _room_ids(rooms: Sequence[int]) -> list[int]:
        if isinstance(rooms, (str, bytes)) or not isinstance(rooms, Sequence):
            raise RobotToolError(
                "rooms must be a list of integer room ids, e.g. [1, 2] (get ids from robot_map)"
            )
        result: list[int] = []
        for room in rooms:
            try:
                number = int(room)
            except (TypeError, ValueError) as exc:
                raise RobotToolError(
                    f"room id {room!r} is not an integer (get ids from robot_map)"
                ) from exc
            if number < 0:
                raise RobotToolError(f"room id {number} must not be negative")
            if number not in result:
                result.append(number)
        if not result:
            raise RobotToolError("rooms must contain at least one room id (get ids from robot_map)")
        return result


# ======================================================================================
# module helpers
# ======================================================================================
def _int_in_range(name: str, value: Any, low: int, high: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise RobotToolError(f"{name} must be an integer") from exc
    if not low <= number <= high:
        raise RobotToolError(f"{name} must be between {low} and {high}, got {number}")
    return number


def _float_in_range(name: str, value: Any, low: float, high: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise RobotToolError(f"{name} must be a number") from exc
    if not low <= number <= high:
        raise RobotToolError(f"{name} must be between {low:g} and {high:g}, got {number:g}")
    return number


def _heading_delta(before: Any, after: Any) -> int | float | None:
    """Shortest signed rotation between two reported headings, in degrees."""
    if before is None or after is None:
        return None
    delta = (float(after) - float(before) + 180.0) % 360.0 - 180.0
    return round(delta, 1)


def _geometry(scene: Mapping[str, Any]) -> dict[str, Any]:
    """Vector polygons for a client that wants to draw the floorplan."""
    layers = scene.get("layers") if isinstance(scene.get("layers"), Mapping) else {}

    def points(layer: Mapping[str, Any]) -> list[dict[str, Any]]:
        return [
            {"x": point.get("x"), "y": point.get("y")}
            for point in layer.get("points") or []
            if isinstance(point, Mapping)
        ]

    outline = [
        {
            "id": layer.get("id"),
            "closed": layer.get("closed"),
            "points": points(layer),
        }
        for layer in layers.get("outline") or []
        if isinstance(layer, Mapping)
    ]
    rooms = [
        {
            "id": layer.get("id"),
            "room_id": layer.get("room_id"),
            "points": points(layer),
        }
        for layer in layers.get("room") or []
        if isinstance(layer, Mapping)
    ]
    return {"outline": outline, "rooms": rooms}
