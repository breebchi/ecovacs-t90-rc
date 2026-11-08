"""HTTP decoding and application-error envelopes, without vendor connection."""
import unittest
from asgi_client import ASGIClient
from server import main
from server.contracts import ServiceError

class RejectingService:
    async def submit(self, caller, request):
        raise ServiceError('unsupported', 'no point cleaning')
    async def observe(self):
        raise ServiceError('unavailable', 'disconnected')

class ApiErrorTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.previous = main.holder.hub
        main.holder.hub = RejectingService()
        self.client = ASGIClient(main.app)
    async def asyncTearDown(self):
        await self.client.aclose()
        main.holder.hub = self.previous

    async def test_shared_error_mapping(self):
        response = await self.client.get('/api/observation')
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json(), {'error': {'code': 'unavailable', 'message': 'disconnected'}})
        response = await self.client.post('/api/actions', headers={'X-Robot-Caller': 'test'}, json={
            'request_id': 'a', 'expected_instance_id': 'i', 'expected_connection_generation': 1,
            'operation': 'clean_at_point', 'arguments': {'x': 1, 'y': 2}})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()['error']['code'], 'unsupported')

    async def test_shared_decode_constraints(self):
        for arguments in [{'direction': 'left', 'degrees': -1}, {'direction': 'left', 'degrees': 361}]:
            response = await self.client.post('/api/actions', headers={'X-Robot-Caller': 'test'}, json={
                'request_id': 'a', 'expected_instance_id': 'i', 'expected_connection_generation': 1,
                'operation': 'turn', 'arguments': arguments})
            self.assertEqual(response.status_code, 422)
        response = await self.client.get('/api/actions/a/wait?timeout_s=NaN')
        self.assertEqual(response.status_code, 422)

    async def test_replaced_routes_removed(self):
        for path in ['/api/state', '/api/brands', '/api/goto', '/api/rooms', '/api/charge']:
            response = await self.client.get(path)
            self.assertEqual(response.status_code, 404)

if __name__ == '__main__': unittest.main()
