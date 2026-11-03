#!/usr/bin/env python3
"""Launcher for the stdio MCP server, for AI hosts that cannot set a working directory.

MCP clients run a `command` with `args` from an unrelated cwd (usually the user's home), so
`python -m server.mcp_server` would not find the `server` package. This file inserts the
repository root on `sys.path` before importing, which makes the paste-ready config from
`python -m server.mcp_server --print-config` work from anywhere:

    "command": "/path/to/repo/.venv/bin/python",
    "args": ["/path/to/repo/tools/mcp_server.py"]

Equivalent to `python -m server.mcp_server` from the repository root. All normal MCP traffic
is stdio; diagnostics go to stderr.
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from server.mcp_server.server import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
