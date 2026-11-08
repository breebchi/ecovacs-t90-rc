"""Typed asynchronous HTTP transport. Never opens a vendor session or retries actions."""
from __future__ import annotations
import asyncio
import json
import urllib.error
import urllib.request
from urllib.parse import quote
from typing import Any
from pydantic import ValidationError
from ..contracts import (ActionRecord, ActionRequest, Caller, ControlRequest, ControlResult,
                         Description, Observation, Preview, ServiceError, StopResult)

DEFAULT_TIMEOUT_S = 10.0

class GatewayError(RuntimeError):
    """Transport or incompatible response failure; submission outcome may be unknown."""

class GatewayUnreachable(GatewayError):
    pass

class GatewayClient:
    def __init__(self, base_url: str, *, timeout_s: float = DEFAULT_TIMEOUT_S):
        self.base_url = base_url.rstrip('/')
        self.timeout_s = timeout_s

    async def _request(self, method, path, model=None, *, caller=None, payload=None, timeout=None):
        def send():
            headers = {'Accept': 'application/json'}
            if caller is not None:
                headers['X-Robot-Caller'] = caller.id
            body = None
            if payload is not None:
                headers['Content-Type'] = 'application/json'
                body = json.dumps(payload.model_dump(mode='json')).encode()
            request = urllib.request.Request(self.base_url + path, data=body, headers=headers, method=method)
            try:
                with urllib.request.urlopen(request, timeout=timeout or self.timeout_s) as response:
                    decoded = json.load(response)
            except urllib.error.HTTPError as exc:
                with exc:
                    try:
                        error = json.load(exc)['error']
                        if error['code'] in {'invalid', 'unsupported', 'forbidden', 'conflict', 'stale', 'unavailable', 'missing'} and isinstance(error['message'], str):
                            raise ServiceError(error['code'], error['message'])
                    except (ValueError, KeyError, TypeError):
                        pass
                raise GatewayError(f'Gateway HTTP {exc.code}; inspect observation/action before retrying') from exc
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                raise GatewayUnreachable(f'cannot reach the robot gateway at {self.base_url}: {exc}. Start ./start.sh separately; inspect action/state before any resend.') from exc
            except ValueError as exc:
                raise GatewayError('Gateway returned invalid JSON') from exc
            try:
                if model:
                    return model.model_validate(decoded)
                if not isinstance(decoded, dict):
                    raise ValueError('expected object')
                return decoded
            except (ValidationError, ValueError) as exc:
                raise GatewayError('Gateway response does not match the shared contract') from exc
        return await asyncio.to_thread(send)

    async def describe(self) -> Description:
        return await self._request('GET', '/api/describe', Description)
    async def observe(self) -> Observation:
        return await self._request('GET', '/api/observation', Observation)
    async def get_map(self, *, refresh=False) -> dict:
        return await self._request('GET', '/api/map?refresh=' + str(refresh).lower())
    async def get_trace(self, *, refresh=False) -> dict:
        return await self._request('GET', '/api/trace?refresh=' + str(refresh).lower())
    async def connect(self, caller: Caller) -> Observation:
        return await self._request('POST', '/api/connect', Observation, caller=caller)
    async def disconnect(self, caller: Caller) -> Observation:
        return await self._request('POST', '/api/disconnect', Observation, caller=caller)
    async def take_control(self, caller: Caller, request: ControlRequest) -> ControlResult:
        return await self._request('POST', '/api/control/take', ControlResult, caller=caller, payload=request)
    async def release_control(self, caller: Caller) -> ControlResult:
        return await self._request('POST', '/api/control/release', ControlResult, caller=caller)
    async def heartbeat(self, caller: Caller) -> ControlResult:
        return await self._request('POST', '/api/control/heartbeat', ControlResult, caller=caller)
    async def preview(self, caller: Caller, request: ActionRequest) -> Preview:
        return await self._request('POST', '/api/preview', Preview, caller=caller, payload=request)
    async def submit(self, caller: Caller, request: ActionRequest) -> ActionRecord:
        return await self._request('POST', '/api/actions', ActionRecord, caller=caller, payload=request)
    async def get_action(self, action_id: str) -> ActionRecord:
        return await self._request('GET', '/api/actions/' + quote(action_id, safe=''), ActionRecord)
    async def wait_action(self, action_id: str, *, timeout_s=30) -> ActionRecord:
        return await self._request('GET', '/api/actions/' + quote(action_id, safe='') + '/wait?timeout_s=' + str(timeout_s), ActionRecord, timeout=max(self.timeout_s, timeout_s + 5))
    async def cancel(self, caller: Caller, action_id: str) -> StopResult:
        return await self._request('POST', '/api/actions/' + quote(action_id, safe='') + '/cancel', StopResult, caller=caller)
    async def stop(self, caller: Caller) -> StopResult:
        return await self._request('POST', '/api/stop', StopResult, caller=caller)
