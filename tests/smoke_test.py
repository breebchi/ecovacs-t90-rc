"""Credential-free integration; refuses a non-simulated target BEFORE sending commands."""
import asyncio
import sys
from pathlib import Path
import aiohttp
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

async def main(base):
    async with aiohttp.ClientSession() as client:
        async with client.get(base + '/api/observation') as response:
            observation = await response.json()
        if observation.get('connected') is not True or observation.get('device', {}).get('simulated') is not True:
            print('REFUSING: target must already be a connected simulator')
            return 2
        headers = {'X-Robot-Caller': 'smoke'}
        async with client.ws_connect(base + '/ws?caller=observer') as ws:
            first = await ws.receive_json(timeout=5)
            assert first['type'] == 'observation'
            assert first['instance_id'] == observation['instance_id']
            async with client.post(base + '/api/control/take', headers=headers, json={}) as response:
                assert response.status == 200, await response.text()
            request = dict(request_id='smoke-mode', expected_instance_id=observation['instance_id'],
                           expected_connection_generation=observation['connection_generation'],
                           operation='work_mode', arguments={'mode': 'vacuum'})
            async with client.post(base + '/api/preview', headers=headers, json=request) as response:
                preview = await response.json()
                assert response.status == 200 and preview['dispatches'] is False, preview
            async with client.post(base + '/api/actions', headers=headers, json=request) as response:
                action = await response.json()
                assert response.status == 202, action
            async with client.post(base + '/api/actions', headers=headers, json=request) as response:
                duplicate = await response.json()
                assert duplicate['id'] == action['id'], duplicate
            async with client.get(base + '/api/actions/' + action['id'] + '/wait?timeout_s=2') as response:
                result = await response.json()
                assert result['id'] == action['id'], result
            await ws.send_json({'id': 'stop', 'method': 'stop'})
            while True:
                frame = await ws.receive_json(timeout=5)
                if frame.get('id') == 'stop':
                    assert frame['type'] == 'result', frame
                    assert frame['result']['attempted'], frame
                    break
            async with client.get(base + '/api/map') as response:
                scene = await response.json()
                assert response.status == 200 and scene['units'] == 'mm' and scene['frame_id'], scene
            stale = {**request, 'request_id': 'stale', 'expected_instance_id': 'old'}
            async with client.post(base + '/api/actions', headers=headers, json=stale) as response:
                assert response.status == 409, await response.text()
            async with client.get(base + '/api/observation') as response:
                latest = await response.json()
                assert latest['sequence'] >= observation['sequence']
    print('PASS: observation/WS/control/preview/action/dedup/wait/observer stop/map/stale context')
    return 0

if __name__ == '__main__':
    raise SystemExit(asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else 'http://127.0.0.1:8790')))
