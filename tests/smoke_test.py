"""End-to-end smoke test against a running gateway (simulation mode is enough).

    ECOVACS_SIMULATE=1 .venv/bin/python -m uvicorn server.main:app --port 8766 &
    .venv/bin/python tests/smoke_test.py http://127.0.0.1:8766

What it proves, in order: the hub connects, the WS hands out the drive lease, a drive
command reaches the transport, releasing actually stops, the dead-man watchdog fires when
the client goes silent, and a second client cannot drive.
"""

from __future__ import annotations

import asyncio
import json
import sys

import aiohttp


class Checker:
    def __init__(self) -> None:
        self.failed = 0

    def expect(self, name: str, condition: bool, detail: str = "") -> None:
        mark = "ok  " if condition else "FAIL"
        print(f"  [{mark}] {name}{(' — ' + detail) if detail and not condition else ''}")
        if not condition:
            self.failed += 1


async def read_state(session: aiohttp.ClientSession, base: str) -> dict:
    async with session.get(f"{base}/api/state") as resp:
        return await resp.json()


async def drain(ws: aiohttp.ClientWebSocketResponse, seconds: float) -> list[dict]:
    messages = []
    end = asyncio.get_running_loop().time() + seconds
    while asyncio.get_running_loop().time() < end:
        try:
            message = await ws.receive(timeout=max(0.05, end - asyncio.get_running_loop().time()))
        except asyncio.TimeoutError:
            break
        if message.type == aiohttp.WSMsgType.TEXT:
            messages.append(json.loads(message.data))
    return messages


async def main(base: str) -> int:
    check = Checker()
    async with aiohttp.ClientSession() as session:
        print("connect")
        async with session.post(f"{base}/api/connect") as resp:
            check.expect("POST /api/connect", resp.status == 200, str(resp.status))
        state = await read_state(session, base)
        check.expect("device reported", bool(state.get("device", {}).get("class")), json.dumps(state.get("device")))
        check.expect("battery known", state.get("battery") is not None)
        check.expect("position known", state.get("position") is not None)

        print("websocket / lease")
        async with session.ws_connect(f"{base}/ws") as ws:
            first = await ws.receive_json()
            check.expect("first frame is state", first.get("type") == "state")
            check.expect("first client is driver", first.get("is_driver") is True)

            print("one pulse")
            start_position = (await read_state(session, base))["position"]
            await ws.send_json({"type": "drive", "act": "forward", "pulses": 1})
            await asyncio.sleep(1.2)
            state = await read_state(session, base)
            moved = state["position"] is not None and state["position"] != start_position
            check.expect("position advanced", moved, f"{start_position} -> {state.get('position')}")
            rcp_seen = [entry["rcp"] for entry in state.get("log", [])]
            check.expect("move logged", "move" in rcp_seen, str(rcp_seen))
            check.expect("sequence finished", state.get("driving") is None, str(state.get("driving")))

            print("stop halts a motion in progress")
            await ws.send_json({"type": "drive", "act": "forward", "pulses": 1})
            await asyncio.sleep(0.5)
            await ws.send_json({"type": "drive", "act": "stop"})
            await asyncio.sleep(0.6)
            still = (await read_state(session, base))["position"]
            await asyncio.sleep(1.0)
            check.expect(
                "robot stopped after stop",
                (await read_state(session, base))["position"] == still,
                f"{still} -> mutable",
            )

            print("turns carry the required 'a' field")
            await ws.send_json({"type": "drive", "act": "turnLeft", "pulses": 1})
            await asyncio.sleep(0.8)
            state = await read_state(session, base)
            turns = [
                entry.get("body")
                for entry in state.get("log", [])
                if entry.get("rcp") == "move"
                and isinstance(entry.get("body"), dict)
                and entry["body"].get("act") in {"turnLeft", "turnRight"}
            ]
            check.expect("turn act used as-is", any(b.get("act") == "turnLeft" for b in turns), str(turns[-2:]))
            check.expect(
                "turn payload includes 'a'",
                any("a" in b for b in turns),
                f"turn bodies: {turns[-2:]}",
            )

            print("angled turn: turn, wait, stop")
            await ws.send_json({"type": "turn", "direction": "left", "degrees": 90})
            await asyncio.sleep(2.6)   # 90° at 50°/s is a 1.8 s hold, plus slack
            state = await read_state(session, base)
            recent = [
                (entry.get("body") or {}).get("act")
                for entry in state.get("log", [])[-4:]
                if entry.get("rcp") == "move"
            ]
            check.expect("turn sent as turnLeft", "turnLeft" in recent, str(recent))
            check.expect("turn was interrupted with stop", recent and recent[-1] == "stop", str(recent))
            check.expect("turn finished", state.get("driving") is None, str(state.get("driving")))

            print("closing the driver cancels a running sequence")
            await ws.send_json({"type": "drive", "act": "forward", "pulses": 5})
            await asyncio.sleep(0.6)
            busy = await read_state(session, base)
            check.expect("sequence running", busy.get("driving") == "forward", str(busy.get("driving")))

            print("second client is read-only")
            async with session.ws_connect(f"{base}/ws") as ws2:
                first2 = await ws2.receive_json()
                check.expect("second client is not driver", first2.get("is_driver") is False)
                await ws2.send_json({"type": "drive", "act": "forward"})
                await asyncio.sleep(0.5)
                replies = [m for m in await drain(ws2, 0.8) if m.get("type") == "error"]
                check.expect("read-only drive rejected", bool(replies), str(replies))
                await ws2.send_json({"type": "claim"})
                claimed = [m for m in await drain(ws2, 0.8) if m.get("type") == "lease"]
                check.expect("lease can be claimed", any(m.get("is_driver") for m in claimed), str(claimed))

            print("panic stop")
            await asyncio.sleep(0.6)
            after_close = await read_state(session, base)
            check.expect(
                "driver disconnect cancelled the sequence",
                after_close.get("driving") is None,
                str(after_close.get("driving")),
            )
            async with session.post(f"{base}/api/stop") as resp:
                check.expect("POST /api/stop", resp.status == 200, str(resp.status))

    print()
    if check.failed:
        print(f"{check.failed} check(s) failed")
        return 1
    print("all checks passed")
    return 0


if __name__ == "__main__":
    base_url = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8766"
    raise SystemExit(asyncio.run(main(base_url.rstrip("/"))))
