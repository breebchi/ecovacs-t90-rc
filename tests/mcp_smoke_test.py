"""SDK stdio + HTTP integration, launching an owned isolated simulator. No target URL accepted.

Run: .venv/bin/python tests/mcp_smoke_test.py
No .env/account reads, existing gateways, hardware commands or hardware verification.
"""
from __future__ import annotations
import asyncio
import json
import os
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from mcp import Client, StdioServerParameters
from server.mcp_server.gateway import GatewayClient
from server.mcp_server.server import TOOL_NAMES

async def call(client, name, arguments=None):
    result = await client.call_tool(name, arguments or {})
    assert not result.is_error, str(result.content)
    return json.loads(result.content[0].text)

async def exercise(base, env):
    remote = GatewayClient(base)
    for _ in range(100):
        try:
            before = await remote.observe()
            break
        except Exception:
            await asyncio.sleep(.1)
    else:
        raise AssertionError('owned simulator did not start')
    assert not before.connected
    params = StdioServerParameters(command=sys.executable,
        args=[str(ROOT / 'tools/mcp_server.py')], env={**env, 'ROBOT_MCP_GATEWAY_URL': base})
    async with Client(params) as client:
        assert {tool.name for tool in (await client.list_tools()).tools} == set(TOOL_NAMES)
        after = await remote.observe()
        assert before.sequence == after.sequence and not after.connected
        assert (await call(client, 'robot_describe'))['contract_revision'] == 1
        connected = await call(client, 'robot_connect')
        assert connected['connected'] and connected['state']['simulated']
        await call(client, 'robot_take_control')
        floorplan = await call(client, 'robot_map')
        assert floorplan['frame_id'] and floorplan['units'] == 'mm'
        action = await call(client, 'robot_move', {'direction': 'forward', 'pulses': 1})
        assert action['id'] and action['state'] in {'accepted', 'running'}
        waited = await call(client, 'robot_wait_action', {'action_id': action['id'], 'timeout_s': .01})
        assert waited['id'] == action['id']
        status = await call(client, 'robot_action_status', {'action_id': action['id']})
        assert status['request']['request_id'] == action['request']['request_id']
        stop = await call(client, 'robot_cancel_action', {'action_id': action['id']})
        assert 'attempted' in stop
        assert 'attempted' in await call(client, 'robot_stop')
    dry_params = StdioServerParameters(command=sys.executable,
        args=[str(ROOT / 'tools/mcp_server.py')], env={**env, 'ROBOT_MCP_GATEWAY_URL': base, 'ROBOT_MCP_DRY_RUN': '1'})
    async with Client(dry_params) as client:
        preview = await call(client, 'robot_turn', {'degrees': 15})
        assert preview['dispatches'] is False and preview['request']['operation'] == 'turn'
        assert 'attempted' in await call(client, 'robot_stop')
    print('PASS: isolated simulator HTTP + SDK stdio, quiet handshake, action identity, bounded wait, preview and real stop')

def main():
    if len(sys.argv) != 1:
        raise SystemExit('No URL accepted: this test launches its own simulator')
    with tempfile.TemporaryDirectory(prefix='robot-mcp-smoke-') as tmp:
        env = {'PATH': os.environ.get('PATH', ''), 'PYTHONPATH': str(ROOT),
               'ECOVACS_ENV_FILE': str(Path(tmp) / 'absent.env'), 'ROBOT_SIMULATE': '1',
               'ROBOT_BRAND': 'ecovacs', 'ROBOT_PROFILE': 't90',
               'ROBOT_AUTOCONNECT': '0', 'ROBOT_MAP_CACHE_DIR': str(Path(tmp) / 'maps')}
        with socket.socket() as listener:
            listener.bind(('127.0.0.1', 0))
            listener.listen()
            base = f'http://127.0.0.1:{listener.getsockname()[1]}'
            with open(Path(tmp) / 'gateway.log', 'w+') as log:
                process = subprocess.Popen([sys.executable, '-m', 'uvicorn', 'server.main:app',
                    '--fd', str(listener.fileno()), '--log-level', 'warning'],
                    cwd=tmp, env=env, pass_fds=(listener.fileno(),), stdout=log, stderr=log)
                try:
                    asyncio.run(exercise(base, env))
                except BaseException:
                    log.seek(0)
                    print(log.read(), file=sys.stderr)
                    raise
                finally:
                    process.terminate()
                    try:
                        process.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=5)

if __name__ == '__main__':
    main()
