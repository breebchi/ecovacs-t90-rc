"""MCP bridge for the robot gateway.

An AI agent (Claude Desktop, Claude Code, Cursor, …) speaks MCP to this package; this package
speaks the gateway's HTTP API. The gateway stays the single owner of the robot's cloud
session — the robot broker allows one session per device, so a second MQTT client is not an
option, and the HTTP seam is exactly what it is for.

Layout:

* `config`  — bridge wiring from `ROBOT_MCP_*` and the cwd-independent `.env` lookup;
* `gateway` — the HTTP client (stdlib `urllib`), with expected errors as data;
* `tools`   — the robot logic and safety rules, free of the MCP SDK;
* `server`  — MCP tool registration, model-facing docs, and the CLI.

Run it with `python -m server.mcp_server` (stdio) or `python tools/mcp_server.py`; see
`docs/mcp.md`.
"""

from .config import McpSettings
from .gateway import GatewayClient, GatewayError, GatewayUnreachable
from .server import TOOL_NAMES, build_server, main
from .tools import RobotToolError, RobotTools

__all__ = [
    "TOOL_NAMES",
    "GatewayClient",
    "GatewayError",
    "GatewayUnreachable",
    "McpSettings",
    "RobotToolError",
    "RobotTools",
    "build_server",
    "main",
]
