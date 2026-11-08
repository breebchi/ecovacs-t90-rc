"""Process-environment wiring for the thin MCP client; no account or .env reads."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit


#: The repository checkout (…/config.py -> server/mcp_server -> server -> repo).
REPO_ROOT = Path(__file__).resolve().parents[2]

DEFAULT_GATEWAY_URL = "http://127.0.0.1:8766"

__all__ = ["DEFAULT_GATEWAY_URL", "McpSettings", "REPO_ROOT"]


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
    def __post_init__(self) -> None:
        url = (self.gateway_url or "").strip().rstrip("/")
        if not url.startswith(("http://", "https://")):
            raise ValueError(
                "ROBOT_MCP_GATEWAY_URL must be an http(s) URL such as "
                f"{DEFAULT_GATEWAY_URL}, got {self.gateway_url!r}"
            )
        if (
            self.http_timeout_s <= 0
        ):
            raise ValueError("ROBOT_MCP_* HTTP timeout must be positive")
        # Frozen: normalise through object.__setattr__ like the gateway's Settings.
        object.__setattr__(self, "gateway_url", url)

    @property
    def gateway_port(self) -> int:
        parsed = urlsplit(self.gateway_url)
        if parsed.port is not None:
            return parsed.port
        return 443 if parsed.scheme == "https" else 80
