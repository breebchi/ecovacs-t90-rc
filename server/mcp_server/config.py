"""Settings for the MCP bridge, and the `.env` lookup that has to work without a cwd.

The MCP server is started by an AI host (Claude Desktop, Claude Code, Cursor, …) rather than
from the repository checkout, which changes two assumptions the gateway is allowed to make:

* `Path.cwd()` is the *host's* directory, so `.env` is also looked up next to the repository
  (the launcher in `tools/mcp_server.py` puts the repo root on `sys.path`, not the cwd);
* only bridge wiring belongs here. Robot policy (watchdog, pulse gap, turn rate, map units)
  is the gateway's, read from `state.limits`/`state.capabilities`; the bridge must never
  re-implement it.

The names are `ROBOT_MCP_*` so they cannot be confused with the gateway's `ROBOT_*` policy
names. Everything has a working default: the bridge is useful with no configuration at all.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from ..env import load_env_file

#: The repository checkout (…/config.py -> server/mcp_server -> server -> repo).
REPO_ROOT = Path(__file__).resolve().parents[2]

DEFAULT_GATEWAY_URL = "http://127.0.0.1:8766"

__all__ = ["DEFAULT_GATEWAY_URL", "McpSettings", "REPO_ROOT", "load_bridge_env"]


def _text(name: str, default: str) -> str:
    value = os.environ.get(name)
    return default if value is None or value.strip() == "" else value.strip()


def _number(name: str, default: float) -> float:
    raw = _text(name, "")
    if raw == "":
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _flag(name: str, default: bool) -> bool:
    raw = _text(name, "").strip().lower()
    if raw == "":
        return default
    return raw in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class McpSettings:
    """Bridge wiring, all from `ROBOT_MCP_*` with sane defaults.

    Frozen and built from the environment at construction time, like the gateway's
    `server.config.Settings`. Tests pass explicit values; production code passes nothing
    and gets the environment.
    """

    #: The gateway's HTTP base URL. The MCP server never talks to the robot directly.
    gateway_url: str = field(
        default_factory=lambda: _text("ROBOT_MCP_GATEWAY_URL", DEFAULT_GATEWAY_URL)
    )
    #: Commands report exactly what they would send and send nothing. `robot_stop` is exempt:
    #: the escape hatch must work even when the bridge is being tested in dry-run.
    dry_run: bool = field(
        default_factory=lambda: _flag("ROBOT_MCP_DRY_RUN", False)
    )
    #: One HTTP request to the local gateway. The gateway's own command round trip is short;
    #: a slow value here is almost always a hung gateway, not a slow robot.
    http_timeout_s: float = field(
        default_factory=lambda: _number("ROBOT_MCP_HTTP_TIMEOUT_S", 10.0)
    )
    #: How long a motion tool waits for the robot to stop moving before reporting
    #: `settled: false` and handing the wait to the agent (`robot_settle`).
    settle_timeout_s: float = field(
        default_factory=lambda: _number("ROBOT_MCP_SETTLE_TIMEOUT_S", 15.0)
    )
    #: Poll interval for settle/idle waits. 250 ms is enough for a 5 s pulse and keeps the
    #: gateway's single state cache warm without a polling storm.
    poll_interval_s: float = field(
        default_factory=lambda: _number("ROBOT_MCP_POLL_INTERVAL_MS", 250.0) / 1000.0
    )

    def __post_init__(self) -> None:
        url = (self.gateway_url or "").strip().rstrip("/")
        if not url.startswith(("http://", "https://")):
            raise ValueError(
                "ROBOT_MCP_GATEWAY_URL must be an http(s) URL such as "
                f"{DEFAULT_GATEWAY_URL}, got {self.gateway_url!r}"
            )
        if (
            self.http_timeout_s <= 0
            or self.settle_timeout_s <= 0
            or self.poll_interval_s <= 0
        ):
            raise ValueError("ROBOT_MCP_* timeouts and the poll interval must be positive")
        # Frozen: normalise through object.__setattr__ like the gateway's Settings.
        object.__setattr__(self, "gateway_url", url)

    @property
    def gateway_port(self) -> int:
        parsed = urlsplit(self.gateway_url)
        if parsed.port is not None:
            return parsed.port
        return 443 if parsed.scheme == "https" else 80


#: The only keys the bridge may take from `.env`. The file also holds the robot account
#: credentials (the gateway needs them, this process does not), so everything else is dropped
#: again after reading: an AI-host subprocess must not inherit an account password.
_BRIDGE_ENV_KEYS = ("LOG_LEVEL",)
_BRIDGE_ENV_PREFIX = "ROBOT_MCP_"


def _is_bridge_key(key: str) -> bool:
    return key in _BRIDGE_ENV_KEYS or key.startswith(_BRIDGE_ENV_PREFIX)


def load_bridge_env() -> Path | None:
    """Load only the bridge's own keys from `.env`, from the cwd else the repository checkout.

    Returns the file used, or None. Values already in the real environment always win, so a
    host that injects `ROBOT_MCP_GATEWAY_URL` in its MCP config is never overridden by a
    stale file. Anything the file contains that is not `ROBOT_MCP_*`/`LOG_LEVEL` (in
    particular `ECOVACS_EMAIL`/`ECOVACS_PASSWORD`) is removed from the process environment
    again, so the bridge never carries the robot account's secrets. Called from
    `server.main()` before `McpSettings` is constructed.
    """
    before = set(os.environ)
    loaded = load_env_file()
    if loaded is None:
        candidate = REPO_ROOT / ".env"
        if candidate.is_file():
            loaded = load_env_file(candidate)
    if loaded is None:
        return None
    for key in set(os.environ) - before:
        if not _is_bridge_key(key):
            os.environ.pop(key, None)
    return loaded
