"""Offline MCP transport and presentation tests; no robot credentials or vendor link."""
from __future__ import annotations
import asyncio
import io
import json
import unittest
import urllib.error
from unittest.mock import patch
from pydantic import ValidationError
from server.contracts import (ActionRecord, Caller, ControlResult, Observation, Preview,
                              ServiceError, StopResult, MapContext)
from server.mcp_server.config import McpSettings
from server.mcp_server.gateway import GatewayClient, GatewayError
from server.mcp_server.server import TOOL_NAMES, build_server
from server.mcp_server.tools import RobotTools


def observation():
    return Observation(instance_id='instance', connection_generation=3, sequence=7,
        generated_at=1, connected=True, device={}, capabilities={}, readings={}, state={})

class FakeService:
    def __init__(self):
        self.calls = []
    async def observe(self):
        self.calls.append(('observe',))
        return observation()
    async def submit(self, caller, request):
        self.calls.append(('submit', caller, request))
        return ActionRecord(id='action', caller_id=caller.id, request=request,
                            connection_generation=3, created_at=1, updated_at=1)
    async def preview(self, caller, request):
        self.calls.append(('preview', caller, request))
        return Preview(request=request, effect='test')
    async def stop(self, caller):
        self.calls.append(('stop', caller))
        return StopResult(attempted=True)
    async def wait_action(self, action_id, *, timeout_s):
        self.calls.append(('wait', action_id, timeout_s))
        return await self.record()
    async def record(self):
        from pydantic import TypeAdapter
        from server.contracts import ActionRequest
        request = TypeAdapter(ActionRequest).validate_python(dict(operation='automatic_clean', arguments={},
            request_id='request', expected_instance_id='instance', expected_connection_generation=3))
        return ActionRecord(id='action', caller_id='caller', request=request, state='unknown',
                            connection_generation=3, created_at=1, updated_at=1, reason='timeout')

class ToolsTests(unittest.IsolatedAsyncioTestCase):
    async def test_semantic_action_uses_shared_context_and_does_not_wait(self):
        service = FakeService()
        tools = RobotTools(service, McpSettings())
        first = await tools.action('turn', {'direction': 'left', 'degrees': 17})
        second = await tools.action('turn', {'direction': 'left', 'degrees': 17})
        self.assertEqual(first.id, 'action')
        self.assertEqual(first.request.expected_connection_generation, 3)
        self.assertEqual(first.request.expected_instance_id, 'instance')
        self.assertEqual(first.request.arguments.degrees, 17)
        self.assertNotEqual(first.request.request_id, second.request.request_id)
        self.assertEqual([call[0] for call in service.calls], ['observe', 'submit', 'observe', 'submit'])

    async def test_shared_validation_rejects_invalid_pulses(self):
        service = FakeService()
        with self.assertRaises(ValidationError):
            await RobotTools(service, McpSettings()).action('move', {'direction': 'forward', 'pulses': 0})
        self.assertEqual(len(service.calls), 1)

    async def test_sdk_tools_no_io_at_listing_preview_and_real_stop(self):
        service = FakeService()
        server = build_server(McpSettings(dry_run=True), service)
        names = {tool.name for tool in await server.list_tools()}
        self.assertEqual(names, set(TOOL_NAMES))
        self.assertNotIn('robot_goto', names)
        self.assertNotIn('robot_settle', names)
        self.assertNotIn('robot_wait_for_idle', names)
        self.assertEqual(service.calls, [])
        await server.call_tool('robot_move', {'direction': 'forward'})
        self.assertEqual([call[0] for call in service.calls], ['observe', 'preview'])
        await server.call_tool('robot_stop', {})
        self.assertEqual(service.calls[-1][0], 'stop')
        await server.call_tool('robot_wait_action', {'action_id': 'action', 'timeout_s': 0.01})
        self.assertEqual(service.calls[-1], ('wait', 'action', 0.01))
        self.assertFalse(any(call[0] == 'submit' for call in service.calls))

    async def test_map_context_only_for_map_dependent_actions(self):
        service = FakeService()
        seen = observation()
        seen.map = MapContext(mid='map-A', frame_id='frame-A', revision={'r': 4})
        from unittest.mock import AsyncMock
        service.observe = AsyncMock(return_value=seen)
        tools = RobotTools(service, McpSettings())
        turn = await tools.action('turn', {'direction': 'right', 'degrees': 15})
        rooms = await tools.action('clean_rooms', {'rooms': ['opaque-room'], 'count': 1})
        self.assertIsNone(turn.request.expected_map_revision)
        self.assertEqual(rooms.request.expected_map_revision, seen.map)
        self.assertEqual(rooms.request.arguments.rooms, ['opaque-room'])

class Response(io.BytesIO):
    def __enter__(self): return self
    def __exit__(self, *args): self.close()

class GatewayTests(unittest.IsolatedAsyncioTestCase):
    async def test_typed_observation_and_no_retry(self):
        with patch('urllib.request.urlopen', return_value=Response(observation().model_dump_json().encode())) as send:
            value = await GatewayClient('http://test').observe()
        self.assertIsInstance(value, Observation)
        self.assertEqual(send.call_count, 1)
        self.assertEqual(send.call_args.args[0].full_url, 'http://test/api/observation')

    async def test_caller_and_shared_body(self):
        service = FakeService()
        record = await service.record()
        with patch('urllib.request.urlopen', return_value=Response(record.model_dump_json().encode())) as send:
            result = await GatewayClient('http://test').submit(Caller(id='mcp:test'), record.request)
        request = send.call_args.args[0]
        self.assertEqual(request.get_header('X-robot-caller'), 'mcp:test')
        self.assertEqual(json.loads(request.data), record.request.model_dump(mode='json'))
        self.assertEqual(result.id, record.id)

    async def test_service_error_preserved(self):
        error = urllib.error.HTTPError('http://test', 409, 'Conflict', {},
            io.BytesIO(b'{"error":{"code":"stale","message":"map changed"}}'))
        with patch('urllib.request.urlopen', side_effect=error):
            with self.assertRaises(ServiceError) as caught:
                await GatewayClient('http://test').observe()
        self.assertEqual(caught.exception.code, 'stale')

    async def test_invalid_response_is_transport_error(self):
        with patch('urllib.request.urlopen', return_value=Response(b'{}')):
            with self.assertRaises(GatewayError):
                await GatewayClient('http://test').observe()

    async def test_every_service_error_code_survives_http(self):
        for code in ('invalid', 'unsupported', 'forbidden', 'conflict', 'stale', 'unavailable', 'missing'):
            with self.subTest(code=code):
                body = json.dumps({'error': {'code': code, 'message': 'exact reason'}}).encode()
                error = urllib.error.HTTPError('http://test', 400, 'error', {}, io.BytesIO(body))
                with patch('urllib.request.urlopen', side_effect=error) as send:
                    with self.assertRaises(ServiceError) as caught:
                        await GatewayClient('http://test').observe()
                self.assertEqual(caught.exception.code, code)
                self.assertEqual(caught.exception.message, 'exact reason')
                self.assertEqual(send.call_count, 1)

    async def test_malformed_error_is_transport_failure(self):
        for payload in ({'detail': 'legacy'}, {'error': {'code': 'unknown', 'message': 'bad'}},
                        {'error': {'code': 'stale', 'message': {}}}):
            with self.subTest(payload=payload):
                error = urllib.error.HTTPError('http://test', 409, 'error', {},
                    io.BytesIO(json.dumps(payload).encode()))
                with patch('urllib.request.urlopen', side_effect=error):
                    with self.assertRaises(GatewayError):
                        await GatewayClient('http://test').observe()

    async def test_trace_uses_shared_read_route(self):
        with patch('urllib.request.urlopen', return_value=Response(b'{"points": []}')) as send:
            result = await GatewayClient('http://test').get_trace(refresh=True)
        self.assertEqual(result, {'points': []})
        self.assertEqual(send.call_args.args[0].full_url, 'http://test/api/trace?refresh=true')
