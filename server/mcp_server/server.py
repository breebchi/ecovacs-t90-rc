"""The MCP server: tool registration, the model-facing documentation, and the CLI.

This is the only module that imports the MCP SDK. Everything it exposes is a thin wrapper:
the actual robot logic and the safety rules live in `tools.py`, the HTTP seam in
`gateway.py`, the wiring in `config.py`. The wrappers below are deliberately explicit
instead of loop-generated, because their docstrings *are* the tool descriptions a model
reads — wording matters as much as the code.

Why stdio: AI hosts launch MCP servers as subprocesses. Because the protocol owns stdout,
every log line goes to stderr; `--check` and `--print-config` are the only things that write
to stdout and neither is a server mode. `--http` serves the same tools over the SDK's
streamable-HTTP transport for clients that connect by URL instead.

The bridge sends no HTTP request while building or initialising: `build_server` only wires
objects together. An agent sees the robot's real state only when it calls a read tool.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from dataclasses import replace
from typing import Any

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from .config import REPO_ROOT, McpSettings, load_bridge_env
from .gateway import GatewayClient, GatewayError, GatewayUnreachable
from .tools import RobotToolError, RobotTools

__all__ = ["TOOL_NAMES", "build_server", "main"]

_VERSION = "0.1.0"

#: The tool names in this server, in display order. Kept next to the registration so a
#: reviewer can compare the two lists at a glance; the protocol tests pin it.
TOOL_NAMES: tuple[str, ...] = (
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
)

#: Sent to the client in the `initialize` result. This is the model's system-level briefing;
#: per-tool docs carry the details.
_INSTRUCTIONS = """\
This server controls a physical floor-cleaning robot through a local ecovacs-t90-rc gateway.

Start with robot_status (and robot_map when choosing a point or a room). Commands are real:
robot_move sends a self-terminating hop of roughly a metre, robot_turn a held rotation of a
few degrees of accuracy, and robot_goto / robot_clean_rooms are CLEAN commands, not joystick
positioning. Prefer one small step at a time and re-read the pose between steps.

Safety: only move the robot when the user asked for it. If the state is surprising, the robot
is near people or pets, or anything looks wrong, call robot_stop — it is never gated, never
dry-run, and always safe. Set ROBOT_MCP_DRY_RUN=1 to make every command a preview.

If the gateway is unreachable, ask the user to start it with ./start.sh — do not start a
second gateway yourself, only one process may hold the robot's session. A connected gateway
that reports connected=false needs robot_connect.
"""


def _expose(call: Any) -> Any:
    """Run one RobotTools method and translate expected failures into MCP tool errors.

    `ToolError` makes the SDK return `is_error=True` with the message as content, which the
    model reads; a bare exception would be logged as a crash and hidden from it.
    """
    try:
        return call()
    except ToolError:
        raise
    except (RobotToolError, GatewayError) as exc:
        raise ToolError(str(exc)) from exc


def build_server(
    settings: McpSettings | None = None, client: GatewayClient | None = None
) -> MCPServer:
    """Wire the tools together. Performs no network I/O and sends no robot command."""
    settings = settings or McpSettings()
    client = client or GatewayClient(
        settings.gateway_url, timeout_s=settings.http_timeout_s
    )
    tools = RobotTools(client, settings)

    server = MCPServer(
        name="ecovacs-robot",
        title="Ecovacs robot gateway",
        description=(
            "Control a floor-cleaning robot through the ecovacs-t90-rc gateway: read state "
            "and floorplan, step and turn, send it to a point, clean rooms, and stop it."
        ),
        version=_VERSION,
        instructions=_INSTRUCTIONS,
    )

    def robot_status() -> dict[str, Any]:
        """Report the robot's cached state in one cheap read: connection, device/profile,
        battery, robot state and current activity, work mode, position (mm) and heading,
        station pose, docked/at-station, clean stats, capabilities, safety limits, recent
        activity and the last command. Start here, and call it again after motion. Sends
        nothing."""
        return _expose(tools.status)

    def robot_map(refresh: bool = False, include_geometry: bool = False) -> dict[str, Any]:
        """Return the decoded floorplan: map id/name/angle, bounds in millimetres, and the
        named rooms with their ids and centre coordinates, plus where the robot and station
        are. Use room ids with robot_clean_rooms and x,y coordinates with robot_goto.
        refresh=true forces a fresh read from the robot; include_geometry=true adds the
        outline and room polygons (large). Read-only."""
        return _expose(lambda: tools.map(refresh=refresh, include_geometry=include_geometry))

    def robot_connect() -> dict[str, Any]:
        """Open the robot session on the gateway (login + cloud link). The gateway's connect
        is read-only: it sends state/map queries, never motion. Use it when robot_status says
        connected=false. In dry-run mode this is only previewed."""
        return _expose(tools.connect)

    def robot_move(direction: str = "forward", pulses: int = 1) -> dict[str, Any]:
        """Drive in one direction for one or more discrete, self-terminating pulses:
        direction is "forward" or "backward", pulses 1-10 (sent with the robot's pulse gap).
        Waits for the sequence to finish and reports the MEASURED movement, so the returned
        position is usable for the next decision. Measured on a T90: one forward pulse is
        ~0.97 m and one backward pulse ~0.41 m in about 5 s; other robots differ. Clear the
        floor first, prefer one pulse at a time, and keep robot_stop within reach."""
        return _expose(lambda: tools.move(direction=direction, pulses=pulses))

    def robot_turn(direction: str = "left", degrees: float = 45.0) -> dict[str, Any]:
        """Rotate in place: direction "left" or "right", degrees 1-360. The gateway holds the
        turn for degrees/turn_rate and then stops it; a measured T90 achieves
        15/30/45/90/180-degree steps with a few degrees of error and wheel slip. Waits for
        the rotation and reports the heading before/after. Prefer small corrections and verify
        with robot_status."""
        return _expose(lambda: tools.turn(direction=direction, degrees=degrees))

    def robot_stop() -> dict[str, Any]:
        """PANIC STOP: send stop motion immediately (never throttled) and, if the robot is
        cleaning or returning, also send stop-and-return. Takes no arguments, is never
        dry-run gated and never capability-gated. Call it whenever motion is unexpected, the
        robot is about to hit something, or a person or pet is in the way. If the gateway is
        unreachable, tell the user to stop the robot from the vendor app — the error says
        so."""
        return _expose(tools.stop)

    def robot_goto(x: int, y: int) -> dict[str, Any]:
        """Send the robot to an x,y point in the map frame (millimetres; the same frame as
        robot_map and robot_status) and clean that spot. This is a CLEAN command, not a
        joystick move: the robot drives there and vacuums/mops with its current work mode
        and needs a mapped robot. robot_status reports progress; robot_stop cancels."""
        return _expose(lambda: tools.goto(x=x, y=y))

    def robot_clean_rooms(rooms: list[int], count: int = 1) -> dict[str, Any]:
        """Clean one or more rooms by id, count times each, using the robot's CURRENT work
        mode. Get the ids and names from robot_map (for example Kitchen 2). count applies to
        each room (1..room_count_max). Call robot_set_work_mode first if the user asked for
        mop/vacuum specifically. robot_status shows progress, robot_wait_for_idle blocks
        until the clean is over, robot_stop cancels."""
        return _expose(lambda: tools.clean_rooms(rooms, count=count))

    def robot_set_work_mode(mode: str = "vacuum") -> dict[str, Any]:
        """Set the work mode the robot applies to its NEXT clean: "vacuum", "mop",
        "vacuumAndMop" or "mopAfterVacuum". Does not change a clean already running. A
        rejected mode lists the supported ones."""
        return _expose(lambda: tools.set_work_mode(mode=mode))

    def robot_start_clean() -> dict[str, Any]:
        """Start an automatic full clean: the robot maps and cleans the whole floor in its
        current work mode. Long autonomous command (minutes) — report that it started, then
        poll robot_status or call robot_wait_for_idle. robot_stop cancels."""
        return _expose(tools.start_clean)

    def robot_return_to_station() -> dict[str, Any]:
        """Send the robot back to its charging station (the charge command), stopping any
        manual pulse sequence first. Long autonomous command; check robot_status for
        progress. Refused when the robot declares no charging station."""
        return _expose(tools.return_to_station)

    def robot_raw(rcp: str, body: Any = None) -> dict[str, Any]:
        """Escape hatch: send one arbitrary RCP command with an optional JSON body — the raw
        console equivalent. This bypasses the bridge's capability and safety checks and can
        move the robot, so only use it when the user explicitly asks for a command the other
        tools do not cover. A read-only example: rcp="getPos", body=["deebotPos"]."""
        return _expose(lambda: tools.raw(rcp, body))

    def robot_settle(timeout_s: float = 15.0) -> dict[str, Any]:
        """Wait until the robot's pose stops changing; sends no command. Useful after motion
        started elsewhere (the UI, another script, or a move/turn call whose wait expired).
        Returns the final position, measured delta and heading change; settled=false means it
        was still moving when timeout_s expired. Read-only."""
        return _expose(lambda: tools.settle(timeout_s=timeout_s))

    def robot_wait_for_idle(timeout_s: float = 60.0) -> dict[str, Any]:
        """Block until the robot is no longer cleaning or returning and no manual sequence is
        running, polling the cached state (sends nothing). Use it to wait out a clean/return
        started by robot_start_clean, robot_clean_rooms or robot_return_to_station. timeout_s
        caps the wait (max 600 s); on timeout it returns idle=false with the current state —
        call it again or poll robot_status."""
        return _expose(lambda: tools.wait_for_idle(timeout_s=timeout_s))

    registered = (
        robot_status,
        robot_map,
        robot_connect,
        robot_move,
        robot_turn,
        robot_stop,
        robot_goto,
        robot_clean_rooms,
        robot_set_work_mode,
        robot_start_clean,
        robot_return_to_station,
        robot_raw,
        robot_settle,
        robot_wait_for_idle,
    )
    for function in registered:
        server.add_tool(function, name=function.__name__)
    return server


# --------------------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------------------
def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m server.mcp_server",
        description=(
            "MCP server for the ecovacs-t90-rc robot gateway, built on the official MCP SDK. "
            "Defaults to the stdio transport an AI host launches; --http serves the same "
            "tools over streamable HTTP."
        ),
    )
    parser.add_argument(
        "--http",
        action="store_true",
        help="serve MCP over the streamable-HTTP transport instead of stdio",
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="bind address for --http (default: 127.0.0.1; do not expose it publicly)",
    )
    parser.add_argument(
        "--port", type=int, default=8767, help="port for --http (default: 8767)"
    )
    parser.add_argument(
        "--gateway-url",
        default=None,
        help="override ROBOT_MCP_GATEWAY_URL (the gateway's HTTP base URL)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="force dry-run even when ROBOT_MCP_DRY_RUN is not set",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="probe the gateway, print a short summary and exit",
    )
    parser.add_argument(
        "--print-config",
        action="store_true",
        help="print a paste-ready MCP client config for this checkout and exit",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Entry point for `python -m server.mcp_server` and `tools/mcp_server.py`."""
    args = _parser().parse_args(argv)
    load_bridge_env()
    overrides: dict[str, Any] = {}
    if args.gateway_url:
        overrides["gateway_url"] = args.gateway_url
    if args.dry_run:
        overrides["dry_run"] = True
    try:
        settings = replace(McpSettings(), **overrides) if overrides else McpSettings()
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if args.check:
        return _check(settings)
    if args.print_config:
        return _print_config(settings)

    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO"),
        format="%(levelname)-7s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    server = build_server(settings)
    if args.http:
        print(
            f"serving MCP over streamable HTTP on http://{args.host}:{args.port}/mcp "
            "(Ctrl-C to stop)",
            file=sys.stderr,
        )
        server.run(transport="streamable-http", host=args.host, port=args.port)
    else:
        server.run()
    return 0


def _check(settings: McpSettings) -> int:
    """Human-facing readiness probe. Never sends motion; the gateway answers read-only."""
    client = GatewayClient(settings.gateway_url, timeout_s=settings.http_timeout_s)
    print(f"gateway:   {settings.gateway_url}")
    try:
        state = client.get_state()
    except GatewayUnreachable as exc:
        print(f"reachable: no\n\n{exc}", file=sys.stderr)
        return 1
    except GatewayError as exc:
        print(f"reachable: no\n\nthe gateway answered with an error: {exc}", file=sys.stderr)
        return 1

    print("reachable: yes")
    print(f"tools:     {len(TOOL_NAMES)}")
    print(f"dry_run:   {settings.dry_run}")
    if not state.get("connected"):
        print("connected: no")
        print(
            "hint:      the gateway is up but no robot session is open; call robot_connect "
            "(or start with ROBOT_AUTOCONNECT=1)."
        )
        return 0

    activity = state.get("activity") if isinstance(state.get("activity"), dict) else {}
    robot_activity = activity.get("robot") or {}
    device = state.get("device") or {}
    position = state.get("position") or {}
    map_state = state.get("map") or {}
    capabilities = state.get("capabilities") or {}
    print(f"connected: yes ({'simulated' if state.get('simulated') else 'real robot'})")
    print(
        "device:    "
        f"{device.get('name') or device.get('model') or 'unknown robot'} · "
        f"{device.get('profile_label') or device.get('profile') or 'unknown profile'} · "
        f"{device.get('protocol') or 'unknown protocol'}"
    )
    print(
        "state:     "
        f"{state.get('state')} (activity {robot_activity.get('state')}) · "
        f"battery {state.get('battery')}% · mode {state.get('work_mode')}"
    )
    print(
        "pose:      "
        f"x={position.get('x')} y={position.get('y')} a={position.get('a')} (mm); "
        f"at station {robot_activity.get('at_station')}"
    )
    print(
        "map:       "
        f"loaded {bool(map_state.get('loaded'))} · rooms {map_state.get('rooms')} · "
        f"mid {map_state.get('mid')}"
    )
    drive = capabilities.get("drive") or {}
    cleaning = capabilities.get("cleaning") or {}
    print(f"caps:      drive {drive.get('acts')} · clean {cleaning.get('clean_types')}")
    print()
    print("ready: point your MCP client at this server (--print-config prints the snippet).")
    return 0


def _print_config(settings: McpSettings) -> int:
    """Paste-ready stdio config, with absolute paths so a host's cwd does not matter."""
    launcher = REPO_ROOT / "tools" / "mcp_server.py"
    env = {"ROBOT_MCP_GATEWAY_URL": settings.gateway_url}
    if settings.dry_run:
        env["ROBOT_MCP_DRY_RUN"] = "1"
    config = {
        "mcpServers": {
            "ecovacs-robot": {
                "command": sys.executable,
                "args": [str(launcher)],
                "env": env,
            }
        }
    }
    print(json.dumps(config, indent=2))
    print(
        "\n# Start the gateway first (./start.sh, or ./start.sh --simulate for a fake robot).",
        file=sys.stderr,
    )
    return 0
