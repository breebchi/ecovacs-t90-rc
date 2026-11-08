# Configure an MCP client

The gateway owns the only robot session. The MCP subprocess uses its HTTP interface; start the gateway separately. See [tools and action semantics](mcp.md).

```sh
./start.sh --simulate
.venv/bin/python tools/mcp_clients.py print generic
.venv/bin/python tools/mcp_clients.py print codex
.venv/bin/python tools/mcp_clients.py verify
```

`verify` launches the configured stdio process and checks initialization/tool listing. It then probes the gateway's observation read-only. It sends no physical command. It does not prove that an AI host GUI is configured or that hardware works.

The helper supports `claude-code`, `claude-desktop`, `codex`, `opencode`, `cursor`, `vscode`, `gemini` and `generic` (run `--help` for the authoritative IDs). `print` renders the client's native configuration. `install` and `uninstall` are dry-run by default; `--apply` writes the client configuration or invokes its registration CLI. File changes preserve other servers and create a backup. Use `--home`, `--project-dir` and `--scope` for explicit configuration destinations.

For a generic stdio host, use the absolute paths printed by:

```sh
.venv/bin/python tools/mcp_server.py --print-config
```

The configuration has this shape:

```json
{
  "mcpServers": {
    "ecovacs-robot": {
      "command": "/absolute/repository/.venv/bin/python",
      "args": ["/absolute/repository/tools/mcp_server.py"],
      "env": {
        "ROBOT_MCP_GATEWAY_URL": "http://127.0.0.1:8766",
        "ROBOT_MCP_DRY_RUN": "1"
      }
    }
  }
}
```

Only include bridge wiring in the host configuration. The bridge reads environment variables, never `.env` or robot account files. Dry-run actions call service preview; stop remains real. Explicit lifecycle/control tools remain service calls. Remove `ROBOT_MCP_DRY_RUN` when real action submission is intended.

For a URL-based host, launch `.venv/bin/python tools/mcp_server.py --http --port 8767` and configure `http://127.0.0.1:8767/mcp`. `tools/mcp_clients.py print <client> --transport http` prints supported host shapes. Keep both listeners on trusted local interfaces; caller labels are not authentication.

Start with `robot_describe` and `robot_status`, explicitly connect and take control, then submit only user-authorized actions. Action tools return IDs immediately. Poll `robot_action_status` or call `robot_wait_action`; preserve the ID if a wait expires. After ambiguous network failures inspect state and retained records before resubmitting. `robot_clean_at_point` starts cleaning; it replaces the ambiguous `robot_goto`. Old local settling/idle tools have been removed.

For local verification without touching existing gateways or hardware:

```sh
.venv/bin/python -m unittest tests.test_mcp_server tests.test_mcp_clients
.venv/bin/python tests/mcp_smoke_test.py
```

The SDK smoke test owns an isolated simulator. Host-specific GUI/client integration and physical calibration require separate verification.
