"""In-process HTTP harness; no socket, event-loop thread or optional HTTP client."""
import json
from urllib.parse import urlsplit

class Response:
    def __init__(self, messages):
        self.status_code = next(m['status'] for m in messages if m['type'] == 'http.response.start')
        self.body = b''.join(m.get('body', b'') for m in messages if m['type'] == 'http.response.body')
    def json(self):
        return json.loads(self.body)

class ASGIClient:
    def __init__(self, app):
        self.app = app
    async def get(self, path):
        return await self.request('GET', path)
    async def post(self, path, *, headers=None, json=None):
        return await self.request('POST', path, headers, json)
    async def request(self, method, path, headers=None, payload=None):
        target = urlsplit(path)
        messages = []
        async def receive():
            return {'type': 'http.request', 'body': json.dumps(payload).encode() if payload is not None else b'', 'more_body': False}
        async def send(message):
            messages.append(message)
        fields = [(b'content-type', b'application/json')]
        fields += [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
        await self.app({'type': 'http', 'asgi': {'version': '3.0'}, 'http_version': '1.1',
                        'method': method, 'scheme': 'http', 'path': target.path,
                        'query_string': target.query.encode(), 'headers': fields,
                        'server': ('test', 80), 'client': ('test', 1), 'root_path': ''}, receive, send)
        return Response(messages)
    async def aclose(self):
        pass
