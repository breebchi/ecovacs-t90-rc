"""HTTP + WebSocket API in front of the single robot hub.

The point of this layer is to be a *stable seam*. The hub talks to whichever brand driver the
registry built; adding a brand changes nothing here. Keep the surface small and documented.

    GET  /api/state           current cached state + command log + capabilities
    GET  /api/brands          registered brands and their model catalogues (no connection)
    GET  /api/map             decoded floorplan scene (cached; ?refresh=1 re-fetches)
    GET  /api/trace           cached clean trace (read-only; ?refresh=1 re-reads)
    POST /api/connect         log in and open the MQTT session
    POST /api/disconnect      close it
    POST /api/stop            panic stop (always allowed, never throttled)
    POST /api/drive/{act}     forward|backward|turnLeft|turnRight|stop (when supported)
    POST /api/turn            {"direction": "left"|"right", "degrees": 90}
    POST /api/goto            {"x": -2900, "y": -5500}
    POST /api/rooms           {"rooms": [3, 7], "count": 1}
    POST /api/mode            {"mode": "vacuum" | "mop" | "vacuumAndMop"}
    POST /api/clean           start an automatic clean
    POST /api/charge          return to the charging station (the WS `charge` message as HTTP)
    POST /api/raw             {"rcp": "getPos", "body": ["deebotPos"]}
    WS   /ws                  bidirectional: commands in, state out

Only one WebSocket connection holds the *drive lease* at a time; the rest are observers.
Two tabs both sending forward and stop is how robots hit walls.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from uuid import uuid4

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .brands import register_builtin_brands
from .config import Settings
from .env import load_env_file
from .hub import RobotHub
from .robot import CANONICAL_DRIVE_ACTS, RobotCommandError, UnsupportedCommand, describe_brands

# Load .env before Settings is constructed (holder, below, reads it at import time).
# Values from the real environment take precedence over the file.
ENV_FILE = load_env_file()

# The one place the gateway core mentions a brand package. Register the built-in plugins
# before the holder (below) can ask the registry for a driver by name.
register_builtin_brands()

logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"), format="%(levelname)-7s %(name)s: %(message)s")
_LOGGER = logging.getLogger("api")
if ENV_FILE is not None:
    _LOGGER.debug("loaded credentials from %s", ENV_FILE)

WEB_DIR = Path(__file__).resolve().parent.parent / "web"


def _autoconnect_enabled() -> bool:
    """ROBOT_AUTOCONNECT wins; ECOVACS_AUTOCONNECT keeps existing .env files working."""
    for name in ("ROBOT_AUTOCONNECT", "ECOVACS_AUTOCONNECT"):
        raw = os.environ.get(name)
        if raw not in (None, ""):
            return raw.strip().lower() in {"1", "true", "yes", "on"}
    return False


class HubHolder:
    """Lazily created hub, so the server boots without credentials (UI dev, simulation)."""

    def __init__(self) -> None:
        self.hub: RobotHub | None = None
        self.settings = Settings()
        self.driver: str | None = None
        self._lock = asyncio.Lock()

    async def get(self) -> RobotHub:
        async with self._lock:
            if self.hub is None:
                hub = RobotHub(self.settings)
                await hub.start()
                self.hub = hub
            return self.hub

    async def shutdown(self) -> None:
        if self.hub is not None:
            await self.hub.close()
            self.hub = None


holder = HubHolder()


@asynccontextmanager
async def lifespan(_: FastAPI):
    if _autoconnect_enabled():
        try:
            await holder.get()
        except Exception as exc:  # noqa: BLE001 - do not refuse to boot
            _LOGGER.error("autoconnect failed: %s", exc)
    yield
    await holder.shutdown()


app = FastAPI(title="ecovacs-t90-rc", version="0.1.0", lifespan=lifespan)


# --------------------------------------------------------------------------------------
# models
# --------------------------------------------------------------------------------------
class GotoRequest(BaseModel):
    x: int
    y: int


class RoomsRequest(BaseModel):
    rooms: list[int] = Field(min_length=1)
    # The upper bound is a robot capability (cleaning.room_count_max), checked by the hub;
    # hard-coding 5 here would reject a brand that supports more (or wrongly accept fewer).
    count: int = Field(default=1, ge=1)


class ModeRequest(BaseModel):
    mode: str


class TurnRequest(BaseModel):
    direction: str
    degrees: float = 45.0


class RawRequest(BaseModel):
    rcp: str
    body: Any = None


# --------------------------------------------------------------------------------------
# routes
# --------------------------------------------------------------------------------------
@app.get("/api/state")
async def api_state() -> JSONResponse:
    if holder.hub is None:
        return JSONResponse({"connected": False, "log": [], "device": {}})
    return JSONResponse(holder.hub.state)


@app.get("/api/brands")
async def api_brands() -> JSONResponse:
    """Every registered brand and its model catalogue.

    Read-only and connection-free: registration happens once at import time, so this
    describes what this gateway *can* drive, not what is connected right now. A profile
    reports its protocol label and whether it was measured on hardware.
    """
    return JSONResponse({"brands": describe_brands()})


@app.get("/api/trace")
async def api_trace(refresh: bool = False) -> JSONResponse:
    """The last decoded clean trace, served from the hub cache (read-only, GET only).

    `refresh=1` forces one full `read_mission()` trace read; the default answer never touches
    the robot. Disconnected -> 503, profile without the trace capability -> 409, both with
    empty `points` and an `error` string. A failed refresh keeps the cached points.
    """
    if holder.hub is None:
        payload = {
            "clean_id": None,
            "mid": None,
            "total": 0,
            "points": [],
            "updated": None,
            "error": "robot is not connected",
        }
        return JSONResponse(payload, status_code=503)
    payload, status_code = await holder.hub.trace_payload(refresh=refresh)
    return JSONResponse(payload, status_code=status_code)


@app.get("/api/map")
async def api_map(refresh: bool = False) -> JSONResponse:
    """The decoded floorplan, cached by map revision. Read-only and driver-independent."""
    if holder.hub is None:
        return JSONResponse({"connected": False, "map": None})
    try:
        scene = await holder.hub.ensure_map(refresh=refresh)
    except Exception as exc:  # noqa: BLE001 - the UI needs the reason, not a stack trace
        return JSONResponse(
            {"connected": True, "map": None, "error": str(exc)},
            status_code=502,
        )
    return JSONResponse({"connected": True, "map": scene})


@app.post("/api/connect")
async def api_connect() -> dict[str, Any]:
    try:
        hub = await holder.get()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {"ok": True, "device": hub.state.get("device")}


@app.post("/api/disconnect")
async def api_disconnect() -> dict[str, Any]:
    await holder.shutdown()
    return {"ok": True}


@app.post("/api/stop")
async def api_stop() -> dict[str, Any]:
    if holder.hub is not None:
        await holder.hub.stop_everything()
    return {"ok": True}


@app.post("/api/drive/{act}")
async def api_drive(act: str, pulses: int = 1) -> dict[str, Any]:
    if act not in CANONICAL_DRIVE_ACTS:
        raise HTTPException(status_code=400, detail=f"act must be one of {sorted(CANONICAL_DRIVE_ACTS)}")
    hub = await holder.get()
    if act not in hub.capabilities.motion.acts:
        supported = sorted(hub.capabilities.motion.acts)
        raise HTTPException(
            status_code=400,
            detail=f"this robot does not support {act!r} (supported: {supported})",
        )
    try:
        await hub.drive(act, pulses)
    except RobotCommandError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {"ok": True, "pulses": max(1, min(pulses, 10))}


@app.post("/api/turn")
async def api_turn(req: TurnRequest) -> dict[str, Any]:
    hub = await holder.get()
    try:
        await hub.turn(req.direction, req.degrees)
    except (ValueError, UnsupportedCommand) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RobotCommandError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {"ok": True, "direction": req.direction, "degrees": req.degrees}


@app.post("/api/goto")
async def api_goto(req: GotoRequest) -> dict[str, Any]:
    hub = await holder.get()
    try:
        await hub.goto(req.x, req.y)
    except (ValueError, UnsupportedCommand) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RobotCommandError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {"ok": True}


@app.post("/api/rooms")
async def api_rooms(req: RoomsRequest) -> dict[str, Any]:
    hub = await holder.get()
    try:
        await hub.clean_rooms(req.rooms, req.count)
    except (ValueError, UnsupportedCommand) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RobotCommandError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {"ok": True}


@app.post("/api/mode")
async def api_mode(req: ModeRequest) -> dict[str, Any]:
    hub = await holder.get()
    try:
        await hub.set_mode(req.mode)
    except (ValueError, UnsupportedCommand) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RobotCommandError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {"ok": True}


@app.post("/api/clean")
async def api_clean() -> dict[str, Any]:
    hub = await holder.get()
    try:
        await hub.start_clean()
    except (ValueError, UnsupportedCommand) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RobotCommandError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {"ok": True}


@app.post("/api/charge")
async def api_charge() -> dict[str, Any]:
    """Return to the charging station.

    The browser sends this as the WS message `{"type": "charge"}`; scripts (and the MCP
    bridge in `server/mcp_server/`) need the same command over HTTP. Routing through
    `hub.return_to_station()` keeps the capability check and the motion interruption the UI
    relies on, so a pending manual pulse cannot race the return.
    """
    hub = await holder.get()
    try:
        await hub.return_to_station()
    except (ValueError, UnsupportedCommand) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RobotCommandError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {"ok": True}


@app.post("/api/raw")
async def api_raw(req: RawRequest) -> dict[str, Any]:
    hub = await holder.get()
    try:
        reply = await hub.send(req.rcp, req.body)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RobotCommandError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {"ok": True, "reply": reply}


# --------------------------------------------------------------------------------------
# websocket
# --------------------------------------------------------------------------------------
@app.websocket("/ws")
async def ws_endpoint(websocket: WebSocket) -> None:
    await websocket.accept()
    client_id = uuid4().hex[:8]
    queue: asyncio.Queue[Any] = asyncio.Queue(maxsize=32)
    unsubscribe = None
    if holder.hub is not None:
        unsubscribe = holder.hub.subscribe(queue)
    if holder.driver is None or holder.driver not in _live_connections:
        holder.driver = client_id
    _live_connections.add(client_id)

    async def pump() -> None:
        while True:
            state = await queue.get()
            await websocket.send_json({"type": "state", "is_driver": holder.driver == client_id, **state})

    pump_task = asyncio.create_task(pump())
    try:
        await websocket.send_json(
            {
                "type": "state",
                "is_driver": holder.driver == client_id,
                **(holder.hub.state if holder.hub else {"connected": False, "device": {}, "log": []}),
            }
        )
        while True:
            message = json.loads(await websocket.receive_text())
            kind = message.get("type")
            if kind == "claim":
                holder.driver = client_id
                await websocket.send_json({"type": "lease", "is_driver": True})
                continue
            if holder.driver != client_id:
                await websocket.send_json({"type": "error", "detail": "read-only: take control first"})
                continue
            await _dispatch(websocket, message)
    except WebSocketDisconnect:
        pass
    except Exception as exc:  # noqa: BLE001 - never kill the server on a bad frame
        _LOGGER.warning("ws error: %s", exc)
    finally:
        pump_task.cancel()
        _live_connections.discard(client_id)
        if unsubscribe:
            unsubscribe()
        if holder.driver == client_id:
            holder.driver = None
            # The driver vanishing while the robot moves is exactly the situation the
            # dead-man switch exists for; make it immediate rather than waiting it out.
            if holder.hub is not None and holder.hub.state.get("driving"):
                try:
                    await holder.hub.drive("stop")
                except Exception:  # noqa: BLE001
                    _LOGGER.warning("stop on driver disconnect failed", exc_info=True)


_live_connections: set[str] = set()


async def _dispatch(websocket: WebSocket, message: dict[str, Any]) -> None:
    kind = message.get("type")
    hub = await holder.get()
    try:
        match kind:
            case "drive":
                await hub.drive(str(message.get("act")), int(message.get("pulses", 1)))
            case "turn":
                await hub.turn(str(message.get("direction")), float(message.get("degrees", 45)))
            case "stop":
                await hub.stop_everything()
            case "goto":
                await hub.goto(int(message["x"]), int(message["y"]))
            case "charge":
                await hub.return_to_station()
            case "rooms":
                await hub.clean_rooms([int(r) for r in message["rooms"]], int(message.get("count", 1)))
            case "mode":
                await hub.set_mode(str(message["mode"]))
            case "clean":
                await hub.start_clean()
            case "raw":
                reply = await hub.send(str(message["rcp"]), message.get("body"))
                await websocket.send_json({"type": "reply", "reply": reply})
            case _:
                await websocket.send_json({"type": "error", "detail": f"unknown message {kind!r}"})
    except Exception as exc:  # noqa: BLE001 - surface to the UI, keep the socket
        await websocket.send_json({"type": "error", "detail": f"{type(exc).__name__}: {exc}"})


# --------------------------------------------------------------------------------------
# static UI
# --------------------------------------------------------------------------------------
if WEB_DIR.is_dir():
    app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(WEB_DIR / "index.html")
