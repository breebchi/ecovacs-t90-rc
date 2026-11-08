"""Same shared service behavior through HTTP and WebSocket transport mappings."""
import asyncio
import unittest
from pathlib import Path
import tempfile
from asgi_client import ASGIClient
from support import FakeDriver
from server import main
from server.config import Settings
from server.contracts import Caller, ControlRequest, ModeAction, ServiceError
from server.hub import RobotHub
from server.robot import StateEvent

class ServiceTransportTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.previous = main.holder.hub
        self.tmp = tempfile.TemporaryDirectory()
        self.driver = FakeDriver()
        self.hub = RobotHub(Settings(allow_unverified=True, map_cache_dir=Path(self.tmp.name)), self.driver)
        await self.hub.start()
        await self.hub._apply('state', StateEvent('idle'))
        main.holder.hub = self.hub
        self.http = ASGIClient(main.app)
        self.owner = Caller(id='http-owner')
        await self.hub.take_control(self.owner, ControlRequest())

    async def asyncTearDown(self):
        await self.hub.close()
        main.holder.hub = self.previous
        self.tmp.cleanup()

    def request(self, request_id='transport'):
        return ModeAction(request_id=request_id, expected_instance_id=self.hub.instance_id,
                          expected_connection_generation=self.hub.connection_generation,
                          operation='work_mode', arguments={'mode': 'vacuum'})

    async def test_http_ws_same_owner_and_dedup(self):
        request = self.request()
        response = await self.http.post('/api/actions', headers={'X-Robot-Caller': self.owner.id}, json=request.model_dump())
        self.assertEqual(response.status_code, 202)
        same = await main.dispatch(self.hub, self.owner, 'submit', request.model_dump())
        self.assertEqual(same.id, response.json()['id'])
        await asyncio.sleep(.01)
        self.assertEqual(self.driver.method_names().count('set_work_mode'), 1)

    async def test_ws_and_http_observer_get_same_conflict(self):
        request = self.request()
        response = await self.http.post('/api/actions', headers={'X-Robot-Caller': 'observer'}, json=request.model_dump())
        self.assertEqual(response.status_code, 409)
        with self.assertRaises(ServiceError) as context:
            await main.dispatch(self.hub, Caller(id='observer'), 'submit', request.model_dump())
        self.assertEqual(response.json()['error']['code'], context.exception.code)
        result = await main.dispatch(self.hub, Caller(id='observer'), 'stop', {})
        self.assertTrue(result.attempted)

    async def test_cancelled_wait_does_not_cancel_action(self):
        action = await self.hub.submit(self.owner, self.request())
        waiter = asyncio.create_task(main.dispatch(self.hub, self.owner, 'wait_action', {'action_id': action.id, 'timeout_s': 30}))
        waiter.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await waiter
        await asyncio.sleep(.01)
        record = await self.hub.get_action(action.id)
        self.assertEqual(record.state, 'succeeded')

    async def test_http_and_subscribe_identical_sequence(self):
        stream = self.hub.subscribe()
        snapshot = await anext(stream)
        response = await self.http.get('/api/observation')
        self.assertEqual(snapshot.sequence, response.json()['sequence'])
        self.assertEqual(snapshot.instance_id, response.json()['instance_id'])
        await stream.aclose()

    async def test_ws_boundary_decodes_same_shared_validation(self):
        from pydantic import ValidationError
        invalid = self.request().model_dump()
        invalid['operation'] = 'turn'
        invalid['arguments'] = {'direction': 'left', 'degrees': float('nan')}
        with self.assertRaises(ValidationError):
            await main.dispatch(self.hub, self.owner, 'submit', invalid)

    async def test_wait_keeps_stop_and_validation_available(self):
        from unittest.mock import patch
        entered = asyncio.Event()
        canceled = asyncio.Event()
        async def blocked_wait(*args, **kwargs):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                canceled.set()
        socket = SocketHarness()
        with patch.object(self.hub, 'wait_action', blocked_wait):
            endpoint = asyncio.create_task(main.ws_endpoint(socket))
            try:
                await socket.incoming.put(None)
                invalid = await socket.response(None)
                # The initial observation has no id; collect the invalid envelope too.
                if invalid['type'] == 'observation': invalid = await socket.response(None)
                self.assertEqual(invalid['error']['code'], 'invalid')
                await socket.incoming.put({'id': 'wait', 'method': 'wait_action', 'params': {'action_id': 'held'}})
                await asyncio.wait_for(entered.wait(), 2)
                await socket.incoming.put({'id': 'second', 'method': 'wait_action', 'params': {'action_id': 'held'}})
                self.assertEqual((await socket.response('second'))['error']['code'], 'conflict')
                await socket.incoming.put({'id': 'stop', 'method': 'stop'})
                stopped = await socket.response('stop')
                self.assertTrue(stopped['result']['attempted'])
                self.assertFalse(canceled.is_set())
            finally:
                await socket.incoming.put('disconnect')
                await asyncio.wait_for(endpoint, 2)
            self.assertTrue(canceled.is_set())
            self.assertEqual(len(self.hub._service_subscribers), 0)


class SocketHarness:
    def __init__(self):
        self.query_params = {'caller': 'observer'}
        self.incoming = asyncio.Queue()
        self.outgoing = asyncio.Queue()
    async def accept(self): pass
    async def receive_json(self):
        from fastapi import WebSocketDisconnect
        item = await self.incoming.get()
        if item == 'disconnect': raise WebSocketDisconnect()
        return item
    async def send_json(self, message):
        await self.outgoing.put(message)
    async def close(self, code): pass
    async def response(self, request_id):
        while True:
            result = await asyncio.wait_for(self.outgoing.get(), 2)
            if result.get('id') == request_id:
                return result


if __name__ == '__main__': unittest.main()
