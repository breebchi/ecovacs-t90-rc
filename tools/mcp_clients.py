#!/usr/bin/env python3
"""Print, install, uninstall and verify the robot MCP server config for AI clients.

The MCP bridge in 'server/mcp_server/' only needs a command + args + env triple; every client
hides that triple behind its own file or CLI. This script is that translation table for the
clients we have checked (Claude Code, Claude Desktop, OpenAI Codex CLI, OpenCode, Cursor,
VS Code, Gemini CLI) plus a generic JSON form for anything else, and it keeps the absolute
interpreter/launcher paths right so the host's working directory never matters.

Run it with the repository virtualenv:

    .venv/bin/python tools/mcp_clients.py status
    .venv/bin/python tools/mcp_clients.py print codex
    .venv/bin/python tools/mcp_clients.py install cursor --apply
    .venv/bin/python tools/mcp_clients.py uninstall cursor --apply
    .venv/bin/python tools/mcp_clients.py verify

'print' writes only a paste-ready snippet to stdout and hints to stderr; 'install' and
'uninstall' are dry by default and change files or run the client's CLI only with --apply.
Config files are merged, never replaced: the other entries are preserved, the previous file
is backed up next to the original, and a second identical install is a no-op.

'status' answers "is the gateway reachable and which clients are installed/configured";
'verify' launches the real stdio MCP server exactly as a client would and checks it lists
the service tools (this sends no HTTP: MCP initialize/list_tools never contact the gateway).

The step-by-step procedure, per-client config paths and troubleshooting live in
'docs/mcp-clients.md'; the bridge itself (tools, safety model, verification record) is
documented in 'docs/mcp.md'.

SAFETY: this script never drives the robot. It only writes client configuration (a dry run
by default) and, for 'verify', performs the MCP handshake. Start the gateway separately
(./start.sh, or ./start.sh --simulate) when an agent should really read or move the robot.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Sequence

#: Where this checkout lives (.../tools/mcp_clients.py -> repo root).
REPO_ROOT = Path(__file__).resolve().parent.parent

#: The MCP server name every client config uses.
DEFAULT_NAME = "ecovacs-robot"

#: The gateway's HTTP seam: the bridge defaults to this and the gateway serves it.
DEFAULT_GATEWAY_URL = "http://127.0.0.1:8766"

#: Default endpoint of the optional streamable-HTTP MCP transport (--http, port 8767).
DEFAULT_HTTP_URL = "http://127.0.0.1:8767/mcp"

#: Display only: the MCP server exposes this many tools (pinned by tests/test_mcp_server.py).
sys.path.insert(0, str(REPO_ROOT))
from server.mcp_server.server import TOOL_NAMES
TOOL_COUNT = len(TOOL_NAMES)

DOCS = "docs/mcp-clients.md"


# ======================================================================================
# server + config model
# ======================================================================================
@dataclass(frozen=True)
class Server:
    """What a client has to launch: absolute command, absolute launcher, server env."""

    name: str
    python: str
    launcher: str
    gateway_url: str
    http_url: str
    env: dict[str, str]

    @property
    def stdio_entry(self) -> dict[str, Any]:
        return {"command": self.python, "args": [self.launcher], "env": dict(self.env)}


@dataclass
class Config:
    """Resolved options for one invocation."""

    server: Server
    home: Path = field(default_factory=lambda: Path(os.environ.get("HOME") or Path.home()))
    project_dir: Path = field(default_factory=Path.cwd)
    scope: str = "user"
    transport: str = "stdio"
    apply: bool = False


# ======================================================================================
# small helpers
# ======================================================================================
class ClientConfigError(Exception):
    """A client config file exists but cannot be safely merged into."""


def _container_label(spec: "ClientSpec") -> str:
    return ".".join(spec.container)


def _walk_get(data: dict[str, Any], path: Sequence[str]) -> dict[str, Any] | None:
    """Follow a nested key path; None if any level is missing."""
    current: Any = data
    for key in path:
        if not isinstance(current, dict):
            return None
        current = current.get(key)
    return current if isinstance(current, dict) else None


def _walk_ensure(data: dict[str, Any], path: Sequence[str], where: str) -> dict[str, Any]:
    """Follow a nested key path, creating missing objects; refuse to replace a non-object."""
    current: dict[str, Any] = data
    for index, key in enumerate(path):
        value = current.get(key)
        if value is None:
            value = {}
            current[key] = value
        if not isinstance(value, dict):
            label = ".".join(path[: index + 1])
            raise ClientConfigError(
                where + ": " + repr(label) + " must be a JSON object, found "
                + type(value).__name__
            )
        current = value
    return current


def _nested_document(path: Sequence[str], name: str, entry: dict[str, Any]) -> dict[str, Any]:
    """Build {path[0]: {path[1]: {name: entry}}} for a paste-ready snippet."""
    document: dict[str, Any] = {name: entry}
    for key in reversed(path):
        document = {key: document}
    return document


def _expand(template: str, cfg: Config) -> Path:
    """Expand a config-path template: {home}, {project}, {appdata}, plus ~."""
    text = (
        template.replace("{home}", str(cfg.home))
        .replace("{project}", str(cfg.project_dir))
        .replace("{appdata}", os.environ.get("APPDATA", str(cfg.home / "AppData" / "Roaming")))
    )
    return Path(os.path.expanduser(text))


def config_path(spec: "ClientSpec", cfg: Config, scope: str) -> Path | None:
    template = spec.user_path if scope == "user" else spec.project_path
    return None if not template else _expand(template, cfg)


def _toml_string(value: str) -> str:
    """A TOML basic string. JSON string escapes are valid TOML escapes."""
    return json.dumps(value)


def _toml_table(server: Server, transport: str) -> str:
    """Codex-compatible TOML table for the server (the shape 'codex mcp add' writes:
    env is a [mcp_servers.<name>.env] sub-table, not an inline table)."""
    lines = ["[mcp_servers." + server.name + "]"]
    if transport == "http":
        lines.append("url = " + _toml_string(server.http_url))
    else:
        lines.append("command = " + _toml_string(server.python))
        lines.append("args = [" + _toml_string(server.launcher) + "]")
        lines.append("")
        lines.append("[mcp_servers." + server.name + ".env]")
        for key, value in server.env.items():
            lines.append(key + " = " + _toml_string(value))
    return "\n".join(lines) + "\n"


def _shell(argv: Sequence[str]) -> str:
    return shlex.join(argv)


def _read_json(path: Path) -> dict[str, Any]:
    """Load a JSON client config, tolerating an absent or empty file."""
    if not path.exists():
        return {}
    text = path.read_text(encoding="utf-8")
    if not text.strip():
        return {}
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ClientConfigError(
            f"{path} is not valid JSON ({exc.msg} at line {exc.lineno}); fix it first, "
            "the file was not touched"
        ) from exc
    if not isinstance(data, dict):
        raise ClientConfigError(f"{path} must contain a JSON object, found {type(data).__name__}")
    return data


def _write_json(path: Path, data: dict[str, Any]) -> Path | None:
    """Write JSON atomically, backing the previous file up first. Returns the backup path."""
    path.parent.mkdir(parents=True, exist_ok=True)
    backup: Path | None = None
    if path.exists():
        stamp = time.strftime("%Y%m%d-%H%M%S")
        backup = path.with_name(path.name + ".bak-" + stamp)
        if backup.exists():
            backup = path.with_name(path.name + ".bak-" + stamp + "-" + str(os.getpid()))
        shutil.copy2(path, backup)
    fd, tmp_name = tempfile.mkstemp(prefix="." + path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2)
            handle.write("\n")
        if path.exists():
            shutil.copymode(path, tmp_name)
        os.replace(tmp_name, path)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise
    return backup


# ======================================================================================
# client registry
# ======================================================================================
EntryBuilder = Callable[[Server, str], dict[str, Any]]
CliBuilder = Callable[[Server, str, str], list[str]]


@dataclass(frozen=True)
class ClientSpec:
    """One AI client: where its config lives and how to render/add/remove one server."""

    id: str
    label: str
    kind: str  # "json" (file merge), "cli" (client command), "print" (snippet only)
    transports: tuple[str, ...]
    config_label: str
    check_hint: str
    #: Nested key path where the client keeps its server entries (e.g. ("mcp", "servers")).
    container: tuple[str, ...] = ("mcpServers",)
    user_path: str = ""
    project_path: str = ""
    binaries: tuple[str, ...] = ()
    app_paths: tuple[str, ...] = ()
    default_scope: str = "user"
    entry: EntryBuilder | None = None
    cli_add: CliBuilder | None = None
    cli_remove: CliBuilder | None = None
    supports_scope: tuple[str, ...] = ("user",)
    formats: tuple[str, ...] = ("native",)

def _url_entry(server: Server, transport: str) -> dict[str, Any]:
    """The shape most MCP clients use for remote (streamable-HTTP) servers."""
    return {"url": server.http_url}


def _stdio(server: Server, transport: str) -> dict[str, Any]:
    return server.stdio_entry


def _cursor_entry(server: Server, transport: str) -> dict[str, Any]:
    return _url_entry(server, transport) if transport == "http" else _stdio(server, transport)


def _vscode_entry(server: Server, transport: str) -> dict[str, Any]:
    if transport == "http":
        return {"type": "http", "url": server.http_url}
    return {"type": "stdio", **server.stdio_entry}


def _opencode_entry(server: Server, transport: str) -> dict[str, Any]:
    # OpenCode 2.x schema: mcp.servers.<name>. The older (documented) shape was
    # mcp.<name> with "enabled"; 2.x still accepts it but normalises it away.
    if transport == "http":
        return {"type": "remote", "url": server.http_url}
    return {
        "type": "local",
        "command": [server.python, server.launcher],
        "environment": dict(server.env),
    }


def _gemini_entry(server: Server, transport: str) -> dict[str, Any]:
    if transport == "http":
        return {"httpUrl": server.http_url}
    return _stdio(server, transport)


def _claude_cli(server: Server, transport: str, scope: str) -> list[str]:
    # The name comes before -e: claude's -e is variadic and would swallow it as another
    # KEY=VALUE otherwise (observed with Claude Code 2.1.301).
    argv = ["claude", "mcp", "add", "--scope", scope, server.name]
    if transport == "http":
        return ["claude", "mcp", "add", "--scope", scope, "--transport", "http",
                server.name, server.http_url]
    for key, value in server.env.items():
        argv += ["-e", key + "=" + value]
    return argv + ["--", server.python, server.launcher]


def _claude_cli_remove(server: Server, transport: str, scope: str) -> list[str]:
    return ["claude", "mcp", "remove", "--scope", scope, server.name]


def _codex_cli(server: Server, transport: str, scope: str) -> list[str]:
    if transport == "http":
        return ["codex", "mcp", "add", server.name, "--url", server.http_url]
    argv = ["codex", "mcp", "add", server.name]
    for key, value in server.env.items():
        argv += ["--env", key + "=" + value]
    return argv + ["--", server.python, server.launcher]


def _codex_cli_remove(server: Server, transport: str, scope: str) -> list[str]:
    return ["codex", "mcp", "remove", server.name]


def vscode_user_config_template(platform: str | None = None) -> str:
    """VS Code's user-profile mcp.json, by platform (top-level 'servers' format)."""
    platform = platform or sys.platform
    if platform == "darwin":
        return "{home}/Library/Application Support/Code/User/mcp.json"
    if platform.startswith("win"):
        return "{appdata}/Code/User/mcp.json"
    return "{home}/.config/Code/User/mcp.json"


def claude_desktop_config_template(platform: str | None = None) -> str:
    """Claude Desktop's config file path, by platform (the script runs where the app runs)."""
    platform = platform or sys.platform
    if platform == "darwin":
        return "{home}/Library/Application Support/Claude/claude_desktop_config.json"
    if platform.startswith("win"):
        return "{appdata}/Claude/claude_desktop_config.json"
    return "{home}/.config/Claude/claude_desktop_config.json"


def _build_clients() -> dict[str, ClientSpec]:
    specs = [
        ClientSpec(
            id="claude-desktop",
            label="Claude Desktop",
            kind="json",
            transports=("stdio",),
            user_path=claude_desktop_config_template(),
            config_label="Claude Desktop config file (claude_desktop_config.json)",
            check_hint="restart Claude Desktop; the server appears under Settings -> Developer",
            app_paths=("/Applications/Claude.app",),
            entry=_stdio,
            formats=("native", "json"),
        ),
        ClientSpec(
            id="cursor",
            label="Cursor",
            kind="json",
            transports=("stdio", "http"),
            user_path="{home}/.cursor/mcp.json",
            project_path="{project}/.cursor/mcp.json",
            config_label="Cursor MCP config (~/.cursor/mcp.json or .cursor/mcp.json)",
            check_hint="restart Cursor, check Settings -> MCP, then ask the agent to call robot_status",
            binaries=("cursor",),
            app_paths=("/Applications/Cursor.app",),
            entry=_cursor_entry,
            formats=("native", "json"),
            supports_scope=("user", "project"),
        ),
        ClientSpec(
            id="vscode",
            label="VS Code (GitHub Copilot Chat)",
            kind="json",
            transports=("stdio", "http"),
            container=("servers",),
            user_path=vscode_user_config_template(),
            project_path="{project}/.vscode/mcp.json",
            config_label="VS Code MCP config (.vscode/mcp.json or user-profile mcp.json)",
            check_hint="Command Palette -> MCP: List Servers, start the server and check its output",
            binaries=("code",),
            app_paths=("/Applications/Visual Studio Code.app",),
            default_scope="project",
            entry=_vscode_entry,
            formats=("native", "json"),
            supports_scope=("user", "project"),
        ),
        ClientSpec(
            id="opencode",
            label="OpenCode",
            kind="json",
            transports=("stdio", "http"),
            container=("mcp", "servers"),
            user_path="{home}/.config/opencode/opencode.json",
            project_path="{project}/opencode.json",
            config_label="OpenCode config (~/.config/opencode/opencode.json or ./opencode.json)",
            check_hint="opencode mcp list (real health check: expect a connected marker)",
            binaries=("opencode",),
            entry=_opencode_entry,
            formats=("native", "json"),
            supports_scope=("user", "project"),
        ),
        ClientSpec(
            id="gemini-cli",
            label="Gemini CLI",
            kind="json",
            transports=("stdio", "http"),
            user_path="{home}/.gemini/settings.json",
            project_path="{project}/.gemini/settings.json",
            config_label="Gemini CLI settings (~/.gemini/settings.json or .gemini/settings.json)",
            check_hint="gemini mcp list (trust the folder first; expect Connected)",
            binaries=("gemini",),
            entry=_gemini_entry,
            formats=("native", "json"),
            supports_scope=("user", "project"),
        ),
        ClientSpec(
            id="claude-code",
            label="Claude Code",
            kind="cli",
            transports=("stdio", "http"),
            config_label="Claude Code config, written by 'claude mcp add' (~/.claude.json)",
            check_hint="claude mcp list (it health-checks each configured server)",
            binaries=("claude",),
            entry=_stdio,
            cli_add=_claude_cli,
            cli_remove=_claude_cli_remove,
            formats=("native", "command", "json"),
            supports_scope=("user", "project", "local"),
        ),
        ClientSpec(
            id="codex",
            label="OpenAI Codex CLI",
            kind="cli",
            transports=("stdio", "http"),
            user_path="{home}/.codex/config.toml",
            config_label="Codex config, written by 'codex mcp add' (~/.codex/config.toml)",
            check_hint="codex mcp list (then ask the agent to call robot_status)",
            binaries=("codex",),
            cli_add=_codex_cli,
            cli_remove=_codex_cli_remove,
            formats=("native", "command", "toml"),
            supports_scope=("user",),
        ),
        ClientSpec(
            id="generic",
            label="Any other MCP client",
            kind="print",
            transports=("stdio", "http"),
            config_label="your client's MCP config (JSON shape shown)",
            check_hint="copy the snippet into the client's own config and restart it",
            entry=_stdio,
            formats=("native", "json", "command"),
            supports_scope=(),
        ),
    ]
    return {spec.id: spec for spec in specs}


CLIENTS = _build_clients()


# ======================================================================================
# rendering
# ======================================================================================
def _json_document(spec: ClientSpec, server: Server, transport: str) -> str:
    if spec.kind == "print":
        entry = _url_entry(server, transport) if transport == "http" else server.stdio_entry
    else:
        if spec.entry is None:
            raise ClientConfigError(spec.id + " has no JSON entry shape")
        entry = spec.entry(server, transport)
    return json.dumps(_nested_document(spec.container, server.name, entry), indent=2)


def _render(spec: ClientSpec, cfg: Config, output_format: str) -> str:
    server = cfg.server
    transport = cfg.transport
    if transport not in spec.transports:
        raise ClientConfigError(
            spec.id + " does not support the " + transport + " transport (supported: "
            + ", ".join(spec.transports) + ")"
        )
    if output_format == "command":
        if spec.cli_add is None:
            raise ClientConfigError(spec.id + " has no add command; use --format json")
        return _shell(spec.cli_add(server, transport, cfg.scope))
    if output_format == "toml":
        if spec.id != "codex":
            raise ClientConfigError("--format toml is only used by Codex (TOML config)")
        return _toml_table(server, transport)
    if output_format in {"native", "json"}:
        if spec.kind == "cli" and output_format == "native":
            if spec.cli_add is None:
                raise ClientConfigError(spec.id + " has no add command")
            return _shell(spec.cli_add(server, transport, cfg.scope))
        if spec.kind == "cli":
            if transport == "http":
                entry: dict[str, Any] = {"type": "http", "url": server.http_url}
            else:
                entry = {"type": "stdio", **server.stdio_entry}
            return json.dumps({"mcpServers": {server.name: entry}}, indent=2)
        return _json_document(spec, server, transport)
    raise ClientConfigError("unsupported output format " + repr(output_format))


def _destination(spec: ClientSpec, cfg: Config) -> str:
    if spec.kind == "cli":
        return spec.config_label
    if spec.kind == "print":
        return "your client's MCP configuration"
    path = config_path(spec, cfg, cfg.scope)
    if path is None:
        raise ClientConfigError(
            spec.id + " has no " + cfg.scope + "-scope config; supported scopes: "
            + (", ".join(spec.supports_scope) or "none")
        )
    return str(path)


# ======================================================================================
# gateway probe (read-only)
# ======================================================================================
def probe_gateway(url: str, timeout_s: float = 2.0) -> dict[str, Any]:
    """GET /api/observation read-only. Returns {reachable, connected, ...}; never raises."""
    result: dict[str, Any] = {"url": url, "reachable": False, "connected": False}
    try:
        with urllib.request.urlopen(url.rstrip("/") + "/api/observation", timeout=timeout_s) as response:
            state = json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        result["error"] = str(exc)
        return result
    if not isinstance(state, dict):
        result["error"] = "the gateway answered, but not with a JSON object"
        return result
    observation = state
    state = observation.get("state") or {}
    activity = state.get("activity") if isinstance(state.get("activity"), dict) else {}
    robot = activity.get("robot") if isinstance(activity.get("robot"), dict) else {}
    result.update(
        reachable=True,
        connected=bool(observation.get("connected")),
        simulated=bool(state.get("simulated")),
        state=state.get("state"),
        battery=state.get("battery"),
        at_station=robot.get("at_station"),
    )
    return result


def describe_gateway(result: dict[str, Any]) -> str:
    if not result.get("reachable"):
        return (
            "unreachable at " + str(result["url"]) + " - start the gateway first: "
            "./start.sh (or ./start.sh --simulate)"
        )
    if not result.get("connected"):
        return (
            "reachable at " + str(result["url"]) + " - no robot session yet "
            "(the agent can call robot_connect, or start with ROBOT_AUTOCONNECT=1)"
        )
    robot = "simulated" if result.get("simulated") else "real robot"
    return (
        "reachable at " + str(result["url"]) + " - connected (" + robot + ") · "
        "state " + str(result.get("state")) + " · battery " + str(result.get("battery")) + "%"
    )


# ======================================================================================
# client detection
# ======================================================================================
def detect_binary(spec: ClientSpec) -> str | None:
    for name in spec.binaries:
        found = shutil.which(name)
        if found:
            return found
    for path in spec.app_paths:
        if Path(path).exists():
            return path
    return None


def _find_claude_entry(path: Path, name: str) -> str:
    """Claude Code keeps user/local scope inside ~/.claude.json; look for our entry."""
    try:
        data = _read_json(path)
    except ClientConfigError:
        return ""
    servers = data.get("mcpServers")
    if isinstance(servers, dict) and name in servers:
        return "user: " + str(path)
    projects = data.get("projects")
    if isinstance(projects, dict):
        for project_path, project_data in projects.items():
            project_servers = project_data.get("mcpServers") if isinstance(project_data, dict) else None
            if isinstance(project_servers, dict) and name in project_servers:
                return "local: " + str(project_path)
    return ""


def _codex_config_path(cfg: Config) -> Path:
    override = os.environ.get("CODEX_HOME")
    base = Path(os.path.expanduser(override)) if override else (cfg.home / ".codex")
    return base / "config.toml"


def configured_state(spec: ClientSpec, cfg: Config) -> tuple[str, str]:
    """Best-effort 'is our server already configured?' for the status table."""
    try:
        if spec.kind == "json":
            for scope in ("user", "project"):
                path = config_path(spec, cfg, scope)
                if path is None:
                    continue
                data = _read_json(path)
                container = _walk_get(data, spec.container)
                if container is not None and cfg.server.name in container:
                    return "yes", scope + ": " + str(path)
            return "no", ""
        if spec.id == "codex":
            path = _codex_config_path(cfg)
            if not path.exists():
                return "no", str(path)
            try:
                import tomllib

                data = tomllib.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return "?", str(path)
            servers = data.get("mcp_servers")
            if isinstance(servers, dict) and cfg.server.name in servers:
                return "yes", str(path)
            return "no", str(path)
        if spec.id == "claude-code":
            user = cfg.home / ".claude.json"
            found = _find_claude_entry(user, cfg.server.name)
            if found:
                return "yes", found
            project = cfg.project_dir / ".mcp.json"
            if project.exists():
                try:
                    data = _read_json(project)
                except ClientConfigError:
                    return "?", str(project)
                servers = data.get("mcpServers")
                if isinstance(servers, dict) and cfg.server.name in servers:
                    return "yes", str(project)
            return "?", str(user)
    except ClientConfigError:
        return "?", "unreadable config"
    return "-", ""


# ======================================================================================
# commands
# ======================================================================================
def cmd_status(cfg: Config, as_json: bool) -> int:
    server = cfg.server
    gateway = probe_gateway(server.gateway_url)
    rows = []
    for spec in CLIENTS.values():
        binary = detect_binary(spec)
        state, detail = configured_state(spec, cfg)
        rows.append(
            {
                "id": spec.id,
                "label": spec.label,
                "installed": binary is not None,
                "binary": binary,
                "configured": state,
                "detail": detail,
                "transports": list(spec.transports),
                "check": spec.check_hint,
            }
        )
    if as_json:
        print(
            json.dumps(
                {
                    "repo": str(REPO_ROOT),
                    "server": server.name,
                    "python": server.python,
                    "launcher": server.launcher,
                    "tools": TOOL_COUNT,
                    "gateway": gateway,
                    "clients": rows,
                    "docs": DOCS,
                },
                indent=2,
            )
        )
        return 0

    print("repo:      " + str(REPO_ROOT))
    print("python:    " + server.python)
    print("launcher:  " + server.launcher)
    print("server:    " + server.name + " · " + str(TOOL_COUNT) + " tools · default stdio")
    print("gateway:   " + describe_gateway(gateway))
    print()
    header = "client          installed  configured  transports   add / check"
    print(header)
    print("-" * len(header))
    for row in rows:
        add = "tools/mcp_clients.py print " + row["id"] if row["id"] != "generic" else "see --format json"
        print(
            row["id"].ljust(16)
            + ("yes" if row["installed"] else "no").ljust(11)
            + row["configured"].ljust(12)
            + "/".join(row["transports"]).ljust(13)
            + add
        )
    print()
    print("Install one:                  .venv/bin/python tools/mcp_clients.py install <client> --apply")
    print("Check the MCP server itself:  .venv/bin/python tools/mcp_clients.py verify")
    print("Guide:                        " + DOCS)
    return 0


def cmd_print(cfg: Config, spec: ClientSpec, output_format: str) -> int:
    try:
        content = _render(spec, cfg, output_format)
        destination = _destination(spec, cfg)
    except ClientConfigError as exc:
        print("error: " + str(exc), file=sys.stderr)
        return 2
    print(content)
    print(file=sys.stderr)
    print("# " + spec.label + " - " + destination, file=sys.stderr)
    if spec.cli_add is not None and spec.cli_remove is not None:
        print("# add:     " + _shell(spec.cli_add(cfg.server, cfg.transport, cfg.scope)), file=sys.stderr)
        print("# remove:  " + _shell(spec.cli_remove(cfg.server, cfg.transport, cfg.scope)), file=sys.stderr)
        print("# apply:   .venv/bin/python tools/mcp_clients.py install " + spec.id + " --apply", file=sys.stderr)
    elif spec.kind == "print":
        print("# paste:   merge the block above into the client's MCP configuration", file=sys.stderr)
    else:
        print("# write:   .venv/bin/python tools/mcp_clients.py install " + spec.id + " --apply", file=sys.stderr)
        print("# remove:  .venv/bin/python tools/mcp_clients.py uninstall " + spec.id + " --apply", file=sys.stderr)
    print("# verify:  " + spec.check_hint, file=sys.stderr)
    print("# guide:   " + DOCS, file=sys.stderr)
    return 0


def cmd_install(cfg: Config, spec: ClientSpec) -> int:
    if spec.kind == "print":
        print(
            "error: the generic client has no config file; use "
            "'tools/mcp_clients.py print generic' and paste the snippet",
            file=sys.stderr,
        )
        return 2
    if cfg.transport not in spec.transports:
        print(
            "error: " + spec.id + " does not support the " + cfg.transport + " transport "
            "(supported: " + ", ".join(spec.transports) + "); see " + DOCS,
            file=sys.stderr,
        )
        return 2
    try:
        if spec.kind == "json":
            return _install_json(cfg, spec)
        return _install_cli(cfg, spec)
    except ClientConfigError as exc:
        print("error: " + str(exc), file=sys.stderr)
        return 1


def _checked_scope(cfg: Config, spec: ClientSpec) -> str:
    if cfg.scope not in spec.supports_scope:
        supported = ", ".join(spec.supports_scope) or "none"
        raise ClientConfigError(
            spec.id + " supports scope " + supported + ", not " + repr(cfg.scope)
            + " (use --scope / --project-dir)"
        )
    return cfg.scope


def _install_json(cfg: Config, spec: ClientSpec) -> int:
    scope = _checked_scope(cfg, spec)
    path = config_path(spec, cfg, scope)
    if path is None:
        raise ClientConfigError(spec.id + " has no " + scope + "-scope config file")
    if spec.entry is None:
        raise ClientConfigError(spec.id + " has no entry shape")
    entry = spec.entry(cfg.server, cfg.transport)
    existing = _read_json(path)
    container = _walk_ensure(existing, spec.container, str(path))
    if container.get(cfg.server.name) == entry:
        print("already configured: " + spec.id + " (" + scope + ") · " + str(path))
        print("# verify:  " + spec.check_hint)
        return 0
    if not cfg.apply:
        print("# would update " + str(path) + " (" + spec.id + ", " + scope + " scope)")
        print(json.dumps(_nested_document(spec.container, cfg.server.name, entry), indent=2))
        print()
        print("Dry run: no file was changed. Re-run with --apply to write it.", file=sys.stderr)
        return 0
    container[cfg.server.name] = entry
    backup = _write_json(path, existing)
    print("configured: " + spec.id + " (" + scope + ") -> " + str(path))
    if backup is not None:
        print("backup:     " + str(backup))
    print("# verify:  " + spec.check_hint)
    return 0


def _client_env(cfg: Config) -> dict[str, str]:
    env = dict(os.environ)
    real_home = Path(os.environ.get("HOME") or Path.home())
    if cfg.home != real_home:
        env["HOME"] = str(cfg.home)
    return env


def _install_cli(cfg: Config, spec: ClientSpec) -> int:
    scope = _checked_scope(cfg, spec)
    binary_name = spec.binaries[0] if spec.binaries else spec.id
    if shutil.which(binary_name) is None:
        raise ClientConfigError(
            spec.id + " CLI not found on PATH (" + binary_name + "); install the client first"
        )
    if spec.cli_add is None:
        raise ClientConfigError(spec.id + " has no add command")
    argv = spec.cli_add(cfg.server, cfg.transport, scope)
    if not cfg.apply:
        print(_shell(argv))
        print()
        print("Dry run: the client CLI was not run. Re-run with --apply to register the server.", file=sys.stderr)
        return 0
    completed = subprocess.run(
        argv, cwd=str(cfg.project_dir), env=_client_env(cfg), text=True, capture_output=True
    )
    if completed.stdout.strip():
        print(completed.stdout.rstrip())
    if completed.returncode != 0:
        if completed.stderr.strip():
            print(completed.stderr.rstrip(), file=sys.stderr)
        print("error: " + _shell(argv) + " exited " + str(completed.returncode), file=sys.stderr)
        return 1
    print("configured: " + spec.id + " via its CLI")
    print("# verify:  " + spec.check_hint)
    return 0


def cmd_uninstall(cfg: Config, spec: ClientSpec) -> int:
    if spec.kind == "print":
        print("error: the generic client has no config file to edit", file=sys.stderr)
        return 2
    try:
        if spec.kind == "json":
            return _uninstall_json(cfg, spec)
        return _uninstall_cli(cfg, spec)
    except ClientConfigError as exc:
        print("error: " + str(exc), file=sys.stderr)
        return 1


def _uninstall_json(cfg: Config, spec: ClientSpec) -> int:
    scope = _checked_scope(cfg, spec)
    path = config_path(spec, cfg, scope)
    if path is None or not path.exists():
        print("not configured: " + spec.id + " (" + scope + ") - " + str(path) + " does not exist")
        return 0
    existing = _read_json(path)
    container = _walk_get(existing, spec.container)
    if container is None or cfg.server.name not in container:
        print(
            "not configured: " + spec.id + " (" + scope + ") - no "
            + _container_label(spec) + "." + cfg.server.name + " in " + str(path)
        )
        return 0
    if not cfg.apply:
        print("# would remove " + _container_label(spec) + "." + cfg.server.name + " from " + str(path))
        print("Dry run: no file was changed. Re-run with --apply to remove it.", file=sys.stderr)
        return 0
    container.pop(cfg.server.name, None)
    backup = _write_json(path, existing)
    print("removed:    " + spec.id + " (" + scope + ") <- " + str(path))
    if backup is not None:
        print("backup:     " + str(backup))
    return 0


def _uninstall_cli(cfg: Config, spec: ClientSpec) -> int:
    scope = _checked_scope(cfg, spec)
    binary_name = spec.binaries[0] if spec.binaries else spec.id
    if shutil.which(binary_name) is None:
        raise ClientConfigError(spec.id + " CLI not found on PATH (" + binary_name + ")")
    if spec.cli_remove is None:
        raise ClientConfigError(spec.id + " has no remove command")
    argv = spec.cli_remove(cfg.server, cfg.transport, scope)
    if not cfg.apply:
        print(_shell(argv))
        print()
        print("Dry run: the client CLI was not run. Re-run with --apply to remove the server.", file=sys.stderr)
        return 0
    completed = subprocess.run(
        argv, cwd=str(cfg.project_dir), env=_client_env(cfg), text=True, capture_output=True
    )
    if completed.stdout.strip():
        print(completed.stdout.rstrip())
    if completed.stderr.strip():
        print(completed.stderr.rstrip(), file=sys.stderr)
    if completed.returncode != 0:
        print("error: " + _shell(argv) + " exited " + str(completed.returncode), file=sys.stderr)
        return 1
    print("removed:    " + spec.id + " via its CLI")
    return 0


def handshake_params(cfg: Config) -> tuple[str, list[str], dict[str, str]]:
    """The exact stdio launch triple a client is configured with (for 'verify')."""
    python = Path(cfg.server.python)
    launcher = Path(cfg.server.launcher)
    if not python.is_file():
        raise ClientConfigError("interpreter not found: " + str(python))
    if not launcher.is_file():
        raise ClientConfigError("launcher not found: " + str(launcher) + " (is this the repository root?)")
    return str(python), [str(launcher)], dict(cfg.server.env)


def cmd_verify(cfg: Config) -> int:
    try:
        command, args, env = handshake_params(cfg)
    except ClientConfigError as exc:
        print("error: " + str(exc), file=sys.stderr)
        return 1
    try:
        from mcp import Client, StdioServerParameters
    except ModuleNotFoundError:
        print(
            "error: the MCP SDK is not importable by this interpreter. Run the script with "
            "the repository virtualenv: " + str(REPO_ROOT / ".venv" / "bin" / "python")
            + " tools/mcp_clients.py verify",
            file=sys.stderr,
        )
        return 1
    expected: set[str] = set()
    try:
        from server.mcp_server import TOOL_NAMES

        expected = set(TOOL_NAMES)
    except ModuleNotFoundError:
        pass

    params = StdioServerParameters(command=command, args=args, env=env)

    async def handshake() -> set[str]:
        async with Client(params) as client:
            listed = await client.list_tools()
            return {tool.name for tool in listed.tools}

    print("launching:   " + command + " " + args[0])
    print("gateway env: " + str(env.get("ROBOT_MCP_GATEWAY_URL")) + " (not contacted by the handshake)")
    try:
        names = asyncio.run(handshake())
    except Exception as exc:  # noqa: BLE001 - any startup failure is reported, not raised
        print("FAIL: the MCP server did not complete the handshake: " + str(exc), file=sys.stderr)
        return 1
    if expected and names != expected:
        print(
            "FAIL: the server listed " + str(len(names)) + " tools, expected " + str(len(expected))
            + ": missing " + str(sorted(expected - names)) + " unexpected " + str(sorted(names - expected)),
            file=sys.stderr,
        )
        return 1
    print("PASS: stdio handshake ok · " + str(len(names)) + " tools listed: " + ", ".join(sorted(names)))
    print("gateway:    " + describe_gateway(probe_gateway(cfg.server.gateway_url)))
    print("next:       .venv/bin/python tools/mcp_clients.py status")
    return 0


# ======================================================================================
# CLI
# ======================================================================================
def _repo_python() -> str:
    candidate = REPO_ROOT / ".venv" / "bin" / "python"
    if os.name == "nt":
        candidate = REPO_ROOT / ".venv" / "Scripts" / "python.exe"
    if candidate.is_file():
        return str(candidate)
    return sys.executable


def _default_scope(spec: ClientSpec) -> str:
    if spec.default_scope in spec.supports_scope:
        return spec.default_scope
    return spec.supports_scope[0] if spec.supports_scope else "user"


def build_config(args: argparse.Namespace) -> Config:
    gateway_url = args.gateway_url.rstrip("/")
    env = {"ROBOT_MCP_GATEWAY_URL": gateway_url}
    if args.server_dry_run:
        env["ROBOT_MCP_DRY_RUN"] = "1"
    python = str(Path(args.python).expanduser().resolve()) if args.python else _repo_python()
    server = Server(
        name=args.name,
        python=python,
        launcher=str(REPO_ROOT / "tools" / "mcp_server.py"),
        gateway_url=gateway_url,
        http_url=args.http_url.rstrip("/"),
        env=env,
    )
    home = Path(args.home).expanduser() if args.home else Path(os.environ.get("HOME") or Path.home())
    project_dir = Path(args.project_dir).expanduser() if args.project_dir else Path.cwd()
    return Config(
        server=server,
        home=home,
        project_dir=project_dir,
        scope=args.scope or "user",
        transport=args.transport,
        apply=args.apply,
    )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mcp_clients.py",
        description=(
            "Print or install the robot MCP server config for AI clients "
            "(Claude Code, Claude Desktop, Codex, OpenCode, Cursor, VS Code, Gemini CLI), "
            "and verify the stdio server handshake. Writes nothing without --apply."
        ),
        epilog="Guide: " + DOCS + " · Bridge tools/safety: docs/mcp.md",
    )
    parser.add_argument(
        "command",
        choices=["status", "print", "install", "uninstall", "verify"],
        help="action to perform",
    )
    parser.add_argument(
        "client",
        nargs="?",
        help="client id for print/install/uninstall: " + ", ".join(CLIENTS),
    )
    parser.add_argument("--apply", action="store_true", help="really write files / run the client CLI")
    parser.add_argument(
        "--gateway-url",
        default=os.environ.get("ROBOT_MCP_GATEWAY_URL", DEFAULT_GATEWAY_URL),
        help="gateway HTTP seam the bridge should talk to (default: " + DEFAULT_GATEWAY_URL + ")",
    )
    parser.add_argument(
        "--http-url",
        default=DEFAULT_HTTP_URL,
        help="streamable-HTTP MCP endpoint used by --transport http (default: " + DEFAULT_HTTP_URL + ")",
    )
    parser.add_argument("--python", default=None, help="interpreter to put in the client config (default: .venv/bin/python)")
    parser.add_argument("--name", default=DEFAULT_NAME, help="server name in the client config (default: " + DEFAULT_NAME + ")")
    parser.add_argument("--home", default=None, help="override HOME for config paths (testing / relocated home)")
    parser.add_argument("--project-dir", default=None, help="project root for project-scope configs (default: cwd)")
    parser.add_argument(
        "--scope",
        choices=["user", "project", "local"],
        default=None,
        help="config scope where the client supports it (default: client-specific)",
    )
    parser.add_argument(
        "--transport",
        choices=["stdio", "http"],
        default="stdio",
        help="MCP transport to configure (default: stdio; http needs the --http server running)",
    )
    parser.add_argument(
        "--server-dry-run",
        action="store_true",
        help="also set ROBOT_MCP_DRY_RUN=1 in the server env (first safe session)",
    )
    parser.add_argument(
        "--format",
        choices=["native", "json", "toml", "command"],
        default=None,
        help="print format (default: the client's native form)",
    )
    parser.add_argument("--json", action="store_true", help="machine-readable output for status")
    return parser


def _resolve_client(client_id: str | None) -> ClientSpec:
    if not client_id:
        raise SystemExit(
            "error: a client id is required for print/install/uninstall\n"
            "available: " + ", ".join(CLIENTS) + "\n"
            "example: .venv/bin/python tools/mcp_clients.py print codex"
        )
    spec = CLIENTS.get(client_id)
    if spec is None:
        raise SystemExit("error: unknown client " + repr(client_id) + "; available: " + ", ".join(CLIENTS))
    return spec


def main(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    spec: ClientSpec | None = None
    if args.command in {"print", "install", "uninstall"}:
        spec = _resolve_client(args.client)
        if args.scope is None:
            args.scope = _default_scope(spec)
        elif args.scope not in spec.supports_scope:
            print(
                "error: " + spec.id + " supports scope " + (", ".join(spec.supports_scope) or "none")
                + ", not " + repr(args.scope),
                file=sys.stderr,
            )
            return 2
    elif args.client is not None:
        print("error: " + args.command + " takes no client id", file=sys.stderr)
        return 2
    cfg = build_config(args)
    if args.command == "status":
        return cmd_status(cfg, args.json)
    if args.command == "verify":
        return cmd_verify(cfg)
    assert spec is not None
    if args.command == "print":
        output_format = args.format or "native"
        if output_format not in spec.formats:
            print(
                "error: " + spec.id + " does not print format " + repr(output_format)
                + " (use one of: " + ", ".join(spec.formats) + ")",
                file=sys.stderr,
            )
            return 2
        return cmd_print(cfg, spec, output_format)
    if args.command == "install":
        return cmd_install(cfg, spec)
    if args.command == "uninstall":
        return cmd_uninstall(cfg, spec)
    parser.error("unknown command " + args.command)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
