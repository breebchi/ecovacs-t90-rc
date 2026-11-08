"""HTTP and WebSocket mappings of the single application RobotService."""
from __future__ import annotations

import asyncio
import os
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Annotated, Any
from uuid import uuid4

from fastapi import FastAPI, Header, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from fastapi.exceptions import RequestValidationError
from fastapi.staticfiles import StaticFiles
from pydantic import TypeAdapter, ValidationError

from .brands import register_builtin_brands
from .config import Settings
from .contracts import ActionRequest, Caller, ControlRequest, ServiceError
from .hub import RobotHub
from .service import RobotService

register_builtin_brands()
WEB_DIR = Path(__file__).resolve().parent.parent / 'web'
ACTION_ADAPTER = TypeAdapter(ActionRequest)
ERROR_STATUS = {'invalid': 422, 'unsupported': 400, 'forbidden': 403, 'conflict': 409,
                'stale': 409, 'unavailable': 503, 'missing': 404}

class HubHolder:
    def __init__(self):
        self.hub: RobotService | None = None

    def get(self) -> RobotService:
        if self.hub is None:
            self.hub = RobotHub(Settings())
        return self.hub

holder = HubHolder()

@asynccontextmanager
async def lifespan(_: FastAPI):
    from .env import load_env_file
    load_env_file()
    service = holder.get()
    if os.environ.get('ROBOT_AUTOCONNECT', '').lower() in {'1', 'true', 'yes', 'on'}:
        await service.connect(Caller(id='startup'))
    try:
        yield
    finally:
        # Application shutdown is lifecycle cleanup, independent of caller ownership.
        if isinstance(service, RobotHub):
            await service.close()
        holder.hub = None

app = FastAPI(title='Robot service', version='1', lifespan=lifespan)

@app.exception_handler(ServiceError)
async def service_error(_, exc: ServiceError):
    return JSONResponse({'error': {'code': exc.code, 'message': exc.message}}, status_code=ERROR_STATUS[exc.code])

@app.exception_handler(RequestValidationError)
async def request_error(_, exc: RequestValidationError):
    return JSONResponse({'error': {'code': 'invalid', 'message': str(exc)}}, status_code=422)

def caller(x_robot_caller: str) -> Caller:
    return Caller(id=x_robot_caller)

CallerHeader = Annotated[str, Header(alias='X-Robot-Caller', min_length=1, max_length=128)]

@app.get('/api/describe')
async def api_describe():
    return await holder.get().describe()

@app.get('/api/observation')
async def api_observation():
    return await holder.get().observe()

@app.get('/api/map')
async def api_map(refresh: bool = False):
    return await holder.get().get_map(refresh=refresh)

@app.get('/api/trace')
async def api_trace(refresh: bool = False):
    return await holder.get().get_trace(refresh=refresh)

@app.post('/api/connect')
async def api_connect(x_robot_caller: CallerHeader):
    return await holder.get().connect(caller(x_robot_caller))

@app.post('/api/disconnect')
async def api_disconnect(x_robot_caller: CallerHeader):
    return await holder.get().disconnect(caller(x_robot_caller))

@app.post('/api/control/take')
async def api_take_control(request: ControlRequest, x_robot_caller: CallerHeader):
    return await holder.get().take_control(caller(x_robot_caller), request)

@app.post('/api/control/release')
async def api_release_control(x_robot_caller: CallerHeader):
    return await holder.get().release_control(caller(x_robot_caller))

@app.post('/api/control/heartbeat')
async def api_heartbeat(x_robot_caller: CallerHeader):
    return await holder.get().heartbeat(caller(x_robot_caller))

@app.post('/api/actions', status_code=202)
async def api_submit(request: ActionRequest, x_robot_caller: CallerHeader):
    return await holder.get().submit(caller(x_robot_caller), request)

@app.post('/api/preview')
async def api_preview(request: ActionRequest, x_robot_caller: CallerHeader):
    return await holder.get().preview(caller(x_robot_caller), request)

@app.get('/api/actions/{action_id}')
async def api_action(action_id: str):
    return await holder.get().get_action(action_id)

@app.get('/api/actions/{action_id}/wait')
async def api_wait(action_id: str, timeout_s: Annotated[float, Query(ge=0, le=30, allow_inf_nan=False)] = 30):
    return await holder.get().wait_action(action_id, timeout_s=timeout_s)

@app.post('/api/actions/{action_id}/cancel')
async def api_cancel(action_id: str, x_robot_caller: CallerHeader):
    return await holder.get().cancel(caller(x_robot_caller), action_id)

@app.post('/api/stop')
async def api_stop(x_robot_caller: CallerHeader):
    return await holder.get().stop(caller(x_robot_caller))

async def dispatch(service: RobotService, owner: Caller, kind: str, payload: dict[str, Any]):
    """Decode WS arguments into the same requests accepted by HTTP."""
    match kind:
        case 'describe': return await service.describe()
        case 'observe': return await service.observe()
        case 'connect': return await service.connect(owner)
        case 'disconnect': return await service.disconnect(owner)
        case 'take_control': return await service.take_control(owner, ControlRequest.model_validate(payload))
        case 'release_control': return await service.release_control(owner)
        case 'heartbeat': return await service.heartbeat(owner)
        case 'submit': return await service.submit(owner, ACTION_ADAPTER.validate_python(payload))
        case 'preview': return await service.preview(owner, ACTION_ADAPTER.validate_python(payload))
        case 'get_action': return await service.get_action(payload['action_id'])
        case 'wait_action': return await service.wait_action(payload['action_id'], timeout_s=payload.get('timeout_s', 30))
        case 'cancel': return await service.cancel(owner, payload['action_id'])
        case 'stop': return await service.stop(owner)
        case _: raise ServiceError('invalid', f'unknown method {kind!r}')

@app.websocket('/ws')
async def ws_endpoint(websocket: WebSocket):
    await websocket.accept()
    try:
        owner = Caller(id=websocket.query_params.get('caller') or uuid4().hex)
    except ValidationError as exc:
        await websocket.send_json({'type': 'error', 'error': {'code': 'invalid', 'message': str(exc)}})
        await websocket.close(code=1008)
        return
    service = holder.get()
    send_lock = asyncio.Lock()
    async def send(frame):
        async with send_lock:
            await websocket.send_json(frame)
    async def pump():
        async for observation in service.subscribe():
            await send({'type': 'observation', 'caller_id': owner.id, **observation.model_dump(mode='json')})
    pump_task = asyncio.create_task(pump())
    wait_task: asyncio.Task | None = None
    async def respond(request_id, kind, payload):
        try:
            result = await dispatch(service, owner, kind, payload)
            await send({'type': 'result', 'id': request_id, 'result': result.model_dump(mode='json')})
        except (ServiceError, ValidationError, KeyError, TypeError, ValueError) as exc:
            code = exc.code if isinstance(exc, ServiceError) else 'invalid'
            await send({'type': 'error', 'id': request_id, 'error': {'code': code, 'message': str(exc)}})
    try:
        while True:
            request_id = None
            try:
                message = await websocket.receive_json()
                if not isinstance(message, dict):
                    raise ServiceError('invalid', 'request must be an object')
                request_id = message.get('id')
                kind = message['method']
                payload = message.get('params', {})
                if not isinstance(kind, str) or not isinstance(payload, dict):
                    raise ServiceError('invalid', 'method must be a string and params an object')
                if kind == 'wait_action':
                    if wait_task is not None and not wait_task.done():
                        raise ServiceError('conflict', 'one outstanding wait is allowed per subscription')
                    wait_task = asyncio.create_task(respond(request_id, kind, payload))
                else:
                    await respond(request_id, kind, payload)
            except (ServiceError, ValueError, KeyError) as exc:
                code = exc.code if isinstance(exc, ServiceError) else 'invalid'
                await send({'type': 'error', 'id': request_id, 'error': {'code': code, 'message': str(exc)}})
    except WebSocketDisconnect:
        pass
    finally:
        for task in (pump_task, wait_task):
            if task is not None:
                task.cancel()
                with suppress(asyncio.CancelledError, WebSocketDisconnect):
                    await task
        # Manual control expires through the service deadman; autonomous actions survive
        # an observer's connection loss.

app.mount('/static', StaticFiles(directory=WEB_DIR), name='static')

@app.get('/')
async def index():
    return FileResponse(WEB_DIR / 'index.html')
