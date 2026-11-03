# Wire the robot MCP server into your AI client

This is the client-side half of the MCP story. [`docs/mcp.md`](mcp.md) documents the bridge
itself: the 14 tools, their side effects, the safety model and the verification record. This
guide is about *wiring a particular AI host to it*: the exact config file, the paste-ready
snippet, the add/list/remove commands, how to prove the host really started the server, and
what to do when it did not.

It covers the hosts we could check on this machine — **Claude Code**, **Claude Desktop**,
**OpenAI Codex CLI**, **OpenCode**, **Cursor**, **VS Code (GitHub Copilot Chat)**, **Gemini
CLI** — plus a sourced recipe for Windsurf, Cline, Zed, Continue and any other MCP client.
The helper [`tools/mcp_clients.py`](../tools/mcp_clients.py) prints, installs, removes and
verifies these configs, so you rarely have to edit a file by hand.

> **Verification status (2026-11-03, macOS, Python 3.14.7; clients: Claude Code 2.1.301,
> Claude Desktop 4.4212.0, Codex CLI 0.147.0, OpenCode 2.0.23, Cursor 3.17.8, VS Code
> 1.144.0).** Claude Code, Codex and OpenCode were exercised end-to-end in isolated `HOME`
> directories: `claude mcp list` and `opencode mcp list` report *Connected* (and the Claude
> Code `--debug` log proves it spawns the bridge), and Codex's app-server reports the spawned
> server and its 14 tools. Claude Desktop's config path and JSON shape were checked against
> the real app bundle and config file (read-only; the GUI cannot be verified headlessly), and
> Cursor and VS Code were only inspected as installed applications. Gemini CLI, Windsurf,
> Cline, Zed and Continue are *not installed here*: their sections are from the vendors'
> current documentation and are marked as such. The streamable-HTTP transport was verified
> with the MCP SDK client. No robot motion was sent while preparing this guide; the machine's
> real client configs were read at most. Details: [Verification](#8-verification-record).

---

## 1. Before you start: the gateway must be running

The MCP server is a **client of the gateway**, not a second robot driver. The robot broker
allows one session per device, so the gateway owns it and the bridge only calls the gateway's
HTTP seam (the same routes the browser uses). Start the gateway first:

```bash
./start.sh              # real robot
./start.sh --simulate   # fake robot: no account, nothing moves
```

Wait for `▸ serving on http://127.0.0.1:8766`, then leave that terminal running. If you use a
different port (`./start.sh --port 9000`), set `ROBOT_MCP_GATEWAY_URL` to match everywhere
below. The bridge never logs in and never reads the robot credentials — only the gateway
process does — so it is fine to configure a client before the robot is connected; the tools
then report `connected: false` and a hint to call `robot_connect`.

Check the wiring from a second terminal before involving any AI host:

```bash
.venv/bin/python -m server.mcp_server --check         # read-only gateway probe
.venv/bin/python tools/mcp_clients.py verify          # real stdio handshake: 14 tools
.venv/bin/python tools/mcp_clients.py status          # gateway + clients at a glance
```

`--check` sends only GETs to the gateway; `verify` starts the MCP server exactly as a client
would and only performs the MCP handshake (initialize + list_tools — no HTTP, no motion).

---

## 2. The triple every client launches

Every MCP host ultimately runs a subprocess and passes three things. Get these right and the
client-specific files below are just formatting:

| Part | Value for this checkout |
|---|---|
| `command` | `/absolute/path/to/ecovacs-t90-rc/.venv/bin/python` |
| `args` | `["/absolute/path/to/ecovacs-t90-rc/tools/mcp_server.py"]` |
| `env` | `{"ROBOT_MCP_GATEWAY_URL": "http://127.0.0.1:8766"}` |

Why those values:

- **Absolute paths, always.** MCP clients launch servers from an unrelated working directory
  (usually your home), so `python -m server.mcp_server` would not find the `server` package.
  The launcher `tools/mcp_server.py` puts the repository root on `sys.path` itself and is
  therefore cwd-independent. A relative path is the single most common setup failure.
- **That Python, not your system python.** The interpreter inside `.venv` has the `mcp` SDK
  and this checkout's dependencies installed. `tools/mcp_clients.py` resolves it for you.
- **`stdout` is the protocol.** The server writes logs to stderr only, so a client that shows
  a silent server is usually fine; look at the client's MCP log for stderr.
- **Optional dry run.** Add `"ROBOT_MCP_DRY_RUN": "1"` to the env (or pass
  `--server-dry-run` to the helper) and every command tool returns exactly what it *would*
  send, while `robot_stop` still reaches the gateway. Use it for the first session.
- Only the bridge's own settings are read: `ROBOT_MCP_*` and `LOG_LEVEL`. Credentials in
  `.env` are discarded while the bridge loads it, so the AI-host subprocess never inherits
  the robot account.

The bridge's own `--print-config` prints the generic JSON form, and so does the helper:

```bash
.venv/bin/python -m server.mcp_server --print-config
.venv/bin/python tools/mcp_clients.py print generic
```

---

## 3. The helper script (recommended)

`tools/mcp_clients.py` is a stdlib-only, repository-local script. Run it with the project's
virtualenv so `verify` can import the MCP SDK:

```bash
.venv/bin/python tools/mcp_clients.py status
.venv/bin/python tools/mcp_clients.py print codex
.venv/bin/python tools/mcp_clients.py install cursor --apply
.venv/bin/python tools/mcp_clients.py uninstall cursor --apply
.venv/bin/python tools/mcp_clients.py verify
```

What each command does:

| Command | Behaviour |
|---|---|
| `status` | Probes the gateway read-only, lists every known client (installed? configured?), and prints the add/check hint. `--json` for machines. |
| `print CLIENT` | Prints the client's native, paste-ready snippet to stdout; destination, add/remove/verify commands go to stderr, so stdout stays copyable. No writes. |
| `install CLIENT` | **Dry run by default**: shows the file update or the client CLI command. With `--apply` it merges the entry (JSON files) or runs the vendor's own `mcp add` (Claude Code, Codex). |
| `uninstall CLIENT` | Same, in reverse; removes only the `ecovacs-robot` entry and keeps everything else. For OpenCode this is the only remove command that exists. |
| `verify` | Starts the real stdio server with the configured triple, does the MCP handshake, and fails unless it lists exactly the 14 tools. No gateway contact, no motion. |

Safety properties worth knowing:

- **Config files are merged, never replaced.** Other servers and unrelated keys are kept.
- **Every changed file is backed up** next to the original as
  `<name>.bak-YYYYMMDD-HHMMSS`; a second identical install is a no-op.
- **Invalid JSON is refused untouched** with the parse error and a pointer to the file.
- **Nothing executes the robot.** The script writes client configuration and performs an MCP
  handshake; it never calls a robot tool.
- The client CLIs are only invoked with `--apply`, and only after the binary is found on
  `PATH`. For a relocated or isolated home use `--home DIR` (the CLI subprocess gets
  `HOME` set accordingly); `--project-dir DIR` chooses the project root for project-scope
  configs.

Useful options:

| Option | Meaning |
|---|---|
| `--transport stdio\|http` | Configure the stdio server (default) or the streamable-HTTP URL form; see [section 5](#5-streamable-http-transport). |
| `--scope user\|project\|local` | Where the client supports it. The script's default is `user` for every file client and `project` for VS Code; Claude Code's own CLI defaults to `local` and Gemini CLI's to `project`, so pass `--scope` when you want those. |
| `--project-dir DIR` | Project root for project-scope files (default: current directory). |
| `--server-dry-run` | Adds `ROBOT_MCP_DRY_RUN=1` to the configured env — a first session that cannot move the robot. |
| `--gateway-url URL` | Overrides the gateway URL baked into the config (also honours `ROBOT_MCP_GATEWAY_URL`). |
| `--python PATH` | Overrides the interpreter written into the config (default: `.venv/bin/python`). |
| `--home DIR` | Resolve config paths under another home directory (testing, relocated home). |
| `--format native\|json\|toml\|command` | `print` only: `toml` for Codex, `command` for the CLI form, `json` for a generic object. |

Examples:

```bash
# safe first session for every client: preview-only commands
.venv/bin/python tools/mcp_clients.py install claude-code --server-dry-run --apply

# a project-local Cursor config instead of the global one
.venv/bin/python tools/mcp_clients.py install cursor --scope project --project-dir . --apply

# URL transport (start the MCP HTTP server first, see section 5)
.venv/bin/python tools/mcp_clients.py install vscode --transport http --apply

# see what would change, write nothing
.venv/bin/python tools/mcp_clients.py install opencode
```

---

## 4. Client by client

### 4.1 Claude Code

**Config:** managed by the `claude` CLI; do not hand-edit. Three scopes (verified with
Claude Code 2.1.301):

| Scope | Stored where | Use |
|---|---|---|
| `local` (CLI default) | `~/.claude.json` under `projects.<git-root>.mcpServers` | private, this project only |
| `user` | `~/.claude.json` top-level `mcpServers` | every project on the machine |
| `project` | `.mcp.json` in the project root | shared via git; needs approval |

Precedence is local > project > user (then plugins, then claude.ai connectors). If the same
name is defined twice, `claude mcp list` warns about multiple scopes. `CLAUDE_CONFIG_DIR`
relocates `~/.claude.json` (and its backups); on macOS the `XDG_*` variables are ignored.

```bash
claude mcp add --scope user ecovacs-robot \
  -e ROBOT_MCP_GATEWAY_URL=http://127.0.0.1:8766 \
  -- /absolute/path/to/ecovacs-t90-rc/.venv/bin/python \
     /absolute/path/to/ecovacs-t90-rc/tools/mcp_server.py
```

**Order matters:** the server name comes **before** `-e`. Claude's `-e` is variadic and
swallows whatever directly follows it as another `KEY=VALUE`, so putting the name after the
env flags fails with *"Invalid environment variable format: ecovacs-robot"*. Verified both
ways; the helper emits the correct order. The JSON alternative is
`claude mcp add-json -s user ecovacs-robot '{"type":"stdio","command":"…","args":["…"],"env":{"…":"…"}}'`.

Verify and manage:

```bash
claude mcp list                  # health-checks each server; expect a Connected marker
claude mcp get ecovacs-robot     # scope, status, command, args, env
claude mcp remove ecovacs-robot --scope user
```

`claude mcp list` really launches the configured command and performs the MCP handshake —
the *Connected* line is proof the triple is correct (and it needs no gateway, only the
server process). A `claude --debug --debug-file <file> mcp list` log shows *Starting
connection*, *Successfully connected (transport: stdio)* with server capabilities
`ecovacs-robot 0.1.0`, then a clean exit; a broken command produces `ENOENT posix_spawn`
instead, which is the negative control that makes the check trustworthy.

For a **project-scoped** server (stored in the project's `.mcp.json`) the first session shows
`⏸ Pending approval (run claude to approve)` and is **not** health-checked until you approve
it interactively (approval lives in the project's `.claude/settings.local.json`). That is
normal; run `claude` in the project once.

HTTP transport (streamable HTTP; SSE is deprecated):

```bash
claude mcp add --scope user --transport http ecovacs-robot http://127.0.0.1:8767/mcp
# optional extra headers: -H "Authorization: Bearer …"
```

Helper: `install claude-code --apply` (add `--scope project --project-dir DIR` for a project
config, `--transport http` for the URL form). Docs:
<https://code.claude.com/docs/en/mcp>.

### 4.2 Claude Desktop

**Config:** the desktop app has no MCP CLI; edit its JSON file and restart the app. Verified
on this machine: Claude Desktop 4.4212.0, and the real config file exists (with an empty
`mcpServers`) — the shape below was checked against it.

| OS | File |
|---|---|
| macOS | `~/Library/Application Support/Claude/claude_desktop_config.json` |
| Linux | `$XDG_CONFIG_HOME/Claude/claude_desktop_config.json`, fallback `~/.config/Claude/…` |
| Windows | `%APPDATA%\Claude\claude_desktop_config.json` |

Open it from *Settings → Developer → Edit Config* and add the server inside the existing
`mcpServers` object (merge — do not replace the file). Claude Desktop needs **no** `type`
field for stdio:

```json
{
  "mcpServers": {
    "ecovacs-robot": {
      "command": "/absolute/path/to/ecovacs-t90-rc/.venv/bin/python",
      "args": ["/absolute/path/to/ecovacs-t90-rc/tools/mcp_server.py"],
      "env": {
        "ROBOT_MCP_GATEWAY_URL": "http://127.0.0.1:8766"
      }
    }
  }
}
```

Completely quit Claude Desktop and relaunch it — it only reads this file at startup. The
server then appears under *Settings → Developer* / Connectors, and its tools are available in
a conversation. There is no headless health check: ask the assistant *"call robot_status and
tell me the battery"*. If tools are missing, check *Settings → Developer* and
`~/Library/Logs/Claude/mcp-server-ecovacs-robot.log` (the bridge's stderr). Remote/URL MCP
servers are added in the app under *Settings → Connectors → Add custom connector*, not in
this file; keep local robot control on stdio.

Helper: `install claude-desktop --apply` merges the entry for you (a dry run prints it).
Docs: <https://modelcontextprotocol.io/docs/develop/connect-local-servers>.

### 4.3 OpenAI Codex CLI

**Config:** `~/.codex/config.toml`, managed by the `codex mcp` command. Codex additions are
TOML tables, not JSON:

```bash
codex mcp add ecovacs-robot \
  --env ROBOT_MCP_GATEWAY_URL=http://127.0.0.1:8766 \
  -- /absolute/path/to/ecovacs-t90-rc/.venv/bin/python \
     /absolute/path/to/ecovacs-t90-rc/tools/mcp_server.py
```

That writes (verified with Codex CLI 0.147.0):

```toml
[mcp_servers.ecovacs-robot]
command = "/absolute/path/to/ecovacs-t90-rc/.venv/bin/python"
args = ["/absolute/path/to/ecovacs-t90-rc/tools/mcp_server.py"]

[mcp_servers.ecovacs-robot.env]
ROBOT_MCP_GATEWAY_URL = "http://127.0.0.1:8766"
```

Verify and manage:

```bash
codex mcp list                 # config-only table; env values are masked
codex mcp list --json          # same, with the real env values
codex mcp get ecovacs-robot    # per-server view + remove hint
codex mcp remove ecovacs-robot
```

The `codex mcp` CLI only reads and writes config — it does **not** start the server (verified
with a spy wrapper command and a deliberately broken command: both still listed as
`enabled`). `Auth: Unsupported` is expected; this server needs no OAuth. To prove Codex
really launches the bridge, ask a Codex session in the repository to call `robot_status`, or
use the app-server's JSON-RPC status call headlessly:

```bash
printf '%s\n' \
  '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"clientInfo":{"name":"probe","version":"0.0.1"}}}' \
  '{"jsonrpc":"2.0","id":2,"method":"mcpServerStatus/list","params":{"detail":"full"}}' \
  | codex app-server --listen stdio://
# -> serverInfo "Ecovacs robot gateway" + the 14 tool names; the bridge really was spawned
```

Notes that matter in practice (all observed with 0.147.0):

- **No parent-env inheritance and no variable interpolation.** The server sees the per-server
  `env` table plus a minimal base (HOME, PATH, USER, TMPDIR); keep the gateway URL literal.
  `env_vars = ["NAME"]` forwards named host variables if you ever need one.
- `codex mcp add` with an existing name **replaces** that entry (exit code 0) — idempotent,
  but the previous env/args are gone. `add`/`remove` rewrite the TOML through a serializer,
  so a comment sitting directly above an `[mcp_servers.*]` table may be dropped.
- The `--` separator is mandatory, and `--env` splits on the first `=`.
- The TOML also supports `cwd`, `startup_timeout_sec`, `tool_timeout_sec`, `enabled` and
  `enabled_tools`/`disabled_tools`.
- **Project scope:** `./.codex/config.toml` is loaded for that project only when the project
  is trusted (a global `[projects."<abs path>"] trust_level = "trusted"` entry).
  `codex mcp add` always writes the global file; add a project-scoped server by hand.
  `CODEX_HOME` relocates the whole `~/.codex` directory (useful for testing).

HTTP transport:

```bash
codex mcp add ecovacs-robot --url http://127.0.0.1:8767/mcp
```

Helper: `install codex --apply` runs exactly the `codex mcp add` above; `print codex
--format toml` prints the table for hand-editing. Docs:
<https://learn.chatgpt.com/docs/extend/mcp>.

### 4.4 OpenCode

**Config:** `~/.config/opencode/opencode.json` (global) or `opencode.json` in the project
root. Project entries override global ones per server, other keys merge; OpenCode also merges
its install-dir config. Written by `opencode mcp add`, or by the helper.

```bash
opencode mcp add ecovacs-robot --global \
  --env ROBOT_MCP_GATEWAY_URL=http://127.0.0.1:8766 \
  -- /absolute/path/to/ecovacs-t90-rc/.venv/bin/python \
     /absolute/path/to/ecovacs-t90-rc/tools/mcp_server.py
# project scope: omit --global and run it from the project root
```

OpenCode 2.x writes a nested schema (verified with 2.0.23): `mcp.servers.<name>`. The
published docs still show the legacy `mcp.<name>` shape; 2.x accepts it and normalises it,
so both work — the helper writes the current schema:

```json
{
  "mcp": {
    "servers": {
      "ecovacs-robot": {
        "type": "local",
        "command": [
          "/absolute/path/to/ecovacs-t90-rc/.venv/bin/python",
          "/absolute/path/to/ecovacs-t90-rc/tools/mcp_server.py"
        ],
        "environment": {
          "ROBOT_MCP_GATEWAY_URL": "http://127.0.0.1:8766"
        }
      }
    }
  }
}
```

Verify — this one **is** a health check (it spawns the server and completes the MCP
handshake, no gateway needed):

```bash
opencode mcp list
# ✓ ecovacs-robot  connected
```

Gotchas observed with 2.0.23:

- **Cold start:** the first `opencode mcp list` right after the service starts can print
  `No MCP servers configured`; retry after ~2 s. Status symbols: `✓ connected`,
  `✗ failed: <error>`, `○ pending`, `○ disabled`.
- **No `get` and no `remove` subcommand.** `opencode mcp add` on an existing name
  overwrites it; to remove, delete the JSON entry (or run `tools/mcp_clients.py uninstall
  opencode --apply`). `opencode debug config` prints the merged config with secrets masked.
- **Disable** with `"disabled": true` in the current shape; `"enabled": false` only applies
  to the legacy shape.
- **Environment:** the parent environment is inherited and `{env:VAR}` substitution works, so
  an env value may be `{env:ROBOT_MCP_GATEWAY_URL}`; the helper writes the literal URL so the
  config is self-contained.
- OpenCode needs a writable data directory (`~/.local/share/opencode`). Under a
  sandbox/read-only home it fails even for `--version` with `EPERM … open
  …/log/opencode.log` — make the home writable or run outside the sandbox.
- `OPENCODE_CONFIG` selects a custom config file; the install-dir config (e.g.
  `~/.opencode/opencode.json`) is merged too if present.

HTTP transport: `opencode mcp add ecovacs-robot --global --url
http://127.0.0.1:8767/mcp`, or the `{"type": "remote", "url": …}` entry shown in
[section 5](#5-streamable-http-transport).

Helper: `install opencode --apply` / `uninstall opencode --apply` / `print opencode`.
Docs: <https://opencode.ai/docs/mcp-servers/>, <https://opencode.ai/docs/config/>.

### 4.5 Cursor

**Config:** a JSON file, global or per project; both are merged and a project entry wins for
the same name.

| Scope | File |
|---|---|
| global | `~/.cursor/mcp.json` |
| project | `.cursor/mcp.json` (commit it to share) |

```json
{
  "mcpServers": {
    "ecovacs-robot": {
      "command": "/absolute/path/to/ecovacs-t90-rc/.venv/bin/python",
      "args": ["/absolute/path/to/ecovacs-t90-rc/tools/mcp_server.py"],
      "env": {
        "ROBOT_MCP_GATEWAY_URL": "http://127.0.0.1:8766"
      }
    }
  }
}
```

Cursor's stdio entries do **not** need a `type`. For a URL server, replace the launch fields
with `"url": "http://127.0.0.1:8767/mcp"` (plus `headers` if needed). After editing, restart
Cursor; the server appears in the Customize page / *Settings → MCP*, and tools show up in the
agent panel (`Output → MCP Logs` has the bridge's stderr). There is no Cursor CLI for MCP
config; delete the entry (or the helper's `uninstall cursor --apply`) to remove it.

Helper: `install cursor --apply` (`--scope project --project-dir DIR` for the project file).
Docs: <https://cursor.com/docs/context/mcp>.

### 4.6 VS Code (GitHub Copilot Chat)

**Config:** VS Code currently supports two formats (see the
[configuration reference](https://code.visualstudio.com/docs/agents/reference/mcp-configuration)):

| Format | File | Top-level key |
|---|---|---|
| VS Code format | `.vscode/mcp.json` in the workspace, or the user-profile `mcp.json` | `servers` |
| Portable Copilot format | workspace-root `.mcp.json`, or `$COPILOT_HOME/mcp-config.json` (fallback `~/.copilot/mcp-config.json`) | `mcpServers` |

The helper writes the VS Code `servers` format (workspace by default, `--scope user` for the
profile file). The `type` field **is** required there:

```json
{
  "servers": {
    "ecovacs-robot": {
      "type": "stdio",
      "command": "/absolute/path/to/ecovacs-t90-rc/.venv/bin/python",
      "args": ["/absolute/path/to/ecovacs-t90-rc/tools/mcp_server.py"],
      "env": {
        "ROBOT_MCP_GATEWAY_URL": "http://127.0.0.1:8766"
      }
    }
  }
}
```

Add/verify/remove:

- *Command Palette → MCP: Add Server* walks through a guided flow; *MCP: List Servers* shows
  every configured server with start/stop/restart and its output; *MCP: Open User
  Configuration* / *MCP: Open Workspace Folder MCP Configuration* open the JSON files.
- CLI: `code --add-mcp '{"name":"ecovacs-robot","type":"stdio","command":"…","args":["…"],"env":{…}}'`
  installs into the user-profile config.
- A Copilot agent session must be in agent mode to call the tools; the first tool call is the
  real proof (ask *"use the ecovacs-robot tools to report robot_status"*).

Helper: `install vscode --apply` (workspace) or `install vscode --scope user --apply`.
Docs: <https://code.visualstudio.com/docs/agent-customization/mcp-servers>.

### 4.7 Gemini CLI

**Config:** `settings.json`, user or project; the top-level key is `mcpServers`. The CLI's
`mcp add` defaults to the **project** scope, unlike most clients.

| Scope | File |
|---|---|
| user | `~/.gemini/settings.json` |
| project (CLI default) | `.gemini/settings.json` |

```bash
gemini mcp add -s user ecovacs-robot \
  -e ROBOT_MCP_GATEWAY_URL=http://127.0.0.1:8766 \
  -- /absolute/path/to/ecovacs-t90-rc/.venv/bin/python \
     /absolute/path/to/ecovacs-t90-rc/tools/mcp_server.py
```

The JSON shape is a plain `mcpServers` object; stdio entries take `command`/`args`/`env`,
streaming HTTP uses `httpUrl` (SSE uses `url`, deprecated). Env values may reference host
variables with shell-style `$VAR` syntax; Windows `%VAR%` works too.

Verify and manage:

```bash
gemini mcp list                    # ✓ name: command (stdio) - Connected
gemini mcp remove ecovacs-robot -s user
gemini mcp enable|disable ecovacs-robot
# in a session: /mcp list
```

Gotchas:

- **Folder trust gates the health check.** stdio servers only show as *Connected* when the
  current folder is trusted; otherwise `gemini mcp list` says *Disconnected*. Run
  `gemini trust` once in the project folder (this is also a reminder that untrusted content
  should not get robot tools).
- Do **not** set `"trust": true` for `ecovacs-robot`: it bypasses all tool-call confirmation
  prompts, and for a server that can move the robot you want those prompts.
- `gemini mcp add` takes the server name before the command/URL; env/header flags come first.

Helper: `install gemini-cli --apply` (defaults to the user file; add `--scope project
--project-dir DIR` for `.gemini/settings.json`). Docs:
<https://github.com/google-gemini/gemini-cli/blob/main/docs/tools/mcp-server.md>.

### 4.8 Any other MCP client

If the client is not in the list above, the wiring is still the same triple; only the JSON key
names change. The helper's `print generic` emits the most common form:

```json
{
  "mcpServers": {
    "ecovacs-robot": {
      "command": "/absolute/path/to/ecovacs-t90-rc/.venv/bin/python",
      "args": ["/absolute/path/to/ecovacs-t90-rc/tools/mcp_server.py"],
      "env": {
        "ROBOT_MCP_GATEWAY_URL": "http://127.0.0.1:8766"
      }
    }
  }
}
```

Sourced config paths for the other clients we did not have installed (docs-only; the
installed clients above were observed on this machine). Key names differ — get the top-level
key wrong and nothing loads.

| Client | Config file(s) | Top-level key | Notes |
|---|---|---|---|
| Windsurf (now under Devin/Cognition) | `~/.config/devin/mcp_config.json` (Cortex-managed); editor discovery uses `~/.codeium/windsurf/mcp_config.json` | `mcpServers` | remote HTTP uses `"serverUrl"` (not `url`) + `headers`; the old docs domain redirects to <https://docs.devin.ai/windsurf/plugins/cascade/mcp> |
| Cline | CLI `~/.cline/data/settings/cline_mcp_settings.json` (`CLINE_MCP_SETTINGS_PATH` override); IDE config opened by *Configure MCP Servers* | `mcpServers` | remote `{"type":"streamableHttp","url":…}`; omitting `type` defaults to legacy SSE. Commands: `cline mcp add|remove` |
| Zed | `~/.config/zed/settings.json` (user), `.zed/settings.json` (project) | `context_servers` | not `mcpServers`; stdio `{command,args,env}`, remote `{url,headers}`; JSON-with-comments. Add via *Settings → AI → MCP Servers* |
| Continue | workspace `.continue/mcpServers/` (YAML/JSON files); global `config.yaml` `mcpServers` (path not independently confirmed) | `mcpServers` | agent mode only; per-server `type: sse|stdio|streamable-http`; workspace folder is the documented project scope |

Adapter checklist for a new client:

1. Find the client's config file/key (and scope) and its restart/reload rule.
2. Put the triple in its native shape; use absolute paths and literal values.
3. Verify with the client's own health check if it has one, otherwise start a session and
   call `robot_status`.
4. Add a `ClientSpec` to `tools/mcp_clients.py` (paths, container key, entry builder,
   transports, check hint) and a unit test — the registry is the guide's executable form.

---

## 5. Streamable-HTTP transport

Some hosts prefer a URL over a subprocess. Start the bridge in HTTP mode (a second process,
still a client of the gateway — it does not take the robot session):

```bash
.venv/bin/python -m server.mcp_server --http --host 127.0.0.1 --port 8767
```

The endpoint is `http://127.0.0.1:8767/mcp` (`--host`/`--port` change it). It has **no
authentication** and can drive the robot, so never bind it to `0.0.0.0` or expose it through a
tunnel. Verified with the MCP SDK client: `initialize` + `list_tools` returned all 14 tools.

| Client | URL form |
|---|---|
| Claude Code | `claude mcp add --scope user --transport http ecovacs-robot http://127.0.0.1:8767/mcp` |
| Codex CLI | `codex mcp add ecovacs-robot --url http://127.0.0.1:8767/mcp` |
| Cursor | `{"url": "http://127.0.0.1:8767/mcp"}` entry in `mcpServers` |
| VS Code | `{"type": "http", "url": "http://127.0.0.1:8767/mcp"}` in `servers` |
| OpenCode | `{"type": "remote", "url": "http://127.0.0.1:8767/mcp"}` under `mcp.servers` |
| Gemini CLI | `{"httpUrl": "http://127.0.0.1:8767/mcp"}` (streaming HTTP; `url` is SSE) |
| Windsurf | `{"serverUrl": "http://127.0.0.1:8767/mcp"}` + optional `headers` |
| others | `{"mcpServers": {"ecovacs-robot": {"url": "http://127.0.0.1:8767/mcp"}}}` is the common shape |

The helper writes these with `--transport http` (`print CLIENT --transport http` just shows
them). For Claude Desktop, leave the local server on stdio: remote connectors are added in
the app under *Settings → Connectors*, not in `claude_desktop_config.json`.

---

## 6. Safe first sessions

The robot drives. These defaults keep an agent's first session boring:

1. **Preview first.** Configure the server with `ROBOT_MCP_DRY_RUN=1` (helper:
   `--server-dry-run`). Every command tool then returns `would_send` and sends nothing;
   `robot_stop` is the one command that still reaches the gateway.
2. **Give the agent a rule, not just tools.** Add a short section to the project instruction
   file your host reads — `CLAUDE.md` (Claude Code), `AGENTS.md` (Codex, OpenCode),
   `.github/copilot-instructions.md` (VS Code), `.cursor/rules` (Cursor), `GEMINI.md`
   (Gemini CLI):
   > *The robot tools are real. Read state freely. Do not call `robot_move`, `robot_turn`,
   > `robot_goto`, `robot_clean_rooms`, `robot_start_clean`, `robot_return_to_station` or
   > `robot_raw` unless I explicitly ask for motion in that message. If anything looks wrong,
   > call `robot_stop`. Ask before any command that moves the robot.*
3. **Read one state first.** Ask for `robot_status` and check the battery, `connected`,
   `at_station` and `simulated`. Then `robot_map` if you plan to use rooms or coordinates.
4. **Keep the approvals on.** Project MCP configs need approval (Claude Code), Gemini CLI
   gates stdio servers behind folder trust, and prompting clients show a confirmation per
   tool call — those confirmations are the human check on a server that can move the robot.
   Do not set Gemini's `trust: true` or add blanket auto-approve rules for motion tools.
5. **Keep the panic button reachable.** `robot_stop` is never gated and never dry-run
   suppressed; in the UI it is the same stop. If the agent and a browser tab both drive, the
   last accepted command wins — there is no arbitration.
6. **Unattended agents are unattended drivers.** Any content the model reads can try to
   redirect it at the robot; only enable motion for sessions you are watching. The full
   threat model is in [`docs/mcp.md`](mcp.md#safety).

---

## 7. Troubleshooting

| Symptom | Likely cause and fix |
|---|---|
| Client lists no `ecovacs-robot` server | Wrong file/scope/key, or the app needs a restart. Run `tools/mcp_clients.py status` / `print CLIENT` and compare the destination path; restart the app fully (Claude Desktop, Cursor, VS Code reload window). |
| Server appears but errors on every tool | The command starts but the gateway is not reachable: test `.venv/bin/python -m server.mcp_server --check`. A bridge on `http://127.0.0.1:8766` with the gateway on another port `--port` needs `ROBOT_MCP_GATEWAY_URL` in the client env. |
| Tools exist, `robot_status` says `connected: false` | The gateway is up but its robot session is not. Call `robot_connect` (or start the gateway with `ROBOT_AUTOCONNECT=1` / `./start.sh --login`). |
| `command not found` / `ENOENT posix_spawn` in the client log | The configured interpreter path is wrong or relative. Re-read `print CLIENT` and use the absolute `.venv/bin/python`. |
| Claude Code shows `⏸ Pending approval` | A project-scoped `.mcp.json` server needs approval: run `claude` in the project and approve it. |
| `claude mcp add` fails with *Invalid environment variable format: <name>* | The name came after `-e`; put the server name before `-e` (see [section 4.1](#41-claude-code)). |
| Claude Code warns about multiple scopes | The same server name exists in user/local/project scope. Remove the stale one: `claude mcp remove <name> --scope <scope>`. |
| `codex mcp list` shows the server but tools are missing in a session | Codex config was written to another home (`CODEX_HOME`); check `codex mcp get`, then start a fresh session in the repository. |
| OpenCode shows `No MCP servers configured` or ✗ failed | Cold-start race: retry `opencode mcp list` after ~2 s. A ✗ row carries the spawn error (wrong path is typical). `opencode debug config` shows the merged config. |
| OpenCode ignores a hand-edited file | It reads `~/.config/opencode/opencode.json` (global), `./opencode.json` (project) and its install-dir file — an entry in another file may be overridden by name; restart the TUI after edits. |
| Cursor shows nothing after editing `mcp.json` | Restart Cursor; check `Output → MCP Logs`, and make sure the file is `~/.cursor/mcp.json` or `.cursor/mcp.json` with key `mcpServers`. |
| VS Code (Copilot) shows nothing | Wrong format: `.vscode/mcp.json` uses `servers` (with `"type": "stdio"`); workspace-root `.mcp.json` uses `mcpServers`. Use *MCP: List Servers* and its output; the agent session must be in agent mode. |
| Gemini CLI lists the server as *Disconnected* | The folder is not trusted: run `gemini trust`; verify the scope (the CLI's `mcp add` defaults to project, `~/.gemini/settings.json` needs `-s user`). |
| Zed ignores the entry | Zed's key is `context_servers`, not `mcpServers`; `.zed/settings.json` lets JSON-with-comments through. |
| Windsurf ignores the URL field | Remote entries use `"serverUrl"` in Windsurf/Devin's config, not `"url"`. |
| Continue shows no tools | MCP only works in agent mode; the workspace folder `.continue/mcpServers/` is the documented project scope. |
| JSON parse error after editing | The client refuses a malformed config; the helper refuses it too and does not touch the file. Fix the JSON (or restore the `.bak-…` backup the helper left). |
| Port 8767 already in use | Another `--http` bridge is running; kill it or `--port` a spare port and point the URL clients at it. |
| Bridge log needed | The server logs to stderr. Per client: Claude Code `claude --debug` and `~/Library/Caches/claude-cli-nodejs/…/mcp-logs-*`; Claude Desktop `~/Library/Logs/Claude/mcp-server-ecovacs-robot.log`; Codex `~/.codex/log` files; Cursor `Output → MCP Logs`; VS Code *MCP: List Servers → Show Output*; OpenCode its TUI logs. |
| A tool call hangs for seconds | Long tools genuinely wait (a move waits for the pulse and settled pose, `robot_wait_for_idle` up to its timeout). Check the gateway command log; use `robot_settle` to see whether the pose is still changing. |
| `robot_move` reports `sent: false` | Dry run is on in that client's env. Remove `ROBOT_MCP_DRY_RUN` and restart the server (clients cache the process). |

---

## 8. Verification record

Everything below was run on 2026-11-03 on macOS with the real user configs untouched (at most
read/stat'ed): every client command that could write config ran with an isolated
`HOME`/`CODEX_HOME`/`XDG_*` under the gitignored `.tmp/` tree, and the robot was not
commanded at all. The gateway on `127.0.0.1:8766` was already running; only read-only
`GET /api/state` probes touched it. Python 3.14.7.

| What | How | Result |
|---|---|---|
| helper unit tests | `.venv/bin/python -m unittest tests.test_mcp_clients` | 45 tests OK (rendering, merges/backups, dry runs, CLI argv, nested containers) |
| repository unit suite | `.venv/bin/python -m unittest discover -s tests -p "test_*.py"` | 635 tests OK (includes the 45 above) |
| stdio handshake | `tools/mcp_clients.py verify` | PASS · 14 tools listed |
| streamable HTTP | SDK `Client("http://127.0.0.1:8797/mcp")` against `--http --port 8797` | 14 tools, `list_tools` ok |
| Claude Code 2.1.301 | isolated `HOME`; helper `install claude-code --apply` then `claude mcp list` / `get` / `remove` | `✔ Connected`; get showed user scope and env; remove left no server |
| Claude Code spawn proof | `claude --debug --debug-file <f> mcp list` against the same entry | log shows *Starting connection* → *Successfully connected (transport: stdio)* with `ecovacs-robot 0.1.0` and 14 tools, then clean exit; a broken command gives `ENOENT posix_spawn` (negative control) |
| Claude Code project scope | isolated `HOME` + temp project; `--scope project --apply` | `.mcp.json` with `type: stdio`; list said *Pending approval* until approved (expected); remove cleaned it |
| Codex CLI 0.147.0 | isolated `CODEX_HOME`; helper `install codex --apply` → `codex mcp list` / `get` / `remove` | enabled, correct command/args/env (masked), nested env table; remove worked |
| Codex real spawn | `codex app-server --listen stdio://` + `mcpServerStatus/list` | serverInfo *Ecovacs robot gateway 0.1.0* + all 14 tools, no gateway |
| OpenCode 2.0.23 | isolated `HOME`; helper `install opencode --apply` → `opencode mcp list` → `uninstall` | `✓ ecovacs-robot connected` (a real spawn + handshake); first call hit the documented cold-start race, the retry connected; uninstall removed only our entry |
| Claude Desktop 4.4212.0 | app bundle + real config file read-only; JSON shape cross-checked with the official docs | config path exists, current `mcpServers` is empty, shape matches; GUI/tool listing is **not** verifiable headlessly (its desktop-config importer opens a TUI) |
| Cursor 3.17.8 / VS Code 1.144.0 | installed-application inspection only | VS Code's real user-profile `mcp.json` exists with the `servers` key (read-only); neither GUI was clicked, so their config shapes are docs-derived |
| Gemini CLI, Windsurf, Cline, Zed, Continue | not installed here | docs-only, with links per client (their table row in [section 4.8](#48-any-other-mcp-client)) |

Not verified: clicking through the Claude Desktop, Cursor, VS Code or Gemini CLI GUIs; a
complete agent turn calling robot tools through each host (the bridge's own tool behaviour is
covered by [`docs/mcp.md`](mcp.md#verification)); any robot motion in this work.

---

## 9. Links

- The bridge, its 14 tools, safety model and robot verification: [`docs/mcp.md`](mcp.md)
- Setup, running the gateway and the real-robot measurements: [`README.md`](../README.md)
- The helper: [`tools/mcp_clients.py`](../tools/mcp_clients.py); launcher:
  [`tools/mcp_server.py`](../tools/mcp_server.py)
- Client docs: [Claude Code](https://code.claude.com/docs/en/mcp) ·
  [Claude Desktop](https://modelcontextprotocol.io/docs/develop/connect-local-servers) ·
  [Codex CLI](https://learn.chatgpt.com/docs/extend/mcp) ·
  [OpenCode](https://opencode.ai/docs/mcp-servers/) ·
  [Cursor](https://cursor.com/docs/context/mcp) ·
  [VS Code](https://code.visualstudio.com/docs/agent-customization/mcp-servers) ·
  [Gemini CLI](https://github.com/google-gemini/gemini-cli/blob/main/docs/tools/mcp-server.md) ·
  [Windsurf](https://docs.devin.ai/windsurf/plugins/cascade/mcp) ·
  [Cline](https://docs.cline.bot/mcp/mcp-overview) ·
  [Zed](https://zed.dev/docs/ai/mcp) ·
  [Continue](https://docs.continue.dev/customize/deep-dives/mcp)
- Model Context Protocol: <https://modelcontextprotocol.io/>
