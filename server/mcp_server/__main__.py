"""`python -m server.mcp_server` entry point (stdio MCP server by default)."""

from .server import main

if __name__ == "__main__":
    raise SystemExit(main())
