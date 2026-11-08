"""MCP presentation and typed remote transport of the shared robot service."""

from .config import McpSettings
from .gateway import GatewayClient, GatewayError, GatewayUnreachable
from .server import TOOL_NAMES, build_server, main
from .tools import RobotTools

__all__ = [
    "TOOL_NAMES",
    "GatewayClient",
    "GatewayError",
    "GatewayUnreachable",
    "McpSettings",
    "RobotTools",
    "build_server",
    "main",
]
