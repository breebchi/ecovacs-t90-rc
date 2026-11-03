"""HTTP client for the gateway — the MCP bridge's only way to reach the robot.

The robot broker allows exactly one session per device, so the gateway (a process the MCP
server does not own and does not import) keeps that session, and this module is just another
API client: same routes the browser and `tools/probe.py` use. That is deliberate. An MCP
server that opened its own MQTT session would kick the gateway off the broker and put two
writers on one robot.

`urllib.request` is used instead of a dependency because the bridge runs inside the MCP
host's process: fewer packages there means fewer surprises, and the gateway is on loopback
with JSON payloads. Tools call this synchronously from the MCP SDK's worker thread, so a slow
gateway cannot block the protocol loop.

Errors are split in two, because an agent reacts differently:

* `GatewayUnreachable` — nothing answered, or not the gateway. Usually "the gateway is not
  running"; the message says how to start it.
* `GatewayError` — the gateway answered with an error. The robot refused or the link failed;
  the gateway's `detail` text is the useful part and is preserved verbatim.

Both are expected failures: `server.mcp_server.server` turns them into MCP tool errors the
model can read, never into a stack trace.
"""

from __future__ import annotations

import json
import logging
import urllib.error
import urllib.request
from typing import Any
from urllib.parse import quote

from .config import DEFAULT_GATEWAY_URL

_LOGGER = logging.getLogger("mcp.gateway")

#: How long a stop/status call may take before we call the gateway gone. Not a robot timeout.
DEFAULT_TIMEOUT_S = 10.0

__all__ = ["DEFAULT_TIMEOUT_S", "GatewayClient", "GatewayError", "GatewayUnreachable"]


class GatewayError(RuntimeError):
    """The gateway answered, but refused or failed the request (4xx/5xx)."""


class GatewayUnreachable(GatewayError):
    """Nothing answered at the gateway URL — almost always "the gateway is not running"."""


class GatewayClient:
    """Typed access to the gateway's HTTP seam. No robot session, no retries, no state."""

    def __init__(self, base_url: str, *, timeout_s: float = DEFAULT_TIMEOUT_S) -> None:
        self.base_url = (base_url or "").rstrip("/")
        self.timeout_s = float(timeout_s)

    def __repr__(self) -> str:  # no credentials can be here, but keep it short
        return f"GatewayClient({self.base_url!r})"

    # -- read-only ---------------------------------------------------------------------
    def get_state(self) -> dict[str, Any]:
        """`GET /api/state` — cached state, capabilities, activity and command log."""
        return self._request("GET", "/api/state")

    def get_map(self, *, refresh: bool = False) -> dict[str, Any]:
        """`GET /api/map` — the decoded floorplan scene (cached by map revision)."""
        path = "/api/map?refresh=1" if refresh else "/api/map"
        return self._request("GET", path)

    def get_brands(self) -> dict[str, Any]:
        """`GET /api/brands` — registered brands and model catalogues (connection-free)."""
        return self._request("GET", "/api/brands")

    # -- commands ----------------------------------------------------------------------
    def connect(self) -> dict[str, Any]:
        """`POST /api/connect` — open the robot session (read-only on the robot)."""
        return self._request("POST", "/api/connect")

    def disconnect(self) -> dict[str, Any]:
        """`POST /api/disconnect` — close the robot session."""
        return self._request("POST", "/api/disconnect")

    def stop(self) -> dict[str, Any]:
        """`POST /api/stop` — panic stop: move stop, then stop an active clean."""
        return self._request("POST", "/api/stop")

    def drive(self, act: str, pulses: int = 1) -> dict[str, Any]:
        """`POST /api/drive/{act}?pulses=N` — one discrete move command (repeated N times)."""
        return self._request("POST", f"/api/drive/{quote(act, safe='')}?pulses={int(pulses)}")

    def turn(self, direction: str, degrees: float = 45.0) -> dict[str, Any]:
        """`POST /api/turn` — hold-turn by an angle, as the gateway implements it."""
        return self._request(
            "POST", "/api/turn", {"direction": direction, "degrees": degrees}
        )

    def goto(self, x: int, y: int) -> dict[str, Any]:
        """`POST /api/goto` — drive to a map point and clean it (`mapPoint`)."""
        return self._request("POST", "/api/goto", {"x": int(x), "y": int(y)})

    def rooms(self, rooms: list[int], count: int = 1) -> dict[str, Any]:
        """`POST /api/rooms` — clean the given room ids, `count` times each."""
        return self._request(
            "POST", "/api/rooms", {"rooms": [int(room) for room in rooms], "count": int(count)}
        )

    def set_mode(self, mode: str) -> dict[str, Any]:
        """`POST /api/mode` — set the work mode the robot applies to later cleans."""
        return self._request("POST", "/api/mode", {"mode": mode})

    def start_clean(self) -> dict[str, Any]:
        """`POST /api/clean` — start an automatic full clean."""
        return self._request("POST", "/api/clean")

    def return_to_station(self) -> dict[str, Any]:
        """`POST /api/charge` — send the robot back to its charging station.

        This route did not exist before the MCP bridge: the browser sends the same command
        as the WS message `{"type":"charge"}`, but a script (and an agent) needs an HTTP
        entry point. It goes through `hub.return_to_station()`, so the same capability check
        and motion interruption apply as in the UI.
        """
        return self._request("POST", "/api/charge")

    def raw(self, rcp: str, body: Any = None) -> dict[str, Any]:
        """`POST /api/raw` — one arbitrary RCP; the escape hatch, and it can move the robot."""
        return self._request("POST", "/api/raw", {"rcp": rcp, "body": body})

    # -- plumbing ----------------------------------------------------------------------
    def _request(
        self, method: str, path: str, payload: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        body: bytes | None = None
        headers = {"Accept": "application/json"}
        if payload is not None:
            body = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout_s) as response:
                _LOGGER.debug("%s %s -> HTTP %s", method, path, getattr(response, "status", "?"))
                raw = response.read()
        except urllib.error.HTTPError as exc:
            raise self._http_error(method, path, exc) from exc
        except urllib.error.URLError as exc:
            raise self._unreachable(url, getattr(exc, "reason", exc)) from exc
        except (TimeoutError, OSError) as exc:
            # socket.timeout is TimeoutError on modern Python; a refused connect can also
            # surface here when it is not wrapped in URLError.
            raise self._unreachable(url, exc) from exc

        try:
            decoded = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise GatewayUnreachable(
                f"the robot gateway at {url} answered with something that is not JSON — "
                f"is {self.base_url} really the gateway (default {DEFAULT_GATEWAY_URL})?"
            ) from exc
        if isinstance(decoded, dict):
            return decoded
        return {"value": decoded}

    def _http_error(
        self, method: str, path: str, exc: urllib.error.HTTPError
    ) -> GatewayError:
        detail = _error_detail(exc)
        # 400 = the robot's declared capabilities do not include this (the gateway checks
        # before sending); 502 = the brand link failed before the robot answered. Keeping
        # the words distinct matters: the first is a permanent "do not retry", the second
        # may be transient.
        if exc.code == 400:
            return GatewayError(f"the gateway refused {method} {path}: {detail}")
        if exc.code == 502:
            return GatewayError(
                f"the robot link failed (HTTP 502) for {method} {path}: {detail}"
            )
        return GatewayError(f"the gateway answered HTTP {exc.code} for {method} {path}: {detail}")

    def _unreachable(self, url: str, reason: Any) -> GatewayUnreachable:
        text = str(reason) if reason is not None else "no answer"
        return GatewayUnreachable(
            f"cannot reach the robot gateway at {url} ({text}). Start it with ./start.sh in "
            "the repository checkout (./start.sh --simulate for a fake robot), then check "
            "ROBOT_MCP_GATEWAY_URL."
        )


def _error_detail(exc: urllib.error.HTTPError) -> str:
    """The gateway's `{"detail": ...}` body, or a plain HTTP status when there is none."""
    try:
        raw = exc.read()
    except Exception:  # noqa: BLE001 - the body is a nicety, never a failure path
        return f"HTTP {exc.code}"
    finally:
        exc.close()  # HTTPError is a response object; unclosed ones surface as ResourceWarnings
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        text = raw.decode("utf-8", "replace").strip()
        return text or f"HTTP {exc.code}"
    if isinstance(payload, dict) and "detail" in payload:
        return str(payload["detail"])
    return json.dumps(payload)[:500] or f"HTTP {exc.code}"

