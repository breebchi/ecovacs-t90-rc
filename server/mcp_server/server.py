"""MCP presentation of the common robot service; construction performs no I/O."""
from __future__ import annotations
import argparse
import asyncio
import json
import logging
import os
import sys
from dataclasses import replace
from typing import Any
from pydantic import BaseModel, ValidationError
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from ..contracts import ControlRequest, ServiceError
from .config import REPO_ROOT, McpSettings
from .gateway import GatewayClient, GatewayError, GatewayUnreachable
from .tools import RobotTools

_INSTRUCTIONS = """One robot session is owned by the separately running gateway. Read robot_describe and
robot_status first. Explicitly connect and take control before submitting actions. Actions return IDs:
acceptance and acknowledgement do not prove physical completion. Use robot_action_status or bounded
robot_wait_action; an early wait retains the same action ID. Never automatically resend after an
ambiguous submission timeout. Map point/room commands use the observed map frame and revision.
robot_clean_at_point starts cleaning, not pure navigation. Only command physical motion when asked.
Dry run uses service preview for actions. robot_stop is always real; the declared stop effect may
include return movement. Caller labels are attribution, not authentication."""

async def _expose(awaitable):
    try:
        result = await awaitable
        return result.model_dump(mode='json') if isinstance(result, BaseModel) else result
    except (ServiceError, GatewayError, ValidationError) as exc:
        prefix = f'{exc.code}: ' if isinstance(exc, ServiceError) else ''
        raise ToolError(prefix + str(exc)) from exc


def build_server(settings=None, client=None) -> MCPServer:
    settings = settings or McpSettings()
    client = client or GatewayClient(settings.gateway_url, timeout_s=settings.http_timeout_s)
    tools = RobotTools(client, settings)
    server = MCPServer(name='robot', title='Robot vacuum service', version='0.2.0', instructions=_INSTRUCTIONS)
    async def robot_describe():
        """Describe configured profile, policy and declared/effective capabilities without connecting."""
        return await _expose(client.describe())

    async def robot_status():
        """Return the shared observation with independent freshness, action and control state."""
        return await _expose(client.observe())

    async def robot_map(refresh: bool = False, include_geometry: bool = False):
        """Read the map frame/revision and opaque room IDs; refresh is read-only."""
        return await _expose(_map(client, refresh, include_geometry))

    async def robot_connect():
        """Explicitly open the one gateway robot session using read-only startup."""
        return await _expose(client.connect(tools.caller))

    async def robot_disconnect():
        """Disconnect through common lifecycle/control policy."""
        return await _expose(client.disconnect(tools.caller))

    async def robot_take_control(takeover: bool = False, reviewed_recovery: bool = False):
        """Acquire control; recovery requires explicit operator review of uncertain physical state."""
        return await _expose(client.take_control(tools.caller, ControlRequest(takeover=takeover, reviewed_recovery=reviewed_recovery)))

    async def robot_release_control():
        """Release common control ownership when permitted."""
        return await _expose(client.release_control(tools.caller))

    async def robot_heartbeat():
        """Renew manual-drive ownership; does not cancel autonomous cleaning."""
        return await _expose(client.heartbeat(tools.caller))

    async def robot_move(direction: str = "forward", pulses: int = 1):
        """Submit model-calibrated discrete movement. Returns an action ID, not physical completion."""
        return await _expose(tools.action("move", {"direction": direction, "pulses": pulses}))

    async def robot_turn(direction: str = "left", degrees: float = 45):
        """Submit an angle turn. Accuracy and availability depend on the declared model."""
        return await _expose(tools.action("turn", {"direction": direction, "degrees": degrees}))

    async def robot_clean_at_point(x: int, y: int):
        """Start cleaning at a millimetre map point in the current observed frame; may move and clean."""
        return await _expose(tools.action("clean_at_point", {"x": x, "y": y}))

    async def robot_navigate_to(x: int, y: int):
        """Navigate to a millimetre map point only when the service supports pure navigation."""
        return await _expose(tools.action("navigate_to", {"x": x, "y": y}))

    async def robot_clean_rooms(rooms: list[str], count: int = 1):
        """Submit room cleaning with opaque room IDs from robot_map."""
        return await _expose(tools.action("clean_rooms", {"rooms": rooms, "count": count}))

    async def robot_set_work_mode(mode: str):
        """Submit a supported work mode; acknowledgement and observed mode are distinct."""
        return await _expose(tools.action("work_mode", {"mode": mode}))

    async def robot_start_clean():
        """Submit automatic cleaning; returns immediately with its action ID."""
        return await _expose(tools.action("automatic_clean", {}))

    async def robot_return_to_station():
        """Submit return to station; confirmation needs fresh docking evidence."""
        return await _expose(tools.action("return_to_station", {}))

    async def robot_raw(rcp: str, body: Any = None):
        """Submit a development raw command through common policy; disabled by default."""
        return await _expose(tools.action("raw", {"rcp": rcp, "body": body}))

    async def robot_action_status(action_id: str):
        """Read the retained action and evidence; never resubmits."""
        return await _expose(client.get_action(action_id))

    async def robot_wait_action(action_id: str, timeout_s: float = 30):
        """Wait at most 30 seconds for an action state change; return the same ID even if unfinished."""
        return await _expose(client.wait_action(action_id, timeout_s=timeout_s))

    async def robot_cancel_action(action_id: str):
        """Request cancellation; stop attempt and physical interruption are separate evidence."""
        return await _expose(client.cancel(tools.caller, action_id))

    async def robot_stop():
        """Always attempt a real stop, including dry-run. May cause return movement; never implicitly connects."""
        return await _expose(client.stop(tools.caller))

    for handler in (robot_describe, robot_status, robot_map, robot_connect, robot_disconnect, robot_take_control, robot_release_control, robot_heartbeat, robot_move, robot_turn, robot_clean_at_point, robot_navigate_to, robot_clean_rooms, robot_set_work_mode, robot_start_clean, robot_return_to_station, robot_raw, robot_action_status, robot_wait_action, robot_cancel_action, robot_stop,):
        server.tool()(handler)
    return server

TOOL_NAMES = ('robot_describe', 'robot_status', 'robot_map', 'robot_connect', 'robot_disconnect', 'robot_take_control', 'robot_release_control', 'robot_heartbeat', 'robot_move', 'robot_turn', 'robot_clean_at_point', 'robot_navigate_to', 'robot_clean_rooms', 'robot_set_work_mode', 'robot_start_clean', 'robot_return_to_station', 'robot_raw', 'robot_action_status', 'robot_wait_action', 'robot_cancel_action', 'robot_stop')

async def _map(client, refresh, include_geometry):
    scene = await client.get_map(refresh=refresh)
    return scene if include_geometry else {key: value for key, value in scene.items() if key != "layers"}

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
    async def check():
        observation = await GatewayClient(settings.gateway_url, timeout_s=settings.http_timeout_s).observe()
        print('reachable: yes')
        print(f'connected: {"yes" if observation.connected else "no"}')
        print(f'tools:     {len(TOOL_NAMES)}')
    try:
        asyncio.run(check())
    except (GatewayError, ServiceError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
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
